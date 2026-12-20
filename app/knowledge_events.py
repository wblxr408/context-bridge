"""Translate native events to narrow, read-only retrieval requests, never executable input."""
from pathlib import PurePosixPath
import re

FILE = re.compile(r"(?:[\w.-]+/)*[\w.-]+\.(?:py|pyi|js|jsx|ts|tsx|rs|go|java|cs|cpp|toml|md|sql|yaml|yml|json)\b", re.I)
ERROR = re.compile(r"\b(?:E[A-Z_]*\d{2,6}|E[A-Z_]{3,32}|[A-Za-z]{2,42}(?:Error|Exception)|0x[0-9a-fA-F]{6,10})\b")
TOOLS = {"WebSearch", "web_search", "search_repositories", "search_code"}


def _files(paths):
    # Use basenames only, never file contents, patch hunks, inline programs or arguments.
    names = []
    for path in paths:
        name = PurePosixPath(path.strip().replace("\\","/")).name
        if name and len(name)<=120 and FILE.fullmatch(name) and name not in names:
            names.append(name)
    return names[:4]


def request(payload):
    event = payload.get("hook_event_name","UserPromptSubmit")
    tool = payload.get("tool_name")
    args = payload.get("tool_input")
    if event == "UserPromptSubmit":
        return payload.get("prompt"), None
    if not isinstance(tool,str) or not isinstance(args,dict):
        return None,None
    if event in {"PostToolUse","PostToolUseFailure"}:
        result = payload.get("tool_response")
        if event=="PostToolUseFailure":
            detail=payload.get("error")
        elif isinstance(result,dict) and (result.get("is_error") is True or
                type(result.get("exit_code")) is int and result["exit_code"] != 0):
            detail=result.get("stderr") or result.get("error")
        else:
            return None,None
        if isinstance(detail,str):
            errors = ERROR.findall(detail[-2048:])
            if errors:
                return errors[-1],"debug"
        return None,None
    if event!="PreToolUse":
        return None,None
    if tool.rsplit("__",1)[-1] in TOOLS:
        query=args.get("query")
        if isinstance(query,str) and query.strip():
            return query[:360],"research"
        return None,None
    command = args.get("command")
    if tool=="exec_command":command=args.get("cmd")
    if tool=="apply_patch":command=command or args.get("patch") or args.get("input")
    if tool == "apply_patch" and isinstance(command,str):
        names=_files(re.findall(r"(?m)^\*\*\* (?:Add|Update|Delete) File: (.+)$",command[:65536]))
        stage="code"
    elif tool in {"Read","Edit","Write","MultiEdit"} and isinstance(args.get("file_path"),str):
        names=_files([args["file_path"]])
        stage="read" if tool=="Read" else "code"
    elif tool in ("Bash","exec_command","shell_command","shell") and isinstance(command,str):
        # Ignore arbitrary shell scripts. Only recognized test runners or direct
        # read-only file commands are useful at the pre-tool stage.
        if len(command)>1024:return None,None
        command=command.strip().replace("\\","/")
        if any(c in command for c in (";","|","&","\n","\r","$","`",">","<")):return None,None
        if re.match(r"^(?:python(?:3)? -m )?(?:pytest|unittest|npm test|cargo test|go test)\b",command):
            return "运行测试 验收","verify"
        if not re.match(r"^(?:Get-Content|cat|type|head|tail)\s",command,re.I):
            return None,None
        names=_files(FILE.findall(command))
        stage="read"
    else:
        return None,None
    return (" OR ".join('"'+n+'"' for n in names) if names else None),stage


TOOL_EVENTS={"PreToolUse","PostToolUse","PostToolUseFailure"}
IDENTITY=("hook_event_name","tool_name","session_id","cwd","transcript_path","agent_id",
          "_native_hook_client","task_id","context_generation")


def for_transport(payload):
    """The local broker only needs the client identity and the extracted lookup."""
    if payload.get("hook_event_name") not in TOOL_EVENTS:
        return payload
    query,stage=request(payload)
    if not query:
        return None
    return {**{key:payload[key] for key in IDENTITY if key in payload},
            "_context_hint":[query,stage]}


def lookup(payload):
    # for_transport builds this private field after parsing the actual native
    # event. It is absent on the direct local reader.
    hint=payload.get("_context_hint")
    if ("tool_input" not in payload and payload.get("hook_event_name") in TOOL_EVENTS and
            isinstance(hint,list) and len(hint)==2 and isinstance(hint[0],str) and len(hint[0])<=600 and
            hint[1] in ("research","read","code","verify","debug")):
        return hint
    return request(payload)
