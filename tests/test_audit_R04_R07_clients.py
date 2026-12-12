"""Local ASGI request contracts for task lists and explicit resumption."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
from starlette.testclient import TestClient
from otari_workbench import create_app


class Workflow:
    def __init__(self):
        self.config = {'research': {'mcp_server_ids': []}}
        self.task = dict(id='a', status='paused', query='evidence', created_at='2026-11-04',
                         can_resume=False, resume_reason='configuration',version='1')
        self.memory = SimpleNamespace(lock=threading.RLock())
        self.dispatched = []

    def get(self, task_id):
        return {**self.task, 'event':{'private':'original'}, 'steps':[{'messages':[{'content':'source'}]}]}

    def list(self):
        return [self.task]

    def page(self,limit=30,cursor=None,status=None):
        return dict(items=[self.task] if status=='paused' and limit==1 and cursor=='previous' else [],
                    total=2,next_cursor=None)

    def progress(self,task_id):
        return self.task

    def run(self,task_id):
        self.dispatched.append(task_id)

    def rebind(self,task_id):
        if self.task['resume_reason'] != 'configuration' or not self.config['research']['mcp_server_ids']:
            raise ValueError
        self.task.update(status='pending',can_resume=True,resume_reason=None)
        return self.task


class Workbench(unittest.TestCase):
    def setUp(self):
        self.flow=Workflow()
        self.client=self.enterContext(TestClient(create_app(self.flow),base_url='http://localhost'))

    def test_r04_explicit_rebind(self):
        self.flow.config['research']['mcp_server_ids']=['server']
        self.assertEqual(self.client.post('/api/tasks/a/rebind',json={'api_key':'unused'}).status_code,400)
        self.assertEqual(self.client.post('/api/tasks/a/rebind',json={}).status_code,202)
        self.assertEqual(self.flow.dispatched,['a'])

    def test_r04_reload_only_the_bound_file(self):
        path=Path(self.enterContext(tempfile.TemporaryDirectory()))/'workbench.json'
        path.write_text(json.dumps(self.flow.config),encoding='utf-8')
        try:
            app=create_app(self.flow,config_path=path)
        except TypeError as exc:
            self.fail(str(exc))
        with TestClient(app,base_url='http://localhost') as client:
            self.assertEqual(client.post('/api/tasks/a/rebind',json={}).status_code,409)
            path.write_text(json.dumps({'research':{'mcp_server_ids':['new']}}),encoding='utf-8')
            self.assertEqual(client.post('/api/tasks/a/rebind',json={}).status_code,202)
        self.assertEqual(self.flow.dispatched,['a'])

    def test_r05_disallow_unknown_delivery(self):
        self.flow.task.update(resume_reason='reconciliation_required')
        self.assertEqual(self.client.post('/api/tasks/a/resume').status_code,409)
        self.assertEqual(self.flow.dispatched,[])

    def test_r05_only_one_pending_receipt(self):
        from concurrent.futures import ThreadPoolExecutor
        self.flow.task.update(status='pending',can_resume=True,resume_reason=None)
        started,finish=threading.Event(),threading.Event()
        def waiting(task_id):
            started.set()
            finish.wait(5)
            self.flow.dispatched.append(task_id)
        self.flow.run=waiting
        with ThreadPoolExecutor(max_workers=1) as executor:
            first=executor.submit(self.client.post,'/api/tasks/a/resume')
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(self.client.post('/api/tasks/a/resume').status_code,409)
            finally:
                finish.set()
            self.assertEqual(first.result().status_code,202)
        self.assertEqual(self.flow.dispatched,['a'])

    def test_r06_paged(self):
        page=self.client.get('/api/tasks?limit=1&cursor=previous&status=paused').json()
        self.assertEqual(page,{'items':[self.flow.task], 'total':2,'next_cursor':None})

    def test_r07_progress_only(self):
        response=self.client.get('/api/tasks/a/progress')
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json(),self.flow.task)
