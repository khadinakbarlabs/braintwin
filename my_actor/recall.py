"""Pick the kept memories worth showing for one typed message. Pure: no storage, no network.

The hooks call this on every message, so it must stay cheap and quiet: greetings are skipped,
only this project's notes and general ones are considered, saved web pages never appear, and a
memory is shown only when the message really shares words with it.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Iterator
from datetime import UTC, datetime
from typing import Any

from .brain import scope_tag_for
from .context_pack import FENCE, _line
from .origin import collection_fields
from .ranking import QUERY_STOPWORDS, hybrid_rank, is_expired

RECALL_LIMIT = 5
RECALL_CHARS = 1_600  # about 400 tokens
SESSION_LIMIT = 6
SESSION_CHARS = 4_800
MIN_SCORE = 0.35
MIN_SHARED_WORDS = 2
MIN_MESSAGE_WORDS = 2
HEADER = 'Braintwin memory that may help with this message:'

_WORD_RE = re.compile(r'[a-z0-9_]+')
_SMALL_TALK = frozenset(
    'hi hello hey thanks thank ok okay yep yeah sure go ahead good morning afternoon evening night please '
    'continue great nice cool done got bye proceed it lol hmm fine perfect awesome'.split()
)
_GLOBAL_AT_START = ('preference', 'profile')


def worth_recalling(text: Any) -> bool:
    """False for greetings, one-word replies and slash commands: nothing to look up."""
    if not isinstance(text, str):
        return False
    text = text.strip()
    if not text or text.startswith('/'):
        return False
    words = {w for w in _WORD_RE.findall(text.lower()) if w not in QUERY_STOPWORDS and w not in _SMALL_TALK}
    return len(words) >= MIN_MESSAGE_WORDS


def _legacy_project(row: dict[str, Any]) -> bool:
    # Older hook saves carry no project tag but were made inside some project: not general.
    origin = row.get('origin') or {}
    return str(origin.get('by', '')).endswith('-hook') and origin.get('situation') not in (None, '', 'Working in an AI coding tool')


def _visible(entries: Iterable[Any], scope: str, now: datetime) -> Iterator[tuple[bool, dict[str, Any]]]:
    """(belongs to this project, row) for kept, unexpired own notes of this project or of no project."""
    tag = scope_tag_for(scope)
    for row in entries:
        if not isinstance(row, dict) or not isinstance(row.get('id'), str):
            continue
        if row.get('status') != 'approved' or is_expired(row, now):
            continue
        if collection_fields(row)['collection'] == 'reference':
            continue  # saved pages and followed sources are outside text: never added by themselves
        scopes = {str(t).lower() for t in row.get('tags') or [] if str(t).lower().startswith('scope:')}
        local = tag is not None and tag in scopes
        if not local and (scopes or _legacy_project(row)):
            continue
        yield local, row


def recall_text(
    entries: Iterable[Any], query: str, scope: str, *,
    skip_ids: Collection[str] = frozenset(), now: datetime | None = None,
) -> tuple[str, list[str]]:
    """(text to add to the conversation, ids shown). Empty when nothing relevant is kept."""
    if not worth_recalling(query):
        return '', []
    now = now or datetime.now(UTC)
    local_ids: set[str] = set()
    pool: list[dict[str, Any]] = []
    for local, row in _visible(entries, scope, now):
        if row['id'] in skip_ids:
            continue
        pool.append(row)
        if local:
            local_ids.add(row['id'])
    hits = [
        hit for hit in hybrid_rank(query, pool, limit=RECALL_LIMIT * 4, now=now)
        if hit['score'] >= MIN_SCORE
        and (len(set(hit['matchedTerms'])) >= MIN_SHARED_WORDS or hit['signals']['entities'])
    ]
    hits.sort(key=lambda hit: hit['entry']['id'] not in local_ids)  # stable: this project first
    lines = [HEADER, FENCE]
    ids: list[str] = []
    used = len(HEADER) + len(FENCE) + 1
    for hit in hits:
        row = hit['entry']
        line = _line(row.get('title'), row.get('summary'), row['id'], row.get('origin'))
        if len(ids) >= RECALL_LIMIT or used + len(line) + 1 > RECALL_CHARS:
            break
        lines.append(line)
        ids.append(row['id'])
        used += len(line) + 1
    return ('\n'.join(lines), ids) if ids else ('', [])


def session_text(entries: Iterable[Any], scope: str, *, now: datetime | None = None) -> tuple[str, list[str]]:
    """Start of a session has no question yet: newest notes of this project, then general preferences."""
    now = now or datetime.now(UTC)
    recent = [
        (local, str(row.get('updatedAt', '')), row) for local, row in _visible(entries, scope, now)
        if local or row.get('type') in _GLOBAL_AT_START
    ]
    lines = [FENCE]
    ids: list[str] = []
    for _, _, row in sorted(recent, key=lambda item: item[:2], reverse=True)[:SESSION_LIMIT]:
        line = _line(row.get('title'), row.get('summary'), row['id'], row.get('origin'))
        if sum(map(len, lines)) + len(line) + len(lines) <= SESSION_CHARS:
            lines.append(line)
            ids.append(row['id'])
    return ('\n'.join(lines), ids) if ids else ('', [])
