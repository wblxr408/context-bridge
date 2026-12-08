"""Container entry. The trusted host communicates through bounded JSON Lines only."""

from dataclasses import asdict, is_dataclass
from enum import Enum
import base64
import importlib
import io
import zipfile
import json
import os
import shutil
from pathlib import Path
import sys
from types import SimpleNamespace

wire = sys.stdout
sys.stdout = sys.stderr


def send(obj):
    wire.write(json.dumps(obj, ensure_ascii=False, allow_nan=False) + "\n")
    wire.flush()


def receive():
    line = sys.stdin.buffer.readline(16 * 1024 * 1024 + 1)
    if not line or len(line) > 16 * 1024 * 1024:
        raise ValueError("Invalid frame")
    return json.loads(line)


def language(messages, **kwargs):
    send(
        {
            "request": "model",
            "messages": messages,
            "temperature": kwargs.get("temperature", 0),
        }
    )
    return SimpleNamespace(content=receive()["content"])


def public(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(k): public(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [public(v) for v in value]
    if is_dataclass(value):
        return public(asdict(value))
    return {
        "name": getattr(
            value, "name", getattr(value, "__name__", type(value).__name__)
        ),
        "description": getattr(value, "description", ""),
        "inputs": getattr(value, "inputs", {}),
    }


def main(data):
    from MemEvolve.phases.memory_creator import MemorySystemCreator
    from MemEvolve.phases.phase_generator import PhaseGenerator

    shutil.copytree("/opt/memevolve/EvolveLab", "EvolveLab")
    sys.path.insert(0, os.getcwd())
    chain = data.get("ancestors", []) + (
        [data["configuration"]] if "configuration" in data else []
    )
    for cfg in chain:
        outcome = MemorySystemCreator.create_memory_system(cfg, os.getcwd())
        if not outcome["success"]:
            raise ValueError(str(outcome.get("error", "Provider creation failed")))
    if data.get("analyze"):
        from MemEvolve.utils.trajectory_tools import TrajectoryFeedbackAggregator

        logs = Path("trace_logs")
        logs.mkdir()
        for index, r in enumerate(data["rows"]):
            (logs / f"{index}.json").write_text(
                json.dumps(
                    {
                        "question": r["task"],
                        "prediction": r["result"],
                        "is_correct": r["outcome"] == "success",
                        "trajectory": r["turns"],
                    }
                ),
                encoding="utf-8",
            )
        return {
            "feedback": TrajectoryFeedbackAggregator(str(logs)).aggregate(),
            "responses": [],
            "ingested": len(data["rows"]),
        }
    if data.get("design"):

        def create(**kw):
            message = language(kw["messages"], temperature=kw.get("temperature", 0))
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

        client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )
        generator = PhaseGenerator(
            client, "bridge-memory", Path.cwd(), data["provider"]
        )
        created = generator.run_generation(
            {"agent_result": json.dumps(data["design"], ensure_ascii=False)},
            data.get("creativity", 0.5),
        )
        if not created.get("success"):
            raise ValueError(
                "MemEvolve could not construct a candidate from the model response"
            )
        cfg = created["config"]
        return {
            "configuration": {
                k: cfg[k]
                for k in ("provider_code", "memory_type_info", "config_updates")
            },
            "ingested": 0,
            "responses": [],
        }
    from EvolveLab.config import get_memory_config
    from EvolveLab.memory_types import (
        MemoryType,
        PROVIDER_MAPPING,
        MemoryRequest,
        MemoryStatus,
        TrajectoryData,
    )

    provider = MemoryType(data["provider"])
    name, module = PROVIDER_MAPPING[provider]
    cls = getattr(importlib.import_module("EvolveLab.providers." + module), name)
    config = get_memory_config(provider)
    config.update(
        model=language,
        model_cache_dir="/opt/models",
        embedding_model_cache="/opt/models",
    )
    # Upstream providers also consult this default relative cache path.
    Path("storage").mkdir(exist_ok=True)
    Path("storage/models").symlink_to("/opt/models", target_is_directory=True)
    snapshot = data.get("snapshot")
    if snapshot:
        with zipfile.ZipFile(
            io.BytesIO(base64.b64decode(snapshot, validate=True))
        ) as archive:
            total = 0
            for entry in archive.infolist():
                dest = (Path.cwd() / entry.filename).resolve()
                total += entry.file_size
                if (
                    total > 16 * 1024 * 1024
                    or not dest.is_relative_to(Path("storage").resolve())
                    or dest.is_relative_to(Path("/opt/models"))
                ):
                    raise ValueError("Invalid provider state archive")
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(archive.read(entry))
    instance = cls(config)
    if instance.initialize() is False:
        raise ValueError("Provider initialization failed")
    for row in data["rows"]:
        metadata = {
            "id": row["step"],
            "source_step": row["step"],
            "is_correct": row["outcome"] == "success",
        }
        accepted = instance.take_in_memory(
            TrajectoryData(row["task"], row["turns"], row["result"], metadata)
        )
        if isinstance(accepted, tuple) and not accepted[0]:
            raise ValueError("Provider rejected trajectory " + row["step"])
    answers = []
    for query in data["queries"]:
        response = instance.provide_memory(
            MemoryRequest(
                query["query"],
                query.get("context", ""),
                MemoryStatus(query.get("status", "begin")),
                {},
            )
        )
        memories = []
        for item in response.memories:
            memories.append(
                {
                    "id": str(item.id),
                    "content": public(item.content),
                    "metadata": public(item.metadata),
                    "score": public(item.score),
                    "type": public(item.type),
                }
            )
        if "invoke" in query:
            call = query["invoke"]
            item = next(
                (
                    x
                    for x in response.memories
                    if str(x.id) == call["id"] and public(x.type) == "api"
                ),
                None,
            )
            func = (
                item.metadata.get("wrapped_tool") or item.metadata.get("callable")
                if item
                else None
            )
            if not callable(func):
                raise ValueError(
                    "This provider did not retrieve the requested API memory"
                )
            memories = [
                {
                    "id": call["id"],
                    "content": public(func(**call["arguments"])),
                    "type": "tool_result",
                }
            ]
        answers.append(memories)
    result = {"responses": answers, "ingested": len(data["rows"])}
    if data.get("save"):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            total = 0
            for path in Path("storage").rglob("*"):
                if (
                    path.is_symlink()
                    or not path.resolve().is_relative_to(Path("storage").resolve())
                    or not path.is_file()
                ):
                    continue
                total += path.stat().st_size
                if total > 16 * 1024 * 1024:
                    raise ValueError("Provider state exceeds 16 MiB")
                archive.write(path, path.as_posix())
        result["snapshot"] = base64.b64encode(buffer.getvalue()).decode("ascii")
    return result


if __name__ == "__main__":
    try:
        send({"result": main(receive())})
    except Exception as exc:
        send({"error": str(exc)[:1000]})
