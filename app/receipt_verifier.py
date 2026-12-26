"""Context Bridge E1 handoff receipt verifier wired to MemoryRuntime + P4 NLI memo cache.

Bridges `contextrail.receipt_verify` (Stage 1 atomic claim decomposition + premise
windowing, Stage 2 deterministic guards, Stage 3 bidirectional NLI) onto Context
Bridge's CPU ONNX `mDeBERTa-v3-xnli` runtime and content-addressed SQLite/LRU
`NliMemoCache` (`app/claim_inference.py`).
"""

from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
from typing import Any

from canonical import canonical_path
from claim_inference import DEFAULT_MODEL_ID, NliMemoCache, REVISION, TEMPLATE_VERSION, predict


def _import_receipt_verify():
    try:
        from contextrail import receipt_verify
        return receipt_verify
    except ImportError:
        env_root = os.environ.get("CONTEXTRAIL_ROOT")
        if env_root:
            candidate = Path(env_root)
            if (candidate / "contextrail" / "receipt_verify.py").is_file() and str(candidate) not in sys.path:
                sys.path.insert(0, str(candidate))
                from contextrail import receipt_verify
                return receipt_verify
        raise


class RuntimeNliPredictor:
    """Adapter implementing ContextRail's `NliPredictor(premise, hypothesis)` over Context Bridge NLI + P4 cache.

    CRITICAL argument mapping:
      `claim_inference._infer_onnx(directory, claim, premises)` encodes `(premise, claim)`
      so `premise` -> `premises=[premise]` and `hypothesis` -> `claim=hypothesis`.
    """

    def __init__(
        self,
        memory=None,
        *,
        model_dir: str | Path | None = None,
        model_id: str = DEFAULT_MODEL_ID,
        template_version: str = TEMPLATE_VERSION,
        cache: NliMemoCache | None = None,
        infer_fn=None,
    ):
        self.memory = memory
        self.model_dir = (
            Path(model_dir)
            if model_dir is not None
            else (
                memory.state.parent / "models" / ("claim-nli-" + REVISION)
                if memory is not None and hasattr(memory, "state")
                else None
            )
        )
        self.model_id = model_id
        self.template_version = template_version
        self.cache = cache if cache is not None else getattr(memory, "_nli_cache", None)
        self.infer_fn = infer_fn
        self.last_cache_hit: bool | None = None
        self.calls: int = 0
        self.cache_hits: int = 0
        self.cache_misses: int = 0

    def __call__(self, premise: str, hypothesis: str) -> dict[str, float]:
        self.calls += 1
        before_hits = self.cache.stats()["hits"] if self.cache is not None else None
        if self.infer_fn is not None:
            scores = predict(
                self.model_dir or Path("."),
                hypothesis,
                [premise],
                cache=self.cache,
                model_id=self.model_id,
                template_version=self.template_version,
                infer_fn=self.infer_fn,
            )[0]
        elif self.memory is not None and hasattr(self.memory, "classify_evidence"):
            scores = self.memory.classify_evidence(hypothesis, [premise])[0]
        else:
            raise ValueError("Local NLI inference backend unavailable")

        if self.cache is not None and before_hits is not None:
            after_hits = self.cache.stats()["hits"]
            was_hit = after_hits > before_hits
            self.last_cache_hit = was_hit
            if was_hit:
                self.cache_hits += 1
            else:
                self.cache_misses += 1
        else:
            self.last_cache_hit = None
        return {
            "entailment": float(scores["entailment"]),
            "neutral": float(scores["neutral"]),
            "contradiction": float(scores["contradiction"]),
        }

    def stats(self) -> dict[str, int]:
        base = self.cache.stats() if self.cache is not None else {}
        return {
            "predictor_calls": self.calls,
            "predictor_cache_hits": self.cache_hits,
            "predictor_cache_misses": self.cache_misses,
            **base,
        }


def make_nli_predictor(
    memory=None,
    *,
    model_dir: str | Path | None = None,
    model_id: str = DEFAULT_MODEL_ID,
    template_version: str = TEMPLATE_VERSION,
    cache: NliMemoCache | None = None,
    infer_fn=None,
) -> RuntimeNliPredictor | None:
    """Create a RuntimeNliPredictor when an NLI backend or test infer_fn is available, else None."""
    if infer_fn is not None:
        return RuntimeNliPredictor(
            memory,
            model_dir=model_dir,
            model_id=model_id,
            template_version=template_version,
            cache=cache,
            infer_fn=infer_fn,
        )
    if not callable(getattr(memory, "classify_evidence", None)):
        return None
    if getattr(memory, "models", None) is None and not hasattr(memory, "invoke"):
        return None
    if model_dir is not None and not (Path(model_dir) / "model_quantized.onnx").is_file():
        return None
    if (
        model_dir is None
        and hasattr(memory, "state")
        and getattr(memory, "models", None) is not None
        and type(memory.models).__name__ == "LocalModels"
    ):
        candidate = memory.state.parent / "models" / ("claim-nli-" + REVISION)
        if not (candidate / "model_quantized.onnx").is_file():
            return None
    return RuntimeNliPredictor(
        memory,
        model_dir=model_dir,
        model_id=model_id,
        template_version=template_version,
        cache=cache,
    )


class ReceiptValidationError(ValueError):
    """Malformed ledger, proof or evidence supplied by the caller."""


def _need(condition: bool, message: str) -> None:
    if not condition:
        raise ReceiptValidationError(message)


def _nonempty(value: Any) -> bool:
    return (isinstance(value, str) and bool(value.strip()) and "\x00" not in value
            and not re.search(r"[\ud800-\udfff]", value))


def _relative(name: str) -> str:
    _need(_nonempty(name) and "\\" not in name and ":" not in name
          and not PurePosixPath(name).is_absolute() and ".." not in name.split("/")
          and PurePosixPath(name).as_posix() == name and name != ".",
          "Evidence must be a bundle-relative path")
    return name


def _inside(root: Path, name: str) -> Path:
    path = root / _relative(name)
    _need(canonical_path(path).is_relative_to(canonical_path(root)) and path.is_file(),
          "Evidence missing: " + name)
    return path


def _validate_structural_ledger_and_receipt(
    data: dict, scope: str, proof: dict, expected_snapshot: str | None = None, *,
    bundle_root: Path | None = None, sources: dict[str, str | bytes] | None = None,
) -> tuple[dict[str, dict], dict[str, str]]:
    """Validate the entire ledger, including deferred rows, before indexing it."""
    _need(isinstance(data, dict) and type(data.get("schema")) is int and data["schema"] == 1,
          "Unsupported requirements schema")
    _need(isinstance(proof, dict) and type(proof.get("schema", 1)) is int and proof.get("schema", 1) == 1,
          "Unsupported receipt schema")
    task, snap = data.get("task_id"), data.get("snapshot_id")
    _need(_nonempty(task) and _nonempty(snap) and snap.startswith(task + "/")
          and bool(snap[len(task) + 1:].strip()), "Snapshot must belong to the task")
    _need(expected_snapshot is None or expected_snapshot == snap, "Ledger snapshot differs")
    _need(proof.get("task_id") == task and proof.get("snapshot_id") == snap, "Receipt identity differs")
    _need(_nonempty(scope) and proof.get("scope") == scope, "Receipt scope differs")
    _need(sources is None or isinstance(sources, dict), "Invalid sources")
    sources_text = {}
    for path, content in (sources or {}).items():
        _relative(path)
        if isinstance(content, bytes):
            try:
                content = content.decode("utf-8")
            except UnicodeError as exc:
                raise ReceiptValidationError("Invalid source encoding") from exc
        _need(_nonempty(content), "Invalid source text")
        sources_text[path] = content

    rows = data.get("requirements")
    _need(isinstance(rows, list) and bool(rows), "Empty requirement ledger")
    ids = set()
    for row in rows:
        _need(isinstance(row, dict), "Invalid requirement")
        rid = row.get("id")
        _need(isinstance(rid, str) and re.fullmatch(r"R[0-9]{3,}", rid), "Invalid requirement ID")
        _need(rid not in ids, "Duplicate requirement ID: " + rid)
        ids.add(rid)
        _need(type(row.get("revision")) is int and row["revision"] > 0, rid + ": invalid revision")
        _need(row.get("status") in ("active", "superseded"), rid + ": invalid status")
        _need(row.get("kind") in ("goal", "constraint", "deliverable"), rid + ": invalid kind")
        _need(type(row.get("always_load")) is bool and (row["always_load"] or
              (row["kind"] == "deliverable" and row.get("scope") != "global")), rid + ": invalid loading policy")
        _need(all(_nonempty(row.get(k)) for k in ("scope", "statement", "acceptance")),
              rid + ": invalid scope, statement or acceptance")
        _need(row.get("progress") in ("pending", "in_progress", "done"), rid + ": invalid progress")
        evidence = row.get("evidence")
        _need(isinstance(evidence, list) and (row["progress"] != "done" or evidence), rid + ": invalid evidence")
        source = row.get("source")
        _need(isinstance(source, dict) and _nonempty(source.get("quote")) and _nonempty(source.get("locator")),
              rid + ": invalid source")
        path = _relative(source.get("path"))
        if bundle_root is not None and path not in sources_text:
            sources_text[path] = _inside(bundle_root, path).read_text(encoding="utf-8")
        if sources is not None or bundle_root is not None:
            _need(path in sources_text and source["quote"] in sources_text[path], rid + ": source quote mismatch")
        for ev in evidence:
            _relative(ev)
            if bundle_root is not None:
                _inside(bundle_root, ev)

    by_id = {r["id"]: r for r in rows}
    resolved = set()
    for row in rows:
        chain = set()
        while row["status"] == "superseded" and row["id"] not in resolved:
            _need(row["id"] not in chain, "Supersession cycle")
            chain.add(row["id"])
            target = row.get("superseded_by")
            _need(isinstance(target, str) and target in ids, "Missing replacement ID")
            row = by_id[target]
        resolved.update(chain)
    active = [r for r in rows if r["status"] == "active"]
    _need(any(r["scope"] == scope for r in active), "Unknown scope")
    chosen = {r["id"]: r for r in active if r["always_load"] or r["scope"] == scope}

    checks = proof.get("checks")
    _need(isinstance(checks, list), "Missing receipt checks")
    seen = set()
    for item in checks:
        _need(isinstance(item, dict), "Invalid receipt check")
        rid = item.get("id")
        _need(isinstance(rid, str) and rid in chosen and rid not in seen
              and item.get("requirement_id", rid) == rid, "Unexpected/duplicate receipt ID")
        seen.add(rid)
        _need(type(item.get("revision")) is int and item["revision"] == chosen[rid]["revision"],
              "Stale receipt revision: " + rid)
        _need(item.get("result") == "aligned", "Unresolved requirement: " + rid)
        _need(_nonempty(item.get("interpretation")) and _nonempty(item.get("next_action")),
              "Empty receiver interpretation: " + rid)
    _need(seen == chosen.keys(), "Receipt misses requirements")
    return chosen, sources_text


# Guard additions before inference. NLI can give high scores to a statement
# with a familiar predicate and an extra object. Keep these checks independent
# of the ContextRail release's own literal/entity rules.
_COORDINATION = re.compile(
    r"\b(?:and|or|plus|also|then|including|as well as|additionally)\b"
    r"|以及|同时|另外|而且|并且|并(?!非)|还支持|和|与|及|或|[、&+]"
    r"|(?<!\d)[,，]|[,，](?!\d)|[。；;!！?\n]|(?<=\S)\.\s+", re.I
)
_LIMITS = (
    r"\bonly\b|仅|只(?!读)|限于",
    r"\bread[- ]?only\b|\bonly (?:be )?read\b|只读",
    r"\bbefore\b|之前|前(?:运行|执行|先|需|必须)",
    r"\bafter\b|之后|后(?:运行|执行|再|需|必须)",
)
_NEGATIVE = re.compile(
    r"\b(?:not|never|no|avoid|without|forbid\w*|prohibit\w*|instead of|refrain from|cannot)\b|n['’]t\b"
    r"|禁止|严禁|不得|不要|请勿|不能|不许|不可|不应|不再|避免|不(?!仅)", re.I
)
_PORT_SUFFIX = re.compile(r"(?<!\d)(\d+)\s*端口")
_PROHIBITION = re.compile(r"^(?:请勿|禁止|严禁|不得|不要)")
_EN_PROHIBITION = re.compile(r"^(?:do not|never|must not)\s+", re.I)


def _clause_count(text):
    return sum(bool(s.strip(" .。")) for s in _COORDINATION.split(text))


def _bridge_guards(rv, row, item):
    statement, acceptance = row["statement"], row["acceptance"]
    source = statement if statement == acceptance else statement + "\n" + acceptance
    claim, action = item["interpretation"], item["next_action"]
    # Normalize port word order for literal extraction only. Keep original NLI
    # inputs, and don't let a number elsewhere stand in for a port.
    def ports(s):
        return _PORT_SUFFIX.sub(r"端口\1", s)

    guards = list(rv.run_deterministic_guards(
        {**row, "statement": ports(statement), "acceptance": ports(acceptance)},
        row["source"]["quote"],
        {**item, "interpretation": ports(claim), "next_action": ports(action)},
    ))

    def flag(kind, detail):
        guards.append(rv.GuardViolation(kind, detail, None, None))

    for pattern in _LIMITS:
        if re.search(pattern, source, re.I) and not re.search(pattern, claim, re.I):
            flag("missing_critical_literal", "Scope or ordering restriction omitted")
    if re.search(r"\b(?:everyone|anyone|unrestricted)\b|所有人|任意|读写", claim + "\n" + action, re.I) and not re.search(
            r"\b(?:everyone|anyone|unrestricted)\b|所有人|任意|读写", source, re.I):
        flag("unsupported_addition", "Broader audience or access mode")
    # An authorized child path never authorizes its parent.
    def paths(value):
        # A sentence-final dot after a directory is not part of its name.
        return rv.extract_entities(re.sub(r"/\.(?=\s|$)", "/", value))["path"]

    required = paths(source)
    for path in paths(claim + "\n" + action):
        if path not in required and any(p.startswith(path.rstrip("/") + "/") for p in required):
            flag("unsupported_addition", "Parent of a restricted path")

    count = _clause_count(statement)
    if _clause_count(claim) < count:
        flag("missing_critical_literal", "Interpretation omits a clause or list item")
    for text in (claim, action):
        # An action may describe checking compliance, but cannot add a
        # second capability or side effect to the interpretation.
        checked = re.sub(r"^(?:检查|核对|确认)[^，。；]{1,32}，(?=不要|不得|禁止)", "", text) if text == action else text
        if _clause_count(checked) > _clause_count(source):
            flag("unsupported_addition", "Additional clause or list item")
        if count == _clause_count(text) == 1 and bool(_NEGATIVE.search(statement)) != bool(_NEGATIVE.search(text)):
            # "Keep backups intact" can be a positive rendering of a prohibition.
            # Leave paraphrases without a shared predicate to the semantic check.
            if rv.claim_anchors(statement) & rv.claim_anchors(text) and not re.search(
                    r"\b(?:intact|untouched|preserve)\b|保持原样|原封不动", text, re.I):
                flag("negation_polarity_flip", "Changed polarity of a shared claim")
    return guards


def _clean_pair(premise, hypothesis):
    """Standardize *paired* leading prohibitions without deleting negation."""
    if _EN_PROHIBITION.match(premise) and _EN_PROHIBITION.match(hypothesis):
        return tuple(_EN_PROHIBITION.sub("Never ", s) for s in (premise, hypothesis))
    if ((_EN_PROHIBITION.match(premise) and _PROHIBITION.match(hypothesis))
            or (_PROHIBITION.match(premise) and _EN_PROHIBITION.match(hypothesis))):
        return tuple(_PROHIBITION.sub("不要", s) for s in (premise, hypothesis))
    return premise, hypothesis


def _verify_requirement(rv, row, item, predictor, thresholds):
    """Score each asserted action forward and each required clause in reverse."""
    from dataclasses import replace

    guards = _bridge_guards(rv, row, item)

    def atoms(text, field):
        claims = rv.decompose_claims(text, source_field=field, max_claims=17)
        # Sentence-final punctuation is meaningful to the pinned tokenizer.
        clean = text.strip()
        if len(claims) == 1 and len(clean) <= 480 and claims[0].text == clean.rstrip(".。；！？!?"):
            claims[0] = replace(claims[0], text=clean, sha256=sha256(clean.encode()).hexdigest())
        return claims

    interpreted = atoms(item["interpretation"], "interpretation")
    planned = atoms(item["next_action"], "next_action")
    forward = interpreted + planned
    reverse = atoms(row["statement"], "requirement")
    if row["acceptance"] != row["statement"]:
        reverse += atoms(row["acceptance"], "requirement")
    if not reverse or not interpreted or not planned or max(len(forward), len(reverse)) > 16:
        guards.append(rv.GuardViolation("token_limit_exceeded", "Incomplete claim coverage", None, None))

    def finish(verdict, reason, fwd=(), rev=()):
        return rv.RequirementVerification(row["id"], row["revision"], verdict, reason,
                                          tuple(guards), tuple(fwd), tuple(rev), not fwd).to_dict()

    if any(rv.is_hard_contradiction(g) for g in guards):
        guards.sort(key=lambda g: not rv.is_hard_contradiction(g))
        return finish("contradicted", "deterministic_guard_contradiction")
    if guards and (predictor is None or any(g.kind == "token_limit_exceeded" for g in guards)):
        return finish("unsupported", "deterministic_guard_unsupported")
    if predictor is None:
        return finish("unsupported", "nli_unavailable")

    def score(premise, hypothesis):
        try:
            raw = predictor(*_clean_pair(premise, hypothesis))
            scores = {k: float(raw[k]) for k in ("entailment", "contradiction", "neutral")}
        except (KeyError, IndexError, TypeError, OverflowError) as exc:
            raise ValueError("Invalid NLI output") from exc
        if (not all(0 <= v <= 1 for v in scores.values())
                or abs(sum(scores.values()) - 1) > 0.01):
            raise ValueError("Invalid NLI probabilities")
        return scores

    def evaluate(claim, premises, direction):
        cutoff = thresholds["tau_ent" if direction == "forward" else "tau_coverage"]
        best, index, hit = None, None, None
        for premise in dict.fromkeys(premises):
            for n, window in rv.window_premise(premise):
                scores = score(window, claim.text)
                if scores["contradiction"] >= thresholds["tau_con"]:
                    best, index, hit = scores, n, getattr(predictor, "last_cache_hit", None)
                    break
                if best is None or scores["entailment"] > best["entailment"]:
                    best, index, hit = scores, n, getattr(predictor, "last_cache_hit", None)
            if best["contradiction"] >= thresholds["tau_con"] or best["entailment"] >= cutoff:
                break
        if best["contradiction"] >= thresholds["tau_con"]:
            verdict = "contradicted"
        elif best["entailment"] >= cutoff and best["entailment"] > max(best["neutral"], best["contradiction"]):
            verdict = "verified"
        else:
            verdict = "unsupported"
        return rv.ClaimVerification(claim, verdict, best if direction == "forward" else None,
                                    best if direction == "reverse" else None, (), hit, index)

    # An action is not evidence of understanding. Only the interpretation
    # can establish reverse coverage. Supporting quotes are separate windows.
    premises = (row["statement"], row["acceptance"], row["source"]["quote"])
    fwd = [evaluate(c, premises, "forward") for c in forward]
    rev = [evaluate(c, (item["interpretation"],), "reverse") for c in reverse]
    if any(c.verdict == "contradicted" for c in fwd + rev):
        return finish("contradicted", "nli_contradiction", fwd, rev)
    if guards:
        return finish("unsupported", "deterministic_guard_unsupported", fwd, rev)
    if any(c.verdict != "verified" for c in fwd):
        return finish("unsupported", "forward_faithfulness_below_threshold", fwd, rev)
    if any(c.verdict != "verified" for c in rev):
        return finish("unsupported", "reverse_coverage_below_threshold", fwd, rev)
    return finish("verified", "bidirectional_nli_verified", fwd, rev)


def verify_structured_receipt(
    ledger: dict,
    scope: str,
    receipt_payload: dict,
    *,
    sources: dict[str, str | bytes] | None = None,
    expected_snapshot: str | None = None,
    memory=None,
    predictor=None,
    verify_mode: str = "machine",
    tau_con: float | None = None,
    tau_ent: float | None = None,
    allow_auto_activate: bool = False,
) -> dict:
    """Validate before either local inference or transport. Never send file paths for RPC reads."""
    _need(verify_mode in ("structural", "machine"), "Invalid verification mode")
    for value in (tau_con, tau_ent):
        _need(value is None or (type(value) in (float, int) and 0 < value <= 1), "Invalid NLI threshold")
    chosen, text = _validate_structural_ledger_and_receipt(
        ledger, scope, receipt_payload, expected_snapshot=expected_snapshot, sources=sources
    )
    result = dict(requirements=len(chosen), scope=scope, verify_mode=verify_mode,
                  structural_status="coverage_verified", auto_activate_allowed=False)
    if verify_mode == "structural":
        return dict(result, status="coverage_verified", semantic_alignment="receiver_attested_not_machine_proven")

    if (predictor is None and callable(getattr(memory, "invoke", None))
            and not callable(getattr(memory, "classify_evidence", None))):
        try:
            remote = memory.invoke("verify_receipt", ledger=ledger, scope=scope, receipt=receipt_payload,
                                   sources=text if sources is not None else None, expected_snapshot=ledger["snapshot_id"],
                                   verify_mode="machine", tau_con=tau_con, tau_ent=tau_ent)
            if not isinstance(remote, dict) or not isinstance(remote.get("verification", {}), dict):
                raise ValueError("Malformed remote report")
            if remote.get("status") not in (
                    "machine_verified", "machine_contradicted", "machine_unsupported", "machine_unavailable"):
                raise ValueError("Invalid verification response")
        except (RuntimeError, OSError, ValueError, KeyError, TypeError):
            return dict(result, status="machine_unavailable", semantic_alignment="machine_unavailable",
                        nli_available=False, reason="remote_verifier_unavailable")
        # The existing RPC has no trusted opt-in field. Never inherit activation
        # from an older host or accept a receiver's self-reported permission.
        result.update(remote, auto_activate_allowed=False)
        if isinstance(remote.get("verification"), dict):
            result["verification"] = dict(remote["verification"], auto_activate_allowed=False)
        report = result.get("verification") or {}
        result.setdefault("nli_available", report.get("nli_available", remote["status"] == "machine_verified"))
        result.setdefault("semantic_alignment", remote["status"])
        return result

    rv = _import_receipt_verify()
    effective = predictor if predictor is not None else make_nli_predictor(memory)
    # On the pinned CPU model, reverse coverage is often neutral on short
    # faithful paraphrases. Require a winning entailment in both directions,
    # with a stronger floor for the forward claim. Explicit cutoffs apply to both.
    thresholds = dict(tau_con=tau_con or 0.65, tau_ent=tau_ent or 0.65, tau_coverage=tau_ent or 0.48)
    # An intentionally offline check still has deterministic results.
    # Record failed inference separately from a low-confidence prediction.
    inference_failed = False
    details = []
    for item in receipt_payload["checks"]:
        row = chosen[item["id"]]
        try:
            detail = _verify_requirement(rv, row, item, effective, thresholds)
        except (OSError, RuntimeError, ValueError, ImportError, rv.Unavailable):
            inference_failed = True
            effective = None
            detail = _verify_requirement(rv, row, item, None, thresholds)
        details.append(detail)
    counts = {k: sum(r["verdict"] == k for r in details) for k in ("verified", "unsupported", "contradicted")}
    if counts["contradicted"]:
        status = "machine_contradicted"
    elif inference_failed:
        status = "machine_unavailable"
    elif counts["unsupported"]:
        status = "machine_unsupported"
    else:
        status = "machine_verified"
    available = effective is not None
    allowed = (allow_auto_activate is True and available and status == "machine_verified"
               and thresholds["tau_ent"] >= 0.65 and thresholds["tau_con"] <= 0.65)
    report = dict(status=status, semantic_alignment=status, auto_activate_allowed=allowed,
                  nli_available=available, thresholds=thresholds, structural_error=None,
                  task_id=ledger["task_id"], snapshot_id=ledger["snapshot_id"], scope=scope,
                  counts=counts, requirements=details)
    result.update(status=status, semantic_alignment=status, auto_activate_allowed=allowed,
                  nli_available=available, verification=report)
    if isinstance(effective, RuntimeNliPredictor):
        result["cache_stats"] = effective.stats()
    return result


def verify_bridge_receipt(
    bundle_root: str | Path,
    scope: str,
    receipt_path_or_dict: str | Path | dict,
    expected_snapshot: str,
    *,
    memory=None,
    predictor=None,
    verify_mode: str = "machine",
    tau_con: float | None = None,
    tau_ent: float | None = None,
    allow_auto_activate: bool = False,
) -> dict:
    """Verify a Bridge bundle + receipt file/dict in structural or machine mode."""
    _need(verify_mode in ("structural", "machine"), "Invalid verification mode")
    _need(_nonempty(expected_snapshot), "Expected snapshot is required")
    root = canonical_path(bundle_root)
    ledger = json.loads((root / "requirements.json").read_text(encoding="utf-8"))
    proof = (
        receipt_path_or_dict
        if isinstance(receipt_path_or_dict, dict)
        else json.loads(Path(receipt_path_or_dict).read_text(encoding="utf-8"))
    )
    _, sources_text = _validate_structural_ledger_and_receipt(
        ledger, scope, proof, expected_snapshot=expected_snapshot, bundle_root=root
    )
    return verify_structured_receipt(
        ledger,
        scope,
        proof,
        sources=sources_text,
        expected_snapshot=expected_snapshot,
        memory=memory,
        predictor=predictor,
        verify_mode=verify_mode,
        allow_auto_activate=allow_auto_activate,
        tau_con=tau_con,
        tau_ent=tau_ent,
    )
