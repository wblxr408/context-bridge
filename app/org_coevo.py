"""Organization-facing CoEvo sessions over immutable WikiTrace runs."""

import random
import os

OPS = {
    "coevo_begin",
    "coevo_finish",
    "coevo_recall",
    "coevo_advance",
    "coevo_cancel",
    "coevo_history",
}


def run(c, op, d):
    import org_knowledge as k
    import org_model_budget

    try:
        from contextrail import coevo as alg, coevo_runtime as rt
    except ImportError:
        k.fail(503, "Install the ContextRail revision pinned in requirements.txt")
    from org_memory_runtime import chat, embedding
    route_url = os.getenv("CONTEXTRAIL_COEVO_MODEL_URL", "").rstrip("/")
    route_key = os.getenv("CONTEXTRAIL_COEVO_KEY")
    def model(role,prompt,payload):
        if os.environ.get("BRIDGE_MEMORY_MODEL") and os.environ.get("BRIDGE_MEMORY_MODEL_URL"):
            return chat(prompt,payload)
        name = os.getenv("CONTEXTRAIL_COEVO_" + role + "_MODEL") or os.getenv("CONTEXTRAIL_COEVO_MODEL")
        if route_url and name:
            return chat(prompt,payload,endpoint=(route_url,name,route_key))
        return None
    def embed(text):
        name = os.getenv("BRIDGE_MEMORY_EMBEDDING_MODEL")
        if name and os.getenv("BRIDGE_MEMORY_MODEL_URL"):
            return embedding(text,name)
        name = os.getenv("CONTEXTRAIL_COEVO_EMBEDDING_MODEL")
        if route_url and name:
            return embedding(text,name,endpoint=(route_url,route_key))
        return rt.offline_embed(text)
    if not hasattr(rt,"inference_backend"):
        k.fail(503,"Install the ContextRail shared inference adapter before running CoEvo")
    with rt.inference_backend(model,embed):
        return _run(c, op, d, alg, rt, k, delegated=org_model_budget.current.get() is not None)


def _run(c, op, d, alg, rt, k, *, delegated=False):
    history = c.all("coevo_state")
    g = history[-1]["graph"] if history else alg.empty()
    generation = len(history)
    if c.excluded:
        g["nodes"] = {i:v for i,v in g["nodes"].items() if i not in c.excluded}
        g["edges"] = [edge for edge in g["edges"] if not c.excluded.intersection(edge[:2])]

    def save():
        c.put("coevo_state", str(generation + 1), {"graph": g})

    opened = c.all("coevo_open")
    last = opened[-1] if opened else None
    pending = (
        last if last and c.get("coevo_close", last["event"], False) is None else None
    )
    if pending and op in {"coevo_finish", "coevo_begin"} and any(h["id"] in c.excluded for h in pending["hits"]):
        k.fail(409,"Exposed memory changed; cancel this interaction")
    if op in {"coevo_finish", "coevo_begin", "coevo_cancel"}:
        event = k.text(d.get("event"))
        closed = c.get("coevo_close", event, False)
        if closed:
            if closed["input"] == d:
                return closed["result"]
            k.fail(409, "Interaction already closed")
    if op == "coevo_cancel":
        if not pending or pending["event"] != event:
            k.fail(409, "Interaction is not open")
        result = {"cancelled": True}
        c.put("coevo_close", event, {"input": d, "result": result})
        return result
    if op in {"coevo_begin", "coevo_recall"}:
        if pending and op == "coevo_begin":
            if pending["input"] == d:
                return pending["result"]
            k.fail(409, "Finish or cancel the active interaction")
        query = k.text(d.get("query"), 4000)
        route, vectors = rt.route_for(query, d.get("route"))
        feature = vectors[0] if query == route["dense_queries"][0] else rt.embed(query)
        mean = alg.route_weight(g, route, feature)
        weight = (
            random.betavariate(20 * mean, 20 * (1 - mean))
            if op == "coevo_begin" and g["phase"] == "router"
            else mean
        )
        depth = k.num(d.get("k", 5))
        if depth > 32:
            k.fail(400, "Maximum exposure depth is 32")
        hits, info = alg.retrieve(
            g, route, vectors, depth, weight=weight, query_vector=feature
        )
        result = {
            "phase": g["phase"],
            "route": info,
            "entries": [
                {
                    "step": h["id"],
                    "channels": h["channels"],
                    "content": g["nodes"][h["id"]]["content"],
                    "outcome": c.get("raw", h["id"])["outcome"],
                }
                for h in hits
            ],
        }
        if op == "coevo_begin":
            c.put(
                "coevo_open",
                event,
                {
                    "event": event,
                    "input": d,
                    "result": result,
                    "route": route,
                    "feature": feature,
                    "weight": weight,
                    "hits": hits,
                },
            )
        return result
    if op == "coevo_advance":
        if pending:
            k.fail(409, "Finish or cancel the current interaction")
        alg.flush(g)
        g["phase"] = "router" if g["fixed"] or g["phase"] == "memory" else "memory"
        save()
        return {"phase": g["phase"]}
    if op == "coevo_history":
        if pending or history:
            k.fail(409, "Initialize conversational history in an empty scope")
        for t, step in enumerate(k.seq(d.get("steps"), 1, 1024)):
            raw = c.get("raw", k.text(step))
            if step in c.stale or not raw.get("task_case"):
                k.fail(409,"Only current tasks with a terminal report can seed the graph")
            meta, content = rt.make_meta(raw["result"], raw, t)
            alg.insert(g, step, meta, content=content, trajectory={"step": step})
            alg.link(g, step, rt.time_links(g, step), {"time"})
        g["fixed"] = d.get("fixed") is True
        g["phase"] = "router"
        save()
        return {"phase": "router", "steps": len(g["nodes"])}
    if not pending or pending["event"] != event:
        k.fail(409, "Begin this interaction before recording the outcome")
    if d.get("step") in c.excluded: k.fail(409,"Stale trace cannot reinforce a route")
    raw = c.get("raw", k.text(d.get("step")))
    if raw["step"] in c.stale or not raw.get("task_case"):
        k.fail(409,"This task cannot provide a current terminal observation")
    reward = d.get("reward")
    success = d.get("success")
    if not alg.numeric(reward) or not 0 <= reward <= 1 or type(success) is not bool:
        k.fail(400, "Invalid terminal observation")
    result = {"phase": g["phase"]}
    if g["phase"] == "router":
        alg.learn(g, pending["route"], pending["feature"], pending["weight"], reward)
    else:
        step = raw["step"]
        if step in g["nodes"]:
            k.fail(409, "This interaction already produced a memory")
        hits = pending["hits"]
        ids = [h["id"] for h in hits]
        trajectory = {
            "query": pending["input"]["query"],
            "exposed": ids,
            "answer": raw["result"],
            "reward": reward,
            "turns": raw["turns"],
        }
        meta, content = rt.make_meta(
            raw["result"], trajectory, d.get("time", generation), d.get("metadata")
        )
        q = sum(g["nodes"][i]["q"] for i in ids) / len(ids) if ids else 0.0
        utilities = d.get("utilities")
        if utilities is None and ids:
            obj = rt.model(
                "MEMORY",
                "Return utilities mapping every exposed id to a number in [0,1] for its contribution.",
                {
                    "trajectory": trajectory,
                    "memories": {i: g["nodes"][i]["content"] for i in ids},
                },
            )
            utilities = obj.get("utilities") if isinstance(obj, dict) else None
        result["td_updated"] = alg.credit(
            g, hits, utilities if ids else {}, reward, q, success
        )
        alg.insert(g, step, meta, q=q, content=content, trajectory=trajectory)
        alg.link(g, step, rt.time_links(g, step, d.get("previous")), {"time"})
        # Repairs can dispatch extra model calls outside a delegated interaction.
        if not delegated:
            rt.refresh(g, d.get("repairs"))
    save()
    c.put("coevo_close", event, {"input": d, "result": result})
    return result
