"""Backlog persistence. Every save keeps the previous version in history/ so revisions are reversible."""

from __future__ import annotations

import re
from pathlib import Path

from .models import Backlog


def safe_name(feature_key: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", feature_key).strip("_") or "backlog"


def resolve_path(target: str, backlog_dir: Path) -> Path:
    """A path to an existing .json file, or a Feature key/name that maps into backlog_dir."""
    candidate = Path(target)
    if candidate.suffix.lower() == ".json":
        return candidate if candidate.is_absolute() or candidate.exists() else backlog_dir / candidate.name
    return backlog_dir / f"{safe_name(target)}.json"


def load(target: str, backlog_dir: Path) -> tuple[Backlog, Path]:
    path = resolve_path(target, backlog_dir)
    if not path.exists():
        raise FileNotFoundError(f"No backlog found at {path}. Create one with --decompose first.")
    return Backlog.model_validate_json(path.read_text(encoding="utf-8")), path


def save(backlog: Backlog, path: Path, *, snapshot_previous: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if snapshot_previous and path.exists():
        history_dir = path.parent / "history"
        history_dir.mkdir(exist_ok=True)
        try:
            old_version = Backlog.model_validate_json(path.read_text(encoding="utf-8")).version
        except ValueError:
            old_version = 0
        (history_dir / f"{path.stem}.v{old_version}.json").write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    path.write_text(backlog.model_dump_json(indent=2), encoding="utf-8")
    return path
