"""Independent SQLite owners. Interleave real dispatch, version publication and restart."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'app'))
from memory_runtime import MemoryRuntime, parse_note
from otari_gateway import GatewayError, GatewayReply
from otari_mcp import PublishedSources
from otari_workflow import ResearchWorkflow


class IndependentOwners(unittest.TestCase):
    def setUp(self):
        directory=tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home=Path(directory.name)
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                                     BASIC_MEMORY_CONFIG_DIR=str(self.home)))
        self.vault=self.home/'vault'
        self.vault.mkdir()
        self.config={'max_tokens_per_day':1000000,'max_calls_per_day':10,'max_calls_per_hour':10,
                     'otari':{'models':{'research':'offline','reflect':'offline'}},
                     'research':{'official_domains':['docs.example.org']}}
        self.address='https://docs.example.org/rules'

    def runtime(self):
        memory=MemoryRuntime(self.vault,self.home/'state.sqlite',use_models=False)
        self.addCleanup(memory.close)
        return memory

    def flow(self,memory,reply,body):
        return ResearchWorkflow(memory,self.config,
                    gateway_factory=lambda config:SimpleNamespace(complete=reply),
                    source_loader=lambda url:dict(url=url,text=body))

    def test_r01_successor_owns_answer_billing_and_restart_after_late_network_outcome(self):
        for failed in [True,False]:
            with self.subTest(late_failure=failed):
                left,right=self.runtime(),self.runtime()
                in_flight,resume=Event(),Event()
                def complete(messages,role,operation_id,**options):
                    if role=='research':
                        discovery=dict(type='web_search',status='completed',sources=[dict(url=self.address)])
                        return GatewayReply('ok',None,dict(input_tokens=40,output_tokens=4),(discovery,))
                    source=json.loads(messages[-1]['content'])['sources'][0]
                    data=dict(status='synthesized',answer='admitted',citations=[source['permalink']],
                              support=[dict(citation=source['permalink'],quote=source['excerpt'])])
                    return GatewayReply('answer',data,dict(input_tokens=30,output_tokens=7,
                           otari=dict(operation_id=operation_id,cost_usd='0.00021')),())
                def delayed(messages,role,operation_id,**options):
                    if role=='research':
                        return complete(messages,role,operation_id,**options)
                    in_flight.set()
                    if not resume.wait(20):raise TimeoutError('no successor')
                    metadata=dict(operation_id=operation_id,cost_usd='0.005')
                    usage=dict(input_tokens=940,output_tokens=77,otari=metadata)
                    if failed:raise GatewayError('invalid_output','late'*10000,dispatched=True,metadata=metadata,usage=usage)
                    return GatewayReply('late'*10000,dict(status='insufficient_evidence',answer='pending',
                                        citations=[],support=[]),usage,())
                old=self.flow(left, delayed, 'A decision with verified support.')
                new=self.flow(right, complete, 'Other content loaded later.')
                identity=old.create('What is the decision?',web=True)['id']
                with ThreadPoolExecutor(max_workers=1) as pool:
                    later=pool.submit(old.run,identity)
                    try:
                        self.assertTrue(in_flight.wait(15))
                        with right.db:right.db.execute('UPDATE otari_tasks SET lease_until=0 WHERE id=?',(identity,))
                        winner=new.run(identity)
                    finally:resume.set()
                    observed=later.result(timeout=15)
                self.assertEqual(winner['status'],'completed',winner.get('error'))
                self.assertEqual(observed['answer'],winner['answer'])
                self.assertEqual(winner['answer']['status'],'synthesized')
                reopened=self.runtime()
                after=self.flow(reopened,complete,'unused').get(identity)
                self.assertEqual(after['answer'],winner['answer'])
                self.assertEqual(after['version'],winner['version'])
                self.assertEqual(after['billing_attempts'],winner['billing_attempts'])
                call=after['steps'][-1]['call_id']
                self.assertEqual(right.db.execute('SELECT tokens FROM calls WHERE id=?',(call,)).fetchone()[0],37)
                fees=[r['usage']['otari']['cost_usd'] for r in after['billing_attempts'] if r['call_id']==call]
                self.assertEqual(fees,['0.00021'])
                events=[dict(r) for r in reopened.db.execute(
                    'SELECT * FROM otari_late_outcomes WHERE task_id=?',(identity,))]
                self.assertEqual([(r['step'],r['call_id'],r['outcome']) for r in events],
                                 [('answer',call,'failed' if failed else 'succeeded')])
                self.assertLess(len(json.dumps(events).encode()),512)

    def test_r02_interruption_before_file_write_and_concurrent_revisions_round_trip(self):
        for same in [True, False]:
            with self.subTest(identical=same):
                url=self.address+('/unchanged' if same else '/new-version')
                atext='A'*5000+'最后一条是工资结算日。'
                btext=atext if same else 'B'*5000+'最后一条是下单日。'
                a,b=self.runtime(),self.runtime()
                old=self.flow(a,None,atext)
                new=self.flow(b,None,btext)
                reserved,resume=Event(),Event()
                def stop_before_publishing(source):
                    reserved.set()
                    if not resume.wait(20):raise TimeoutError('no other materialization')
                    raise OSError('interrupted after committing the original source')
                with patch.object(old,'_materialize',stop_before_publishing),ThreadPoolExecutor(max_workers=1) as pool:
                    interrupted=pool.submit(old._source,url,['docs.example.org'])
                    try:
                        self.assertTrue(reserved.wait(15))
                        winner=new._source(url,['docs.example.org'])
                    finally:resume.set()
                    with self.assertRaises(OSError):interrupted.result(timeout=15)
                self.assertEqual(winner['revision'],1 if same else 2)
                resumed=self.runtime()
                self.flow(resumed,None,'unused')
                owner=winner['source_id']
                originals=[atext] if same else [atext,btext]
                refs=['web/'+owner+'/r'+str(i+1) for i in range(len(originals))]
                pages=PublishedSources(resumed,dict(scope='global',permalinks=refs))
                for idx,(citation,original) in enumerate(zip(refs,originals),1):
                    initial=pages.read(citation,limit=5000)
                    tail=pages.read(citation,initial['revision'],start=initial['next_offset'])
                    self.assertEqual(initial['text']+tail['text'],original)
                    note=parse_note(self.vault/'.otari-sources'/owner/(str(idx)+'.md'),self.vault)
                    self.assertEqual(note['content'],original)
                    self.assertEqual(note['permalink'],citation)
                    with self.assertRaises(ValueError):
                        pages.read(citation,str(idx+1),start=5000)
                self.assertEqual(b.db.execute('SELECT count(*) FROM otari_pending_sources WHERE url=?',(url,)).fetchone()[0],0)
                self.assertEqual(new._source(url,['docs.example.org'])['permalink'],winner['permalink'])
