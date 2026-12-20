"""Owner navigation over existing scoped projections. History is opt-in, never a delivery grant."""
from collections import Counter
import argparse
import json
from pathlib import Path

from admission import current_content
from capture_sanitizer import sanitize_capture, CaptureError
from knowledge_facts import triple,clause,observations
from knowledge_topics import memberships
from knowledge_transfer import discoveries, reuse
from knowledge_units import units, identity, qualifications


def _safe(text):
    try:
        return sanitize_capture(text,"memory").value==text
    except CaptureError:
        return False


def _facts(memory,notes,labels,limit):
    facts={}
    paths={n["path"]:n for n in notes if _safe(n["content"])}
    for note,start,body,kind,_ in units(memory,notes):
        key=identity(note,kind,body)
        evidence={"source":note["permalink"],"offset":start,"size":len(body),
                  "review":note["_admission"]["review_id"]}
        eligible=note["path"] in paths and not note["meta"].get("memory_event")
        detail=clause(body) if eligible else None
        if detail and detail.qualifier_start is not None:
            tail=detail.qualifier_start
            evidence["qualifier_span"]=[start+tail,len(body)-tail]
        if key in facts:
            facts[key]["evidence"].append(evidence)
            facts[key]["topics"]=sorted(set(facts[key]["topics"]).union(labels.get((note["path"],start),())))
            continue
        when=qualifications(note)
        entry={"kind":kind,"scope":note["scope"],"evidence":[evidence],
               "topics":labels.get((note["path"],start),[])}
        if when and _safe(when):
            entry["when"]=when
        # Never interpret raw event offsets as part of a narrower current observation.
        if eligible and _safe(when):
            from knowledge_facts import rule
            structured=rule(body,note=note)
            if structured:entry["rule"]=structured
            row=memory.db.execute("""SELECT predicate,actor,actor_size,target,target_size
                FROM memory_unit_frames WHERE path=? AND start=?""",(note["path"],start)).fetchone()
            if detail and (detail.reported or detail.qualifier_start is not None):
                who,verb,what,reported,_=detail
                entry.update(subject=who,predicate=verb,object=what,requires_readback=True)
                if reported:
                    entry["authority"]="reported"
            elif row:
                who,verb,what=triple(body,tuple(row))
                entry.update(subject=who,predicate=verb,object=what)
            elif detail:
                entry.update(subject=detail.subject,predicate=detail.predicate,object=detail.target,
                             requires_readback=True)
        facts[key]=entry
    ranked=sorted(facts.values(),key=lambda f:(-len(f["evidence"]),"predicate" not in f,
                                               f["evidence"][0]["source"]))
    return {"facts":ranked[:limit],"fact_count":len(facts),
            "consolidated":sum(len(f["evidence"])-1 for f in ranked)}


def _coverage(memory,scope,notes,history):
    from admission import canonical_scope
    current=memory._selected(scope,None,None,False,None) if history else notes
    allowed={n["path"] for n in current}
    accepted=[n for n in notes if n["path"] in allowed]
    inherited=sum(canonical_scope(n["scope"])=="global" for n in accepted)
    report={"global":inherited,"project":len(accepted)-inherited,"current":len(accepted)}
    if history:
        excluded=Counter()
        checks=Counter()
        for n in notes:
            if n["path"] in allowed:
                continue
            review=n["_admission"]
            state=n["governance"]["state"]
            if state=="current":
                state="superseded_or_duplicate"
            if review["decision"]=="reference":
                proof=review.get("evidence")
                reasons=proof.get("checks") if isinstance(proof,dict) else None
                checks[reasons[-1] if reasons else "reference_only"]+=1
            excluded[state]+=1
        report.update(excluded=dict(excluded),reference_reasons=dict(checks))
    return report


def _leaves(memory,notes,history,limit,offset):
    """History exposes coordinates only. Current facts retain their complete unit."""
    rows=[]
    if history:
        for note in notes:
            body=note["content"]
            items=observations(body) or [(0,len(body),"passage")]
            for start,size,kind in items:
                rows.append(dict(source=note["permalink"],review=note["_admission"]["review_id"],
                                 offset=start,size=size,kind=kind,requires_readback=True))
    else:
        for note,start,body,kind,_ in units(memory,notes):
            rows.append(dict(source=note["permalink"],review=note["_admission"]["review_id"],
                             offset=start,size=len(body),kind=kind,requires_readback=True))
    rows.sort(key=lambda r:(r["source"],r["offset"]))
    return dict(leaf_count=len(rows),leaves=rows[offset:offset+limit],
                next_offset=offset+limit if offset+limit<len(rows) else None)


def browse(memory,scope,*,history=False,limit=20,source=None,topic=None,library=False,offset=0):
    if offset<0:raise ValueError('Invalid offset')
    from knowledge_navigation import navigate
    if not 1<=limit<=200:
        raise ValueError("Select 1 to 200 results")
    if library and scope is not None:
        raise ValueError("Select the local library or one workspace")
    if library:
        history=True
    with memory.lock,memory._catalog_read(),memory.catalog.transaction(deferred=True):
        memory.catalog._index_pending()
        notes=memory.notes() if library else memory._selected(scope,None,None,history,None)
        labels=memberships(memory.db,notes,history=history)
        names={n["path"]:n["title"] for n in notes}
        leaders={t:p for t,p in memory.db.execute("SELECT token,path FROM memory_topic_points")
                 if p in names}
        by_path={}
        for (path,_),tokens in labels.items():
            by_path.setdefault(path,set()).update(tokens)
        from knowledge_evolution import signals
        feedback=None if history else signals(memory.db,scope,notes)
        navigation,group_ids=navigate(memory.db,notes,limit=limit,source=source,topic=topic,
                                      history=history,fine=by_path,feedback=feedback,offset=offset)
        visible=[n for n in notes if (not source or n["permalink"]==source)
                 and (not topic or topic in by_path.get(n["path"],()) or topic in group_ids.get(n["path"],()))]
        groups={}
        for note in visible:
            for token in sorted(by_path.get(note["path"],())):
                label=names[leaders[token]]
                group=groups.setdefault(token,{"id":token,"title":label if _safe(label) else None,
                                              "scope":note["scope"],"sources":[]})
                group["sources"].append(note["permalink"])
        topics=sorted(groups.values(),key=lambda g:(-len(g["sources"]),g["title"] or "",g["id"]))
        for group in topics:
            group["count"]=len(group["sources"])
            group["sources"]=sorted(group["sources"])[:limit]
        coverage=Counter(len(by_path.get(n["path"],())) for n in visible)
        by_kind=Counter()
        outline=[]
        for n in visible:
            row=memory.db.execute("SELECT items FROM memory_observation_index WHERE path=?",(n["path"],)).fetchone()
            if row and (history or not n["meta"].get("memory_event")):
                original=history and current_content(n)!=n["content"]
                items=observations(n["content"]) if original else json.loads(row[0])
                by_kind.update(item[2] for item in items)
                if source:
                    for start,size,kind in items[:limit-len(outline)]:
                        outline.append({"source":n["permalink"],"offset":start,"size":size,
                                        "kind":kind,"requires_readback":True,
                                        "topics":sorted(group_ids.get(n["path"],())) if original else
                                                 labels.get((n["path"],start),[])})
        result={"view":"library" if library else "history" if history else "current","scope":scope,
                "navigation":navigation,
                "by_kind":dict(by_kind),"observations":sum(by_kind.values()),
                "sources":len(visible),"unassigned":coverage[0],"multi_topic":len(visible)-coverage[0]-coverage[1],
                "topic_count":len(groups),"topics":topics[:limit],
                "without_topic":[n["permalink"] for n in visible if n["path"] not in by_path][:limit]}
        if library:
            # The local library groups whole documents. Fine anchors remain
            # available to scoped retrieval and the source-level outline.
            result.pop("topics")
            result.update(fine_topic_count=len(groups),topic_count=navigation["group_count"],
                          multi_topic=navigation["multi_topic"],unassigned=navigation["isolated_count"],
                          without_topic=navigation["isolated"])
        else:
            result["coverage"]=_coverage(memory,scope,visible,history)
        if library and not topic and not source:
            result.update(discoveries(memory,notes,limit,offset))
        if source or (topic and topic.startswith("sub:")):
            result.update(_leaves(memory,visible,history,limit,offset))
        if source:
            result["outline"]=outline
        if not history:
            result.update(_facts(memory,visible,labels,limit))
        return result


def cli(argv):
    from memory_runtime import MemoryRuntime, scope_key
    parser=argparse.ArgumentParser()
    parser.add_argument("--home",type=Path,default=Path.home()/".codex/services/engineering-memory")
    where=parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--scope")
    where.add_argument("--library",action="store_true",help="Local owner only. Group the entire catalog for navigation")
    parser.add_argument("--source")
    parser.add_argument("--topic")
    parser.add_argument("--offset",type=int,default=0,help="Continue a leaf or branch listing")
    parser.add_argument("--reuse",help="Resolve an owner method ID to a target workspace rule")
    parser.add_argument("--history",action="store_true")
    parser.add_argument("--limit",type=int,default=20)
    args=parser.parse_args(argv)
    config=json.loads((args.home/"config.json").read_text(encoding="utf-8"))
    if not args.library and scope_key(args.scope)=="unknown":
        parser.error("A concrete workspace is required")
    memory=MemoryRuntime(config["vault"],args.home/"state.sqlite",use_models=False)
    try:
        if args.reuse:
            if args.library or args.history or args.topic or args.source:
                parser.error("Select a current target workspace only")
            print(json.dumps(reuse(memory,args.reuse,args.scope),ensure_ascii=False))
            return
        print(json.dumps(browse(memory,args.scope,source=args.source,topic=args.topic,offset=args.offset,
                                 history=args.history,limit=args.limit,library=args.library),ensure_ascii=False))
    finally:
        memory.close()
