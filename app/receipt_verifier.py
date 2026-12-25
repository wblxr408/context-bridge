"""Context Bridge E1 handoff receipt verifier wired to MemoryRuntime + P4 NLI memo cache.

Bridges `contextrail.receipt_verify` (Stage 1 atomic claim decomposition + premise
windowing, Stage 2 deterministic guards, Stage 3 bidirectional NLI) onto Context
Bridge's CPU ONNX `mDeBERTa-v3-xnli` runtime and content-addressed SQLite/LRU
`NliMemoCache` (`app/claim_inference.py`).
"""

from __future__ import annotations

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
    if memory is None:
        return None
    if getattr(memory, "models", None) is None and not (
        hasattr(memory, "invoke") and callable(getattr(memory, "classify_evidence", None))
    ):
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


def _need(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _inside(root: Path, name: str) -> Path:
    _need(isinstance(name, str) and bool(name), "Missing evidence path")
    p = PurePosixPath(name)
    _need(
        not p.is_absolute() and ".." not in p.parts and "\\" not in name and ":" not in name,
        "Evidence must be a bundle-relative path",
    )
    path = root / name
    _need(
        canonical_path(path).is_relative_to(canonical_path(root)) and path.is_file(),
        "Evidence missing: " + name,
    )
    return path


def _validate_structural_ledger_and_receipt(
    data: dict,
    scope: str,
    proof: dict,
    expected_snapshot: str | None = None,
    *,
    bundle_root: Path | None = None,
) -> tuple[dict[str, dict], dict[str, str]]:
    """Run exact Bridge structural receipt checks and return (chosen_by_id, sources_text)."""
    _need(isinstance(data, dict) and data.get("schema") == 1, "Unsupported requirements schema")
    _need(_nonempty(data.get("task_id")), "Missing task_id")
    snap = data.get("snapshot_id")
    if expected_snapshot is not None:
        _need(_nonempty(expected_snapshot), "Expected task/snapshot identity is required")
        _need(snap == expected_snapshot, "Ledger snapshot differs or has no explicit snapshot_id")
    else:
        _need(_nonempty(snap), "Ledger snapshot_id is required")
        expected_snapshot = snap

    rows = data.get("requirements")
    _need(isinstance(rows, list) and bool(rows), "Empty requirement ledger")
    sources_text: dict[str, str] = {}
    for row in rows:
        _need(isinstance(row, dict), "Invalid requirement")
        rid = row.get("id")
        _need(isinstance(rid, str) and bool(re.fullmatch(r"R[0-9]{3,}", rid)), "Invalid requirement ID")
        if bundle_root is not None:
            source = row.get("source")
            _need(isinstance(source, dict), rid + ": missing source")
            _need(_nonempty(source.get("quote")) and _nonempty(source.get("locator")), rid + ": missing source quote/locator")
            src_rel = source.get("path")
            if src_rel not in sources_text:
                sources_text[src_rel] = _inside(bundle_root, src_rel).read_text(encoding="utf-8")
            _need(source["quote"] in sources_text[src_rel], rid + ": quote is not present in source evidence")
            for ev in row.get("evidence") or []:
                _inside(bundle_root, ev)

    active = [row for row in rows if row.get("status") == "active"]
    _need(scope in {row.get("scope") for row in active}, "Unknown scope: " + str(scope))
    chosen = {row["id"]: row for row in active if row.get("always_load") or row.get("scope") == scope}

    _need(isinstance(proof, dict), "Invalid receipt")
    _need(proof.get("task_id") == data["task_id"], "Receipt task differs")
    _need(proof.get("snapshot_id") == expected_snapshot, "Receipt snapshot differs")
    _need(proof.get("scope") == scope, "Receipt scope differs")
    checks = proof.get("checks")
    _need(isinstance(checks, list), "Missing receipt checks")
    seen = set()
    for item in checks:
        _need(isinstance(item, dict), "Invalid receipt check")
        rid = item.get("id")
        _need(isinstance(rid, str) and rid in chosen and rid not in seen, "Unexpected/duplicate receipt ID")
        seen.add(rid)
        _need(type(item.get("revision")) is int and item["revision"] == chosen[rid]["revision"], "Stale receipt revision: " + rid)
        _need(item.get("result") == "aligned", "Unresolved requirement: " + rid)
        _need(_nonempty(item.get("interpretation")) and _nonempty(item.get("next_action")), "Empty receiver interpretation: " + rid)
    _need(seen == set(chosen), "Receipt misses requirements: " + ",".join(sorted(set(chosen) - seen)))
    return chosen, sources_text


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
) -> dict:
    """Verify an already-loaded ledger and receipt dict (safe for RPC without arbitrary disk reads)."""
    if verify_mode not in {"structural", "machine"}:
        raise ValueError("verify_mode must be 'structural' or 'machine'")
    chosen, _ = _validate_structural_ledger_and_receipt(
        ledger, scope, receipt_payload, expected_snapshot=expected_snapshot
    )
    if verify_mode == "structural":
        return {
            "status": "coverage_verified",
            "requirements": len(chosen),
            "scope": scope,
            "semantic_alignment": "receiver_attested_not_machine_proven",
        }

    rv = _import_receipt_verify()
    effective_predictor = predictor if predictor is not None else make_nli_predictor(memory)
    kwargs: dict[str, Any] = {"sources": sources, "predictor": effective_predictor}
    if tau_con is not None:
        kwargs["tau_con"] = float(tau_con)
    if tau_ent is not None:
        kwargs["tau_ent"] = float(tau_ent)
    report = rv.verify_receipt(ledger, scope, receipt_payload, **kwargs)
    result = {
        "status": report["status"],
        "structural_status": "coverage_verified",
        "requirements": len(chosen),
        "scope": scope,
        "verify_mode": "machine",
        "semantic_alignment": report["semantic_alignment"],
        "auto_activate_allowed": report["auto_activate_allowed"],
        "verification": report,
    }
    if isinstance(effective_predictor, RuntimeNliPredictor):
        result["cache_stats"] = effective_predictor.stats()
    elif memory is not None and getattr(memory, "_nli_cache", None) is not None:
        result["cache_stats"] = memory._nli_cache.stats()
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
) -> dict:
    """Verify a Bridge bundle + receipt file/dict in structural or machine mode."""
    if verify_mode not in {"structural", "machine"}:
        raise ValueError("verify_mode must be 'structural' or 'machine'")
    root = canonical_path(bundle_root)
    ledger = json.loads((root / "requirements.json").read_text(encoding="utf-8"))
    proof = (
        receipt_path_or_dict
        if isinstance(receipt_path_or_dict, dict)
        else json.loads(Path(receipt_path_or_dict).read_text(encoding="utf-8"))
    )
    chosen, sources_text = _validate_structural_ledger_and_receipt(
        ledger, scope, proof, expected_snapshot=expected_snapshot, bundle_root=root
    )
    if verify_mode == "structural":
        return {
            "status": "coverage_verified",
            "requirements": len(chosen),
            "scope": scope,
            "semantic_alignment": "receiver_attested_not_machine_proven",
        }
    return verify_structured_receipt(
        ledger,
        scope,
        proof,
        sources=sources_text,
        expected_snapshot=expected_snapshot,
        memory=memory,
        predictor=predictor,
        verify_mode="machine",
        tau_con=tau_con,
        tau_ent=tau_ent,
    )
