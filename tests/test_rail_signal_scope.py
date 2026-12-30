"""Exercise actual Codex dispatch, personal delivery and optional Rail ranking."""
from contextvars import copy_context
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
from pathlib import Path
from unittest.mock import patch

from test_knowledge_delivery import DeliveryCase, citations
from hook_delivery import prepare
from knowledge_signals import boosts
from contextrail import Scope, Lease
from contextrail.resident import dispatch


class PersonalSignals(DeliveryCase):
    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.note("ticket", "票据索引", "票据索引优先按顺序号排序。", str(self.root))
        self.query = self.root / "query.json"
        self.registry = self.root / "registry.json"
        self.bind("old")
        row = dict(client="codex", enabled=True, context_assistance=True,
                   native_session_binding="current_files", workspace=str(self.root),
                   scope=asdict(Scope("local", "p", "w", "task")), owner=asdict(Lease("owner",0)),
                   base_snapshot="base", session="reader", store=str(self.root / "rail.sqlite"),
                   context_bytes=8192, hook_bytes=8192, query_binding=str(self.query))
        self.registry.write_text(json.dumps(dict(schema=1, bindings=[row])),encoding="utf-8")
        self.runtime.knowledge_config = {"rail_registry": str(self.registry)}
        self.route = dict(registry=str(self.registry), workspace=str(self.root), client="codex",
                          rail_only=False, replaces_bridge=True)
        self.payload = dict(cwd=str(self.root),session_id="fresh",prompt="票据索引",
                            hook_event_name="UserPromptSubmit",agent_id="fresh")

    def bind(self, session):
        self.query.write_text(json.dumps(dict(schema=1, workspace=str(self.root),task="task",
            memory_home=str(self.root), native_sessions=[dict(client="codex",session=session)])),encoding="utf-8")

    def count_reads(self, fn):
        opened = []
        original = Path.open
        def observe(path,*args,**kwargs):
            if path in (self.registry,self.query):
                opened.append(path)
            return original(path,*args,**kwargs)
        with patch.object(Path,"open",observe):
            result=fn()
        return result,[p.name for p in opened]

    def submit(self, fetch=None):
        return dispatch(self.route,self.root,self.payload,fetch or (lambda event:prepare(self.runtime,event)))

    def test_unbound_turn_reads_once_and_keeps_delivery_and_revocation(self):
        (result,confirm),reads=self.count_reads(self.submit)
        self.assertEqual(citations({"output":result}),["main/ticket"])
        self.assertEqual(reads,["registry.json","query.json"])
        self.assertIsNotNone(confirm)
        self.registry.write_text(json.dumps(dict(schema=1,bindings=[])),encoding="utf-8")
        self.assertFalse(confirm(lambda receipt:self.fail("Revoked receipt acknowledged")))

    def test_different_registry_still_checks_its_own_query(self):
        second = self.root/"second.json"
        second.write_bytes(self.registry.read_bytes())
        self.runtime.knowledge_config["rail_registry"]=str(second)
        (result,_),reads=self.count_reads(self.submit)
        self.assertEqual(citations({"output":result}),["main/ticket"])
        self.assertEqual(reads.count("query.json"),2)

    def test_interrupted_dispatch_cannot_suppress_later_checks(self):
        saved=[]
        def interrupted(event):
            saved.append((copy_context(),event))
            raise RuntimeError("unavailable")
        self.submit(interrupted)
        context,event=saved[0]
        result,reads=self.count_reads(lambda:context.run(prepare,self.runtime,event))
        self.assertEqual(citations(result),["main/ticket"])
        self.assertEqual(reads,["registry.json","query.json"])

    def test_another_session_or_thread_still_performs_selection(self):
        def fetch(event):
            other = dict(event,session_id="neighbor",agent_id="neighbor")
            boosts(self.runtime,other,set())
            copied = copy_context()
            with ThreadPoolExecutor(max_workers=1) as worker:
                worker.submit(copied.run,boosts,self.runtime,event,set()).result(timeout=3)
            return prepare(self.runtime,event)
        (output,_),reads=self.count_reads(lambda:self.submit(fetch))
        self.assertEqual(citations({"output":output}),["main/ticket"])
        self.assertEqual(reads,["registry.json","query.json"]*3)

    def test_new_registration_applies_to_the_very_next_submit(self):
        first,_=self.submit()
        self.assertEqual(citations({"output":first}),["main/ticket"])
        self.bind("fresh")
        # This fixture deliberately has no task store. Becoming bound now
        # requires recovery checks instead of silently using personal memory.
        second,_=self.submit()
        self.assertFalse(second["continue"])
        self.assertIn("stopReason",second)
