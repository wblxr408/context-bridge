"""Relevance and authority contracts retained while replacing lexical scans."""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from memory_runtime import MemoryRuntime, markdown, parse_note
from admission import review
from admission_fixture import admit_note


class IndexedRetrievalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.vault = self.root / 'vault'
        self.vault.mkdir()
        self.memory = MemoryRuntime(self.vault, self.root / 'state.sqlite', use_models=False, catalog_events=True)
        self.addCleanup(self.memory.close)

    def source(self, name, body, scope='D:/refund', **fields):
        path = self.vault / (name + '.md')
        path.write_text(markdown({'title': name, 'permalink': 'main/' + name, 'scope': scope, **fields}, body), encoding='utf-8')
        admit_note(self.memory, path)
        self.memory.catalog_changed(path)
        return path

    def find(self, query, **kwargs):
        return self.memory.recall(query, scope='D:/refund', mode='text', **kwargs)['results']

    def test_foreign_high_relevance_documents_cannot_crowd_out_eligible_evidence(self):
        for i in range(80):
            self.source('foreign-' + str(i), 'ORBIT refund ORBIT refund ' + str(i), 'D:/foreign')
        self.source('local', 'ORBIT refund must use one business operation identifier.')
        self.assertEqual([r['permalink'] for r in self.find('ORBIT refund', limit=1)], ['main/local'])

    def test_only_reviewed_spans_are_searchable_as_current_knowledge(self):
        path = self.source('reviewed', 'ORBIT one business effect.\n\nSECRETSPACE historical proposal.')
        note = parse_note(path, self.vault)
        review(self.memory.db, note, 'accepted', 'D:/refund', 'Only the first assertion is current',
               {'current_spans': ['ORBIT one business effect.'],
                'effective_metadata': {'status': 'accepted', 'type': 'preference'}})
        self.assertEqual(self.find('SECRETSPACE'), [])
        self.assertEqual(self.find('SECRETSPACE', include_history=True)[0]['permalink'], 'main/reviewed')
        self.assertIn('one business effect', self.find('ORBIT')[0]['excerpt'])

    def test_identifier_punctuation_and_chinese_bigrams_remain_searchable(self):
        self.source('sdk', 'sdk.v2-client uses operation_key for退款幂等处理。')
        for query in ('sdk.v2-client', 'operation_key', '退款 幂等'):
            self.assertEqual(self.find(query)[0]['permalink'], 'main/sdk')
        self.assertEqual(self.find('sdk.v3-client'), [])

    def test_boolean_literal_does_not_add_a_nonmatching_graph_neighbor(self):
        self.source('root', 'ORBIT refund protocol. Related material: [[neighbor]].')
        self.source('neighbor', 'Payment compensation reference.')
        self.assertEqual([r['permalink'] for r in self.find('"ORBIT" AND "refund" NOT "legacy"')], ['main/root'])
        self.assertEqual({r['permalink'] for r in self.find('ORBIT')}, {'main/root', 'main/neighbor'})

    def test_new_superseding_source_invalidates_the_cached_current_view(self):
        self.source('old', 'ORBIT legacy refund policy.')
        self.assertEqual(self.find('ORBIT')[0]['permalink'], 'main/old')
        self.source('new', 'ORBIT current refund policy.', supersedes=['main/old'])
        self.assertEqual([r['permalink'] for r in self.find('ORBIT')], ['main/new'])
        self.assertEqual(len(self.find('ORBIT', include_history=True)), 2)

    def test_review_change_reindexes_projection_without_a_file_edit(self):
        path = self.source('two-versions', 'FIRSTVERSION old assertion.\n\nSECONDVERSION current assertion.')
        note = parse_note(path, self.vault)
        def select(span):
            review(self.memory.db, note, 'accepted', 'D:/refund', 'Reviewed current projection',
                   {'current_spans': [span], 'effective_metadata': {'status': 'accepted', 'type': 'preference'}})
        select('FIRSTVERSION old assertion.')
        self.assertTrue(self.find('FIRSTVERSION'))
        self.assertEqual(self.find('SECONDVERSION'), [])
        select('SECONDVERSION current assertion.')
        self.assertEqual(self.find('FIRSTVERSION'), [])
        self.assertTrue(self.find('SECONDVERSION'))
