"""Read-only owner inventory. Text coverage never authorizes removal of a source."""
from bisect import bisect_left
from collections import Counter, defaultdict
from itertools import groupby
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import sqlite3

from admission import canonical_scope, document
from conclusions import live_proof
from archive_classification import ArchiveIndex, _LIMIT
from checkpoint_lifecycle import Lifecycle, _dependencies, safe_path, timestamp


_PROTECTED = {
    "unknown ownership or source timestamp": "unknown_identity",
    "active session protected": "active_session",
    "explicit original dependency": "dependency",
    "latest recovery point": "latest_recovery",
}


def _relative(path):
    # Validate as a portable vault key. No filesystem lookups per archive entry.
    return (isinstance(path, str) and path.lower().endswith(".md")
            and not any(c in path for c in ("\\", ":", "\0"))
            and all(part not in ("", ".", "..") and part.rstrip(". ") == part
                    for part in path.split("/")))


def _entries(memory):
    home = memory.state.parent
    path = safe_path(home, ArchiveIndex(home).path.name)
    if path.stat().st_size > _LIMIT:
        raise ValueError("Archive too large")
    with path.open("rb") as stream:
        raw = stream.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise ValueError("Archive changed during read")
    data = json.loads(raw.decode("utf-8-sig"))
    if (not isinstance(data, dict) or type(data.get("version")) is not int
            or data["version"] != 1 or not isinstance(data.get("vault"), str)
            or Path(data["vault"]) != memory.vault or not isinstance(data.get("entries"), dict)):
        raise ValueError("Unexpected archive")
    for key, item in data["entries"].items():
        if (not _relative(key) or not isinstance(item, dict)
                or not isinstance(item.get("project_key", ""), str)
                or not isinstance(item.get("archived", False), bool)
                or (item.get("merged_into") and not _relative(item["merged_into"]))):
            raise ValueError("Unexpected archive item")
    return data["entries"]


def _catalog(memory, entries):
    """Use a single SQLite snapshot. Never refresh the catalog or scan the vault."""
    records, sessions, links, dependencies = {}, defaultdict(list), set(), set()
    guides = {}
    sql = """SELECT c.path, c.note, c.version, c.stamp, a.id, a.decision, a.document,
                    CASE WHEN a.decision='accepted' AND a.scope='global'
                         AND c.path LIKE 'engineering/cross-project-methods/%' THEN a.evidence END
             FROM memory_catalog_notes c LEFT JOIN admission_reviews a
             ON a.id=(SELECT max(id) FROM admission_reviews r WHERE r.path=c.path)"""
    for path, raw, version, stamp, review, decision, reviewed, evidence in memory.db.execute(sql):
        n = json.loads(raw)
        dependencies.update(_dependencies(n))
        if n["permalink"] in links:
            dependencies.add(n["permalink"])
        links.add(n["permalink"])
        item = entries.get(path)
        if not item:
            continue
        mtime, size = json.loads(stamp)[:2]
        if (item.get("catalog_version") != version or item.get("review") != review
                or item.get("mtime_ns") != mtime or item.get("size") != size or n["path"] != path):
            continue
        meta = n["meta"]
        kind = meta.get("type")
        if (evidence and kind == "guide" and meta.get("scope") == "global"
                and meta.get("status") == "accepted" and item.get("memory_scope") == "global"
                and not item.get("archived") and not item.get("merged_into") and reviewed == document(n)):
            proof = live_proof(json.loads(evidence), n["content"])
            if isinstance(proof, dict) and proof.get("current_spans"):
                guides[path] = proof
        if kind not in ("codex_session", "coding_session"):
            records[path] = "checkpoint_history" if kind == "checkpoint_history" else "snapshot_review"
            continue
        # A refreshed archive index may already point at a withdrawal. Neither
        # that snapshot nor a rewritten version can be a donor or a lesson.
        if review is not None and (decision not in ("history", "accepted", "reference")
                                   or reviewed != document(n)):
            records[path] = "catalog_unverified"
            continue
        agent, session = meta.get("agent"), meta.get("session_id")
        if not agent and meta.get("codex_session_id"):
            agent, session = "codex", meta["codex_session_id"]
        cwd = canonical_scope(meta.get("cwd"))
        if (not all(isinstance(v, str) and v.strip() for v in (agent, session))
                or not isinstance(meta.get("cwd"), str)
                or not (PurePosixPath(cwd).is_absolute() or PureWindowsPath(cwd).is_absolute())):
            records[path] = "unknown_identity"
            continue
        try:
            at = timestamp(n)
        except (ValueError, OverflowError, OSError):
            at = None
        if at is None:
            records[path] = "unknown_identity"
            continue
        project = item.get("project_key")
        if not project or item.get("memory_scope") != "project":
            records[path] = "unknown_identity"
            continue
        group = agent, session, cwd, project
        n.update(agent=agent, session=session, group=group, stamp=at)
        sessions[group].append(n)
        records[path] = n
    owner = Lifecycle(memory.vault, memory.state.parent)
    protected = owner.protections([n for group in sessions.values() for n in group],
                                  owner.load(), dependencies=dependencies)
    for group in sessions.values():
        group.sort(key=lambda n: (n["stamp"], n["path"]), reverse=True)
        _compare(group, entries)
    return records, sessions, protected, guides


_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)\s*$")
_FENCE = re.compile(r"^ {0,3}([~]{3,}|[\x60]{3,})")


def _paragraphs(lines):
    """Exact ATX section ancestry and paragraph text. Positions are body-relative."""
    headings, ancestry, buffer, fence = [], (), [], None
    for index, line in enumerate(lines, 1):
        if fence:
            buffer.append(line)
            if line.strip().rstrip(fence[0]) == "" and len(line.strip()) >= len(fence):
                fence = None
            continue
        heading = _HEADING.match(line)
        if heading or not line.strip():
            if buffer:
                yield index - len(buffer), (ancestry, "\n".join(buffer))
                buffer.clear()
            if heading and not (index == 1 and heading[1] == "#"):
                while headings and headings[-1][0] >= len(heading[1]):
                    headings.pop()
                headings.append((len(heading[1]), heading[2]))
                ancestry = tuple(title for _, title in headings)
            continue
        if not buffer and line.strip() in ("---", "***", "___"):
            continue
        marker = _FENCE.match(line)
        if marker:
            fence = marker[1]
        buffer.append(line)
    if buffer:
        yield len(lines) - len(buffer) + 1, (ancestry, "\n".join(buffer))


def _ordered_review(parts, postings):
    """Sparse longest common subsequence, separately for each later snapshot."""
    candidates = {}
    for line, key in parts:
        for doc, positions in postings.get(key, {}).items():
            ends, chains = candidates.setdefault(doc, ([], []))
            # Reverse order keeps one source occurrence from filling two slots.
            for pos in reversed(positions):
                k = bisect_left(ends, pos)
                link = (line, chains[k - 1] if k else None)
                if k == len(ends):
                    ends.append(pos)
                    chains.append(link)
                elif pos < ends[k]:
                    ends[k], chains[k] = pos, link
    matched, donor = set(), None
    if candidates:
        donor = max(candidates, key=lambda d: (len(candidates[d][0]), d))
        link = candidates[donor][1][-1]
        while link:
            matched.add(link[0])
            link = link[1]
    missing = [line for line, _ in parts if line not in matched]
    status = ("partial" if missing else "full") if matched else ("missing" if parts else "empty")
    return dict(status=status, compared_to=donor[1] if donor else None,
                matched_lines=sorted(matched), missing_lines=missing)


def _compare(group, entries):
    """Index each successor once. Equal-time or foreign versions cannot contribute."""
    if len(group) < 2:
        return
    line_index, postings = defaultdict(list), defaultdict(dict)
    indexed, layouts = set(), set()
    for _, cohort in groupby(group, key=lambda n: n["stamp"]):
        pending = []
        for note in cohort:
            path = note["path"]
            body = note["content"].strip("\r\n")
            lines = tuple(body.split("\n"))
            parts = list(_paragraphs(lines))
            pending.append((note, lines, parts))
            if not indexed or not entries[path].get("archived") or entries[path].get("archive_kind") != "snapshot":
                continue
            note["review"] = _ordered_review(parts, postings)
            if body.strip():
                # Find a whole line-aligned copy by probing its rarest line.
                pivot = min(range(len(lines)), key=lambda i: len(line_index.get(lines[i], ())))
                for donor, offset, other in line_index.get(lines[pivot], ()):
                    start = offset - pivot
                    if start >= 0 and other[start:start + len(lines)] == lines:
                        note["covered_by"] = donor
                        break
        for note, lines, parts in pending:
            if lines in indexed:
                continue
            indexed.add(lines)
            doc = note["stamp"], note["path"]
            for offset, line in enumerate(lines):
                line_index[line].append((note["path"], offset, lines))
            # A repeated layout with the same ordered text already has a newer donor.
            sequence = tuple(key for _, key in parts)
            if sequence in layouts:
                continue
            layouts.add(sequence)
            for pos, (_, key) in enumerate(parts):
                postings[key].setdefault(doc, []).append(pos)


def _reason(path, kind, entries, records, sessions, protected):
    if kind == "merged":
        return "merge_source", None
    if entries[path].get("managed_page"):
        return "derived_page", None
    if entries[path].get("managed_observation"):
        return "derived_observation", None
    if kind != "snapshot":
        return kind + "_review", None
    note = records.get(path, "catalog_unverified")
    if isinstance(note, str):
        return note, None
    covered_by = note.get("covered_by")
    group = sessions[note["group"]]
    meta = note["meta"]
    if meta.get("session_active") or meta.get("active_session"):
        return "active_session", covered_by
    protection = protected.get(note["permalink"])
    if protection:
        return _PROTECTED.get(protection, "protected"), covered_by
    if group[0]["stamp"] == note["stamp"]:
        return "latest_recovery", None
    return ("reader_review_required" if covered_by else "not_covered"), covered_by


def report(memory, *, detail=False, on_inventory=None):
    """Count reasons without exposing project identifiers in maintenance output.

    'covered' counts contiguous whole bodies. 'metrics' compares non-template
    paragraphs against one later snapshot per source, including protected ones.
    Neither measure changes protection, review, or deletion eligibility.
    """
    if memory.session_scope is not None:
        raise PermissionError("Owner maintenance only")
    try:
        with memory.lock:
            entries = _entries(memory)
            catalog = _catalog(memory, entries)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, sqlite3.Error):
        return dict(available=False, reason="archive_unavailable", total=0, kinds={}, reasons={},
                    groups=0, covered=0, metrics={})
    kinds, reasons, groups = Counter(), Counter(), defaultdict(Counter)
    metrics = dict(full=0, partial=0, missing=0, empty=0, paragraphs=0, matched=0, unmatched=0)
    items = []
    covered = 0
    for path, item in sorted(entries.items()):
        if not (item.get("archived") or item.get("merged_into")):
            continue
        kind = "merged" if item.get("merged_into") else item.get("archive_kind")
        if kind not in ("merged", "snapshot", "stage", "project"):
            kind = "unknown"
        project = item.get("project_key", "")
        folder = PurePosixPath(path).parent.as_posix()
        reason, target = _reason(path, kind, entries, *catalog[:3])
        note = catalog[0].get(path)
        review = note.get("review") if kind == "snapshot" and isinstance(note, dict) else None
        if review:
            metrics[review["status"]] += 1
            metrics["matched"] += len(review["matched_lines"])
            metrics["unmatched"] += len(review["missing_lines"])
            metrics["paragraphs"] += len(review["matched_lines"]) + len(review["missing_lines"])
        kinds[kind] += 1
        reasons[reason] += 1
        groups[project, folder, kind][reason] += 1
        covered += target is not None
        if detail:
            items.append(dict(path=path, project_key=project, folder=folder, archive_kind=kind,
                              reason=reason, covered_by=target, review=review))
    result = dict(available=True, reason="ok", total=sum(kinds.values()), kinds=dict(kinds),
                  reasons=dict(reasons), groups=len(groups), covered=covered, metrics=metrics)
    if on_inventory is not None:
        on_inventory(entries, catalog)
    if detail:
        result["items"] = items
        result["folders"] = [
            dict(project_key=project, folder=folder, archive_kind=kind,
                 total=sum(counts.values()), reasons=dict(counts))
            for (project, folder, kind), counts in sorted(groups.items())
        ]
    return result
