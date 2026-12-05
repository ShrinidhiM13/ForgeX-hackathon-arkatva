"""Local WSGI/development entrypoint for DischargeLoop."""

from __future__ import annotations

from dischargeloop import create_app

app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True, use_reloader=False)
