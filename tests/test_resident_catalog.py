"""Rail's scoped text retrieval must survive the worker being cold."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))

from admission_fixture import admit_note
from deferred_writes import result_value
from memory_runtime import MemoryRuntime, markdown
from resource_broker import ResourceBroker
from resource_client import rpc


class ResidentCatalog(unittest.TestCase):
    def setUp(self):
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        self.home = Path(box.name)
        self.vault = self.home / 'vault'
        self.vault.mkdir()
        self.config = {'vault': str(self.vault), 'memory_models': True,
                       'model_cache': str(self.home / 'models'),
                       'memory_embedding_model': 'isolated-embedding',
                       'memory_reranker_model': 'isolated-reranker',
                       'resource_manager': {'enabled': True, 'idle_seconds': 30}}
        self.save_config()
        clean = patch.dict(os.environ, {'BRIDGE_SESSION_SCOPE': '', 'BRIDGE_BIND_PWD': '0',
                                        'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1'})
        clean.start()
        self.addCleanup(clean.stop)
        self.catalog = MemoryRuntime(self.vault, self.home/'state.sqlite', use_models=False,
                                     catalog_events=True)
        self.addCleanup(self.catalog.close)
        self.path = self.note('invoice', 'D:/rail', 'ORBIT uses a scoped transaction key.')
        self.note('private', 'D:/elsewhere', 'ORBIT information reserved for another scope.')
        self.catalog.catalog_reconcile()
        self.broker = ResourceBroker(self.home, self.config,
                                     worker_env={'ENGINEERING_MEMORY_CATALOG_EVENTS':'1'})
        self.broker.attach_context(self.catalog)
        self.addCleanup(self.broker.close)
        self.broker.start()
        self.query = {'method': 'engineering/runtime', 'id': 4,
                      'params': {'name': 'recall', 'args': ['ORBIT'],
                                 'kwargs': {'mode': 'text', 'scope': 'D:/rail', 'limit': 5,
                                            'page': 1, 'include_revision': True}}}
        self.rev = {'method': 'engineering/runtime', 'id': 5,
                    'params': {'name': 'query_revision', 'args': [], 'kwargs': {}}}

    def save_config(self):
        (self.home/'config.json').write_text(json.dumps(self.config), encoding='utf-8')

    def note(self, name, scope, body):
        path = self.vault / (name + '.md')
        path.write_text(markdown({'scope': scope, 'title': name, 'permalink': 'main/' + name}, body),
                        encoding='utf-8')
        admit_note(self.catalog, path)
        return path

    def test_cold_query_and_revision_do_not_spawn_a_worker_or_outlive_review(self):
        revision = result_value(rpc(self.home, self.rev))['revision']
        result = result_value(rpc(self.home, self.query))
        self.assertEqual(result['catalog_revision'], revision)
        self.assertEqual([row['permalink'] for row in result['results']], ['main/invoice'])
        self.assertIn('scoped transaction key', result['results'][0]['excerpt'])
        self.assertNotIn('reserved', json.dumps(result))
        self.assertEqual(self.broker.stats()['starts'], 0, 'Rail revived the model process')
        self.path.unlink()
        self.catalog.catalog_notify(self.path)
        current = result_value(rpc(self.home, self.query))
        self.assertEqual(current['results'], [])
        self.assertNotEqual(current['catalog_revision'], revision)
        self.assertEqual(self.broker.stats()['starts'], 0)

    def test_text_projection_and_revision_match_the_full_worker(self):
        result = result_value(rpc(self.home, self.query))
        self.query['params']['kwargs']['graph_hops'] = 2  # explicit default, general worker path
        worker_result = result_value(rpc(self.home, self.query))
        self.assertEqual(result, worker_result)
        self.assertEqual(self.broker.stats()['starts'], 1)
        self.query['params']['kwargs'].pop('graph_hops')
        # A future change of scope on the wire must not get the unrestricted internal path.
        denied = rpc(self.home, self.query, session={'session_id':'outside','scope':'D:/elsewhere'})
        self.assertTrue(denied['result']['isError'])
        self.assertNotIn('scoped transaction key', json.dumps(denied))

    def test_rebinding_after_a_successful_query_cannot_reuse_unbound_access(self):
        found = result_value(rpc(self.home, self.query))
        self.assertEqual(found['results'][0]['permalink'], 'main/invoice')
        self.config['session_scope'] = 'D:/elsewhere'
        self.save_config()
        denied = rpc(self.home, self.query)
        self.assertTrue(denied['result']['isError'])
        self.assertNotIn('scoped transaction key', json.dumps(denied))

    def test_cold_read_uses_last_committed_catalog_during_an_unrelated_write(self):
        self.catalog.catalog._index_pending()
        self.catalog.query_revision()
        self.catalog.db.execute('BEGIN IMMEDIATE')
        try:
            found = result_value(rpc(self.home, self.query, timeout=3))
            self.assertEqual([r['permalink'] for r in found['results']], ['main/invoice'])
            self.assertEqual(self.broker.stats()['starts'], 0)
        finally:
            self.catalog.db.rollback()
