"""Stopping during grouped evidence lookup leaves the whole group eligible."""
import unittest
from unittest.mock import patch

import test_listener_batches as fixture
from model_synthesis import budget_report


class GroupedRecallShutdown(unittest.TestCase):
    setUp = fixture.ListenerBatches.setUp
    turn = fixture.ListenerBatches.turn
    enqueue = fixture.ListenerBatches.enqueue
    restart = fixture.ListenerBatches.restart

    def test_stop_during_first_recall_starts_no_more_lookups_and_resumes_as_one_call(self):
        jobs = {self.enqueue(name, cwd='D:/' + name)[0] for name in ('north', 'west', 'east')}
        self.now += 31
        scopes = []
        recall = self.service.memory.recall

        def stop_on_result(*args, **kwargs):
            result = recall(*args, **kwargs)
            scopes.append(kwargs['scope'])
            self.service.stop.set()
            return result

        with patch.object(self.service.memory, 'recall', stop_on_result):
            self.service.process_one()
        self.assertEqual(len(scopes), 1, 'stopping owner started another evidence request')
        self.assertEqual(self.calls, [])
        self.assertEqual(budget_report(self.service.store.db, self.config)['charged_calls'], 0)
        self.assertEqual(self.service.store.queue_status()['jobs']['pending'], len(jobs))

        def judge(config, home, payload, existing, *args, **kwargs):
            self.calls.append(payload)
            return fixture.result_for(payload), {'input_tokens': 30, 'output_tokens': 9}

        self.restart()
        with patch.object(fixture.listener, 'judge', judge):
            self.service.process_one()
        self.assertEqual([{item['id'] for item in call['batch']} for call in self.calls], [jobs])
        self.assertEqual(budget_report(self.service.store.db, self.config)['charged_calls'], 1)
        self.assertEqual(self.service.store.queue_status()['jobs']['states'], {'ready_to_save': len(jobs)})
