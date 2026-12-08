"""Exercise appointments and account switching through the enterprise workbench."""
import os
import sys
import tempfile
import threading
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "app"))
from org_web import make_server


def run():
    with tempfile.TemporaryDirectory() as temp, sync_playwright() as playwright:
        server = make_server(Path(temp) / "registry.db", 0)
        keys = {account: server.registry.enroll("海棠", account)["token"] for account in ("周", "陈")}
        server.registry.access_admin("enterprise-create", team="海棠", chair="周")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with playwright.chromium.launch(executable_path=os.getenv("BRIDGE_BROWSER_BINARY")) as browser:
                page = browser.new_page(locale="zh-CN")
                page.set_default_timeout(5000)
                page.goto(f"http://127.0.0.1:{server.server_port}/")

                def login(account):
                    page.get_by_label("企业标识").fill("海棠")
                    page.get_by_label("组织内账号").fill(account)
                    page.get_by_label("成员口令").fill(keys[account])
                    page.get_by_role("button", name="进入工作台").click()

                login("周")
                expect(page.locator("#who")).to_contain_text("董事长")
                page.get_by_role("button", name="组织管理").click()
                page.get_by_label("任命账号").fill("陈")
                page.get_by_label("任命身份").select_option("general_manager")
                page.get_by_role("button", name="保存任命").click()
                expect(page.get_by_role("cell", name="陈", exact=True)).to_be_visible()
                page.get_by_role("button", name="退出 / 切换成员").click()
                login("陈")
                expect(page.locator("#who")).to_contain_text("总经理")
                page.get_by_role("button", name="组织管理").click()
                page.get_by_label("新团队名称").fill("产品")
                page.get_by_role("button", name="创建团队").click()
                expect(page.get_by_label("所属团队")).to_contain_text("产品")
        finally:
            server.shutdown()
            thread.join()
            server.server_close()


if __name__ == "__main__":
    run()
