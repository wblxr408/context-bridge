"""Load the host's installed personal memory contract without changing the global import path."""

from functools import lru_cache
import importlib.util
import os
from pathlib import Path


@lru_cache(maxsize=8)
def host_module(name, directory=None):
    if name not in {"model_synthesis", "task_experience", "resource_client"}:
        raise ValueError("Unknown personal memory module")
    root = Path(
        directory
        or os.environ.get("ENGINEERING_MEMORY_APP")
        or Path.home() / ".codex" / "services" / "engineering-memory" / "app"
    )
    spec = importlib.util.spec_from_file_location(
        "org_shared_" + name, root / (name + ".py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
