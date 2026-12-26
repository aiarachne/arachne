|"""Protected deployment configuration.

Production config is root-owned. Local config is explicitly development-only.
"""

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass(frozen=True)
class RuntimeConfig:
    mode: str
    repo_root: Path
    layer3_home: Path
    layer3_state: Path
    layer3_repo: Path
    kernel_state: Path
    dashboard_status: Path
    git_mirror_root: Path
    git_worktree_root: Path
    socket_path: Optional[Path]
    layer3_runtime_repo: Path
    layer3_entrypoint: Path

def _path(root: Path, value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else (root / path).resolve()


def load_runtime_config() -> RuntimeConfig:
    module_root = Path(__file__).resolve().parents[2]  # repository root
    mode = os.environ.get("ARACHNE_MODE", "local")

    if mode == "production":
        config_path = Path("/etc/arachne-kernel/runtime.json")
    elif mode == "local":
        config_path = Path(
            os.environ.get(
                "ARACHNE_LOCAL_CONFIG",
                module_root / "autonomy" / "local-runtime.json",
            )
        )
    else:
        raise RuntimeError(f"Unknown ARACHNE_MODE: {mode!r}")

    values = json.loads(config_path.read_text(encoding="utf-8"))
    repo_root = _path(module_root, values["repo_root"])
    layer3_runtime_repo = _path(repo_root, values["layer3_runtime_repo"])
    
    return RuntimeConfig(
        mode=mode,
        repo_root=repo_root,
        layer3_home=_path(repo_root, values["layer3_home"]),
        layer3_state=_path(repo_root, values["layer3_state"]),
        layer3_repo=_path(repo_root, values["layer3_repo"]),
        kernel_state=_path(repo_root, values["kernel_state"]),
        dashboard_status=_path(repo_root, values["dashboard_status"]),
        git_mirror_root=_path(repo_root, values["git_mirror_root"]),
        git_worktree_root=_path(repo_root, values["git_worktree_root"]),
        socket_path=(
            _path(repo_root, values["socket_path"])
            if values.get("socket_path") else None
        ),
        layer3_runtime_repo=layer3_runtime_repo,
        layer3_entrypoint=_path(
            layer3_runtime_repo,
            values.get("layer3_entrypoint", "main.py"),
        ),
    )
