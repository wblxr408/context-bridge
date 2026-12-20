"""Owner-only scope triage. A hint can never confer read or injection rights."""
from collections import Counter,defaultdict
import re
from admission import canonical_scope


def suggest(db, notes, view):
    aliases=defaultdict(set)
    for alias,project in db.execute("SELECT alias,identity FROM admission_scope_aliases"):
        if project.startswith("project:") and len(alias)>4:
            aliases[project].add(canonical_scope(alias).removesuffix(".git"))
    if not aliases:return {}
    sources=defaultdict(set)
    for n in notes:
        if view[n["path"]]["usable_as_current"] and n["scope"] in aliases:
            for label in (n["title"],n["permalink"]):
                sources[label].add(n["scope"])
    signals=Counter()
    for n in notes:
        row=view[n["path"]]
        if row["state"]!="unknown_scope" or n["_admission"]["decision"] in ("rejected","history","task_record","example"):
            continue
        body=n["content"].replace("\\","/").casefold()
        folders={re.sub(r"[-_ ]","",s.casefold()) for s in n["path"].split("/")[:-1]}
        evidence=defaultdict(set)
        for project,paths in aliases.items():
            tag=project.split(":",1)[1]
            if tag in folders:evidence[project].add("directory")
            if tag in n["title"].casefold():evidence[project].add("title")
            if any(re.search(r"(?<![a-z0-9_./-])"+re.escape(p)+r"(?:\.git)?(?=$|[^\w.-]|[\u3400-\u9fff])",body) for p in paths):
                evidence[project].add("repository")
        for link in re.findall(r"\[\[([^\]|]+)",n["content"]):
            for project in sources.get(link,()):evidence[project].add("reviewed_link")
        event=n["meta"].get("source_event") or n["meta"].get("memory_event")
        if isinstance(event,str):
            import sqlite3
            try:raw=db.execute("SELECT payload FROM jobs WHERE id=?",(event,)).fetchone()
            except sqlite3.OperationalError as error:
                if "no such table: jobs" not in str(error):raise
                raw=None
            if raw:
                import json
                cwd=canonical_scope(json.loads(raw[0]).get("cwd"))
                for project,paths in aliases.items():
                    if cwd in paths:evidence[project].add("source_workspace")
        if len(evidence)>1:
            row["scope_conflicts"]=sorted(evidence)
        elif evidence:
            project,reasons=next(iter(evidence.items()))
            if len(reasons)>=2 or "source_workspace" in reasons:
                row.update(scope_candidate=project,scope_basis=sorted(reasons))
                signals[project]+=1
    return dict(signals)
