"""Actual native saves and source-bound retrieval through one Windows worker owner.

ENGINEERING_TEST_APP_ROOT selects the installed baseline or candidate, allowing
the same business contract to be checked before source convergence.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, os.environ.get('ENGINEERING_TEST_APP_ROOT', str(ROOT / 'app')))
from resource_broker import ResourceBroker
from deferred_writes import result_value
from memory_runtime import MemoryRuntime, markdown
from admission_fixture import admit_note


class ResourceBusiness(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name);self.vault = self.home / 'vault';self.vault.mkdir()
        native = self.home / 'native';native.mkdir()
        self.config = {'vault': str(self.vault), 'memory_models': False, 'model_cache': str(self.home / 'models'),
                       'resource_manager': {'enabled': True, 'request_seconds': 45}}
        (self.home / 'config.json').write_text(json.dumps(self.config), encoding='utf-8')
        (native / 'config.json').write_text(json.dumps({'projects': {'main': {'path': str(self.vault)}},
            'default_project': 'main', 'semantic_search_enabled': False, 'reranker_enabled': False,
            'sync_changes': True, 'logfire_enabled': False, 'logfire_send_to_logfire': False}), encoding='utf-8')
        environment = patch.dict(os.environ, {'ENGINEERING_MEMORY_HOME': str(self.home),
            'BRIDGE_SESSION_SCOPE': '', 'BRIDGE_BIND_PWD': '0',
            'BASIC_MEMORY_CONFIG_DIR': str(native), 'BASIC_MEMORY_HOME': str(self.vault),
            'BASIC_MEMORY_AUTO_UPDATE': 'false', 'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1'})
        environment.start();self.addCleanup(environment.stop)
        self.memory = MemoryRuntime(self.vault, self.home / 'state.sqlite', use_models=False)
        self.addCleanup(self.memory.close)
        self.owner = ResourceBroker(self.home, self.config);self.addCleanup(self.owner.close)

    def request(self, name, arguments, key='test-write'):
        return {'jsonrpc': '2.0', 'id': 'consumer', 'method': 'tools/call',
                'params': {'name': name, 'arguments': arguments}, '_engineering_request_key': key}

    def execute(self, message):
        # The connection owns the binding. The tool's scope argument cannot
        # authorize access on its own, including after the worker restarts.
        return self.owner.execute(message, session={'session_id': 'refund-client', 'scope': 'D:/refund'})

    def test_unbound_connection_cannot_read_or_recall_by_supplying_tool_arguments(self):
        for name, arguments in (
            ('bm_read', {'identifier': 'acceptance/refund', 'project': 'main', 'output_format': 'json'}),
            ('memory_recall', {'query': 'ORBIT', 'scope': 'D:/refund', 'mode': 'text'}),
        ):
            with self.subTest(tool=name):
                response = self.owner.execute(self.request(name, arguments),
                                              session={'session_id': 'unbound-client', 'scope': None})
                with self.assertRaises(RuntimeError) as denied:
                    result_value(response)
                error = json.loads(str(denied.exception))
                self.assertEqual(error['error_code'], 'scope_unbound')
                self.assertEqual(error['results'], [])

    def write(self, body='ORBIT has one business effect.'):
        message = self.request('bm_write', {'title': 'Refund', 'directory': 'acceptance', 'content': body,
            'metadata': {'scope': 'D:/refund'}, 'project': 'main', 'output_format': 'json'})
        return message, result_value(self.execute(message))

    def read(self):
        return result_value(self.execute(self.request('bm_read', {
            'identifier': 'acceptance/refund', 'project': 'main', 'output_format': 'json'})))

    def test_unwatched_owner_does_not_inherit_another_owners_event_mode(self):
        with patch.dict(os.environ, {'ENGINEERING_MEMORY_CATALOG_EVENTS': '1'}):
            first = result_value(self.execute(self.request('memory_recall', {
                'query': 'ORBIT', 'scope': 'D:/refund', 'mode': 'text'})))
        self.assertEqual(first['results'], [])
        path = self.vault / 'external.md'
        path.write_text(markdown({'scope': 'D:/refund', 'permalink': 'main/external'},
                                 'ORBIT external updates remain visible without a watcher.'), encoding='utf-8')
        admit_note(self.memory, path)
        found = result_value(self.execute(self.request('memory_recall', {
            'query': 'ORBIT', 'scope': 'D:/refund', 'mode': 'text'})))
        self.assertEqual([r['permalink'] for r in found['results']], ['main/external'])

    def test_queued_save_is_not_current_until_review_and_duplicate_transport_has_one_effect(self):
        message, receipt = self.write()
        self.assertEqual(receipt['state'], 'queued');self.assertFalse(receipt['saved'])
        replay = result_value(self.execute(message))
        self.assertEqual(replay['write_id'], receipt['write_id'])
        self.assertTrue(self.owner.drain_write())
        saved = self.owner.writes.status(receipt['write_id'])
        self.assertTrue(saved['saved'], saved)
        original = self.read();self.assertIn('one business effect', original['content'])
        self.assertFalse(original['governance']['usable_as_current'])
        admit_note(self.memory, self.vault / original['file_path'].removeprefix('main/'))
        found = result_value(self.execute(self.request('memory_recall', {
            'query': 'ORBIT', 'scope': 'D:/refund', 'mode': 'text'})))
        self.assertEqual(len(found['results']), 1)
        self.assertIn('one business effect', found['results'][0]['excerpt'])
        replay = result_value(self.execute(message))
        self.assertEqual(replay['write_id'], receipt['write_id']);self.assertTrue(replay['saved'])
        self.assertFalse(self.owner.drain_write())
        self.assertEqual(self.read()['content'], original['content'])

    def test_delayed_title_edit_precedes_permalink_edit_and_retry_appends_once(self):
        self.write('Refund history.')
        self.assertTrue(self.owner.drain_write())
        def append(identifier, text, key):
            return self.request('bm_edit', {'identifier': identifier, 'command': 'append',
                                'content': text, 'project': 'main', 'output_format': 'json'}, key=key)

        first = append('Refund', 'First approval.', 'first-approval')
        second = append('acceptance/refund', 'Second approval.', 'second-approval')
        first_id = result_value(self.execute(first))['write_id']
        self.owner.writes.update(first_id, available=time.time()+60)
        second_id = result_value(self.execute(second))['write_id']
        self.assertFalse(self.owner.drain_write(), 'A permalink edit overtook an earlier title edit.')
        self.owner.writes.update(first_id, available=0)
        self.assertTrue(self.owner.drain_write())
        self.assertTrue(self.owner.drain_write())
        self.assertTrue(self.owner.writes.status(first_id)['saved'])
        self.assertTrue(self.owner.writes.status(second_id)['saved'])
        self.assertTrue(result_value(self.execute(second))['saved'])
        self.assertFalse(self.owner.drain_write())
        content = self.read()['content']
        self.assertEqual(content.count('First approval.'), 1)
        self.assertEqual(content.count('Second approval.'), 1)
        self.assertLess(content.index('First approval.'), content.index('Second approval.'))

    def test_unknown_create_receipt_recovers_saved_original_without_replaying(self):
        message, receipt = self.write('ORBIT confirmed after a lost receipt.')
        exchange = self.owner._exchange
        def lose_after_save(request, deadline):
            response = exchange(request, deadline)
            if request.get('params', {}).get('name') == 'bm_write':
                raise ConnectionError('Injected loss after native save, before receipt delivery')
            return response
        self.owner._exchange = lose_after_save
        self.assertFalse(self.owner.drain_write())
        uncertain = self.owner.writes.status(receipt['write_id'])
        self.assertEqual(uncertain['state'], 'confirming');self.assertFalse(uncertain['saved'])
        self.owner.close()
        self.owner = ResourceBroker(self.home, self.config);self.addCleanup(self.owner.close)
        deadline = time.monotonic() + 50
        while time.monotonic() < deadline:
            if self.owner.drain_write():break
            time.sleep(.05)
        recovered = self.owner.writes.status(receipt['write_id'])
        self.assertTrue(recovered['saved'], recovered)
        self.assertEqual(recovered['attempts'], 1, 'Confirmation must not reapply the completed create.')
        self.assertIn('confirmed after a lost receipt', self.read()['content'])

    @unittest.skipUnless(os.environ.get('ENGINEERING_TEST_MODEL_CONFIG'), 'Requires explicitly selected local model configuration')
    def test_real_local_models_return_reviewed_evidence_through_both_retrieval_paths(self):
        selected = json.loads(Path(os.environ['ENGINEERING_TEST_MODEL_CONFIG']).read_text(encoding='utf-8'))
        for name in ('model_cache', 'memory_embedding_model', 'memory_embedding_path',
                     'memory_reranker_model', 'memory_reranker_path'):
            self.config[name] = selected[name]
        self.config['memory_models'] = True
        self.config['resource_manager']['request_seconds'] = 120
        (self.home / 'config.json').write_text(json.dumps(self.config), encoding='utf-8')
        native_config = self.home / 'native/config.json'
        native = json.loads(native_config.read_text(encoding='utf-8'))
        native.update(semantic_search_enabled=True, reranker_enabled=True)
        native_config.write_text(json.dumps(native), encoding='utf-8')
        for name, scope, body in [
            ('refund', 'D:/refund', 'Refund callbacks must use an idempotency key so retries only apply one credit.'),
            ('shipping', 'D:/refund', 'Warehouse shipping notes must record the parcel tracking number.'),
            ('foreign', 'D:/other', 'Refund callbacks in this other project apply a separate reconciliation process.')]:
            source = self.vault / (name + '.md')
            source.write_text(markdown({'title': name, 'scope': scope, 'permalink': 'main/' + name}, body), encoding='utf-8')
            admit_note(self.memory, source)
        query = 'How do we stop duplicate refunds when the provider retries a callback?'
        literal = result_value(self.execute(self.request('memory_recall', {
            'query': 'idempotency', 'scope': 'D:/refund', 'mode': 'adaptive', 'limit': 2})))
        self.assertEqual(literal['results'][0]['permalink'], 'main/refund')
        self.assertFalse(literal['routing']['model_attempted'])
        paraphrase = result_value(self.execute(self.request('memory_recall', {
            'query': '支付平台重复发送退款通知时，如何防止多次退钱？',
            'scope': 'D:/refund', 'mode': 'adaptive', 'limit': 2})))
        self.assertEqual(paraphrase['results'][0]['permalink'], 'main/refund')
        self.assertEqual(paraphrase['routing']['lexical_total'], 0)
        self.assertGreater(paraphrase['routing']['new_visible'], 0)
        self.assertIn('idempotency key', paraphrase['results'][0]['excerpt'])
        self.assertNotIn('main/foreign', [r['permalink'] for r in paraphrase['results']])
        enhanced = result_value(self.execute(self.request('memory_recall', {
            'query': query, 'scope': 'D:/refund', 'mode': 'hybrid', 'limit': 2})))
        self.assertEqual(enhanced['results'][0]['permalink'], 'main/refund')
        self.assertIn('idempotency key', enhanced['results'][0]['excerpt'])
        self.assertNotIn('main/foreign', [r['permalink'] for r in enhanced['results']])
        native_result = result_value(self.execute(self.request('bm_search', {
            'query': query, 'project': 'main', 'scope': 'D:/refund', 'mode': 'hybrid',
            'page_size': 2, 'output_format': 'json'})))
        self.assertEqual(native_result['results'][0]['permalink'], 'main/refund')
        self.assertIn('idempotency key', native_result['results'][0]['content'])
        self.assertNotIn('main/foreign', [r['permalink'] for r in native_result['results']])
