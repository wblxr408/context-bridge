"""Owner navigation across documents. These labels are never used as retrieval grants."""
from collections import Counter, defaultdict
from math import log, sqrt

# Tuned on the owner's document-level sample. These values only affect browsing.
CUT=.46


def _kind(n):
    meta=n["meta"]
    decision=n["_admission"]["decision"]
    if decision=="history":
        return "archived"
    if decision in ("example","task_record","rejected") or any(meta.get(k) is True for k in
            ("is_example","synthetic","test_fixture","acceptance_fixture")):
        return "excluded"
    if meta.get("type") in {
            "codex_session","coding_session","checkpoint","session_checkpoint","checkpoint_history",
            "session","handoff","progress","worklog","task","task_record","todo"}:
        return "archived"
    return "documents"


def _words(notes):
    """Reduce the impact of boilerplate and repeated project names."""
    from memory_runtime import tokens
    counts=[]
    df=Counter()
    for note in notes:
        # The caller already supplied either the complete owner document or
        # the current, governed projection. Never cross between those views.
        terms=Counter(tokens(note["content"][:1800]))
        terms.update(tokens(note["title"])*3)
        counts.append(terms)
        df.update(terms.keys())
    weighted=[]
    for terms in counts:
        scores={t:(1+log(n))*log(1+len(notes)/df[t]) for t,n in terms.items()
                if len(t)>1 and df[t]>1 and df[t]<=max(4,len(notes)*.22)}
        norm=sqrt(sum(x*x for x in scores.values())) or 1.
        weighted.append({t:x/norm for t,x in scores.items()})
    return weighted


def _combine(samples):
    import numpy as np
    vec=.6*samples[0]+.4*np.mean(samples,axis=0)
    return vec/(np.linalg.norm(vec) or 1)


def document_vector(originals):
    """Single rebuildable whole-document vector, never a retrieval candidate."""
    import numpy as np
    return _combine([np.frombuffer(raw,dtype=np.float32) for raw in originals]).astype(np.float32).tobytes()


def _similarities(notes, vectors):
    """Bound memory by retaining a local neighbourhood for each document."""
    import numpy as np
    words=_words(notes)
    rows=[]
    for note in notes:
        samples=vectors[note["path"]]
        rows.append(_combine(samples) if len(samples)>1 else samples[0])
    matrix=np.stack(rows)
    scores=[{} for _ in notes]
    density=np.zeros(len(notes),dtype=float)
    for start in range(0,len(rows),64):
        block=np.einsum("ij,kj->ik",matrix[start:start+64],matrix)
        for i,row in enumerate(block,start):
            row[i]=-1
            if len(rows)>12:
                density[i]=np.partition(row,-12)[-12:].mean()
            size=min(40,len(rows))
            for j in np.argpartition(-row,size-1)[:size]:
                j=int(j)
                if row[j]<.32 or j in scores[i]:
                    continue
                a,b=words[i],words[j]
                if len(a)>len(b):
                    a,b=b,a
                lex=sum(v*b.get(k,0.) for k,v in a.items())
                value=.72*float(row[j])+.28*sqrt(lex)
                scores[i][j]=scores[j][i]=value
    # A common template can lift every pair in one project. Subtract the
    # excess neighbourhood affinity, capped so near-identical notes still meet.
    for i,row in enumerate(scores):
        for j in row:
            row[j]-=min(.22,max(0.,(density[i]+density[j])/2-.61))
    return scores


def _clusters(scores,cut,*,indices=None,cap=32,floor=.26):
    """Average-link merging with a minimum pair similarity to avoid long chains."""
    indices=set(range(len(scores)) if indices is None else indices)
    edges=sorted((-v,i,j) for i in indices for j,v in scores[i].items() if j>i and j in indices and v>=cut)
    owner={i:i for i in indices}
    groups={i:[i] for i in owner}
    for _,i,j in edges:
        a,b=owner[i],owner[j]
        if a==b:
            continue
        x,y=groups[a],groups[b]
        if len(x)+len(y)>cap:
            continue
        pairs=[scores[u].get(v,0.) for u in x for v in y]
        if min(pairs)<floor or sum(pairs)<cut*len(pairs):
            continue
        for v in y:
            owner[v]=a
        x.extend(groups.pop(b))
    return groups,owner


def _overlaps(groups,owner,scores,cut,cuts,domain_of):
    """Add a secondary topic only on independent close support."""
    assigned=defaultdict(list)
    for i,row in enumerate(scores):
        candidates=defaultdict(list)
        for j,score in row.items():
            if score>=cuts[domain_of[j]]:
                candidates[owner[j]].append(score)
        ranked=[]
        for key,hits in candidates.items():
            if key==owner[i] or len(groups[key])<2 or len(hits)<2:
                continue
            support=sum(sorted(hits,reverse=True)[:2])/2
            if support>=max(cuts[domain_of[key]]+.04,max(row.values())-.08):
                ranked.append((support,key))
        for position,(_,key) in enumerate(sorted(ranked,reverse=True)[:2]):
            if not position and len(groups[owner[i]])==1:
                groups[key].append(i)
                continue
            assigned[key].append(i)
    return assigned


def _summary(notes,allowed,vectors,labels,limit):
    """Counts reflect the drilldown. Group membership still uses the complete scope."""
    counts=Counter()
    timeline=defaultdict(list)
    singles=[]
    for note in notes:
        kind=_kind(note)
        counts[kind]+=1
        path=note["path"]
        if kind=="archived":
            source=note.get("time_provenance") or {}
            month=(note["date"][:7] if source.get("state") in
                   {"date_only","provided","ambiguous_timezone"} else "") or "undated"
            timeline[month].append(note["permalink"])
        elif kind=="documents":
            if path not in allowed:
                counts["projected_events"]+=1
            elif path not in vectors:
                counts["pending"]+=1
            elif not labels.get(path):
                singles.append(note["permalink"])
            elif len(labels[path])>1:
                counts["multi_topic"]+=1
    result={key:counts[key] for key in ("documents","archived","excluded","multi_topic",
                                         "pending","projected_events")}
    result.update(isolated_count=len(singles),isolated=sorted(singles)[:limit])
    result["timeline"]=[{"month":month,"count":len(entries),"sources":sorted(entries)[:limit]}
                        for month,entries in sorted(timeline.items())]
    return result


def navigate(db,notes,*,limit,topic=None,source=None,cut=CUT,history=True,fine=None,feedback=None,offset=0):
    """Group only the provided snapshot. Directory-wide navigation is local and explicit."""
    from knowledge_index import _safe
    allowed={n["path"]:n for n in notes if _kind(n)=="documents" and
             (history or not n["meta"].get("memory_event"))}
    vectors=defaultdict(list)
    labels=defaultdict(set)
    ids={}
    if allowed:
        import numpy as np
        query=("""SELECT d.path,d.version,d.vector FROM memory_document_topics d
                  JOIN memory_catalog_notes n ON n.path=d.path AND n.version=d.version"""
               if history else "SELECT path,token,vector FROM memory_topic_points ORDER BY path,offset")
        for path,token,raw in db.execute(query):
            if path in allowed:
                vectors[path].append(np.frombuffer(raw,dtype=np.float32))
                ids.setdefault(path,"group:"+token)
    docs=[allowed[path] for path in sorted(vectors)]
    from knowledge_evolution import adjust, thresholds, join_domains, split_level
    # Keep document topic IDs separate from branch selectors. A branch path
    # is a filter over this snapshot, never a grant to open a source.
    selectors=defaultdict(set)
    branches=[]
    feedback=feedback or ({},set(),{},{})
    if docs:
        scores=_similarities(docs,vectors)
        adjust(scores,docs,feedback)
        domains,domain_of=_clusters(scores,cut-.115,cap=112,floor=.18)
        join_domains(scores,domains,domain_of)
        cuts=thresholds(scores,domains,cut)
        groups={}
        owner=list(range(len(docs)))
        for key,indices in domains.items():
            pieces,_=_clusters(scores,cuts[key],indices=indices)
            groups.update(pieces)
            for root,group in pieces.items():
                for i in group:
                    owner[i]=root
        additions=_overlaps(groups,owner,scores,cut,cuts,domain_of)
        domain_members=defaultdict(set)
        def leader(indices):
            def priority(i):
                cohesion=sum(scores[i].get(j,0.) for j in indices)/max(1,len(indices)-1)
                return (-cohesion-feedback[3].get(docs[i]["path"],0.),i)
            return docs[min(indices,key=priority)]
        def branch(kind, token, parent, members, primary, threshold, representative):
            paths={docs[i]["path"] for i in members}
            for path in paths:
                selectors[path].add(token)
            branches.append((kind,token,parent,paths,primary,threshold,representative))

        # A coarse neighbour is not automatically a child. Build the visible
        # tree bottom-up so it excludes outliers and emptied singleton cores.
        primary_members=defaultdict(set)
        for key,primary in groups.items():
            if len(primary)>=2:
                primary_members[domain_of[key]].update(primary)
        centers={key:leader(indices) for key,indices in primary_members.items()}
        for key,primary in groups.items():
            if len(primary)<2:
                continue
            domain=domain_of[key]
            root="domain:"+ids[centers[domain]["path"]]
            representative=leader(primary)
            token=ids[representative["path"]]
            members=list(dict.fromkeys(primary+additions[key]))
            domain_members[domain].update(members)
            for idx in members:
                labels[docs[idx]["path"]].add(token)
            branch("groups",token,root,members,len(primary),cuts[domain],representative)
            level=split_level(scores,members,cuts[domain])
            children,_=_clusters(scores,level,indices=members,cap=12,floor=.26)
            for subset in children.values():
                center=leader(subset)
                child="sub:"+token+":"+ids[center["path"]]
                branch("subtopics",child,token,subset,len(subset),level,center)
        for key,center in centers.items():
            branch("domains","domain:"+ids[center["path"]],None,domain_members[key],
                   len(primary_members[key]),cuts[key],center)
    fine=fine or {}
    visible=[n for n in notes if (not source or n["permalink"]==source) and
             (not topic or topic in selectors.get(n["path"],()) or topic in fine.get(n["path"],()))]
    result=_summary(visible,allowed,vectors,labels,limit)
    paths={n["path"] for n in visible}
    levels=defaultdict(list)
    parents={token:parent for kind,token,parent,*_ in branches}
    ancestors=set()
    cursor=topic
    while cursor in parents:
        ancestors.add(cursor)
        cursor=parents[cursor]
    for kind,token,parent,members,primary,threshold,representative in branches:
        title=representative["title"]
        if not members.intersection(paths):
            continue
        if ancestors and token not in ancestors and parent!=topic and parents.get(parent)!=topic:
            continue
        levels[kind].append({"id":token,"parent":parent,"representative":representative["permalink"],"title":title if _safe(title) else None,
                             "threshold":round(float(threshold),5),"primary":primary,"count":len(members),
                             "sources":sorted(allowed[p]["permalink"] for p in members)[:limit]})
    for kind in ("domains","groups","subtopics"):
        rows=levels[kind]
        result[kind[:-1]+"_count"]=len(rows)
        result[kind]=sorted(rows,key=lambda g:(-g["primary"],g["title"] or "",g["id"]))[offset:offset+limit]
    result["feedback"]={"strengthened_pairs":len(feedback[0]),"held":len(feedback[1]),
                        "discounted":len(feedback[2]),"adopted":len(feedback[3])}
    return result,selectors
