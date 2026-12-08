"""Browser workflow over a fresh registry; no browser credentials captured."""
from pathlib import Path
import argparse,json,os,sys,tempfile,threading
from playwright.sync_api import expect,sync_playwright
ROOT=Path(__file__).resolve().parents[2];sys.path.insert(0,str(ROOT/'app'))
from org_web import make_server
def run():
    with tempfile.TemporaryDirectory() as d,sync_playwright() as pw:
        server=make_server(Path(d)/'demo.db',0);member=server.registry.enroll('采购研究小组','提案成员')['token']
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            with pw.chromium.launch(headless=True,executable_path=os.getenv('BRIDGE_BROWSER_BINARY')) as browser:
                page=browser.new_page(viewport={'width':1450,'height':1100},locale='zh-CN')
                page.set_default_timeout(10000);page.goto(f'http://127.0.0.1:{server.server_port}/')
                page.get_by_label('企业标识').fill('采购研究小组');page.get_by_label('组织内账号').fill('提案成员')
                page.get_by_label('成员口令').fill(member);page.get_by_role('button',name='进入工作台',exact=True).click()
                page.get_by_role('button',name='提案与依据',exact=True).click()
                expect(page.get_by_role('heading',name='案例、依据与规则判定')).to_be_visible()
                select=page.get_by_label('知识操作');scope=page.get_by_label('知识项目范围');scope.fill('采购研究')
                execute=page.get_by_role('button',name='执行',exact=True)
                select.select_option('sources')
                page.get_by_label('原文标识',exact=True).fill('采购会议原件')
                page.get_by_label('原文；可识别',exact=False).fill('采购人员可以提交报销凭证。')
                execute.click();expect(execute).to_be_enabled()
                select.select_option('propose')
                page.get_by_label('规则标识',exact=True).fill('采购凭证')
                page.get_by_label('条款正文').fill('采购人员可以提交报销凭证。')
                page.get_by_label('原文标识',exact=True).fill('采购会议原件')
                page.get_by_label('来自该原文的完整引句').fill('采购人员可以提交报销凭证。')
                page.get_by_label('适用案例的操作').fill('submit_reimbursement')
                page.get_by_label('范围外案例的操作').fill('request_leave')
                execute.click();expect(execute).to_be_enabled();select.select_option('view');execute.click()
                table=page.get_by_role('table').filter(has=page.get_by_role('columnheader',name='发布人'))
                expect(table.get_by_role('cell',name='采购凭证')).to_be_visible();expect(table).to_contain_text('1 / 2')
                page.get_by_text('查看带原文与编号的完整记录',exact=True).click()
                raw=page.locator('details[open] pre');expect(raw).to_contain_text('采购人员可以提交报销凭证。')
                record=json.loads(raw.inner_text());b=next(z for z in record['bundles'] if z['rule']=='采购凭证')
                return {'client':'Playwright Chromium '+browser.version,'scope':record['scope'],'task':'源自页面的原文登记及双案例提案','proposal':{'rule':b['rule'],'version':b['version'],'status':b['status'],'author':b['author'],'source':b['source'],'evidence':b['evidence'],'cases':b['cases']},'actors':'synthetic member; no real users','authoritative_publication_performed':False}
        finally:server.shutdown();server.server_close();thread.join()
if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--out',required=True);args=parser.parse_args();out=run()
    with open(args.out,'x',encoding='utf-8') as f:json.dump(out,f,ensure_ascii=False,indent=2)
    print(out['client'],out['proposal']['status'])
