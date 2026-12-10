"""Source changes preserve only unambiguous, currently eligible graph evidence."""
import sys
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from memory_runtime import MemoryRuntime, markdown
from admission_fixture import admit_note


class RelationCatalog(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name) / 'vault'; self.vault.mkdir()
        self.memory = MemoryRuntime(self.vault, Path(self.temp.name) / 'state.sqlite',
                                    use_models=False, catalog_events=True)
        self.addCleanup(self.memory.close)

    def write(self, path, title, body, scope='D:/refund', permalink=None):
        file = self.vault / (path + '.md')
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(markdown({'title': title, 'scope': scope, 'permalink': permalink or 'main/' + path}, body), encoding='utf-8')
        admit_note(self.memory, file)
        self.memory.catalog_changed(file)
        return file

    def retrieve(self):
        return self.memory.recall('refundbridge', scope='D:/refund', mode='text', graph_hops=1, limit=10)['results']

    def test_ambiguous_title_does_not_select_an_arbitrary_related_source(self):
        self.write('root', 'Root', 'refundbridge uses [[Release rule]].')
        self.write('a', 'Release rule', 'Alpha has a unique requirement.')
        self.write('b', 'Release rule', 'Beta has an incompatible requirement.')
        self.assertEqual([r['permalink'] for r in self.retrieve()], ['main/root'])
        self.write('root', 'Root', 'refundbridge uses [[main/a]].')
        self.assertEqual({r['permalink'] for r in self.retrieve()}, {'main/root', 'main/a'})

    def test_moves_deletions_scope_and_review_changes_reconcile_only_live_links(self):
        root = self.write('root', 'Root', 'refundbridge uses [[Release rule]].')
        target = self.write('a', 'Release rule', 'Required compensation detail.')
        self.assertEqual({r['permalink'] for r in self.retrieve()}, {'main/root', 'main/a'})
        moved = self.vault / 'moved.md'; target.rename(moved)
        admit_note(self.memory, moved); self.memory.catalog_changed(target, moved)
        self.assertEqual({r['permalink'] for r in self.retrieve()}, {'main/root', 'main/a'})
        self.write('moved', 'Release rule', 'Private compensation detail.', scope='D:/other', permalink='main/a')
        self.assertEqual([r['permalink'] for r in self.retrieve()], ['main/root'])
        self.write('moved', 'Release rule', 'Required compensation detail.', permalink='main/a')
        moved.unlink(); self.memory.catalog_changed(moved)
        self.assertEqual([r['permalink'] for r in self.retrieve()], ['main/root'])
        self.write('c', 'Release rule', 'Replacement compensation detail.')
        self.assertEqual({r['permalink'] for r in self.retrieve()}, {'main/root', 'main/c'})
        root.write_text(markdown({'title': 'Root', 'scope': 'D:/refund', 'permalink': 'main/root'},
                                 'unreviewed changed original [[main/c]]'), encoding='utf-8')
        self.memory.catalog_changed(root)
        self.assertEqual(self.retrieve(), [])


if __name__ == '__main__':
    unittest.main()
