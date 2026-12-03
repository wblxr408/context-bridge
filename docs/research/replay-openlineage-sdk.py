"""Exercise the official OpenLineage Python HTTP transport against the local native receiver.
uv run --no-project --with openlineage-python==1.53.0 python docs/research/replay-openlineage-sdk.py
"""
from datetime import datetime, timezone
import os, sys, tempfile, threading, uuid
from pathlib import Path
from importlib.metadata import version
from openlineage.client import OpenLineageClient
from openlineage.client.run import Dataset, Job, Run, RunEvent, RunState
from openlineage.client.transport.http import ApiKeyTokenProvider, HttpConfig, HttpTransport

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'app'))
from org_rules import OrgRegistry
from org_workflow_worker import bind, make_receiver, run_job

def main():
    with tempfile.TemporaryDirectory() as td:
        incoming=Path(td)/'receiver.sqlite';outgoing=Path(td)/'sender.sqlite'
        receiver=OrgRegistry(incoming);reader=receiver.enroll('receiver','producer')['token']
        api=make_receiver(incoming,'receiver','reports',0);th=threading.Thread(target=api.serve_forever,daemon=True);th.start()
        url=f'http://127.0.0.1:{api.server_port}';space='bridge.sdk.report';slot='BRIDGE_SDK_REPLAY_TOKEN'
        old=os.environ.get(slot);os.environ[slot]=reader
        try:
            bind(incoming,'receiver','reports','openlineage',url,space,token_env=slot)
            client=OpenLineageClient(transport=HttpTransport(HttpConfig(url=url,auth=ApiKeyTokenProvider({'apiKey':reader}))))
            run=Run(runId=str(uuid.uuid4()));job=Job(namespace=space,name='official-python-replay')
            for state in (RunState.START,RunState.COMPLETE):
                event=RunEvent(eventType=state,eventTime=datetime.now(timezone.utc).isoformat(),
                               run=run,job=job,producer='https://github.com/wblxr408/context-bridge',
                               inputs=[Dataset(namespace=space,name='rule-v1')],outputs=[Dataset(namespace=space,name='report')])
                client.emit(event)
            independent=OrgRegistry(outgoing)
            a=independent.enroll('publisher','owner')['token'];b=independent.enroll('publisher','reviewer','reviewer')['token']
            bind(outgoing,'publisher','reports','openlineage',url,space,token_env=slot)
            independent.execute(a,'knowledge_sources',dict(scope='reports',source_id='Guide',text='Use the signed record',
                                                           fact_at='2026-01-02T00:00:00Z'))
            independent.execute(a,'knowledge_propose',dict(rule='R',scope='reports',base=0,text='Use the signed record',source='Guide',
                evidence=[dict(id='e',source='Guide',quote='signed record',stance='support')],
                cases=[dict(id='review',category='in_scope',facts={'operation':'review'},expect='allow',evidence='e'),
                       dict(id='other',category='out_of_scope',facts={'operation':'other'},expect='out_of_scope',evidence='e')],
                policy={'clauses':[{'when':{'operation':'review'},'outcome':'allow'}],'default':'out_of_scope'}))
            independent.execute(b,'publish',dict(rule='R',version=1))
            independent.execute(a,'use',dict(rule='R',version=1,scope='reports',task='review',result='export-v1'))
            j=independent.execute(a,'workflow-enqueue',dict(key='sdk-trial',rule='R',version=1,scope='reports',task='review',
                                    result='export-v1',adapter='openlineage',external_id='bridge-dispatch'))
            assert run_job(outgoing,j['id'])['status']=='done'
            board=receiver.execute(reader,'view',{})
            events=[r['record'] for r in board['external_records']]
            assert len(events)==4 and not board['uses']
            for name in ('official-python-replay','bridge-dispatch'):
                selected=[e for e in events if e['job']['name']==name]
                assert {r['eventType'] for r in selected}=={'START','COMPLETE'}
                assert len({r['run']['runId'] for r in selected})==1
            print(f"openlineage-python {version('openlineage-python')}: official SDK and durable sender each delivered two phases; four native RunEvents, zero inferred uses.")
        finally:
            if old is None:os.environ.pop(slot,None)
            else:os.environ[slot]=old
            api.shutdown();api.server_close();th.join()

if __name__=='__main__':main()
