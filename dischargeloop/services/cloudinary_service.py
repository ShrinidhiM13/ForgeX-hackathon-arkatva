"""Cloudinary authenticated storage and signed streaming helpers for call audio recordings."""

from __future__ import annotations

import base64
import hashlib
import logging
import re
import time
from typing import Any
from urllib.parse import urlencode, urlparse

import requests

from dischargeloop.config import Settings

logger = logging.getLogger(__name__)

_CLOUDINARY_ASSET_RE = re.compile(
    r"^https?://res\.cloudinary\.com/(?P<cloud>[^/]+)/(?P<resource_type>[^/]+)/(?P<delivery_type>authenticated|private|upload)/(?:s--[^/]+--/)?(?:v(?P<version>\d+)/)?(?P<tail>.+)$"
)
_CONTENT_TYPE_EXT = {
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/mp4": "mp4",
    "video/mp4": "mp4",
    "audio/x-m4a": "m4a",
    "audio/m4a": "m4a",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/ogg": "ogg",
    "application/ogg": "ogg",
    "audio/webm": "webm",
    "video/webm": "webm",
    "audio/aac": "aac",
}
_EXT_MIME_TYPE = {
    "mp3": "audio/mpeg",
    "mp4": "audio/mp4",
    "m4a": "audio/mp4",
    "wav": "audio/wav",
    "ogg": "audio/ogg",
    "webm": "audio/webm",
    "aac": "audio/aac",
}
_ALLOWED_EXTS = set(_EXT_MIME_TYPE)


def is_cloudinary_recording_url(url: str | None) -> bool:
    """Return True if a stored URL points to a Cloudinary media asset."""
    if not url or not isinstance(url, str):
        return False
    return bool(_CLOUDINARY_ASSET_RE.match(url.strip()))


def normalize_audio_content_type(content_type: str | None, *, fallback_ext: str = "mp4") -> str:
    """Return an HTML5 audio-friendly MIME type for streaming responses."""
    raw = (content_type or "").split(";")[0].strip().lower()
    if raw == "video/mp4":
        return "audio/mp4"
    if raw == "video/webm":
        return "audio/webm"
    if raw.startswith("audio/"):
        return raw
    return _EXT_MIME_TYPE.get(fallback_ext.lower(), "audio/mp4")


class CloudinaryAudioStorage:
    """Stores call recordings privately in Cloudinary and issues expiring signed playback URLs."""

    def __init__(self, settings: Settings, http_session: Any = None) -> None:
        self.settings = settings
        self.http = http_session or requests

    @property
    def is_configured(self) -> bool:
        """Return True when Cloudinary cloud name, API key, and secret are all present."""
        return bool(
            self.settings.cloudinary_cloud_name
            and self.settings.cloudinary_api_key
            and self.settings.cloudinary_api_secret
        )

    def sign_params(self, params: dict[str, Any]) -> str:
        """Compute Cloudinary API SHA-1 request signature over sorted non-empty parameters."""
        filtered = {
            k: v
            for k, v in params.items()
            if v is not None and v != "" and k not in {"file", "api_key", "resource_type", "signature"}
        }
        serialized = "&".join(f"{k}={filtered[k]}" for k in sorted(filtered))
        return hashlib.sha1((serialized + self.settings.cloudinary_api_secret).encode("utf-8")).hexdigest()

    def build_public_id(self, voice_call_id: int, room_name: str | None = None) -> str:
        """Return deterministic sanitized public_id inside the configured Cloudinary folder."""
        folder = self.settings.cloudinary_folder.strip("/") or "dischargeloop/call-recordings"
        if room_name:
            slug = re.sub(r"[^A-Za-z0-9_-]+", "_", room_name.strip()).strip("_")[:80]
            if slug:
                return f"{folder}/call_{voice_call_id}_{slug}"
        return f"{folder}/call_{voice_call_id}"

    @staticmethod
    def parse_asset_url(recording_url: str | None) -> dict[str, Any] | None:
        """Extract cloud, delivery type, version, public_id, and format from a Cloudinary URL."""
        if not recording_url:
            return None
        clean = recording_url.strip().split("?", 1)[0].split("#", 1)[0]
        match = _CLOUDINARY_ASSET_RE.match(clean)
        if not match:
            return None
        tail = match.group("tail")
        if "." in tail.rsplit("/", 1)[-1]:
            public_id, fmt = tail.rsplit(".", 1)
        else:
            public_id, fmt = tail, ""
        return {
            "cloud_name": match.group("cloud"),
            "resource_type": match.group("resource_type"),
            "delivery_type": match.group("delivery_type"),
            "version": int(match.group("version")) if match.group("version") else None,
            "public_id": public_id,
            "format": fmt.lower(),
        }

    @staticmethod
    def _detect_extension(source_url: str, content_type: str | None) -> str:
        mime = (content_type or "").split(";")[0].strip().lower()
        if mime in _CONTENT_TYPE_EXT:
            return _CONTENT_TYPE_EXT[mime]
        path = urlparse(source_url).path.lower()
        if "." in path.rsplit("/", 1)[-1]:
            ext = path.rsplit(".", 1)[-1]
            if ext in _ALLOWED_EXTS:
                return ext
        return "mp4"

    @staticmethod
    def _validate_downloaded_audio(resp: Any, source_url: str) -> tuple[bytes, str]:
        if not getattr(resp, "ok", False):
            status = getattr(resp, "status_code", "unknown")
            raise ValueError(f"Failed downloading source audio (HTTP {status}).")
        content = getattr(resp, "content", b"") or b""
        if not content:
            raise ValueError("Downloaded call recording is empty.")
        headers = getattr(resp, "headers", {}) or {}
        content_type = str(headers.get("Content-Type") or headers.get("content-type") or "").lower()
        mime = content_type.split(";")[0].strip()
        if mime in {"text/html", "application/xml", "text/xml", "application/json"}:
            raise ValueError(f"Source URL returned non-audio content ({mime}).")
        ext = CloudinaryAudioStorage._detect_extension(source_url, content_type)
        return content, ext

    def build_asset_reference(self, upload_data: dict[str, Any]) -> str:
        """Build the unsigned canonical authenticated Cloudinary asset URI for safe DB storage."""
        cloud = self.settings.cloudinary_cloud_name
        resource_type = upload_data.get("resource_type") or "video"
        delivery_type = upload_data.get("type") or self.settings.cloudinary_delivery_type or "authenticated"
        public_id = upload_data["public_id"]
        fmt = upload_data.get("format") or ""
        version = upload_data.get("version")
        version_seg = f"v{version}/" if version else ""
        ext_seg = f".{fmt}" if fmt else ""
        return f"https://res.cloudinary.com/{cloud}/{resource_type}/{delivery_type}/{version_seg}{public_id}{ext_seg}"

    def archive_remote_audio(
        self,
        source_url: str | None,
        *,
        voice_call_id: int,
        room_name: str | None = None,
    ) -> str | None:
        """Download call audio from HeyKoala and upload it privately to Cloudinary."""
        if not source_url or not str(source_url).strip():
            return None
        clean_source = str(source_url).strip()
        if not self.is_configured:
            return clean_source
        if is_cloudinary_recording_url(clean_source):
            return clean_source

        resp = self.http.get(clean_source, timeout=45)
        audio_bytes, ext = self._validate_downloaded_audio(resp, clean_source)
        mime_type = _EXT_MIME_TYPE.get(ext, "audio/mp4")

        delivery_type = self.settings.cloudinary_delivery_type or "authenticated"
        public_id = self.build_public_id(voice_call_id, room_name=room_name)
        timestamp = int(time.time())
        signable = {
            "invalidate": "true",
            "overwrite": "true",
            "public_id": public_id,
            "timestamp": timestamp,
            "type": delivery_type,
        }
        signature = self.sign_params(signable)
        upload_url = f"https://api.cloudinary.com/v1_1/{self.settings.cloudinary_cloud_name}/video/upload"
        up_resp = self.http.post(
            upload_url,
            data={
                **signable,
                "api_key": self.settings.cloudinary_api_key,
                "signature": signature,
            },
            files={"file": (f"call_{voice_call_id}.{ext}", audio_bytes, mime_type)},
            timeout=60,
        )
        up_resp.raise_for_status()
        payload = up_resp.json()
        return self.build_asset_reference(payload)

    def build_signed_download_url(self, recording_url: str, *, ttl_seconds: int = 300) -> str:
        """Generate a short-lived signed Cloudinary API download URL for authenticated delivery."""
        parsed = self.parse_asset_url(recording_url)
        if not parsed or not self.is_configured:
            return recording_url

        now_ts = int(time.time())
        expires_at = now_ts + max(30, int(ttl_seconds))
        params: dict[str, Any] = {
            "expires_at": expires_at,
            "public_id": parsed["public_id"],
            "timestamp": now_ts,
            "type": parsed["delivery_type"],
        }
        if parsed["format"]:
            params["format"] = parsed["format"]
        signature = self.sign_params(params)
        query = urlencode(
            {
                **params,
                "api_key": self.settings.cloudinary_api_key,
                "signature": signature,
            }
        )
        return f"https://api.cloudinary.com/v1_1/{parsed['cloud_name']}/{parsed['resource_type']}/download?{query}"

    def build_signed_cdn_url(self, recording_url: str) -> str:
        """Generate a Cloudinary signed CDN delivery URL (`s--<sig>--`) for authenticated assets."""
        parsed = self.parse_asset_url(recording_url)
        if not parsed or not self.is_configured:
            return recording_url
        version_seg = f"v{parsed['version']}/" if parsed["version"] else ""
        ext_seg = f".{parsed['format']}" if parsed["format"] else ""
        to_sign = f"{version_seg}{parsed['public_id']}{ext_seg}"
        digest = hashlib.sha1((to_sign + self.settings.cloudinary_api_secret).encode("utf-8")).digest()
        sig = base64.urlsafe_b64encode(digest).decode("ascii")[:8]
        return (
            f"https://res.cloudinary.com/{parsed['cloud_name']}/{parsed['resource_type']}/"
            f"{parsed['delivery_type']}/s--{sig}--/{to_sign}"
        )

    def fetch_playback_stream(
        self,
        recording_url: str,
        *,
        range_header: str | None = None,
        ttl_seconds: int = 300,
    ) -> tuple[Any, str, str, str]:
        """Open a stream to either a signed Cloudinary download URL or a legacy external recording."""
        parsed = self.parse_asset_url(recording_url)
        storage_kind = "cloudinary" if parsed else "external"
        if parsed and self.is_configured:
            target_url = self.build_signed_download_url(recording_url, ttl_seconds=ttl_seconds)
            ext = parsed["format"] or "mp4"
        else:
            target_url = recording_url
            ext = self._detect_extension(recording_url, None)

        req_headers = {"Range": range_header} if range_header else {}
        upstream = self.http.get(target_url, headers=req_headers, stream=True, timeout=30)
        headers = getattr(upstream, "headers", {}) or {}
        raw_ct = headers.get("Content-Type") or headers.get("content-type")
        mime_type = normalize_audio_content_type(raw_ct, fallback_ext=ext)
        return upstream, mime_type, ext, storage_kind

    def delete_recording(self, recording_url: str) -> bool:
        """Delete an authenticated/private call recording from Cloudinary."""
        parsed = self.parse_asset_url(recording_url)
        if not parsed or not self.is_configured:
            return False
        timestamp = int(time.time())
        params = {
            "invalidate": "true",
            "public_id": parsed["public_id"],
            "timestamp": timestamp,
            "type": parsed["delivery_type"],
        }
        signature = self.sign_params(params)
        resp = self.http.post(
            f"https://api.cloudinary.com/v1_1/{parsed['cloud_name']}/{parsed['resource_type']}/destroy",
            data={**params, "api_key": self.settings.cloudinary_api_key, "signature": signature},
            timeout=20,
        )
        resp.raise_for_status()
        return resp.json().get("result") in {"ok", "not found"}
