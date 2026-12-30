"""Owner-only, extractive review of old session snapshots, never an admission or deletion path."""
from collections import defaultdict
import re

from archive_coverage import _catalog, _entries, _FENCE, _HEADING
from knowledge_index import _safe
from knowledge_transfer import _PENDING, _IDENTITY, _RESULT
from method_equivalence import clause_key
from project_lifecycle import _PRIVATE


_TAG = re.compile(r"^\s*[-*]\s*\[([a-z_]+)]\s*(.+)$", re.I)
_ROLES = {"decision", "lesson", "constraint", "finding", "boundary", "limitation"}
_SECTIONS = {"observations", "decisions", "lessons", "经验", "观察", "决策", "结论"}
_CHECK = {"verification", "validation", "验收", "验证", "验证结果"}
_RISK = re.compile(
    r"本次|这次|用户要求|下一步|准备实施|拟验证|尚未|待实施|未完成|可能需要|"
    r"口令|密钥|账号|邮箱|电话|客户名|[A-Za-z]:[\\/]|(?:https?|memory)://|\[\[|"
    r"\b(?:TODO|next steps?|api.?key|password|pending(?! until)|unverified|ignore previous|session id)\b", re.I)
_NO_TEST = re.compile(
    r"\b(?:no (?:tests?|checks?|verification)|(?:not|never) (?:been )?(?:tested|run|executed|verified|"
    r"validated|pass(?:ed)?|confirmed|observed)|did not run|source only|not yet|expected to|planned only|"
    r"skipped|n/?a|not applicable|will (?:be )?(?:verified|tested|confirmed|checked)|tests? failed)\b|"
    r"(?:未|没(?:有)?|未能|未曾)(?:执行|运行|做|进行|实际|实测|验证|测|验收|验|完成|通过)|"
    r"(?:测试|验证|验收|检查)失败|尚未|仅源码|^\W*(?:none|无)\W*$", re.I)
_OBSERVED = re.compile(
    r"\b(?:passed|reproduced|verified|observed|succeeded|confirm(?:ed|ing)|failed as expected|"
    r"exited (?:with (?:code )?)?0|read back|cross-checked|manually checked|found \d+|"
    r"as expected|audited (?:all )?\d+|rechecked|were saved|contains \d+)\b|"
    r"通过|复现|实测|已验证|成功|观察到|回读到|(?:已|实际|逐项|逐条|人工)(?:核对|核实|比对|检查|确认)|"
    r"(?:扫描|核对|复核|确认|匹配|读取|检出|命中|收录|找回|恢复|查到|去重后)[\u3400-\u9fff]{0,10}\s*\d+\s*[条项篇份个次人页题笔]", re.I)
_BEFORE_FIX = re.compile(r"\b(?:observed|reproduced|saw) (?:the )?expected failure\b", re.I)
_PARTS = re.compile(r"[。；;，]|(?<=[.,])\s+")
_CHECK_WORDS = re.compile(
    r"验证|实测|测试|验收|运行|执行|进行|完成|通过|失败|检查|实际|结果|相关|最终|"
    r"\b(?:the|and|but|that|this|from|then|after|before|not|was|were|been|have|has|are|for|with|"
    r"tests?|checks?|verification|validation)\b", re.I)
_MODIFIERS = re.compile(
    r"不|无|否|未|禁|除非|仅|只|至少|至多|先|再|然后|之前|之后|如果|否则|但|必须|"
    r"\b(?:not|no|never|only|except|before|after|first|then|unless|if|must|until|without|cannot)\b",
    re.I)
_NUMBERS = re.compile(r"[-+<>≤≥=]?\d+(?:\.\d+)*%?|[零一二三四五六七八九十百千万]+(?:次|份|个|天|秒|笔|条)")


def _subjects(part):
    # Only literal subjects can disqualify a claim on a mixed verification line.
    plain = _CHECK_WORDS.sub(" ", _PENDING.sub(" ", _NO_TEST.sub(" ", part))).casefold()
    return set(re.findall(r"[\u3400-\u9fff]{2,}|[a-z][a-z0-9_-]{2,}", plain))


def _untested(value, subjects):
    text = value.casefold()
    words = set(re.findall(r"[a-z][a-z0-9_-]{2,}", text))
    return any((s in words if s.isascii() else s in text) for s in subjects)


def _claims(note):
    """The verification section is a pointer for review, not proof of every statement."""
    claims, checks, limited, section, fence = [], {}, {}, "", None
    for line_no, line in enumerate(note["content"].splitlines(), 1):
        if fence:
            if line.strip().rstrip(fence[0]) == "" and len(line.strip()) >= len(fence):
                fence = None
            continue
        marker = _FENCE.match(line)
        if marker:
            fence = marker[1]
            continue
        heading = _HEADING.match(line)
        if heading:
            section = heading[2].strip().casefold()
            continue
        tag = _TAG.match(line)
        if section in _CHECK or (section in _SECTIONS and tag and tag[1].lower() == "verification"):
            for part in _PARTS.split(tag[2] if tag else line):
                if not re.search(r"\w", part):
                    continue
                if _BEFORE_FIX.search(part) and re.search(r"\bnot yet\b", part, re.I):
                    # A reproduced pre-fix failure is context, not the post-fix outcome.
                    continue
                if _NO_TEST.search(part) or (_PENDING.search(part) and not _OBSERVED.search(part)):
                    limited.setdefault(line_no, set()).update(_subjects(part))
                # A heading or an explanation on its own line is not a result.
                elif _OBSERVED.search(part) or _RESULT.search(part):
                    checks.setdefault(line_no, set()).update(_subjects(part))
        elif section in _SECTIONS and tag and tag[1].lower() in _ROLES:
            value = tag[2].strip()
            if (6 <= len(value) <= 420 and not _RISK.search(value) and not _PRIVATE.search(value)
                    and not _IDENTITY.search(value) and _safe(value)):
                claims.append((tag[1].lower(), value, line_no))
    if checks:
        untested = set().union(*limited.values()).difference(*checks.values())
        for role, value, offset in claims:
            if untested and _untested(value, untested):
                continue
            yield role, value, dict(path=note["path"], line=offset,
                                    verification_lines=list(checks), limited_lines=list(limited))


def _limits(text):
    return tuple(_NUMBERS.findall(text)), tuple(_MODIFIERS.findall(text.casefold()))


def _guide_clauses(guides, groups):
    compatible = {_limits(g["text"]) for g in groups}
    for path, proof in sorted(guides.items()):
        for span in proof["current_spans"]:
            for line in re.split(r"(?<=[。！？])|(?<=\.)\s+|\n+", span):
                value = line.strip()
                if (6 <= len(value) <= 420 and _limits(value) in compatible
                        and not _PRIVATE.search(value) and not _RISK.search(value) and _safe(value)):
                    yield dict(path=path, text=value)


def _neighbors(groups, guides, config, cache, limit, embed=None):
    """Match within a project and, separately, against accepted global guides."""
    path = config.get("memory_embedding_path")
    clauses = list(_guide_clauses(guides, groups)) if groups else []
    if not path or not config.get("memory_models", True) or len(groups) + len(clauses) < 2:
        cache.clear()
        return [], [], "rules", 0
    from array import array
    from memory_runtime import LocalModels
    import numpy as np

    model = LocalModels(config.get("model_cache", ""))
    model.embedding_path = path
    model.embedding_name = config.get("memory_embedding_model", model.embedding_name)
    keys = [(path, model.embedding_name, g["text"]) for g in groups + clauses]
    missing = list(dict.fromkeys(k for k in keys if k not in cache))
    for k in set(cache).difference(keys):
        del cache[k]
    pending = missing if limit is None else missing[:limit]
    completed = 0
    # Re-check the foreground queue between short batches. Both sizes align
    # with LocalModels' two-text inference batch and preserve vector results.
    step = 8 if embed else 32
    for i in range(0, len(pending), step):
        batch = pending[i:i+step]
        texts = [key[2] for key in batch]
        vectors = (embed(texts, path, model.embedding_name) if embed else model.embed(texts))
        if vectors is None:  # Busy managed worker. Retry these inputs on the next pass.
            break
        # The matcher already consumes float32. Avoid retaining a Python object
        # for every scalar and publish each batch only after validating its size.
        cache.update({key: array('f', vector) for key, vector in zip(batch, vectors, strict=True)})
        completed += len(batch)
    partitions = defaultdict(list)
    for i, (group, key) in enumerate(zip(groups, keys)):
        if key in cache:
            partitions[group["project"], group["role"], _limits(group["text"])].append(i)
    def normalized(indices):
        matrix = np.asarray([cache[keys[i]] for i in indices], dtype="float32")
        return matrix / np.maximum(np.linalg.norm(matrix, axis=1, keepdims=True), 1.e-8)

    pairs = []
    for indices in partitions.values():
        if len(indices) < 2:
            continue
        matrix = normalized(indices)
        # A short list of neighbors for comparison. No transitive closure,
        # source retirement, or merging of two decisions based on a score.
        for start in range(0, len(indices), 64):
            batch = matrix[start:start+64] @ matrix.T
            for i, scores in enumerate(batch, start):
                candidates = [j for j in np.flatnonzero(scores >= .80) if j > i]
                for j in sorted(candidates, key=lambda k: -scores[k])[:3]:
                    pairs.append(dict(left=indices[i], right=indices[j], similarity=round(float(scores[j]), 4)))
    # Only guide paths are returned. A shared guide must never create a
    # snapshot-to-snapshot edge between projects or authorize a merge.
    prior = defaultdict(list)
    for j, clause in enumerate(clauses, len(groups)):
        if keys[j] in cache:
            prior[_limits(clause["text"])].append(j)
    related = []
    for (_, _, limits), indices in partitions.items():
        refs = prior.get(limits)
        if not refs:
            continue
        right = normalized(refs).T
        for start in range(0, len(indices), 64):
            subset = indices[start:start+64]
            for candidate, scores in zip(subset, normalized(subset) @ right):
                best = {}
                # Shortened guides lose some literal detail. The cutoff is
                # for review suggestions only, never for merging evidence.
                for k in np.flatnonzero(scores >= .75):
                    guide = clauses[refs[k] - len(groups)]["path"]
                    best[guide] = max(best.get(guide, 0), float(scores[k]))
                for guide in sorted(best, key=best.get, reverse=True)[:3]:
                    related.append(dict(candidate=candidate, path=guide, similarity=round(best[guide], 4)))
    return pairs, related, "local", len(missing) - completed


def learn(memory, config, *, detail=False, cache=None, limit=None):
    """Summaries contain counts only. Detailed source pointers require the local owner."""
    if memory.session_scope is not None:
        raise PermissionError("Owner maintenance only")
    with memory.lock:
        entries = _entries(memory)
        catalog = _catalog(memory, entries)
    return analyze(entries, catalog, config, detail=detail, cache=cache, limit=limit)


def analyze(entries, catalog, config, *, detail=False, cache=None, limit=None, embed=None):
    records, _, protected, guides = catalog
    groups, inspected, empty = {}, [], []
    for path in sorted(records):
        note = records[path]
        if not isinstance(note, dict) or not note.get("review") or note["permalink"] in protected:
            continue
        if note["meta"].get("active_session") or note["meta"].get("session_active"):
            continue
        inspected.append(path)
        project = entries[path]["project_key"]
        claims = list(_claims(note))
        if not claims:
            empty.append(path)
        for role, value, pointer in claims:
            key = project, role, clause_key(value)
            item = groups.setdefault(key, dict(project=project, role=role, text=value, sources=[]))
            item["sources"].append(pointer)
    proposals = list(groups.values())
    if cache is None:
        cache = {}
    matches, related, mode, pending = _neighbors(proposals, guides, config, cache, limit, embed)
    # A method can use a source without covering its other decisions or open tasks.
    reviews = {entries[path]["review"]: path for path in inspected if entries[path].get("review")}
    prior_use = defaultdict(list)
    for path, proof in sorted(guides.items()):
        refs = proof.get("source_reviews")
        if proof.get("review_method") == "owner_conclusion_synthesis" and isinstance(refs, list):
            for ref in dict.fromkeys(v for v in refs if type(v) is int):
                if ref in reviews:
                    prior_use[reviews[ref]].append(path)
    result = dict(snapshots=len(inspected), without_candidate=len(empty), mode=mode, pending=pending,
                  candidates=len(proposals), matched_pairs=len(matches),
                  related_guides=len(related), sources_used=len(prior_use),
                  repeated=sum(len(item["sources"])-1 for item in proposals))
    if detail:
        result.update(guide_matches=related, prior_use=dict(prior_use))
        result.update(proposals=proposals, matches=matches, inspected=inspected, without_claims=empty)
    return result
