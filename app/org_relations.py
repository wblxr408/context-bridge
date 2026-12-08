"""Export a single team's managed human project permissions using OpenFGA schema 1.1."""
import base64,json

def oid(kind,team,name):
    # Structural encoding keeps arbitrary project / department IDs unambiguous.
    key=base64.urlsafe_b64encode(json.dumps([team,name],ensure_ascii=False,separators=(',',':')).encode()).decode().rstrip('=')
    return kind+':'+key

def export(db,team):
    direct={'this':{}}
    def relation(key):return {'computedUserset':{'relation':key}}
    def union(*terms):return {'union':{'child':[relation(x) for x in terms]}}
    def both(a,b):return {'intersection':{'child':[relation(a),b]}}
    def reltypes(*pairs):return {'directly_related_user_types':[dict(type=k,**({'relation':r} if r else {})) for k,r in pairs]}
    human=reltypes(('user',None));grantee=reltypes(('user',None),('department','member'))
    access=('read_grant','write_grant','review_grant')
    model={'schema_version':'1.1','type_definitions':[
        {'type':'user'},{'type':'department','relations':{'member':direct},'metadata':{'relations':{'member':human}}},
        {'type':'project','relations':{**{k:direct for k in (*access,'active_member','qualified_reviewer')},
        'can_read':both('active_member',union(*access)),'can_write':both('active_member',union(*access[1:])),
        'can_review':both('qualified_reviewer',relation('review_grant'))},
        'metadata':{'relations':{**{k:grantee for k in access},'active_member':human,'qualified_reviewer':human}}}]}
    people=dict(db.execute("SELECT member,role FROM members WHERE team=? AND token IS NOT NULL AND role IN ('member','reviewer') ORDER BY member",(team,)))
    projects=[s for s, in db.execute('SELECT scope FROM org_projects WHERE team=? ORDER BY scope',(team,))]
    depts={d for d, in db.execute('SELECT department FROM org_departments WHERE team=? UNION SELECT subject FROM org_grants WHERE team=? AND subject_type=\'department\'',(team,team))}
    ids={'members':{m:oid('user',team,m) for m in people},'projects':{s:oid('project',team,s) for s in projects},
         'departments':{d:oid('department',team,d) for d in sorted(depts)}}
    tuples=[]
    def link(u,r,o):tuples.append(dict(user=u,relation=r,object=o))
    import org_enterprise
    if org_enterprise.managed(db,team):
        from org_access import LEVELS, project_level
        # Department grants are upper bounds. Export the effective appointment of each human.
        for scope in projects:
            for member in people:
                level = project_level(db,team,member,scope)
                for mode in ('review','write','read'):
                    if level >= LEVELS[mode] and org_enterprise.scope_allowed(db,team,member,scope,mode):
                        person, project = ids['members'][member], ids['projects'][scope]
                        link(person,'active_member',project)
                        link(person,mode+'_grant',project)
                        if mode == 'review':
                            link(person,'qualified_reviewer',project)
                        break
        return {'schema':'context-bridge.managed-human-projects.v1','team':team,'authorization_model':model,'tuples':tuples,'ids':ids}
    for d,m in db.execute('SELECT department,member FROM org_departments WHERE team=? ORDER BY department,member',(team,)):
        if m in people:link(ids['members'][m],'member',ids['departments'][d])
    for s in projects:
        for m,role in people.items():
            link(ids['members'][m],'active_member',ids['projects'][s])
            if role=='reviewer':link(ids['members'][m],'qualified_reviewer',ids['projects'][s])
    for s,kind,name,lvl in db.execute('SELECT scope,subject_type,subject,level FROM org_grants WHERE team=? ORDER BY scope,subject_type,subject',(team,)):
        if kind=='member' and name not in people:continue
        u=ids['members'][name] if kind=='member' else ids['departments'][name]+'#member'
        link(u,lvl+'_grant',ids['projects'][s])
    return {'schema':'context-bridge.managed-human-projects.v1','team':team,'authorization_model':model,'tuples':tuples,'ids':ids}



def remote_check(team,member,scope,mode):
    """Optional second authority. A remote allowance never grants missing local rights."""
    import os,re
    from urllib import request,parse,error
    from org_access import NoRedirect,fail
    raw=os.getenv('BRIDGE_FGA_CONFIG','')
    if not raw:return True
    try:
        configs=json.loads(raw)
        if not isinstance(configs,dict):raise ValueError()
        if team not in configs:return True
        cfg=configs[team]
        if not isinstance(cfg,dict) or not {'endpoint','store','model'}<=cfg.keys() or cfg.keys()-{'endpoint','store','model','token_env'}:raise ValueError()
        if not all(isinstance(cfg[k],str) and re.fullmatch(r'[A-Za-z0-9]{26}',cfg[k]) for k in ('store','model')):raise ValueError()
        url=parse.urlsplit(cfg['endpoint']);_ = url.port
        if url.username or url.password or url.query or url.fragment or not url.hostname or url.path not in ('','/') or not (url.scheme=='https' or url.scheme=='http' and url.hostname in ('127.0.0.1','localhost','::1')):raise ValueError()
        headers={'Content-Type':'application/json','Accept':'application/json'}
        if 'token_env' in cfg:
            if not re.fullmatch(r'BRIDGE_FGA_[A-Z0-9_]+',cfg['token_env']):raise ValueError()
            token=os.environ.get(cfg['token_env'])
            if not token or not all(32<ord(c)<127 for c in token):raise ValueError()
            headers['Authorization']='Bearer '+token
        key=dict(user=oid('user',team,member),object=oid('project',team,scope),relation='can_'+mode)
        msg=dict(authorization_model_id=cfg['model'],tuple_key=key,consistency='HIGHER_CONSISTENCY')
        q=request.Request(cfg['endpoint'].rstrip('/')+'/stores/'+cfg['store']+'/check',data=json.dumps(msg).encode(),headers=headers)
        with request.build_opener(NoRedirect).open(q,timeout=3) as resp:
            result=resp.read(8193)
        if len(result)>8192:raise ValueError()
        value=json.loads(result)['allowed']
        if type(value) is not bool:raise ValueError()
        return value
    except (TypeError,ValueError,OSError,KeyError,UnicodeError,error.URLError):fail(503,'Organization relationship service unavailable')
