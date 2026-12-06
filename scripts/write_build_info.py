"""Pure-stdlib generator for dischargeloop/commit_meta.json (pre-commit) and build_info.json (post-commit)."""

from __future__ import annotations

import argparse
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
REPO_ROOT = Path(__file__).resolve().parent.parent
BUILD_INFO_PATH = REPO_ROOT / "dischargeloop" / "build_info.json"
COMMIT_META_PATH = REPO_ROOT / "dischargeloop" / "commit_meta.json"


def _format_ist(dt: datetime) -> str:
    return dt.astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")


def _atomic_write_json(path: Path, payload: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(path)


def write_commit_meta() -> int:
    now = datetime.now(IST)
    payload = {
        "committed_at_iso": now.isoformat(timespec="seconds"),
        "committed_at_ist": _format_ist(now),
    }
    _atomic_write_json(COMMIT_META_PATH, payload)
    print(f"commit_meta: {payload['committed_at_ist']}")
    return 0


def write_build_info() -> int:
    if not (REPO_ROOT / ".git").exists():
        print("build_info: skipped (.git not present)")
        return 0
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "log", "-1", "--format=%h|%H|%cI"],
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )
    if proc.returncode != 0 or "|" not in (proc.stdout or ""):
        print("build_info: skipped (no git HEAD commit)")
        return 0
    short_sha, full_sha, committed_at_iso = (p.strip() for p in proc.stdout.strip().split("|", 2))
    text = committed_at_iso[:-1] + "+00:00" if committed_at_iso.endswith("Z") else committed_at_iso
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    committed_at_ist = _format_ist(dt)
    payload = {
        "commit_id": short_sha,
        "commit_sha": full_sha,
        "committed_at_iso": committed_at_iso,
        "committed_at_ist": committed_at_ist,
    }
    _atomic_write_json(BUILD_INFO_PATH, payload)
    print(f"build_info: {short_sha} | {committed_at_ist}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Write DischargeLoop Git build metadata.")
    parser.add_argument(
        "--pre-commit",
        action="store_true",
        help="Stamp dischargeloop/commit_meta.json with current IST timestamp prior to commit.",
    )
    args = parser.parse_args()
    return write_commit_meta() if args.pre_commit else write_build_info()


if __name__ == "__main__":
    raise SystemExit(main())
