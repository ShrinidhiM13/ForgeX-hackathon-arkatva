"""Vercel serverless WSGI entrypoint."""

from __future__ import annotations

from dischargeloop import create_app

app = create_app()
