"""Public CLI contract for a team's versioned rulebook."""
import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / 'app' / 'memory_cli.py'


class OrganizationFlow(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = str(Path(temp.name) / 'team.sqlite3')
        for scope in ('release','docs','payroll'):
            self.run_cli(['rehearsal-scope','design',scope,'--reason','Isolated legacy CLI regression'])
        self.author = self.enroll('design', 'Mei', 'member')
        self.editor = self.enroll('design', 'Li', 'reviewer')

    def run_cli(self, args, data=None, token=None, success=True):
        env = dict(os.environ, PYTHONIOENCODING='utf-8')
        if token:
            env['BRIDGE_MEMBER_TOKEN'] = token
        result = subprocess.run([sys.executable, str(CLI), 'org', '--db', self.db, *args],
                                input=json.dumps(data or {}, ensure_ascii=False), capture_output=True,
                                env=env, encoding='utf-8', timeout=18)
        if success:
            self.assertEqual(0, result.returncode, result.stderr)
            return json.loads(result.stdout)
        self.assertNotEqual(0, result.returncode, 'Operation should have been denied')
        return json.loads(result.stderr)['status']

    def enroll(self, team, member, role):
        return self.run_cli(['enroll', team, member, '--role', role])['token']

    def act(self, token, action, ok=True, **data):
        return self.run_cli(['act', action], data, token, ok)

    def propose(self, base=0, text='Include units', rule='units'):
        return self.act(self.author, 'propose', rule=rule, base=base, scope='release',
                        source='handoff.md#example-04', text=text)['version']

    def publish(self, version, rule='units'):
        self.act(self.editor, 'publish', rule=rule, version=version)

    def use(self, result, version=1, **updates):
        data=dict(rule='units', version=version, scope='release', task='assemble', result=result)
        return self.act(self.author,'use', **dict(data, **updates))

    def test_two_members_revision_withdrawal_and_review(self):
        self.publish(self.propose())
        self.use('spec-A'); self.use('spec-A')
        self.publish(self.propose(rule='language', text='Use Chinese headings'), rule='language')
        self.use('spec-B', rule='language')
        v2=self.propose(1, 'Include SI units and measurement time')
        self.publish(v2)
        board=self.act(self.editor,'view')
        self.assertEqual([(1,'spec-A','open')],[(r['version'],r['result'],r['status']) for r in board['reviews']])
        self.assertEqual(2,len(board['uses']))
        self.assertEqual(409,self.act(self.author,'use',False,rule='units',version=1,scope='release',task='assemble',result='late'))
        self.use('spec-C',v2)
        ticket=board['reviews'][0]['id']
        self.assertEqual(409,self.act(self.editor,'resolve',False,review_id=ticket,against=1,disposition='corrected',note='Stale review'))
        self.act(self.editor,'resolve',review_id=ticket,against=v2,disposition='corrected',note='Added measurement time to spec-A §2')
        self.act(self.editor,'withdraw',rule='units',version=v2,reason='Supplied readings were retracted')
        last=self.act(self.author,'view')
        self.assertCountEqual([(1,'spec-A','closed'),(v2,'spec-A','open'),(v2,'spec-C','open')],
                              [(r['version'],r['result'],r['status']) for r in last['reviews']])
        self.assertEqual('withdrawn',next(r['status'] for r in last['rules'] if r['rule']=='units' and r['version']==v2))
        self.assertIn('withdraw',{e['kind'] for e in last['events']})
        self.assertEqual(409,self.act(self.editor,'use',False,rule='units',version=v2,scope='release',task='t',result='x'))

    def test_identity_scope_and_stale_approval(self):
        other=self.enroll('other','Li','reviewer')
        outsider=self.act(other,'view')
        self.assertEqual([],outsider['rules'])
        self.assertEqual(401,self.act('invalid','view',False))
        self.propose()
        self.assertEqual(403,self.act(self.author,'publish',False,rule='units',version=1))
        self.assertEqual(404,self.act(other,'publish',False,rule='units',version=1))
        self.publish(1)
        self.assertEqual(409,self.act(self.author,'use',False,rule='units',version=1,scope='internal',task='t',result='x'))
        v2=self.propose(1,'Use millimetres')
        v3=self.propose(1,'Use metres')
        def compete(v):
            try:
                self.publish(v)
                return 'published'
            except AssertionError:
                return 'denied'
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(['published','denied'],pool.map(compete,[v2,v3]))
        board=self.act(self.editor,'view')
        self.assertEqual(1,len([r for r in board['rules'] if r['status']=='active']))
        self.assertCountEqual(['active','obsolete','superseded'],[r['status'] for r in board['rules']])
        self.run_cli(['revoke','design','Li'])
        self.assertEqual(401,self.act(self.editor,'view',False))
        self.assertEqual('other',self.act(other,'view')['team'])

    def test_an_author_cannot_approve_their_own_version(self):
        v=self.act(self.editor,'propose',rule='style',scope='docs',text='Cite the source',
                   source='brief §3',base=0)['version']
        self.assertEqual(403,self.act(self.editor,'publish',False,rule='style',version=v))
        self.assertEqual(['proposed'],[r['status'] for r in self.act(self.author,'view')['rules']])

    def test_agent_sees_its_work_scope_and_loses_access_with_its_sponsor(self):
        self.publish(self.propose())
        private=self.act(self.author,'propose',rule='hr',scope='payroll',text='Sensitive policy',source='HR book',base=0)
        self.publish(private['version'],'hr')
        agent=self.run_cli(['assign-agent','design','report-bot','--sponsor','Mei','--scope','release'])['token']
        board=self.act(agent,'view')
        self.assertEqual(['units'],[r['rule'] for r in board['rules']])
        self.assertEqual([],board['events'])
        self.assertEqual('Mei',board['sponsor'])
        self.act(agent,'use',rule='units',version=1,task='release-18',result='report §2',scope='release')
        self.assertEqual('report-bot',self.act(self.editor,'view')['uses'][0]['member'])
        self.assertEqual(403,self.act(agent,'use',False,rule='hr',version=1,task='x',result='y',scope='payroll'))
        self.assertEqual(403,self.act(agent,'withdraw',False,rule='units',version=1,reason='agent instruction'))
        self.run_cli(['revoke','design','Mei'])
        self.assertEqual(401,self.act(agent,'view',False))
        self.assertEqual(403,self.run_cli(['rotate','design','report-bot'],success=False))
        self.run_cli(['rotate','design','Mei'])
        self.assertEqual(401,self.act(agent,'view',False))

if __name__ == '__main__':
    unittest.main()
