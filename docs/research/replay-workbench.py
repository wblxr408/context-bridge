"""Exercise the two-member browser journey with temporary accounts and example materials."""
import argparse
import os
from pathlib import Path
import sys
import tempfile
import threading

from playwright.sync_api import expect, sync_playwright

args = argparse.ArgumentParser()
args.add_argument("--repo", type=Path, required=True)
args.add_argument("--screenshot", type=Path)
opts = args.parse_args()
sys.path.insert(0, str(opts.repo / "app"))
from org_rules import OrgRegistry
from org_web import make_server

with tempfile.TemporaryDirectory() as td, sync_playwright() as p:
    db = Path(td) / "example.sqlite"
    reg = OrgRegistry(db)
    keys = [reg.enroll("采购协作演示组", n, r)["token"] for n, r in (("林青", "member"), ("周立", "reviewer"))]
    srv = make_server(db, 0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        browser = p.chromium.launch(headless=True,channel=os.getenv("BRIDGE_BROWSER_CHANNEL"))
        ctx = browser.new_context(viewport={"width": 1200, "height": 820}, locale="zh-CN")
        ctx.set_default_timeout(6000)
        a, b = ctx.new_page(), ctx.new_page()
        for page, account, token in zip((a, b), ("林青", "周立"), keys):
            page.goto("http://127.0.0.1:%s/" % srv.server_port)
            page.get_by_label("企业标识").fill("采购协作演示组");page.get_by_label("组织内账号").fill(account)
            page.get_by_label("成员口令").fill(token)
            page.get_by_role("button", name="进入工作台").click()
            expect(page.get_by_role("heading", name="规则版本", exact=True)).to_be_visible()

        def click(page, name):
            page.get_by_role("button", name=name, exact=True).click()

        def save(page, name):
            click(page, name)
            expect(page.get_by_role("status")).to_have_text("操作已保存，列表已更新。")

        def refresh(page):
            click(page, "刷新")
            expect(page.get_by_role("status")).to_have_text("已读取最新团队记录。")

        def evidence(text):
            for key,value in [('quote',text),('source_text',text),('operation','采购核验'),('outside_operation','办理考勤'),('fact_at','2026-12-01T09:00:00+08:00')]:
                a.locator(f'[name="{key}"]').fill(value)
            a.locator('[name="outcome"]').select_option('review')
        click(a, "新建提案")
        for label, value in (("规则名称 / 编号", "采购凭证核验"), ("适用范围", "设备报销"),
                             ("规则正文", "将原始凭证附在采购单后。"), ("来源及位置", "采购手册 §4.2（练习资料）")):
            a.get_by_label(label, exact=True).fill(value)
        evidence("将原始凭证附在采购单后。")
        save(a, "提交提案")
        refresh(b)
        click(b, "审核发布")
        save(b, "确认发布")
        refresh(a)
        click(a, "记录使用")
        a.get_by_label("任务标识", exact=True).fill("采购单 042")
        a.get_by_label("结果标识或位置").fill("交付记录 042 / 附件二")
        save(a, "保存使用记录")
        click(a, "基于此版修订")
        a.get_by_label("规则正文").fill("原始凭证须附签署日期。")
        a.get_by_label("来源及位置").fill("采购手册 §4.2 勘误版")
        evidence("原始凭证须附签署日期。")
        save(a, "提交提案")
        refresh(b)
        click(b, "审核发布")
        save(b, "确认发布")
        refresh(a)
        click(a, "复核队列")
        a.get_by_label("搜索当前列表").fill("不存在的结果")
        expect(a.get_by_text("没有符合筛选条件的记录。")).to_be_visible()
        a.get_by_label("搜索当前列表").fill("附件二")
        click(a, "填写复核结论")
        a.get_by_label("复核结论", exact=True).select_option("corrected")
        a.get_by_label("理由与修改依据").fill("已核实签署日期，并补在交付附件二。")
        save(a, "保存复核结论")
        expect(a.get_by_text("已核实签署日期，并补在交付附件二。", exact=True)).to_be_visible()
        refresh(b)
        click(b, "撤回规则")
        b.get_by_label("撤回原因").fill("凭证模板已停用，须以新依据单独审批。")
        save(b, "确认撤回")
        refresh(a)
        click(a, "复核队列")
        expect(a.get_by_text("当前没有生效版本", exact=True)).to_be_visible()
        if opts.screenshot:
            a.screenshot(path=str(opts.screenshot), full_page=True)
        click(a, "填写复核结论")
        a.get_by_label("复核结论", exact=True).select_option("independent")
        a.get_by_label("理由与修改依据").fill("附件已依据专门批复独立核验。")
        save(a, "保存复核结论")
        click(a, "审计记录")
        a.get_by_label("搜索当前列表").fill("附件已依据专门批复独立核验")
        expect(a.get_by_role("heading", name="关闭复核", exact=True)).to_be_visible()
        click(a, "退出 / 切换成员")
        expect(a.get_by_label("成员口令")).to_have_value("")
        expect(a.get_by_role("heading", name="成员登录")).to_be_visible()
        expect(b.get_by_role("heading", name="规则版本", exact=True)).to_be_visible()
        browser.close()
        print("Two browser tabs completed the full example, including both reviews, filtering and isolated sign-out.")
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join()
