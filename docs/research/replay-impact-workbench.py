"""Browser acceptance for traceable indirect impact and prospective-only changes."""
import argparse
import os
from pathlib import Path
import sys
import tempfile
import threading
from playwright.sync_api import expect, sync_playwright

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'app'))
from org_rules import OrgRegistry
from org_web import make_server

def run(screenshot=None):
    with tempfile.TemporaryDirectory() as td, sync_playwright() as pw:
        db=Path(td)/'rules.sqlite'
        reg=OrgRegistry(db)
        a=reg.enroll('归档组','甲','member')['token']
        b=reg.enroll('归档组','乙','reviewer')['token']
        def propose(rule,base):
            text='注明依据和位置 '+str(base+1)
            return reg.execute(a,'propose-reviewed',dict(rule=rule,scope='资料归档',text=text,
                   source=f'归档手册 §2 / {rule}@{base+1}',base=base,source_text=text,quote=text,
                   fact_at='2026-12-01T09:00:00+08:00',operation='归档核验',outside_operation='预订会议室',outcome='review'))['version']
        for rule in ['审核要求','下期要求']:
            reg.execute(b,'publish',dict(rule=rule,version=propose(rule,0)))
            reg.execute(a,'use',dict(rule=rule,version=1,scope='资料归档',task='核验',result='证据清单@1'))
            propose(rule,1)
        server=make_server(db,0)
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        try:
            with pw.chromium.launch(headless=True,channel=os.getenv("BRIDGE_BROWSER_CHANNEL")) as browser:
                page=browser.new_page(viewport={'width':1260,'height':860},locale='zh-CN')
                page.set_default_timeout(7000)
                page.goto(f'http://127.0.0.1:{server.server_port}/')
                def button(name,scope=None):
                    return (scope or page).get_by_role('button',name=name,exact=True)
                def saved(name):
                    button(name).click()
                    expect(page.get_by_role('status')).to_contain_text('已保存')
                page.get_by_label('企业标识').fill('归档组');page.get_by_label('组织内账号').fill('乙')
                page.get_by_label('成员口令').fill(b)
                button('进入工作台').click()
                expect(page.get_by_role('heading',name='规则版本',exact=True)).to_be_visible()
                target=button('成果与派生')
                expect(target,'成员必须能登记没有直接用规则的下游交付并追到其上游').to_be_visible()
                target.click()
                button('登记成果').click()
                page.get_by_label('适用范围',exact=True).fill('资料归档')
                page.get_by_label('任务标识',exact=True).fill('答辩')
                page.get_by_label('结果标识或位置',exact=True).fill('汇报材料@1')
                saved('保存成果')
                card=page.locator('article').filter(has=page.get_by_role('heading',name='汇报材料@1',exact=True))
                button('登记上游',card).click()
                page.get_by_label('依据的上游成果').select_option(label='核验 / 证据清单@1')
                saved('保存派生关系')
                expect(card).to_contain_text('核验 / 证据清单@1')
                for rule,policy in [('下期要求','future_only'),('审核要求','historical')]:
                    button('规则版本').click()
                    rulecard=page.locator('article').filter(has=page.get_by_role('heading',name=rule+' · v2',exact=True))
                    button('审核发布',rulecard).click()
                    page.get_by_label('历史结果处理').select_option(policy)
                    saved('确认发布')
                button('复核队列').click()
                expect(page.locator('article')).to_have_count(2)
                indirect=page.locator('article').filter(has=page.get_by_role('heading',name='汇报材料@1',exact=True))
                expect(indirect).to_contain_text('间接影响')
                expect(indirect).to_contain_text('核验 / 证据清单@1 → 答辩 / 汇报材料@1')
                expect(page.locator('#listing')).not_to_contain_text('下期要求')
                if screenshot: page.screenshot(path=screenshot,full_page=True)
                button('填写复核结论',indirect).click()
                page.get_by_label('复核结论',exact=True).select_option('confirmed')
                page.get_by_label('理由与修改依据').fill('已核对汇报中的统计口径和上游清单。')
                saved('保存复核结论')
                expect(indirect).to_contain_text('已关闭')
                # Only the downstream item was confirmed for v2. Its earlier
                # ancestor remains under review and cannot be cited as a v2 use.
                button('规则版本').click()
                active=page.locator('article').filter(has=page.get_by_role('heading',name='审核要求 · v2',exact=True))
                button('撤回规则',active).click()
                page.get_by_label('撤回原因').fill('停止使用现行核验规范。')
                saved('确认撤回')
                button('复核队列').click()
                carry=page.locator('article').filter(has=page.get_by_role('heading',name='汇报材料@1',exact=True)).filter(has_text='待复核')
                expect(carry).to_contain_text('来源于已关闭复核 #')
                expect(carry).not_to_contain_text('核验 / 证据清单@1 →')
                button('审计记录').click()
                event=page.locator('article').filter(has=page.get_by_role('heading',name='发布版本',exact=True)).filter(has_text='下期要求 · v2')
                expect(event).to_contain_text('仅对未来生效')
                expect(event).to_contain_text('新增复核：直接 0，间接 0')
                print('Browser traced direct and indirect results, excluded a future-only change, and linked carried work to the exact closed review.')
        finally:
            server.shutdown();server.server_close();thread.join()

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--screenshot')
    run(parser.parse_args().screenshot)
