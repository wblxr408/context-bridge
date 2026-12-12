"""Team rule registry. The host operator provisions members; clients only present a token."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import hmac
import heapq
import json
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import org_access
import vault_catalog
import org_enterprise
import org_proposal_guard
import org_proposal_form
import org_exchange
import org_workflow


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
CREATE TABLE IF NOT EXISTS results (
  team TEXT, scope TEXT, task TEXT, result TEXT, owner TEXT NOT NULL,
  PRIMARY KEY(team,scope,task,result)
);
CREATE TABLE IF NOT EXISTS derivations (
  team TEXT, scope TEXT, parent_task TEXT, parent_result TEXT, task TEXT, result TEXT, member TEXT NOT NULL,
  PRIMARY KEY(team,scope,parent_task,parent_result,task,result),
  FOREIGN KEY(team,scope,parent_task,parent_result) REFERENCES results(team,scope,task,result),
  FOREIGN KEY(team,scope,task,result) REFERENCES results(team,scope,task,result)
);
CREATE TABLE IF NOT EXISTS review_cases (
  id INTEGER PRIMARY KEY, team TEXT NOT NULL, rule TEXT NOT NULL, version INTEGER NOT NULL, scope TEXT NOT NULL,
  task TEXT NOT NULL, result TEXT NOT NULL, status TEXT NOT NULL, disposition TEXT, note TEXT, resolved_against INTEGER,
  impact TEXT NOT NULL, owner TEXT NOT NULL, path TEXT NOT NULL,
  UNIQUE(team,rule,version,scope,task,result),
  FOREIGN KEY(team,rule,version) REFERENCES rules(team,rule,version),
  FOREIGN KEY(team,scope,task,result) REFERENCES results(team,scope,task,result)
);
CREATE TABLE IF NOT EXISTS impact_decisions (
  event_id INTEGER PRIMARY KEY REFERENCES events(id), review_policy TEXT NOT NULL,
  direct_count INTEGER NOT NULL, indirect_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS review_evidence (
  case_id INTEGER PRIMARY KEY REFERENCES review_cases(id), basis_review_id INTEGER NOT NULL REFERENCES review_cases(id)
);
CREATE TABLE IF NOT EXISTS independent_results (
  team TEXT, rule TEXT, scope TEXT, task TEXT, result TEXT, PRIMARY KEY(team,rule,scope,task,result)
);
CREATE TABLE IF NOT EXISTS lineage_upgrades (name TEXT PRIMARY KEY);
"""

FIELDS = {'view': (), 'propose': ('rule','scope','text','source','base'),
          'publish': ('rule','version'), 'withdraw': ('rule','version','reason'),
          'use': ('rule','version','scope','task','result'),
          'result': ('scope','task','result'),
          'derive': ('scope','parent_task','parent_result','task','result'),
          'resolve': ('review_id','against','disposition','note')}



def clean(value, key, limit=240):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or '\x00' in value:
        raise RegistryError(400, f'{key} needs nonempty text up to {limit} characters')
    return value.strip()


def payload(action, data):
    fields = FIELDS.get(action)
    if action=='view':
        fields=tuple(k for k in ('external_limit','external_before') if k in data)
    if action=='publish' and 'reason' in data:
        if data['reason']=='':
            data={k:v for k,v in data.items() if k!='reason'}
        else:
            fields=(*fields,'reason')
    if action in ('publish','withdraw') and isinstance(data,dict):
        fields=(*fields,'review_policy')
        data={'review_policy':'historical',**data}
    if fields is None or not isinstance(data, dict) or set(data) != set(fields):
        raise RegistryError(400, 'Unknown operation or unexpected/missing fields')
    out = {}
    for key in fields:
        v = data[key]
        if key in ('base','version','review_id','against','external_limit','external_before'):
            if type(v) is not int or not (int(key in ('version','review_id')) <= v < 2**63):
                raise RegistryError(400, f'Invalid integer {key}')
            out[key] = v
        else:
            out[key] = clean(v, key, 4000 if key in ('text','source','reason','note') else 240)
    if 'review_policy' in out and out['review_policy'] not in ('historical','future_only'):
        raise RegistryError(400,'Unknown review policy')
    return out


def digest(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def audit(db, team, member, kind, rule=None, version=None, detail=''):
    return db.execute('INSERT INTO events(team,member,kind,rule,version,at,detail) VALUES(?,?,?,?,?,?,?)',
                      (team,member,kind,rule,version,datetime.now(timezone.utc).isoformat(),detail)).lastrowid


import org_knowledge
import org_intelligence
import org_leases
import org_lifecycle
import org_federation
ALL_ACTIONS=org_enterprise.ACTIONS|org_federation.ACTIONS|org_intelligence.ACTIONS|org_proposal_form.ACTIONS|set(FIELDS)|org_exchange.ACTIONS|org_knowledge.ACTIONS|org_workflow.ACTIONS|vault_catalog.ACTIONS|{'catalog-sync'}

def encode_path(scope, coordinates):
    return json.dumps([{'scope':scope,'task':t,'result':r} for t,r in coordinates],
                      ensure_ascii=False,separators=(',',':'))


def migrate_legacy(db):
    """Copy direct-only cases once. Keep original tables and public case IDs intact."""
    db.execute('BEGIN IMMEDIATE')
    if not db.execute("SELECT 1 FROM lineage_upgrades WHERE name='direct-cases'").fetchone():
        db.execute("""INSERT OR IGNORE INTO results SELECT team,scope,task,result,member FROM uses ORDER BY rowid""")
        old=db.execute("""SELECT r.*,u.member AS owner FROM reviews r JOIN uses u
                          USING(team,rule,version,scope,task,result)
                          ORDER BY r.id""")
        for r in old:
            db.execute("""INSERT INTO review_cases VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (*[r[k] for k in ('id','team','rule','version','scope','task','result','status','disposition',
                                          'note','resolved_against')],'direct',r['owner'],
                        encode_path(r['scope'],[(r['task'],r['result'])])))
        # Replay legacy business decisions in their audit order. A previously severed
        # dependency must not reappear when the first new derivation is registered.
        active={}
        for e in db.execute("""SELECT id,team,kind,rule,version,detail FROM events
                               WHERE kind IN ('use','resolve','publish','withdraw') ORDER BY id"""):
            key=(e['team'],e['rule'])
            if e['kind'] in ('publish','withdraw'):
                previous=active.get(key)
                closed=db.execute('SELECT COUNT(*) FROM reviews WHERE team=? AND rule=? AND version=?',
                                  (*key,previous)).fetchone()[0] if previous is not None else 0
                db.execute("INSERT INTO impact_decisions VALUES(?,'historical',?,0)",(e['id'],closed))
                active[key]=e['version'] if e['kind']=='publish' else None
                continue
            detail=json.loads(e['detail'])
            task,result=(detail[:2] if e['kind']=='use' else detail[1:3])
            scope=db.execute('SELECT scope FROM rules WHERE team=? AND rule=? AND version=?',
                             (*key,e['version'])).fetchone()[0]
            params=(*key,scope,task,result)
            if e['kind']=='resolve' and detail[4]=='independent':
                db.execute('INSERT OR IGNORE INTO independent_results VALUES(?,?,?,?,?)',params)
            else:
                db.execute('DELETE FROM independent_results WHERE team=? AND rule=? AND scope=? AND task=? AND result=?',params)
        db.execute("INSERT INTO lineage_upgrades VALUES('direct-cases')")
    if not db.execute("SELECT 1 FROM lineage_upgrades WHERE name='scope-of-derivations-v1'").fetchone():
        for e in db.execute("""SELECT id,team,detail FROM events e WHERE kind='derive' AND
                                 NOT EXISTS(SELECT 1 FROM org_event_scopes s WHERE s.id=e.id)"""):
            try:
                p=json.loads(e['detail'])
                if not isinstance(p,dict) or not all(isinstance(p.get(k),str) for k in ('scope','parent_task','parent_result','task','result')):
                    continue
            except (TypeError,ValueError):
                continue
            bound=db.execute("""SELECT 1 FROM derivations WHERE team=? AND scope=? AND
                   parent_task=? AND parent_result=? AND task=? AND result=?""",
                   (e['team'],*(p[k] for k in ('scope','parent_task','parent_result','task','result')))).fetchone()
            if bound:db.execute('INSERT INTO org_event_scopes VALUES(?,?)',(e['id'],p['scope']))
        db.execute("INSERT INTO lineage_upgrades VALUES('scope-of-derivations-v1')")
    org_proposal_guard.snapshot(db)
    db.commit()


def register_result(db,team,member,scope,task,result):
    return bool(db.execute('INSERT OR IGNORE INTO results VALUES(?,?,?,?,?)',
                           (team,scope,task,result,member)).rowcount)


def register_edge(db,team,member,role,p):
    scope=p['scope']
    src=(p['parent_task'],p['parent_result'])
    dst=(p['task'],p['result'])
    def find(key):
        return db.execute('SELECT owner FROM results WHERE team=? AND scope=? AND task=? AND result=?',
                          (team,scope,*key)).fetchone()
    owner=find(dst)
    if not owner or not find(src):
        raise RegistryError(404,'Both results must be registered in this team and scope')
    if owner['owner']!=member and role!='reviewer':
        raise RegistryError(403,'Only the downstream owner or a reviewer may record this dependency')
    # UNION rather than UNION ALL bounds traversal by distinct (task,result) endpoints.
    cycle=db.execute("""WITH RECURSIVE reachable(task,result) AS (
        VALUES(?,?) UNION SELECT e.task,e.result FROM derivations e JOIN reachable r
        ON e.parent_task=r.task AND e.parent_result=r.result WHERE e.team=? AND e.scope=?
        ) SELECT 1 FROM reachable WHERE task=? AND result=? LIMIT 1""",(*dst,team,scope,*src)).fetchone()
    if cycle:
        raise RegistryError(409,'A result cannot depend on itself or introduce a cycle')
    new=bool(db.execute('INSERT OR IGNORE INTO derivations VALUES(?,?,?,?,?,?,?)',
                        (team,scope,*src,*dst,member)).rowcount)
    if new:
        eid=audit(db,team,member,'derive',detail=json.dumps(p,ensure_ascii=False))
        db.execute('INSERT INTO org_event_scopes VALUES(?,?)',(eid,scope))
    return {'recorded':True,'new':new}


def iter_impacts(db,team,rule,version):
    scope=db.execute('SELECT scope FROM rules WHERE team=? AND rule=? AND version=?',(team,rule,version)).fetchone()[0]
    direct={(x['task'],x['result']) for x in db.execute(
        'SELECT task,result FROM uses WHERE team=? AND rule=? AND version=?',(team,rule,version))}
    owners={(x['task'],x['result']):x['owner'] for x in db.execute(
        'SELECT task,result,owner FROM results WHERE team=? AND scope=?',(team,scope))}
    blocked={(x['task'],x['result']) for x in db.execute(
        'SELECT task,result FROM independent_results WHERE team=? AND rule=? AND scope=?',(team,rule,scope))}
    children={}
    for r in db.execute('SELECT parent_task,parent_result,task,result FROM derivations WHERE team=? AND scope=?',
                        (team,scope)):
        children.setdefault((r['parent_task'],r['parent_result']),[]).append((r['task'],r['result']))
    # Exhaust current version's direct roots before using separately attested continuations.
    # A past review certifies the reviewed result; it does not recertify every upstream edge.
    queue=[(0,1,(d,),0) for d in direct if d not in blocked]
    for r in db.execute("""SELECT id,task,result FROM review_cases WHERE team=? AND rule=? AND scope=? AND impact='indirect'
                        AND resolved_against=? AND disposition IN ('confirmed','corrected')""",(team,rule,scope,version)):
        dst=(r['task'],r['result'])
        if dst not in blocked:
            queue.append((1,1,(dst,),r['id']))
    heapq.heapify(queue)
    picked=set()
    while queue:
        phase,_,path,basis=heapq.heappop(queue)
        dst=path[-1]
        if dst in picked or dst in blocked:
            continue
        picked.add(dst)
        kind='direct' if dst in direct else 'indirect'
        yield kind,path,basis,owners[dst]
        for dest in children.get(dst,()):
            if dest not in picked and dest not in blocked:
                heapq.heappush(queue,(phase,len(path)+1,(*path,dest),basis))

def open_impacts(db,team,rule,version):
    scope=db.execute('SELECT scope FROM rules WHERE team=? AND rule=? AND version=?',(team,rule,version)).fetchone()[0]
    counts={'direct':0,'indirect':0}
    for kind,path,basis,owner in iter_impacts(db,team,rule,version):
        case_id=db.execute("""INSERT INTO review_cases(team,rule,version,scope,task,result,status,impact,owner,path)
                   VALUES(?,?,?,?,?,?,'open',?,?,?)""",
                   (team,rule,version,scope,*path[-1],kind,owner,encode_path(scope,path))).lastrowid
        if basis:
            db.execute('INSERT INTO review_evidence VALUES(?,?)',(case_id,basis))
        counts[kind]+=1
    return counts['direct'],counts['indirect']


def propose_legacy(db,team,member,p):
    p=payload('propose',p)
    rule=p['rule']; key=(team,rule); action='propose'
    org_access.require_scope(db,team,member,p['scope'],'write')
    org_access.require_rule_scopes(db,team,member,rule,'write')
    org_proposal_guard.require_simple_scope(db,team,p['scope'],rule)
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


class OrgRegistry:
    def __init__(self, db_path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory=sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.executescript(SCHEMA+org_enterprise.SCHEMA+org_access.SCHEMA+org_knowledge.SCHEMA+org_workflow.SCHEMA+org_proposal_guard.SCHEMA+org_intelligence.SCHEMA+org_federation.SCHEMA+vault_catalog.SCHEMA)
            db.execute("INSERT OR IGNORE INTO org_signing VALUES(1,randomblob(32))")
            db.commit()
            migrate_legacy(db)
            db.execute("BEGIN IMMEDIATE")
            org_lifecycle.migrate(db)
            vault_catalog.vault_objects.migrate(db)
            db.commit()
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
                db.execute('UPDATE enterprise_credentials SET credential=? WHERE team=? AND member=?',(digest(token),team,member))
                db.execute('UPDATE members SET token=? WHERE team=? AND member=?',(digest(token),team,member))
            elif current:
                raise RegistryError(409,'Member already enrolled')
            else:
                db.execute('INSERT INTO members VALUES(?,?,?,?)',(team,member,role,digest(token)))
            audit(db,team,'[host]','rotate' if rotate else 'enroll',detail=json.dumps([member,role],ensure_ascii=False))
        return {'team':team,'member':member,'role':role,'token':token}

    def enable_rehearsal_scope(self,team,scope,*,reason):
        with self.transaction() as db:
            return org_proposal_guard.configure_rehearsal(db,team,scope,reason)

    def access_admin(self,command,**fields):
        with self.transaction() as db:
            if command == 'enterprise-create':
                return org_enterprise.create(db,fields)
            return org_access.admin(db,command,fields)

    def revoke(self, team, member):
        with self.transaction() as db:
            changed=db.execute('UPDATE members SET token=NULL WHERE team=? AND member=? AND token IS NOT NULL',(team,member))
            if not changed.rowcount:
                raise RegistryError(404,'No active member')
            db.execute("""UPDATE members SET token=NULL WHERE team=? AND member IN
                       (SELECT member FROM agent_grants WHERE team=? AND sponsor=?)""",(team,team,member))
            audit(db,team,'[host]','revoke',detail=member)
        return {'revoked':True}

    def configure_agent(self,team,actor,version,capabilities):
        from org_knowledge import seq, enum, enc, text
        caps=sorted({enum(c,org_leases.CAPS) for c in seq(capabilities,1,len(org_leases.CAPS))})
        with self.transaction() as db:
            if not db.execute("SELECT 1 FROM agent_grants WHERE team=? AND member=?",(team,actor)).fetchone():
                raise RegistryError(404,"Register the actor first")
            db.execute("INSERT OR REPLACE INTO org_actor_versions VALUES(?,?,?)",(team,actor,text(version)))
            db.execute("INSERT OR REPLACE INTO org_actor_caps VALUES(?,?,?)",(team,actor,enc(caps)))
            db.execute("UPDATE org_leases SET revoked=1 WHERE team=? AND actor=?",(team,actor))
            org_leases.reclaim(db,team)
            audit(db,team,"[host]","agent-version",detail=json.dumps([actor,version,caps]))
        return {"actor":actor,"version":version,"capabilities":caps}

    def assign_agent(self, team, member, sponsor, scope, *, version="v1"):
        team,member,sponsor,scope=(clean(v,k) for k,v in
            [('team',team),('member',member),('sponsor',sponsor),('scope',scope)])
        token=secrets.token_urlsafe(32)
        with self.transaction() as db:
            if not db.execute("SELECT 1 FROM members WHERE team=? AND member=? AND role IN ('member','reviewer') AND token IS NOT NULL",
                              (team,sponsor)).fetchone():
                raise RegistryError(403,'An active team member must sponsor the agent')
            if org_enterprise.managed(db,team):
                org_access.require_scope(db,team,sponsor,scope,'read')
            if db.execute('SELECT 1 FROM members WHERE team=? AND member=?',(team,member)).fetchone():
                raise RegistryError(409,'Identity already enrolled')
            db.execute("INSERT INTO members VALUES(?,?,'agent',?)",(team,member,digest(token)))
            db.execute("INSERT INTO org_actor_caps VALUES(?,?,?)",(team,member,json.dumps(sorted(org_leases.CAPS))))
            db.execute("INSERT INTO org_actor_versions VALUES(?,?,?)",(team,member,clean(version,"version")))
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
                'rules':[dict(r) for r in rules],'uses':[dict(r) for r in uses],'events':[],'reviews':[],
                'results':[],'derivations':[]}

    @staticmethod
    def _view(db, team, member, role, profile):
        if profile:
            visible = {s for s, modes in profile["permissions"].items() if "read" in modes}
            db.create_function('project_visible',1,visible.__contains__)
            db.create_function('team_audit_visible',0,lambda: 0)
        else:
            denied={scope for scope, in db.execute('SELECT scope FROM org_projects WHERE team=?',(team,))
                    if not org_access.allowed(db,team,member,scope,'read')}
            db.create_function('project_visible',1,lambda scope: scope not in denied)
            db.create_function('team_audit_visible',0,lambda: not denied)
        def rows(sql):
            return [dict(row) for row in db.execute(sql,(team,))]
        reviews=rows("""SELECT r.id,r.rule,r.version,r.scope,r.task,r.result,r.status,r.disposition,r.note,
                     r.resolved_against,r.impact,r.owner,r.path,b.basis_review_id,COALESCE(a.version,0) AS against
                     FROM review_cases r LEFT JOIN rules a ON a.team=r.team AND a.rule=r.rule AND a.status='active' AND a.scope=r.scope
                     LEFT JOIN review_evidence b ON b.case_id=r.id
                     WHERE r.team=? AND project_visible(r.scope) ORDER BY r.id DESC""")
        for item in reviews:
            item['path']=json.loads(item['path'])
        return {'team':team,'member':member,'role':role,
                'rules':rows('SELECT rule,version,base,scope,text,source,author,status FROM rules WHERE team=? AND project_visible(scope) ORDER BY rule,version DESC'),
                'uses':rows('SELECT rule,version,scope,task,result,member FROM uses WHERE team=? AND project_visible(scope) ORDER BY rule,version,task,result'),
                'reviews':reviews,
                'results':rows('SELECT scope,task,result,owner FROM results WHERE team=? AND project_visible(scope) ORDER BY scope,task,result'),
                'derivations':rows("""SELECT scope,parent_task,parent_result,task,result,member FROM derivations
                                    WHERE team=? AND project_visible(scope) ORDER BY scope,parent_task,parent_result,task,result"""),
                'events':rows("""SELECT e.id,e.kind,e.rule,e.version,e.member,e.at,e.detail,d.review_policy,
                              d.direct_count,d.indirect_count FROM events e LEFT JOIN impact_decisions d
                              ON d.event_id=e.id WHERE e.team=? AND (team_audit_visible() OR
                               (EXISTS (SELECT 1 FROM org_event_scopes x WHERE x.id=e.id)
                                AND NOT EXISTS (SELECT 1 FROM org_event_scopes x WHERE x.id=e.id AND NOT project_visible(x.scope))) OR
                               (NOT EXISTS (SELECT 1 FROM org_event_scopes x WHERE x.id=e.id) AND
                                EXISTS (SELECT 1 FROM rules rr WHERE rr.team=e.team AND rr.rule=e.rule AND rr.version=e.version)
                                AND NOT EXISTS (SELECT 1 FROM rules rr WHERE rr.team=e.team AND rr.rule=e.rule AND NOT project_visible(rr.scope))))
                              ORDER BY e.id DESC""")}

    @staticmethod
    def _selection(db, row):
        secret = db.execute('SELECT secret FROM org_signing WHERE singleton=1').fetchone()[0]
        payload = json.dumps([row[k] for k in ('team','member','role','token')]).encode()
        return hmac.new(secret, b'direct-actor/v1:' + payload, hashlib.sha256).hexdigest()

    def list_local_actors(self):
        with self.transaction(write=False) as db:
            rows=db.execute("""SELECT m.team,m.member,m.role,m.token,COALESCE(g.scope,'') AS scope
                            FROM members m LEFT JOIN agent_grants g ON g.team=m.team AND g.member=m.member
                            LEFT JOIN members s ON s.team=g.team AND s.member=g.sponsor
                            WHERE m.token IS NOT NULL AND NOT EXISTS (SELECT 1 FROM enterprises e WHERE e.team=m.team)
                              AND (m.role!='agent' OR (g.scope IS NOT NULL AND s.token IS NOT NULL AND s.role IN ('member','reviewer')))
                            ORDER BY CASE m.role WHEN 'reviewer' THEN 0 WHEN 'member' THEN 1 ELSE 2 END, m.team, m.member""").fetchall()
            return [dict(team=r['team'],member=r['member'],role=r['role'],scope=r['scope'],
                         selection=self._selection(db,r)) for r in rows]

    def identity(self,db,token,external,direct_identity=None):
        if direct_identity is not None:
            if org_enterprise.managed(db,direct_identity[0]):
                raise RegistryError(401,'Enterprise login required')
            row=db.execute('SELECT team,member,role,token FROM members WHERE team=? AND member=? AND token IS NOT NULL',direct_identity[:2]).fetchone()
            if row is None: raise RegistryError(401,'Invalid or revoked member')
            if len(direct_identity)>2 and direct_identity[2]!=self._selection(db,row):
                raise RegistryError(409,'本机成员已变更，请刷新工作台重新选择。')
            return tuple(row)[:3]
        if token.startswith(("session.", "sso.")):
            return org_enterprise.resolve_session(db,token)
        if token.startswith("lease."):
            grant=org_leases.lookup(db,token)
            return grant["team"],grant["actor"],"agent"
        ident=(db.execute('''SELECT m.team,m.member,m.role FROM members m JOIN org_identities i USING(team,member)
              WHERE i.issuer=? AND i.subject=? AND m.token IS NOT NULL''',external).fetchone() if external else db.execute('SELECT team,member,role FROM members WHERE token=?',(digest(token),)).fetchone())
        if not ident or (ident['role'] != 'agent' and org_enterprise.managed(db,ident['team'])):
            raise RegistryError(401,'Invalid or revoked member token')
        return tuple(ident)

    def expose_memory(self,token,data):
        from org_knowledge import text
        task=text(data.get("task"))
        scope=text(data.get("scope"))
        request={k:v for k,v in data.items() if k!="task"}
        request["op"]="recall"
        external=org_access.introspect(token[5:]) if token.startswith("oidc:") else None
        with self.transaction(False) as db:
            team,member,role=self.identity(db,token,external)
            if role=="agent": org_leases.authorize(db,token,"expose-memory",data)
            revision=org_lifecycle.revision(db,(team,scope))
        result=self.execute(token,"knowledge_memory",request)
        with self.transaction() as db:
            team,member,role=self.identity(db,token,org_access.introspect(token[5:]) if external else None)
            lease=org_leases.authorize(db,token,"expose-memory",data) if role=="agent" else None
            org_access.require_scope(db,team,member,scope,"read")
            if revision!=org_lifecycle.revision(db,(team,scope)): raise RegistryError(409,"Memory changed; recall again")
            for hit in result["insights"]:
                ref={"step":hit["step"],"layer":"insight","id":hit["id"]}
                hit["exposure_id"]=org_intelligence.issue_receipt(db,team,scope,member,task,ref,lease)
            for hit in result["recommended"]:
                ref={"step":hit["step"],"layer":"raw"}
                hit["exposure_id"]=org_intelligence.issue_receipt(db,team,scope,member,task,ref,lease)
        return result

    def execute(self, token, action, data, *, direct_identity=None):
        if direct_identity is None and (not isinstance(token,str) or not 1<=len(token)<=(16500 if token.startswith('sso.') else 16384 if token.startswith('oidc:') else 256)):
            raise RegistryError(401,'Invalid or revoked member token')
        if not isinstance(data,dict): raise RegistryError(400,"Expected operation object")
        external=org_access.introspect(token[5:]) if direct_identity is None and token.startswith('oidc:') else None
        if action=="catalog-sync":
            if data or direct_identity is None:
                raise RegistryError(403,"请从本机直连审核人账户更新索引")
            with self.transaction(write=False) as db:
                team,member,role=self.identity(db,token,external,direct_identity=direct_identity)
                if role!="reviewer":
                    raise RegistryError(403,"仅本机审核人可以同步原库")
                binding=db.execute("SELECT source_db,source_project,settings,sanitizer FROM vc_bindings WHERE team=?",(team,)).fetchone()
            if not binding:
                raise RegistryError(409,"本机尚未绑定原库")
            from vault_build import sync
            try:
                return sync(self,team,*binding)
            except (OSError,ValueError) as exc:
                raise RegistryError(409,"同步未完成，原索引保留。请检查本机原库和提炼配置。") from exc
        if action=="generation-review" and data.get("transition") in ("validate","shadow"):
            return org_lifecycle.assess(self,token,data,direct_identity=direct_identity)
        if action=="expose-memory":
            return self.expose_memory(token,data)
        if action == 'enterprise-login':
            with self.transaction() as db:
                return org_enterprise.login(db,token,data,external)
        if action=='knowledge_memory' and isinstance(data,dict) and data.get("op") not in ("bind","cite","feedback"):
            import org_memory_runtime
            return org_memory_runtime.run_scoped(self,token,external,data,direct_identity=direct_identity)
        with self.transaction(write=token.startswith("lease.") or action not in ('view','rule-read','lineage-export','workflow-detail','workflow-page','knowledge_maintenance','catalog-browse','catalog-detail','catalog-compare','catalog-download','catalog-verify','catalog-related','catalog-reconcile','catalog-review-history')) as db:
            team,member,role = self.identity(db,token,external,direct_identity=direct_identity)
            if role=="agent" and not token.startswith("lease.") and action!="lease-claim" and db.execute("SELECT 1 FROM org_leases WHERE team=? AND actor=? LIMIT 1",(team,member)).fetchone():
                raise RegistryError(403,"Use the registered task credential")
            lease=None
            if token.startswith("lease."):
                lease=org_leases.authorize(db,token,action,data,True)
            if action in vault_catalog.ACTIONS:
                return vault_catalog.operations(db,team,member,role,action,data)
            if action in org_enterprise.ACTIONS:
                if role == 'agent': raise RegistryError(403,'Human appointment required')
                if action == 'enterprise-logout': return org_enterprise.logout(db,token,data)
                return org_enterprise.manage(db,team,member,action,data)
            if action in org_federation.ACTIONS:
                if role=="agent" and not lease: raise RegistryError(403,"Task credential required")
                return org_federation.execute(db,team,member,role,action,data)
            if action in org_intelligence.ACTIONS:
                return org_intelligence.execute(db,team,member,role,action,data,lease)
            if (external or token.startswith('sso.')) and action=='workflow-enqueue':
                raise RegistryError(403,'Offline delivery requires a revocable local member credential')
            if action in org_proposal_form.ACTIONS:
                if role=='agent':raise RegistryError(403,'Human team member required')
                return org_proposal_form.execute(db,team,member,role,action,data)
            if action in org_knowledge.ACTIONS or action in org_workflow.ACTIONS:
                if role=='agent' and not (lease and (action=='knowledge_evaluate' or
                        (action=='knowledge_memory' and data.get('op')=='cite'))):
                    raise RegistryError(403,'Human team member required')
                if lease and action=='knowledge_evaluate':
                    return org_knowledge.evaluate(db,team,member,{**data,'engine':'opa'})
                if lease and action=='knowledge_memory':
                    return org_intelligence.citations(db,team,lease['scope'],member,role,'exposure_ack',data,lease)
                module=org_knowledge if action in org_knowledge.ACTIONS else org_workflow
                return module.execute(db,team,member,role,action,data)
            if action in org_exchange.ACTIONS:
                return org_exchange.execute(db,team,member,role,action,data)
            p=payload(action,data)
            if role=='agent':
                grant=db.execute("""SELECT g.scope,g.sponsor FROM agent_grants g JOIN members s ON
                                 s.team=g.team AND s.member=g.sponsor WHERE g.team=? AND g.member=?
                                 AND s.token IS NOT NULL AND s.role IN ('member','reviewer')""",(team,member)).fetchone()
                if not grant:
                    raise RegistryError(401,'Agent grant is inactive')
                if action=='view':
                    org_access.require_scope(db,team,member,grant['scope'],'read')
                    return self._agent_view(db,team,member,grant)
                if action!='use' or p['scope']!=grant['scope']:
                    raise RegistryError(403,'Agent grant only permits use within its assigned scope')
            if action=='view':
                profile = org_enterprise.profile(db,team,member)
                member_view = {**profile,**self._view(db,team,member,role,profile),**org_workflow.view(db,team,member,role,p)}
                return vault_catalog.describe_imports(db,team,member_view)
            if 'scope' in p:
                org_access.require_scope(db,team,member,p['scope'],'write')
            if action=='result':
                added=register_result(db,team,member,p['scope'],p['task'],p['result'])
                if added:
                    eid=audit(db,team,member,'result',detail=json.dumps(p,ensure_ascii=False))
                    db.execute('INSERT INTO org_event_scopes VALUES(?,?)',(eid,p['scope']))
                return {'recorded':True,'new':added}
            if action=='derive':
                return register_edge(db,team,member,role if org_access.allowed(db,team,member,p['scope'],'review') else 'member',p)
            if action=='resolve':
                case=db.execute('SELECT scope,rule FROM review_cases WHERE team=? AND id=?',(team,p['review_id'])).fetchone()
                if case:
                    org_access.require_scope(db,team,member,case['scope'],'write')
                    if role=='reviewer' and not org_access.allowed(db,team,member,case['scope'],'review'):
                        role='member'
                return self._resolve(db,team,member,role,p)
            rule=p['rule']
            key=(team,rule)
            if action=='propose':
                return propose_legacy(db,team,member,p)
            version=p['version']
            vk=(*key,version)
            if role=='agent':
                row=db.execute("SELECT * FROM rules WHERE team=? AND rule=? AND version=? AND scope=? AND status='active'",
                               (*vk,grant['scope'])).fetchone()
            else:
                row=db.execute('SELECT * FROM rules WHERE team=? AND rule=? AND version=?',vk).fetchone()
            if not row:
                raise RegistryError(404,'Unknown rule version')
            org_access.require_scope(db,team,member,row['scope'],'write' if action=='use' else 'review')
            if action in ('publish','withdraw'):
                org_access.require_rule_scopes(db,team,member,rule,'review')
            if action=='use':
                if row['status']!='active' or p['scope']!=row['scope']:
                    raise RegistryError(409,'Only the active rule in its declared scope can be used')
                result_key=(team,p['scope'],p['task'],p['result'])
                register_result(db,team,member,*result_key[1:])
                owner=db.execute('SELECT owner FROM results WHERE team=? AND scope=? AND task=? AND result=?',
                                 result_key).fetchone()[0]
                if owner!=member and not org_access.allowed(db,team,member,p['scope'],'review'):
                    raise RegistryError(403,'Only the result owner or a reviewer may register its use')
                added=db.execute('INSERT OR IGNORE INTO uses VALUES(?,?,?,?,?,?,?)',
                                 (*vk,p['scope'],p['task'],p['result'],member)).rowcount
                if added:
                    db.execute('DELETE FROM independent_results WHERE team=? AND rule=? AND scope=? AND task=? AND result=?',
                               (team,rule,*result_key[1:]))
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
            decision = p.get("reason","")
            if action=='publish':
                org_workflow.before_publish(db,team,member,rule,version)
                org_proposal_guard.before_publish(db,team,member,rule,version,row['scope'])
                if old and db.execute("""SELECT count(*) FROM kn_bundles
                     WHERE team=? AND rule=? AND version IN (?,?)""",(*key,old,version)).fetchone()[0]==2:
                    comparison=org_knowledge.diff_policy(db,team,member,role,dict(rule=rule,old=old,new=version))
                    regressions = [c['case'] for c in comparison['cases']
                                   if c['before']==c['expected'] and c['after']!=c['expected']]
                    if regressions and not decision:
                        raise RegistryError(409, f"有 {len(regressions)} 个原本正确的案例变为错误，请填写接受差异的理由。")
                    decision=org_knowledge.enc(dict(reason=decision,comparison=comparison,regressions=regressions))
            policy=p['review_policy']
            direct_count=indirect_count=0
            if old is not None:
                db.execute("UPDATE rules SET status=? WHERE team=? AND rule=? AND version=?",
                           ('withdrawn' if action=='withdraw' else 'superseded',*key,old))
                if policy=='historical':
                    direct_count,indirect_count=open_impacts(db,team,rule,old)
                org_lifecycle.invalidate(db,team,rule,old)
                db.execute("INSERT OR IGNORE INTO org_review_due SELECT id,unixepoch()+604800 FROM review_cases WHERE team=? AND rule=? AND version=?",(team,rule,old))
            if action=='publish':
                db.execute("UPDATE rules SET status='active' WHERE team=? AND rule=? AND version=?",vk)
            db.execute("UPDATE rules SET status='obsolete' WHERE team=? AND rule=? AND status='proposed'",key)
            eid=audit(db,team,member,action,rule,version,decision)
            if old is not None:
                import org_memory_freshness
                previous_scope = db.execute("SELECT scope FROM rules WHERE team=? AND rule=? AND version=?",(*key,old)).fetchone()[0]
                org_memory_freshness.invalidate_rule(db,team,previous_scope,rule,old)
            db.execute('INSERT INTO org_event_scopes VALUES(?,?)',(eid,row['scope']))
            if old is not None:
                db.execute('INSERT OR IGNORE INTO org_event_scopes SELECT ?,scope FROM rules WHERE team=? AND rule=? AND version=?',(eid,*key,old))
            org_federation.signal(db,team,row['scope'],action,rule,version)
            if old is not None:
                old_scope=db.execute('SELECT scope FROM rules WHERE team=? AND rule=? AND version=?',(*key,old)).fetchone()[0]
                if old_scope!=row['scope']: org_federation.signal(db,team,old_scope,'withdraw',rule,old)
            db.execute('INSERT INTO impact_decisions VALUES(?,?,?,?)',(eid,policy,direct_count,indirect_count))
            return {'rule':rule,'version':version,'status':'active' if action=='publish' else 'withdrawn',
                    'review_policy':policy,'direct_count':direct_count,'indirect_count':indirect_count}

    @staticmethod
    def _resolve(db, team, member, role, p):
        item=db.execute('SELECT * FROM review_cases WHERE team=? AND id=?',(team,p['review_id'])).fetchone()
        if not item:
            raise RegistryError(404,'Unknown review')
        key=(team,item['rule'])
        if role!='reviewer' and item['owner']!=member:
            raise RegistryError(403,'Only the result recorder or a reviewer may close a review')
        active=db.execute("SELECT version,scope FROM rules WHERE team=? AND rule=? AND status='active' AND scope=?",(*key,item['scope'])).fetchone()
        now=active['version'] if active else 0
        if p['against']!=now or item['status']!='open':
            raise RegistryError(409,'Review is closed or the target version changed')
        disp=p['disposition']
        if disp not in ('corrected','confirmed','independent'):
            raise RegistryError(400,'Unknown disposition')
        dependency_key=(*key,item['scope'],item['task'],item['result'])
        if disp!='independent':
            if not active or active['scope']!=item['scope']:
                raise RegistryError(409,'A same-scope active rule is required to confirm this dependency')
            db.execute('DELETE FROM independent_results WHERE team=? AND rule=? AND scope=? AND task=? AND result=?',
                       dependency_key)
            if item['impact']=='direct':
                db.execute('INSERT OR IGNORE INTO uses VALUES(?,?,?,?,?,?,?)',
                           (*key,now,item['scope'],item['task'],item['result'],item['owner']))
        else:
            db.execute('INSERT OR IGNORE INTO independent_results VALUES(?,?,?,?,?)',dependency_key)
        db.execute("UPDATE review_cases SET status='closed',disposition=?,note=?,resolved_against=? WHERE id=? AND team=?",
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
    agent.add_argument('--version',default='v1')
    configure=sub.add_parser('configure-agent')
    for field in ('team','actor','version'): configure.add_argument(field)
    configure.add_argument('capabilities',nargs='+',choices=sorted(org_leases.CAPS))
    for name in ('import-wikitrace-corpus','export-wikitrace-corpus'):
        corpus=sub.add_parser(name)
        corpus.add_argument('--scope',required=True);corpus.add_argument('--corpus',required=True)
    imp=sub.add_parser('import-wikitrace',help='Bind one local WikiTrace compilation and original trajectory line')
    for field in ('corpus','step','rule','evidence'):
        imp.add_argument('--'+field,required=True)
    for field in ('line','version'):
        imp.add_argument('--'+field,required=True,type=int)
    imp.add_argument('--raw-file',default='solver.full.jsonl')
    sub.add_parser('act').add_argument('action',choices=sorted(ALL_ACTIONS))
    sub.add_parser('access').add_argument('operation',choices=['enterprise-create','project','grant','department-member','identity','unbind-identity','export-relations'])
    practice=sub.add_parser('rehearsal-scope',help='Designate a named scope in an isolated practice-only database')
    practice.add_argument('team');practice.add_argument('scope');practice.add_argument('--reason',required=True)
    arg=ap.parse_args(argv)
    try:
        registry=OrgRegistry(arg.db)
        if arg.command in ('import-wikitrace-corpus','export-wikitrace-corpus'):
            import org_corpus_io
            token=os.environ.get('BRIDGE_MEMBER_TOKEN')
            if arg.command=='import-wikitrace-corpus':
                runs=org_corpus_io.load(arg.corpus)
                out=registry.execute(token,'knowledge_memory',{'op':'corpus_import','scope':arg.scope,'runs':runs})
            else:
                result=registry.execute(token,'knowledge_memory',{'op':'corpus_export','scope':arg.scope})
                out=org_corpus_io.export(result['rows'],arg.corpus)
        elif arg.command=='import-wikitrace':
            from org_wikitrace import load
            out=registry.execute(os.environ.get('BRIDGE_MEMBER_TOKEN'),'knowledge_trace_bind',load(arg))
        elif arg.command in ('act','access'):
            limit=(24*1024*1024 if arg.action=='artifact-offer' else 8*1024*1024 if arg.action=='knowledge_memory' else 65536) if arg.command=='act' else 65536
            raw=sys.stdin.buffer.read(limit+1)
            if len(raw)>limit:
                raise RegistryError(400,'Command body too large')
            try:
                data=json.loads(raw.decode('utf-8-sig') or '{}')
            except (ValueError,UnicodeError) as exc:
                raise RegistryError(400,'Expected a UTF-8 JSON object on stdin') from exc
            out=registry.access_admin(arg.operation,**data) if arg.command=='access' else registry.execute(os.environ.get('BRIDGE_MEMBER_TOKEN'),arg.action,data)
        elif arg.command=='rehearsal-scope':
            out=registry.enable_rehearsal_scope(arg.team,arg.scope,reason=arg.reason)
        elif arg.command=='configure-agent':
            out=registry.configure_agent(arg.team,arg.actor,arg.version,arg.capabilities)
        elif arg.command=='assign-agent':
            out=registry.assign_agent(arg.team,arg.member,arg.sponsor,arg.scope,version=arg.version)
        elif arg.command=='revoke':
            out=registry.revoke(arg.team,arg.member)
        else:
            out=registry.enroll(arg.team,arg.member,getattr(arg,'role','member'),rotate=arg.command=='rotate')
        print(json.dumps(out,ensure_ascii=True))
    except RegistryError as exc:
        print(json.dumps({'error':str(exc),'status':exc.status}),file=sys.stderr)
        return 1
    return 0
