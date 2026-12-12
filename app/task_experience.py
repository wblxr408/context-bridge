"""Common extractive evidence and terminal task contract used by both capture owners."""

import re
import json


def paragraphs(content):
    if isinstance(content, list):
        return [
            p
            for part in content
            if isinstance(part, dict)
            and part.get("type") in {"text", "output_text", "input_text"}
            for p in paragraphs(part.get("text"))
        ]
    if not isinstance(content, str):
        return []
    return [p.strip() for p in re.split(r"\r?\n[ \t]*\r?\n", content) if p.strip()]


def exact_quote(content, quote):
    if not isinstance(quote, str) or quote not in paragraphs(content):
        raise ValueError(
            "Evidence must be a complete verbatim paragraph of the cited source"
        )
    return quote


def terminal_case(record, context, marker):
    event = record.get("payload") if isinstance(record.get("payload"), dict) else record
    task_id = event.get("task_id") or context.get("task_id") or marker
    status = event.get("outcome") or event.get("status")
    terminal = {
        "success": "success",
        "succeeded": "success",
        "failure": "failure",
        "failed": "failure",
    }
    # An end-of-turn marker or a successful tool call alone does not attest the task outcome.
    if event.get("type") in {
        "task_complete",
        "turn_complete",
        "task_failed",
        "task_result",
        "result",
    }:
        if event.get("type") == "task_failed" or event.get("is_error") is True:
            status = "failure"
        elif event.get("type") == "result" and event.get("subtype") == "success":
            status = "success"
        if isinstance(status, str) and status.casefold() in terminal:
            return {
                "id": str(task_id),
                "outcome": terminal[status.casefold()],
                "outcome_source": "native_task_status",
            }
    return {"id": str(task_id), "outcome": "unknown", "outcome_source": "unconfirmed"}


def require_outcome(case):
    if (
        not isinstance(case, dict)
        or not case.get("id")
        or case.get("outcome") not in {"success", "failure"}
        or case.get("outcome_source")
        not in {"native_task_status", "member_terminal_report"}
    ):
        raise ValueError(
            "Experience requires an identified task with a terminal outcome"
        )
    return case["outcome"]


def anchored_item(turns,turn,quote,fields):
    if type(turn) is not int or not 1<=turn<=len(turns):
        raise ValueError("Citation is outside the original task")
    exact_quote(turns[turn-1].get("content"),quote)
    return {**fields,"turn":turn,"quote":quote,"authority":"derived_candidate"}


def extract_result(raw):
    require_outcome(raw.get("task_case"))
    for turn,item in enumerate(raw["turns"],1):
        if raw["result"] not in paragraphs(item.get("content")):
            continue
        quote=raw["result"]
        return {"analysis":[{"turn":turn,"quote":quote,"claim":quote}],
                "insights":[{"turn":turn,"quote":quote,"title":raw["task"],"guideline":quote,"applicability":raw["task"]}]}
    return {"analysis":[],"insights":[]}


def retain_turn(db, client, session, event, payload):
    case = payload.get("task_case")
    if not case or not case.get("id") or not session or not payload.get("cwd"):
        return
    db.execute("""CREATE TABLE IF NOT EXISTS memory_task_turns(workspace TEXT,client TEXT,session TEXT,task TEXT,
        event TEXT PRIMARY KEY,outcome TEXT,authority TEXT,question TEXT,answer TEXT)""")
    db.execute(
        """INSERT OR IGNORE INTO memory_task_turns VALUES(?,?,?,?,?,?,?,?,?)""",
        (
            payload["cwd"],
            client,
            session,
            case["id"],
            event,
            case["outcome"],
            case["outcome_source"],
            payload.get("user", ""),
            payload.get("final", ""),
        ),
    )


def bind_terminal_outcome(db,event,job_id,case):
    """Attach a later task receipt to its existing message without republishing it."""
    if case.get('outcome') not in {'success','failure'} or not job_id:return
    row=db.execute('SELECT state,error,payload FROM jobs WHERE id=?',(job_id,)).fetchone()
    if not row:return
    payload=json.loads(row['payload'])
    if payload.get('task_case',{}).get('outcome') in {'success','failure'}:return
    payload['task_case']=case
    db.execute('UPDATE jobs SET payload=? WHERE id=?',(json.dumps(payload,ensure_ascii=False),job_id))
    if payload.get('cwd') and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_task_turns'").fetchone():
        db.execute("UPDATE memory_task_turns SET task=?,outcome=?,authority=? WHERE event=? AND outcome='unknown'",
                   (case['id'],case['outcome'],case['outcome_source'],event))
    if row['state']=='filtered' and row['error']=='task_outcome_unconfirmed':
        db.execute("DELETE FROM memory_job_triage WHERE job_id=?",(job_id,))
        db.execute("UPDATE jobs SET state='queued',available=0,error=NULL WHERE id=?",(job_id,))


def task_turns(db,event):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_task_turns'").fetchone():
        return []
    return db.execute("""SELECT t.event,t.question,t.answer FROM memory_task_turns t JOIN memory_task_turns last
        USING(workspace,client,session,task) WHERE last.event=? AND t.rowid<=last.rowid ORDER BY t.rowid""",(event,)).fetchall()


def task_payload(db,event,payload):
    if payload.get("task_case",{}).get("outcome") not in {"success","failure"}:
        return payload
    turns=task_turns(db,event)
    if len(turns)<2:return payload
    return {**payload,"user":"\n\n".join(q for _,q,_ in turns if q),
            "final":"\n\n".join(a for _,_,a in turns if a)}


def retain_claim(db, event, item, source):
    turns=task_turns(db,event)
    if turns:
        origins={origin for origin,q,a in turns for proof in item["evidence"] if proof["quote"]==item["value"]
                 and item["value"] in paragraphs(q if proof["source"]=="user" else a)}
        if len(origins)!=1:
            return
        event=next(iter(origins))
    db.execute(
        """CREATE TABLE IF NOT EXISTS memory_task_claims(event TEXT,source TEXT,body TEXT,PRIMARY KEY(event,source))"""
    )
    db.execute(
        "INSERT OR REPLACE INTO memory_task_claims VALUES(?,?,?)",
        (event, source, json.dumps(item, ensure_ascii=False)),
    )


def closed_cases(db):
    tables = {
        r[0]
        for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('memory_task_claims','memory_task_turns')"
        )
    }
    if "memory_task_turns" not in tables:
        return
    groups = db.execute("""SELECT workspace,client,session,task FROM memory_task_turns GROUP BY workspace,client,session,task
        HAVING count(DISTINCT CASE WHEN outcome IN ('success','failure') AND authority='native_task_status' THEN outcome END)=1""")
    for key in groups:
        turns = []
        items = []
        terminal = None
        for event, outcome, authority, question, answer in db.execute(
            """SELECT event,outcome,authority,question,answer FROM memory_task_turns
                WHERE workspace=? AND client=? AND session=? AND task=? ORDER BY rowid""",
            tuple(key),
        ):
            turns.extend(
                [
                    {"role": "user", "content": question, "event": event},
                    {"role": "assistant", "content": answer, "event": event},
                ]
            )
            if outcome in {"success", "failure"} and authority == "native_task_status":
                terminal = (event, outcome, answer)
            if "memory_task_claims" not in tables:
                continue
            for source, body in db.execute(
                "SELECT source,body FROM memory_task_claims WHERE event=? ORDER BY source",
                (event,),
            ):
                claim = json.loads(body)
                for evidence in claim["evidence"]:
                    if evidence["quote"] != claim["value"]:
                        continue
                    turn = len(turns) - (1 if evidence["source"] == "user" else 0)
                    exact_quote(turns[turn - 1]["content"], evidence["quote"])
                    items.append(
                        {
                            "title": claim["title"],
                            "guideline": claim["value"],
                            "applicability": claim["limitations"],
                            "turn": turn,
                            "quote": evidence["quote"],
                            "source": source,
                        }
                    )
                    break
        if terminal:
            yield {
                "workspace": key[0],
                "identity": list(key),
                "task": turns[0]["content"],
                "outcome": terminal[1],
                "event": terminal[0],
                "result": terminal[2],
                "turns": turns,
                "insights": items,
            }
