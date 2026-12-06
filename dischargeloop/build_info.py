"""Git commit metadata loader and generator for UI footers and health checks."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from dischargeloop.timezone import format_ist, now_ist

REPO_ROOT = Path(__file__).resolve().parent.parent
BUILD_INFO_PATH = Path(__file__).resolve().parent / "build_info.json"
COMMIT_META_PATH = Path(__file__).resolve().parent / "commit_meta.json"

_CACHE: dict[str, Any] = {
    "key": None,
    "data": None,
}


def _stat_mtime_ns(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _git_cache_token(
    repo_root: Path,
    info_path: Path,
    meta_path: Path,
) -> tuple[Any, ...]:
    git_dir = repo_root / ".git"
    if not git_dir.exists():
        return (
            "no-git",
            str(repo_root),
            str(info_path),
            str(meta_path),
            _stat_mtime_ns(info_path),
            _stat_mtime_ns(meta_path),
            os.environ.get("VERCEL_GIT_COMMIT_SHA", ""),
        )
    return (
        "git",
        str(repo_root),
        str(info_path),
        str(meta_path),
        _stat_mtime_ns(git_dir / "logs" / "HEAD"),
        _stat_mtime_ns(git_dir / "HEAD"),
        _stat_mtime_ns(info_path),
        _stat_mtime_ns(meta_path),
    )


def _read_git_head(repo_root: Path = REPO_ROOT) -> dict[str, str] | None:
    git_dir = repo_root / ".git"
    if not git_dir.exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "log", "-1", "--format=%h|%H|%cI"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    raw = (proc.stdout or "").strip()
    parts = raw.split("|", 2)
    if len(parts) != 3 or not parts[0]:
        return None
    short_sha, full_sha, committed_at_iso = (part.strip() for part in parts)
    committed_at_ist = format_ist(committed_at_iso) if committed_at_iso else ""
    return {
        "commit_id": short_sha,
        "commit_sha": full_sha,
        "committed_at_iso": committed_at_iso,
        "committed_at_ist": committed_at_ist,
        "source": "git",
    }


def _read_json_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def _read_build_info_file(info_path: Path = BUILD_INFO_PATH) -> dict[str, str] | None:
    payload = _read_json_file(info_path)
    if not payload or not payload.get("commit_id"):
        return None
    committed_at_iso = str(payload.get("committed_at_iso") or "")
    committed_at_ist = str(payload.get("committed_at_ist") or "")
    if not committed_at_ist and committed_at_iso:
        committed_at_ist = format_ist(committed_at_iso)
    return {
        "commit_id": str(payload.get("commit_id") or "")[:12],
        "commit_sha": str(payload.get("commit_sha") or ""),
        "committed_at_iso": committed_at_iso,
        "committed_at_ist": committed_at_ist,
        "source": str(payload.get("source") or "build_info"),
    }


def _read_env_fallback(meta_path: Path = COMMIT_META_PATH) -> dict[str, str] | None:
    sha = (
        os.environ.get("VERCEL_GIT_COMMIT_SHA")
        or os.environ.get("GIT_COMMIT_SHA")
        or os.environ.get("COMMIT_SHA")
        or ""
    ).strip()
    if not sha:
        return None
    meta = _read_json_file(meta_path) or {}
    committed_at_iso = (
        os.environ.get("VERCEL_GIT_COMMIT_TIMESTAMP")
        or os.environ.get("GIT_COMMIT_TIME")
        or str(meta.get("committed_at_iso") or "")
    ).strip()
    committed_at_ist = str(meta.get("committed_at_ist") or "").strip()
    if not committed_at_ist and committed_at_iso:
        committed_at_ist = format_ist(committed_at_iso)
    return {
        "commit_id": sha[:7],
        "commit_sha": sha,
        "committed_at_iso": committed_at_iso,
        "committed_at_ist": committed_at_ist,
        "source": "env",
    }


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(path)
    _CACHE["key"] = None
    _CACHE["data"] = None


def write_commit_meta(output_path: Path = COMMIT_META_PATH) -> dict[str, str]:
    """Stamp current IST commit timestamp before git creates a commit (used by pre-commit hook)."""
    ts = now_ist()
    payload = {
        "committed_at_iso": ts.isoformat(timespec="seconds"),
        "committed_at_ist": format_ist(ts),
    }
    _atomic_write_json(output_path, payload)
    return payload


def write_build_info(
    repo_root: Path = REPO_ROOT,
    output_path: Path = BUILD_INFO_PATH,
    meta_path: Path = COMMIT_META_PATH,
) -> dict[str, str] | None:
    """Refresh dischargeloop/build_info.json from Git HEAD (or preserve stamped CLI metadata)."""
    info = _read_git_head(repo_root)
    if info is None:
        existing = _read_build_info_file(output_path)
        if existing is not None:
            return existing
        info = _read_env_fallback(meta_path=meta_path)
        if info is None:
            return None

    payload = {
        "commit_id": info["commit_id"],
        "commit_sha": info["commit_sha"],
        "committed_at_iso": info["committed_at_iso"],
        "committed_at_ist": info["committed_at_ist"],
    }
    _atomic_write_json(output_path, payload)
    return info


def get_build_info(
    repo_root: Path = REPO_ROOT,
    info_path: Path = BUILD_INFO_PATH,
    meta_path: Path = COMMIT_META_PATH,
) -> dict[str, str]:
    """Return current commit ID and IST commit timestamp for templates and health endpoints."""
    key = _git_cache_token(repo_root, info_path, meta_path)
    if _CACHE["key"] == key and isinstance(_CACHE["data"], dict):
        return dict(_CACHE["data"])

    info = (
        _read_git_head(repo_root)
        or _read_build_info_file(info_path)
        or _read_env_fallback(meta_path=meta_path)
    )
    if info is None:
        info = {
            "commit_id": "",
            "commit_sha": "",
            "committed_at_iso": "",
            "committed_at_ist": "",
            "source": "none",
        }
    _CACHE["key"] = key
    _CACHE["data"] = dict(info)
    return info
