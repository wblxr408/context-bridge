"""Host-managed departments, project grants and a Keycloak resource-server adapter."""
import base64
import json
import os
import sqlite3
import time
from urllib import parse, request, error

SCHEMA = """
CREATE TABLE IF NOT EXISTS org_projects(team TEXT, scope TEXT, PRIMARY KEY(team,scope));
CREATE TABLE IF NOT EXISTS org_departments(team TEXT, department TEXT, member TEXT, PRIMARY KEY(team,department,member));
CREATE TABLE IF NOT EXISTS org_grants(team TEXT,scope TEXT,subject_type TEXT,subject TEXT,level TEXT,
 PRIMARY KEY(team,scope,subject_type,subject), FOREIGN KEY(team,scope) REFERENCES org_projects(team,scope));
CREATE TABLE IF NOT EXISTS org_identities(issuer TEXT,subject TEXT,team TEXT,member TEXT,PRIMARY KEY(issuer,subject),
 FOREIGN KEY(team,member) REFERENCES members(team,member));
CREATE TABLE IF NOT EXISTS org_event_scopes(id INTEGER,scope TEXT,PRIMARY KEY(id,scope),FOREIGN KEY(id) REFERENCES events(id));
"""
LEVELS={'none':0,'read':1,'write':2,'review':3}

def fail(status,message):
    from org_rules import RegistryError
    raise RegistryError(status,message)

def allowed(db,team,member,scope,mode):
    actor=db.execute('SELECT role FROM members WHERE team=? AND member=? AND token IS NOT NULL',(team,member)).fetchone()
    if not actor or mode not in ('read','write','review') or not scope:return False
    if actor[0]=='agent':
        sponsor=db.execute('SELECT sponsor FROM agent_grants WHERE team=? AND member=? AND scope=?',(team,member,scope)).fetchone()
        return bool(sponsor and mode!='review' and allowed(db,team,sponsor[0],scope,mode))
    import org_enterprise
    if org_enterprise.managed(db,team) and not org_enterprise.scope_allowed(db,team,member,scope,mode):return False
    if mode=='review' and actor[0]!='reviewer':return False
    if not db.execute('SELECT 1 FROM org_projects WHERE team=? AND scope=?',(team,scope)).fetchone():return True
    from org_relations import remote_check
    return project_level(db,team,member,scope)>=LEVELS[mode] and remote_check(team,member,scope,mode)

def project_level(db,team,member,scope):
    levels=db.execute("""SELECT level FROM org_grants AS g WHERE team=? AND scope=? AND
        ((subject_type='member' AND subject=?) OR (subject_type='department' AND EXISTS
          (SELECT 1 FROM org_departments WHERE team=g.team AND department=g.subject AND member=?)))""",
        (team,scope,member,member))
    return max((LEVELS[row[0]] for row in levels), default=0)

def require_scope(db,team,member,scope,mode):
    if not allowed(db,team,member,scope,mode):fail(403,'No current project permission')

def require_rule_scopes(db,team,member,rule,mode):
    for (scope,) in db.execute('SELECT DISTINCT scope FROM rules WHERE team=? AND rule=?',(team,rule)):
        require_scope(db,team,member,scope,mode)

def admin(db,cmd,p):
    from org_rules import audit,clean
    if cmd=='export-relations':
        from org_relations import export
        if set(p)!={'team'}:fail(400,'Expected team only')
        return export(db,clean(p['team'],'team'))
    fields={'project':{'team','scope'},'department-member':{'team','department','member','enabled'},
            'grant':{'team','scope','subject_type','subject','level'},'identity':{'team','member','issuer','subject'},
            'unbind-identity':{'team','member','issuer','subject'}}
    if cmd not in fields or set(p)!=fields[cmd]:fail(400,'Unexpected administration parameters')
    p={k:clean(v,k,512) if k!='enabled' else v for k,v in p.items()};team=p['team']
    if not db.execute('SELECT 1 FROM members WHERE team=?',(team,)).fetchone():fail(404,'Unknown team')
    if 'member' in p and not db.execute("SELECT 1 FROM members WHERE team=? AND member=? AND role!='agent'",(team,p['member'])).fetchone():fail(404,'Unknown human member')
    if cmd=='project':db.execute('INSERT OR IGNORE INTO org_projects VALUES(?,?)',(team,p['scope']))
    elif cmd=='department-member':
        v=(team,p['department'],p['member'])
        if type(p['enabled']) is not bool:fail(400,'enabled must be a boolean')
        if p['enabled']:db.execute('INSERT OR IGNORE INTO org_departments VALUES(?,?,?)',v)
        else:db.execute('DELETE FROM org_departments WHERE team=? AND department=? AND member=?',v)
    elif cmd=='grant':
        if p['subject_type'] not in ('department','member') or p['level'] not in LEVELS:fail(400,'Invalid grant')
        if not db.execute('SELECT 1 FROM org_projects WHERE team=? AND scope=?',(team,p['scope'])).fetchone():fail(404,'Protect the project first')
        if p['subject_type']=='member' and not db.execute("SELECT 1 FROM members WHERE team=? AND member=? AND role!='agent'",(team,p['subject'])).fetchone():fail(404,'Unknown human member')
        v=(team,p['scope'],p['subject_type'],p['subject'])
        if p['level']=='none':db.execute('DELETE FROM org_grants WHERE team=? AND scope=? AND subject_type=? AND subject=?',v)
        else:db.execute('INSERT OR REPLACE INTO org_grants VALUES(?,?,?,?,?)',(*v,p['level']))
    else:
        if not trusted_issuer(p['issuer']):fail(400,'Issuer must be a trusted HTTPS realm')
        v=(p['issuer'],p['subject'],team,p['member'])
        import org_enterprise
        table = org_enterprise.identity_table(db,team)
        if cmd=='unbind-identity':
            db.execute(f'DELETE FROM {table} WHERE issuer=? AND subject=? AND team=? AND member=?',v)
        else:
            try:
                db.execute(f'INSERT INTO {table} VALUES(?,?,?,?)',v)
            except sqlite3.IntegrityError:
                if not db.execute(f'SELECT 1 FROM {table} WHERE issuer=? AND subject=? AND team=? AND member=?',v).fetchone():
                    fail(409,'Identity already bound')
    ev=audit(db,team,'[host]',cmd,detail=json.dumps({k:v for k,v in p.items() if k not in ('issuer','subject') or cmd=='grant'},ensure_ascii=False))
    if 'scope' in p:db.execute('INSERT INTO org_event_scopes VALUES(?,?)',(ev,p['scope']))
    return {'updated':True,'operation':cmd}

class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self,*args):return None

def validate_claims(claims,issuer,audience,now):
    if not isinstance(claims,dict):fail(401,'Invalid identity')
    aud=claims.get('aud');aud=[aud] if isinstance(aud,str) else aud
    if (claims.get('active') is not True or claims.get('iss')!=issuer or not isinstance(aud,list) or audience not in aud
        or not isinstance(claims.get('sub'),str) or not 0<len(claims['sub'])<=512
        or type(claims.get('exp')) not in (int,float) or not now<claims['exp']<float('inf')
        or type(claims.get('nbf',0)) not in (int,float) or not claims.get('nbf',0)<=now):
        fail(401,'Invalid or expired external identity')
    return issuer,claims['sub']

def trusted_issuer(issuer):
    u = parse.urlsplit(issuer)
    local = (os.environ.get('BRIDGE_OIDC_ALLOW_LOOPBACK_HTTP') == '1'
             and u.scheme == 'http' and u.hostname in ('127.0.0.1', 'localhost', '::1'))
    return (u.scheme == 'https' or local) and u.hostname and not (u.username or u.password or u.query or u.fragment)

def client_authorization():
    client = parse.quote_plus(os.environ['BRIDGE_OIDC_CLIENT_ID'])
    secret = parse.quote_plus(os.environ['BRIDGE_OIDC_CLIENT_SECRET'])
    return 'Basic ' + base64.b64encode((client + ':' + secret).encode()).decode()

def introspect(token):
    issuer=os.environ.get('BRIDGE_OIDC_ISSUER',''); audience=os.environ.get('BRIDGE_OIDC_AUDIENCE','')
    client=os.environ.get('BRIDGE_OIDC_CLIENT_ID',''); secret=os.environ.get('BRIDGE_OIDC_CLIENT_SECRET','')
    if not trusted_issuer(issuer) or not all((audience,client,secret)):
        fail(401,'External identity is not configured')
    req=request.Request(issuer.rstrip('/')+'/protocol/openid-connect/token/introspect',
        data=parse.urlencode({'token':token,'token_type_hint':'access_token'}).encode(),
        headers={'Authorization':client_authorization(),'Content-Type':'application/x-www-form-urlencoded','Accept':'application/json'})
    try:
        with request.build_opener(NoRedirect).open(req,timeout=5) as resp:
            blob=resp.read(65537)
        if len(blob)>65536:fail(503,'Identity service response too large')
        claims=json.loads(blob)
    except (error.URLError,OSError,UnicodeError,json.JSONDecodeError):fail(503,'Identity service unavailable')
    return validate_claims(claims,issuer,audience,time.time())
