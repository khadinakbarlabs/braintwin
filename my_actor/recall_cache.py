"""A short-lived private copy of the account's search list, so recall never waits on the cloud.

With Apify storage the memories live in the user's own Apify store. Asking the hosted server on
every message would wake it each time (slow, and the user pays for that). Instead a background
helper reads the store's small change marker, copies the search list only when it changed, and
the message hook answers from the copy on this computer. Reads only: nothing is ever written to
Apify from here, and a missing store is never created.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import re
import subprocess
import sys
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .connections import put_file, state_dir
from .constants import KEY_INDEX_STAMP, KEY_SEARCH_INDEX, KV_STORE_NAME

API_HOST = 'api.apify.com'
FRESH_SECONDS = 60  # younger than this: answer from the copy, no network at all
REUSE_SECONDS = 10 * 60  # up to this age: answer from the copy at once and renew it in the background
RETRY_SECONDS = 45  # after a helper was started, do not wait for another one this soon
SEEN_SECONDS = 30 * 60
WAIT_BUDGET = 1.2  # seconds a message may wait for the helper when the copy is missing or too old
POLL_SECONDS = 0.04
READ_TIMEOUT = 8
REFRESH_SECONDS = 30  # the whole renewal, so a slow answer cannot keep later renewals out
ACCOUNT_WAIT = 10  # seconds the helper waits for a sign-in check that is under way (one starts with every session)
MAX_PARTS = 64
MAX_QUERY_CHARS = 8_000
KEEP_FIELDS = ('id', 'status', 'type', 'title', 'summary', 'tags', 'updatedAt', 'approvedAt', 'expiresAt', 'origin')
SEEN_FILE = 'recall-seen.json'
_OWNER_RE = re.compile(r'[A-Za-z0-9_-]{1,80}')


def _name(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def cache_path(owner: str) -> Path:
    return state_dir() / f'recall-{_name(owner)}.json'


def _attempt_path(owner: str) -> Path:
    return state_dir() / f'recall-{_name(owner)}.try'


def read_cache(owner: str) -> dict[str, Any] | None:
    try:
        data = json.loads(cache_path(owner).read_text())
    except (OSError, ValueError):
        return None
    valid = isinstance(data, dict) and isinstance(data.get('entries'), dict) and isinstance(data.get('checkedAt'), (int, float))
    return data if valid else None


def write_cache(owner: str, stamp: str | None, entries: dict[str, Any], *, checked_at: float | None = None) -> None:
    slim = {
        mid: {key: row[key] for key in KEEP_FIELDS if key in row}
        for mid, row in entries.items() if isinstance(row, dict)
    }
    payload = {'stamp': stamp, 'checkedAt': time.time() if checked_at is None else checked_at, 'entries': slim}
    put_file(cache_path(owner), json.dumps(payload).encode())


def forget(owner: str) -> None:
    for path in (cache_path(owner), _attempt_path(owner)):
        path.unlink(missing_ok=True)


def _client(token: str, transport: Any = None) -> Any:
    import httpx

    class ApifyOnly(httpx.Auth):
        def auth_flow(self, request: Any) -> Any:
            # The sign-in goes to Apify's own address only. Redirects are never followed.
            if request.url.scheme != 'https' or request.url.host != API_HOST or request.url.port not in (None, 443):
                raise RuntimeError('Unexpected Apify destination.')
            request.headers['Authorization'] = 'Bearer ' + token
            yield request

    return httpx.AsyncClient(auth=ApifyOnly(), follow_redirects=False, timeout=READ_TIMEOUT, transport=transport)


async def _record(http: Any, owner: str, key: str) -> Any:
    response = await http.get(f'https://{API_HOST}/v2/key-value-stores/{owner}~{KV_STORE_NAME}/records/{key}')
    if response.status_code == 404:
        return None  # no such record, or no store yet: an empty memory, never an error
    if not response.is_success:
        raise RuntimeError(f'Apify answered {response.status_code}.')
    return response.json()


async def _read_index(http: Any, owner: str) -> dict[str, Any]:
    meta = await _record(http, owner, KEY_SEARCH_INDEX)
    if not isinstance(meta, dict):
        return {}
    if meta.get('format') != 'sharded':
        entries = meta.get('entries')
        return dict(entries) if isinstance(entries, dict) else {}
    count = min(max(int(meta.get('buckets') or 16), 1), MAX_PARTS)
    parts = await asyncio.gather(*(_record(http, owner, f'{KEY_SEARCH_INDEX}.{i:02d}') for i in range(count)))
    merged: dict[str, Any] = {}
    for part in parts:
        if isinstance(part, dict) and isinstance(part.get('entries'), dict):
            merged.update(part['entries'])
    return merged


async def refresh(owner: str, token: str, *, transport: Any = None) -> None:
    """One small read when nothing changed; the whole search list only when the marker moved."""
    if not _OWNER_RE.fullmatch(owner):
        raise ValueError('Unrecognized account.')
    cached = read_cache(owner)
    async with _client(token, transport) as http:
        marker = await _record(http, owner, KEY_INDEX_STAMP)
        stamp = marker.get('stamp') if isinstance(marker, dict) else None
        if stamp and cached and cached.get('stamp') == stamp:
            entries = cached['entries']
        else:
            entries = await _read_index(http, owner)
    write_cache(owner, stamp, entries)


def dispatch_refresh(owner: str) -> None:
    """Renew the copy without holding the message back; the result lands in the cache file."""
    try:
        process = subprocess.Popen([sys.executable, '-I', '-m', 'my_actor.recall_cache'],
                                   stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        with process.stdin as pipe:
            pipe.write(json.dumps(owner).encode())
    except OSError:
        pass


def _file_mark(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_mtime_ns, info.st_ino


def _tried_recently(owner: str) -> bool:
    try:
        return 0 <= time.time() - _attempt_path(owner).stat().st_mtime < RETRY_SECONDS
    except OSError:
        return False


def _age(cached: dict[str, Any] | None) -> float:
    return time.time() - cached['checkedAt'] if cached else float('inf')


def _entries(owner: str, budget: float) -> dict[str, Any] | None:
    """The copy to answer from. Recent: at once. Too old or missing: wait briefly, else say nothing."""
    path = cache_path(owner)
    before = _file_mark(path)  # taken first, so a renewal landing right now is still noticed
    cached = read_cache(owner)
    if 0 <= _age(cached) <= FRESH_SECONDS:
        return cached['entries']
    started = not _tried_recently(owner)  # a helper that keeps failing must not slow every message
    if started:
        put_file(_attempt_path(owner), b'')
        dispatch_refresh(owner)
    if 0 <= _age(cached) <= REUSE_SECONDS:
        return cached['entries']
    deadline = time.monotonic() + (budget if started else 0)
    while time.monotonic() < deadline:
        if _file_mark(path) != before:
            fresh = read_cache(owner)
            return fresh['entries'] if 0 <= _age(fresh) <= REUSE_SECONDS else None
        time.sleep(POLL_SECONDS)
    return None  # nothing rather than something outdated


@contextmanager
def _lock_now(name: str) -> Iterator[bool]:
    """Take the named lock without waiting. Yields False when another process holds it."""
    folder = state_dir()
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (folder / (name + '.lock')).open('a+b') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def _free_soon(name: str, seconds: float) -> bool:
    """True once the named lock is free, waiting at most `seconds` for a short job to finish."""
    deadline = time.monotonic() + seconds
    while True:
        with _lock_now(name) as free:
            if free:
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SECONDS)


def _read_seen() -> dict[str, dict[str, float]]:
    try:
        data = json.loads((state_dir() / SEEN_FILE).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _still_seen(rows: Any, now: float) -> dict[str, float]:
    if not isinstance(rows, dict):
        return {}
    return {mid: at for mid, at in rows.items() if isinstance(at, (int, float)) and 0 <= now - at < SEEN_SECONDS}


def seen_ids(session: str) -> set[str]:
    """Memories already shown in this chat lately, so the same lines are not repeated every message."""
    if not session:
        return set()
    return set(_still_seen(_read_seen().get(_name(session)), time.time()))


def mark_seen(session: str, ids: Iterable[str]) -> None:
    ids = list(ids)
    if not session or not ids:
        return
    with _lock_now('recall-seen') as mine:
        if not mine:
            return  # another message is writing it; worst case these lines are shown once more
        now = time.time()
        kept = {chat: rows for chat, old in _read_seen().items() if (rows := _still_seen(old, now))}
        kept[_name(session)] = {**kept.get(_name(session), {}), **{mid: now for mid in ids}}
        put_file(state_dir() / SEEN_FILE, json.dumps(kept).encode())


def session_of(data: dict[str, Any]) -> str:
    value = data.get('session_id') or data.get('conversation_id')
    return value if isinstance(value, str) else ''


def cloud_context(
    client: str, event: str, owner: str, data: dict[str, Any], *, budget: float = WAIT_BUDGET,
) -> dict[str, Any] | None:
    """Hook output carrying recalled memory for Apify storage, or None when there is nothing to add."""
    from .hooks import EVENT_NAMES, _workspace, context_output
    from .recall import recall_text, session_text, worth_recalling
    from .typed import typed_text

    expected = EVENT_NAMES.get(client, {}).get(event)
    if not expected or data.get('hook_event_name', expected) != expected or data.get('is_background_agent') is True:
        return None
    if context_output(client, event, 'x') is None:
        return None  # this tool's event cannot carry extra text
    prompt = typed_text(data.get('prompt'))  # look up by the owner's own words, never by text the app added
    if event == 'prompt' and not worth_recalling(prompt):
        return None
    entries = _entries(owner, budget)
    if not entries:
        return None
    _, scope = _workspace(data)
    session = session_of(data)
    if event == 'prompt':
        text, ids = recall_text(entries.values(), prompt[:MAX_QUERY_CHARS], scope, skip_ids=seen_ids(session))
    else:
        text, ids = session_text(entries.values(), scope)
    if not text:
        return None
    mark_seen(session, ids)
    return context_output(client, event, text)


def main() -> None:
    owner = json.load(sys.stdin)
    with _lock_now('recall-refresh') as mine:
        if not mine:
            return  # another helper is already renewing the copy
        if not _free_soon('account', ACCOUNT_WAIT):
            return  # a sign-in is taking long; waiting on here would keep later renewals out
        from .connector_auth import signed_in, token_for
        try:
            token = token_for(owner)
            asyncio.run(asyncio.wait_for(refresh(owner, token), REFRESH_SECONDS))
            if not signed_in(owner):
                forget(owner)  # signed out while the copy was being renewed: it must not stay behind
        except Exception:  # noqa: BLE001 - a failed renewal leaves the previous copy; the hook stays quiet
            pass


if __name__ == '__main__':
    main()
