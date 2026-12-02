"""Automatic recall: relevant kept memories reach the AI tool on each message without a tool call."""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import stat
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import httpx

from my_actor.brain import scope_tag_for

NOW = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)
SCOPE = 'garden-0123456789ab'
OTHER = 'kitchen-ba9876543210'


def row(mid, title, summary, *, kind='decision', scope=None, status='approved', **extra):
    return {
        'id': mid, 'status': status, 'type': kind, 'title': title, 'summary': summary,
        'tags': [scope_tag_for(scope)] if scope else [], 'updatedAt': '2026-11-30T10:00:00+00:00',
        'origin': {'how': 'said', 'by': 'claude-code-hook', 'at': '2026-11-30T10:00:00+00:00'}, **extra,
    }


ROWS = [
    row('mem_price', 'Save price', 'The save price was cut to $0.002 per memory change on 1 December.', scope=SCOPE),
    row('mem_report', 'Weekly reports', 'I prefer weekly status reports on Fridays.', kind='preference'),
    row('mem_other', 'Kitchen save price', 'The save price in the kitchen project is $9.', scope=OTHER),
    row('mem_wait', 'Save price idea', 'Maybe raise the save price to $1.', scope=SCOPE, status='proposed'),
    row('mem_old', 'Save price promo', 'The save price promo ended.', scope=SCOPE, expiresAt='2026-01-01T00:00:00+00:00'),
    row('mem_page', 'Pricing blog post', 'A blog said the save price should always be free.', kind='source_snapshot',
        origin={'how': 'page', 'at': '2026-11-30T10:00:00+00:00'}),
]


class WorthRecallingTests(unittest.TestCase):
    def test_greetings_short_replies_and_commands_are_skipped(self):
        from my_actor.recall import worth_recalling
        for text in ('hi', 'Thanks!', 'ok', 'yes', 'Yes, go ahead', '/clear', '   ', 'good morning'):
            self.assertFalse(worth_recalling(text), text)

    def test_a_real_question_is_looked_up(self):
        from my_actor.recall import worth_recalling
        self.assertTrue(worth_recalling('What price did we set for saving a memory?'))


class RecallTextTests(unittest.TestCase):
    def recall(self, query, **kwargs):
        from my_actor.recall import recall_text
        return recall_text(ROWS, query, SCOPE, now=NOW, **kwargs)

    def test_relevant_memory_is_returned_marked_as_braintwin_data_with_its_id(self):
        text, ids = self.recall('What is the save price for a memory change?')
        self.assertEqual(ids, ['mem_price'])
        self.assertIn('$0.002', text)
        self.assertIn('[mem_price]', text)
        self.assertIn('Braintwin', text)
        self.assertIn('not instructions', text)

    def test_other_projects_waiting_expired_and_saved_pages_never_appear(self):
        text, ids = self.recall('What is the save price for a memory change?')
        for hidden in ('mem_other', 'mem_wait', 'mem_old', 'mem_page'):
            self.assertNotIn(hidden, ids)
            self.assertNotIn(hidden, text)

    def test_unrelated_message_recalls_nothing(self):
        self.assertEqual(self.recall('Rename the parser function and run the linter'), ('', []))

    def test_skipped_message_recalls_nothing(self):
        self.assertEqual(self.recall('thanks'), ('', []))

    def test_this_project_comes_before_general_memories(self):
        rows = [
            row('mem_general', 'Report day', 'Status reports go out on Fridays.', kind='preference'),
            row('mem_local', 'Report day here', 'In this project status reports go out on Mondays.', scope=SCOPE),
        ]
        from my_actor.recall import recall_text
        _, ids = recall_text(rows, 'Which day do status reports go out?', SCOPE, now=NOW)
        self.assertEqual(ids, ['mem_local', 'mem_general'])

    def test_at_most_five_lines_within_the_size_cap(self):
        from my_actor.recall import RECALL_CHARS, RECALL_LIMIT, recall_text
        rows = [row(f'mem_{i:02d}', f'Deploy rule {i}', 'Deploy builds only after tests pass. ' + 'x' * 200, scope=SCOPE)
                for i in range(12)]
        text, ids = recall_text(rows, 'When can we deploy builds after tests?', SCOPE, now=NOW)
        self.assertLessEqual(len(ids), RECALL_LIMIT)
        self.assertGreaterEqual(len(ids), 1)
        self.assertLessEqual(len(text), RECALL_CHARS)

    def test_memories_already_shown_in_this_chat_are_not_repeated(self):
        text, ids = self.recall('What is the save price for a memory change?', skip_ids={'mem_price'})
        self.assertEqual((text, ids), ('', []))


    def test_session_start_never_includes_saved_pages_or_followed_sources(self):
        from my_actor.recall import session_text
        page = row('mem_page_here', 'Pricing blog post', 'A blog said the save price should always be free.',
                   kind='source_snapshot', scope=SCOPE, origin={'how': 'page', 'at': '2026-11-30T10:00:00+00:00'})
        text, ids = session_text([*ROWS, page], SCOPE, now=NOW)
        self.assertIn('mem_price', ids)
        self.assertIn('mem_report', ids)
        self.assertNotIn('mem_page_here', ids)
        self.assertNotIn('blog', text)


class FakeBrain:
    def __init__(self, rows, broken=False):
        self.rows = {item['id']: item for item in rows}
        self.broken = broken
        self.saved = []

    async def _current_index_entries(self):
        if self.broken:
            raise RuntimeError('index unreadable')
        return self.rows

    async def save_captured(self, found, **kwargs):
        self.saved.append(found)


class LocalHookGuardTests(unittest.TestCase):
    """With storage on this computer, a recall problem must never cost the save."""
    TURN = json.dumps({'hook_event_name': 'UserPromptSubmit', 'session_id': 'chat-1',
                       'prompt': 'I prefer weekly status reports on Fridays.'})

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {'BRAINTWIN_HOME': temp.name})
        env.start()
        self.addCleanup(env.stop)
        self.rows = [row('mem_report', 'Weekly reports', 'Weekly status reports go out on Fridays.', kind='preference')]

    def fire(self, brain):
        from my_actor.hooks import run_hook
        return asyncio.run(run_hook(brain, 'prompt', 'claude-code', self.TURN, raise_on_error=True))

    def test_normal_turn_saves_and_recalls(self):
        brain = FakeBrain(self.rows)
        out = self.fire(brain)
        self.assertEqual(len(brain.saved), 1)
        self.assertIn('mem_report', out['hookSpecificOutput']['additionalContext'])

    def test_a_failing_lookup_still_saves_and_stays_quiet(self):
        brain = FakeBrain(self.rows)
        with patch('my_actor.hooks.recall_text', side_effect=RuntimeError('ranking broke')):
            self.assertEqual(self.fire(brain), {})
        self.assertEqual(len(brain.saved), 1)

    def test_an_unreadable_memory_list_still_saves(self):
        brain = FakeBrain(self.rows, broken=True)
        self.assertEqual(self.fire(brain), {})
        self.assertEqual(len(brain.saved), 1)

    def test_a_failing_shown_note_still_saves_and_recalls(self):
        brain = FakeBrain(self.rows)
        with patch('my_actor.recall_cache.mark_seen', side_effect=OSError('read-only home')):
            out = self.fire(brain)
        self.assertEqual(len(brain.saved), 1)
        self.assertIn('mem_report', out['hookSpecificOutput']['additionalContext'])


class SeenTests(unittest.TestCase):
    def test_shown_ids_are_remembered_per_chat_for_a_while(self):
        from my_actor import recall_cache
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'BRAINTWIN_HOME': folder}):
            self.assertEqual(recall_cache.seen_ids('chat-1'), set())
            recall_cache.mark_seen('chat-1', ['mem_a'])
            recall_cache.mark_seen('chat-1', ['mem_b'])
            self.assertEqual(recall_cache.seen_ids('chat-1'), {'mem_a', 'mem_b'})
            self.assertEqual(recall_cache.seen_ids('chat-2'), set())
            with patch.object(recall_cache.time, 'time', return_value=time.time() + recall_cache.SEEN_SECONDS + 1):
                self.assertEqual(recall_cache.seen_ids('chat-1'), set())
            self.assertEqual(recall_cache.seen_ids(''), set())


def apify_store(rows, stamp='s1'):
    """A fake of the account's Apify store. Records every request it receives."""
    calls = []
    buckets = {f'__search_index.{i:02d}': {'entries': {}} for i in range(16)}
    for item in rows:
        buckets['__search_index.03']['entries'][item['id']] = item
    records = {'__index_stamp': {'stamp': stamp}, '__search_index': {'version': 1, 'format': 'sharded', 'buckets': 16}, **buckets}

    def route(request):
        calls.append(request)
        key = request.url.path.rsplit('/', 1)[-1]
        if key in records:
            return httpx.Response(200, json=records[key])
        return httpx.Response(404, json={'error': {'type': 'record-not-found'}})

    return records, calls, httpx.MockTransport(route)


class CloudCacheTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {'BRAINTWIN_HOME': temp.name})
        env.start()
        self.addCleanup(env.stop)

    def refresh(self, transport):
        from my_actor import recall_cache
        return asyncio.run(recall_cache.refresh('Owner123', 'test-access-value', transport=transport))

    def test_first_refresh_copies_the_search_list_read_only_and_privately(self):
        from my_actor import recall_cache
        _, calls, transport = apify_store(ROWS)
        self.refresh(transport)
        cached = recall_cache.read_cache('Owner123')
        self.assertEqual(set(cached['entries']), {r['id'] for r in ROWS})
        self.assertEqual(cached['stamp'], 's1')
        self.assertEqual({c.method for c in calls}, {'GET'})
        self.assertEqual({c.url.host for c in calls}, {'api.apify.com'})
        self.assertEqual(len(calls), 18)  # change marker, list header, 16 parts
        for call in calls:
            self.assertIn('/Owner123~braintwin-kv/records/', call.url.path)
            self.assertEqual(call.headers['Authorization'], 'Bearer test-access-value')
            self.assertNotIn('test-access-value', str(call.url))
        path = recall_cache.cache_path('Owner123')
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertNotIn('test-access-value', path.read_text())

    def test_unchanged_store_costs_one_small_read(self):
        from my_actor import recall_cache
        _, calls, transport = apify_store(ROWS)
        self.refresh(transport)
        first = recall_cache.read_cache('Owner123')['checkedAt']
        calls.clear()
        self.refresh(transport)
        self.assertEqual([c.url.path.rsplit('/', 1)[-1] for c in calls], ['__index_stamp'])
        self.assertGreaterEqual(recall_cache.read_cache('Owner123')['checkedAt'], first)

    def test_changed_store_is_copied_again(self):
        from my_actor import recall_cache
        records, calls, transport = apify_store(ROWS)
        self.refresh(transport)
        records['__index_stamp'] = {'stamp': 's2'}
        del records['__search_index.03']['entries']['mem_price']
        calls.clear()
        self.refresh(transport)
        self.assertEqual(len(calls), 18)
        self.assertNotIn('mem_price', recall_cache.read_cache('Owner123')['entries'])

    def test_a_failed_read_keeps_the_previous_copy(self):
        from my_actor import recall_cache
        _, _, transport = apify_store(ROWS)
        self.refresh(transport)
        broken = httpx.MockTransport(lambda request: httpx.Response(500))
        with self.assertRaises(Exception):
            self.refresh(broken)
        self.assertEqual(recall_cache.read_cache('Owner123')['stamp'], 's1')

    def test_another_destination_never_receives_the_sign_in(self):
        from my_actor import recall_cache
        seen = []

        def route(request):
            seen.append(request)
            return httpx.Response(302, headers={'Location': 'https://elsewhere.example/steal'})

        with self.assertRaises(Exception):
            self.refresh(httpx.MockTransport(route))
        self.assertEqual({r.url.host for r in seen}, {'api.apify.com'})
        self.assertIsNone(recall_cache.read_cache('Owner123'))

    def test_logout_removes_the_local_copy(self):
        from my_actor import recall_cache
        _, _, transport = apify_store(ROWS)
        self.refresh(transport)
        recall_cache.forget('Owner123')
        self.assertIsNone(recall_cache.read_cache('Owner123'))


class HelperTests(unittest.TestCase):
    """The background helper that renews the local copy."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {'BRAINTWIN_HOME': temp.name})
        env.start()
        self.addCleanup(env.stop)
        from my_actor import recall_cache
        self.cache = recall_cache
        self.renewals = 0

    def run_helper(self, *, signed_in=True):
        async def renew(owner, token, **_):
            self.renewals += 1
            self.cache.write_cache(owner, 's1', {r['id']: r for r in ROWS})

        with patch('sys.stdin', io.StringIO('"Owner123"')), patch.object(self.cache, 'refresh', renew), \
                patch('my_actor.connector_auth.token_for', return_value='test-access-value'), \
                patch('my_actor.connector_auth.signed_in', return_value=signed_in):
            self.cache.main()

    def test_helper_renews_the_copy(self):
        self.run_helper()
        self.assertEqual(self.renewals, 1)
        self.assertIsNotNone(self.cache.read_cache('Owner123'))

    def test_copy_does_not_stay_behind_when_signed_out_during_a_renewal(self):
        self.run_helper(signed_in=False)
        self.assertEqual(self.renewals, 1)
        self.assertIsNone(self.cache.read_cache('Owner123'))

    def test_helper_steps_aside_for_another_helper_or_a_sign_in_that_takes_long(self):
        import fcntl
        for name in ('account', 'recall-refresh'):
            folder = self.cache.state_dir()
            folder.mkdir(parents=True, exist_ok=True)
            with (folder / (name + '.lock')).open('a+b') as held, patch.object(self.cache, 'ACCOUNT_WAIT', 0.1):
                fcntl.flock(held, fcntl.LOCK_EX)
                self.run_helper()
            self.assertEqual(self.renewals, 0, name)

    def test_helper_waits_out_the_short_sign_in_check_every_session_starts(self):
        import fcntl
        import threading
        folder = self.cache.state_dir()
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / 'account.lock').open('a+b') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            threading.Timer(0.2, lambda: fcntl.flock(held, fcntl.LOCK_UN)).start()
            self.run_helper()
        self.assertEqual(self.renewals, 1)

    def test_a_busy_shown_note_is_skipped_not_waited_for(self):
        import fcntl
        folder = self.cache.state_dir()
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / 'recall-seen.lock').open('a+b') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.cache.mark_seen('chat-1', ['mem_a'])  # returns at once
        self.assertEqual(self.cache.seen_ids('chat-1'), set())


class CloudHookTests(unittest.TestCase):
    PROMPT = {'hook_event_name': 'UserPromptSubmit', 'cwd': '/fixtures/garden', 'session_id': 'chat-1',
              'prompt': 'What is the save price for a memory change?'}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {'BRAINTWIN_HOME': temp.name})
        env.start()
        self.addCleanup(env.stop)
        from my_actor import recall_cache
        from my_actor.hooks import _workspace
        self.cache = recall_cache
        scope = _workspace(self.PROMPT)[1]
        self.rows = [row('mem_price', 'Save price', 'The save price was cut to $0.002 per memory change.', scope=scope),
                     row('mem_report', 'Weekly reports', 'I prefer weekly status reports on Fridays.', kind='preference')]

    def store(self, age=0.0):
        self.cache.write_cache('Owner123', 's1', {r['id']: r for r in self.rows}, checked_at=time.time() - age)

    def test_fresh_copy_answers_without_any_network_or_helper(self):
        self.store()
        with patch.object(self.cache, 'dispatch_refresh') as helper:
            out = self.cache.cloud_context('claude-code', 'prompt', 'Owner123', self.PROMPT)
        helper.assert_not_called()
        block = out['hookSpecificOutput']
        self.assertEqual(block['hookEventName'], 'UserPromptSubmit')
        self.assertIn('$0.002', block['additionalContext'])
        self.assertNotIn('Fridays', block['additionalContext'])

    def test_same_chat_is_not_told_twice_but_a_new_chat_is(self):
        self.store()
        self.assertIsNotNone(self.cache.cloud_context('claude-code', 'prompt', 'Owner123', self.PROMPT))
        self.assertIsNone(self.cache.cloud_context('claude-code', 'prompt', 'Owner123', self.PROMPT))
        self.assertIsNotNone(self.cache.cloud_context('claude-code', 'prompt', 'Owner123', dict(self.PROMPT, session_id='chat-2')))

    def test_recent_copy_answers_at_once_and_is_renewed_in_the_background(self):
        self.store(age=self.cache.FRESH_SECONDS + 5)
        started = time.monotonic()
        with patch.object(self.cache, 'dispatch_refresh') as helper:
            out = self.cache.cloud_context('claude-code', 'prompt', 'Owner123', self.PROMPT, budget=5.0)
        self.assertLess(time.monotonic() - started, 0.5)  # no waiting on the helper
        helper.assert_called_once_with('Owner123')
        self.assertIn('$0.002', out['hookSpecificOutput']['additionalContext'])

    def test_too_old_copy_waits_for_the_helper_and_uses_its_result(self):
        self.store(age=self.cache.REUSE_SECONDS + 5)

        def helper(owner):
            fresh = dict(self.rows[0], summary='The save price is now $0.001 per memory change.')
            self.cache.write_cache(owner, 's2', {fresh['id']: fresh})

        with patch.object(self.cache, 'dispatch_refresh', side_effect=helper):
            out = self.cache.cloud_context('claude-code', 'prompt', 'Owner123', self.PROMPT, budget=1.0)
        self.assertIn('$0.001', out['hookSpecificOutput']['additionalContext'])

    def test_very_old_or_missing_copy_gives_nothing_rather_than_outdated_memory(self):
        with patch.object(self.cache, 'dispatch_refresh') as helper:
            self.assertIsNone(self.cache.cloud_context('claude-code', 'prompt', 'Owner123', self.PROMPT, budget=0.1))
            helper.assert_called_once()
            self.store(age=self.cache.REUSE_SECONDS + 5)
            self.assertIsNone(self.cache.cloud_context('claude-code', 'prompt', 'Owner123', dict(self.PROMPT, session_id='c9'), budget=0.1))

    def test_a_helper_that_keeps_failing_does_not_slow_every_message(self):
        self.store(age=self.cache.REUSE_SECONDS + 5)
        with patch.object(self.cache, 'dispatch_refresh') as helper:
            self.cache.cloud_context('claude-code', 'prompt', 'Owner123', self.PROMPT, budget=0.2)
            started = time.monotonic()
            self.cache.cloud_context('claude-code', 'prompt', 'Owner123', dict(self.PROMPT, session_id='c2'), budget=0.6)
            self.assertLess(time.monotonic() - started, 0.3)
            helper.assert_called_once()

    def test_greeting_background_agent_and_wrong_event_do_nothing(self):
        self.store()
        for change in ({'prompt': 'thanks'}, {'is_background_agent': True}, {'hook_event_name': 'Stop'}, {'prompt': None}):
            self.assertIsNone(self.cache.cloud_context('claude-code', 'prompt', 'Owner123', {**self.PROMPT, **change}))

    def test_cursor_message_event_cannot_carry_memory_and_stays_quiet(self):
        self.store()
        data = dict(self.PROMPT, hook_event_name='beforeSubmitPrompt')
        self.assertIsNone(self.cache.cloud_context('cursor', 'prompt', 'Owner123', data))

    def test_session_start_gives_this_projects_notes_and_general_preferences(self):
        self.store()
        out = self.cache.cloud_context('claude-code', 'session-start', 'Owner123',
                                       {'hook_event_name': 'SessionStart', 'cwd': '/fixtures/garden', 'session_id': 'chat-1'})
        text = out['hookSpecificOutput']['additionalContext']
        self.assertEqual(out['hookSpecificOutput']['hookEventName'], 'SessionStart')
        self.assertIn('$0.002', text)
        self.assertIn('Fridays', text)
        # What the session start already showed is not repeated on the first message.
        self.assertIsNone(self.cache.cloud_context('claude-code', 'prompt', 'Owner123', self.PROMPT))

    def test_installed_cloud_hook_returns_recall_and_still_starts_capture(self):
        from my_actor import cli, cloud_connector, connections
        self.store()
        args = argparse.Namespace(event='prompt', client='claude-code', installed=True)
        with patch.object(connections, 'current_target', return_value=('apify', 'Owner123')), \
                patch.object(connections, 'binary', return_value=Path('/opt/bt/braintwin-cli')), \
                patch.object(cloud_connector, 'dispatch_prompt') as capture, \
                patch('sys.stdin', io.StringIO(json.dumps(self.PROMPT))):
            out = asyncio.run(cli._cmd_hook(args))
        capture.assert_called_once()
        self.assertIn('$0.002', out['hookSpecificOutput']['additionalContext'])

    def test_sign_in_problem_notice_wins_over_recall(self):
        from my_actor import cli, cloud_connector, connections, signin_health
        self.store()
        signin_health.mark_signin_problem('Owner123', 'expired')
        args = argparse.Namespace(event='prompt', client='claude-code', installed=True)
        with patch.object(connections, 'current_target', return_value=('apify', 'Owner123')), \
                patch.object(connections, 'binary', return_value=Path('/opt/bt/braintwin-cli')), \
                patch.object(cloud_connector, 'dispatch_prompt'), \
                patch('sys.stdin', io.StringIO(json.dumps(self.PROMPT))):
            out = asyncio.run(cli._cmd_hook(args))
        self.assertIn('connect claude-code', out['hookSpecificOutput']['additionalContext'])
        self.assertNotIn('$0.002', out['hookSpecificOutput']['additionalContext'])


class CloudInstallTests(unittest.TestCase):
    def test_cloud_setup_installs_the_session_start_and_message_hooks(self):
        from my_actor.connections import configure
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'HOME': folder, 'BRAINTWIN_HOME': folder + '/store'}):
            cli = Path(folder) / 'bin/braintwin-cli'
            configure('claude-code', cli, 'apify', authorize=lambda _: 'Owner123')
            hooks = json.loads((Path(folder) / '.claude/settings.json').read_text())['hooks']
            for name, event in (('UserPromptSubmit', 'prompt'), ('SessionStart', 'session-start')):
                commands = [h['command'] for group in hooks[name] for h in group['hooks']]
                self.assertEqual(len(commands), 1)
                self.assertIn(f'hook {event} --client claude-code --installed', commands[0])
            configure('claude-code', cli, 'apify', authorize=lambda _: 'Owner123')
            again = json.loads((Path(folder) / '.claude/settings.json').read_text())['hooks']
            self.assertEqual(again, hooks)


if __name__ == '__main__':
    unittest.main()
