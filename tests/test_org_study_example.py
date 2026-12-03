"""Check the exercise supplied to a coordinator, through its published commands."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
CLI=ROOT/'app'/'memory_cli.py'


class ReadyToRunStudy(unittest.TestCase):
    def test_example_contains_matched_data_and_can_be_scored_in_both_orders(self):
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp)/'exercise'
            def call(args,body=None):
                c=subprocess.run([sys.executable,str(CLI),*map(str,args)],input=json.dumps(body).encode(),
                                 capture_output=True,timeout=15)
                self.assertEqual(c.returncode,0,c.stderr.decode(errors='replace'))
                return json.loads(c.stdout)
            made=call(['study-example',out])
            self.assertEqual(made['kind'],'rehearsal')
            db=out/'timing.sqlite'
            for who in ('P1','P2'):
                for i in range(2):
                    slot=call(['study','--db',db,'start',who]);case=slot['case'];arm=slot['method']
                    if arm=='bridge':
                        import os
                        credentials=json.loads((out/f'{case}-access.json').read_text(encoding='utf-8'))
                        env=dict(os.environ,BRIDGE_MEMBER_TOKEN=credentials['token'])
                        res=subprocess.run([sys.executable,str(CLI),'org','--db',str(out/f'{case}.sqlite'),'act','view'],
                            input=b'{}',env=env,capture_output=True,timeout=8)
                        self.assertEqual(res.returncode,0,res.stderr)
                        items=json.loads(res.stdout)['reviews']
                        found=[r['result'] for r in items]
                        self.assertEqual({'direct','indirect'},{r['impact'] for r in items})
                    else:
                        # Intentional one-result manual submission to show a missed downstream dependency.
                        found=[slot['results'][0]]
                        self.assertIn(found[0],(out/slot['material']).read_text(encoding='utf-8'))
                    call(['study','--db',db,'finish',who],{'case':case,'method':arm,'found':found,'record':f'rehearsal-{who}-{i}'})
            report=call(['study','--db',db,'score'])
            self.assertEqual(report['by_method']['bridge']['tp'],4)
            self.assertEqual(report['by_method']['shared']['fn'],2)

if __name__=='__main__':
    unittest.main()
