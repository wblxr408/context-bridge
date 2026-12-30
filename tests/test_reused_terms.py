"""Consumer regressions for reuse of scoped ranking work across submits."""
from test_knowledge_delivery import DeliveryCase, SCOPE, citations, cards
from admission_fixture import admit_note


class ScopedRanking(DeliveryCase):
    def retrieve(self, text, scope=SCOPE):
        reply = self.runtime.recall(text, scope=scope, mode="text", limit=100)
        return [(r["permalink"], r["score"], r["excerpt"]) for r in reply["results"]]

    def test_same_view_new_questions_then_revocation_and_replacement(self):
        self.note("one", "云端事务", "结算幂等 重试。")
        second = self.note("two", "结算事务", "发票回收。")
        self.note("other", "结算事务", "发票重试。", "D:/Other")
        first = self.retrieve("结算")
        self.assertEqual([r[0] for r in first], ["main/two", "main/one"])
        self.assertEqual(self.retrieve("清理")[0][0], "main/two")
        self.assertEqual(self.retrieve("去重")[0][0], "main/one")
        self.assertEqual(self.retrieve("结算"), first)
        self.assertEqual([r[0] for r in self.retrieve("结算", "D:/Other")], ["main/other"])
        self.assertEqual(self.retrieve("结算"), first)
        admit_note(self.runtime, second, scope="D:/Other")
        self.assertFalse(self.retrieve("清理"))
        self.note("two", "结算事务", "发票审批。")
        self.assertFalse(self.retrieve("清理"))
        self.assertEqual([r[0] for r in self.retrieve("审批")], ["main/two"])

    def test_large_scope_exact_terms_and_protected_suffix(self):
        for i in range(65):
            self.note("pad"+str(i), "事项"+str(i), "归档事项 "+str(i))
        self.note("actual", "查询票据", "ＯＲＢＩＴ 结算凭据，幂等重试。")
        self.note("similar", "查询材料", "ORBIT-2 测试项目。")
        self.note("private", "查验", "- [decision] 企业回款审批独立操作。\n"
                  "- [fact] password=never-publish-this-value")
        for query in ("ORBIT", "去重", "结算", "orbit 结算"):
            self.assertEqual([r[0] for r in self.retrieve(query)], ["main/actual"])
        result = self.ask("企业回款审批独立操作")
        self.assertTrue(cards(result)[0][0]["read_only_pointer"])
        self.assertEqual(cards(result)[0][1], "")
        self.assertNotIn("never-publish-this-value", str(result["output"]))
        self.assertEqual(citations(self.ask("ORBIT 结算凭据")), ["main/actual"])

    def test_unicode_scoring_and_deep_excerpt_remain_stable(self):
        self.note("deep", "结果记录", "前文 " * 480 + "工单 版本校验。")
        self.note("near", "短记录", "校验 ＶＥＲＳＩＯＮ。")
        hits = self.retrieve("版本校验")
        self.assertEqual({h[0] for h in hits}, {"main/deep", "main/near"})
        self.assertIn("版本校验", next(h[2] for h in hits if h[0] == "main/deep"))
        self.assertEqual(self.retrieve("version")[0][0], "main/near")
        self.assertEqual(hits, self.retrieve("版本校验"))
