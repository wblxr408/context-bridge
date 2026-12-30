"""Activate only the selected Bridge runtime and optional knowledge context settings.

Uses the installed listener's maintenance lock and runtime backup. The context
receipt contains only managed additions and commands, never client credentials.
"""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import sys

import install
from deployment import CODEX_MEMORY_EVENTS, native_hooks
from runtime_deployment import activate, atomic_json, rollback, UpgradeFailure


def changes(before, after, kind=None):
    hooks=before.get("hooks",{})
    added={}
    replaced=[]
    verified=False
    for event,groups in after.get("hooks",{}).items():
        prior=deepcopy(hooks.get(event,[]))
        if event in (*CODEX_MEMORY_EVENTS,'PostToolUseFailure'):
            for old,new in zip(prior,groups):
                for hook,installed in zip(old.get("hooks",[]),new.get("hooks",[])):
                    if hook==installed:
                        continue
                    if not verified:
                        clients=(kind,) if kind in ('codex','claude') else ('codex','claude')
                        verified=any(native_hooks(before,install.PYTHON,install.SERVICE,client)==after
                                     for client in clients)
                        if not verified:
                            raise ValueError('Unrecognized Hook replacement')
                    keys=('command','commandWindows')
                    original={key:hook[key] for key in keys if key in hook}
                    selected={key:installed[key] for key in keys if key in installed}
                    replaced.append([event,original,selected])
                    hook.update(selected)
        if groups[:len(prior)]!=prior:
            raise ValueError("Only managed additions to context hooks can be deployed")
        if len(groups)>len(prior):
            added[event]={"new":event not in hooks,"entries":groups[len(prior):]}
    delta={"new":"hooks" not in before,"added":added}
    if replaced:
        delta["replaced"]=replaced
    if before.get("knowledge_context")!=after.get("knowledge_context"):
        delta["settings"]={"original":before.get("knowledge_context"),
                           "installed":after["knowledge_context"]}
    return delta


def undo(current,delta):
    result=deepcopy(current)
    if "settings" in delta:
        settings=delta["settings"]
        actual=result.get("knowledge_context")
        if actual not in (settings["installed"],settings["original"]):
            raise ValueError("Knowledge settings changed after installation")
        if settings["original"] is None:
            result.pop("knowledge_context",None)
        else:
            result["knowledge_context"]=settings["original"]
    hooks=result.get("hooks",{})
    for event,original,selected in delta.get("replaced",[]):
        # A concurrent insertion may have moved the original group. Roll back
        # only fields still owned by this receipt and retain later user edits.
        matches=[hook for group in hooks.get(event,[]) for hook in group.get("hooks",[])
                 if hook.get("type")=="command" and any(hook.get(k)==v for k,v in selected.items())]
        if len(matches)>1:
            raise ValueError('Cannot identify one installed Hook in '+event)
        if matches:
            hook=matches[0]
            for key,value in selected.items():
                if hook.get(key)==value:
                    if key in original:
                        hook[key]=original[key]
                    else:
                        hook.pop(key)
    # Historical receipts only recorded an index and platform alias.
    for event,i,j,command,installed in delta.get("windows",[]):
        groups=hooks.get(event,[])
        if i<len(groups) and j<len(groups[i].get("hooks",[])):
            hook=groups[i]["hooks"][j]
            if hook.get("command")==command and hook.get("commandWindows")==installed:
                hook.pop("commandWindows")
    for event,additions in delta["added"].items():
        present=hooks.get(event,[])
        for item in additions["entries"]:
            if item in present:
                present.remove(item)
        if additions["new"] and not present:
            hooks.pop(event,None)
    if delta["new"] and not hooks:
        result.pop("hooks",None)
    return result


def targets():
    return {"service":install.SERVICE/"config.json","codex":install.USER/".codex/hooks.json",
            "claude":install.USER/".claude/settings.json"}


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def withdraw_reviews(home,receipt):
    """Append the recorded reference decision only while our exact approval is current."""
    from contextlib import closing
    from datetime import datetime,timezone
    import sqlite3
    batch=load(receipt)
    if batch.get("method")!="scoped_consumer_evidence" or not isinstance(batch.get("reviews"),list):
        raise ValueError("Expected a technical review receipt")
    now=datetime.now(timezone.utc).isoformat()
    count=0
    # Operate only on the existing ledger. Never read paths or replacement
    # permissions from the receipt and never restore a full database snapshot.
    uri=(home/"state.sqlite").resolve().as_uri()+"?mode=rw"
    with closing(sqlite3.connect(uri,uri=True,timeout=15)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        for row in batch["reviews"]:
            count+=db.execute("""
                INSERT INTO admission_reviews(path,document,decision,scope,reason,evidence,reviewed_at)
                SELECT old.path,old.document,old.decision,old.scope,old.reason,old.evidence,?
                FROM admission_reviews old JOIN admission_reviews live
                  ON live.path=old.path AND live.document=old.document
                WHERE old.id=? AND old.decision='reference' AND live.id=? AND live.id>old.id
                  AND live.path=? AND live.decision='accepted' AND live.scope=?
                  AND json_extract(live.evidence,'$.review_method')=?
                  AND json_extract(live.evidence,'$.verified_at')=?
                  AND json_extract(live.evidence,'$.original_review_id')=old.id
                  AND live.id=(SELECT max(id) FROM admission_reviews WHERE path=live.path)
                """,(now,row["previous"],row["accepted"],row["path"],batch["scope"],
                     batch["method"],batch["reviewed_at"])).rowcount
    return {"withdrawn":count,"unchanged":len(batch["reviews"])-count}


def planned(settings, *, before=None):
    if before is None:
        before={key:load(path) for key,path in targets().items()}
    after={"service":{**before["service"],"knowledge_context":settings}}
    for kind in ("codex","claude"):
        after[kind]=native_hooks(before[kind],install.PYTHON,install.SERVICE,kind)
    return before,after


def write(before,after):
    applied=[]
    paths=targets()
    try:
        for key,path in paths.items():
            if before[key]==after[key]:
                continue
            if load(path)!=before[key]:
                raise ValueError("Configuration changed during deployment: "+key)
            atomic_json(path,after[key])
            applied.append(key)
    except BaseException:
        for key in reversed(applied):
            current=load(paths[key])
            if current==after[key]:
                atomic_json(paths[key],before[key])
        raise


def main():
    parser=argparse.ArgumentParser()
    op=parser.add_mutually_exclusive_group(required=True)
    op.add_argument("--apply",action="store_true",help="Read the host knowledge_context section from stdin")
    op.add_argument("--restore",type=Path,help="Revert this activation using its runtime receipt")
    op.add_argument("--withdraw-reviews",type=Path,help="Withdraw only still-current approvals from a review receipt")
    args=parser.parse_args()
    if args.withdraw_reviews:
        print(json.dumps(withdraw_reviews(install.SERVICE,args.withdraw_reviews)))
        return
    if args.restore:
        rollback(install.SERVICE,args.restore,validate_only=True)
        delta=load(args.restore.parent/"context-changes.json")
        before={key:load(path) for key,path in targets().items()}
        after={key:undo(value,delta[key]) for key,value in before.items()}
    else:
        settings=json.load(sys.stdin)
        if not isinstance(settings,dict):
            parser.error("A settings object is required")
        before={key:load(path) for key,path in targets().items()}
    previous,lock=install.quiesce(runtime_restore=args.restore)
    resume=True
    try:
        if args.restore:
            write(before,after)
            resume=False
            result=rollback(install.SERVICE,args.restore)
            resume=True
        else:
            try:
                # Do not rewrite any MCP packages, checkpoint skills, model files or ledger.
                result=activate(install.SERVICE,install.ROOT,managed=True)
            except UpgradeFailure as error:
                resume=error.recovered
                raise
            receipt=Path(result["receipt"])
            try:
                # Select commands from the staged runtime that actually built.
                # Keep the pre-lock configuration for write's conflict check.
                before,after=planned(settings,before=before)
                delta={key:changes(before[key],after[key],key) for key in before}
                atomic_json(receipt.parent/"context-changes.json",delta)
                write(before,after)
            except BaseException:
                resume=False
                rollback(install.SERVICE,receipt)
                resume=True
                raise
    finally:
        lock.close()
        if resume:
            install.resume_schedule(previous)
    print(json.dumps({**result,"events":{k:list(d["added"]) for k,d in delta.items()}},ensure_ascii=False))


if __name__=="__main__":
    main()
