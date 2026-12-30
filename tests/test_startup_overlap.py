"""The listener may start native work early but may not expose unreconciled data."""
import json
import os
import sys
import threading
import time
import unittest
from unittest.mock import patch
import test_listener_catalog_resource as owner_fixture
from resource_client import rpc
from resource_broker import ResourceBroker
from memory_runtime import MemoryRuntime
import listener


class Startup(unittest.TestCase):
    setUp=owner_fixture.ListenerCatalogResource.setUp
    stop=owner_fixture.ListenerCatalogResource.stop
    start=owner_fixture.ListenerCatalogResource.start

    def test_aborted_startup_releases_silent_discovery(self):
        # A native child which accepts initialize but never answers it must
        # not tie up the service lock for the full business request budget.
        self.config['resource_manager'].update(warm_on_start=True,request_seconds=3)
        command=[sys.executable,'-u','-c',"""
import sys,time
sys.stdin.readline()
sys.stdin.readline()
time.sleep(12)
"""]
        broker=ResourceBroker(self.home,self.config,worker_command=command)
        broker.prewarm()
        try:
            deadline=time.monotonic()+3
            while broker.serial<1 and time.monotonic()<deadline:
                time.sleep(.01)
            self.assertEqual(broker.serial,1)
        finally:
            t=time.monotonic()
            broker.close()
        self.assertLess(time.monotonic()-t,1)
        self.assertIsNone(broker.worker_pid)

    def test_locked_startup_hint_cannot_interrupt_readiness(self):
        from pathlib import Path
        original=Path.unlink
        marker=self.home/'listener-starting.json'
        denied=[]
        def locked(path,*args,**kw):
            if path==marker and not denied:
                denied.append(True)
                raise PermissionError('Windows concurrent reader')
            return original(path,*args,**kw)
        with patch.object(Path,'unlink',locked):
            owner_fixture.ListenerCatalogResource.note(self,'ready.md','ORBIT recovers under concurrent startup.')
            self.start()
            self.assertTrue(denied)
            owner_fixture.ListenerCatalogResource.recall(self,['main/ready'])
            self.assertFalse(marker.exists())
            self.stop()

    def test_native_init_overlaps_reconciliation_without_early_access(self):
        self.config['resource_manager']['warm_on_start']=True
        marker=self.home/'listener-starting.json'
        endpoint=self.home/'resource-endpoint.json'
        # An isolated native peer with a real initialize / list handshake.
        command=[sys.executable,'-u','-c',"""
import sys,json
assert sys.stdin.readline().strip()=='GO'
for raw in sys.stdin:
    q=json.loads(raw)
    if 'id' not in q: continue
    result={'capabilities':{'tools':{}}} if q['method']=='initialize' else {'tools':[{'name':'fixture_read'}]}
    print(json.dumps(dict(jsonrpc='2.0',id=q['id'],result=result)),flush=True)
"""]
        seen=[]
        original=ResourceBroker.__init__
        def create(owner,*args,**kwargs):
            original(owner,*args,**kwargs,worker_command=command)
            seen.append(owner)
        ready=threading.Event()
        entered=threading.Event()
        proceed=threading.Event()
        reconcile=MemoryRuntime.catalog_reconcile
        def blocked(memory,*a,**kw):
            if threading.current_thread()==self.thread and not entered.is_set():
                entered.set()
                proceed.wait(7)
            return reconcile(memory,*a,**kw)
        def run():
            self.service=listener.Service(self.home,self.config)
            self.service._on_memory_ready=ready.set
            try:self.service.run()
            except BaseException as exc:self.errors.append(exc)
            finally:self.service.store.db.close()
        with patch.object(ResourceBroker,'__init__',create),patch.object(MemoryRuntime,'catalog_reconcile',blocked):
            self.thread=threading.Thread(target=run,daemon=True)
            self.thread.start()
            try:
                self.assertTrue(entered.wait(4),self.errors)
                self.assertFalse(endpoint.exists())
                self.assertTrue(marker.exists(),'Clients must distinguish active startup from offline')
                hint=json.loads(marker.read_text(encoding='utf8'))
                self.assertEqual(hint['pid'],os.getpid())
                self.assertLess(abs(time.time()-hint['started']),6)
                self.assertTrue(seen and seen[0].discovery_ready.wait(4),'Native handshake serialized behind reconciliation')
                self.assertFalse(endpoint.exists())
            finally:
                proceed.set()
            self.assertTrue(ready.wait(5),self.errors)
            self.assertFalse(marker.exists())
            page=rpc(self.home,dict(method='tools/list',id='public'),timeout=1)
            self.assertIn('fixture_read',[v['name'] for v in page['result']['tools']])
            self.assertEqual([owner.starts for owner in seen],[1])
            self.stop()
        self.assertFalse(marker.exists())
