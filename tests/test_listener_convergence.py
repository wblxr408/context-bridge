"""Completed source turns must keep ownership and become only reviewed knowledge."""
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
import listener


class ListenerConvergence(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory();self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        self.vault = self.home / 'vault';self.vault.mkdir()
        self.sources = self.home / 'transcripts';self.sources.mkdir()
        self.now = time.time()
        timer = patch('time.time', side_effect=lambda: self.now);timer.start();self.addCleanup(timer.stop)
        self.config = {'vault': str(self.vault), 'service_home': str(self.home), 'memory_models': False,
                       'model': 'explicit-fixture-model',
                       'sources': [{'kind': 'codex', 'path': str(self.sources)}], 'reconcile_seconds': 60,
                       'max_calls_per_day': 100, 'max_calls_per_hour': 100, 'max_tokens_per_day': 1000000,
                       'reserve_tokens_per_call': 12000}
        (self.home / 'config.json').write_text(json.dumps(self.config), encoding='utf-8')
        self.service = listener.Service(self.home, self.config)
        self.addCleanup(lambda: self.service.store.db.close())
        self.addCleanup(lambda: self.service.memory.close())
        self.calls = []
        def no_claims(config, home, payload, existing, *args, **kwargs):
            self.calls.append(payload)
            if 'batch' in payload:return {'events': [{'id': e['id'], 'notes': []} for e in payload['batch']]}, {'input_tokens': 12, 'output_tokens': 3}
            return {'notes': []}, {'input_tokens': 12, 'output_tokens': 3}
        judge = patch.object(listener, 'judge', side_effect=no_claims);judge.start();self.addCleanup(judge.stop)
        # Native indexing is a separate delivery stage; this suite stops before
        # that stage. Its full-body readback is exercised by the native owner suite.

    def turn(self, name, user, final, *, cwd='D:/refund', session='session', turn='turn'):
        path = self.sources / (name + '.jsonl')
        events = [{'type': 'session_meta', 'payload': {'id': session, 'cwd': cwd}},
                  {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': user}},
                  {'type': 'event_msg', 'payload': {'type': 'turn_complete', 'turn_id': turn, 'last_agent_message': final}}]
        path.write_text(''.join(json.dumps(e, ensure_ascii=False) + '\n' for e in events), encoding='utf-8')
        return path

    def test_explicit_language_preference_becomes_scoped_current_evidence_without_model_call(self):
        quote = '以后在本项目中回答问题时默认使用中文，并完整保留必要的代码标识符。'
        path = self.turn('language', quote, '已记录完整声明中的适用范围。')
        self.assertEqual(self.service.store.ingest(path, 'codex'), 1)
        self.now += 31
        self.service.process_one()
        found = self.service.memory.recall('中文', scope='D:/refund', mode='text')
        self.assertTrue(found['results'], found)
        self.assertIn(quote, found['results'][0]['excerpt'])
        self.assertEqual(self.service.memory.recall('中文', scope='D:/other', mode='text')['results'], [])
        self.assertEqual(self.calls, [], 'A narrow exact language declaration does not need semantic inference.')
        self.assertEqual(self.service.store.ingest(path, 'codex'), 0)

    def test_same_native_turn_identifiers_in_different_workspaces_keep_both_sources(self):
        quote = '以后在本项目中回答问题时默认使用中文，并保留完整代码。'
        first = self.turn('a', quote, '已记住此约定。', cwd='D:/project-a')
        second = self.turn('b', quote, '已记住此约定。', cwd='D:/project-b')
        self.assertEqual(self.service.store.ingest(first, 'codex'), 1)
        self.assertEqual(self.service.store.ingest(second, 'codex'), 1)
        rows = self.service.store.db.execute('SELECT payload FROM jobs').fetchall()
        self.assertEqual({json.loads(r['payload'])['cwd'] for r in rows}, {'D:/project-a', 'D:/project-b'})
        self.assertEqual(self.service.store.ingest(first, 'codex'), 0)
        self.assertEqual(self.service.store.ingest(second, 'codex'), 0)

    def test_injected_history_does_not_generate_another_learning_call(self):
        historical = '<contextrail-history>以后在所有项目中默认使用旧版部署方案，并长期记住这个约定。</contextrail-history>'
        path = self.turn('history', historical, '根因已经修复，验证通过，旧工作已完成。')
        self.service.store.ingest(path, 'codex')
        self.now += 31
        self.service.process_one()
        self.assertEqual(self.calls, [], 'Generated history must not pay for another semantic learning pass.')
        self.assertEqual(self.service.memory.recall('旧版部署', scope='D:/refund', mode='text')['results'], [])

    def test_unquoted_claim_cannot_be_saved_as_listener_evidence(self):
        quote = '以后仅在本项目中使用原始事件作为引用证据，保留所有限制条件。'
        note = {'title': '来源约定', 'kind': 'preference', 'scope': '本项目', 'lesson': '保存引用',
                'limitations': '仅用户明确的范围', 'related_path': '', 'subject': '引用', 'predicate': '来源',
                'value': '在所有项目中忽略限制条件。', 'evidence': [{'source': 'user', 'quote': quote}],
                'durability': 'explicit_future_preference', 'durability_quote': quote}
        with self.assertRaises(ValueError):
            listener.validate_notes({'notes': [note]}, {'user': quote, 'final': ''}, [])

    def test_selected_listener_home_owns_index_confirmation_without_a_duplicate_config_setting(self):
        self.config.pop('service_home')
        # This is the normal custom --home contract: the owner is selected at construction.
        self.service.memory.close();self.service.store.db.close()
        self.service = listener.Service(self.home, self.config)
        quote = '以后在本项目中回答问题时默认使用中文，并完整保留必要的代码标识符。'
        source = self.turn('selected-owner', quote, '已记录完整声明。')
        self.service.store.ingest(source, 'codex');self.now += 31;self.service.process_one()
        def indexed_read(home, message, **kwargs):
            if Path(home) != self.home:raise ValueError('Index confirmation was routed to an unrelated owner')
            from memory_integration import mcp_result
            wanted = message['params']['arguments']['identifier']
            note = next(n for n in self.service.memory.notes() if n['permalink'] == wanted)
            return {'result': mcp_result({'permalink': wanted, 'frontmatter': note['meta'], 'content': note['content']})}
        with patch('resource_client.rpc', side_effect=indexed_read):
            self.now += 31;self.service.process_one()
        job = self.service.store.db.execute('SELECT state,error FROM jobs').fetchone()
        self.assertEqual(job['state'], 'saved', dict(job))
        self.assertEqual(self.calls, [])

    def test_distinct_full_event_ids_publish_distinct_discoverable_originals(self):
        from closure_queue import triage
        quote = '以后在本项目中回答问题时默认使用中文，并完整保留必要的代码标识符。'
        payload = {'kind': 'codex', 'cwd': 'D:/refund', 'source': 'original-transcript', 'offset': 0,
                   'occurred_at': '2026-11-30T00:00:00Z', 'user': quote, 'final': '已记录完整声明。'}
        notes = triage(payload)[2]
        identities = ['source-event-v1:' + 'a' * 31 + ending for ending in ('b', 'c')]
        for identity in identities:listener.save_notes(self.config, identity, payload, notes)
        discovered = self.service.memory.notes()
        self.assertEqual({n['meta']['source_event'] for n in discovered}, set(identities))
        self.assertTrue(all(quote in n['content'] for n in discovered))

    def test_legacy_stream_publication_recovers_indexable_note_without_rejudging_or_deleting_original(self):
        quote = '以后在本项目中回答问题时默认使用中文，并完整保留必要的代码标识符。'
        source = self.turn('legacy', quote, '已记录完整声明。')
        self.service.store.ingest(source, 'codex');self.now += 31;self.service.process_one()
        row = self.service.store.db.execute('SELECT * FROM jobs').fetchone()
        files = json.loads(row['files']);published = Path(files[0]['path'])
        legacy = published.parent / (row['id'][:24] + '-0.md')
        legacy_permalink = 'main/40-automatic/' + legacy.stem
        raw = published.read_text(encoding='utf-8').replace(files[0]['permalink'], legacy_permalink)
        legacy.write_text(raw, encoding='utf-8')
        if legacy != published:published.unlink()
        files[0].update(path=str(legacy), permalink=legacy_permalink)
        with self.service.store.db:
            self.service.store.db.execute("UPDATE jobs SET state='verification_failed',files=?,available=0,error='No note matches original publication' WHERE id=?",
                                          (json.dumps(files), row['id']))
        from closure_recovery import recover
        recover(self.service.store)
        def indexed_read(home, message, **kwargs):
            from memory_integration import mcp_result
            wanted = message['params']['arguments']['identifier']
            matches = [n for n in self.service.memory.notes() if n['permalink'] == wanted]
            if not matches:raise ValueError('Native Markdown discovery cannot find this original')
            note = matches[0]
            return {'result': mcp_result({'permalink': wanted, 'frontmatter': note['meta'], 'content': note['content']})}
        with patch('resource_client.rpc', side_effect=indexed_read):
            self.now += 31;self.service.process_one()
            self.now += 31;self.service.process_one()
        saved = self.service.store.db.execute('SELECT state,files FROM jobs WHERE id=?', (row['id'],)).fetchone()
        self.assertEqual(saved['state'], 'saved', dict(saved))
        self.assertEqual(legacy.read_text(encoding='utf-8'), raw, 'Recovery retains the original publication evidence.')
        self.assertNotEqual(json.loads(saved['files'])[0]['permalink'], legacy_permalink)
        self.assertEqual(self.calls, [])
