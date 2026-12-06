"""Tests for Cloudinary authenticated call audio archival, signed URLs, and RBAC streaming."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

from sqlalchemy import select

from dischargeloop import create_app
from dischargeloop.config import Settings
from dischargeloop.models import Patient, User, VoiceCall, utcnow
from dischargeloop.security import hash_password
from dischargeloop.services.cloudinary_service import CloudinaryAudioStorage, is_cloudinary_recording_url
from dischargeloop.services.redis_store import RedisStore
from tests.conftest import FakeHeyKoalaClient, make_mock_llm_handler


class _FakeHttpResponse:
    def __init__(self, *, status_code=200, content=b"", headers=None, json_data=None):
        self.status_code = status_code
        self.ok = 200 <= status_code < 400
        self.content = content
        self.headers = headers or {}
        self._json_data = json_data
        self.closed = False

    def json(self):
        return self._json_data

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size=65536):
        if self.content:
            yield self.content

    def close(self):
        self.closed = True


class _FakeCloudinaryHttp:
    def __init__(self):
        self.gets: list[dict] = []
        self.posts: list[dict] = []
        self.source_bytes = b"FTYPMP4_TEST_CALL_AUDIO_BYTES_" + b"\x00\x01\x02" * 50

    def get(self, url, headers=None, stream=False, timeout=30):
        self.gets.append({"url": url, "headers": headers or {}, "stream": stream})
        if "expired-xml.test" in url:
            return _FakeHttpResponse(
                status_code=403,
                content=b"<Error><Code>AccessDenied</Code></Error>",
                headers={"Content-Type": "application/xml"},
            )
        if "range-206" in str((headers or {}).get("Range", "")) or (headers and "Range" in headers):
            start, _, end = headers["Range"].replace("bytes=", "").partition("-")
            s_idx = int(start or 0)
            e_idx = int(end) if end else len(self.source_bytes) - 1
            chunk = self.source_bytes[s_idx : e_idx + 1]
            return _FakeHttpResponse(
                status_code=206,
                content=chunk,
                headers={
                    "Content-Type": "video/mp4",
                    "Content-Range": f"bytes {s_idx}-{e_idx}/{len(self.source_bytes)}",
                    "Content-Length": str(len(chunk)),
                    "Accept-Ranges": "bytes",
                },
            )
        return _FakeHttpResponse(
            status_code=200,
            content=self.source_bytes,
            headers={"Content-Type": "video/mp4", "Content-Length": str(len(self.source_bytes)), "Accept-Ranges": "bytes"},
        )

    def post(self, url, data=None, files=None, timeout=60):
        self.posts.append({"url": url, "data": data, "files": files})
        pub_id = data["public_id"]
        return _FakeHttpResponse(
            status_code=200,
            json_data={
                "public_id": pub_id,
                "version": 1796534000,
                "format": "mp4",
                "resource_type": "video",
                "type": data.get("type", "authenticated"),
            },
        )


def _cloudinary_settings(tmp_path) -> Settings:
    return Settings(
        flask_env="testing",
        secret_key="test-secret-key",
        app_base_url="http://localhost:5000",
        is_serverless=False,
        upload_dir=str(tmp_path / "uploads"),
        database_url="sqlite:///:memory:",
        mysql_host="localhost",
        mysql_port=3306,
        mysql_database="test",
        mysql_user="test",
        redis_uri="",
        redis_allowed_prefixes=("cache:", "app:"),
        openai_base_url="https://openrouter.ai/api/v1",
        openai_api_key="test-key",
        llm_model_haiku="anthropic/claude-haiku-5.5",
        llm_model_sonnet="anthropic/claude-sonnet-5.5",
        llm_model_opus="anthropic/claude-opus-5.5",
        heykoala_base_url="https://worker.heykoala.ai",
        heykoala_api_key="test-hk-key",
        heykoala_from_number="+918031087499",
        heykoala_sip_trunk_id="ST_hcrgU6zDM4Au",
        heykoala_webhook_url="http://localhost:5000/webhooks/heykoala/config",
        cloudinary_cloud_name="demo_cloud",
        cloudinary_api_key="key123",
        cloudinary_api_secret="sec456",
        cloudinary_folder="dischargeloop/call-recordings",
        cloudinary_delivery_type="authenticated",
        enable_scheduler=False,
        max_call_retries=2,
        retry_interval_minutes=15,
    )


def test_cloudinary_archive_upload_signing_and_validation(tmp_path):
    settings = _cloudinary_settings(tmp_path)
    fake_http = _FakeCloudinaryHttp()
    storage = CloudinaryAudioStorage(settings, http_session=fake_http)

    # 1. Remote S3 presigned audio is downloaded and uploaded with type=authenticated + valid SHA-1 signature
    archived = storage.archive_remote_audio(
        "https://s3.ap-south-1.amazonaws.com/rec/room-42.mp4?X-Amz-Signature=abc",
        voice_call_id=42,
        room_name="outbound-room-42",
    )
    assert archived == "https://res.cloudinary.com/demo_cloud/video/authenticated/v1796534000/dischargeloop/call-recordings/call_42_outbound-room-42.mp4"
    assert is_cloudinary_recording_url(archived) is True
    assert len(fake_http.posts) == 1
    up_data = fake_http.posts[0]["data"]
    assert up_data["type"] == "authenticated"
    assert up_data["overwrite"] == "true"
    assert up_data["public_id"] == "dischargeloop/call-recordings/call_42_outbound-room-42"

    # Re-archiving an already stored Cloudinary URL must be a no-op
    assert storage.archive_remote_audio(archived, voice_call_id=42, room_name="outbound-room-42") == archived
    assert len(fake_http.posts) == 1

    # 2. Signed download URL embeds expires_at + SHA-1 signature
    signed_dl = storage.build_signed_download_url(archived, ttl_seconds=120)
    parsed = urlparse(signed_dl)
    qs = parse_qs(parsed.query)
    assert parsed.path == "/v1_1/demo_cloud/video/download"
    assert qs["type"] == ["authenticated"]
    assert qs["public_id"] == ["dischargeloop/call-recordings/call_42_outbound-room-42"]
    expected_sign_str = (
        f"expires_at={qs['expires_at'][0]}&format=mp4&public_id={qs['public_id'][0]}"
        f"&timestamp={qs['timestamp'][0]}&type=authenticated" + "sec456"
    )
    assert qs["signature"][0] == hashlib.sha1(expected_sign_str.encode("utf-8")).hexdigest()

    # 3. Non-audio error responses (403/404 S3 XML) are rejected cleanly
    try:
        storage.archive_remote_audio("https://expired-xml.test/rec.mp4", voice_call_id=99, room_name="bad")
        raise AssertionError("Expected ValueError on expired XML response")
    except ValueError:
        pass


def test_webhook_sync_and_protected_audio_streaming(tmp_path, monkeypatch):
    settings = _cloudinary_settings(tmp_path)
    fake_http = _FakeCloudinaryHttp()
    storage = CloudinaryAudioStorage(settings, http_session=fake_http)
    fake_koala = FakeHeyKoalaClient()
    app = create_app(
        settings_override=settings,
        redis_store_override=RedisStore(redis_uri=""),
        llm_mock_handler=make_mock_llm_handler([]),
        heykoala_client_override=fake_koala,
        cloudinary_storage_override=storage,
    )
    db = app.extensions["db"]
    db.create_all()

    with db.session_scope() as s:
        admin = User(email="admin@t.local", full_name="Admin", role="admin", password_hash=hash_password("pass123"))
        doc1 = User(email="doc1@t.local", full_name="Dr One", role="doctor", password_hash=hash_password("pass123"))
        doc2 = User(email="doc2@t.local", full_name="Dr Two", role="doctor", password_hash=hash_password("pass123"))
        s.add_all([admin, doc1, doc2])
        s.flush()
        patient = Patient(
            mrn="MRN-CLD-1",
            full_name="Asha Patel",
            phone="+919876500001",
            assigned_doctor_id=doc1.id,
        )
        s.add(patient)
        s.flush()
        vc_webhook = VoiceCall(
            patient_id=patient.id,
            recipient_type="patient",
            to_number=patient.phone,
            from_number="+918031087499",
            sip_trunk_id="ST_test",
            call_purpose="follow_up",
            language="en",
            scheduled_for=utcnow(),
            status="in_progress",
            room_name="room-wh-cld",
        )
        vc_sync = VoiceCall(
            patient_id=patient.id,
            recipient_type="patient",
            to_number=patient.phone,
            from_number="+918031087499",
            sip_trunk_id="ST_test",
            call_purpose="follow_up",
            language="en",
            scheduled_for=utcnow(),
            status="completed",
            outcome="confirmed",
            room_name="room-sync-cld",
        )
        s.add_all([vc_webhook, vc_sync])
        s.flush()
        vc_wh_id, vc_sync_id, pat_id = vc_webhook.id, vc_sync.id, patient.id

    # 1. Webhook auto-archives recording_url securely in Cloudinary
    wh_resp = app.test_client().post(
        "/webhooks/heykoala/events",
        json={
            "event_type": "call_ended",
            "room_name": "room-wh-cld",
            "transcript": "Yes, I confirm my appointment tomorrow.",
            "recording_url_signed": "https://heykoala.s3.test/livekit/room-wh-cld.mp4",
        },
    )
    assert wh_resp.status_code == 200
    with db.session_scope() as s:
        stored = s.get(VoiceCall, vc_wh_id)
        assert stored.recording_url.startswith("https://res.cloudinary.com/demo_cloud/video/authenticated/")
        assert "room-wh-cld" in stored.recording_url

    # 2. Unauthenticated client cannot stream audio
    anon_client = app.test_client()
    assert anon_client.get(f"/calls/{vc_wh_id}/audio").status_code == 302
    assert anon_client.get(f"/api/calls/{vc_wh_id}/audio").status_code == 401

    # 3. Doctor NOT assigned to patient gets 403 Forbidden
    other_client = app.test_client()
    other_client.post("/login", data={"email": "doc2@t.local", "password": "pass123"})
    assert other_client.get(f"/calls/{vc_wh_id}/audio").status_code == 403
    assert other_client.get(f"/api/calls/{vc_wh_id}/audio").status_code == 403

    # 4. Assigned doctor streams audio via protected route (200 full & 206 Range seeking)
    doc_client = app.test_client()
    doc_client.post("/login", data={"email": "doc1@t.local", "password": "pass123"})
    stream_resp = doc_client.get(f"/calls/{vc_wh_id}/audio")
    assert stream_resp.status_code == 200
    assert stream_resp.mimetype == "audio/mp4"
    assert stream_resp.headers["X-Recording-Storage"] == "cloudinary"
    assert "no-store" in stream_resp.headers["Cache-Control"]
    assert stream_resp.data == fake_http.source_bytes

    range_resp = doc_client.get(f"/calls/{vc_wh_id}/audio", headers={"Range": "bytes=0-15"})
    assert range_resp.status_code == 206
    assert range_resp.headers["Content-Range"].startswith("bytes 0-15/")
    assert len(range_resp.data) == 16

    # 5. Manual sync archives HeyKoala /recordings audio to Cloudinary & returns playback_url
    monkeypatch.setattr(
        fake_koala,
        "get_recordings",
        lambda room: {
            "room_name": room,
            "recording_url": f"https://heykoala.s3.test/rec/{room}.mp4",
            "transcript_url": "",
        },
    )
    sync_resp = doc_client.post(f"/api/calls/{vc_sync_id}/sync")
    assert sync_resp.status_code == 200
    sync_json = sync_resp.get_json()
    assert sync_json["recording_storage"] == "cloudinary"
    assert sync_json["playback_url"] == f"/calls/{vc_sync_id}/audio"
    assert sync_json["recording_url"].startswith("https://res.cloudinary.com/demo_cloud/video/authenticated/")

    # 6. Calls page & patient detail render protected /calls/<id>/audio + Private Cloud Archive badge
    calls_html = doc_client.get("/calls").get_data(as_text=True)
    assert f'src="/calls/{vc_wh_id}/audio"' in calls_html
    assert "Private Cloud Archive" in calls_html
    detail_html = doc_client.get(f"/patients/{pat_id}").get_data(as_text=True)
    assert f'src="/calls/{vc_sync_id}/audio"' in detail_html
