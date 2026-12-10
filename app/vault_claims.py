"""Compare source-backed catalog statements; judgments always bind two specific versions."""

from collections import defaultdict
from decimal import Decimal
import hashlib
import json
import re
import unicodedata

from org_knowledge import fail
from org_knowledge_engines import claim_lines, clashes

SCHEMA = """
CREATE TABLE IF NOT EXISTS vc_statements(
 id INTEGER PRIMARY KEY,team TEXT,key TEXT,revision INTEGER,position INTEGER,project TEXT,source TEXT,
 subject TEXT,predicate TEXT,value TEXT,qualifiers TEXT,kind TEXT,evidence INTEGER REFERENCES vc_content,
 anchor TEXT,line INTEGER,quote_start INTEGER NOT NULL,quote_length INTEGER NOT NULL,change_key BLOB,UNIQUE(team,key,revision,position),
 FOREIGN KEY(team,key,revision) REFERENCES vc_entries(team,key,revision));
CREATE INDEX IF NOT EXISTS vc_statement_topic ON vc_statements(team,project,predicate);
CREATE TABLE IF NOT EXISTS vc_pair_decisions(
 id INTEGER PRIMARY KEY,team TEXT,first INTEGER REFERENCES vc_statements,second INTEGER REFERENCES vc_statements,
 disposition TEXT,preferred INTEGER,reason TEXT,member TEXT,at TEXT);
CREATE INDEX IF NOT EXISTS vc_pair_latest ON vc_pair_decisions(team,first,second,id DESC);
"""

METRICS = {
    "f1": "F1",
    "准确率": "准确率",
    "accuracy": "准确率",
    "召回率": "召回率",
    "recall": "召回率",
    "精确率": "精确率",
    "precision": "精确率",
    "成功率": "成功率",
    "通过率": "通过率",
    "错误率": "错误率",
    "覆盖率": "覆盖率",
    "延迟": "延迟",
    "延时": "延迟",
    "latency": "延迟",
    "耗时": "耗时",
    "费用": "费用",
    "成本": "成本",
}
METRIC = r"(?:(?:pooled[\s_-]+)?(?:micro|macro)[\s_-]*)?(?:" + "|".join(METRICS) + r")"
NUMBER = r"(?P<number>[0-9]+(?:\.[0-9]+)?)\s*(?P<unit>%|％|ms|毫秒|秒|美元|元)"
AFTER = re.compile(
    r"(?P<label>"
    + METRIC
    + r")\s*(?:(?:提升|提高|达到|上升|降|约|是|为|到|至|[:：=])\s*)*"
    + NUMBER,
    re.I,
)
BEFORE = re.compile(NUMBER + r"\s*(?:的\s*)?(?P<label>" + METRIC + r")", re.I)
SENTENCES = re.compile(r"[^。！？；;\n]+[。！？；;]?")
CONDITIONS = {
    "版本": r"(?<![a-z0-9])v\s*\d+(?:\.\d+)*",
    "图数": r"\d+\s*(?:张\s*)?图",
    "步数": r"\d+\s*步",
    "样本数": r"\d+\s*(?:个)?样本",
    "划分": r"独立测试集|独立测试|开发集|验证集|训练集|测试集",
    "统计": r"(?:pooled[\s_-]+)?(?:micro|macro)[\s_-]*f1",
    "期间": r"\d{4}[-年]\d{1,2}(?:[-月]\d{1,2}日?)?",
    "对象": r"本地筛选器|本地过滤器",
}


def norm(v):
    return " ".join(unicodedata.normalize("NFKC", str(v)).casefold().split())


def change_key(sentence):
    # Index a contrastive revision pair without storing another copy of its original sentence.
    raw = norm(sentence)
    edited = re.sub(
        r"\d+(?:\.\d+)?|[零一二两三四五六七八九十百千万]+(?=份|个|次|天|秒|张|步|行)|禁止|不得|必须|允许|无需|不再|不允许|不能|可以|不支持|支持|启用|禁用",
        "◊",
        raw,
    )
    clean = re.sub(r"[\s。！？；，、,.!;:?：]+", "", edited)
    if "◊" not in clean or len(clean.replace("◊", "")) < 7:
        return None
    return hashlib.sha256(clean.encode()).digest()


def qualifiers(sentence, title=""):
    result = {}
    for field, pat in CONDITIONS.items():
        hits = re.findall(pat, sentence, re.I) or re.findall(pat, title, re.I)
        vals = sorted(
            {norm(v).replace(" ", "").replace("张", "").replace("_", "-") for v in hits}
        )
        if vals:
            result[field] = " / ".join(vals)
    if "对象" not in result:
        # An explicitly named legacy baseline is a different target from a named current implementation.
        legacy = re.search(
            r"(?:旧(?:版)?|原版|legacy\s*)\s*(v\s*\d+(?:\.\d+)*)",
            sentence + " " + title,
            re.I,
        )
        if legacy:
            result["对象"] = "旧" + norm(legacy[1]).replace(" ", "")
    return result


def declared(meta, body):
    rows = meta.get("catalog_statements", [])
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        if not all(
            isinstance(row.get(k), str) and row[k].strip()
            for k in ("subject", "predicate", "value", "quote")
        ):
            continue
        quote = row["quote"]
        ctx = row.get("qualifiers", {})
        if (
            quote not in body
            or norm(row["value"]) not in norm(quote)
            or not isinstance(ctx, dict)
        ):
            continue
        if any(
            not isinstance(k, str) or not isinstance(v, (str, int, float))
            for k, v in ctx.items()
        ):
            continue
        yield row["subject"], row["predicate"], row["value"], ctx, "declared", quote


def extract(data, meta, project, block):
    original = block["quote"]
    explicit = list(declared(meta, original))
    if explicit:
        yield from explicit
        return
    for match in SENTENCES.finditer(original):
        sentence = match.group().strip()
        if len(sentence) > 2000:
            # Retain the complete body and provenance. Unbounded log lines are not atomic claims.
            continue
        spans = []
        for pattern in (AFTER, BEFORE):
            for hit in pattern.finditer(sentence):
                if any(a < hit.end() and hit.start() < b for a, b in spans):
                    continue
                spans.append(hit.span())
                label = norm(hit["label"])
                prop = next(METRICS[k] for k in METRICS if label.endswith(k))
                unit = {"％": "%", "毫秒": "ms"}.get(hit["unit"], hit["unit"])
                amount = Decimal(hit["number"])
                if unit == "秒":
                    unit = "ms"
                    amount *= 1000
                value = format(amount, "f") + unit
                ctx = qualifiers(sentence, data["source_title"])
                ctx["单位"] = unit
                yield project, prop, value, ctx, "metric", sentence
        if not spans:
            observations = list(claim_lines(sentence))
            if not observations:
                yield project, "原文陈述", "", qualifiers(sentence), "free", sentence
            for topic, value, quote, kind, unit in observations:
                ctx = qualifiers(quote)
                if unit:
                    ctx["单位"] = unit
                yield project, topic, value, ctx, kind, quote


def index_card(db, store, team, key, revision, project, source, data, meta):
    if db.execute(
        "SELECT 1 FROM vc_statements WHERE team=? AND key=? AND revision=? LIMIT 1",
        (team, key, revision),
    ).fetchone():
        return
    unique = set()
    for block in data["evidence"]:
        if block["source"] != source:
            continue
        for subject, prop, value, ctx, kind, quote in extract(
            data, meta, project, block
        ):
            identity = (
                norm(subject),
                norm(prop),
                norm(value),
                json.dumps(ctx, sort_keys=True, ensure_ascii=False),
                quote,
            )
            if identity in unique:
                continue
            unique.add(identity)
            db.execute(
                """INSERT INTO vc_statements(team,key,revision,position,project,source,subject,
                predicate,value,qualifiers,kind,evidence,anchor,line,quote_start,quote_length,change_key)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    team,
                    key,
                    revision,
                    len(unique),
                    project,
                    source,
                    subject,
                    norm(prop),
                    value,
                    identity[3],
                    kind,
                    store.text_id(block["quote"]),
                    block["anchor"],
                    block.get("line"),
                    block["quote"].index(quote),
                    len(quote),
                    change_key(quote),
                ),
            )


def compare(a, b, confirmed=False):
    if norm(a["subject"]) != norm(b["subject"]) and not confirmed:
        return "unconfirmed_entity"
    x, y = a["qualifiers"], b["qualifiers"]
    if any(norm(x[k]) != norm(y[k]) for k in x.keys() & y.keys()):
        return "different_context"
    if x.keys() != y.keys():
        return "insufficient"
    if a["kind"] == "metric" or b["kind"] == "metric":
        if not (
            {"版本", "对象"} & x.keys()
            and {"图数", "步数", "样本数", "划分", "期间"} & x.keys()
        ):
            return "insufficient"
    if a["kind"] == "free" or b["kind"] == "free":
        same = all(
            a.get(k) == b.get(k) for k in ("evidence", "quote_start", "quote_length")
        )
        return "agreement" if same and a.get("evidence") else "insufficient"
    if norm(a["value"]) == norm(b["value"]):
        return "agreement"
    if a["kind"] == b["kind"] == "metric":
        av = re.match(r"\d+(?:\.\d+)?", a["value"])
        bv = re.match(r"\d+(?:\.\d+)?", b["value"])
        if av and bv:
            left, right = Decimal(av[0]), Decimal(bv[0])
            if left == right:
                return "agreement"
            coarse, fine = sorted((left, right), key=lambda n: -n.as_tuple().exponent)
            if (
                coarse.as_tuple().exponent != fine.as_tuple().exponent
                and abs(coarse - fine)
                <= Decimal(1).scaleb(coarse.as_tuple().exponent) / 2
            ):
                return "compatible_precision"
    if a["kind"] != b["kind"] or not clashes(a["value"], b["value"], a["kind"]):
        return "insufficient"
    return "contradiction"


class Comparison:
    def __init__(self, db, team, store, visible, authoritative):
        self.db, self.team, self.store = db, team, store
        self.visible, self.authoritative = visible, authoritative
        self.index = None

    def load(self):
        if self.index is not None:
            return
        self.index = {}
        self.by_entry = defaultdict(list)
        self.topics = defaultdict(list)
        self.variants = defaultdict(list)
        rows = self.db.execute(
            """SELECT s.*,e.data FROM vc_statements s JOIN vc_entries e USING(team,key,revision)
            WHERE s.team=? AND e.invalid_at IS NULL""",
            (self.team,),
        )
        for row in rows:
            data = json.loads(row["data"])
            if (
                data["state"] not in ("current", "candidate")
                or not self.visible(data)
                or not self.authoritative(data)
            ):
                continue
            item = dict(row)
            del item["data"]
            item["qualifiers"] = json.loads(item["qualifiers"])
            item["state"] = data["state"]
            item["title"] = data["source_title"]
            self.index[item["id"]] = item
            self.by_entry[item["key"], item["revision"]].append(item)
            self.topics[item["project"], item["predicate"]].append(item)
            if item["change_key"]:
                self.variants[item["project"], item["change_key"]].append(item)
        self.decisions = {}
        self.reviewed = defaultdict(set)
        self.aliases = defaultdict(set)
        for r in self.db.execute(
            "SELECT * FROM vc_pair_decisions WHERE team=? ORDER BY id", (self.team,)
        ):
            a, b = self.index.get(r["first"]), self.index.get(r["second"])
            if not a or not b:
                continue
            self.decisions[a["id"], b["id"]] = dict(r)
            self.reviewed[a["id"]].add(b["id"])
            self.reviewed[b["id"]].add(a["id"])
        for (left, right), d in self.decisions.items():
            if d["disposition"] == "same_subject":
                a, b = self.index[left], self.index[right]
                self.aliases[a["project"], norm(a["subject"])].add(norm(b["subject"]))
                self.aliases[b["project"], norm(b["subject"])].add(norm(a["subject"]))

    def pairs(self, key, revision):
        self.load()
        for a in self.by_entry[key, revision]:
            candidates = (
                {}
                if a["kind"] == "free"
                else {b["id"]: b for b in self.topics[a["project"], a["predicate"]]}
            )
            if a["change_key"]:
                candidates.update(
                    (b["id"], b)
                    for b in self.variants[a["project"], a["change_key"]]
                    if b["kind"] == "free" or a["kind"] == "free"
                )
            candidates.update((i, self.index[i]) for i in self.reviewed[a["id"]])
            for b in candidates.values():
                if b["source"] == a["source"]:
                    continue
                decision = self.decisions.get(tuple(sorted((a["id"], b["id"]))))
                action = decision["disposition"] if decision else None
                confirmed = (
                    norm(b["subject"]) in self.aliases[a["project"], norm(a["subject"])]
                )
                assessment = compare(a, b, confirmed=confirmed)
                if (
                    a["change_key"]
                    and a["change_key"] == b["change_key"]
                    and (a["kind"] == "free" or b["kind"] == "free")
                ):
                    if self.quote(a) == self.quote(b):
                        if decision is None:
                            continue
                        assessment = "agreement"
                    elif assessment == "insufficient":
                        assessment = "possible_change"
                if action in (
                    "different_context",
                    "insufficient",
                    "agreement",
                    "unrelated",
                ):
                    assessment = action
                yield a, b, assessment, decision

    def state(self, key, revision, default):
        if default not in ("current", "candidate"):
            return default
        result = default
        for a, b, assessment, decision in self.pairs(key, revision):
            if decision and decision["preferred"] is not None:
                if decision["preferred"] != a["id"]:
                    return "superseded_claim"
            elif (decision and decision["disposition"] == "insufficient") or (
                assessment == "contradiction" and a["state"] == b["state"] == "current"
            ):
                result = "needs_review"
        return result

    def quote(self, s):
        return self.store.decoded_text(s["evidence"])[
            s["quote_start"] : s["quote_start"] + s["quote_length"]
        ]

    def record(self, s):
        return {
            k: s[k]
            for k in (
                "id",
                "subject",
                "predicate",
                "value",
                "qualifiers",
                "source",
                "key",
                "revision",
                "project",
                "title",
                "anchor",
                "line",
            )
        } | {"quote": self.quote(s)}

    def report(self, key, revision, offset=0):
        self.load()
        if not self.by_entry[key, revision]:
            return self.historical_comparison(key, revision, offset)
        order = {
            "contradiction": 0,
            "different_context": 1,
            "agreement": 2,
            "compatible_precision": 2,
            "possible_change": 1,
            "insufficient": 3,
            "unconfirmed_entity": 4,
            "unrelated": 5,
        }
        rows = sorted(
            self.pairs(key, revision),
            key=lambda x: (order[x[2]], x[0]["id"], x[1]["id"]),
        )
        return {
            "total": len(rows),
            "offset": offset,
            "historical": False,
            "statements": [self.record(x) for x in self.by_entry[key, revision]],
            "matches": [
                {
                    "left": self.record(a),
                    "right": self.record(b),
                    "assessment": label,
                    "decision": (
                        {
                            k: d[k]
                            for k in (
                                "disposition",
                                "preferred",
                                "reason",
                                "member",
                                "at",
                            )
                        }
                        if d
                        else None
                    ),
                }
                for a, b, label, d in rows[offset : offset + 30]
            ],
        }

    def historical_comparison(self, key, revision, offset):
        row = self.db.execute(
            "SELECT valid_at,invalid_at FROM vc_entries WHERE (team,key,revision)=(?,?,?)",
            (self.team, key, revision),
        ).fetchone()
        if row is None or row["invalid_at"] is None:
            return self.history(key, revision, offset)
        # These are overlapping catalog observation intervals, not asserted business-effective dates.
        matches = self.history(key, revision, None)["matches"]
        seen = {(m["left"]["id"], m["right"]["id"]) for m in matches}
        lefts = self.db.execute(
            """SELECT s.*,e.data FROM vc_statements s JOIN vc_entries e USING(team,key,revision)
                                  WHERE (s.team,s.key,s.revision)=(?,?,?)""",
            (self.team, key, revision),
        )
        for left in lefts:
            a = dict(left)
            a["qualifiers"] = json.loads(a["qualifiers"])
            a["title"] = json.loads(a["data"])["source_title"]
            if a["kind"] == "free":
                continue
            peers = self.db.execute(
                """SELECT s.*,e.data FROM vc_statements s JOIN vc_entries e USING(team,key,revision)
                WHERE s.team=? AND s.project=? AND s.predicate=? AND s.source<>?
                  AND e.valid_at<? AND (e.invalid_at IS NULL OR e.invalid_at>?)""",
                (
                    self.team,
                    a["project"],
                    a["predicate"],
                    a["source"],
                    row["invalid_at"],
                    row["valid_at"],
                ),
            )
            for peer in peers:
                b = dict(peer)
                meta = json.loads(b["data"])
                if (a["id"], b["id"]) in seen or not self.visible(meta):
                    continue
                b["qualifiers"] = json.loads(b["qualifiers"])
                b["title"] = meta["source_title"]
                matches.append(
                    {
                        "left": self.record(a),
                        "right": self.record(b),
                        "assessment": compare(a, b),
                        "decision": None,
                    }
                )
        return {
            "historical": True,
            "total": len(matches),
            "matches": matches[offset : offset + 30],
            "offset": offset,
            "statements": [],
        }

    def history(self, key, revision, offset):
        rows = self.db.execute(
            """SELECT d.* FROM vc_pair_decisions d WHERE d.team=?
            AND (d.first IN (SELECT id FROM vc_statements WHERE (team,key,revision)=(?,?,?))
              OR d.second IN (SELECT id FROM vc_statements WHERE (team,key,revision)=(?,?,?)))
            ORDER BY d.id DESC""",
            (self.team, self.team, key, revision, self.team, key, revision),
        )
        matches = []
        for row in rows:
            sides = []
            for ident in (row["first"], row["second"]):
                hit = self.db.execute(
                    """SELECT s.*,e.data FROM vc_statements s JOIN vc_entries e
                    USING(team,key,revision) WHERE s.team=? AND s.id=?""",
                    (self.team, ident),
                ).fetchone()
                if not hit:
                    break
                data = json.loads(hit["data"])
                if not self.visible(data):
                    break
                s = dict(hit)
                s["qualifiers"] = json.loads(s["qualifiers"])
                s["title"] = data["source_title"]
                sides.append(s)
            if len(sides) != 2:
                continue
            a, b = sides
            if (b["key"], b["revision"]) == (key, revision):
                a, b = b, a
            matches.append(
                {
                    "left": self.record(a),
                    "right": self.record(b),
                    "assessment": compare(a, b),
                    "decision": {
                        k: row[k]
                        for k in ("disposition", "preferred", "reason", "member", "at")
                    },
                }
            )
        return {
            "historical": True,
            "total": len(matches),
            "matches": matches if offset is None else matches[offset : offset + 30],
            "offset": offset,
            "statements": [],
        }

    def related(self, key, revision, query):
        from org_fused_recall import tokens
        from vault_verification import classify, shared_sources

        self.load()
        own = self.by_entry[key, revision]
        if not own:
            return {"result": []}
        source = own[0]["source"]
        query = query or self.quote(own[0])[:1200]
        terms = set(tokens(norm(query)))
        sources = {
            ref: 1 / (1 + i)
            for i, ref in enumerate(shared_sources(query, own[0]["project"]))
        }
        left = max(own, key=lambda s: len(terms & set(tokens(norm(self.quote(s))))))
        ranked = []
        for row in self.index.values():
            if row["project"] != own[0]["project"] or row["source"] == source:
                continue
            quote = self.quote(row)
            words = set(tokens(norm(quote + " " + row["subject"] + " " + row["title"])))
            both = terms & words
            if both or row["source"] in sources:
                lexical = len(both) / max(1, (len(words) * len(terms)) ** 0.5)
                score = max(lexical, sources.get(row["source"], 0) * 0.8)
                ranked.append((score, row["id"], row, quote))
        candidates = []
        counts = defaultdict(int)
        for item in sorted(ranked, key=lambda x: (-x[0], x[1])):
            ref = item[2]["source"]
            if counts[ref] < 2:
                candidates.append(item)
                counts[ref] += 1
            if len(candidates) == 8:
                break
        evidence = [x[3] for x in candidates]
        scores = classify(query, evidence) if candidates else []
        results = []
        for (similarity, _, row, quote), nli in zip(candidates, scores):
            # Reconciliation candidate contract: stable ID, human-readable name, score and match judgment.
            exact = norm(query) == norm(quote)
            results.append(
                {
                    "id": str(row["id"]),
                    "name": row["title"],
                    "score": round(similarity * 100, 2),
                    "match": exact,
                    "type": [{"id": "statement", "name": "来源陈述"}],
                    "statement": self.record(row),
                    "inference": nli,
                }
            )
        return {"result": results, "query": query, "left": self.record(left)}

    def resolve(self, p, member, role, at):
        from org_knowledge import shape, text, enum, num

        shape(p, "left right disposition reason")
        if role != "reviewer":
            fail(403, "需要项目审核人")
        self.load()
        a, b = (self.index.get(num(p[k])) for k in ("left", "right"))
        if not a or not b:
            fail(404, "找不到当前可读陈述")
        if (
            a["source"] == b["source"]
            or a["project"] != b["project"]
            or (
                a["predicate"] != b["predicate"]
                and "free" not in (a["kind"], b["kind"])
            )
        ):
            fail(409, "请选择同一项目和属性下的两个来源")
        for item in (a, b):
            raw = self.db.execute(
                "SELECT data FROM vc_entries WHERE team=? AND key=? AND revision=?",
                (self.team, item["key"], item["revision"]),
            ).fetchone()
            if not self.visible(json.loads(raw[0]), "review"):
                fail(403, "缺少来源复核权限")
        action = enum(
            p["disposition"],
            {
                "same_subject",
                "different_context",
                "agreement",
                "unrelated",
                "insufficient",
                "prefer_left",
                "prefer_right",
                "reopen",
            },
        )
        reason = text(p["reason"], 2000)
        preferred = {"prefer_left": a["id"], "prefer_right": b["id"]}.get(action)
        disposition = "preferred" if preferred is not None else action
        pair = tuple(sorted((a["id"], b["id"])))
        old = self.decisions.get(pair)
        if not old or (old["disposition"], old["preferred"], old["reason"]) != (
            disposition,
            preferred,
            reason,
        ):
            self.db.execute(
                """INSERT INTO vc_pair_decisions(team,first,second,disposition,preferred,reason,member,at)
                VALUES(?,?,?,?,?,?,?,?)""",
                (self.team, *pair, disposition, preferred, reason, member, at),
            )
        return {"disposition": disposition, "preferred": preferred}
