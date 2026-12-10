"""Project-bound OpenRefine Reconciliation API v0.2. Result queries require a member identity."""

import json
from urllib.parse import parse_qs, unquote, urlsplit

from org_knowledge import fail, text
from vault_claims import norm


def batch(comparison, project, queries):
    if not isinstance(queries, dict) or not 1 <= len(queries) <= 16:
        fail(400, "每批可查询 1 到 16 个名称")
    comparison.load()
    choices = [s for s in comparison.index.values() if s["project"] == project]
    result = {}
    from org_fused_recall import tokens

    for name, req in queries.items():
        if not isinstance(req, dict):
            fail(400, "对齐查询无效")
        query = norm(text(req.get("query"), 400))
        limit = req.get("limit", 5)
        if type(limit) is not int or not 1 <= limit <= 30:
            fail(400, "候选数无效")
        if req.get("type", "statement") not in ("statement", ["statement"]):
            result[name] = {"result": []}
            continue
        props = req.get("properties", [])
        if (
            not isinstance(props, list)
            or len(props) > 8
            or any(not isinstance(p, dict) for p in props)
        ):
            fail(400, "属性条件无效")
        terms = set(tokens(query))
        ranked = []
        for s in choices:
            if any(
                p.get("pid") not in ("subject", "predicate", "value")
                or norm(p.get("v", "")) != norm(s[p["pid"]])
                for p in props
            ):
                continue
            quote = comparison.quote(s)
            labels = [norm(s[k]) for k in ("subject", "predicate", "title")] + [
                norm(quote)
            ]
            exact = query in labels
            words = set(tokens(" ".join(labels)))
            shared = terms & words
            if exact or shared:
                score = (
                    100.0
                    if exact
                    else round(
                        99 * len(shared) / max(1, (len(terms) * len(words)) ** 0.5), 2
                    )
                )
                ranked.append((score, s["id"], s["title"]))
        ranked.sort(key=lambda v: (-v[0], v[1]))
        exact_count = sum(score == 100 for score, _, _ in ranked)
        result[name] = {
            "result": [
                {
                    "id": str(i),
                    "name": title,
                    "score": score,
                    "match": score == 100 and exact_count == 1,
                    "type": [{"id": "statement", "name": "来源陈述"}],
                }
                for score, i, title in ranked[:limit]
            ]
        }
    return result


def handle(handler):
    from org_rules import RegistryError

    try:
        parsed = urlsplit(handler.path)
        project = text(unquote(parsed.path.removeprefix("/reconcile/")), 140)
        if "/" in project or handler.headers.get("Sec-Fetch-Site") == "cross-site":
            fail(403, "请从本机工作台或已配置的 OpenRefine 客户端访问")
        host = handler.headers["Host"]
        origin = handler.headers.get_all("Origin", [])
        if origin and origin != ["http://" + host]:
            fail(403, "对齐请求来源无效")
        if handler.command == "POST":
            sizes = handler.headers.get_all("Content-Length", [])
            if (
                handler.headers.get("Transfer-Encoding")
                or len(sizes) != 1
                or not sizes[0].isascii()
                or not sizes[0].isdecimal()
                or len(sizes[0]) > 5
                or int(sizes[0]) > 65536
            ):
                fail(400, "请求长度无效")
            if (
                handler.headers.get_content_type()
                != "application/x-www-form-urlencoded"
            ):
                fail(415, "需要 OpenRefine 表单")
            payload = handler.rfile.read(int(sizes[0])).decode()
        else:
            payload = parsed.query
        form = parse_qs(payload, max_num_fields=6)
        if not form and handler.command == "GET":
            root = f"http://{host}{parsed.path}/"
            return handler.reply(
                200,
                {
                    "versions": ["0.2"],
                    "name": "ContextRail · " + project,
                    "identifierSpace": root + "id/",
                    "schemaSpace": root + "schema/",
                    "defaultTypes": [{"id": "statement", "name": "来源陈述"}],
                },
            )
        if set(form) != {"queries"} or len(form["queries"]) != 1:
            fail(400, "需要 queries 参数")
        auth = handler.headers.get_all("Authorization", [])
        identity = None
        token = ""
        if len(auth) == 1 and auth[0].startswith("Bearer ") and auth[0][7:]:
            token = auth[0][7:]
        elif getattr(handler.server, "direct", False) and not auth:
            actors = handler.server.registry.list_local_actors()
            if not actors:
                fail(401, "没有可用的本机账户")
            # An omitted identity is the same default as the direct workbench; never accept an arbitrary actor name.
            ids = handler.headers.get_all("X-Bridge-Actor-Index", ["0"])
            if (
                len(ids) != 1
                or not ids[0].isascii()
                or not ids[0].isdecimal()
                or len(ids[0]) > 4
                or int(ids[0]) >= len(actors)
            ):
                fail(400, "本机身份无效")
            actor = actors[int(ids[0])]
            identity = (actor["team"], actor["member"])
        else:
            fail(401, "对齐查询需要成员身份")
        queries = json.loads(form["queries"][0])
        data = handler.server.registry.execute(
            token,
            "catalog-reconcile",
            {"project": project, "queries": queries},
            direct_identity=identity,
        )
        return handler.reply(200, data)
    except RegistryError as exc:
        return handler.reply(exc.status, {"error": str(exc)})
    except (ValueError, UnicodeError, RecursionError):
        return handler.reply(400, {"error": "对齐查询无效"})
