"""Separate source history from the exact, reviewed text used for current decisions."""
import re


# Do not treat "correct the invoice", "unless explicitly authorized", dates,
# real exceptions or a [correction] tag alone as narration.
_EN_REVISION = (r'\b(?:originally (?:wrote|called|said|spelled)|previously (?:called|misspelled|referred to)'
                r'|(?:the )?user (?:later |explicitly )?(?:clarified|corrected|misspelled))\b')
_EN_CHAT = r'\b(?:in (?:the )?(?:current|previous|this) (?:chat|conversation)|user originally)\b'
_EN_NARRATIVE = re.compile(_EN_REVISION + '|' + _EN_CHAT, re.I)
# All callers test existence with search(). Start the first alternative at
# its mandatory time marker so the scanner can skip irrelevant characters.
_ZH_REVISION = (
    r'(?:原先|最初|之前|此前|先前|刚才|一开始|早先)(?:曾经?|把.{0,24})?'
    r'(?:误?写|误?说|误?称|输入|打成|拼成|表述|叫做|提到|把.{0,30}写成)'
    r'|(?:用户|我|你)(?:在.{0,18})?(?:将|把).{1,90}?(?:澄清|更正|纠正|改口|修订)(?:为|成|是)'
    r'|(?:用户|本轮|当[前时](?:聊天|对话)|后来|随后)(?:又|已|再次|明确|最终|进一步|进行了?){0,3}'
    r'(?:澄清|更正|改口|纠正)(?:了|为|成|说|[：:]|原|此前|之前)'
    r'|(?:旧称(?=[\w\s：:"“‘「])|误写为|原先写成|原名单中|曾误写|原先误称|之前误称|原误记|笔误为)')
_ZH_CHAT = (
    r'(?:用户|我)(?:于\s*\d{4}[-年/.]\d{1,2}[-月/.]\d{1,2}日?)?\s*'
    r'在(?:当[前时]|本轮|这次|此次|原|上次|本次|本)(?:聊天|对话|会话|消息|交流|轮次)(?:中|里)?'
    r'(?:曾|已|又|明确|再次|直接|亲自|主动|最终|补充){0,3}(?:列出|提出|确认|指出|要求|说明|澄清|纠正|提供|给出|表示|指定|说)'
    r'|(?:用户原话|对话来源|聊天记录|本轮对话|原始请求|更正记录|纠正经过)[：:]')
_REVISION = re.compile(_ZH_REVISION + '|' + _EN_REVISION, re.I)
_ZH_NARRATIVE = re.compile(_ZH_REVISION + '|' + _ZH_CHAT, re.I)
_LABEL = re.compile(r'^\s*[-*]\s+\[([^\]\r\n]{1,32})\]\s*')
_PROVENANCE = re.compile(r'^[ \t]*(?:[-*][ \t]+)?\[(?:source|provenance|来源|出处)\](?:\s|$)', re.M | re.I)
_SECTION = re.compile(r'^\s*#{1,6}\s+(?:observations?|relations?|来源信息|来源记录|更正记录)\s*$',re.I)
_ATTRIBUTION = re.compile(
    r'^(?:[-*]\s*(?:\[[^\]\n]{1,32}\]\s*)?)?用户(?:[于在]\s*\d{4}[-年/.]\d{1,2}[-月/.]\d{1,2}日?\s*)?'
    r'(?:(?:再次|已|还|也|曾)?明确(?:要求|表示|指定|指出|确认|说明|提出|希望)|(?:要求|确认|表示|提出)[：:])'
    r'(?!时|后|的|才|方|前|则|再|并|才能|之后|之前|的情况下)[：:，, \t]*', re.M)
# Only a second, independent statement of the final name permits dropping
# the edit log. Unknown edits are withheld rather than reviving an old rule.
_NEW = re.compile(r'(?:澄清|纠正|更正|改口|改)(?:为|成|是)\s*["“‘\x60]?([\w.+/-]+)',re.I)
_OLD = re.compile(r'(?:写为|写成|误写|原先的|原名单中的|原来(?:的)?|之前的|把|将)\s*["“‘\x60]?([a-z][a-z0-9._+/-]+)',re.I)
_LIMIT = re.compile(r'例外|禁止|不得|必须|仅限|仅当|仅在|只适用|除非|不再|不适用|撤销|作废|unless|except|\bonly\b|\bnever\b',re.I)


def has_revision_narrative(text):
    # All remaining alternatives, including attribution, require Chinese
    # characters. Keep the very same expressions for mixed Unicode inputs.
    return bool(_EN_NARRATIVE.search(text) or (not text.isascii() and (
        _ZH_NARRATIVE.search(text) or ('用户' in text and _ATTRIBUTION.search(text)))))


def after_revision(units):
    """Only a fresh, independent declaration after the last correction can stand alone."""
    for index in range(len(units) - 1, -1, -1):
        if _REVISION.search(units[index]):
            return units[index + 1:]
    return units


def _extract(parts):
    retained, removed, seen = [], [], set()
    for part in parts:
        if not has_revision_narrative(part) and not _PROVENANCE.search(part) and not _SECTION.fullmatch(part):
            lines = [part]
        else:
            # No fragments of code, tables, quoted examples or incomplete paragraphs.
            if '\x60\x60\x60' in part or '~~~' in part:
                return []
            lines = part.splitlines()
        for line in lines:
            value = line.strip()
            if not value or _SECTION.fullmatch(value):
                continue
            if _PROVENANCE.match(value):
                if _LIMIT.search(value) or _REVISION.search(value):
                    return []
                continue
            tag = _LABEL.match(value)
            role = tag[1].casefold() if tag else ''
            attribution = _ATTRIBUTION.match(value)
            if attribution and role not in ('source','provenance','来源','出处'):
                # A prefix is disposable only when the entire unqualified tail
                # can be cited as one verbatim assertion.
                value = value[attribution.end():].strip()
                if not value or value.startswith(('“','「','"','是否','如果能否')):
                    return []
                tag,role = None,''
            if has_revision_narrative(value):
                if _LIMIT.search(value):
                    return []
                if _REVISION.search(value):
                    removed.append(value)
                elif role not in ('source','provenance','来源','出处'):
                    return []
                continue
            # Deduplicate the same assertion, never two different roles in a rule.
            key = value[tag.end():] if role in ('preference','偏好','fact','事实') else value
            if key in seen:
                continue
            seen.add(key)
            retained.append(value)
    final = '\n'.join(retained).casefold()
    for line in removed:
        old, new = _OLD.findall(line), _NEW.findall(line)
        if (not new or any(t.casefold() not in final for t in new)
                or any(t.casefold() in final for t in old)):
            return []
    return retained


def live_proof(proof, content):
    """Narrow the in-memory view only. The review and input document stay intact."""
    details = proof if isinstance(proof, dict) else {}
    parts = details.get('current_spans', [content])
    if not isinstance(parts, list) or not all(isinstance(p, str) and p and p in content for p in parts):
        return dict(details, current_spans=[])
    if not any(has_revision_narrative(p) or _PROVENANCE.search(p) for p in parts):
        return proof
    # Positional evidence cannot be reassigned to a different statement.
    clean = [] if details.get('rule_roles') else _extract(parts)
    result = dict(details, current_spans=clean)
    if 'lookup_terms' in result:
        # Retain mappings only for original, intact spans.
        result['lookup_terms'] = [
            dict(rule, span=clean.index(parts[i]))
            for rule in details['lookup_terms'] if isinstance(rule, dict)
            and type(i := rule.get('span')) is int and 0 <= i < len(parts) and parts[i] in clean
        ] if isinstance(details['lookup_terms'], list) else []
    return result


def fact_body(claims, *, legacy=False):
    """Keep differing quotations and their qualifications. Identical evidence is metadata."""
    return '\n\n'.join(c['value'] + ('\n\n> ' + c['quote'] if legacy or c['quote'] != c['value'] else '')
                       for c in claims)
