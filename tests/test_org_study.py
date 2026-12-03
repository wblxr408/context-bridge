"""Public crossover study workflow, including unknown labels and immutable submissions."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CLI=Path(__file__).resolve().parents[1]/'app'/'memory_cli.py'


class StudyFlow(unittest.TestCase):
    def test_counterbalanced_timing_and_independently_scored_submissions(self):
        with tempfile.TemporaryDirectory() as root:
            db=Path(root)/'study.sqlite'
            def invoke(*args, data=None, ok=True):
                response=subprocess.run([sys.executable,str(CLI),'study','--db',str(db),*args],
                    input=json.dumps(data or {}).encode(),capture_output=True,timeout=8)
                if ok:
                    self.assertEqual(0,response.returncode,response.stderr.decode(errors='replace'))
                    return json.loads(response.stdout)
                self.assertNotEqual(0,response.returncode)
                return json.loads(response.stderr)['error']
            cases=[{'id':c,'brief':f'Locate changed deliveries for {c}', 'results':['out-1','out-2','out-3','out-4'],
                    'materials':{'shared':'paper pack','bridge':'ledger workbench'}} for c in ('alpha','beta')]
            plan={'participants':['m1','m2'],'cases':cases,'kind':'rehearsal'}
            invoke('init',data=plan)
            invoke('init',data=plan,ok=False)
            incomplete=invoke('score',data={},ok=False)
            self.assertIn('submissions',incomplete.lower())
            gold={'reviewers':['r1','r2'],'cases':{c['id']:{'direct':['out-1'],'indirect':['out-2'],
                  'unaffected':['out-3'],'unknown':['out-4'],'basis':'signed reference worksheet'} for c in cases}}
            invoke('start','m1',ok=False)
            invoke('seal',data={**gold,'reviewers':['r1','r1']},ok=False)
            invoke('seal',data=gold)
            invoke('seal',data=gold,ok=False)
            tasks=[]
            for who,want in [('m1',['shared','bridge']),('m2',['bridge','shared'])]:
                for ix,case in enumerate(cases):
                    a=invoke('start',who)
                    self.assertEqual(a['started'],invoke('start',who)['started'])
                    self.assertEqual((case['id'],want[ix]),(a['case'],a['method']))
                    self.assertEqual(case['materials'][want[ix]],a['material'])
                    self.assertNotIn('materials',a)
                    chosen=['out-1','out-2'] if a['method']=='bridge' else ['out-2','out-3','out-4']
                    answer={'case':a['case'],'method':a['method'],'found':chosen,'record':'worksheet:'+who+case['id']}
                    invoke('finish',who,data={**answer,'case':'old'},ok=False)
                    invoke('finish',who,data=answer)
                    invoke('finish',who,data=answer,ok=False)
                    tasks.append(a)
                invoke('start',who,ok=False)
            report=invoke('score')
            self.assertEqual('rehearsal',report['kind'])
            self.assertEqual(4,len(report['trials']))
            by=report['by_method']
            self.assertEqual((4,0,0,1.),tuple(by['bridge'][k] for k in ('tp','fp','fn','recall')))
            self.assertEqual((2,2,2,2,.5,.5),tuple(by['shared'][k] for k in ('tp','fp','fn','unknown_selected','precision','recall')))
            for t in report['trials']:
                self.assertGreaterEqual(t['seconds'],0)
                self.assertTrue(t['record'].startswith('worksheet:'))

if __name__=='__main__':
    unittest.main()
