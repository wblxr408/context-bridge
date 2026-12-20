"""Rebuildable hierarchy and evidence-bound association signals.

Only filtered projections reach workspace computations. No embeddings or extra
model invocations in either the browser or the foreground feedback read.
"""
from collections import defaultdict
from itertools import combinations
from statistics import median
import sqlite3
import time

from admission import canonical_scope


def thresholds(scores, domains, default):
    """Estimate neighbourhood cohesion with small-domain shrinkage.

    A distant tail or one duplicate must not set the cutoff for a domain.
    Use each document's three closest peers, then a robust domain median.
    """
    cuts = {}
    for key, members in domains.items():
        support = []
        for i in members:
            nearest = sorted((scores[i][j] for j in members if j in scores[i]), reverse=True)[:3]
            if len(nearest) >= 2:
                support.append(median(nearest))
        n = len(support)
        adjustment = 0.
        if n >= 4:
            adjustment = (median(support) - .54) * n / (n + 5) * .65
        cuts[key] = round(float(default + max(-.055, min(.075, adjustment))), 5)
    return cuts


def signals(db, scope, notes):
    """Co-use within a single delivered answer counts once per session.

    Revisions, owner holds and the current workspace are checked at read time.
    A transport receipt alone carries no weight.
    """
    if not scope:
        return {}, set(), {}, {}
    from memory_runtime import scope_key
    from knowledge_feedback import owner_effects
    scope = scope_key(scope)
    latest = {(n["permalink"], n["_admission"]["review_id"]): n for n in notes}
    held, negative, joint = set(), {}, defaultdict(set)
    try:
        effects = owner_effects(db, scope)
        rows = db.execute("""SELECT f.source,f.review,f.session,f.receipt,f.outcome,
                f.proof,f.proof_review,p.version=f.proof_version AS live_proof
            FROM memory_context_outcomes f
            JOIN memory_catalog_notes n ON n.permalink=f.source AND n.version=f.version
            JOIN main.memory_hook_deliveries d ON d.receipt=f.receipt AND d.phase='flushed'
            LEFT JOIN memory_catalog_notes p ON p.permalink=f.proof
            WHERE f.scope=? AND f.at>? AND f.session NOT LIKE 'knowledge-eval-%'
            AND NOT EXISTS(SELECT 1 FROM memory_hook_trials t WHERE t.receipt=f.receipt)
            ORDER BY f.id DESC LIMIT 2048""", (scope,time.time()-90*86400)).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return {}, set(), {}, {}
        raise
    for key, effect in effects.items():
        if key in latest:
            path = latest[key]["path"]
            if effect is None:
                held.add(path)
            elif effect < 0:
                negative[path] = -.085
    adopted = defaultdict(set)
    for r in rows:
        note = latest.get((r["source"],r["review"]))
        if not note:
            continue
        path = note["path"]
        if r["outcome"] == "used":
            adopted[path].add(r["session"])
            joint[r["session"],r["receipt"],canonical_scope(note["scope"])].add(path)
        elif (r["outcome"] == "failed" and r["live_proof"]
              and (r["proof"],r["proof_review"]) in latest):
            negative[path] = -.09
    support = defaultdict(set)
    for (session, _, _), paths in joint.items():
        for pair in combinations(sorted(paths - held - negative.keys()),2):
            support[pair].add(session)
    return ({pair:min(.06,.015*len(sessions)) for pair,sessions in support.items()
             if len(sessions)>=2}, held, negative,
            {path:min(.045,len(sessions)*.012) for path,sessions in adopted.items()
             if len(sessions)>=2 and path not in held and path not in negative})


def adjust(scores, docs, feedback):
    positive, held, negative, _ = feedback
    if not (positive or held or negative):
        return
    for i,row in enumerate(scores):
        a = docs[i]["path"]
        for j in list(row):
            if j <= i:
                continue
            b = docs[j]["path"]
            if a in held or b in held:
                del row[j], scores[j][i]
                continue
            bonus = positive.get(tuple(sorted((a,b))),0) if row[j]>=.37 else 0
            delta = bonus + min(negative.get(a,0),negative.get(b,0))
            scores[j][i] = row[j] = max(0.,min(1.,row[j]+delta))

def join_domains(scores, domains, owner):
    """Merge neighbouring cores with reciprocal coverage, never a lone bridge.

    Each core gets votes from distinct members on both sides. Singletons can
    enter an existing domain only with two independent neighbours.
    """
    from math import ceil
    links = defaultdict(list)
    for i, row in enumerate(scores):
        for j, value in row.items():
            a,b=owner[i],owner[j]
            if a<b and value>=.30:
                links[a,b].append((i,j,value))
    edges=[]
    for (a,b),pairs in links.items():
        if len(pairs)<2:
            continue
        weight=sum(p[2] for p in pairs)/len(pairs)
        edges.append((-weight,-len(pairs),a,b))
    for _,_,a,b in sorted(edges):
        a,b=owner[a],owner[b]
        if a==b or len(domains[a])+len(domains[b])>80:
            continue
        left,right=domains[a],domains[b]
        other=set(right)
        hits=[(u,v) for u in left for v,w in scores[u].items() if v in other and w>=.30]
        if (len({u for u,v in hits})<ceil(len(left)*.45)
                or len({v for u,v in hits})<ceil(len(right)*.45)
                or len(hits)<max(2,ceil(.36*len(left)*len(right)))):
            continue
        for i in right:
            owner[i]=a
        left.extend(domains.pop(b))
    return domains,owner


def split_level(scores, members, cut):
    """Prefer a supported gap over manufacturing one leaf per article."""
    values=sorted(scores[i].get(j,0.) for i,j in combinations(members,2))
    if len(values)<3:
        return cut
    gaps=[(b-a,(a+b)/2) for a,b in zip(values,values[1:]) if b>=cut+.04 and a<.82]
    gap,mid=max(gaps,default=(0,cut))
    if gap>.065:
        return max(cut,mid)
    return cut+min(.055,max(0,median(values)-cut)*.35) if len(members)>5 else cut

def related_topics(db,scope,notes,topics):
    """Apply only to semantic expansion, never to a literal or Boolean hit."""
    positive, held, negative, _ = signals(db,scope,notes)
    if not (positive or held or negative):
        return topics
    blocked=held | negative.keys()
    filtered={k:set(v) for k,v in topics.items() if k not in blocked}
    if positive:
        # Same project, semantically close, co-used by independent sessions.
        # Reuse the live representative, never bridge unrelated neighbours.
        from array import array
        paths=set(filtered)
        vectors={}
        for pair,bonus in positive.items():
            if not paths.issuperset(pair):
                continue
            for p in pair:
                if p not in vectors:
                    vectors[p]=[(array("f",v),token) for v,token in db.execute(
                        "SELECT vector,token FROM memory_topic_points WHERE path=?",(p,))]
            a,b=pair
            if filtered[a].intersection(filtered[b]):
                continue
            near=max(((sum(x*y for x,y in zip(u,v)),k) for u,k in vectors[a]
                      for v,_ in vectors[b]),default=(0,None))
            if near[0]+bonus>=.59:
                link="pair:"+near[1]+":"+vectors[b][0][1]
                filtered[a].add(link)
                filtered[b].add(link)
    return filtered
