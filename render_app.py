#!/usr/bin/env python3
"""Serve the public landing page and run the Telegram bot in one process."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from flask import Flask, jsonify, send_from_directory

import bot

ROOT = Path(__file__).resolve().parent
app = Flask(__name__, static_folder=None)
_bot_thread: threading.Thread | None = None
_bot_start_lock = threading.Lock()
_last_health_log = 0.0


def _start_bot() -> None:
    global _bot_thread
    if _bot_thread is not None:
        return
    with _bot_start_lock:
        if _bot_thread is not None:
            return
        if not bot.BOT_TOKEN:
            print(f"Bot startup: token_configured=False pid={os.getpid()}", flush=True)
            return
        _bot_thread = threading.Thread(target=bot.main, name="telegram-polling", daemon=True)
        _bot_thread.start()
        print(f"Bot startup: token_configured=True pid={os.getpid()}", flush=True)


@app.before_request
def _ensure_bot_started() -> None:
    _start_bot()


@app.get("/")
def home():
    return send_from_directory(ROOT, "index.html")


@app.get("/health")
def health():
    global _last_health_log
    thread_alive = bool(_bot_thread and _bot_thread.is_alive())
    bot_ready = bool(bot.BOT_READY)
    ready = thread_alive and bot_ready
    now = time.monotonic()
    if not ready and now - _last_health_log >= 30:
        _last_health_log = now
        print(f"Bot health: pid={os.getpid()} token_configured={bool(bot.BOT_TOKEN)} "
              f"thread_alive={thread_alive} bot_ready={bot_ready}", flush=True)
    return jsonify({
        "ok": ready,
        "service": "VidLynxBot",
        "bot_thread_alive": thread_alive,
        "bot_ready": bot_ready,
    }), (200 if ready else 503)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port)
