"""Adapter from organizational tasks to the authors' WikiTrace compiler and wiki."""

from types import SimpleNamespace
import json


def compile_native(raw, call, confidence):
    from wikitrace.config import CompilationInputs, PromptProfile
    from wikitrace.memory.compiler import compile_trajectory

    turns = "\n".join(
        f"turn {i}: " + json.dumps(t, ensure_ascii=False)
        for i, t in enumerate(raw["turns"], 1)
    )

    class Client:
        def generate_structured(self, *, model_cls, system, user, **kwargs):
            obj = call(
                system + "\nReturn JSON conforming to the supplied schema.",
                {"schema": model_cls.model_json_schema(), "prompt": user},
            )
            return SimpleNamespace(parsed=model_cls.model_validate(obj))

    success = raw["outcome"] == "success"
    step = raw["step"]
    inputs = CompilationInputs(
        sample_id=step,
        db_id="organization",
        success=success,
        metrics={},
        question=raw["task"],
        prediction=raw["result"],
    )
    result = compile_trajectory(
        Client(),
        inputs,
        int(step[5:]),
        trajectory_text=turns,
        outcome_text=raw["result"],
        profile=PromptProfile(task_kind="organizational task", has_evidence=False),
        confidence=confidence,
    )
    parsed = result.structured.parsed.model_dump(mode="json")
    findings = parsed["key_decisions" if success else "failure_causes"]
    insights = parsed["candidate_insights"][:3]
    cites = call(
        "Map every finding and insight to the supporting one-based raw turn. Return JSON with analysis and insights arrays of integer turn numbers. Preserve order.",
        {"findings": findings, "insights": insights, "turns": raw["turns"]},
    )
    if not isinstance(cites, dict) or any(
        not isinstance(cites.get(k), list) or len(cites[k]) != len(v)
        for k, v in (("analysis", findings), ("insights", insights))
    ):
        raise ValueError("Missing exact citations for compiled trace")
    doc = {
        "analysis": [
            {"claim": f["decision"] + "\n" + f["support"], "turn": t}
            for f, t in zip(findings, cites["analysis"])
        ],
        "insights": [{**s, "turn": t} for s, t in zip(insights, cites["insights"])],
    }
    return doc, {
        **result.compilation.model_dump(mode="json"),
        "insight_items": insights,
        "structured": parsed,
    }


def wiki(rows, recommended, mode):
    from wikitrace.memory.insights import (
        Episode,
        InsightItem,
        render_inject,
        render_recommendation,
        render_insight_document,
        render_insight_index,
    )

    episodes = {}
    items = []
    for row in rows:
        step = row["step"]
        episodes[step] = Episode(
            step, step, row["outcome"], row["task"], "organization"
        )
        for index, s in enumerate(row["compilation"]["insights"]):
            items.append(
                InsightItem(
                    row["insight_ids"][index],
                    s["title"],
                    (
                        ("Insight", s["guideline"]),
                        ("Applicability", s["applicability"]),
                    ),
                    step,
                    row["outcome"],
                    row["task"],
                    "organization",
                )
            )
    return {
        "injected": render_inject(items, source=mode == "wikitrace"),
        "recommendation": render_recommendation(recommended, items, episodes)
        if mode == "wikitrace"
        else "",
        "index": render_insight_index(items),
        "documents": {s.id: render_insight_document(s, task_type=False) for s in items},
    }
