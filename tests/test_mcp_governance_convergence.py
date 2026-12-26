"""Real memory consumers through the shared-runtime and native-response adapter."""
from pathlib import Path
import os
import sqlite3
from contextlib import closing
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from memory_runtime import MemoryRuntime, markdown
from memory_integration import mcp_result
from mcp_proxy import Adapter
from admission_fixture import admit_note


class McpGovernanceConvergence(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        home = patch.object(Path, 'home', return_value=self.root)
        home.start();self.addCleanup(home.stop)
        self.vault = self.root / 'vault';self.vault.mkdir()
        self.memory = MemoryRuntime(self.vault, self.root / 'state.sqlite', use_models=False, catalog_events=True)
        self.addCleanup(self.memory.close)
        self.config = {'vault': str(self.vault), 'memory_models': False, 'model_cache': str(self.root / 'models')}
        self.adapter = Adapter(self.memory, self.config, self.root, session_scope='D:/refund')
        self.sent = []
        self.adapter.send_native = self.sent.append

    def source(self, name, body, *, approved=True, scope='D:/refund', **meta):
        path = self.vault / (name + '.md')
        path.write_text(markdown({'title': name, 'permalink': 'main/' + name, 'scope': scope, **meta}, body), encoding='utf-8')
        if approved:admit_note(self.memory, path)
        self.memory.catalog_changed(path)
        return path

    def runtime(self, name, *args, **kwargs):
        response = self.adapter.request({'jsonrpc': '2.0', 'id': 'shared-operation', 'method': 'engineering/runtime',
                                         'params': {'name': name, 'args': list(args), 'kwargs': kwargs}})
        self.assertIsNotNone(response, 'A shared runtime operation must not be delegated to the native server.')
        self.assertEqual(response['id'], 'shared-operation')
        return response['result']['structuredContent']['result']

    def request(self, name='bm_search', identity='query', **args):
        message = {'jsonrpc': '2.0', 'id': identity, 'method': 'tools/call', 'params': {
            'name': name, 'arguments': {'project': 'main', **args}}}
        self.assertIsNone(self.adapter.request(message))
        return message

    def response(self, identity='query', **value):
        return self.adapter.response({'jsonrpc': '2.0', 'id': identity, 'result': mcp_result(value)})

    def test_shared_runtime_returns_governed_evidence_in_the_requested_scope(self):
        self.source('local', 'ORBIT refund has one business effect.')
        self.source('foreign', 'ORBIT foreign refund policy.', scope='D:/other')
        found = self.runtime('recall', 'ORBIT', scope='D:/refund', mode='text')
        self.assertEqual([r['permalink'] for r in found['results']], ['main/local'])

    def test_registered_remote_alias_never_assigns_unscoped_notes_to_a_project(self):
        self.source('legacy', 'ORBIT unassigned notes.', scope='unknown', approved=False)
        self.source('explicit', 'ORBIT own notes.', scope='D:/refund')
        with self.memory.db:
            self.memory.db.executemany("INSERT INTO admission_scope_aliases VALUES(?,?,?)", [
                ('https://example.org/one/repo.git', 'project:one', 'repository'),
                ('https://example.org/two/repo.git', 'project:two', 'repository'),
                ('D:/refund', 'project:one', 'workspace'),
            ])
        scopes = {n['title']: n['scope'] for n in self.memory.notes()}
        self.assertEqual(scopes, {'legacy': 'unknown', 'explicit': 'project:one'})
        self.assertEqual(self.memory.resolve_scope('D:/refund/lib'), 'project:one')
        self.assertNotIn(self.memory.resolve_scope('https://other.example/repo'), ['project:one', 'project:two'])
        self.assertEqual(self.memory.resolve_scope('global'), 'global')

    def test_shared_revision_and_source_binding_reject_an_unannounced_replacement(self):
        path = self.source('local', 'ORBIT approved refund policy.')
        revision = self.runtime('query_revision')['revision']
        bindings = self.runtime('source_bindings', ['main/local'])
        self.assertTrue(self.runtime('validate_sources', bindings))
        path.write_text(markdown({'title': 'local', 'scope': 'D:/refund'}, 'ORBIT unreviewed edit.'), encoding='utf-8')
        self.assertFalse(self.runtime('validate_sources', bindings))
        self.assertNotEqual(self.runtime('query_revision')['revision'], revision)
        self.assertEqual(self.runtime('recall', 'ORBIT', scope='D:/refund', mode='text')['results'], [])

    def test_private_runtime_methods_are_rejected_without_closing_the_owner(self):
        self.source('local', 'ORBIT valid rule.')
        with self.assertRaises(ValueError):
            self.runtime('close')
        self.assertTrue(self.runtime('recall', 'ORBIT', scope='D:/refund', mode='text')['results'])

    def test_native_pagination_filters_before_selecting_client_page_and_binds_original_text(self):
        self.source('candidate', 'ORBIT never approved.', approved=False)
        self.source('expired', 'ORBIT expired rule.', valid_until='2000-01-01T00:00:00Z')
        self.source('local', 'ORBIT refund has one business effect.')
        self.source('foreign', 'ORBIT other project rule.', scope='D:/other')
        self.request(query='ORBIT', scope='D:/refund', page_size=1)
        first = self.response(results=[{'permalink': 'main/candidate', 'content': 'Index says approved.'},
                                       {'permalink': 'main/expired', 'content': 'Index says current.'}], has_more=True)
        self.assertIsNone(first, 'A filtered first native page cannot end the client search.')
        self.assertEqual(self.sent[0]['params']['arguments']['page'], 2)
        final = self.response(results=[{'permalink': 'main/local', 'content': 'STALE INDEX INSTRUCTION'},
                                       {'permalink': 'main/foreign', 'content': 'Other project secret'}], has_more=False)
        found = final['result']['structuredContent']['result']
        self.assertEqual(found['total'], 1)
        self.assertEqual(found['results'][0]['content'], 'ORBIT refund has one business effect.')
        self.assertEqual(found['results'][0]['evidence_sources'], ['main/local'])

    def test_legacy_search_keeps_native_query_semantics_with_lifecycle_filtering(self):
        self.source('local', 'ORBIT exact refund policy.')
        query = '"ORBIT" AND "refund"'
        forwarded = self.request('search_notes', query=query, scope='D:/refund', search_type='text')
        self.assertEqual(forwarded['params']['arguments']['query'], query)
        found = self.response(results=[{'permalink': 'main/local', 'content': 'old index body'}], has_more=False)
        self.assertEqual(found['result']['structuredContent']['result']['results'][0]['content'], 'ORBIT exact refund policy.')

    def test_exact_native_read_preserves_history_and_reports_noncurrent_admission(self):
        self.source('candidate', 'ORBIT exact historical source.', approved=False)
        self.request('bm_read', identifier='main/candidate')
        result = self.response(permalink='main/candidate', file_path='candidate.md', content='ORBIT exact historical source.')
        data = result['result']['structuredContent']['result']
        self.assertEqual(data['content'], 'ORBIT exact historical source.')
        self.assertFalse(data.get('governance', {}).get('usable_as_current', True))

    def test_native_response_revalidates_original_after_request_registration(self):
        path = self.source('local', 'ORBIT approved source.')
        self.request(query='ORBIT', scope='D:/refund')
        path.write_text(markdown({'title': 'local', 'permalink': 'main/local', 'scope': 'D:/refund'},
                                 'ORBIT unreviewed replacement.'), encoding='utf-8')
        response = self.response(results=[{'permalink': 'main/local', 'content': 'ORBIT approved source.'}], has_more=False)
        self.assertEqual(response['result']['structuredContent']['result']['results'], [])

    def test_exact_read_does_not_attach_old_approval_to_an_unannounced_edit(self):
        path = self.source('local', 'ORBIT approved source.')
        self.memory.recall('ORBIT', scope='D:/refund', mode='text')
        self.request('bm_read', identifier='main/local')
        path.write_text(markdown({'title': 'local', 'permalink': 'main/local', 'scope': 'D:/refund'},
                                 'ORBIT unreviewed replacement.'), encoding='utf-8')
        result = self.response(permalink='main/local', file_path='local.md', content='ORBIT unreviewed replacement.')
        value = result['result']['structuredContent']['result']
        self.assertEqual(value['content'], 'ORBIT unreviewed replacement.')
        self.assertFalse(value['governance']['usable_as_current'])

    def test_other_native_project_keeps_its_original_result_contract(self):
        self.request(query='ORBIT', project='other')
        original = {'results': [{'permalink': 'other/policy', 'excerpt': 'Other project native text.'}], 'has_more': False}
        self.assertEqual(self.response(**original)['result']['structuredContent']['result'], original)

    def test_changed_scope_alias_cannot_reuse_the_old_native_eligibility(self):
        self.source('local', 'ORBIT project A policy.', scope='D:/identity-a')
        with self.memory.db:
            self.memory.db.execute('INSERT INTO admission_scope_aliases VALUES(?,?,?)',
                                   ('d:/refund', 'D:/identity-a', 'Explicit fixture project mapping'))
        self.request(query='ORBIT', scope='D:/refund')
        with self.memory.db:
            self.memory.db.execute('UPDATE admission_scope_aliases SET identity=? WHERE alias=?',
                                   ('D:/identity-b', 'd:/refund'))
        result = self.response(results=[{'permalink': 'main/local', 'content': 'ORBIT project A policy.'}], has_more=False)
        self.assertEqual(result['result']['structuredContent']['result']['results'], [])

    def test_other_project_read_cannot_inherit_main_approval_for_the_same_relative_path(self):
        self.source('local', 'ORBIT approved main knowledge.')
        self.request('bm_read', identifier='local', project='other')
        original = {'file_path': 'local.md', 'permalink': 'other/local', 'content': 'Other project historical text.'}
        self.assertEqual(self.response(**original)['result']['structuredContent']['result'], original)

    def test_workspace_search_does_not_trust_a_foreign_bank_with_a_main_permalink(self):
        self.source('local', 'ORBIT main policy.')
        for history in (False, True):
            self.request(query='ORBIT', all_projects=True, include_history=history)
            foreign = {'file_path': 'local.md', 'permalink': 'main/local', 'project_name': 'other',
                       'content': 'ORBIT private to the other bank.'}
            local = {'file_path': 'local.md', 'permalink': 'main/local', 'project_name': 'main',
                     'content': 'ORBIT main policy.'}
            result = self.response(results=[foreign, local], has_more=False)
            data = result['result']['structuredContent']['result']
            self.assertEqual([r['content'] for r in data['results']], ['ORBIT main policy.'])
            self.assertEqual(data['total'], 1)
            self.assertEqual(data['scope_filtered'], 1)

    def unscoped_admin_search(self):
        # Only the legacy, explicitly unscoped admin can mix independent banks.
        self.adapter = Adapter(self.memory, {**self.config, 'allow_unscoped_admin': True}, self.root)
        self.adapter.send_native = self.sent.append
        self.request(query='ORBIT', all_projects=True)

    def test_mixed_bank_search_keeps_other_bank_text_even_when_its_path_matches_main(self):
        self.source('local', 'ORBIT main policy.')
        self.unscoped_admin_search()
        foreign = {'file_path': 'local.md', 'permalink': 'other/local', 'project_name': 'other',
                   'content': 'ORBIT other bank original text.'}
        response = self.response(results=[foreign, {'permalink': 'main/local', 'project_name': 'main'}], has_more=False)
        rows = response['result']['structuredContent']['result']['results']
        self.assertIn(foreign, rows)
        self.assertEqual(len(rows), 2)

    def test_explicit_foreign_bank_cannot_be_overridden_by_a_main_shaped_permalink(self):
        self.source('local', 'ORBIT main policy.')
        self.unscoped_admin_search()
        foreign = {'file_path': 'local.md', 'permalink': 'main/local', 'project_name': 'other',
                   'content': 'ORBIT another bank can use the same relative permalink.'}
        rows = self.response(results=[foreign], has_more=False)['result']['structuredContent']['result']['results']
        self.assertEqual(rows, [foreign])

    def test_reading_an_older_native_body_cannot_inherit_the_new_source_approval(self):
        path = self.source('local', 'ORBIT old policy.')
        self.request('bm_read', identifier='main/local')
        path.write_text(markdown({'title': 'local', 'permalink': 'main/local', 'scope': 'D:/refund'},
                                 'ORBIT new approved policy.'), encoding='utf-8')
        admit_note(self.memory, path)
        self.memory.catalog_changed(path)
        data = self.response(permalink='main/local', file_path='local.md', content='ORBIT old policy.')['result']['structuredContent']['result']
        self.assertEqual(data['content'], 'ORBIT old policy.')
        self.assertFalse(data['governance']['usable_as_current'])

    def test_registry_external_id_uses_the_configured_native_database_for_governance(self):
        self.source('candidate', 'ORBIT unreviewed source.', approved=False)
        native = self.root / 'isolated-native';native.mkdir()
        with closing(sqlite3.connect(native / 'memory.db')) as registry, registry:
            registry.execute('CREATE TABLE project(name TEXT,path TEXT,external_id TEXT,is_active INTEGER)')
            registry.execute('INSERT INTO project VALUES(?,?,?,1)', ('main', str(self.vault), 'governed-bank-id'))
        with patch.dict(os.environ, {'BASIC_MEMORY_CONFIG_DIR': str(native)}):
            self.request(query='ORBIT', project='governed-bank-id', scope='D:/refund')
            rows = self.response(results=[{'permalink': 'main/candidate', 'content': 'ORBIT unreviewed source.'}], has_more=False)['result']['structuredContent']['result']['results']
        self.assertEqual(rows, [])

    def test_exact_raw_read_does_not_promote_unreviewed_spans_with_the_reviewed_excerpt(self):
        from admission import review
        from memory_runtime import parse_note
        approved = 'ORBIT apply one credit.'
        body = approved + '\n\nA speculative exception has not been approved.'
        path = self.source('local', body)
        review(self.memory.db, parse_note(path, self.vault), 'accepted', 'D:/refund',
               'Only the first claim is approved', {'current_spans': [approved],
                 'effective_metadata': {'status': 'accepted', 'type': 'preference'}})
        self.request(query='ORBIT', scope='D:/refund')
        found = self.response(results=[{'permalink': 'main/local', 'content': body}], has_more=False)
        self.assertEqual(found['result']['structuredContent']['result']['results'][0]['content'], approved)
        self.request('bm_read', identifier='main/local')
        original = self.response(permalink='main/local', file_path='local.md', content=body)['result']['structuredContent']['result']
        self.assertEqual(original['content'], body)
        self.assertFalse(original['governance']['usable_as_current'])
