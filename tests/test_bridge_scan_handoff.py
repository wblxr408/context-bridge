"""During maintenance an accepted source is durable and the next source stays pending."""
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
from listener import Service


class ScanHandoff(unittest.TestCase):
    def test_completed_source_is_not_replayed_and_later_source_waits_for_successor(self):
        with tempfile.TemporaryDirectory() as base:
            root=Path(base)
            logs=root/'logs'
            logs.mkdir()
            (root/'vault').mkdir()
            cfg=dict(vault=str(root/'vault'),memory_models=False,sources=[dict(kind='codex',path=str(logs))])
            for identity in ('first','second'):
                records=[
                    dict(type='session_meta',payload=dict(id=identity,cwd=str(root))),
                    dict(type='turn_context',payload=dict(turn_id=identity,cwd=str(root))),
                    dict(type='response_item',payload=dict(type='message',role='user',
                         content=f'Explain the verified change to {identity} and its impact on retries.')),
                    dict(type='event_msg',payload=dict(type='task_complete',turn_id=identity,
                         last_agent_message=f'Our tests confirmed the {identity} change handles retries once.'))]
                (logs/(identity+'.jsonl')).write_text(''.join(json.dumps(r)+'\n' for r in records),encoding='utf-8')
            owner=Service(root,cfg)
            ingest=owner.store.ingest
            def stop_after_commit(*args,**kwargs):
                result=ingest(*args,**kwargs)
                owner.stop.set()
                return result
            try:
                with patch.object(owner.store,'ingest',stop_after_commit):
                    owner.discover()
                accepted=owner.store.db.execute('SELECT id FROM jobs').fetchall()
                self.assertEqual(len(accepted),1,'The next source belongs to the new listener')
            finally:
                owner.memory.close()
                owner.store.db.close()

            successor=Service(root,cfg)
            try:
                successor.discover()
                jobs=[r[0] for r in successor.store.db.execute('SELECT id FROM jobs')]
                self.assertEqual(jobs.count(accepted[0][0]),1)
                self.assertEqual(len(jobs),2)
                self.assertEqual(len(set(jobs)),2)
            finally:
                successor.memory.close()
                successor.store.db.close()
