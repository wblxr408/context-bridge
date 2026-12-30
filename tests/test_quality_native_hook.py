"""Use the public search, context, optional hook and review responses as a client."""
import json
from pathlib import Path
import unittest

import test_audit_personal as fixtures
from admission import review
from admission_fixture import admit_note
from hook_delivery import acknowledge, prepare
from memory_runtime import markdown, parse_note


class Quality(unittest.TestCase):
    setUp = fixtures.PersonalAudit.setUp
    draft = 'Unreviewed trial permits an additional transfer.'
    exception = 'No credit after cancellation.'

    def approve(self, rule, *exceptions, scope=None):
        review(self.m.db, parse_note(self.file, self.f.vault), 'accepted', scope or self.scope,
               'Approved refund terms', {'current_spans': [rule, *exceptions],
               'effective_metadata': {'status': 'accepted', 'type': 'preference'}})

    def source(self, rule):
        self.file = self.f.source('local', '\n\n'.join([rule, self.draft, self.exception]),
                                  approved=False, synopsis=self.draft)
        self.approve(rule, self.exception)
        return rule + '\n\n' + self.exception

    def native(self, name, **options):
        row = {'permalink': 'main/local', 'file_path': 'local.md', 'type': 'entity',
               'text': self.draft, 'summary': self.draft, 'content': self.draft}
        if name == 'bm_search':
            self.f.request(name=name, query='ORBIT', scope=self.scope, **options)
            data = self.f.response(results=[row], has_more=False)
            return fixtures.result(data)['results'][0]
        self.f.request(name=name, identifier='local', scope=self.scope, **options)
        data = self.f.response(results=[{'primary_result': row, 'related_results': []}], metadata={})
        return fixtures.result(data)['results'][0]['primary_result']

    def get_review(self, item):
        return fixtures.result(self.f.adapter.request({'jsonrpc': '2.0', 'id': 79,
                               'method': 'tools/call', 'params': item['readback']}))

    def readback(self, item):
        params = item['readback']
        result = self.get_review(item)
        expected = item.get('governance', item)
        if not (result.get('usable_as_current') and result['source'] == params['arguments']['identifier']
                and result['scope'] == expected['scope']
                and result['admission']['decision'] == 'accepted'
                and result['admission']['review_id'] == expected.get('admission', expected)['review_id']):
            return None
        return '\n\n'.join(result['admission']['evidence']['current_spans'])

    def test_default_delivers_entire_approved_projection_including_final_exception(self):
        approved = self.source('ORBIT one credit per receipt. ' + '说明' * 4500)
        for tool in ['bm_search', 'bm_context']:
            with self.subTest(tool=tool):
                item = self.native(tool)
                self.assertEqual(len(item['content']), len(approved))
                self.assertEqual(item['content'], approved)
                self.assertTrue(item['content_complete'])
                self.assertFalse(item['content_truncated'])
                self.assertIsNone(item['frontmatter'].get('synopsis'))
                self.assertIsNone(item.get('text') or item.get('summary'))

    def test_short_compact_omission_is_visible_and_can_be_resolved_exactly(self):
        approved = self.source('ORBIT one credit per receipt.')
        for tool in ['bm_search', 'bm_context']:
            with self.subTest(tool=tool):
                item = self.native(tool, compact=True)
                self.assertIsNone(item.get('content'))
                self.assertTrue(item['content_truncated'])
                self.assertFalse(item['content_complete'])
                self.assertIsNone(item.get('text') or item.get('summary'))
                self.assertEqual(self.readback(item), approved)

    def test_legacy_whole_document_review_offers_bound_original_read(self):
        body = 'ORBIT one credit per receipt.\n\n' + self.exception
        path = self.f.source('local', body, approved=False)
        review(self.m.db, parse_note(path, self.f.vault), 'accepted', self.scope,
               'Whole document', {'effective_metadata': {'status': 'accepted', 'type': 'preference'}})
        ref = self.native('bm_search', compact=True)
        self.assertTrue(ref.get('original_readback'))
        params = ref['original_readback']
        self.f.request(name=params['name'], **params['arguments'])
        data = fixtures.result(self.f.response(content=body, file_path='local.md', permalink='main/local'))
        self.assertEqual(data['content'], body)
        self.assertTrue(data['governance']['usable_as_current'])
        self.assertEqual(data['governance']['admission']['review_id'], ref['governance']['admission']['review_id'])

    def test_invalid_compact_option_never_silently_shortens_the_response(self):
        self.source('ORBIT one credit per receipt.')
        for tool in ['bm_context', 'bm_search']:
            with self.subTest(tool=tool), self.assertRaises(ValueError):
                self.native(tool, compact='false')

    def test_scoped_main_hits_remain_governed_before_registry_ids_are_cached(self):
        self.f.source('local', self.draft, scope='D:/other')
        main = {'permalink': 'main/local', 'file_path': 'main/local.md', 'type': 'entity',
                'project_external_id': 'new-main-id', 'content': self.draft}
        other = dict(main, project='external', project_external_id='external-id')
        for mode in (None, 'all_projects', 'search_all_projects'):
            mixed = {mode: True} if mode else {}
            with self.subTest(mode=mode):
                self.f.request(query='ORBIT', project=None if mixed else 'main', scope=self.scope,
                               compact=False, **mixed)
                rows = [dict(main, project='main'), other] if mixed else [main]
                data = fixtures.result(self.f.response(results=rows, has_more=False))
                # A workspace-bound request cannot import an unaudited body
                # from a different project even when the native search is mixed.
                self.assertEqual(data['results'], [])
                self.assertEqual(data['scope_filtered'], len(rows))
                self.assertNotIn(self.draft, json.dumps(data))

    def test_explicit_unscoped_admin_keeps_foreign_hit_but_governs_unknown_main_id(self):
        from mcp_proxy import Adapter
        self.f.source('local', self.draft, approved=False)
        self.f.adapter = Adapter(self.m, {**self.f.config, 'allow_unscoped_admin': True},
                                 self.f.root, session_scope=None)
        self.f.adapter.send_native = self.f.sent.append
        main = {'permalink': 'main/local', 'file_path': 'main/local.md', 'type': 'entity',
                'project_external_id': 'new-main-id', 'content': self.draft, 'project': 'main'}
        other = dict(main, project='external', project_external_id='external-id', content='External result')
        for mode in ('all_projects', 'search_all_projects'):
            with self.subTest(mode=mode):
                self.f.request(query='ORBIT', project=None, compact=False, **{mode: True})
                data = fixtures.result(self.f.response(results=[main, other], has_more=False))
                self.assertEqual(data['results'], [other])
                self.assertNotIn(self.draft, json.dumps(data))

    def hook_reference(self, packet):
        text = packet['output']['hookSpecificOutput']['additionalContext']
        self.assertLessEqual(len(text.encode()), 512)
        try:
            meta, _ = json.JSONDecoder().raw_decode(text.partition('\n\n')[2])
        except json.JSONDecodeError:
            self.fail('The excerpt has no machine-readable source binding')
        self.assertTrue(meta['excerpt_only'])
        return meta

    def test_hook_retrieves_late_exception_and_rejects_superseded_review(self):
        rule = 'ORBIT one credit per receipt. ' + '说明' * 4500
        approved = self.source(rule)
        first = prepare(self.m, self.prompt, max_bytes=512)
        ref = self.hook_reference(first)
        self.assertEqual(self.readback(ref), approved)
        acknowledge(self.m, first['receipt'])
        self.assertEqual(prepare(self.m, self.prompt, max_bytes=512)['output'], {})
        self.approve(rule)
        self.assertIsNone(self.readback(ref))
        fresh = prepare(self.m, self.prompt, max_bytes=512)
        self.assertTrue(fresh['output'], 'The same excerpt needs new applicability evidence')
        revised = self.hook_reference(fresh)
        self.assertEqual(self.readback(revised), rule)
        self.approve(rule, scope='D:/other')
        self.assertIsNone(self.readback(revised))
        self.assertEqual(prepare(self.m, self.prompt, max_bytes=512)['output'], {})

    def test_exact_review_refuses_an_unannounced_source_replacement(self):
        approved = self.source('ORBIT one credit per receipt.')
        item = self.native('bm_context', compact=True)
        self.assertEqual(self.readback(item), approved)
        self.file.write_text(markdown({'title': 'local', 'scope': self.scope,
                             'permalink': 'main/local'}, self.draft), encoding='utf-8')
        self.assertIsNone(self.readback(item))
        self.assertFalse(self.get_review(item)['usable_as_current'])

    def test_hook_and_review_agree_on_resolved_scope_until_the_mapping_changes(self):
        approved = self.source('ORBIT one credit per receipt.')
        with self.m.db:
            self.m.db.execute('INSERT INTO admission_scope_aliases VALUES(?,?,?)',
                              ('d:/refund', 'D:/projectA', 'Reviewed project mapping'))
        ref = self.hook_reference(prepare(self.m, self.prompt, max_bytes=512))
        self.assertEqual(ref['scope'], 'D:/projectA')
        self.assertEqual(self.readback(ref), approved)
        with self.m.db:
            self.m.db.execute('UPDATE admission_scope_aliases SET identity=?', ('D:/projectB',))
        self.assertIsNone(self.readback(ref))

    def test_event_readback_only_returns_the_current_approved_observation(self):
        def retain(event, value, date):
            claim = {'subject': 'Refund', 'predicate': 'credits', 'value': value, 'quote': value,
                     'source': 'user', 'kind': 'preference', 'scope': self.scope}
            response = self.m.retain(event, [claim], {'user': value, 'final': ''}, occurred_at=date)
            admit_note(self.m, Path(response['source']), self.scope)
        first = 'ORBIT issue one credit per receipt.'
        retain('old', first, '2026-09-01')
        ref = self.hook_reference(prepare(self.m, self.prompt, max_bytes=512))
        record = self.get_review(ref)
        self.assertFalse(record['usable_as_current'])
        claims = record.get('current_observations', [])
        self.assertEqual([row['value'] for row in claims], [first])
        self.assertEqual((record['scope'], record['admission']['review_id']), (ref['scope'], ref['review_id']))
        retain('new', 'ORBIT issue credits after manual approval only.', '2026-10-01')
        self.assertFalse(self.get_review(ref).get('current_observations'))

    def test_hook_keeps_a_nearby_exception_after_a_deep_match(self):
        before = '中' * 840 + ' '
        condition = 'HTTP429 except at night.'
        body = before + condition + ' ' + '后' * 300
        self.f.source('local', body)
        packet = prepare(self.m, dict(self.prompt, prompt='HTTP429'), max_bytes=512)
        ref = self.hook_reference(packet)
        self.assertEqual(self.readback(ref), body)
        self.assertIn(condition, packet['output']['hookSpecificOutput']['additionalContext'])
        start, chunk = self.m.db.execute('SELECT start,body FROM memory_hook_spans WHERE receipt=?',
                                         (packet['receipt'],)).fetchone()
        self.assertLessEqual(start, len(before))
        self.assertGreaterEqual(start + len(chunk), len(before) + len(condition))
        self.assertEqual(body[start:start + len(chunk)], chunk)

    def test_an_anchored_exception_cannot_hide_another_limit(self):
        body = '中' * 840 + ' HTTP429 except at night. ' + '后' * 300 + ' Unless it is Sunday.'
        self.f.source('local', body)
        packet = prepare(self.m, dict(self.prompt, prompt='HTTP429'), max_bytes=512)
        ref = self.hook_reference(packet)
        self.assertTrue(ref['read_only_pointer'])
        self.assertNotIn('HTTP429', packet['output']['hookSpecificOutput']['additionalContext'])
        self.assertEqual(self.readback(ref), body)

    def test_complete_exception_crossing_a_search_chunk_is_delivered_once(self):
        before = '中' * 1180 + ' '
        condition = 'HTTP429 unless the retry window has expired.'
        body = before + condition + ' ' + '后' * 1200
        self.f.source('local', body)
        prompt = dict(self.prompt, prompt='HTTP429')
        packet = prepare(self.m, prompt, max_bytes=512)
        self.assertEqual(self.readback(self.hook_reference(packet)), body)
        self.assertIn(condition, packet['output']['hookSpecificOutput']['additionalContext'])
        spans = self.m.db.execute('SELECT start,body FROM memory_hook_spans WHERE receipt=?',
                                  (packet['receipt'],)).fetchall()
        self.assertEqual([tuple(r) for r in spans], [(len(before), condition)])
        acknowledge(self.m, packet['receipt'])
        self.assertEqual(prepare(self.m, prompt, max_bytes=512)['output'], {})

    def test_the_exception_itself_cannot_be_cut_to_fit_the_wire_budget(self):
        body = '中' * 840 + ' HTTP429 except during ' + 'maintenance ' * 24 + 'hours. ' + '后' * 300
        self.f.source('local', body)
        packet = prepare(self.m, dict(self.prompt, prompt='HTTP429'), max_bytes=512)
        ref = self.hook_reference(packet)
        self.assertTrue(ref['read_only_pointer'])
        self.assertNotIn('HTTP429', packet['output']['hookSpecificOutput']['additionalContext'])
        self.assertEqual(self.readback(ref), body)

    def test_long_titles_cannot_displace_a_complete_source_reference(self):
        body = 'ORBIT one credit per receipt.'
        self.f.source('local', body, title='退款说明' * 75)
        packet = prepare(self.m, self.prompt, max_bytes=512)
        self.assertTrue(packet['output'])
        self.assertEqual(self.readback(self.hook_reference(packet)), body)

    def test_long_excerpt_does_not_hide_other_relevant_source_references(self):
        expected = set()
        for i in range(4):
            body = 'ORBIT rule %s. ' % i + '条件' * 550
            self.f.source('source%d' % i, body)
            expected.add(body)
        packet = prepare(self.m, self.prompt)
        text = packet['output']['hookSpecificOutput']['additionalContext']
        self.assertLessEqual(len(text.encode()), 3072)
        refs = [json.JSONDecoder().raw_decode(part)[0] for part in text.split('\n\n')[1:]]
        self.assertEqual(len(refs), 4)
        self.assertEqual({self.readback(ref) for ref in refs}, expected)
        acknowledge(self.m, packet['receipt'])
        self.assertEqual(prepare(self.m, self.prompt)['output'], {})
