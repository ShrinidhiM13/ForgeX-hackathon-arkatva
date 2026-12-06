"""Unit tests verifying git commit ID + IST timestamp build_info and UI footer rendering."""

from __future__ import annotations

import json
import re
from pathlib import Path

from dischargeloop.build_info import get_build_info, write_build_info


def test_build_info_git_json_and_env_fallbacks(tmp_path, monkeypatch):
    # 1. Reading actual repository git metadata returns non-empty 7+ char SHA & IST time
    repo_info = get_build_info()
    assert re.fullmatch(r"[0-9a-f]{7,12}", repo_info["commit_id"])
    assert "IST" in repo_info["committed_at_ist"]

    # 2. Without .git, falls back cleanly to pre-generated build_info.json
    no_git_root = tmp_path / "app"
    no_git_root.mkdir()
    json_path = tmp_path / "build_info.json"
    json_path.write_text(
        json.dumps(
            {
                "commit_id": "abc1234",
                "commit_sha": "abc1234567890",
                "committed_at_iso": "2026-12-06T06:20:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    file_info = get_build_info(repo_root=no_git_root, info_path=json_path)
    assert file_info["commit_id"] == "abc1234"
    assert file_info["committed_at_ist"] == "06 Dec 2026, 11:50 AM IST"

    # write_build_info without .git must preserve existing stamped build_info.json
    preserved = write_build_info(repo_root=no_git_root, output_path=json_path)
    assert preserved is not None
    assert preserved["commit_id"] == "abc1234"

    # 3. Without .git or build_info.json, merges VERCEL_GIT_COMMIT_SHA with tracked commit_meta.json
    missing_json = tmp_path / "missing.json"
    meta_json = tmp_path / "commit_meta.json"
    meta_json.write_text(
        json.dumps(
            {
                "committed_at_iso": "2026-12-06T12:01:00+05:30",
                "committed_at_ist": "06 Dec 2026, 12:01 PM IST",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("VERCEL_GIT_COMMIT_SHA", "deadbeef1234567890")
    env_info = get_build_info(repo_root=no_git_root, info_path=missing_json, meta_path=meta_json)
    assert env_info["commit_id"] == "deadbee"
    assert env_info["committed_at_ist"] == "06 Dec 2026, 12:01 PM IST"


def test_commit_id_and_time_rendered_in_footers_and_health(test_context):
    client = test_context["client"]
    info = get_build_info()
    cid = info["commit_id"]
    ctime = info["committed_at_ist"]

    health_resp = client.get("/api/health")
    health_data = health_resp.get_json()
    assert health_data["commit_id"] == cid
    assert health_data["committed_at_ist"] == ctime

    landing_html = client.get("/").get_data(as_text=True)
    assert f'data-build-commit="{cid}"' in landing_html
    assert ctime in landing_html

    login_html = client.get("/login").get_data(as_text=True)
    assert f'data-build-commit="{cid}"' in login_html
    assert ctime in login_html

    client.post("/login", data={"email": "doc@test.local", "password": "pass123"})
    calls_html = client.get("/calls").get_data(as_text=True)
    assert f'data-build-commit="{cid}"' in calls_html
    assert ctime in calls_html
