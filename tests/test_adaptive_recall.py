"""Governed consumers keep exact evidence while avoiding unnecessary model work."""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from memory_runtime import MemoryRuntime, markdown, parse_note
from admission import review
from admission_fixture import admit_note
from memory_integration import prepare_hook, acknowledge_hook, dispatch, extra_tools


class RecordedModels:
    embedding_name = 'bounded-fixture'
    reranker_name = 'bounded-fixture'

    def __init__(self):
        self.calls = []
        self.unavailable = False
        self.incomplete_rerank = False
        self.on_query = None

    def embed(self, texts):
        self.calls.append(('embed', list(texts)))
        if self.unavailable:
            raise RuntimeError('Model is temporarily unavailable')
        if self.on_query:
            action, self.on_query = self.on_query, None
            action()
        return [[0., 0.] if 'unrankable phrase' in text else
                [1., 0.] if 'abrupt disruption' in text or 'DurableRecoveryProcedure' in text else
                [0., 1.] for text in texts]

    def rerank(self, query, texts):
        self.calls.append(('rerank', list(texts)))
        if self.incomplete_rerank:
            return []
        return [1. if 'DurableRecoveryProcedure' in text else 0. for text in texts]


class AdaptiveRecallTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.vault = self.root / 'vault'
        self.vault.mkdir()
        self.models = RecordedModels()
        self.memory = MemoryRuntime(self.vault, self.root / 'state.sqlite',
                                    use_models=False, model_backend=self.models, catalog_events=True)
        self.addCleanup(self.memory.close)
        self.scope = 'D:/adaptive-project'

    def note(self, name, body, *, approve=True, spans=None, **metadata):
        path = self.vault / (name + '.md')
        path.write_text(markdown({'title': name, 'permalink': 'main/' + name,
                                 'scope': self.scope, **metadata}, body), encoding='utf-8')
        if approve:
            admit_note(self.memory, path)
            if spans is not None:
                review(self.memory.db, parse_note(path, self.vault), 'accepted',
                       metadata.get('scope', self.scope), 'Only these claims are current',
                       {'current_spans': spans, 'effective_metadata': {'status': 'accepted', 'type': 'preference'}})
        self.memory.catalog_changed(path)
        return path

    def recall(self, query, **options):
        try:
            return self.memory.recall(query, scope=self.scope, mode='adaptive', **options)
        except (ValueError, TypeError) as exc:
            self.fail('The consumer could not obtain bounded adaptive evidence: ' + str(exc))

    @staticmethod
    def ids(result):
        return [row['permalink'] for row in result['results']]

    def test_exact_identifiers_paths_and_sufficient_keywords_avoid_models(self):
        self.note('transport', 'HTTP429 returned by D:/tools/runner.py. [[neighbor]]')
        self.note('longer', 'HTTP4290 returned by D:/tools/runner.py.bak.')
        self.note('neighbor', 'Unrelated operational procedure.')
        self.note('recovery', 'A checkpoint preserves the restart procedure.')
        for query in ('HTTP429', 'D:\\tools\\runner.py', '"HTTP429" NOT "HTTP4290"'):
            with self.subTest(query=query):
                self.assertEqual(self.ids(self.recall(query)), ['main/transport'])
        self.assertEqual(self.ids(self.recall('checkpoint')), ['main/recovery'])
        self.assertEqual(self.models.calls, [], 'Exact or sufficient evidence must not wake local models.')

    def test_semantic_candidates_use_only_current_reviewed_scope_and_spans(self):
        self.note('recovery', 'DurableRecoveryProcedure preserves a checkpoint.')
        self.note('foreign', 'FOREIGN_SECRET DurableRecoveryProcedure', scope='D:/other-project')
        self.note('unreviewed', 'UNREVIEWED_SECRET DurableRecoveryProcedure', approve=False)
        self.note('partial', 'Approved scheduling rule.\n\nHISTORICAL_SECRET DurableRecoveryProcedure',
                  spans=['Approved scheduling rule.'])
        found = self.recall('abrupt disruption', graph_hops=0)
        self.assertEqual(self.ids(found), ['main/recovery'])
        self.assertTrue(found['results'][0]['governance']['usable_as_current'])
        sent = '\n'.join(text for _, texts in self.models.calls for text in texts)
        for private in ('FOREIGN_SECRET', 'UNREVIEWED_SECRET', 'HISTORICAL_SECRET'):
            self.assertNotIn(private, sent)
        self.assertGreater(found['routing']['new_visible'], 0)

    def test_model_failure_and_no_gain_preserve_the_lexical_answer(self):
        self.note('partial', 'unexpected bridge message retained for inspection.')
        self.note('recovery', 'DurableRecoveryProcedure stores a checkpoint.')
        for query, failure in (('unexpected abrupt disruption', 'embed'),
                               ('unexpected abrupt disruption', 'rerank'),
                               ('unexpected unrankable phrase', None)):
            with self.subTest(failure=failure):
                self.models.unavailable = failure == 'embed'
                self.models.incomplete_rerank = failure == 'rerank'
                expected = self.memory.recall(query, scope=self.scope, mode='text', graph_hops=0)
                actual = self.recall(query, graph_hops=0)
                self.assertEqual(actual['results'], expected['results'])
                self.assertEqual(actual['total'], expected['total'])

    def test_callers_can_decline_semantics_and_empty_scope_does_not_wake_models(self):
        self.note('partial', 'unexpected bridge message retained for inspection.')
        self.assertEqual(self.ids(self.recall('unexpected abrupt disruption', allow_semantic=False)), ['main/partial'])
        found = self.memory.recall('abrupt disruption', mode='adaptive', scope='D:/other-project')
        self.assertEqual(found['results'], [])
        self.assertEqual(self.models.calls, [])

    def test_bounded_prefix_is_not_reused_as_the_complete_vector_document(self):
        self.note('long', 'Unrelated operational background. ' * 160 + '\nDurableRecoveryProcedure deep evidence.')
        limited = self.recall('abrupt disruption', graph_hops=0)
        self.assertEqual(limited['results'], [])
        self.assertTrue(limited['routing']['semantic_limited'])
        self.assertLessEqual(limited['routing']['passages'], 6)
        full = self.memory.recall('abrupt disruption', scope=self.scope, mode='vector', graph_hops=0)
        self.assertEqual(self.ids(full), ['main/long'])
        self.assertIn('deep evidence', full['results'][0]['excerpt'])

    def test_semantic_budget_bounds_passages_and_reranker_work(self):
        for index in range(22):
            self.note(f'recovery-{index:02}', 'DurableRecoveryProcedure. ' * 150 + str(index))
        found = self.recall('abrupt disruption', graph_hops=0, limit=3)
        self.assertEqual(len(found['results']), 3)
        self.assertTrue(found['routing']['semantic_limited'])
        self.assertLessEqual(found['routing']['passages'], 64)
        self.assertLessEqual(max(len(texts) for kind, texts in self.models.calls if kind == 'rerank'), 8)
        self.assertLessEqual(max(len(texts) for kind, texts in self.models.calls if kind == 'embed'), 6)

    def test_source_change_during_model_work_cannot_reuse_previous_review(self):
        path = self.note('recovery', 'DurableRecoveryProcedure from the reviewed source.')
        self.models.on_query = lambda: path.write_text(markdown(
            {'title': 'recovery', 'permalink': 'main/recovery', 'scope': self.scope},
            'DurableRecoveryProcedure from an unreviewed replacement.'), encoding='utf-8')
        self.assertEqual(self.recall('abrupt disruption')['results'], [])

    def test_optional_hook_reuses_lexical_evidence_and_flushed_receipt(self):
        self.note('refund', 'ORBIT refund preserves one business effect.')
        payload = {'session_id': 'chat', 'task_id': 'refund', 'context_generation': 1,
                   'cwd': self.scope, 'prompt': 'ORBIT refund'}
        first = prepare_hook(self.memory, payload)
        self.assertIn('one business effect', first['output']['hookSpecificOutput']['additionalContext'])
        self.assertEqual(self.models.calls, [], 'A native optional Hook must use the lexical-first route.')
        acknowledge_hook(self.memory, first['receipt'])
        self.assertEqual(prepare_hook(self.memory, payload)['output'], {})

    def test_public_memory_tool_exposes_governed_adaptive_evidence(self):
        from jsonschema import validate
        self.note('refund', 'ORBIT refund preserves one business effect.')
        arguments = {'query': 'ORBIT refund', 'scope': self.scope, 'mode': 'adaptive', 'allow_semantic': False}
        schema = next(tool['inputSchema'] for tool in extra_tools() if tool['name'] == 'memory_recall')
        validate(arguments, schema)
        result = dispatch(self.memory, 'memory_recall', arguments)
        evidence = result['structuredContent']['result']
        self.assertEqual(self.ids(evidence), ['main/refund'])
        self.assertTrue(evidence['results'][0]['governance']['usable_as_current'])
        self.assertEqual(self.models.calls, [])


if __name__ == '__main__':
    unittest.main()
