"""Run the browser acceptance of the collaborative workbench with Playwright installed."""
import sys,tempfile,threading,json
from pathlib import Path
from playwright.sync_api import sync_playwright,expect
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'app'))
from org_web import make_server
from org_rules import OrgRegistry
with tempfile.TemporaryDirectory() as tmp:
    reg=OrgRegistry(Path(tmp)/'demo.db')
    author=reg.enroll('work','writer')['token'];other=reg.enroll('work','editor')['token']
    with make_server(reg.path,0) as server,sync_playwright() as p:
        threading.Thread(target=server.serve_forever,daemon=True).start()
        browser=p.chromium.launch(channel='msedge',headless=True)
        def login(account,token):
            pg=browser.new_page();pg.set_default_timeout(5000);pg.goto('http://127.0.0.1:'+str(server.server_port))
            pg.get_by_label('企业标识').fill('work');pg.get_by_label('组织内账号').fill(account)
            pg.locator('#credential').fill(token);pg.get_by_role('button',name='进入工作台').click()
            pg.get_by_role('button',name='协作与同步').click();return pg
        try:
            a=login('writer',author)
            a.get_by_role('button',name='规则版本',exact=True).click();a.get_by_role('button',name='新建提案').click()
            for key,value in {'rule':'training-rule','scope':'production','text':'Follow the signoff record.','source':'manual §1','quote':'Approval is required.',
                              'operation':'submit release','outside_operation':'book meeting','source_text':'Approval is required.','fact_at':'2026-12-01T00:00:00Z'}.items():
                a.locator('#fields [name='+key+']').fill(value)
            a.locator('#fields [name=outcome]').select_option('review')
            a.get_by_role('button',name='提交提案').click()
            expect(a.get_by_text('training-rule · v1',exact=True)).to_be_visible()
            a.get_by_role('button',name='协作与同步').click()
            a.get_by_label('草稿标识').fill('shipping');a.get_by_label('规则标识').fill('release')
            a.get_by_label('业务范围',exact=True).fill('production');a.get_by_label('草稿正文').fill('release form required')
            a.get_by_label('来源定位').fill('manual §1')
            a.get_by_text('附案例、证据和判定条件',exact=True).click()
            a.get_by_label('治理材料 JSON').fill(json.dumps({'evidence':[{'id':'e','source':'manual §1','quote':'Approval is required.','stance':'support'}],
                'cases':[{'id':'a','category':'in_scope','facts':{'operation':'ship'},'expect':'review','evidence':'e'},
                         {'id':'b','category':'out_of_scope','facts':{'operation':'room'},'expect':'out_of_scope','evidence':'e'}],
                'policy':{'clauses':[{'when':{'operation':'ship'},'outcome':'review'}],'default':'out_of_scope'}}))
            a.get_by_role('button',name='创建草稿').click()
            expect(a.get_by_text('shipping · r1',exact=True)).to_be_visible()
            b=login('editor',other);b.get_by_role('button',name='打开编辑').click();a.get_by_role('button',name='打开编辑').click()
            b.get_by_label('草稿正文').fill('approval required');b.get_by_role('button',name='保存改动').click()
            expect(b.get_by_text('shipping · r2',exact=True)).to_be_visible()
            a.get_by_label('草稿正文').fill('original proposal');a.get_by_role('button',name='保存改动').click()
            expect(a.get_by_text('存在并发修改，请选择要保留的内容。',exact=True)).to_be_visible()
            a.get_by_role('button',name='以当前版继续编辑').click()
            expect(a.get_by_label('草稿正文')).to_have_value('approval required')
            a.get_by_label('草稿正文').fill('both approvals');a.get_by_role('button',name='保存改动').click()
            expect(a.get_by_text('shipping · r3',exact=True)).to_be_visible()
            a.get_by_role('button',name='冻结送审').click()
            expect(a.get_by_text('送审版本 v1',exact=True)).to_be_visible()
            a.get_by_role('button',name='规则版本',exact=True).click()
            expect(a.get_by_text('both approvals',exact=True)).to_be_visible()
            print('Two member browsers observed concurrent edit, deliberate reconciliation and frozen submission.')
        finally:browser.close();server.shutdown()
