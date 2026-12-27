"""Derived owner-only method index. Never inject another workspace's text."""
from collections import defaultdict
from itertools import combinations
import json
import sqlite3
import posixpath

from admission import canonical_scope,current_content
from knowledge_facts import rule, semantic_value
from knowledge_lifecycle import build_view
from knowledge_units import qualifications


def _candidate(memory,note):
    scope=canonical_scope(note["scope"])
    # Normalize for proof independence only, never to broaden access.
    if "://" not in scope or (len(scope)>2 and scope[1]==":"):
        scope=canonical_scope(memory.resolve_scope(posixpath.normpath(scope)))
    if scope in {"unknown","global"} or note["meta"].get("memory_event"):
        return
    review=note["_admission"]
    proof=review.get("evidence")
    if (review["decision"]!="accepted" or not isinstance(proof,dict)
            or proof.get("review_method")!="scoped_consumer_evidence"):
        return
    verification=proof.get("verification")
    if not isinstance(verification,dict):
        return
    tests=verification.get("tests")
    if not isinstance(tests,list) or not all(isinstance(x,str) and x.strip() for x in tests):
        return
    if not tests or note.get("_effective_meta",{}).get("status")!="verified":
        return
    from knowledge_index import _safe
    body=current_content(note)
    if not _safe(body) or not _safe(note["permalink"]):
        return
    method=rule(body,note=note)
    if not method or not all(method.get(k) for k in ("when","action","verify")):
        return
    # Verifications vary between projects. All applicability, exception,
    # planning and diagnostic clauses must agree. No fuzzy permission matches.
    normalized={k:[semantic_value(x) for x in values] if k=="action" else values
                for k,values in method.items() if k!="verify"}
    conditions=qualifications(note)
    if conditions and not _safe(conditions):
        return
    key=json.dumps([normalized,conditions],ensure_ascii=False,sort_keys=True)
    return key,dict(scope=scope,review=review["review_id"],source=note["permalink"],
                    rule=method,conditions=conditions,tests={t.strip().casefold() for t in tests})


def _independent(x,y):
    a,b=x["scope"],y["scope"]
    return (a!=b and not a.startswith(b+"/") and not b.startswith(a+"/")
            and x["source"]!=y["source"] and x["tests"]-y["tests"] and y["tests"]-x["tests"])


def reviewed_methods(memory,notes,*,project_states=None):
    """An existing review can be revoked even while its Markdown is unchanged."""
    live=build_view(notes,deduplicate=False,project_states=project_states)
    held=set()
    for query in ("SELECT review FROM memory_owner_signals WHERE signal='hold'",
                  "SELECT review FROM memory_context_outcomes WHERE outcome IN ('corrected','failed')"):
        try:
            held.update(r[0] for r in memory.db.execute(query))
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
    for note in notes:
        if not live[note["path"]]["usable_as_current"] or note["_admission"]["review_id"] in held:
            continue
        item=_candidate(memory,note)
        if item:
            yield note["path"],item[0],item[1]


def shared(memory,notes):
    grouped=defaultdict(list)
    for _,key,item in reviewed_methods(memory,notes):
        grouped[key].append(item)
    for candidates in grouped.values():
        selected=independent_evidence(candidates)
        if selected:
            yield "method:"+".".join(str(x["review"]) for x in selected),selected


def independent_evidence(candidates, *, require_scope=None):
    candidates=sorted(candidates,key=lambda x:x["review"])
    for a,b in combinations(candidates,2):
        if require_scope is not None and not ({a["scope"],b["scope"]} & require_scope):
            continue
        if _independent(a,b):
            selected=[a,b]
            for c in candidates:
                if all(_independent(c,s) for s in selected):
                    selected.append(c)
            return selected
    return []


def discoveries(memory,notes,limit,offset):
    groups=list(shared(memory,notes))
    return {"method_count":len(groups),"methods":[
        dict(id=key,rule={k:v for k,v in matches[0]["rule"].items() if k!="verify"},
             conditions=matches[0]["conditions"],
             evidence=[{k:x[k] for k in ("source","scope","review")} for x in matches])
        for key,matches in groups[offset:offset+limit]]}


def reuse(memory,key,scope):
    """Resolve an owner selection to local evidence, including local verification.

    A third destination can consume its own independently admitted equivalent
    with different test instructions. Never synthesize new access from a match.
    """
    with memory.lock,memory._catalog_read(),memory.catalog.transaction(deferred=True):
        notes=memory.notes()
        group=next((g for token,g in shared(memory,notes) if token==key),None)
        if not group:
            return None
        from knowledge_index import _safe
        from knowledge_evolution import signals
        local=memory._selected(scope,None,None,False,None)
        _,held,negative,_=signals(memory.db,scope,local)
        reference=group[0]
        def semantics(method):
            return {k:[semantic_value(x) for x in values] if k=="action" else values
                    for k,values in method.items() if k!="verify"}
        for n in local:
            if (canonical_scope(memory.resolve_scope(scope))!=canonical_scope(n["scope"])
                    or n["path"] in held or n["path"] in negative or n["meta"].get("memory_event")
                    or not _safe(n["content"]) or not _safe(n["permalink"])
                    or qualifications(n)!=reference["conditions"]):
                continue
            method=rule(n["content"],note=n)
            if method and semantics(method)==semantics(reference["rule"]):
                return dict(source=n["permalink"],review=n["_admission"]["review_id"],
                            scope=n["scope"],rule=method,conditions=qualifications(n))
    return None
