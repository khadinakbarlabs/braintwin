"""Local session context and rule-based user-prompt capture for coding tools."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import logging
import os
from typing import Any

from .brain import BrainStore, scope_tag_for
from .constants import APPROVAL_AUTO, ENV_APPROVAL
from .brand import env_value
from .capture import capture_declined, extract_candidates, user_turns
from .policy import contains_secret, contains_sensitive_id, normalize_text
from .recall import recall_text, session_text
from .typed import typed_text

logger = logging.getLogger(__name__)

CLIENTS = ('claude-code', 'codex', 'cursor', 'gemini-cli')
MAX_PROMPT_CHARS = 8000

EVENT_NAMES = {
    'claude-code': {'session-start': 'SessionStart', 'prompt': 'UserPromptSubmit'},
    'codex': {'session-start': 'SessionStart', 'prompt': 'UserPromptSubmit'},
    'gemini-cli': {'session-start': 'SessionStart', 'prompt': 'BeforeAgent'},
    'cursor': {'session-start': 'sessionStart', 'prompt': 'beforeSubmitPrompt'},
}


def empty_output(event: str, client: str) -> dict[str, Any]:
    return {'continue': True} if client == 'cursor' and event == 'prompt' else {}


def _payload(raw: str) -> dict[str, Any]:
    try:
        data = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _workspace(data: dict[str, Any]) -> tuple[str, str]:
    cwd = data.get('cwd') or data.get('workspace')
    if not isinstance(cwd, str) or not cwd:
        roots = data.get('workspace_roots')
        cwd = roots[0] if isinstance(roots, list) and roots and isinstance(roots[0], str) else ''
    if not cwd:
        return '', ''
    path = Path(cwd).resolve()
    root = next((p for p in (path, *path.parents) if (p / '.git').exists()), path)
    fingerprint = hashlib.sha256(os.fsencode(root)).hexdigest()[:12]
    return root.name, f'{root.name[:40]}-{fingerprint}'


def context_output(client: str, event: str, text: str) -> dict[str, Any] | None:
    """Hook reply that adds text to the conversation, or None where the tool's event cannot carry any."""
    name = EVENT_NAMES.get(client, {}).get(event)
    if not name:
        return None
    if client == 'cursor':
        return {'additional_context': text} if event == 'session-start' else None
    return {'hookSpecificOutput': {'hookEventName': name, 'additionalContext': text}}


def prompt_candidates(client: str, data: dict[str, Any]) -> list[dict[str, Any]]:
    event = EVENT_NAMES.get(client, {}).get('prompt')
    if not event or data.get('hook_event_name', event) != event or data.get('is_background_agent') is True:
        return []
    # Only the owner's own words count: reports from helper agents, automatic events and app notes are left out.
    text = typed_text(data.get('prompt'))
    if not text:
        return []
    # Inspect everything the owner typed before truncating text for extraction.
    normalized = normalize_text(text)
    if capture_declined(normalized) or contains_secret(normalized) or contains_sensitive_id(normalized):
        return []
    turns = user_turns(text)
    user_text = '\n'.join(turns) if turns is not None else text
    return extract_candidates(user_text[:MAX_PROMPT_CHARS])


async def _before(brain: BrainStore, data: dict[str, Any]) -> tuple[list[Any], str, set[str]]:
    """Kept memories as they were before this message, the chat, and what this chat was already shown."""
    try:
        from .recall_cache import seen_ids, session_of  # late: it imports the setup module, which imports this one

        session = session_of(data)
        return list((await brain._current_index_entries()).values()), session, seen_ids(session)
    except Exception as exc:  # noqa: BLE001 - recall is a bonus; saving must go on without it
        logger.warning('recall skipped: %s', type(exc).__name__)
        return [], '', set()


def _recalled(
    client: str, event: str, rows: list[Any], data: dict[str, Any], scope: str, shown: set[str],
) -> tuple[str, list[str]]:
    try:
        if event == 'session-start':
            return session_text(rows, scope)
        prompt = typed_text(data.get('prompt'))
        if prompt and context_output(client, event, 'x') is not None:
            return recall_text(rows, prompt[:MAX_PROMPT_CHARS], scope, skip_ids=shown)
    except Exception as exc:  # noqa: BLE001 - a recall problem must never cost the save made above
        logger.warning('recall skipped: %s', type(exc).__name__)
    return '', []


def _remember_shown(session: str, ids: list[str]) -> None:
    try:
        from .recall_cache import mark_seen

        mark_seen(session, ids)
    except Exception as exc:  # noqa: BLE001 - worst case the same lines are shown once more
        logger.warning('recall note skipped: %s', type(exc).__name__)


async def run_hook(
    brain: BrainStore, event: str, client: str, raw_stdin: str, *, raise_on_error: bool = False,
) -> dict[str, Any]:
    """Read only the documented prompt field. A failed hook never blocks the tool."""
    fallback = empty_output(event, client)
    try:
        data = _payload(raw_stdin)
        expected = EVENT_NAMES.get(client, {}).get(event)
        if not expected or data.get('hook_event_name', expected) != expected or data.get('is_background_agent') is True:
            return fallback
        name, scope = _workspace(data)
        rows, session, shown = await _before(brain, data)
        found = prompt_candidates(client, data) if event != 'session-start' else []
        if found:
            await brain.save_captured(
                found, tags=[scope_tag_for(scope)] if scope else [], agent=f'{client}-hook',
                auto=(env_value(ENV_APPROVAL) or APPROVAL_AUTO).strip().lower() == APPROVAL_AUTO,
                situation=f'Working in {name}' if name else 'Working in an AI coding tool',
            )
        text, ids = _recalled(client, event, rows, data, scope, shown)
        reply = context_output(client, event, text) if text else None
        if reply:
            _remember_shown(session, ids)
            return reply
    except Exception as exc:  # noqa: BLE001 - the host must run even if memory fails
        if raise_on_error:
            raise  # the CLI rolls the transaction back before returning an empty result
        logger.warning('hook %s failed: %s', event, type(exc).__name__)
    return fallback
