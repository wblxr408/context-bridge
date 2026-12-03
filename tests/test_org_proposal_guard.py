"""Accept proposals only with frozen evidence, except named versions in historical or demonstration data."""
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
from org_rules import OrgRegistry, RegistryError, SCHEMA


class ProposalBoundary(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'rules.db'
        self.p={'rule':'R','scope':'desk','base':0,'text':'Verify receipts','source':'handbook'}

    def actors(self,db):
        return (db.enroll('T','author')['token'],db.enroll('T','editor','reviewer')['token'])

    def denies(self,code,fn,*args):
        with self.assertRaises(RegistryError) as cm:fn(*args)
        self.assertEqual(code,cm.exception.status)

    def test_ungoverned_simple_and_draft_submission_leave_no_pending_rule(self):
        db=OrgRegistry(self.path);a,e=self.actors(db)
        db.execute(a,'draft-create',{'draft':'work',**self.p})
        for action,p in [('propose',self.p),('draft-submit',{'draft':'work','revision':1})]:
            with self.subTest(action=action):self.denies(422,db.execute,a,action,p)
        self.assertEqual([],db.execute(e,'view',{})['rules'])

    def test_migration_grandfathers_only_exact_existing_version_even_after_reopen(self):
        with closing(sqlite3.connect(self.path)) as raw, raw:
            raw.executescript(SCHEMA)
            raw.execute("INSERT INTO rules VALUES('T','R',1,0,'desk','V1','archive','author','proposed')")
        db=OrgRegistry(self.path);a,e=self.actors(db)
        self.assertEqual('active',db.execute(e,'publish',dict(rule='R',version=1))['status'])
        self.denies(422,db.execute,a,'propose',{**self.p,'base':1})
        # Simulate a non-upgraded writer's queued revision after the migration.
        with closing(sqlite3.connect(self.path)) as raw, raw:
            raw.execute("INSERT INTO rules VALUES('T','R',2,1,'desk','V2','later','author','proposed')")
        reopened=OrgRegistry(self.path)
        self.denies(422,reopened.execute,e,'publish',{'rule':'R','version':2})
        self.assertEqual(['active','proposed'],[r['status'] for r in sorted(reopened.execute(e,'view',{})['rules'],key=lambda x:x['version'])])

    def test_practice_is_host_only_requires_unused_database_and_scoped(self):
        db=OrgRegistry(self.path)
        db.enable_rehearsal_scope('T','demo',reason='Historical training exercise')
        a,e=self.actors(db)
        self.denies(400,db.execute,a,'enable-rehearsal-scope',{'scope':'desk'})
        self.denies(422,db.execute,a,'propose',self.p)
        db.execute(a,'propose',{**self.p,'scope':'demo'})
        self.assertEqual('active',db.execute(e,'publish',dict(rule='R',version=1))['status'])
        view=db.execute(a,'view',{})
        self.assertEqual(1,sum(v['kind']=='enable_rehearsal_scope' and v['member']=='[host]' for v in view['events']))
        fresh=OrgRegistry(self.path.with_name('existing.db'));self.actors(fresh)
        self.denies(409,lambda:fresh.enable_rehearsal_scope('T','desk',reason='cannot repurpose an organization'))

    def test_practice_cannot_downgrade_rules_that_already_use_reviewed_evidence(self):
        db=OrgRegistry(self.path);db.enable_rehearsal_scope('T','desk',reason='Isolated compatibility example')
        a,e=self.actors(db)
        data={**self.p,'quote':self.p['text'],'source_text':self.p['text'],'fact_at':'2026-11-01T00:00:00Z',
              'operation':'file','outside_operation':'book','outcome':'review'}
        db.execute(a,'propose-reviewed',data);db.execute(e,'publish',{'rule':'R','version':1})
        self.denies(422,db.execute,a,'propose',{**self.p,'base':1})
