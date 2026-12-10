"""Pages retain valid original evidence across unrelated source changes."""
import sys
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from memory_runtime import MemoryRuntime, markdown, parse_note
from admission import review
from admission_fixture import admit_note


class PageDependencies(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name) / 'vault'; self.vault.mkdir()
        self.memory = MemoryRuntime(self.vault, Path(self.temp.name) / 'state.sqlite', use_models=False)
        self.addCleanup(self.memory.close)
        self.source = self.write('refund', 'ORBIT refund requires exactly one effect.', 'D:/refund')

    def write(self, name, body, scope):
        path = self.vault / (name + '.md')
        path.write_text(markdown({'title': name, 'scope': scope, 'permalink': 'main/' + name}, body), encoding='utf-8')
        admit_note(self.memory, path)
        self.memory.catalog_changed(path)
        return path

    def page(self, **kwargs):
        return self.memory.page('Refund', 'ORBIT', scope='D:/refund', **kwargs)

    def test_unrelated_project_edit_keeps_page_and_its_exact_version_current(self):
        first = self.page(refresh=True)
        self.assertEqual(first['status'], 'current')
        self.write('other', 'ORBIT belongs to an unrelated project.', 'D:/other')
        retained = self.page()
        self.assertEqual(retained['status'], 'current')
        self.assertEqual(retained['version'], first['version'])
        self.assertEqual(retained['content'], first['content'])
        self.assertEqual(len(self.page(history=True)['versions']), 1)

    def test_relevant_review_change_and_new_evidence_require_refresh(self):
        first = self.page(refresh=True)
        note = parse_note(self.source, self.vault)
        review(self.memory.db, note, 'rejected', 'D:/refund', 'Withdrawn by source reviewer', {'reason': 'no longer admitted'})
        self.assertEqual(self.page()['status'], 'stale')
        self.assertEqual(self.page(version=first['version'])['content'], first['content'])
        admit_note(self.memory, self.source)
        second = self.page(refresh=True)
        self.write('compensation', 'ORBIT compensation is required for a failed effect.', 'D:/refund')
        self.assertEqual(self.page()['status'], 'stale')
        current = self.page(refresh=True)
        self.assertEqual(current['status'], 'current')
        self.assertIn('compensation', current['content'])
        self.assertNotEqual(current['version'], second['version'])


if __name__ == '__main__':
    unittest.main()
