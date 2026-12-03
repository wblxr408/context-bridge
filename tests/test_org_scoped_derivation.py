"""A member who can only see one project should still see its own derivation history."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
from org_rules import OrgRegistry

class ScopedDerivation(unittest.TestCase):
    def test_new_and_upgraded_history_show_only_one_projects_derivations(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'org.db'; db=OrgRegistry(path)
            a=db.enroll('T','author')['token']; b=db.enroll('T','reader')['token']
            for scope in ('A','B'):
                db.access_admin('project',team='T',scope=scope)
                db.access_admin('grant',team='T',scope=scope,subject_type='member',subject='author',level='write')
                for rid in ('src','dst'):db.execute(a,'result',{'scope':scope,'task':rid,'result':rid})
                db.execute(a,'derive',{'scope':scope,'parent_task':'src','parent_result':'src','task':'dst','result':'dst'})
            db.access_admin('grant',team='T',scope='A',subject_type='member',subject='reader',level='read')
            def visible(reg):return [json.loads(row['detail'])['scope'] for row in reg.execute(b,'view',{})['events'] if row['kind']=='derive']
            with self.subTest('new audit'):self.assertEqual(['A'],visible(db))
            # Model the previous on-disk format, which recorded scope only in the event body.
            with closing(sqlite3.connect(path)) as raw, raw:
                raw.execute("DELETE FROM org_event_scopes WHERE id IN (SELECT id FROM events WHERE kind='derive')")
                raw.execute("DELETE FROM lineage_upgrades WHERE name='scope-of-derivations-v1'")
            with self.subTest('existing audit'):self.assertEqual(['A'],visible(OrgRegistry(path)))
