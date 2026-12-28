"""Derived owner-only method index. Never inject another workspace's text."""
from collections import defaultdict
from itertools import combinations
from hashlib import sha256
import sqlite3
import posixpath
import re
import json

from admission import canonical_scope,current_content
from knowledge_facts import rule
from method_equivalence import method_key, verification_limits
from knowledge_lifecycle import build_view
from knowledge_units import qualifications


_LOCAL = re.compile(
    r"(?:本|此|当前|这个|该)(?:项目|仓库|工程|客户|工作区|租户)|仅限本机|只对本机|项目专用|"
    r"本次|这次|此次|仅限本轮|内部专用|只适用本|"
    r"\b(?:this|current|our) (?:project|repo(?:sitory)?|workspace|client|tenant|deployment)\b|"
    r"\b(?:project[- ]specific|one[- ]off|internal only|this time)\b|"
    r"\b[a-z_]\w*(?:\.[a-z_]\w*)+\s*\(|\b\w+_\w+\.\w+", re.I)
_PENDING = re.compile(
    r"未验证|未经验证|尚未|未实测|待(?:验证|复测|验收)|预期|预计|计划验证|待确认|仅模拟|"
    r"\b(?:unverified|pending|not (?:yet )?(?:tested|verified)|expected|would|should)\b", re.I)
_ROUTINE = re.compile(
    r"(?:全部|所有|相关|已|均|本轮|回归|用例|实测|复测|验证|检查|测试|验收|通过|成功|完毕|完成|无误|正常|无异常|"
    r"all|tests?|checks?|passed|ok|done|success(?:ful)?|verified|[，。,.、\s\d/])+", re.I)
_INSTRUCTION = re.compile(
    r"^(?:先|再|请|核对|核实|检查|确认|验证|运行|执行|应当|必须|需要|"
    r"(?:check|verify|run|ensure|confirm|test|assert|validate)\b)|"
    r"(?:应当|应该|必须|需为|须为|\bmust\b)", re.I)
_RESULT = re.compile(
    r"实测|复测|已(?:经)?(?:出现|解决|恢复|生效|消失|返回|完成)|仍然|仍可|不再|未再|"
    r"(?:只有|仅有|始终|只|仅).+(?:次|笔|条|个|份|一)|不变|一致|继续执行|各自|"
    r"从.{1,30}(?:到|降至|升至)|(?:得到|显示|生成|输出|剩余|减少|降至|提高|增加|计入).+|"
    r"\b(?:observed|remained|produced|returned|preserved|yielded|exactly|no longer|unchanged|"
    r"prevented|reduced|increased|matched|recovered|restored|resulted in)\b", re.I)


def _self_contained(proof,method):
    """Only evaluate current spans after admission and consumer verification."""
    if not proof.get("current_spans") or set(method["when"]) & set(method["action"]):
        return False
    observed=proof["verification"].get("observed")
    for value in method["verify"]:
        if (_ROUTINE.fullmatch(value.strip()) or value in method["when"] or value in method["action"]):
            continue
        # An explicit observation must be the reviewed result itself. Never use
        # the verifier's free text as a new claim or publish a private test ID.
        if value==observed or (not _INSTRUCTION.search(value.strip()) and _RESULT.search(value)):
            return True
    return False


_IDENTITY = re.compile(
    r"(?i)(?:[/\\@]|\[\[|://|[a-z0-9-]+\.(?:com|net|org|cn|local)\b|\b(?:\d{1,3}\.){3}\d{1,3}\b"
    r"|(?:姓名|用户名|客户名|邮箱|账号|密钥|口令|密码|令牌|电话|地址|项目名|仓库名)\s*[：:=]"
    r"|\b(?:account|project|repo|host|client|user|owner|name)\s*[:=]|[a-z0-9_-]{32,})"
)


def _publishable(item, names):
    from knowledge_index import _safe
    from project_lifecycle import _PRIVATE

    # Private test identifiers stay in the review ledger. The transferable
    # rule, including every verification clause, is the entire public payload.
    parts = [item["rule"], item["conditions"]]
    text = json.dumps(parts, ensure_ascii=False).casefold()
    return (_safe(parts) and not _PRIVATE.search(text) and not _IDENTITY.search(text)
            and not any(name in text if len(name) > 2 else
                        re.search(r"(?:项目|仓库|project|repo)\s*" + re.escape(name) + r"\b", text)
                        for name in names))


def bound_to_scope(memory,note,item):
    from project_lifecycle import _scopes
    roots=[note["meta"].get(k) for k in ("cwd","workspace","repository")]
    return (_scopes(memory,note)=={item["scope"]} and all(
        not v or (isinstance(v,str) and canonical_scope(memory.resolve_scope(v))==item["scope"])
        for v in roots))


def portable_sources(candidates):
    names={c["scope"].rsplit("/",1)[-1].removeprefix("project:") for c in candidates}
    return [c for c in candidates if c["portable"] and _publishable(c,names)]


def single_source(eligible):
    """One complete reviewed result is sufficient. Copies never strengthen it."""
    for item in sorted(eligible,key=lambda c:c["review"]):
        if item["standalone"]:
            return [item]
    return []


def method_conditions(note):
    conditions=qualifications(note)
    meta={**note["meta"],**note.get("_effective_meta",{})}
    for field in ("limitations","constraints"):
        if meta.get(field):
            conditions[field]=meta[field]
    return conditions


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
    conditions=method_conditions(note)
    meta={**note["meta"],**note.get("_effective_meta",{})}
    text="\n".join(v for values in method.values() for v in values)+"\n"+str(conditions)
    portable=not (meta.get("acceptance_fixture") or meta.get("is_example") or meta.get("project_only")
                  or meta.get("transferable") is False or _LOCAL.search(text) or _PENDING.search(text))
    if conditions and not _safe(conditions):
        return
    key=method_key(method,conditions),verification_limits(method)
    return key,dict(scope=scope,review=review["review_id"],source=note["permalink"],
                    portable=portable,standalone=_self_contained(proof,method),
                    rule=method,conditions=conditions,tests=set(tests) if note.get("_compacted") else
                    {sha256(t.strip().casefold().encode()).hexdigest() for t in tests})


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
    from archive_methods import with_retained
    notes=with_retained(memory,notes)
    grouped=defaultdict(list)
    by_path={n["path"]:n for n in notes}
    contexts=defaultdict(set)
    # A closed project no longer supplies working context. The owner's library
    # can still use its reviewed portable procedures before and after reduction.
    states = {canonical_scope(n["scope"]): "active" for n in notes
              if n.get("_project_state") in ("completed", "retired")} if memory.session_scope is None else {}
    for path,key,item in reviewed_methods(memory,notes,project_states=states):
        if not bound_to_scope(memory,by_path[path],item):
            continue
        grouped[key].append(item)
        contexts[method_key({"when":item["rule"]["when"]},item["conditions"])].add(key)
    eligible_by_key={key:portable_sources(group) for key,group in grouped.items()}
    pairs={key:independent_evidence(group) for key,group in eligible_by_key.items()}
    singles={key:single_source(group) for key,group in eligible_by_key.items()}
    for key,candidates in grouped.items():
        first=candidates[0]
        context=method_key({"when":first["rule"]["when"]},first["conditions"])
        alternatives=contexts[context]-{key}
        # An incomplete, uncorroborated checklist cannot invalidate a supported
        # pair in the private library. A competing verified result can.
        if alternatives and (not pairs[key] or any(pairs[k] or singles[k] for k in alternatives)):
            continue
        selected=pairs[key] or singles[key]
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
            return method_key(method,reference["conditions"]),verification_limits(method)
        for n in local:
            if (canonical_scope(memory.resolve_scope(scope))!=canonical_scope(n["scope"])
                    or n["path"] in held or n["path"] in negative or n["meta"].get("memory_event")
                    or not _safe(n["content"]) or not _safe(n["permalink"])
                    or method_conditions(n)!=reference["conditions"]):
                continue
            method=rule(n["content"],note=n)
            if method and semantics(method)==semantics(reference["rule"]):
                return dict(source=n["permalink"],review=n["_admission"]["review_id"],
                            scope=n["scope"],rule=method,conditions=method_conditions(n))
    return None
