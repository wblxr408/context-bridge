"""Transport-independent, read-only Graphiti result adapter. Never mutates an upstream graph."""
from datetime import datetime,timezone
from uuid import UUID

SCHEMA="""
CREATE TABLE IF NOT EXISTS kn_graph_groups(team TEXT, scope TEXT, group_id TEXT,
 PRIMARY KEY(team,scope),UNIQUE(team,group_id));
CREATE TABLE IF NOT EXISTS kn_episodes(team TEXT, scope TEXT, episode TEXT, source TEXT,
 valid_at TEXT NOT NULL,upstream_created_at TEXT NOT NULL,binder TEXT NOT NULL,
 PRIMARY KEY(team,scope,episode),UNIQUE(team,episode),
 FOREIGN KEY(team,scope,source) REFERENCES kn_sources(team,scope,source_id));
CREATE TABLE IF NOT EXISTS kn_graph_observations(team TEXT,scope TEXT,edge TEXT,episode TEXT,source TEXT,
 topic TEXT,valid_at TEXT,created_at TEXT,invalid_at TEXT,expired_at TEXT,member TEXT,recorded_at TEXT,
 PRIMARY KEY(team,scope,edge,episode,topic),FOREIGN KEY(team,scope,episode) REFERENCES kn_episodes);
"""
def uid(v):
    from org_knowledge import fail
    if not isinstance(v,str):fail(400,'Expected a Graphiti UUID')
    try:return str(UUID(v))
    except (ValueError,TypeError):fail(400,'Expected a Graphiti UUID')
def stamp(v):
    from org_knowledge import fail
    if not isinstance(v,str) or len(v)>64:fail(400,'Graphiti timestamps need an explicit timezone')
    try:d=datetime.fromisoformat(v.replace('Z','+00:00'))
    except ValueError:fail(400,'Invalid Graphiti timestamp')
    if d.tzinfo is None:fail(400,'Graphiti timestamps need an explicit timezone')
    return d.astimezone(timezone.utc).isoformat()
def backed(db,t,s,conflict):
    # Distinct original sources and distinct graph edges are both required.
    rows=db.execute("""SELECT DISTINCT a.edge,b.edge FROM kn_graph_observations a JOIN kn_graph_observations b
        ON a.team=b.team AND a.scope=b.scope AND a.topic=b.topic AND a.edge!=b.edge
        WHERE a.team=? AND a.scope=? AND a.topic=? AND a.source=? AND b.source=?""",
        (t,s,conflict['topic'],conflict['first_source'],conflict['second_source']))
    return sorted({x for pair in rows for x in pair})
def bind(db,t,m,role,p):
    from org_knowledge import shape,text,fail,source_at,scope_access,audit,enc
    shape(p,'scope source episode');s=text(p['scope']);scope_access(db,t,m,s,'review')
    if role!='reviewer':fail(403,'A project reviewer must bind an episode to a registered original')
    src=source_at(db,t,m,s,p['source']);e=p['episode']
    if not isinstance(e,dict) or not {'uuid','group_id','content','valid_at','created_at'}<=e.keys():fail(400,'Supply an EpisodicNode with content and creation/fact times')
    episode=uid(e['uuid']);group=text(e['group_id']);valid=stamp(e['valid_at']);created=stamp(e['created_at'])
    if src['body']!=e['content'] or src['fact_at']!=valid:fail(409,'Episode text or fact time differs from the approved original')
    old=db.execute('SELECT 1 FROM kn_graph_groups WHERE team=? AND ((scope=? AND group_id!=?) OR (group_id=? AND scope!=?))',(t,s,group,group,s)).fetchone()
    if old:fail(409,'Graph partition does not match the project binding')
    prev=db.execute('SELECT * FROM kn_episodes WHERE team=? AND episode=?',(t,episode)).fetchone()
    if prev and (prev['scope']!=s or prev['source']!=src['source_id'] or prev['upstream_created_at']!=created or prev['valid_at']!=valid):fail(409,'The episode binding is unavailable')
    db.execute('INSERT OR IGNORE INTO kn_graph_groups VALUES(?,?,?)',(t,s,group))
    if not prev:
        db.execute('INSERT INTO kn_episodes VALUES(?,?,?,?,?,?,?)',(t,s,episode,src['source_id'],valid,created,m))
        event=audit(db,t,m,'knowledge_graphiti_bind',detail=enc({'scope':s,'episode':episode}))
        db.execute('INSERT INTO org_event_scopes VALUES(?,?)',(event,s))
    return {'episode':episode,'source':src['source_id'],'group_id':group,'new':not prev}
def consume(db,t,m,p):
    from org_knowledge import shape,text,fail,scope_access,source_at,seq,enc,audit,now
    shape(p,'scope response citations');s=text(p['scope']);scope_access(db,t,m,s,'write')
    response=p['response'];shape(response,'facts');fs=seq(response['facts'],0,48)
    group=db.execute('SELECT group_id FROM kn_graph_groups WHERE team=? AND scope=?',(t,s)).fetchone()
    if not group:fail(409,'Bind an approved original from this graph partition first')
    citations={}
    for c in seq(p['citations'],0,96):
        shape(c,'edge episode quote');key=(uid(c['edge']),uid(c['episode']))
        if key in citations:fail(400,'Duplicate graph citation')
        citations[key]=text(c['quote'],2000)
    touched=set();new=0;processed=set()
    for edge in fs:
        if not isinstance(edge,dict) or not {'uuid','fact','episodes','valid_at','created_at','source_node_uuid','target_node_uuid'}<=edge.keys():fail(400,'Expected upstream FactResult fields')
        eid=uid(edge['uuid']);uid(edge['source_node_uuid']);uid(edge['target_node_uuid']);text(edge['fact'],8000)
        if 'group_id' in edge and edge['group_id']!=group[0]:fail(403,'Edge is outside the bound partition')
        valid,created=stamp(edge['valid_at']),stamp(edge['created_at'])
        invalid=stamp(edge['invalid_at']) if edge.get('invalid_at') is not None else None
        expired=stamp(edge['expired_at']) if edge.get('expired_at') is not None else None
        if (invalid and invalid<valid) or (expired and expired<created):fail(400,'Reversed Graphiti time interval')
        episode_ids=[uid(k) for k in seq(edge['episodes'],1,32)]
        if len(set(episode_ids))!=len(episode_ids) or eid in processed:fail(400,'Duplicate edge or episode')
        processed.add(eid);n_cites=0
        for episode in episode_ids:
            bound=db.execute('SELECT * FROM kn_episodes WHERE team=? AND scope=? AND episode=?',(t,s,episode)).fetchone()
            if not bound:fail(403,'A cited episode is not bound within the allowed project')
            src=source_at(db,t,m,s,bound['source']);key=(eid,episode)
            if key not in citations:continue
            quote=citations.pop(key)
            if bound['valid_at']!=valid:fail(409,'Edge validity start is not corroborated by the bound original')
            claim=db.execute('SELECT topic FROM kn_claims WHERE team=? AND scope=? AND source_id=? AND quote=?',(t,s,src['source_id'],quote)).fetchone()
            if not claim:fail(400,'Cite a complete supported original statement, not the edge paraphrase')
            topic=claim['topic'];n_cites+=1;touched.add((topic,src['source_id']))
            prior=db.execute('SELECT source,valid_at,created_at,invalid_at,expired_at FROM kn_graph_observations WHERE team=? AND scope=? AND edge=? AND episode=? AND topic=?',(t,s,eid,episode,topic)).fetchone()
            if prior and tuple(prior)!=(src['source_id'],valid,created,invalid,expired):fail(409,'A different snapshot is already registered for this edge observation')
            new+=db.execute('INSERT OR IGNORE INTO kn_graph_observations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(t,s,eid,episode,src['source_id'],topic,valid,created,invalid,expired,m,now())).rowcount
        if not n_cites:fail(400,'Each edge needs at least one independently verified original citation')
    if citations:fail(400,'A citation does not match its upstream edge and episode')
    ids=set()
    for topic,src in touched:
        for f in db.execute('SELECT * FROM kn_conflicts WHERE team=? AND scope=? AND topic=? AND (first_source=? OR second_source=?)',(t,s,topic,src,src)):
            if backed(db,t,s,f):ids.add(f['id'])
    if new:
        ev=audit(db,t,m,'knowledge_graphiti_read',detail=enc({'scope':s,'new_observations':new,'candidate_ids':sorted(ids)}))
        db.execute('INSERT INTO org_event_scopes VALUES(?,?)',(ev,s))
    return {'new_observations':new,'candidate_ids':sorted(ids),'group_id':group[0]}
