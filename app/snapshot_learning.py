"""Owner-only, extractive review of old session snapshots, never an admission or deletion path."""
from collections import defaultdict
import re

from archive_coverage import _catalog, _entries, _FENCE, _HEADING
from knowledge_index import _safe
from knowledge_transfer import _PENDING, _IDENTITY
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
    r"\b(?:no (?:tests?|checks?|verification)|not (?:tested|run|executed)|did not run|source only|"
    r"not yet|expected to|planned only)\b|未(?:执行|运行|做|进行|实际|验证)|尚未|仅源码|没(?:有)?运行", re.I)
_OBSERVED = re.compile(
    r"\b(?:passed|reproduced|verified|observed|succeeded|confirmed|failed as expected)\b|"
    r"通过|复现|实测|已验证|成功|观察到|回读到", re.I)
_MODIFIERS = re.compile(
    r"不|无|否|未|禁|除非|仅|只|至少|至多|先|再|然后|之前|之后|如果|否则|但|必须|"
    r"\b(?:not|no|never|only|except|before|after|first|then|unless|if|must|until|without|cannot)\b",
    re.I)
_NUMBERS = re.compile(r"[-+<>≤≥=]?\d+(?:\.\d+)*%?|[零一二三四五六七八九十百千万]+(?:次|份|个|天|秒|笔|条)")


def _claims(note):
    """The verification section is a pointer for review, not proof of every statement."""
    claims, checks, limited, section, fence = [], [], [], "", None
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
            parts = [p for p in re.split(r"[。；;]|(?<=\.)\s+", line) if p.strip()]
            if any(_NO_TEST.search(p) or _PENDING.search(p) for p in parts):
                limited.append(line_no)
            if any(not _NO_TEST.search(p) and (not _PENDING.search(p) or _OBSERVED.search(p)) for p in parts):
                checks.append(line_no)
        elif section in _SECTIONS and tag and tag[1].lower() in _ROLES:
            value = tag[2].strip()
            if (6 <= len(value) <= 420 and not _RISK.search(value) and not _PRIVATE.search(value)
                    and not _IDENTITY.search(value) and _safe(value)):
                claims.append((tag[1].lower(), value, line_no))
    if checks:
        for role, value, offset in claims:
            yield role, value, dict(path=note["path"], line=offset, verification_lines=checks, limited_lines=limited)


def _limits(text):
    return tuple(_NUMBERS.findall(text)), tuple(_MODIFIERS.findall(text.casefold()))


def _neighbors(groups, config, cache, limit):
    """Consider only local embeddings. No model downloads and no global topic merging."""
    path = config.get("memory_embedding_path")
    if not path or not config.get("memory_models", True) or len(groups) < 2:
        return [], "rules", 0
    from memory_runtime import LocalModels
    import numpy as np

    model = LocalModels(config.get("model_cache", ""))
    model.embedding_path = path
    model.embedding_name = config.get("memory_embedding_model", model.embedding_name)
    keys = [(path, model.embedding_name, g["text"]) for g in groups]
    missing = list(dict.fromkeys(k for k in keys if k not in cache))
    for k in set(cache).difference(keys):
        del cache[k]
    pending = missing if limit is None else missing[:limit]
    if pending:
        for i in range(0, len(pending), 32):
            batch = pending[i:i+32]
            vectors = model.embed([key[2] for key in batch])
            cache.update(zip(batch, vectors, strict=True))
    partitions = defaultdict(list)
    for i, (group, key) in enumerate(zip(groups, keys)):
        if key in cache:
            partitions[group["project"], group["role"], _limits(group["text"])].append(i)
    pairs = []
    for indices in partitions.values():
        if len(indices) < 2:
            continue
        matrix = np.asarray([cache[keys[i]] for i in indices], dtype="float32")
        matrix /= np.maximum(np.linalg.norm(matrix, axis=1, keepdims=True), 1.e-8)
        # A short list of neighbors for comparison. No transitive closure,
        # source retirement, or merging of two decisions based on a score.
        for start in range(0, len(indices), 64):
            batch = matrix[start:start+64] @ matrix.T
            for i, scores in enumerate(batch, start):
                candidates = [j for j in np.flatnonzero(scores >= .80) if j > i]
                for j in sorted(candidates, key=lambda k: -scores[k])[:3]:
                    pairs.append(dict(left=indices[i], right=indices[j], similarity=round(float(scores[j]), 4)))
    return pairs, "local", len(missing) - len(pending)


def learn(memory, config, *, detail=False, cache=None, limit=None):
    """Summaries contain counts only. Detailed source pointers require the local owner."""
    if memory.session_scope is not None:
        raise PermissionError("Owner maintenance only")
    with memory.lock:
        entries = _entries(memory)
        catalog = _catalog(memory, entries)
    return analyze(entries, catalog, config, detail=detail, cache=cache, limit=limit)


def analyze(entries, catalog, config, *, detail=False, cache=None, limit=None):
    records, _, protected = catalog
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
    matches, mode, pending = _neighbors(proposals, config, cache, limit)
    result = dict(snapshots=len(inspected), without_candidate=len(empty), mode=mode, pending=pending,
                  candidates=len(proposals), matched_pairs=len(matches),
                  repeated=sum(len(item["sources"])-1 for item in proposals))
    if detail:
        result.update(proposals=proposals, matches=matches, inspected=inspected, without_claims=empty)
    return result
