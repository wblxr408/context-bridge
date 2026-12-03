"""Team rule registry. The host operator provisions members; clients only present a token."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import sys


class RegistryError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


SCHEMA = """
CREATE TABLE IF NOT EXISTS members (
  team TEXT, member TEXT, role TEXT NOT NULL, token TEXT UNIQUE,
  PRIMARY KEY(team, member)
);
CREATE TABLE IF NOT EXISTS agent_grants (
  team TEXT, member TEXT, sponsor TEXT NOT NULL, scope TEXT NOT NULL, PRIMARY KEY(team,member),
  FOREIGN KEY(team,member) REFERENCES members(team,member),
  FOREIGN KEY(team,sponsor) REFERENCES members(team,member)
);
CREATE TABLE IF NOT EXISTS rules (
  team TEXT, rule TEXT, version INTEGER, base INTEGER NOT NULL, scope TEXT NOT NULL,
  text TEXT NOT NULL, source TEXT NOT NULL, author TEXT NOT NULL, status TEXT NOT NULL,
  PRIMARY KEY(team, rule, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active ON rules(team,rule) WHERE status='active';
CREATE TABLE IF NOT EXISTS uses (
  team TEXT, rule TEXT, version INTEGER, scope TEXT NOT NULL, task TEXT, result TEXT,
  member TEXT NOT NULL, PRIMARY KEY(team,rule,version,task,result),
  FOREIGN KEY(team,rule,version) REFERENCES rules(team,rule,version)
);
CREATE TABLE IF NOT EXISTS reviews (
  id INTEGER PRIMARY KEY, team TEXT NOT NULL, rule TEXT NOT NULL, version INTEGER NOT NULL,
  scope TEXT NOT NULL, task TEXT NOT NULL, result TEXT NOT NULL, status TEXT NOT NULL,
  disposition TEXT, note TEXT, resolved_against INTEGER, UNIQUE(team,rule,version,task,result),
  FOREIGN KEY(team,rule,version,task,result) REFERENCES uses(team,rule,version,task,result)
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, team TEXT NOT NULL, kind TEXT NOT NULL, rule TEXT, version INTEGER,
  member TEXT NOT NULL, at TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS team_events ON events(team,id);
"""

FIELDS = {'view': (), 'propose': ('rule','scope','text','source','base'),
          'publish': ('rule','version'), 'withdraw': ('rule','version','reason'),
          'use': ('rule','version','scope','task','result'),
          'resolve': ('review_id','against','disposition','note')}


def clean(value, key, limit=240):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or '\x00' in value:
        raise RegistryError(400, f'{key} needs nonempty text up to {limit} characters')
    return value.strip()


def payload(action, data):
    fields = FIELDS.get(action)
    if fields is None or not isinstance(data, dict) or set(data) != set(fields):
        raise RegistryError(400, 'Unknown operation or unexpected/missing fields')
    out = {}
    for key in fields:
        v = data[key]
        if key in ('base','version','review_id','against'):
            if type(v) is not int or not (int(key in ('version','review_id')) <= v < 2**63):
                raise RegistryError(400, f'Invalid integer {key}')
            out[key] = v
        else:
            out[key] = clean(v, key, 4000 if key in ('text','source','reason','note') else 240)
    return out


def digest(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def audit(db, team, member, kind, rule=None, version=None, detail=''):
    db.execute('INSERT INTO events(team,member,kind,rule,version,at,detail) VALUES(?,?,?,?,?,?,?)',
               (team,member,kind,rule,version,datetime.now(timezone.utc).isoformat(),detail))


class OrgRegistry:
    def __init__(self, db_path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.executescript(SCHEMA)
        finally:
            db.close()

    @contextmanager
    def transaction(self, write=True):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield db
            db.commit()
        finally:
            db.close()  # An exception before commit rolls the transaction back.

    def enroll(self, team, member, role='member', *, rotate=False):
        team, member = clean(team,'team'), clean(member,'member')
        if role not in ('reviewer','member'):
            raise RegistryError(400, 'Unknown role')
        token = secrets.token_urlsafe(32)
        with self.transaction() as db:
            current=db.execute('SELECT role FROM members WHERE team=? AND member=?',(team,member)).fetchone()
            if rotate:
                if not current:
                    raise RegistryError(404,'Unknown member')
                role=current['role']
                if role=='agent' and not db.execute("""SELECT 1 FROM agent_grants g JOIN members s ON
                    s.team=g.team AND s.member=g.sponsor WHERE g.team=? AND g.member=? AND s.token IS NOT NULL
                    AND s.role IN ('member','reviewer')""",(team,member)).fetchone():
                    raise RegistryError(403,'Restore the sponsor before issuing a new agent credential')
                db.execute('UPDATE members SET token=? WHERE team=? AND member=?',(digest(token),team,member))
            elif current:
                raise RegistryError(409,'Member already enrolled')
            else:
                db.execute('INSERT INTO members VALUES(?,?,?,?)',(team,member,role,digest(token)))
            audit(db,team,'[host]','rotate' if rotate else 'enroll',detail=json.dumps([member,role],ensure_ascii=False))
        return {'team':team,'member':member,'role':role,'token':token}

    def revoke(self, team, member):
        with self.transaction() as db:
            changed=db.execute('UPDATE members SET token=NULL WHERE team=? AND member=? AND token IS NOT NULL',(team,member))
            if not changed.rowcount:
                raise RegistryError(404,'No active member')
            db.execute("""UPDATE members SET token=NULL WHERE team=? AND member IN
                       (SELECT member FROM agent_grants WHERE team=? AND sponsor=?)""",(team,team,member))
            audit(db,team,'[host]','revoke',detail=member)
        return {'revoked':True}

    def assign_agent(self, team, member, sponsor, scope):
        team,member,sponsor,scope=(clean(v,k) for k,v in
            [('team',team),('member',member),('sponsor',sponsor),('scope',scope)])
        token=secrets.token_urlsafe(32)
        with self.transaction() as db:
            if not db.execute("SELECT 1 FROM members WHERE team=? AND member=? AND role IN ('member','reviewer') AND token IS NOT NULL",
                              (team,sponsor)).fetchone():
                raise RegistryError(403,'An active team member must sponsor the agent')
            if db.execute('SELECT 1 FROM members WHERE team=? AND member=?',(team,member)).fetchone():
                raise RegistryError(409,'Identity already enrolled')
            db.execute("INSERT INTO members VALUES(?,?,'agent',?)",(team,member,digest(token)))
            db.execute('INSERT INTO agent_grants VALUES(?,?,?,?)',(team,member,sponsor,scope))
            audit(db,team,'[host]','assign-agent',detail=json.dumps([member,sponsor,scope],ensure_ascii=False))
        return {'team':team,'member':member,'role':'agent','scope':scope,'sponsor':sponsor,'token':token}

    @staticmethod
    def _agent_view(db,team,member,grant):
        scope=grant['scope']
        rules=db.execute("""SELECT rule,version,base,scope,text,source,author,status FROM rules
                         WHERE team=? AND scope=? AND status='active' ORDER BY rule""",(team,scope))
        uses=db.execute("""SELECT rule,version,scope,task,result,member FROM uses
                        WHERE team=? AND scope=? AND member=? ORDER BY task,result""",(team,scope,member))
        return {'team':team,'member':member,'role':'agent','scope':scope,'sponsor':grant['sponsor'],
                'rules':[dict(r) for r in rules],'uses':[dict(r) for r in uses],'events':[],'reviews':[]}

    @staticmethod
    def _view(db, team, member, role):
        def rows(sql):
            return [dict(row) for row in db.execute(sql,(team,))]
        return {'team':team,'member':member,'role':role,
                'rules':rows('SELECT rule,version,base,scope,text,source,author,status FROM rules WHERE team=? ORDER BY rule,version DESC'),
                'uses':rows('SELECT rule,version,scope,task,result,member FROM uses WHERE team=? ORDER BY rule,version,task,result'),
                'reviews':rows("""SELECT r.id,r.rule,r.version,r.scope,r.task,r.result,r.status,r.disposition,r.note,r.resolved_against,
                           COALESCE(a.version,0) AS against FROM reviews r LEFT JOIN rules a ON a.team=r.team AND a.rule=r.rule
                           AND a.status='active' WHERE r.team=? ORDER BY r.id DESC"""),
                'events':rows('SELECT id,kind,rule,version,member,at,detail FROM events WHERE team=? ORDER BY id DESC')}

    def execute(self, token, action, data):
        if not isinstance(token,str) or not (1 <= len(token) <= 256):
            raise RegistryError(401,'Invalid or revoked member token')
        with self.transaction(write=action!='view') as db:
            ident=db.execute('SELECT team,member,role FROM members WHERE token=?',(digest(token),)).fetchone()
            if not ident:
                raise RegistryError(401,'Invalid or revoked member token')
            team,member,role = ident
            p=payload(action,data)
            if role=='agent':
                grant=db.execute("""SELECT g.scope,g.sponsor FROM agent_grants g JOIN members s ON
                                 s.team=g.team AND s.member=g.sponsor WHERE g.team=? AND g.member=?
                                 AND s.token IS NOT NULL AND s.role IN ('member','reviewer')""",(team,member)).fetchone()
                if not grant:
                    raise RegistryError(401,'Agent grant is inactive')
                if action=='view':
                    return self._agent_view(db,team,member,grant)
                if action!='use' or p['scope']!=grant['scope']:
                    raise RegistryError(403,'Agent grant only permits use within its assigned scope')
            if action=='view':
                return self._view(db,team,member,role)
            if action=='resolve':
                return self._resolve(db,team,member,role,p)
            rule=p['rule']
            key=(team,rule)
            if action=='propose':
                head, tip=db.execute("""SELECT COALESCE(MAX(CASE WHEN status IN
                    ('active','superseded','withdrawn') THEN version END),0),COALESCE(MAX(version),0)
                    FROM rules WHERE team=? AND rule=?""",key).fetchone()
                if p['base']!=head:
                    raise RegistryError(409,'Proposal base is no longer current')
                version=tip+1
                db.execute('INSERT INTO rules VALUES(?,?,?,?,?,?,?,?,?)',
                           (*key,version,head,p['scope'],p['text'],p['source'],member,'proposed'))
                audit(db,team,member,action,rule,version,p['source'])
                return {'rule':rule,'version':version,'status':'proposed'}
            version=p['version']
            vk=(*key,version)
            if role=='agent':
                row=db.execute("SELECT * FROM rules WHERE team=? AND rule=? AND version=? AND scope=? AND status='active'",
                               (*vk,grant['scope'])).fetchone()
            else:
                row=db.execute('SELECT * FROM rules WHERE team=? AND rule=? AND version=?',vk).fetchone()
            if not row:
                raise RegistryError(404,'Unknown rule version')
            if action=='use':
                if row['status']!='active' or p['scope']!=row['scope']:
                    raise RegistryError(409,'Only the active rule in its declared scope can be used')
                added=db.execute('INSERT OR IGNORE INTO uses VALUES(?,?,?,?,?,?,?)',
                                 (*vk,p['scope'],p['task'],p['result'],member)).rowcount
                if added:
                    audit(db,team,member,action,rule,version,json.dumps([p['task'],p['result']],ensure_ascii=False))
                return {'recorded':True,'new':bool(added)}
            if role!='reviewer':
                raise RegistryError(403,'Reviewer role required')
            if action=='publish' and row['author']==member:
                raise RegistryError(403,'Another member must approve this version')
            active=db.execute("SELECT version FROM rules WHERE team=? AND rule=? AND status='active'",key).fetchone()
            old=active[0] if active else None
            if (action=='publish' and row['status']!='proposed') or (action=='withdraw' and old!=version):
                raise RegistryError(409,'Version is no longer eligible')
            if old is not None:
                db.execute("UPDATE rules SET status=? WHERE team=? AND rule=? AND version=?",
                           ('withdrawn' if action=='withdraw' else 'superseded',*key,old))
                db.execute("""INSERT INTO reviews(team,rule,version,scope,task,result,status)
                           SELECT team,rule,version,scope,task,result,'open' FROM uses
                           WHERE team=? AND rule=? AND version=?""",(*key,old))
            if action=='publish':
                db.execute("UPDATE rules SET status='active' WHERE team=? AND rule=? AND version=?",vk)
            db.execute("UPDATE rules SET status='obsolete' WHERE team=? AND rule=? AND status='proposed'",key)
            audit(db,team,member,action,rule,version,p.get('reason',''))
            return {'rule':rule,'version':version,'status':'active' if action=='publish' else 'withdrawn'}

    @staticmethod
    def _resolve(db, team, member, role, p):
        item=db.execute('SELECT * FROM reviews WHERE team=? AND id=?',(team,p['review_id'])).fetchone()
        if not item:
            raise RegistryError(404,'Unknown review')
        key=(team,item['rule'])
        usage=db.execute('SELECT member FROM uses WHERE team=? AND rule=? AND version=? AND task=? AND result=?',
                         (*key,item['version'],item['task'],item['result'])).fetchone()
        if role!='reviewer' and usage['member']!=member:
            raise RegistryError(403,'Only the result recorder or a reviewer may close a review')
        active=db.execute("SELECT version,scope FROM rules WHERE team=? AND rule=? AND status='active'",key).fetchone()
        now=active['version'] if active else 0
        if p['against']!=now or item['status']!='open':
            raise RegistryError(409,'Review is closed or the target version changed')
        disp=p['disposition']
        if disp not in ('corrected','confirmed','independent'):
            raise RegistryError(400,'Unknown disposition')
        if disp!='independent':
            if not active or active['scope']!=item['scope']:
                raise RegistryError(409,'A same-scope active rule is required to confirm this dependency')
            db.execute('INSERT OR IGNORE INTO uses VALUES(?,?,?,?,?,?,?)',
                       (*key,now,item['scope'],item['task'],item['result'],usage['member']))
        db.execute("UPDATE reviews SET status='closed',disposition=?,note=?,resolved_against=? WHERE id=? AND team=?",
                   (disp,p['note'],now,item['id'],team))
        audit(db,team,member,'resolve',item['rule'],item['version'],
              json.dumps([item['id'],item['task'],item['result'],now,disp,p['note']],ensure_ascii=False))
        return {'review_id':item['id'],'status':'closed','against':now}


def cli(argv):
    ap=argparse.ArgumentParser(description='Team rule governance; enrollment and revocation are local operator actions')
    ap.add_argument('--db',required=True)
    sub=ap.add_subparsers(dest='command',required=True)
    for name in ('enroll','rotate','revoke'):
        cmd=sub.add_parser(name)
        cmd.add_argument('team')
        cmd.add_argument('member')
        if name=='enroll':
            cmd.add_argument('--role',choices=('member','reviewer'),default='member')
    agent=sub.add_parser('assign-agent')
    agent.add_argument('team')
    agent.add_argument('member')
    agent.add_argument('--sponsor',required=True)
    agent.add_argument('--scope',required=True)
    sub.add_parser('act').add_argument('action',choices=tuple(FIELDS))
    arg=ap.parse_args(argv)
    try:
        registry=OrgRegistry(arg.db)
        if arg.command=='act':
            raw=sys.stdin.buffer.read(65537)
            if len(raw)>65536:
                raise RegistryError(400,'Command body too large')
            try:
                data=json.loads(raw.decode('utf-8-sig') or '{}')
            except (ValueError,UnicodeError) as exc:
                raise RegistryError(400,'Expected a UTF-8 JSON object on stdin') from exc
            out=registry.execute(os.environ.get('BRIDGE_MEMBER_TOKEN'),arg.action,data)
        elif arg.command=='assign-agent':
            out=registry.assign_agent(arg.team,arg.member,arg.sponsor,arg.scope)
        elif arg.command=='revoke':
            out=registry.revoke(arg.team,arg.member)
        else:
            out=registry.enroll(arg.team,arg.member,getattr(arg,'role','member'),rotate=arg.command=='rotate')
        print(json.dumps(out,ensure_ascii=True))
    except RegistryError as exc:
        print(json.dumps({'error':str(exc),'status':exc.status}),file=sys.stderr)
        return 1
    return 0
