"""End-to-end listener scheduling and native delivery at the daily use boundary."""
import unittest
import json
from unittest.mock import patch
import test_listener_batches as fixture
listener=fixture.listener
from test_knowledge_delivery import DeliveryCase, citations, SCOPE


class Queue(unittest.TestCase):
    setUp = fixture.ListenerBatches.setUp
    turn = fixture.ListenerBatches.turn
    enqueue = fixture.ListenerBatches.enqueue

    def test_background_work_is_not_an_owner_decision(self):
        for i, prompt in enumerate(("<heartbeat>\n  <automation_id>abc</automation_id>默认检查任务进度</heartbeat>",
                                    "# Workflow authoring reference\n\nA workflow 默认采用示例")):
            path=self.turn(str(i),prompt,"已处理。"*60,turn=str(i))
            self.service.store.ingest(path,"codex")
        self.now+=31
        self.service.process_one()
        self.assertEqual(len(self.calls),0)
        self.assertEqual(self.service.store.db.execute("select count(*) from jobs where state='filtered'").fetchone()[0],2)

    def test_correction_before_old_and_routine(self):
        old,_=self.enqueue("first")
        self.now+=8000
        fix,_=self.enqueue("correction",phrase="纠正之前的错误，改用稳定交易号")
        self.now+=3
        self.enqueue("ordinary")
        self.now+=31
        self.service.process_one()
        self.assertEqual(self.calls[0]["batch"][0]["id"],fix)
        self.assertIn(old,{e["id"] for e in self.calls[0]["batch"]})

    def test_budget_waits_for_rolling_release_after_refusal(self):
        job,_=self.enqueue("budget")
        self.now+=31
        with patch.object(listener,"judge",side_effect=RuntimeError("NO_INFERENCE: unavailable")):
            self.service.process_one()
        db=self.service.store.db
        self.config["max_tokens_per_day"]=50000
        with db: db.execute("insert into calls(started,tokens) values(?,?)",(self.now,40000))
        self.now+=301
        self.service.process_one()
        self.assertGreater(db.execute("select available from jobs where id=?",(job,)).fetchone()[0],self.now+85000)

    def test_refused_model_uses_configured_replacement_once(self):
        job,_=self.enqueue("route")
        self.now+=31
        self.config["capture_fallback_model"]="working-model"
        with patch.object(listener,"judge",side_effect=RuntimeError("NO_INFERENCE: model_not_found")):
            self.service.process_one()
        self.now+=301
        with patch.object(listener,"judge",wraps=listener.judge) as called:
            self.service.process_one()
        self.assertEqual(called.call_args.args[0]["model"],"working-model")
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.calls[0]["batch"][0]["id"],job)

    def test_scoped_preference_beats_full_budget_but_one_off_does_not(self):
        self.config["max_calls_per_day"]=0
        for key,request in [("permanent","我的长期偏好是：仅在本项目中处理退款时，默认保留交易原始凭据。"),
                       ("once","我的长期偏好是：仅在本项目中处理退款时，这次临时默认改用测试数据。")]:
            path=self.turn(key,request,"已记录。",turn=key)
            self.service.store.ingest(path,"codex")
        self.now+=31
        self.service.process_one()
        entries=self.service.store.db.execute("SELECT state, result from jobs order by created,rowid").fetchall()
        self.assertEqual(entries[0]["state"],"awaiting_index")
        self.assertNotEqual(entries[1]["state"],"awaiting_index")
        self.assertEqual(len(self.calls),0)

    def test_legacy_oversize_client_artifact_no_longer_needs_review(self):
        path=self.turn("skill","# Update Config Skill\n\n默认使用示例","已完成操作。"*30)
        self.service.store.ingest(path,"codex")
        db=self.service.store.db
        with db: db.execute("UPDATE jobs SET state='context_budget_blocked',error='capture_exceeds_daily_budget'")
        self.service.process_one()
        self.assertEqual(db.execute("select state from jobs").fetchone()[0],"filtered")
        self.assertEqual(len(self.calls),0)

    def test_unfunded_minimum_capture_does_not_read_more_memory(self):
        self.config["max_tokens_per_day"]=50000
        self.enqueue("capacity")
        db=self.service.store.db
        with db:db.execute("insert into calls(started,tokens) values(?,?)",(self.now,35000))
        self.now+=31
        with patch.object(listener,"existing_notes",return_value=[]) as lookup:
            self.service.process_one()
        self.assertEqual(lookup.call_count,0)
        self.assertGreater(db.execute("select available from jobs").fetchone()[0],self.now+85000)

    def test_new_work_avoids_recently_refused_model(self):
        self.enqueue("refused")
        self.config["capture_fallback_model"]="local-secondary"
        self.now+=31
        with patch.object(listener,"judge",side_effect=RuntimeError("NO_INFERENCE: model_not_found")):
            self.service.process_one()
        newer,_=self.enqueue("recent",phrase="纠正之前的错误，改用合同号")
        self.now+=31
        with patch.object(listener,"judge",wraps=listener.judge) as called:
            self.service.process_one()
        self.assertEqual(called.call_args.args[0]["model"],"local-secondary")
        self.assertEqual(self.calls[-1]["batch"][0]["id"],newer)

from test_knowledge_delivery import cards
from native_event_stream import begin_hook_window
from knowledge_feedback import report
from memory_runtime import scope_key

class Daily(DeliveryCase):
    def test_unambiguous_scope_is_reference_not_admission(self):
        with self.runtime.db:
            self.runtime.db.executemany("insert into admission_scope_aliases values(?,?,?)",
                [("d:/contextrail","project:contextrail","reviewed"),("d:/books","project:books","reviewed")])
        path=self.note("project","ContextRail 恢复策略","适用范围 D:/ContextRail。恢复需核对原件。","unknown",approved=False)
        audit=self.runtime.governance("main/project",refresh=True)
        self.assertEqual(audit.get("scope_candidate"),"project:contextrail")
        self.assertFalse(audit["usable_as_current"])
        self.assertEqual(citations(self.ask("恢复策略核对原件")),[])
        self.note("project","ContextRail 恢复策略","适用范围 D:/ContextRail 与 D:/books。","unknown",approved=False)
        self.assertIsNone(self.runtime.governance("main/project",refresh=True).get("scope_candidate"))

    def rule(self):
        self.note("settle","结算回调幂等",
            "- [条件] 仅限退款重试\n- [做法] 结算回调必须保留业务键\n- [例外] 禁止缓存支付密码\n- [验收] 重放结算回调确认仅生成一笔退款")

    def test_compact_conditions_preserve_action_and_exception(self):
        self.rule()
        reply=cards(self.ask("实现代码，处理结算回调幂等"))
        self.assertEqual(len(reply),1)
        self.assertEqual(reply[0][0].get("rule"),dict(when=["仅限退款重试"],action=["结算回调必须保留业务键"],avoid=["禁止缓存支付密码"]))
        self.assertEqual(reply[0][1],"")

    def test_verification_follows_same_task_without_repeating_implementation(self):
        self.rule()
        first=self.ask("实现代码，处理结算回调幂等")
        self.deliver(first)
        check=dict(hook_event_name="PreToolUse",tool_name="exec_command",tool_input={"cmd":"python -m pytest -q"})
        self.assertEqual(citations(self.ask("",session_id="another",**check)),[])
        second=self.ask("",**check)
        self.assertEqual(citations(second),["main/settle"])
        self.assertEqual(cards(second)[0][0]["rule"],dict(when=["仅限退款重试"],verify=["重放结算回调确认仅生成一笔退款"],avoid=["禁止缓存支付密码"]))
        self.deliver(second)
        self.assertEqual(citations(self.ask("",**check)),[])

    def test_plan_and_edit_are_distinct(self):
        self.note("design","退款回调设计","- [条件] 仅限退款回调\n- [设计] 事务边界按商户划分\n- [做法] refund.py 必须持久化退款流水")
        first=self.ask("制定退款回调设计方案")
        self.assertEqual(cards(first)[0][0].get("rule",{}).get("plan"),["事务边界按商户划分"])
        self.deliver(first)
        patch="*** Begin Patch\n*** Update File: refund.py\n*** End Patch"
        second=self.ask("",hook_event_name="PreToolUse",tool_name="apply_patch",tool_input={"patch":patch})
        self.assertEqual(citations(second),["main/design"])

    def test_two_independent_conditions_stay_attached_to_their_own_action(self):
        self.note("paired","回调分区","- [条件] 退款回调\n- [做法] 需要订单号\n- [条件] 撤销回调\n- [做法] 需要原始批次")
        result=cards(self.ask("实现代码处理退款回调分区"))
        self.assertEqual(len(result),1)
        self.assertIsNone(result[0][0].get("rule"))
        self.assertEqual(result[0][1],self.runtime.notes()[0]["content"].strip())

    def test_plain_reviewed_spans_can_be_delivered_by_stage(self):
        from admission import review
        from memory_runtime import parse_note
        parts=["替换项目 Hook 时，","必须使用旧条目的原位置。","不得调整个人钩子。","验收两次替换后执行一次。"]
        path=self.note("upgrade","升级项目 Hook", "".join(parts),approved=False)
        review(self.runtime.db,parse_note(path,self.vault),"accepted",SCOPE,"observed upgrade",
            {"current_spans":parts,"rule_roles":["when","action","avoid","verify"],
             "effective_metadata":{"status":"verified","type":"pattern","verified_at":__import__("datetime").date.today().isoformat()}})
        reply=self.ask("改代码升级项目 Hook")
        self.assertEqual(cards(reply)[0][0].get("rule"),dict(when=parts[:1],action=parts[1:2],avoid=parts[2:3]))

    def test_degraded_hook_preserves_reviewed_lookup_without_changing_search_api(self):
        from hook_delivery import prepare
        from admission import review
        from memory_runtime import parse_note
        text="历史请求可在证据撤销后结算。"
        path=self.note("spent","记账边界",text,approved=False)
        review(self.runtime.db,parse_note(path,self.vault),"accepted",SCOPE,"verified",
             dict(review_method="scoped_consumer_evidence",current_spans=[text],
                  lookup_terms=[dict(span=0,when=[["已扣费"],["撤回"]])],
                  effective_metadata=dict(status="verified",type="pattern",verified_at=__import__("datetime").date.today().isoformat())))
        payload=dict(cwd=SCOPE,session_id="fallback",prompt="已扣费，凭据撤回怎么办？")
        self.assertEqual(citations(prepare(self.runtime,payload,mode="text")),["main/spent"])
        self.assertEqual(citations(prepare(self.runtime,dict(payload,prompt='"已扣费" AND "撤回"'),mode="text")),[])

    def test_listener_delivery_survives_native_receipt_flush(self):
        from resource_broker import ResourceBroker
        from knowledge_events import for_transport
        import time
        self.rule()
        self.runtime._catalog_events=True
        self.runtime.catalog_reconcile()
        self.runtime.catalog._index_pending()
        self.runtime.query_revision()
        owner=ResourceBroker(self.root,{})
        owner.attach_context(self.runtime)
        self.addCleanup(owner.close)
        def send(**fields):
            payload=for_transport(dict(cwd=SCOPE,session_id="staged",**fields))
            reply=owner.execute(dict(method="engineering/prepare_hook",id=1,
                params=dict(payload=payload,deadline=time.monotonic()+1,max_chars=6000)))["result"]["structuredContent"]["result"]
            if reply["receipt"]:
                owner.execute(dict(method="engineering/ack_context",id=2,params=dict(receipt=reply["receipt"])))
                owner.flush_context()
            return citations(reply)
        self.assertEqual(send(prompt="实现代码，处理结算回调幂等"),["main/settle"])
        check=dict(hook_event_name="PreToolUse",tool_name="Bash",tool_input={"command":"python -m pytest -q"})
        self.assertEqual(send(**check),["main/settle"])
        self.assertEqual(send(**check),[])

    def test_failure_description_is_not_an_instruction(self):
        self.note("old","撤销历史问题","- [failure] 原文撤销时，旧版错误显示成功。")
        result=cards(self.ask("原文撤销时旧版显示什么？"))
        self.assertEqual(len(result),1)
        self.assertIsNone(result[0][0].get("rule"))

    def test_plain_condition_stays_with_its_consequence(self):
        self.note("raw","原文撤销处理","原文撤销时，保持历史账本可核对。禁止重新交付旧正文。")
        result=cards(self.ask("原文撤销后怎样核对历史账本？"))
        self.assertEqual(result[0][0].get("rule"),{"when":["原文撤销时"],"action":["保持历史账本可核对。"],"avoid":["禁止重新交付旧正文。"]})

    def test_no_cross_command_subject(self):
        self.rule()
        self.deliver(self.ask("实现代码，处理结算回调幂等"))
        self.assertEqual(citations(self.ask("",hook_event_name="PreToolUse",tool_name="exec_command",
            tool_input={"cmd":"python -m pytest -q\ncat secret.py"})),[])

    def test_verify_miss_does_not_prevent_later_subject(self):
        self.rule()
        check=dict(hook_event_name="PreToolUse",tool_name="exec_command",tool_input={"cmd":"python -m pytest -q"})
        self.deliver(self.ask("",**check))
        self.deliver(self.ask("实现代码，处理结算回调幂等"))
        self.assertEqual(citations(self.ask("",**check)),["main/settle"])

class Feedback(unittest.TestCase):
    setUp=fixture.ListenerBatches.setUp
    turn=fixture.ListenerBatches.turn

    def exercise(self,user,final,other=False,reply=None):
        from memory_runtime import MemoryRuntime,markdown
        from admission_fixture import admit_note
        from hook_delivery import prepare,acknowledge
        runtime=MemoryRuntime(self.vault,self.home/"state.sqlite",use_models=False)
        self.addCleanup(runtime.close)
        path=self.vault/"usage.md"
        path.write_text(markdown(dict(title="退款回调幂等",scope=SCOPE,permalink="main/usage"),"退款回调必须保留原始业务键。"),encoding="utf8")
        admit_note(runtime,path)
        proof=self.vault/"outcome.md"
        proof.write_text(markdown(dict(title="核验结果",scope=SCOPE,permalink="main/outcome"),"独立回放通过，重复请求仅有一笔入账。"),encoding="utf8")
        admit_note(runtime,proof)
        transcript=self.turn("log",user,final,cwd=SCOPE)
        payload=dict(session_id="session",cwd=SCOPE,prompt="退款回调如何保留原始业务键？",_native_hook_client="codex",transcript_path=str(transcript))
        begin_hook_window(self.home,"codex",dict(payload,source="startup"))
        result=prepare(runtime,payload)
        self.assertEqual(citations(result),["main/usage"])
        acknowledge(runtime,result["receipt"])
        if other: transcript=self.turn("other",user,final,cwd=SCOPE)
        self.now+=8
        for _ in range(2):
            self.service.store.ingest(transcript,"codex")
            self.service.process_one()
        if reply:
            self.now+=10
            with transcript.open("a",encoding="utf8") as out:
                for record in [{"type":"response_item","payload":{"type":"message","role":"user","content":reply}},
                               {"type":"event_msg","payload":{"type":"turn_complete","turn_id":"next","last_agent_message":"收到。"}}]:
                    out.write(json.dumps(record,ensure_ascii=False)+"\n")
            self.service.store.ingest(transcript,"codex")
            self.service.process_one()
        self.metrics=report(runtime.db,scope_key(SCOPE))
        return citations(prepare(runtime,dict(payload,session_id="new",_native_hook_client=None)))

    def test_explicit_adoption_linked_to_current_receipt(self):
        self.exercise("处理退款","已采用 [退款回调幂等](memory://main/usage) 的约束。")
        self.assertEqual(self.metrics["used"],1)
        self.assertEqual(self.metrics["helpful"],0)

    def test_owner_correction_suspends_old_advice(self):
        result=self.exercise("纠正：memory://main/usage 已失效，以后不再采用。","已了解。")
        self.assertEqual(result,[])
        self.assertEqual(self.metrics.get("pending_corrections"),1)

    def test_no_adoption_on_mention_or_transcript_collision(self):
        self.exercise("查看","没有采用 memory://main/usage。")
        self.assertEqual(self.metrics["used"],0)
    def test_negated_correction_does_not_suspend(self):
        self.assertEqual(self.exercise("纠正：memory://main/usage 并没有失效，仍然适用。","了解。"),["main/usage"])

    def test_busy_feedback_preserves_event_and_allows_capture(self):
        import sqlite3
        with patch("knowledge_feedback.observe",side_effect=sqlite3.OperationalError("database is locked")):
            try:self.exercise("使用退款约定","已采用 memory://main/usage。")
            except sqlite3.OperationalError:self.fail("Feedback contention stopped the capture worker")
        self.service.process_one()
        self.assertEqual(report(self.service.store.db,scope_key(SCOPE))["used"],1)

    def test_wrong_stream(self):
        self.exercise("查看","已采用 memory://main/usage。",other=True)
        self.assertEqual(self.metrics["used"],0)

    def test_owner_result_requires_independent_evidence(self):
        self.exercise("已采用 memory://main/usage，验证通过，依据 memory://main/outcome。","记录验证。")
        self.assertEqual((self.metrics["used"],self.metrics["helpful"]),(1,1))

    def test_self_attestation_does_not_grant_positive_feedback(self):
        self.exercise("已采用 memory://main/usage，验证通过，依据 memory://main/usage。","记录验证。")
        self.assertEqual(self.metrics["helpful"],0)

    def test_adoption_by_verbatim_implemented_rule_without_url(self):
        self.exercise("处理退款","已经按这条规则实现了：退款回调必须保留原始业务键。")
        self.assertEqual(self.metrics["used"],1)
    def test_natural_correction_by_complete_claim(self):
        self.assertEqual(self.exercise("之前说的“退款回调必须保留原始业务键。”有误，撤回这条规则。","记录。"),[])
    def test_reject_unrelated_path_with_same_name(self):
        self.exercise("处理退款","已采用 [退款回调幂等](D:/other/usage.md) 的约束。")
        self.assertEqual(self.metrics["used"],0)

    def test_unrelated_evidence_cannot_confirm_a_result(self):
        self.exercise("已采用 memory://main/usage，验证通过，依据 memory://main/other。","记录验证。")
        self.assertEqual(self.metrics["helpful"],0)

    def test_immediate_correction_after_one_adopted_claim(self):
        self.assertEqual(self.exercise("处理退款","已采用 memory://main/usage。",
                         reply="刚才那条建议有误，请撤回。"),[])
        self.assertEqual(self.metrics["pending_corrections"],1)

    def test_unattributed_correction_does_not_hold_an_unrelated_source(self):
        self.assertEqual(self.exercise("处理退款","已了解。",
                         reply="刚才那条建议有误，请撤回。"),["main/usage"])
