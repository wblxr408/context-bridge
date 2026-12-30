"""A feedback pass must be bounded by its inbox, including after ANALYZE."""
from pathlib import Path
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import listener
import review_work
from memory_runtime import markdown


class ReviewQueue(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        home = Path(directory.name)
        self.vault = home / 'vault'
        self.vault.mkdir()
        self.service = listener.Service(home, dict(vault=str(self.vault), sources=[], memory_models=False))
        self.db = self.service.store.db
        self.addCleanup(self.db.close)
        self.addCleanup(self.service.memory.close)
        self.assertEqual(review_work.tick(self.service), 0)

    def history(self):
        with self.db:
            self.db.executemany("INSERT INTO jobs(id,payload,state) VALUES(?, '{}', 'filtered')",
                                ((str(i),) for i in range(4096)))
            # History can have planner statistics while the inbox is new.
            self.db.execute("ANALYZE jobs")

    def bounded_tick(self):
        # Count SQL work in the actual queue, independent of CPU clock and I/O.
        units = 0
        def count():
            nonlocal units
            units += 1
            return 0
        self.db.set_progress_handler(count, 100)
        try:
            self.assertEqual(review_work.tick(self.service), 0)
        finally:
            self.db.set_progress_handler(None, 0)
        return units

    def test_no_completed_history_scan_on_an_idle_tick(self):
        self.history()
        before = self.db.total_changes
        cost = self.bounded_tick()
        self.assertEqual(self.db.total_changes, before)
        self.assertLess(cost, 40, 'idle feedback pass scanned completed history')

    def test_sparse_feedback_drains_in_order_without_scanning_history(self):
        self.history()
        ids = ['missing'] + [str(4095 - i) for i in range(17)]
        with self.db:
            self.db.executemany("INSERT INTO memory_turn_feedback VALUES(?, 'codex', 'session', 1, 1)",
                                ((job,) for job in ids))
        def pending():
            return [row[0] for row in self.db.execute("SELECT job FROM memory_turn_feedback ORDER BY rowid")]
        cost = self.bounded_tick()
        self.assertEqual(pending(), ['missing', ids[-1]])
        self.assertLess(cost, 40, 'sparse feedback pass scanned completed history')
        with self.db:
            self.db.execute("INSERT INTO jobs(id,payload,state) VALUES('missing', '{}', 'filtered')")
        self.assertEqual(review_work.tick(self.service), 0)
        self.assertEqual(pending(), [])

    def test_enrollment_and_ready_retries_run_after_an_idle_tick(self):
        path = self.vault / 'draft.md'
        path.write_text(markdown(dict(type='task', scope='global'), 'Review the release checklist.'), encoding='utf8')
        with self.db:
            self.db.execute("UPDATE meta SET value='0' WHERE key='review_enroll_after'")
        self.assertEqual(review_work.tick(self.service, limit=0), 0)
        with self.db:
            row, = self.db.execute("SELECT id,state FROM jobs")
            self.assertEqual(row['state'], 'queued')
            self.db.execute("UPDATE jobs SET state='retry',available=?", (time.time()+3600,))
        self.assertEqual(review_work.tick(self.service), 0)
        with self.db:
            self.db.execute("UPDATE jobs SET available=0")
        self.assertEqual(review_work.tick(self.service), 1)
        self.assertEqual(review_work.tick(self.service), 0)
        self.assertEqual(tuple(self.db.execute("SELECT state,attempts FROM jobs").fetchone()),
                         ('reviewed_reference', 1))
