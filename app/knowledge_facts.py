"""Compact, conservative subject / predicate / object spans. No generated claims."""
import re
from typing import NamedTuple

# Captured fields point to source text. Literal code and quoted obligations
# stay verbatim, and qualifiers are retained even when the lead can be parsed.
LABEL=re.compile(r"^[-*] \[[^\]\n]{1,40}\][ \t]+")
PROJECT=r"[\w.-]+"
ACTIVE=re.compile(rf"(?P<who>{PROJECT}?)\s*已(?:经)?(?P<action>借鉴|采用|引入|适配)(?:了)?\s*(?P<what>.+)")
PASSIVE=re.compile(rf"(?P<what>.+?)\s*已(?:经)?被\s*(?P<who>{PROJECT})\s*(?P<action>借鉴|采用|引入|适配)")
RULE=re.compile(r"(?P<who>.+?)\s*(?P<action>必须|须|不得|禁止|不允许)\s*(?P<what>.+)")
ENGLISH=re.compile(r"(?P<who>.+?) (?P<action>must not|must|are required to|is required to|are prohibited from|is prohibited from) (?P<what>.+)")
PREDICATES={"必须":"require","须":"require","禁止":"forbid","不得":"forbid","不允许":"forbid",
            "must":"require","is required to":"require","are required to":"require",
            "must not":"forbid","are prohibited from":"prohibited_from","is prohibited from":"prohibited_from",
            "借鉴":"reference","采用":"adopt","引入":"introduce","适配":"adapt"}


def fields(body):
    label=LABEL.match(body)
    start=label.end() if label else 0
    line=body[start:].rstrip()
    if not line or len(line)>240 or any(c in line for c in '\x60\n"“”‘’'):
        return
    line=line.removesuffix("。") if not line.isascii() else line.removesuffix(".")
    if any(c in line for c in "。；;！？?!") or ". " in line:
        return
    for pattern in (PASSIVE,ACTIVE,ENGLISH,RULE):
        match=pattern.fullmatch(line)
        if not match:
            continue
        if pattern is RULE and match["who"].endswith(("并非","无","未","不","非","毋","可","是否")):
            return
        if pattern in (ACTIVE,PASSIVE) and (
                match["who"].endswith(("未","不","没有","否认","并非","尚未")) or
                any(c in match["what"] for c in "，,：:")):
            return
        return (PREDICATES[match["action"]],start+match.start("who"),len(match["who"]),
                start+match.start("what"),len(match["what"]))


def triple(body,frame):
    predicate,a,size,b,length=frame
    target=body[b:b+length]
    if predicate in ADOPTIONS:
        target=re.sub(r"^([\w.-]+)\s*的\s*",r"\1的",target)
    return body[a:a+size],predicate,target


def semantic_value(body):
    detail=clause(body)
    if not detail:
        return LABEL.sub("",body,count=1).strip()
    subject,predicate,target,reported,tail=detail
    if not reported and tail is None:
        return subject,predicate,target
    # A projection alone is never an equality key. Keep the complete remainder
    # (including its separator) and the source of the assertion in the key.
    return subject,predicate,target,reported,body[tail-1:] if tail is not None else ""


def observations(body):
    """Index labelled observation lines for navigation, including in long notes.
    Do not turn these hints into independently deliverable claims.
    """
    result=[]
    offset=0
    fence=None
    for line in body.splitlines(keepends=True):
        stripped=line.lstrip()
        if stripped.startswith(("\x60\x60\x60","~~~")):
            if not fence:
                fence=stripped[:3]
            elif stripped.startswith(fence):
                fence=None
        elif not fence and (match:=LABEL.match(line)):
            kind=match.group(0).split("[",1)[1].split("]",1)[0].casefold()
            # Markdown links and checklist states are not labelled observations.
            if kind and kind.strip() and kind not in {"x","-"} and len(line.rstrip())>match.end():
                result.append([offset,len(line.rstrip()),kind])
        offset+=len(line)
    return result


REPORTED=re.compile(r"用户确认[ ：:]+")
SEPARATOR=re.compile(r"[\n。，；：]|\.(?= )")
ADOPTIONS=frozenset({"reference","adopt","introduce","adapt"})


class Clause(NamedTuple):
    subject: str
    predicate: str
    target: str
    reported: bool
    qualifier_start: int | None


def clause(body):
    """Return a structured leading clause and a source offset for all remaining
    conditions. Never rewrite a quoted literal or detach its conditions on delivery.
    """
    label=LABEL.match(body)
    start=label.end() if label else 0
    report=REPORTED.match(body,start)
    if report:
        start=report.end()
    # Retain an entire short, standalone rule before trying a limited projection.
    frame=fields(body[start:]) if len(body)-start<=240 else None
    if frame:
        return Clause(*triple(body[start:],frame),bool(report),None)
    boundary=SEPARATOR.search(body,start,start+241)
    if not boundary:
        return
    leading=body[start:boundary.start()]
    frame=fields(leading)
    if not frame:
        return
    return Clause(*triple(leading,frame),bool(report),boundary.end())


# Labels encode a complete rule. Free prose and unrecognised lines always
# fall back to the existing indivisible source, including any limitations.
ROLES={
    "when":("条件","范围","场景","condition","scope"),
    "avoid":("例外","边界","限制","约束","boundary","constraint","limitation","exception","limit"),
    "plan":("设计","方案","design","plan"),
    "action":("做法","操作","决策","修复","决议","decision","action","remedy","lesson"),
    "verify":("验收","检查方法","acceptance","check"),
    "diagnose":("排查","诊断","diagnosis","troubleshooting"),
}
ROLE={label:key for key,labels in ROLES.items() for label in labels}
STAGES={"code":"action","read":"action","plan":"plan","verify":"verify","debug":"diagnose"}


def conditional(body):
    """An explicit antecedent and one consequence. Never guess the order of branches."""
    text=body.strip()
    if any(t in text for t in ("除非","否则","但是","例外","例如","如果","示例","若","？","?","“",'"',"\x60")):return
    match=re.fullmatch(r"([^。\n；，]{2,84}(?:时|以后|之后))，([^。\n]{2,240}。?)(?:(禁止|不得|不能|无需)([^。\n]{2,120}。?))?",text)
    if not match or "时，" in match[2]:return
    if any(w in text for w in ("旧版","曾经","有误","已失效","曾错误","疑似","待验证")):return
    kind="action" if match[2].startswith(("须","应","保持","保留","需要","执行","校验","只接受","必须","禁止","不得","先","核对")) else "effect"
    result={"when":[match[1]],kind:[match[2]]}
    if match[3]:result["avoid"]=[match[3]+match[4]]
    return result


def rule(body,stage=None,note=None):
    result={}
    evidence=(note or {}).get("_admission",{}).get("evidence",{})
    roles=evidence.get("rule_roles") if isinstance(evidence,dict) else None
    if roles:
        parts=evidence.get("current_spans")
        if (not isinstance(roles,list) or not isinstance(parts,list) or len(roles)!=len(parts)
                or "\n\n".join(parts)!=body or any(not isinstance(r,str) or r not in ROLES for r in roles)):
            return
        for role,value in zip(roles,parts):
            result.setdefault(role,[]).append(value)
    for line in (() if roles else body.splitlines()):
        if not line.strip():continue
        label=LABEL.match(line)
        if not label:return conditional(body)
        role=ROLE.get(label[0].split("[",1)[1].split("]",1)[0].casefold())
        value=line[label.end():].strip()
        if not role or not value:return
        result.setdefault(role,[]).append(value)
    # Multiple scenarios require their original order and pairings.
    if len(result.get("when",()))>1:return
    if not ({"when","avoid"} & result.keys()) or not (set(STAGES.values()) & result.keys()):return
    target=STAGES.get(stage)
    if target in result:
        return {k:v for k,v in result.items() if k in ("when","avoid",target)}
    return result
