"""Local, operator-run crossover study. No accounts, model calls or network access."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

METHODS=('shared','bridge')
LABELS=('direct','indirect','unaffected','unknown')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def strings(values, *, size=None):
    require(isinstance(values,list) and len(values)<=200 and all(isinstance(x,str) and 0<len(x.strip())<=512 and x==x.strip() for x in values),
            'Expected a short list of nonempty IDs')
    require(len(set(values))==len(values) and (size is None or len(values)==size),'IDs must have the requested count and be distinct')
    return values


def fields(obj, names):
    require(isinstance(obj,dict) and set(obj)==set(names),f'Expected fields: {", ".join(names)}')


def note(value):
    require(isinstance(value,str) and 0<len(value.strip())<=4000,'Provide a nonempty description or evidence reference')
    return value


def validated_plan(p):
    fields(p,('kind','participants','cases'))
    require(p['kind'] in ('rehearsal','human'),'kind must be rehearsal or human')
    strings(p['participants'],size=2)
    require(isinstance(p['cases'],list) and len(p['cases'])==2,'Supply exactly two cases')
    for c in p['cases']:
        fields(c,('id','brief','results','materials'))
        note(c['brief']); strings(c['results'])
        require(bool(c['results']),'A case must identify its possible results')
        fields(c['materials'],METHODS)
        for m in METHODS: note(c['materials'][m])
    strings([c['id'] for c in p['cases']],size=2)
    return p


def validated_gold(plan,g):
    fields(g,('reviewers','cases')); strings(g['reviewers'],size=2)
    fields(g['cases'],[c['id'] for c in plan['cases']])
    for c in plan['cases']:
        v=g['cases'][c['id']]
        fields(v,(*LABELS,'basis'));note(v['basis'])
        partition=[item for label in LABELS for item in strings(v[label])]
        require(len(partition)==len(set(partition)) and set(partition)==set(c['results']),
                'Gold labels must partition all possible results exactly once')
    return g


def iso(ns):
    return datetime.fromtimestamp(ns/1e9,tz=timezone.utc).isoformat()


def score(plan,gold,rows):
    trials=[]; by={}
    for row in rows:
        p=json.loads(row['answer']); found=set(p['found'])
        g=gold['cases'][row['cid']]
        direct,indirect,unaffected,unknown=(set(g[k]) for k in LABELS)
        truth=direct|indirect
        missed=truth-found; extra=found&unaffected
        t={'participant':row['participant'],'case':row['cid'],'method':row['method'],'round':row['round'],
           'seconds':round((row['ended']-row['started'])/1e9,3),
           'started':iso(row['started']),'ended':iso(row['ended']),'record':p['record'],
           'tp':len(found&truth),'fp':len(extra),'fn':len(missed),'unknown_selected':len(found&unknown),
           'direct_found':len(found&direct),'direct_total':len(direct),'indirect_found':len(found&indirect),
           'indirect_total':len(indirect),'missed':sorted(missed),'false_alarms':sorted(extra),
           'unjudged':sorted(found&unknown),'gold_basis':g['basis']}
        trials.append(t)
    for m in METHODS:
        group=[t for t in trials if t['method']==m]
        sums={k:sum(t[k] for t in group) for k in ('tp','fp','fn','direct_found','direct_total','indirect_found','indirect_total','unknown_selected')}
        tp,fp,fn=(sums[k] for k in ('tp','fp','fn'))
        by[m]={**sums,'precision':tp/(tp+fp) if tp+fp else None,'recall':tp/(tp+fn) if tp+fn else None,
               'seconds_by_participant':{t['participant']:t['seconds'] for t in group}}
    return {'kind':plan['kind'],'reviewers':gold['reviewers'],
            'reviewer_participant_overlap':sorted(set(plan['participants'])&set(gold['reviewers'])),
            'trials':trials,'by_method':by}


def execute(path,action,participant,data):
    if action=='init':
        plan=validated_plan(data)
        path.parent.mkdir(parents=True,exist_ok=True)
        try:
            fd=os.open(path,os.O_EXCL|os.O_CREAT|os.O_WRONLY,0o600)
        except FileExistsError:
            raise ValueError('Use a new study file; existing studies cannot be overwritten') from None
        os.close(fd)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE study(plan TEXT NOT NULL,gold TEXT)')
            db.execute('CREATE TABLE trials(participant TEXT,round INTEGER,cid TEXT,method TEXT,started INTEGER,ended INTEGER,answer TEXT,PRIMARY KEY(participant,round))')
            db.execute('INSERT INTO study VALUES(?,NULL)',(json.dumps(plan),))
            for pos,who in enumerate(plan['participants']):
                for n,c in enumerate(plan['cases']):
                    db.execute('INSERT INTO trials VALUES(?,?,?,?,NULL,NULL,NULL)',(who,n+1,c['id'],METHODS[(pos+n)%2]))
        return {'kind':plan['kind'],'slots':4,'state':'awaiting_reference_labels'}
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=rw',uri=True,timeout=10)) as db, db:
        db.row_factory=sqlite3.Row
        db.execute('BEGIN' if action=='score' else 'BEGIN IMMEDIATE')
        row=db.execute('SELECT plan,gold FROM study').fetchone()
        plan=json.loads(row['plan'])
        gold=json.loads(row['gold']) if row['gold'] is not None else None
        if action=='seal':
            require(gold is None,'Reference labels are already sealed')
            validated_gold(plan,data)
            db.execute('UPDATE study SET gold=?',(json.dumps(data),))
            return {'state':'reference_labels_sealed'}
        if action=='score':
            fields(data,())
            rows=db.execute('SELECT * FROM trials ORDER BY participant,round').fetchall()
            require(all(r['answer'] is not None for r in rows),'Four completed submissions are required before scoring')
            return score(plan,gold,rows)
        require(gold is not None,'Seal the reference labels before starting')
        require(participant in plan['participants'],'Unknown participant')
        slot=db.execute('SELECT * FROM trials WHERE participant=? AND ended IS NULL ORDER BY round LIMIT 1',(participant,)).fetchone()
        require(slot is not None,'All rounds for this participant are already submitted')
        c=next(c for c in plan['cases'] if c['id']==slot['cid'])
        now=time.time_ns()
        if action=='start':
            fields(data,())
            start=slot['started'] or now
            db.execute('UPDATE trials SET started=? WHERE participant=? AND round=?',(start,participant,slot['round']))
            return {'kind':plan['kind'],'case':c['id'],'method':slot['method'],'round':slot['round'],'started':iso(start),
                    'brief':c['brief'],'results':c['results'],'material':c['materials'][slot['method']]}
        fields(data,('case','method','found','record'))
        require(slot['started'] is not None and slot['started']<=now,'Start this round before submitting; check the host clock')
        require(data['case']==c['id'] and data['method']==slot['method'],'Submission does not match this round')
        require(set(strings(data['found']))<=set(c['results']),'Submission contains an unknown result ID')
        note(data['record'])
        db.execute('UPDATE trials SET ended=?,answer=? WHERE participant=? AND round=?',(now,json.dumps(data),participant,slot['round']))
        return {'state':'submitted','case':c['id'],'method':slot['method'],'seconds':round((now-slot['started'])/1e9,3)}


def cli(argv):
    ap=argparse.ArgumentParser(description='Coordinate two local members across two cases and two methods.')
    ap.add_argument('--db',required=True,type=Path)
    cmd=ap.add_subparsers(dest='action',required=True)
    for name in ('init','seal','start','finish','score'):
        sub=cmd.add_parser(name)
        if name in ('start','finish'):
            sub.add_argument('participant')
        if name in ('init','seal','finish'):
            sub.add_argument('--input',type=Path,help='UTF-8 JSON; default is stdin')
    args=ap.parse_args(argv)
    try:
        data={}
        if args.action in ('init','seal','finish'):
            if args.input:
                with args.input.open('rb') as f: raw=f.read(1_048_577)
            else:
                raw=sys.stdin.buffer.read(1_048_577)
            require(len(raw)<=1_048_576,'Input exceeds 1 MiB')
            data=json.loads(raw.decode('utf-8-sig'))
        out=execute(args.db,args.action,getattr(args,'participant',None),data)
        print(json.dumps(out,ensure_ascii=True,indent=2))
        return 0
    except (ValueError,OSError,sqlite3.Error,RecursionError) as exc:
        print(json.dumps({'error':str(exc)},ensure_ascii=True),file=sys.stderr)
        return 1
