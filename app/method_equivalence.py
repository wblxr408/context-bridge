"""Conservative whole-clause equivalence for grouping, never an admission rule."""
import json
import re

from knowledge_dedup import extract_polarity
from knowledge_facts import LABEL, semantic_value


# Capture complete noun arguments. Do not shuffle sentences, steps or alternatives.
_NOUN = r"[\u3400-\u9fffA-Za-z0-9_]{1,44}"
_MODIFIER = re.compile(
    r"不|无须|无需|未|禁止|不得|除|仅|只|必须|需要|先|再|然后|接着|随后|之前|之后|前置|后置"
    r"|按|根据|依据|使用|进行|对其|当|如果|假如|否则|之前|之后|并且|或者|以及|且|或|但"
)
_BY = r"(?:按(?:照)?|依据|根据|使用)"
_VERB = r"(?:进行|执行)?(?:去重|去除重复项)"
_DEDUP = tuple(re.compile(p) for p in (
    rf"{_BY}(?P<key>{_NOUN}?)对(?P<object>{_NOUN}?){_VERB}",
    rf"对(?P<object>{_NOUN}?){_BY}(?P<key>{_NOUN}?){_VERB}",
    rf"{_BY}(?P<key>{_NOUN}?){_VERB}",
    rf"(?:以|将)(?P<key>{_NOUN}?)(?:作为|用作|设为)去重键",
))
_CHECK = re.compile(rf"(?:核对|检查|核查)(?P<one>{_NOUN}?)(?:和|与|及)(?P<two>{_NOUN})")
_TIME = re.compile(r"(?:当(?!前|天|日|月|年)|在(?!途|线|用|职|库|场))?([^,，；;。！？\n]{1,64}?(?:时|前|后))(?:[，,]\s*(.+))?")
_LITERAL = re.compile(r"[\n\r\x60“”「」\"'<>\\/]|(?:https?|file):|\[\[")
_OUTCOME_LIMIT = re.compile(
    r"\d|[零一二三四五六七八九十百千万]+(?:次|秒|毫秒|条|个|份|笔)|不|未|禁|无|除非|仅|必须|先|再|之后|之前"
    r"|失败|成功|丢失|拒绝|允许|错误|异常|恰好|至少|至多|\b(?:no|not|never|only|before|after|then|unless|"
    r"except|must|first|fail(?:s|ed|ure)?|success|error)\b", re.IGNORECASE
)


def _plain(value):
    return not _MODIFIER.search(value) and not value.endswith(("时", "前", "后"))


def _clause(text):
    if not text or len(text) > 240 or _LITERAL.search(text) or LABEL.match(text):
        return text
    text = text.removesuffix("。")
    if re.search(r"[A-Za-z][.]$", text):
        text = text[:-1]
    if text.endswith(("时，", "时,", "前，", "后，")):
        text = text[:-1]
    timing = _TIME.fullmatch(text)
    if timing:
        when, action = timing.groups()
        if not _MODIFIER.search(when):
            return ("conditional", when, _clause(action)) if action else when
    for pattern in _DEDUP:
        match = pattern.fullmatch(text)
        if match and all(_plain(arg) for arg in match.groups() if arg):
            return ("dedup", match["key"], match.groupdict().get("object"))
    check = _CHECK.fullmatch(text)
    if check and all(_plain(part) and not re.search(r"和|与|及|\d", part) for part in check.groups()):
        return ("check", sorted(check.groups()))
    direct = re.fullmatch(rf"(?:核对|检查|核查)({_NOUN})", text)
    if direct and _plain(direct[1]):
        return "核对" + direct[1]
    direct = re.fullmatch(rf"对({_NOUN}?)(?:进行|执行)(核对|检查|核查|备份|校验)", text)
    if direct and _plain(direct[1]):
        return _clause(direct[2] + direct[1])
    english = re.fullmatch(r"(?:Check|Verify|check|verify) ([A-Za-z ]{2,84})", text)
    if english:
        return "Check " + english[1]
    # Existing fact grammar preserves subjects, modality, exceptions and tails.
    value = semantic_value(text)
    return value if isinstance(value, tuple) else text


def clause_key(text):
    """A comparable string. Unknown and quoted structures stay literal."""
    return json.dumps([extract_polarity(text), _clause(text.strip())], ensure_ascii=False)


def conclusion_key(note, body):
    """Same content and boundaries for a displayed or recalled global conclusion."""
    meta={**note['meta'],**note.get('_effective_meta',{})}
    fields={k:v for k,v in meta.items() if k not in ('title','date','permalink','updated')}
    proof=note.get('_admission',{}).get('evidence')
    limits={k:proof[k] for k in ('automatic_when','limitations','conditions','exceptions','rule_roles')
            if isinstance(proof,dict) and k in proof}
    return json.dumps([fields,limits,clause_key(body)],sort_keys=True,default=str,ensure_ascii=False)


def method_key(rule, conditions):
    """Verification details differ across projects. Keep every operative clause in order."""
    roles = {role: [clause_key(v) for v in values] for role, values in rule.items() if role != "verify"}
    return json.dumps([roles, conditions], sort_keys=True, ensure_ascii=False)


def verification_limits(rule):
    """A bounded or negative result cannot disappear as a mere test variation."""
    return tuple(clause_key(v) for v in rule.get("verify", []) if _OUTCOME_LIMIT.search(v))
