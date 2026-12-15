#!/usr/bin/env python3
"""Serve the public landing page and run the Telegram bot in one process."""
from __future__ import annotations

import os
import threading
from pathlib import Path

from flask import Flask, jsonify, send_from_directory

import bot

ROOT = Path(__file__).resolve().parent
app = Flask(__name__, static_folder=None)
_bot_thread: threading.Thread | None = None


def _start_bot() -> None:
    global _bot_thread
    if not bot.BOT_TOKEN:
        return
    _bot_thread = threading.Thread(target=bot.main, name="telegram-polling", daemon=True)
    _bot_thread.start()


_start_bot()


@app.get("/")
def home():
    return send_from_directory(ROOT, "index.html")


@app.get("/health")
def health():
    ready = bool(_bot_thread and _bot_thread.is_alive() and bot.BOT_READY)
    return jsonify({"ok": ready, "service": "VidLynxBot"}), (200 if ready else 503)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port)
