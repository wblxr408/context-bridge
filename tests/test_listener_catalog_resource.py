"""Watch actual notes and consume them through the existing bounded worker."""
import json
import os
import time
import unittest
from unittest.mock import patch

import test_listener_catalog as fixture
from admission_fixture import admit_note
from memory_runtime import markdown
from resource_client import RemoteRuntime
from resource_client import rpc
from deferred_writes import result_value
from model_synthesis import budget_report
import test_listener_convergence as source_fixture


class ListenerCatalogResource(unittest.TestCase):
    start = fixture.ListenerCatalog.start
    stop = fixture.ListenerCatalog.stop
    note = fixture.ListenerCatalog.note

    def setUp(self):
        fixture.ListenerCatalog.setUp(self)
        self.config.update(service_home=str(self.home), model_cache=str(self.home / 'models'),
                           resource_manager={'enabled': True, 'request_seconds': 45})
        (self.home / 'config.json').write_text(json.dumps(self.config), encoding='utf-8')
        native = self.home / 'native';native.mkdir()
        (native / 'config.json').write_text(json.dumps({'projects': {'main': {'path': str(self.vault)}},
            'default_project': 'main', 'semantic_search_enabled': False, 'reranker_enabled': False,
            'sync_changes': True, 'logfire_enabled': False, 'logfire_send_to_logfire': False}), encoding='utf-8')
        environment = patch.dict(os.environ, {'ENGINEERING_MEMORY_HOME': str(self.home),
            'BASIC_MEMORY_CONFIG_DIR': str(native), 'BASIC_MEMORY_HOME': str(self.vault),
            'BASIC_MEMORY_AUTO_UPDATE': 'false', 'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1'})
        environment.start();self.addCleanup(environment.stop)
        # Basic Memory treats this inherited pytest marker as a request to
        # disable the native file watcher, even with sync_changes enabled.
        # Keep the worker on the temporary registry and exercise real indexing.
        os.environ.pop('PYTEST_CURRENT_TEST', None)
        self.remote = RemoteRuntime(self.home);self.addCleanup(self.remote.close)
        self.addCleanup(self.stop)

    def recall(self, expected):
        deadline = time.monotonic() + 7;rows = []
        while time.monotonic() < deadline:
            rows = self.remote.recall('ORBIT', scope='D:/catalog', mode='text')['results']
            if {r['permalink'] for r in rows} == set(expected):return rows
            time.sleep(.04)
        self.assertEqual({r['permalink'] for r in rows}, set(expected), rows)

    def test_cold_rail_text_and_revision_survive_unavailable_native_discovery(self):
        # Cold catalog queries have a four-second caller budget. A blocked or
        # unavailable native MCP child must not hide the already reviewed note.
        self.config['basic_memory_server'] = str(self.home / 'offline' / 'basic-memory.exe')
        (self.home / 'config.json').write_text(json.dumps(self.config), encoding='utf-8')
        self.note('cold.md', 'ORBIT cold payment requires its original transaction key.')
        self.start()
        query = {'jsonrpc':'2.0', 'id':3, 'method':'engineering/runtime',
                 'params':{'name':'recall','args':['ORBIT'],
                           'kwargs':{'mode':'text','scope':'D:/catalog','limit':5,
                                     'page':1,'include_revision':True}}}
        try:
            found = result_value(rpc(self.home, query, timeout=4))
        except (RuntimeError, OSError) as error:
            self.fail(f'No cold text result within the Rail deadline ({type(error).__name__})')
        self.assertEqual([r['permalink'] for r in found['results']], ['main/cold'])
        self.assertEqual(found['catalog_revision'], self.remote.query_revision()['revision'])
        foreign = rpc(self.home, query, timeout=4, session={'session_id':'other','scope':'D:/other'})
        self.assertTrue(foreign['result']['isError'])
        self.assertNotIn('original transaction key', json.dumps(foreign))

    def test_watched_sources_reach_shared_worker_and_replacement_needs_new_review(self):
        self.start();self.recall([])
        path = self.note('refund.md', 'ORBIT refunds require a stable original business key.')
        rows = self.recall(['main/refund'])
        self.assertIn('stable original business key', rows[0]['excerpt'])
        self.assertEqual(self.remote.recall('ORBIT', scope='D:/unrelated', mode='text')['results'], [])
        path.write_text(markdown({'scope': 'D:/catalog', 'title': 'replacement', 'permalink': 'main/refund'},
                                 'ORBIT replacement requires a reviewed reconciliation key.'), encoding='utf-8')
        self.recall([])
        admit_note(self.reader, path)
        self.assertIn('reviewed reconciliation key', self.recall(['main/refund'])[0]['excerpt'])
        path.unlink();self.recall([])

    def test_completed_native_turn_reaches_saved_index_and_scoped_recall_without_model_call(self):
        self.start()
        self.sources = self.transcripts
        quote = '以后在本项目中回答问题时默认使用中文，并完整保留必要的代码标识符。'
        source_fixture.ListenerConvergence.turn(self, 'native-language', quote,
            '已记录完整原始声明和适用范围。', cwd='D:/catalog', session='native-catalog', turn='language')
        deadline = time.monotonic() + 40;row = None
        while time.monotonic() < deadline:
            row = self.reader.db.execute("SELECT id,state,files,error FROM jobs WHERE json_extract(payload,'$.kind')='codex'").fetchone()
            if row and row['state'] == 'saved':break
            if self.errors:raise self.errors[0]
            time.sleep(.1)
        self.assertIsNotNone(row, 'The actual transcript event never reached the existing queue')
        self.assertEqual(row['state'], 'saved', dict(row))
        files = json.loads(row['files']);self.assertTrue(files)
        read = {'jsonrpc': '2.0', 'id': 'original-read', 'method': 'tools/call',
            'params': {'name': 'bm_read', 'arguments': {'identifier': files[0]['permalink'], 'project': 'main',
                                                      'include_frontmatter': True, 'output_format': 'json'}}}
        unbound = rpc(self.home, read)['result']['structuredContent']['result']
        self.assertEqual(unbound['error_code'], 'scope_unbound')
        outside = rpc(self.home, read, session={'session_id': 'other', 'scope': 'D:/other'})
        self.assertTrue(outside['result']['isError'])
        self.assertNotIn(quote, json.dumps(outside, ensure_ascii=False))
        original = result_value(rpc(self.home, read, session={'session_id': 'catalog', 'scope': 'D:/catalog'}))
        self.assertIn(quote, original['content'])
        self.assertEqual(original['frontmatter']['source_event'], row['id'])
        found = self.remote.recall('中文', scope='D:/catalog', mode='text')['results']
        self.assertTrue(found);self.assertIn(quote, found[0]['excerpt'])
        self.assertEqual(self.remote.recall('中文', scope='D:/other', mode='text')['results'], [])
        self.assertEqual(budget_report(self.reader.db, self.config)['charged_calls'], 0)

    def test_remote_capture_reuses_exact_old_evidence_and_limits_new_sources(self):
        from memory_integration import capture_claims
        from memory_runtime import parse_note
        from pathlib import Path

        self.start()
        quote = "以后在这个项目里提供中文答复，保留原始代码标识符。"
        final = "已记录，仅本轮讨论的附注无需长期保存。"
        payload = {"user": quote, "final": final, "cwd": "D:/catalog"}
        note = {"kind": "preference", "subject": "项目答复", "predicate": "语言", "value": quote,
                "evidence": [{"source": "user", "quote": quote}]}
        full = {**note, "evidence": [*note["evidence"], {"source": "final", "quote": final}]}
        first = capture_claims(self.remote, "language-legacy", payload, [full])
        retried = capture_claims(self.remote, "language-legacy", payload, [note])
        self.assertFalse(first["duplicate"])
        self.assertTrue(retried["duplicate"])
        self.assertEqual(first["source"], retried["source"])
        old = parse_note(Path(first["source"]), self.vault)
        self.assertEqual(old["meta"]["memory_payload"]["sources"], {"user": quote, "final": final})
        current = capture_claims(self.remote, "language-current", payload, [note])
        fresh = parse_note(Path(current["source"]), self.vault)
        self.assertEqual(fresh["meta"]["memory_payload"]["sources"], {"user": quote, "final": ""})
        with self.assertRaises(RuntimeError):
            capture_claims(self.remote, "language-current", payload, [{**note, "predicate": "工作区"}])
        self.assertEqual(parse_note(Path(current["source"]), self.vault)["meta"], fresh["meta"])
