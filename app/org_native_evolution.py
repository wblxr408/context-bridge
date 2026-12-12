"""Isolated execution of upstream EvolveLab providers and generated descendants."""

import json
import os

import subprocess
import threading
import time
import uuid

import memory_evolution as evo

PROVIDERS = (
    "agent_kb",
    "skillweaver",
    "mobilee",
    "expel",
    "lightweight_memory",
    "cerebra_fusion_memory",
    "voyager",
    "dilu",
    "generative",
    "memp",
    "dynamic_cheatsheet",
    "agent_workflow_memory",
    "evolver",
)
OPS = {"native_catalog", "native_read", "native_write", "native_tool", "native_evolve"}
SOURCE_LIMIT = 96000


def worker(provider, rows, queries, *, snapshot=None, save=False):
    import org_knowledge as k
    from org_memory_runtime import completion
    from org_rules import RegistryError

    image = os.environ.get("BRIDGE_MEMORY_IMAGE", "context-bridge-memevolve:6035d56")
    label = "bridge-memory-" + uuid.uuid4().hex
    argv = [
        "docker",
        "run",
        "--pull=never",
        "--rm",
        "-i",
        "--name",
        label,
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=65534:65534",
        "--cpus=2",
        "--pids-limit=256",
        "--memory=4g",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,size=1024m,mode=1777",
        image,
    ]
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        k.fail(503, "Docker is required for native EvolveLab providers")

    def stop():
        proc.kill()
        try:
            subprocess.run(
                ["docker", "rm", "-f", label], capture_output=True, timeout=10
            )
        except (OSError, subprocess.TimeoutExpired):
            pass

    timer = threading.Timer(600, stop)
    timer.daemon = True
    timer.start()
    usage = {"model_calls": 0, "input_tokens": 0, "output_tokens": 0}

    def send(obj):
        raw = (json.dumps(obj, ensure_ascii=False, allow_nan=False) + "\n").encode()
        if len(raw) > 16 * 1024 * 1024:
            k.fail(413, "Native request exceeds 16 MiB")
        proc.stdin.write(raw)
        proc.stdin.flush()

    try:
        send(
            {
                **provider,
                "rows": rows,
                "queries": queries,
                "snapshot": snapshot,
                "save": save,
            }
        )
        while True:
            limit = 16 * 1024 * 1024 if save else 1024 * 1024
            line = proc.stdout.readline(limit + 1)
            if not line:
                k.fail(
                    503,
                    "Native provider exited without a result. Build the configured worker image.",
                )
            if len(line) > limit:
                k.fail(502, "Oversized native provider response")
            frame = json.loads(line)
            if not isinstance(frame, dict):
                raise ValueError()
            if "error" in frame:
                k.fail(422, "Native provider failed: " + str(frame["error"])[:1000])
            if "result" in frame:
                payload = frame["result"]
                if (
                    not isinstance(payload, dict)
                    or payload.get("ingested") != len(rows)
                    or not isinstance(payload.get("responses"), list)
                    or len(payload["responses"]) != len(queries)
                    or any(
                        not isinstance(result, list)
                        or any(
                            not isinstance(m, dict) or "content" not in m
                            for m in result
                        )
                        for result in payload["responses"]
                    )
                ):
                    raise ValueError()
                return {**payload, "usage": usage}
            messages = frame.get("messages")
            if (
                frame.get("request") != "model"
                or not isinstance(messages, list)
                or len(messages) > 128
                or any(
                    not isinstance(m, dict)
                    or m.get("role") not in {"user", "system", "assistant"}
                    or set(m) - {"role", "content"}
                    for m in messages
                )
            ):
                raise ValueError()
            if len(line) > 131072 or usage["model_calls"] >= 128:
                k.fail(422, "Native request exceeds the model-call limit")
            temp = frame.get("temperature", 0)
            content, counts = completion(
                messages,
                structured=False,
                temperature=temp
                if type(temp) in (int, float) and 0 <= temp <= 2
                else 0,
            )
            usage["model_calls"] += 1
            usage["input_tokens"] += counts.get("prompt_tokens", 0)
            usage["output_tokens"] += counts.get("completion_tokens", 0)
            send({"content": content})
    except RegistryError:
        raise
    except (BrokenPipeError, ValueError, UnicodeError):
        k.fail(502, "Invalid native memory protocol response")
    finally:
        timer.cancel()
        try:
            proc.stdin.close()
        except BrokenPipeError:
            pass
        proc.stdout.close()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            stop()


def diagnose(parent, rows, cases):
    from org_memory_runtime import chat

    observed = worker(parent, rows, [{"query": c["query"]} for c in cases])
    traces = [
        {
            "query": case["query"],
            "desired": case.get("expected_answers", case["relevant"]),
            "returned": result,
        }
        for case, result in zip(cases, observed["responses"])
    ]
    feedback = worker({"analyze": True}, rows, [])["feedback"]
    return chat(
        "Analyze memory encoding, storage, retrieval and management failures. Return JSON with diagnosis and design directions.",
        {"parent": parent, "traces": traces, "feedback": feedback},
    )


def generate(parent, report, count):
    import org_knowledge as k
    from org_rules import RegistryError

    candidates = []
    inherited = parent.get("ancestors", []) + (
        [parent["configuration"]] if "configuration" in parent else []
    )
    for position in range(count):
        design = {
            "diagnosis": report,
            "already_proposed": [p["provider"] for p in candidates],
        }
        try:
            result = worker(
                {
                    **parent,
                    "design": design,
                    "creativity": (position + 1) / (count + 1),
                },
                [],
                [],
            )
        except RegistryError as exc:
            if exc.status == 422:
                continue
            raise
        cfg = result.get("configuration")
        if not isinstance(cfg, dict):
            continue
        info = cfg.get("memory_type_info", {})
        code = cfg.get("provider_code", {})
        names = [
            info.get("enum_name"),
            info.get("enum_value"),
            code.get("class_name"),
            code.get("module_name"),
        ]
        if any(not isinstance(name, str) or not name.isidentifier() for name in names):
            continue
        if not isinstance(code.get("code"), str) or len(code["code"]) > SOURCE_LIMIT:
            continue
        candidates.append(
            {
                "provider": info["enum_value"],
                "configuration": cfg,
                "ancestors": inherited,
            }
        )
    if not candidates:
        k.fail(422, "MemEvolve could not generate an executable descendant")
    return candidates


def score(provider, rows, cases):
    from org_memory_runtime import chat
    import org_knowledge as k

    start = time.monotonic()
    observed = worker(provider, rows, [{"query": c["query"]} for c in cases])
    scores = []
    details = []
    catalog = {r["step"]: r["task"] for r in rows}
    for c, memories in zip(cases, observed["responses"]):
        if c.get("expected_answers"):
            from org_memory_runtime import completion

            messages = [
                {
                    "role": "system",
                    "content": "Complete the organizational task using the supplied memory. Return the final answer only.",
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "task": c["query"],
                            "context": c.get("context", ""),
                            "memories": memories,
                        },
                        ensure_ascii=False,
                    ),
                },
            ]
            answer, usage = completion(messages, structured=False)

            def normalized(text):
                return " ".join(text.casefold().split())

            success = normalized(answer) in {
                normalized(a) for a in c["expected_answers"]
            }
            scores.append(float(success))
            details.append({"event": c["event"], "answer": answer, "success": success})
            observed["usage"]["input_tokens"] += usage.get("prompt_tokens", 0)
            observed["usage"]["output_tokens"] += usage.get("completion_tokens", 0)
            continue
        # The evaluator compares against member feedback only after resolving the returned guidance.
        obj = (
            chat(
                "Resolve the supplied memories to the source tasks they actually represent, ordered by usefulness for this query. Return an array under steps. Return [] for no useful source.",
                {"query": c["query"], "memories": memories, "catalog": catalog},
            )
            if memories
            else {"steps": []}
        )
        ids = obj.get("steps") if isinstance(obj, dict) else None
        if not isinstance(ids, list) or any(
            not isinstance(s, str) or s not in catalog for s in ids
        ):
            k.fail(502, "Invalid source resolution")
        unique = list(dict.fromkeys(ids))
        scores.append(
            sum((1 / (pos + 1)) for pos, i in enumerate(unique) if i in c["relevant"])
            / sum(1 / (p + 1) for p in range(len(c["relevant"])))
        )
        details.append({"event": c["event"], "resolved": unique})
    return {
        "id": evo.ident(provider),
        "quality": sum(scores) / len(scores),
        "elapsed": time.monotonic() - start,
        "tokens": sum(observed["usage"][s] for s in ("input_tokens", "output_tokens")),
        "details": details,
    }


def pareto(scores):
    def cost(s):
        return -s["quality"], s["tokens"], s["elapsed"]

    def dominated(s):
        return any(
            cost(t) != cost(s) and all(a <= b for a, b in zip(cost(t), cost(s)))
            for t in scores
        )

    return sorted(scores, key=lambda s: (dominated(s), cost(s), s["id"]))


def execute(c, op, d):
    import org_knowledge as k

    history = c.all("native_generation")
    parent = c.program("native_generation", {"provider": k.enum(os.environ.get("BRIDGE_ORG_BASE_PROVIDER","agent_kb"), PROVIDERS)})
    if op == "native_catalog":
        return {
            "providers": list(PROVIDERS),
            "active": parent["provider"],
            "generations": [
                {key: h[key] for key in ("generation", "parent", "winner", "scores")}
                for h in history
            ],
        }
    rows = [r for r in c.all("raw") if r["step"] not in c.stale and r.get("task_case")]
    if op in ("native_read", "native_write", "native_tool"):
        if "generation" in d:
            gen = k.num(d["generation"])
            if gen != c.active.get("native_generation", 0):
                k.fail(404, "Native generation unavailable")
            parent = c.get("native_generation", str(gen))["program"]
        if "provider" in d:
            parent = {"provider": k.enum(d["provider"], PROVIDERS)}
        key = "native_bank_" + evo.ident(parent) + (f"_r{c.epoch}" if c.epoch else "")
        request_id = None
        if op == "native_write" and "query" in d:
            request_id = k.text(d.get("event"))
            receipt = c.get(key + "_event", request_id, False)
            if receipt:
                if receipt["input"] != d:
                    k.fail(409, "Conflicting native provider event")
                return receipt["result"]
        state = c.all(key)
        offset = state[-1]["consumed"] if state else 0
        snapshot = state[-1]["snapshot"] if state else None
        queries = []
        if op in ("native_read", "native_tool") or "query" in d:
            queries = [
                {
                    "query": k.text(d.get("query"), 4000),
                    "status": k.enum(d.get("status", "begin"), {"begin", "in"}),
                    "context": k.text(d["context"], 16000) if d.get("context") else "",
                }
            ]
        if op == "native_tool":
            arguments = d.get("arguments", {})
            if not isinstance(arguments, dict):
                k.fail(400, "Tool arguments must be a JSON object")
            queries[0]["invoke"] = {"id": k.text(d.get("id")), "arguments": arguments}
        if op == "native_write" and offset == len(rows) and not queries:
            return {"provider": parent["provider"], "ingested": 0, "consumed": offset}
        result = worker(
            parent, rows[offset:], queries, snapshot=snapshot, save=op == "native_write"
        )
        if op == "native_write":
            archive = result.pop("snapshot", None)
            if not isinstance(archive, str):
                k.fail(502, "Missing provider snapshot")
            c.put(
                key, str(len(state) + 1), {"consumed": len(rows), "snapshot": archive}
            )
        output = {"provider": parent["provider"], "consumed": len(rows), **result}
        if request_id:
            c.put(key + "_event", request_id, {"input": d, "result": output})
        return output
    generation = k.num(d.get("generation"), 0)
    if generation != max((g["generation"] for g in history),default=0):
        k.fail(409, "Use the current native generation")
    generation = max(generation, c.generation_floor.get("native_generation", 0))
    cases = c.all("feedback")
    if len(cases) < 2:
        k.fail(409, "Native evolution requires at least two scoped retrieval outcomes")
    count = k.num(d.get("candidates", 3))
    if count > 8:
        k.fail(400, "Generate at most eight providers per generation")
    split = max(1, len(cases) // 2)
    diagnosis = diagnose(parent, rows, cases[:split])
    proposals = [parent] + generate(parent, diagnosis, count)
    programs = {evo.ident(p): p for p in proposals}
    scores = []
    failures = []
    from org_rules import RegistryError

    for i, p in list(programs.items()):
        try:
            scores.append(score(p, rows, cases[:split]))
        except RegistryError as exc:
            if exc.status != 422 or i == evo.ident(parent):
                raise
            failure = {"id": i, "error": str(exc)}
            failures.append(failure)
            if d.get("repair", True) is False:
                continue
            from org_memory_runtime import chat

            cfg = p["configuration"]
            original = cfg["provider_code"]
            fix = chat(
                "Repair the memory provider after this task failure. Keep its registered class and EvolveLab interfaces. Return the complete corrected Python module in the JSON string source.",
                {"provider": original, "error": str(exc), "diagnosis": diagnosis},
            )
            source = fix.get("source") if isinstance(fix, dict) else None
            if not isinstance(source, str) or not 0 < len(source) <= SOURCE_LIMIT:
                continue
            repaired = {
                **p,
                "configuration": {**cfg, "provider_code": {**original, "code": source}},
            }
            identity = evo.ident(repaired)
            if identity in programs:
                continue
            programs[identity] = repaired
            try:
                scores.append(score(repaired, rows, cases[:split]))
            except RegistryError as repair_error:
                if repair_error.status != 422:
                    raise
                failure["repair_error"] = str(repair_error)
            else:
                failure["repaired_as"] = identity
    if not any(s["id"] != evo.ident(parent) for s in scores):
        k.fail(422, "No descendant processed the recorded tasks")
    shortlisted = list(
        dict.fromkeys([s["id"] for s in pareto(scores)[:3]] + [evo.ident(parent)])
    )
    completed = []
    for i in shortlisted:
        try:
            completed.append(score(programs[i], rows, cases[split:]))
        except RegistryError as exc:
            if exc.status != 422 or i == evo.ident(parent):
                raise
            failures.append({"id": i, "stage": "final", "error": str(exc)})
    finalists = pareto(completed)
    winner = finalists[0]["id"]
    return c.put(
        "native_generation",
        str(generation + 1),
        {
            "generation": generation + 1,
            "parent": evo.ident(parent),
            "baseline": parent,
            "winner": winner,
            "diagnosis": diagnosis,
            "program": programs[winner],
            "candidates": list(programs.values()),
            "scores": scores,
            "failures": failures,
            "finalists": finalists,
            "evaluation_events": [case["event"] for case in cases],
            "holdout": completed,
        },
    )
