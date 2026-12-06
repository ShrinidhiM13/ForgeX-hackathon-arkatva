"""Generate dischargeloop/build_info.json from Git HEAD (safe for hooks & builds)."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from dischargeloop.build_info import write_build_info  # noqa: E402


def main() -> int:
    info = write_build_info(repo_root=REPO_ROOT)
    if info is None:
        print("build_info: skipped (no git metadata found)")
        return 0
    print(f"build_info: {info['commit_id']} | {info['committed_at_ist']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
