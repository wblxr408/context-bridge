"""Current knowledge must preserve installed source-bound admission during convergence."""
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from memory_runtime import MemoryRuntime, markdown, parse_note
from memory_integration import mcp_result
from admission import review


class GovernanceConvergenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name) / 'vault'
        self.vault.mkdir()
        self.memory = MemoryRuntime(self.vault, Path(self.temp.name) / 'state.sqlite', use_models=False)
        self.addCleanup(self.memory.close)
        self.scope = 'D:/reviewed-project'

    def note(self, name, text, **fields):
        path = self.vault / (name + '.md')
        meta = {'title': name, 'permalink': 'main/' + name, 'scope': self.scope,
                'status': 'accepted', 'type': 'preference', **fields}
        path.write_text(markdown(meta, text), encoding='utf-8')
        return path

    def approve(self, path, scope=None):
        note = parse_note(path, self.vault)
        review(self.memory.db, note, 'accepted', scope or self.scope,
               'Direct source reviewed for this project', {'current_spans': [note['content']]})

    def recall(self, query='ORBIT', **options):
        return self.memory.recall(query, scope=self.scope, mode='text', **options)['results']

    def test_frontmatter_cannot_admit_itself_as_current_knowledge(self):
        self.note('unreviewed', 'ORBIT preference has never been reviewed.')
        self.assertEqual(self.recall(), [])
        self.assertIn('never been reviewed', self.recall(include_history=True)[0]['excerpt'])

    def test_review_binds_exact_source_and_scope_and_changed_text_is_withheld(self):
        path = self.note('reviewed', 'ORBIT use the reviewed build procedure.')
        self.approve(path)
        self.assertIn('reviewed build procedure', self.recall()[0]['excerpt'])
        foreign = self.memory.recall('ORBIT', scope='D:/unrelated-project', mode='text')
        self.assertEqual(foreign['results'], [])
        self.note('reviewed', 'ORBIT use an unreviewed replacement procedure.')
        self.assertEqual(self.recall(), [])
        self.assertIn('unreviewed replacement', self.recall(include_history=True)[0]['excerpt'])

    def test_unknown_scope_is_not_promoted_to_a_global_default(self):
        self.note('unknown-scope', 'ORBIT undocumented project context.', scope=None)
        self.assertEqual(self.recall(), [])

    def test_expired_review_is_available_as_history_but_not_current_context(self):
        expired = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        path = self.note('expired', 'ORBIT procedure needs a new review.', review_after=expired)
        self.approve(path)
        self.assertEqual(self.recall(), [])
        self.assertEqual(self.recall(include_history=True)[0]['permalink'], 'main/expired')

    def test_conflicting_current_facts_require_review_instead_of_a_latest_winner(self):
        for name, value in [('limit-a', 'ORBIT refund limit is 30 days.'),
                            ('limit-b', 'ORBIT refund limit is 60 days.')]:
            path = self.note(name, value, subject='refund', predicate='limit', value=value)
            self.approve(path)
        self.assertEqual(self.recall(), [])
        self.assertEqual(len(self.recall(include_history=True)), 2)

    def test_mcp_text_and_structured_results_preserve_the_same_source_date(self):
        try:
            result = mcp_result({'source_date': date(2026, 11, 30)})
        except TypeError as exc:
            self.fail('A valid source date must remain readable through MCP: ' + str(exc))
        self.assertEqual(json.loads(result['content'][0]['text']),
                         result['structuredContent']['result'])
        self.assertEqual(result['structuredContent']['result']['source_date'], '2026-11-30')
