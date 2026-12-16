#!/usr/bin/env python3
"""Telegram bot factory flow. External APIs are injectable for local mock tests."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

GITHUB_API = "https://api.github.com"
RENDER_API = "https://api.render.com/v1"
CONFIG_ENV = "FACTORY_CONFIG_RECORD"
CONFIG_CHUNK_SIZE = 50_000
CONFIG_CHUNK_MARKER = "split:1:"
TOKEN_ENV_REFERENCE = "${TELEGRAM_BOT_TOKEN}"
FACTORY_SERVICE_NAME = re.compile(r"^vidlynx-\d+-[0-9a-f]{32}$")
APK_TEMPLATE_MAX_BYTES = 20_000_000
APK_MAX_UNCOMPRESSED_BYTES = 256_000_000
APK_MAX_ENTRIES = 10_000
APK_CONNECTION_PATH = "assets/connection.json"
APK_HOST_PLACEHOLDER = "urlwahm"
APK_SIGNING_KEYSTORE_B64_ENV = "APK_SIGNING_KEYSTORE_B64"
APK_SIGNING_KEYSTORE_PATH_ENV = "APK_SIGNING_KEYSTORE_PATH"
APK_SIGNING_PASSWORD_ENV = "APK_SIGNING_KEYSTORE_PASSWORD"
APK_SIGNING_KEY_PASSWORD_ENV = "APK_SIGNING_KEY_PASSWORD"
APK_SIGNING_ALIAS_ENV = "APK_SIGNING_KEY_ALIAS"
APK_SIGNING_MIN_SDK_ENV = "APK_SIGNING_MIN_SDK_VERSION"
APK_SIGNER_ENV = "APK_SIGNER"
APK_ZIPALIGN_ENV = "APK_ZIPALIGN"

TelegramCall = Callable[[str, dict[str, Any] | None], Any]
SendCall = Callable[[int, str, list[list[dict[str, str]]] | None], Any]
DocumentCall = Callable[[int, str, bytes, str], Any]
DeleteCall = Callable[[int, int], bool]
HttpCall = Callable[..., tuple[int, Any]]


class FactoryController:
    def __init__(
        self,
        *,
        bot_token: str,
        admin_id: int,
        state_dir: Path,
        telegram: TelegramCall,
        send_message: SendCall,
        send_document: DocumentCall | None = None,
        delete_message: DeleteCall,
        http_request: HttpCall,
        service_id: str | None = None,
        render_request: HttpCall | None = None,
        saved_render_key: Callable[[], str | None] | None = None,
    ) -> None:
        self.bot_token = bot_token
        self.admin_id = int(admin_id)
        self.state_dir = Path(state_dir)
        self.config_file = self.state_dir / "factory-settings.enc"
        self.telegram = telegram
        self.send_message = send_message
        self.send_document = send_document
        self.delete_message = delete_message
        self.http_request = http_request
        self.render_request = render_request or self._render_request
        self.service_id = service_id
        self.saved_render_key = saved_render_key
        self.sessions: dict[int, dict[str, Any]] = {}
        self._callback_message: tuple[int, int] | None = None

    @staticmethod
    def button(text: str, data: str) -> dict[str, str]:
        return {"text": text, "callback_data": data}

    def _send(self, chat_id: int, text: str,
              keyboard: list[list[dict[str, str]]] | None = None) -> int | None:
        callback_message = self._callback_message
        if callback_message and callback_message[0] == int(chat_id):
            self._callback_message = None
            payload = {
                "chat_id": callback_message[0],
                "message_id": callback_message[1],
                "text": text,
                "disable_web_page_preview": True,
                "reply_markup": {"inline_keyboard": keyboard or []},
            }
            try:
                self.telegram("editMessageText", payload)
                return callback_message[1]
            except Exception as exc:
                if "message_not_modified" in str(exc).lower() or "message is not modified" in str(exc).lower():
                    return callback_message[1]
        result = self.send_message(chat_id, text, keyboard)
        if isinstance(result, dict):
            try:
                message_id = int(result.get("message_id", 0))
                return message_id if message_id > 0 else None
            except (TypeError, ValueError):
                return None
        return None

    def _progress(self, chat_id: int, state: dict[str, Any], text: str,
                  keyboard: list[list[dict[str, str]]] | None = None) -> None:
        message_id = state.get("progress_message_id")
        try:
            message_id = int(message_id or 0)
        except (TypeError, ValueError):
            message_id = 0
        if message_id > 0:
            self._callback_message = (int(chat_id), message_id)
        updated_id = self._send(chat_id, text, keyboard)
        if updated_id:
            state["progress_message_id"] = updated_id

    def _animate_progress(self, chat_id: int, state: dict[str, Any], label: str) -> None:
        try:
            message_id = int(state.get("progress_message_id") or 0)
        except (TypeError, ValueError):
            message_id = 0
        if message_id < 1:
            return
        for frame in ("◐", "◓", "◑", "◒"):
            try:
                self.telegram("editMessageText", {
                    "chat_id": int(chat_id),
                    "message_id": message_id,
                    "text": f"╭━━ ⚡ VIDLYNX • BOT FACTORY ━━╮\n\n{frame} {label}\n\nالمحرّك يعمل على تجهيز طلبك…",
                    "disable_web_page_preview": True,
                })
            except Exception:
                return
            if frame != "◒":
                time.sleep(0.24)

    def _render_request(self, token: str, method: str, path: str, body: Any = None,
                        timeout: int = 25) -> tuple[int, Any]:
        return self.http_request(
            RENDER_API + path,
            method=method,
            body=body,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        )

    def _github_request(self, token: str, method: str, path: str,
                        body: Any = None, timeout: int = 25) -> tuple[int, Any]:
        return self.http_request(
            GITHUB_API + path,
            method=method,
            body=body,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "VidLynxBot-Factory",
            },
            timeout=timeout,
        )

    def _cipher(self, salt: bytes) -> Fernet:
        if not self.bot_token:
            raise ValueError("encryption key unavailable")
        kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=600_000)
        key = base64.urlsafe_b64encode(kdf.derive(self.bot_token.encode("utf-8")))
        return Fernet(key)

    def _decode_record(self, serialized: str) -> dict[str, Any]:
        record = json.loads(serialized)
        if not isinstance(record, dict) or record.get("version") != 1:
            raise ValueError("invalid settings record")
        salt = base64.b64decode(record["salt"], validate=True)
        payload = self._cipher(salt).decrypt(record["ciphertext"].encode("ascii"))
        config = json.loads(payload.decode("utf-8"))
        if not isinstance(config, dict):
            raise ValueError("invalid settings")
        return config

    def load_settings(self) -> dict[str, Any] | None:
        record = os.environ.get(CONFIG_ENV, "")
        if record.startswith(CONFIG_CHUNK_MARKER):
            try:
                _, _, revision, count = record.split(":")
                if not re.fullmatch(r"[0-9a-f]{16}", revision) or not 1 <= int(count) <= 1000:
                    return None
                pieces = [os.environ.get(f"FACTORY_CONFIG_PART_{revision}_{index}", "")
                          for index in range(int(count))]
                if not all(pieces):
                    return None
                record = "".join(pieces)
            except (TypeError, ValueError):
                return None
        if not record and self.config_file.exists():
            self.config_file.chmod(stat.S_IRUSR | stat.S_IWUSR)
            record = self.config_file.read_text(encoding="utf-8")
        if not record:
            return None
        try:
            return self._decode_record(record)
        except Exception:
            return None

    def _encrypted_record(self, config: dict[str, Any]) -> str:
        salt = secrets.token_bytes(16)
        encrypted = self._cipher(salt).encrypt(
            json.dumps(config, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        return json.dumps({
            "version": 1,
            "salt": base64.b64encode(salt).decode("ascii"),
            "ciphertext": encrypted.decode("ascii"),
        }, separators=(",", ":"))

    def _persist_settings(self, config: dict[str, Any]) -> tuple[bool, str]:
        """Persist encrypted config; when hosted, keep an encrypted copy in Render env vars."""
        serialized = self._encrypted_record(config)
        render_key = str(config.get("render_key") or "")
        if not render_key and self.saved_render_key is not None:
            try:
                render_key = str(self.saved_render_key() or "")
            except Exception:
                render_key = ""
        service_id = self.service_id or os.environ.get("FACTORY_SERVICE_ID") or os.environ.get("RENDER_SERVICE_ID")
        if not service_id or not render_key:
            return False, "تعذر الحفظ الدائم: مفتاح Render المحفوظ أو معرف خدمة Render غير متاح؛ لم أغيّر الإعدادات."
        env_path = f"/services/{urllib.parse.quote(service_id, safe='')}/env-vars/"
        old_marker = os.environ.get(CONFIG_ENV, "")
        new_parts: dict[str, str] = {}
        new_record = serialized
        if len(serialized.encode("utf-8")) > CONFIG_CHUNK_SIZE:
            revision = secrets.token_hex(8)
            chunks = [serialized[i:i + CONFIG_CHUNK_SIZE]
                      for i in range(0, len(serialized), CONFIG_CHUNK_SIZE)]
            if len(chunks) > 1000:
                return False, "الإعدادات المشفّرة أكبر من حد التخزين المدعوم."
            new_parts = {f"FACTORY_CONFIG_PART_{revision}_{i}": value
                         for i, value in enumerate(chunks)}
            new_record = f"{CONFIG_CHUNK_MARKER}{revision}:{len(chunks)}"
        try:
            for name, value in new_parts.items():
                status, _ = self.render_request(render_key, "PUT", env_path + name, {"value": value}, timeout=25)
                if status not in (200, 201):
                    return False, f"رفض Render حفظ جزء من الإعدادات (HTTP {status})."
            status, _ = self.render_request(render_key, "PUT", env_path + CONFIG_ENV, {"value": new_record}, timeout=25)
        except Exception:
            return False, "تعذر حفظ الإعدادات المشفّرة في Render؛ لم أؤكد الحفظ."
        if status not in (200, 201):
            return False, f"رفض Render حفظ الإعدادات المشفّرة (HTTP {status})؛ لم أؤكد الحفظ."
        try:
            self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(self.state_dir, 0o700)
            temp = self.state_dir / (".factory-settings-" + secrets.token_hex(8) + ".tmp")
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self.config_file)
            os.chmod(self.config_file, 0o600)
            os.environ.update(new_parts)
            os.environ[CONFIG_ENV] = new_record
        except Exception:
            return False, "تعذر حفظ الإعدادات المشفّرة على الجهاز."
        match = re.fullmatch(r"split:1:([0-9a-f]{16}):([0-9]+)", old_marker)
        if match and 1 <= int(match.group(2)) <= 1000:
            for index in range(int(match.group(2))):
                name = f"FACTORY_CONFIG_PART_{match.group(1)}_{index}"
                try:
                    self.render_request(render_key, "DELETE", env_path + name, timeout=25)
                    os.environ.pop(name, None)
                except Exception:
                    pass
        return True, "حُفظ القالب مشفّرًا في إعدادات خدمة Render الدائمة."

    @staticmethod
    def _valid_bot_token(token: str) -> bool:
        return bool(re.fullmatch(r"\d{5,}:[A-Za-z0-9_-]{20,}", token.strip()))

    @staticmethod
    def _private_chat(message: dict[str, Any]) -> tuple[int | None, int | None]:
        user = message.get("from") or {}
        chat = message.get("chat") or {}
        if chat.get("type") != "private":
            return None, None
        try:
            uid, chat_id = int(user.get("id")), int(chat.get("id"))
        except (TypeError, ValueError):
            return None, None
        if uid != chat_id:
            return None, None
        return uid, chat_id

    def _ask_for_start(self, chat_id: int) -> None:
        self._send(chat_id,
                   "╭━━ ⚡ VIDLYNX • BOT FACTORY ━━╮\n"
                   "│ منصتك الذكية لتصنيع بوت تيليجرام خاص بك\n"
                   "╰━━━━━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
                   "ابدأ الإنشاء؛ وسيُعيّن حسابك مالكًا للبوت تلقائيًا.",
                   [[self.button("⚡ إنشاء بوت جديد", "make_bot")]])

    def _start_admin(self, chat_id: int) -> None:
        previous = self.sessions.get(self.admin_id, {})
        draft = previous.get("admin", {}) if isinstance(previous, dict) else {}
        self.sessions[self.admin_id] = {"stage": "admin_menu", "admin": draft if isinstance(draft, dict) else {}}
        self._admin_dashboard(chat_id, self.sessions[self.admin_id])

    def _admin_values(self, state: dict[str, Any] | None) -> dict[str, Any]:
        config = dict(self.load_settings() or {})
        draft = (state or {}).get("admin", {})
        if isinstance(draft, dict):
            config.update({key: value for key, value in draft.items() if value not in (None, "", [])})
        return config

    def _admin_keyboard(self, service_count: str = "—") -> list[list[dict[str, str]]]:
        return [
            [self.button("رفع قالب", "admin_template"), self.button("ربط Render", "admin_render")],
            [self.button("رفع قالب APK", "admin_apk_template"), self.button("ربط GitHub", "admin_github")],
            [self.button("حالة الإعداد", "admin_status")],
            [self.button(f"🗑 حذف خدمات المصنع ({service_count})", "factory_delete_all")],
        ]

    @staticmethod
    def _template_is_ready(config: dict[str, Any]) -> bool:
        source = str(config.get("server_js") or "").strip()
        try:
            data = json.loads(str(config.get("data_json") or ""))
            package = json.loads(str(config.get("package_json") or ""))
        except Exception:
            return False
        return (
            bool(source)
            and isinstance(data, dict)
            and data.get("token") == TOKEN_ENV_REFERENCE
            and all(key in data for key in ("id", "host"))
            and isinstance(package, dict)
            and isinstance(package.get("scripts"), dict)
            and bool(package["scripts"].get("start"))
        )

    def _admin_dashboard(self, chat_id: int, state: dict[str, Any] | None = None,
                         note: str = "") -> None:
        config = self._admin_values(state)
        template = "🟢 جاهز" if self._template_is_ready(config) else "⚪ غير مرفوع"
        apk_template = "🟢 جاهز" if config.get("apk_template_file_id") and config.get("apk_template_sha256") else "⚪ غير مرفوع"
        apk_signing = "🟢 مضبوط" if self._apk_signing_configured() else "⚪ غير مضبوط"
        render = "🟢 متصل" if config.get("render_key") and config.get("render_owner_id") else "⚪ غير مربوط"
        github = "🟢 متصل" if config.get("github_token") and config.get("github_login") else "⚪ غير مربوط"
        service_count = "—"
        if config.get("render_key") and config.get("render_owner_id"):
            try:
                service_count = str(len(self._factory_services(config)))
            except Exception:
                service_count = "غير متاح"
        lines = [
            "╭━━━━━━ ⚡ VIDLYNX • FACTORY ━━━━━━╮",
            "│ منظومة متقدمة لتصنيع وإدارة بوتات تيليجرام",
            "├────────────────────────────",
            f"│ القالب          {template}",
            f"│ قالب APK       {apk_template}",
            f"│ توقيع APK      {apk_signing}",
            f"│ مساحة Render   {render}",
            f"│ GitHub          {github}",
            f"│ خدمات المصنع   {service_count}",
            "╰────────────────────────────",
            "اختر وحدة العمل المطلوبة من لوحة التحكم:",
        ]
        if note:
            lines.extend(["", note])
        self._send(chat_id, "\n".join(lines), self._admin_keyboard(service_count))

    def _factory_services(self, config: dict[str, Any]) -> list[dict[str, str]]:
        """List only services whose names match the factory's exact generated format."""
        render_key = str(config.get("render_key") or "")
        owner_id = str(config.get("render_owner_id") or "")
        if not render_key or not owner_id:
            raise ValueError("Render workspace is not configured")
        cursor = ""
        seen_cursors: set[str] = set()
        found: dict[str, dict[str, str]] = {}
        while True:
            params = [("ownerId", owner_id), ("limit", "100")]
            if cursor:
                params.append(("cursor", cursor))
            path = "/services?" + urllib.parse.urlencode(params)
            status, payload = self.render_request(render_key, "GET", path, timeout=25)
            if status != 200 or not isinstance(payload, list):
                raise ValueError(f"Render service list unavailable (HTTP {status})")
            if not payload:
                break
            for row in payload:
                if not isinstance(row, dict):
                    raise ValueError("Render returned an unreadable service entry")
                service = row.get("service") if isinstance(row.get("service"), dict) else row
                service_id = str(service.get("id") or "") if isinstance(service, dict) else ""
                name = str(service.get("name") or "") if isinstance(service, dict) else ""
                if not service_id or not name:
                    raise ValueError("Render returned an incomplete service entry")
                if FACTORY_SERVICE_NAME.fullmatch(name):
                    found[service_id] = {"id": service_id, "name": name}
            if len(payload) < 100:
                break
            next_cursor = str(payload[-1].get("cursor") or "")
            if not next_cursor or next_cursor in seen_cursors:
                raise ValueError("Render pagination cursor is unavailable")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return sorted(found.values(), key=lambda service: (service["name"], service["id"]))

    def _begin_factory_delete(self, chat_id: int, state: dict[str, Any] | None) -> None:
        current = state if isinstance(state, dict) else {"stage": "admin_menu", "admin": {}}
        config = self._admin_values(current)
        try:
            services = self._factory_services(config)
        except Exception:
            current["stage"] = "admin_menu"
            current.pop("factory_delete_ids", None)
            self.sessions[self.admin_id] = current
            self._admin_dashboard(chat_id, current, "تعذر جلب قائمة خدمات المصنع؛ لم يُحذف أي مورد.")
            return
        current["stage"] = "factory_delete_confirm"
        current["factory_delete_ids"] = [service["id"] for service in services]
        self.sessions[self.admin_id] = current
        if not services:
            current["stage"] = "admin_menu"
            current.pop("factory_delete_ids", None)
            self._admin_dashboard(chat_id, current, "لا توجد خدمات مطابقة لنمط المصنع لحذفها.")
            return
        count = len(services)
        names = "\n".join(f"• {service['name']}" for service in services[:10])
        if count > 10:
            names += f"\n• … و{count - 10} خدمات أخرى"
        self._send(
            chat_id,
            f"⚠️ تأكيد حذف خدمات المصنع\n\nعدد خدمات Render المطابقة: {count}\n{names}\n\n"
            "سيُحذف فقط ما أنشأه المصنع في مساحة Render المرتبطة. لن تُحذف الخدمات الأخرى أو مستودعات GitHub.\n"
            "هل تؤكد الحذف؟",
            [[self.button(f"✅ نعم، احذف {count}", "factory_delete_confirm"),
              self.button("إلغاء", "factory_delete_cancel")]],
        )

    def _confirm_factory_delete(self, chat_id: int, state: dict[str, Any]) -> None:
        snapshot = state.get("factory_delete_ids")
        if state.get("stage") != "factory_delete_confirm" or not isinstance(snapshot, list):
            self._admin_dashboard(chat_id, state, "انتهت صلاحية تأكيد الحذف؛ لم يُحذف أي مورد.")
            return
        config = self._admin_values(state)
        try:
            current_services = self._factory_services(config)
        except Exception:
            state["stage"] = "admin_menu"
            state.pop("factory_delete_ids", None)
            self._admin_dashboard(chat_id, state, "تعذر إعادة التحقق من الخدمات؛ لم يُحذف أي مورد.")
            return
        approved_ids = {str(service_id) for service_id in snapshot}
        targets = [service for service in current_services if service["id"] in approved_ids]
        state["stage"] = "factory_deleting"
        if not targets:
            state.pop("factory_delete_ids", None)
            state["stage"] = "admin_menu"
            self._admin_dashboard(chat_id, state, "لم تعد هناك خدمات مطابقة من القائمة التي أكّدتها؛ لم يُحذف أي مورد.")
            return
        self._send(chat_id, f"⏳ جارٍ حذف {len(targets)} من خدمات المصنع…")
        deleted = 0
        already_gone = 0
        failed = 0
        render_key = str(config.get("render_key") or "")
        for service in targets:
            path = "/services/" + urllib.parse.quote(service["id"], safe="")
            try:
                status, _ = self.render_request(render_key, "DELETE", path, timeout=25)
            except Exception:
                failed += 1
                continue
            if status == 204:
                deleted += 1
            elif status == 404:
                already_gone += 1
            else:
                failed += 1
        state.pop("factory_delete_ids", None)
        state["stage"] = "admin_menu"
        result = f"اكتمل حذف خدمات المصنع: حُذف {deleted}، وكانت {already_gone} محذوفة مسبقًا، وتعذر حذف {failed}."
        self._admin_dashboard(chat_id, state, result)

    def _persist_admin_settings(self, state: dict[str, Any]) -> tuple[bool, str]:
        config = dict(self.load_settings() or {})
        draft = state.get("admin", {})
        if isinstance(draft, dict):
            config.update({key: value for key, value in draft.items()
                           if key in {"server_js", "data_json", "package_json", "apk_template_file_id",
                                      "apk_template_sha256", "render_key", "render_owner_id",
                                      "github_token", "github_login"}
                           and value not in (None, "", [])})
        config["version"] = 1
        config.pop("owner_id", None)
        if not config.get("render_key") and self.saved_render_key is not None:
            try:
                config["render_key"] = str(self.saved_render_key() or "")
            except Exception:
                config["render_key"] = ""
        if not config.get("render_key") or not config.get("render_owner_id"):
            return False, "تم التحقق من الخطوة، لكن يلزم ربط Render أولًا لحفظ الإعدادات مشفّرة."
        return self._persist_settings(config)

    @staticmethod
    def _settings_complete(config: dict[str, Any]) -> bool:
        return (
            FactoryController._template_is_ready(config)
            and bool(config.get("render_key"))
            and bool(config.get("render_owner_id"))
            and bool(config.get("github_token"))
            and bool(config.get("github_login"))
            and bool(config.get("apk_template_file_id"))
            and bool(config.get("apk_template_sha256"))
            and FactoryController._apk_signing_configured()
        )

    def _download_document(self, file_id: str, max_bytes: int | None = None) -> bytes:
        info = self.telegram("getFile", {"file_id": file_id})
        file_path = str((info or {}).get("file_path") or "")
        if not file_path or file_path.startswith("/") or ".." in Path(file_path).parts:
            raise ValueError("invalid file reference")
        url = f"https://api.telegram.org/file/bot{self.bot_token}/{file_path}"
        request = urllib.request.Request(url, headers={"User-Agent": "VidLynxBot-Factory"})
        with urllib.request.urlopen(request, timeout=30) as response:
            data = response.read() if max_bytes is None else response.read(max_bytes + 1)
        if max_bytes is not None and len(data) > max_bytes:
            raise ValueError("file too large")
        return data

    @staticmethod
    def _apk_signing_configured() -> bool:
        password = os.environ.get(APK_SIGNING_PASSWORD_ENV, "")
        if not password:
            return False
        encoded = os.environ.get(APK_SIGNING_KEYSTORE_B64_ENV, "").strip()
        if encoded:
            try:
                return bool(base64.b64decode(encoded, validate=True))
            except Exception:
                return False
        path = os.environ.get(APK_SIGNING_KEYSTORE_PATH_ENV, "")
        return bool(path and Path(path).is_file())

    @staticmethod
    def _apk_tool(env_name: str, command: str) -> str | None:
        configured = os.environ.get(env_name, "").strip()
        if configured:
            return shutil.which(configured) or (configured if Path(configured).is_file() else None)
        local_tool = Path(__file__).resolve().parent / ".android-tools" / command
        if local_tool.is_file() and os.access(local_tool, os.X_OK):
            return str(local_tool)
        return shutil.which(command)

    @staticmethod
    def _is_apk_signature_entry(name: str) -> bool:
        upper = name.upper()
        if not upper.startswith("META-INF/"):
            return False
        leaf = upper[len("META-INF/"):]
        if not leaf or "/" in leaf:
            return False
        return (leaf == "MANIFEST.MF" or leaf.startswith("SIG-")
                or leaf.endswith((".SF", ".RSA", ".DSA", ".EC")))

    @staticmethod
    def _patch_apk_template(apk_bytes: bytes, service_url: str) -> bytes:
        if not apk_bytes or len(apk_bytes) > APK_TEMPLATE_MAX_BYTES:
            raise ValueError("حجم APK غير مدعوم للتنزيل من Telegram.")
        parsed_url = urllib.parse.urlsplit(service_url)
        if (parsed_url.scheme != "https" or not parsed_url.hostname
                or not parsed_url.hostname.endswith(".onrender.com")
                or parsed_url.username or parsed_url.password
                or parsed_url.query or parsed_url.fragment):
            raise ValueError("رابط خدمة Render غير صالح.")
        try:
            source = zipfile.ZipFile(io.BytesIO(apk_bytes), "r")
        except (zipfile.BadZipFile, OSError, ValueError):
            raise ValueError("الملف ليس APK/ZIP صالحًا.") from None
        with source:
            infos = source.infolist()
            if not infos or len(infos) > APK_MAX_ENTRIES:
                raise ValueError("عدد ملفات APK خارج الحد المدعوم.")
            names = [info.filename for info in infos]
            if len(names) != len(set(names)):
                raise ValueError("يحتوي APK على مسارات مكررة.")
            if "AndroidManifest.xml" not in names:
                raise ValueError("القالب لا يحتوي AndroidManifest.xml.")
            if names.count(APK_CONNECTION_PATH) != 1:
                raise ValueError("أضف assets/connection.json إلى APK.")
            total_size = sum(max(0, int(info.file_size)) for info in infos)
            if total_size > APK_MAX_UNCOMPRESSED_BYTES:
                raise ValueError("محتوى APK بعد الفك يتجاوز الحد الآمن.")
            info_by_name = {info.filename: info for info in infos}
            connection_info = info_by_name[APK_CONNECTION_PATH]
            if connection_info.file_size > 65_536:
                raise ValueError("assets/connection.json كبير أكثر من اللازم.")
            try:
                connection = json.loads(source.read(connection_info).decode("utf-8"))
            except Exception:
                raise ValueError("assets/connection.json ليس JSON صالحًا بترميز UTF-8.") from None
            if not isinstance(connection, dict) or connection.get("host") != APK_HOST_PLACEHOLDER:
                raise ValueError('يجب أن يحتوي assets/connection.json على {"host":"urlwahm"}.')
            connection["host"] = service_url
            replacement = (json.dumps(connection, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            output = io.BytesIO()
            try:
                with zipfile.ZipFile(output, "w") as target:
                    for info in infos:
                        if FactoryController._is_apk_signature_entry(info.filename):
                            continue
                        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                            raise ValueError("صيغة ضغط داخل APK غير مدعومة.")
                        data = replacement if info.filename == APK_CONNECTION_PATH else source.read(info)
                        target.writestr(info, data, compress_type=info.compress_type)
            except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError):
                raise ValueError("تعذر تجهيز ملفات APK.") from None
        return output.getvalue()

    @staticmethod
    def _sign_apk(apk_bytes: bytes) -> bytes:
        signer = FactoryController._apk_tool(APK_SIGNER_ENV, "apksigner")
        zipalign = FactoryController._apk_tool(APK_ZIPALIGN_ENV, "zipalign")
        password = os.environ.get(APK_SIGNING_PASSWORD_ENV, "")
        if not signer or not zipalign or not password:
            raise ValueError("أدوات APK أو إعداد مفتاح التوقيع غير متاحة.")
        encoded_keystore = os.environ.get(APK_SIGNING_KEYSTORE_B64_ENV, "").strip()
        keystore_path = os.environ.get(APK_SIGNING_KEYSTORE_PATH_ENV, "").strip()
        if not encoded_keystore and (not keystore_path or not Path(keystore_path).is_file()):
            raise ValueError("ملف مفتاح التوقيع غير متاح.")
        env = os.environ.copy()
        env.setdefault(APK_SIGNING_KEY_PASSWORD_ENV, password)
        try:
            with tempfile.TemporaryDirectory(prefix="vidlynx-apk-") as temporary:
                root = Path(temporary)
                key_path = root / "release.jks"
                if encoded_keystore:
                    key_bytes = base64.b64decode(encoded_keystore, validate=True)
                    if not key_bytes or len(key_bytes) > 5_000_000:
                        raise ValueError("ملف مفتاح التوقيع غير صالح.")
                    key_path.write_bytes(key_bytes)
                    key_path.chmod(0o600)
                else:
                    shutil.copyfile(keystore_path, key_path)
                    key_path.chmod(0o600)
                original = root / "input.apk"
                aligned = root / "aligned.apk"
                signed = root / "signed.apk"
                original.write_bytes(apk_bytes)
                align_result = subprocess.run(
                    [zipalign, "-f", "4", str(original), str(aligned)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    timeout=90, check=False,
                )
                if align_result.returncode != 0:
                    raise ValueError("تعذرت محاذاة APK.")
                command = [signer, "sign", "--ks", str(key_path),
                           "--ks-pass", f"env:{APK_SIGNING_PASSWORD_ENV}",
                           "--key-pass", f"env:{APK_SIGNING_KEY_PASSWORD_ENV}"]
                alias = os.environ.get(APK_SIGNING_ALIAS_ENV, "").strip()
                if alias:
                    command.extend(["--ks-key-alias", alias])
                min_sdk = os.environ.get(APK_SIGNING_MIN_SDK_ENV, "").strip()
                if min_sdk:
                    if not min_sdk.isdigit() or not 1 <= int(min_sdk) <= 1000:
                        raise ValueError("قيمة minSdk لإعداد APK غير صالحة.")
                    command.extend(["--min-sdk-version", min_sdk])
                command.extend(["--out", str(signed), str(aligned)])
                sign_result = subprocess.run(
                    command, env=env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    timeout=120, check=False,
                )
                if sign_result.returncode != 0 or not signed.is_file():
                    raise ValueError("فشل توقيع APK بملف التوقيع المضبوط.")
                verify_result = subprocess.run(
                    [signer, "verify", "--verbose"]
                    + (["--min-sdk-version", min_sdk] if min_sdk else [])
                    + [str(signed)], env=env,
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    timeout=60, check=False,
                )
                if verify_result.returncode != 0:
                    raise ValueError("فشل التحقق من توقيع APK الناتج.")
                result = signed.read_bytes()
                if len(result) > 50_000_000:
                    raise ValueError("حجم APK الموقع يتجاوز حد الإرسال عبر Telegram.")
                return result
        except subprocess.TimeoutExpired:
            raise ValueError("انتهت مهلة تجهيز أو توقيع APK.") from None
        except (OSError, zipfile.BadZipFile):
            raise ValueError("تعذر قراءة ملف التوقيع أو أدوات Android.") from None

    def _receive_apk_template(self, message: dict[str, Any], state: dict[str, Any]) -> bool:
        chat_id = int(message["chat"]["id"])
        doc = message.get("document") or {}
        filename = Path(str(doc.get("file_name") or "")).name
        file_id = str(doc.get("file_id") or "")
        try:
            announced_size = int(doc.get("file_size") or 0)
        except (TypeError, ValueError):
            announced_size = 0
        if not file_id or not filename.lower().endswith(".apk"):
            self._send(chat_id, "أرسل ملف تطبيق بامتداد .apk.")
            return False
        if announced_size > APK_TEMPLATE_MAX_BYTES:
            self._send(chat_id, "حجم APK يتجاوز حد التنزيل المتاح عبر Telegram (20 MB).")
            return False
        try:
            apk_bytes = self._download_document(file_id, max_bytes=APK_TEMPLATE_MAX_BYTES)
            self._patch_apk_template(apk_bytes, "https://vidlynx-template-check.onrender.com")
        except ValueError as exc:
            note = str(exc) if str(exc) else "تعذر التحقق من APK."
            if "file too large" in note.lower():
                note = "حجم APK يتجاوز حد التنزيل المتاح عبر Telegram (20 MB)."
            self._send(chat_id, f"رُفض قالب APK: {note}")
            return False
        except Exception:
            self._send(chat_id, "تعذر تنزيل قالب APK من Telegram. أعد رفع الملف.")
            return False
        admin = state.setdefault("admin", {})
        admin["apk_template_file_id"] = file_id
        admin["apk_template_sha256"] = hashlib.sha256(apk_bytes).hexdigest()
        state["stage"] = "admin_menu"
        ok, note = self._persist_admin_settings(state)
        result = "تم التحقق من APK وحفظ مرجعه مشفّرًا. " if ok else "تم التحقق من APK. "
        self._admin_dashboard(chat_id, state, result + note)
        return True

    def _receive_template_file(self, message: dict[str, Any], state: dict[str, Any],
                               expected_name: str) -> bool:
        doc = message.get("document") or {}
        filename = Path(str(doc.get("file_name") or "")).name
        if filename != expected_name or not doc.get("file_id"):
            self._send(int(message["chat"]["id"]), f"أرسل الملف باسم {expected_name} كما هو.")
            return False
        try:
            raw = self._download_document(str(doc["file_id"]))
            text = raw.decode("utf-8")
        except Exception:
            self._send(int(message["chat"]["id"]), f"تعذر قراءة {expected_name}. أعد إرساله بترميز UTF-8.")
            return False
        admin = state.setdefault("admin", {})
        if expected_name == "server.js":
            admin["server_js"] = text
            state["stage"] = "admin_data"
            self._send(int(message["chat"]["id"]), "وصل server.js. أرسل الآن data.json.")
            return True
        if expected_name == "data.json":
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                self._send(int(message["chat"]["id"]), "data.json ليس JSON صالحًا؛ أعد إرساله.")
                return False
            if not isinstance(data, dict) or not all(key in data for key in ("token", "id", "host")):
                self._send(int(message["chat"]["id"]), "يجب أن يحتوي data.json على الحقول token وid وhost؛ أعد إرساله.")
                return False
            if data.get("token") != TOKEN_ENV_REFERENCE:
                self._send(int(message["chat"]["id"]),
                           "يجب أن تكون قيمة token في data.json هي المرجع ${TELEGRAM_BOT_TOKEN} فقط، لا توكنًا حقيقيًا.")
                return False
            if not isinstance(data.get("host"), str) or not data["host"].strip():
                self._send(int(message["chat"]["id"]), "يجب أن تكون قيمة host نصًا غير فارغ؛ سيستبدلها المصنع برابط Render.")
                return False
            if not isinstance(data.get("id"), (str, int)) or isinstance(data.get("id"), bool):
                self._send(int(message["chat"]["id"]), "يجب أن تكون قيمة id نصًا أو رقمًا؛ سيستبدلها المصنع بمعرّف المنشئ.")
                return False
            admin["data_json"] = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            state["stage"] = "admin_package"
            self._send(int(message["chat"]["id"]), "وصل data.json. أرسل الآن package.json.")
            return True
        try:
            package = json.loads(text)
        except json.JSONDecodeError:
            self._send(int(message["chat"]["id"]), "package.json ليس JSON صالحًا؛ أعد إرساله.")
            return False
        package_text = json.dumps(package, ensure_ascii=False, indent=2) + "\n"
        error = self._validate_template(
            str(admin.get("server_js") or ""),
            str(admin.get("data_json") or ""),
            package_text,
        )
        if error:
            state["stage"] = "admin_server"
            self._send(int(message["chat"]["id"]), error + " أعد رفع server.js ثم data.json ثم package.json.")
            return False
        admin["package_json"] = package_text
        state["stage"] = "admin_menu"
        ok, note = self._persist_admin_settings(state)
        note = ("تم قبول ملفات القالب الثلاثة وحفظها مشفّرة. " if ok
                else "تم قبول ملفات القالب الثلاثة والتحقق منها. ") + note
        self._admin_dashboard(int(message["chat"]["id"]), state, note)
        return True

    def _validate_template(self, server_js: str, data_json: str,
                           package_json: str) -> str | None:
        if not server_js.strip():
            return "ملف server.js فارغ؛ أعد رفعه."
        try:
            data = json.loads(data_json)
        except Exception:
            return "data.json غير صالح؛ أعد رفعه بصيغة JSON صحيحة."
        if not isinstance(data, dict) or not all(key in data for key in ("token", "id", "host")):
            return "يجب أن يحتوي data.json على الحقول token وid وhost."
        if data.get("token") != TOKEN_ENV_REFERENCE:
            return "يجب أن تكون قيمة token في data.json هي المرجع ${TELEGRAM_BOT_TOKEN} فقط؛ لا تضع سرًا في القالب."
        if not isinstance(data.get("host"), str) or not data["host"].strip():
            return "يجب أن تكون قيمة host نصًا غير فارغ."
        if not isinstance(data.get("id"), (str, int)) or isinstance(data.get("id"), bool):
            return "يجب أن تكون قيمة id نصًا أو رقمًا."
        source = server_js + "\n" + data_json + "\n" + package_json
        credential_patterns = (
            r"\b\d{5,}:[A-Za-z0-9_-]{20,}\b",
            r"\bgh[pousr]_[A-Za-z0-9]{25,}\b",
            r"\bgithub_pat_[A-Za-z0-9_]{25,}\b",
            r"\bAKIA[0-9A-Z]{16}\b",
            r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b",
            r"\bxox[baprs]-[A-Za-z0-9-]{15,}\b",
        )
        if any(re.search(pattern, source) for pattern in credential_patterns):
            return "يحتوي أحد ملفات القالب على نمط مفتاح أو توكن حقيقي. احذف الأسرار؛ التوكن يُحفظ في Render فقط."
        try:
            package = json.loads(package_json)
        except Exception:
            return "package.json غير صالح. أعد تشغيل /admin وارفع نسخة صحيحة."
        if not isinstance(package, dict) or not isinstance(package.get("scripts"), dict) or not package.get("scripts", {}).get("start"):
            return "package.json يحتاج scripts.start كي يتمكن Render من تشغيل البوت."
        return None

    def _render_owners(self, key: str) -> list[dict[str, Any]]:
        status, data = self.render_request(key, "GET", "/owners?limit=100", timeout=20)
        if status != 200 or not isinstance(data, list):
            raise ValueError(f"Render HTTP {status}")
        owners: list[dict[str, Any]] = []
        for row in data:
            owner = row.get("owner", row) if isinstance(row, dict) else {}
            if isinstance(owner, dict) and owner.get("id"):
                owners.append({"id": str(owner["id"]), "name": str(owner.get("name") or owner.get("email") or owner["id"])})
        if not owners:
            raise ValueError("no Render workspace")
        return owners

    def _ask_github_key(self, chat_id: int) -> None:
        state = self.sessions.get(self.admin_id)
        if state:
            state["stage"] = "admin_github_key"
        self._send(chat_id, "أرسل مفتاح GitHub الذي يملك صلاحية إنشاء مستودعات ورفع الملفات. سأتحقق منه وأحذف رسالتك.")

    def _admin_key_step(self, message: dict[str, Any], state: dict[str, Any], text: str) -> None:
        chat_id = int(message["chat"]["id"])
        stage = state["stage"]
        if stage == "admin_render_key":
            self.delete_message(chat_id, int(message.get("message_id", 0)))
            key = text.strip()
            if not key or len(key) > 300:
                self._send(chat_id, "مفتاح Render غير صالح؛ أرسله من جديد.")
                return
            try:
                owners = self._render_owners(key)
            except Exception as exc:
                reason = str(exc) if str(exc).startswith("Render HTTP ") else "تعذر الاتصال بـ Render"
                self._send(chat_id, f"لم يُقبل ربط Render: {reason}. أرسل مفتاحًا صالحًا أو أعد المحاولة.")
                return
            state["admin"]["render_key"] = key
            state["admin"]["owners"] = owners
            if len(owners) == 1:
                state["admin"]["render_owner_id"] = owners[0]["id"]
                state["admin"].pop("owners", None)
                state["stage"] = "admin_menu"
                ok, note = self._persist_admin_settings(state)
                result = f"تم قبول مفتاح Render واختيار مساحة «{owners[0]['name']}»."
                result += " تم حفظ الربط مشفّرًا." if ok else " " + note
                self._admin_dashboard(chat_id, state, result)
                return
            state["stage"] = "admin_render_workspace"
            keyboard = [[self.button(owner["name"][:55], f"render_ws:{i}")] for i, owner in enumerate(owners[:20])]
            self._send(chat_id, "تم قبول مفتاح Render. اختر مساحة العمل التي ستُنشأ فيها الخدمات:", keyboard)
            return
        if stage == "admin_github_key":
            self.delete_message(chat_id, int(message.get("message_id", 0)))
            key = text.strip()
            if not key or len(key) > 400:
                self._send(chat_id, "مفتاح GitHub غير صالح؛ أرسله من جديد.")
                return
            try:
                status, user = self._github_request(key, "GET", "/user", timeout=20)
            except Exception:
                status, user = 0, {}
            if status != 200 or not isinstance(user, dict) or not user.get("login"):
                self._send(chat_id, f"لم يُقبل ربط GitHub (HTTP {status or 'اتصال غير متاح'}). أرسل مفتاحًا صالحًا أو أعد المحاولة.")
                return
            admin = state.get("admin", {})
            admin["github_token"] = key
            admin["github_login"] = str(user["login"])
            state["stage"] = "admin_menu"
            ok, note = self._persist_admin_settings(state)
            result = f"تم قبول ربط GitHub للحساب @{user['login']}."
            result += " تم حفظ الربط مشفّرًا." if ok else " " + note
            self._admin_dashboard(chat_id, state, result)

    def handle_message(self, message: dict[str, Any]) -> None:
        uid, chat_id = self._private_chat(message)
        if uid is None or chat_id is None:
            return
        text = str(message.get("text") or "").strip()
        if text.startswith("/cancel"):
            self.sessions.pop(uid, None)
            self._send(chat_id, "أُلغيت الخطوة الحالية.")
            return
        if text.split("@", 1)[0] == "/admin":
            if uid != self.admin_id:
                self._send(chat_id, "هذا الأمر متاح للمسؤول فقط.")
                return
            self._start_admin(chat_id)
            return
        if text.startswith("/start") or text.startswith("/help"):
            self.sessions.pop(uid, None)
            self._ask_for_start(chat_id)
            return
        state = self.sessions.get(uid)
        if not state:
            self._send(chat_id, "استخدم /start ثم اضغط «صناعة بوت». ")
            return
        stage = state.get("stage")
        if stage == "admin_apk":
            if uid != self.admin_id:
                self.sessions.pop(uid, None)
                return
            self._receive_apk_template(message, state)
            return
        if stage in ("admin_server", "admin_data", "admin_package"):
            if uid != self.admin_id:
                self.sessions.pop(uid, None)
                return
            expected_name = {"admin_server": "server.js", "admin_data": "data.json",
                             "admin_package": "package.json"}[stage]
            self._receive_template_file(message, state, expected_name)
            return
        if stage in ("admin_render_key", "admin_github_key"):
            if uid != self.admin_id:
                self.sessions.pop(uid, None)
                return
            self._admin_key_step(message, state, text)
            return
        if stage == "admin_menu" and uid == self.admin_id:
            self._admin_dashboard(chat_id, state, "استخدم الأزرار لاختيار الخطوة التالية.")
            return
        if stage == "await_child_token":
            if not text:
                self._send(chat_id, "أرسل توكن البوت كنص.")
                return
            self.delete_message(chat_id, int(message.get("message_id", 0)))
            if not self._valid_bot_token(text):
                self._send(chat_id, "صيغة التوكن غير صحيحة. أرسل توكنًا صحيحًا من BotFather.")
                return
            config = self.load_settings()
            if not config:
                self.sessions.pop(uid, None)
                self._send(chat_id, "البوت غير جاهز بعد؛ على المسؤول إعداد القالب والمفاتيح عبر /admin.")
                return
            state["stage"] = "creating"
            state["child_token"] = text
            self._create_bot(uid, chat_id, state, config)
            return
        if stage in ("creating", "create_unknown"):
            self._send(chat_id, "طلب الإنشاء قيد المعالجة أو يحتاج تحققًا يدويًا؛ لا تعِد إرسال التوكن لتجنب تكرار الخدمة.")

    def handle_callback(self, query: dict[str, Any]) -> None:
        user = query.get("from") or {}
        message = query.get("message") or {}
        chat = message.get("chat") or {}
        try:
            uid, chat_id = int(user.get("id")), int(chat.get("id"))
        except (TypeError, ValueError):
            return
        if chat.get("type") != "private" or uid != chat_id:
            return
        try:
            message_id = int(message.get("message_id", 0))
        except (TypeError, ValueError):
            message_id = 0
        self._callback_message = (chat_id, message_id) if message_id > 0 else None
        try:
            self.telegram("answerCallbackQuery", {"callback_query_id": query.get("id", "")})
        except Exception:
            pass
        data = str(query.get("data") or "")
        state = self.sessions.get(uid)
        if data == "make_bot":
            config = self.load_settings()
            if not config or not self._settings_complete(config):
                if uid == self.admin_id:
                    self._start_admin(chat_id)
                else:
                    self._send(chat_id, "لم يكتمل إعداد المصنع بعد. على المسؤول رفع القالب وربط Render وGitHub أولًا.")
                return
            self.sessions[uid] = {"stage": "await_child_token"}
            self._send(chat_id, "⚡ VIDLYNX FACTORY\n\nأرسل توكن البوت الجديد من BotFather. سأجهز المشروع تلقائيًا، ويصبح حسابك مالك البوت. سأحذف رسالة التوكن بعد استلامها.")
            return
        if uid == self.admin_id and data == "factory_delete_all":
            self._begin_factory_delete(chat_id, state)
            return
        if uid == self.admin_id and data == "factory_delete_cancel":
            if state:
                state.pop("factory_delete_ids", None)
                state["stage"] = "admin_menu"
            self._admin_dashboard(chat_id, state, "أُلغي الحذف؛ لم يُحذف أي مورد.")
            return
        if uid == self.admin_id and data == "factory_delete_confirm":
            if state:
                self._confirm_factory_delete(chat_id, state)
            else:
                self._admin_dashboard(chat_id, None, "انتهت صلاحية تأكيد الحذف؛ لم يُحذف أي مورد.")
            return
        if uid == self.admin_id and data == "admin_template":
            state = state or {"admin": {}}
            state["admin"] = state.get("admin") if isinstance(state.get("admin"), dict) else {}
            state["stage"] = "admin_server"
            self.sessions[uid] = state
            self._send(chat_id,
                       "ارفع ملفات القالب بالترتيب: server.js ثم data.json ثم package.json. يجب أن يحتوي data.json على token وid وhost، وأن تكون token مرجع ${TELEGRAM_BOT_TOKEN} فقط؛ لا ترسل توكنًا حقيقيًا ضمن الملفات.")
            return
        if uid == self.admin_id and data == "admin_apk_template":
            state = state or {"admin": {}}
            state["admin"] = state.get("admin") if isinstance(state.get("admin"), dict) else {}
            state["stage"] = "admin_apk"
            self.sessions[uid] = state
            self._send(chat_id,
                       'أرسل قالب APK. يجب أن يحتوي على assets/connection.json بقيمة {"host":"urlwahm"}. '
                       "سأتحقق منه وأحفظ مرجعه مشفّرًا؛ لا أرفع APK إلى GitHub.")
            return
        if uid == self.admin_id and data == "admin_render":
            state = state or {"admin": {}}
            state["admin"] = state.get("admin") if isinstance(state.get("admin"), dict) else {}
            state["stage"] = "admin_render_key"
            self.sessions[uid] = state
            self._send(chat_id, "أرسل مفتاح Render API. سأتحقق من صلاحيته وأحذف رسالتك بعد استلامها.")
            return
        if uid == self.admin_id and data == "admin_github":
            state = state or {"admin": {}}
            state["admin"] = state.get("admin") if isinstance(state.get("admin"), dict) else {}
            state["stage"] = "admin_github_key"
            self.sessions[uid] = state
            self._send(chat_id, "أرسل مفتاح GitHub الذي يسمح بإنشاء مستودع ورفع الملفات. سأتحقق منه وأحذف رسالتك بعد استلامها.")
            return
        if uid == self.admin_id and data == "admin_status":
            if not state:
                state = {"stage": "admin_menu", "admin": {}}
                self.sessions[uid] = state
            self._admin_dashboard(chat_id, state)
            return
        if data.startswith("render_ws:") and uid == self.admin_id and state and state.get("stage") == "admin_render_workspace":
            try:
                index = int(data.split(":", 1)[1])
                owner = state["admin"]["owners"][index]
            except Exception:
                self._send(chat_id, "اختيار مساحة Render غير صالح. أعد فتح «ربط Render» من /admin.")
                return
            state["admin"]["render_owner_id"] = owner["id"]
            state["admin"].pop("owners", None)
            state["stage"] = "admin_menu"
            ok, note = self._persist_admin_settings(state)
            result = f"تم قبول ربط Render واختيار مساحة «{owner['name']}»."
            result += " تم حفظ الربط مشفّرًا." if ok else " " + note
            self._admin_dashboard(chat_id, state, result)
            return
        self._send(chat_id, "انتهت صلاحية هذا الزر. أرسل /start.")

    @staticmethod
    def _public_server_source(source: str) -> str:
        """Return server.js source for template deployment."""
        if not source.strip():
            raise ValueError("server.js cannot be empty")
        return source

    @staticmethod
    def _safe_error_detail(payload: Any, secrets_to_hide: tuple[str, ...] | list[str] = ()) -> str:
        parts: list[str] = []
        if isinstance(payload, dict):
            for key in ("message", "error", "detail", "description", "failureReason", "errorMessage"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    parts.append(value.strip())
            errors = payload.get("errors")
            if isinstance(errors, list):
                for item in errors[:4]:
                    if isinstance(item, dict):
                        parts.extend(str(value) for value in item.values()
                                     if isinstance(value, (str, int, float)))
                    elif isinstance(item, str):
                        parts.append(item)
        elif isinstance(payload, str):
            parts.append(payload)
        text = "; ".join(dict.fromkeys(parts))
        for secret in sorted((str(item) for item in secrets_to_hide if item), key=len, reverse=True):
            text = text.replace(secret, "[مخفي]")
        patterns = (
            (r"\b\d{5,}:[A-Za-z0-9_-]{20,}\b", "[توكن مخفي]"),
            (r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b", "[مفتاح مخفي]"),
            (r"\b(?:rnd|rnd_live|re)_[A-Za-z0-9_-]{12,}\b", "[مفتاح مخفي]"),
            (r"\bAKIA[0-9A-Z]{16}\b", "[مفتاح مخفي]"),
            (r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b", "[مفتاح مخفي]"),
            (r"(?i)(authorization|password|token|secret)(\s*[:=]\s*)[^\s,;]+", r"\1\2[مخفي]"),
        )
        for pattern, replacement in patterns:
            text = re.sub(pattern, replacement, text)
        return re.sub(r"\s+", " ", text).strip()[:350]

    def _render_build_logs(self, render_key: str, owner_id: str, service_id: str,
                           secrets_to_hide: tuple[str, ...]) -> str:
        query = urllib.parse.urlencode([
            ("ownerId", owner_id), ("resource", service_id), ("type", "build"), ("limit", "20")
        ])
        try:
            status, payload = self.render_request(
                render_key, "GET", "/logs?" + query, timeout=20
            )
        except Exception:
            return ""
        if status != 200:
            return ""
        if isinstance(payload, list):
            rows = payload
        elif isinstance(payload, dict):
            rows = next((payload[key] for key in ("logs", "items", "data")
                         if isinstance(payload.get(key), list)), [])
        else:
            rows = []
        lines: list[str] = []
        for row in rows:
            if isinstance(row, dict):
                attributes = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
                message = row.get("message") or row.get("text") or row.get("log") or attributes.get("message")
            else:
                message = row if isinstance(row, str) else ""
            if message:
                safe = self._safe_error_detail(str(message), secrets_to_hide)
                if safe:
                    lines.append(safe[:250])
        return "\n".join(lines[-6:])[-1200:]

    def _upload_github_file(self, token: str, owner: str, repo: str, path: str,
                            content: str, branch: str) -> tuple[int, Any]:
        encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
        endpoint = f"/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}/contents/{urllib.parse.quote(path, safe='/')}"
        return self._github_request(token, "PUT", endpoint, {
            "message": f"Add {path} for generated bot",
            "content": encoded,
            "branch": branch,
        }, timeout=30)

    def _remove_default_readme(self, token: str, owner: str, repo: str,
                               branch: str) -> tuple[bool, Any]:
        """Remove GitHub's auto-init README so generated repos contain only the template files."""
        endpoint = (f"/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}"
                    "/contents/README.md")
        status, payload = self._github_request(
            token, "GET", endpoint + "?ref=" + urllib.parse.quote(branch, safe=""), timeout=20
        )
        if status == 404:
            return True, payload
        if status != 200 or not isinstance(payload, dict) or not payload.get("sha"):
            return False, payload
        return_status, result = self._github_request(token, "DELETE", endpoint, {
            "message": "Remove auto-generated README; keep the three-file bot template",
            "sha": str(payload["sha"]),
            "branch": branch,
        }, timeout=20)
        return return_status in (200, 201, 204), result

    def _create_bot(self, uid: int, chat_id: int, state: dict[str, Any], config: dict[str, Any]) -> None:
        token = str(state.get("child_token") or "")
        state.pop("child_token", None)
        github_key = str(config.get("github_token") or "")
        render_key = str(config.get("render_key") or "")
        secrets_to_hide = (token, github_key, render_key)
        repo_name = f"vidlynx-bot-{uid}-{secrets.token_hex(3)}"
        service_name = f"vidlynx-{uid}-{secrets.token_hex(16)}"
        service_url = f"https://{service_name}.onrender.com"
        try:
            public_server = self._public_server_source(str(config["server_js"]))
            public_data = json.loads(str(config["data_json"]))
            public_data["token"] = TOKEN_ENV_REFERENCE
            public_data["id"] = int(uid)
            public_data["host"] = service_url
            public_data_json = json.dumps(public_data, ensure_ascii=False, indent=2) + "\n"
        except Exception:
            token = ""
            self.sessions.pop(uid, None)
            self._send(chat_id, "تعذر تجهيز القالب: تأكد من ملفات server.js وdata.json وpackage.json المرفوعة عبر /admin.")
            return
        if not self._settings_complete(config):
            token = ""
            self.sessions.pop(uid, None)
            self._send(chat_id, "لم يكتمل إعداد المصنع: ارفع قالب البوت وAPK، اربط Render وGitHub واضبط مفتاح توقيع APK من إعدادات الخدمة.")
            return

        try:
            apk_template_bytes = self._download_document(
                str(config["apk_template_file_id"]), max_bytes=APK_TEMPLATE_MAX_BYTES
            )
            expected_sha = str(config.get("apk_template_sha256") or "")
            if not expected_sha or hashlib.sha256(apk_template_bytes).hexdigest() != expected_sha:
                raise ValueError("تغيّر ملف قالب APK المحفوظ؛ ارفعه من /admin من جديد.")
            patched_apk = self._patch_apk_template(apk_template_bytes, service_url)
            signed_apk = self._sign_apk(patched_apk)
        except Exception as exc:
            self.sessions.pop(uid, None)
            token = ""
            reason = str(exc) if isinstance(exc, ValueError) and str(exc) else "تعذر تنزيل أو توقيع قالب APK."
            self._send(chat_id, f"{reason} لم أُنشئ مستودع GitHub أو خدمة Render.")
            return

        progress_id = self._send(
            chat_id,
            "╭━━ ⚡ VIDLYNX • BOT FACTORY ━━╮\n\n◐ بدأ تجهيز بوتك…\n\nالمحرّك يعمل على إعداد بيئة الإنشاء.",
        )
        if progress_id:
            state["progress_message_id"] = progress_id
        self._animate_progress(chat_id, state, "تحليل القالب وتجهيز بيئة البوت")
        try:
            status, user = self._github_request(github_key, "GET", "/user", timeout=20)
        except Exception:
            status, user = 0, {}
        if status != 200 or not isinstance(user, dict) or not user.get("login"):
            detail = self._safe_error_detail(user, secrets_to_hide)
            self.sessions.pop(uid, None)
            token = ""
            reason = f" (HTTP {status})" if status else ""
            self._progress(chat_id, state, "فشل التحقق من GitHub" + reason + (f": {detail}" if detail else "؛ لم يُنشأ مستودع أو خدمة."))
            return
        login = str(user["login"])
        self._animate_progress(chat_id, state, "إنشاء مستودع مشروعك")
        try:
            status, repo_data = self._github_request(github_key, "POST", "/user/repos", {
                "name": repo_name,
                "description": "Bot generated from the configured factory template",
                "private": False,
                "auto_init": True,
                "has_issues": False,
                "has_projects": False,
                "has_wiki": False,
            }, timeout=30)
        except Exception:
            self.sessions[uid] = {"stage": "create_unknown"}
            token = ""
            self._progress(chat_id, state, "انقطع الاتصال أثناء إنشاء مستودع GitHub؛ ربما وصل الطلب. تحقّق من GitHub قبل إعادة المحاولة لتجنب التكرار.")
            return
        if status != 201 or not isinstance(repo_data, dict) or not repo_data.get("name"):
            detail = self._safe_error_detail(repo_data, secrets_to_hide)
            self.sessions.pop(uid, None)
            token = ""
            self._progress(chat_id, state, f"لم يُنشأ مستودع GitHub (HTTP {status})." + (f" السبب: {detail}" if detail else " تحقق من صلاحية إنشاء مستودع عام."))
            return
        repo_owner = str((repo_data.get("owner") or {}).get("login") or login)
        repo_actual_name = str(repo_data.get("name") or repo_name)
        repo_url = str(repo_data.get("html_url") or f"https://github.com/{repo_owner}/{repo_actual_name}")
        branch = str(repo_data.get("default_branch") or "main")
        self._animate_progress(chat_id, state, "رفع ملفات المشروع وتأمين الإعدادات")
        for path, content in (
            ("server.js", public_server),
            ("data.json", public_data_json),
            ("package.json", str(config["package_json"])),
        ):
            try:
                upload_status, upload_response = self._upload_github_file(
                    github_key, repo_owner, repo_actual_name, path, content, branch
                )
            except Exception:
                upload_status, upload_response = 0, {}
            if upload_status not in (200, 201):
                detail = self._safe_error_detail(upload_response, secrets_to_hide)
                self.sessions.pop(uid, None)
                token = ""
                self._progress(chat_id, state, f"أُنشئ المستودع العام {repo_url}، لكن رفع {path} فشل (HTTP {upload_status})."
                               + (f" السبب: {detail}" if detail else " لم أرسل طلب إنشاء خدمة Render."))
                return

        try:
            readme_removed, readme_result = self._remove_default_readme(
                github_key, repo_owner, repo_actual_name, branch
            )
        except Exception:
            readme_removed, readme_result = False, {}
        if not readme_removed:
            detail = self._safe_error_detail(readme_result, secrets_to_hide)
            self.sessions.pop(uid, None)
            token = ""
            self._progress(chat_id, state,
                           f"رُفعت ملفات القالب الثلاثة إلى {repo_url}، لكن تعذّر حذف README الافتراضي. لم أرسل طلب إنشاء خدمة Render."
                           + (f" السبب: {detail}" if detail else ""))
            return

        owner_id = str(uid)
        body = {
            "type": "web_service",
            "name": service_name,
            "ownerId": str(config["render_owner_id"]),
            "repo": repo_url,
            "branch": branch,
            "autoDeployTrigger": "commit",
            "envVars": [
                {"key": "TELEGRAM_BOT_TOKEN", "value": token},
                {"key": "OWNER_ID", "value": owner_id},
            ],
            "serviceDetails": {
                "env": "node",
                "runtime": "node",
                "envSpecificDetails": {"buildCommand": "npm install", "startCommand": "npm start"},
                "plan": "free",
                "region": "frankfurt",
                "numInstances": 1,
                "buildPlan": "starter",
            },
        }
        self._animate_progress(chat_id, state, "إطلاق خدمة البوت على Render Free")
        try:
            status, response = self.render_request(render_key, "POST", "/services", body, timeout=40)
        except Exception:
            self.sessions[uid] = {"stage": "create_unknown"}
            body["envVars"] = []
            token = ""
            self._progress(chat_id, state, f"أُنشئ المستودع العام {repo_url}، لكن انقطع الاتصال أثناء طلب Render؛ قد تكون الخدمة أُنشئت. تحقّق من Render قبل إعادة المحاولة.")
            return
        finally:
            body["envVars"] = []
        token = ""
        if status != 201 or not isinstance(response, dict):
            detail = self._safe_error_detail(response, secrets_to_hide)
            self.sessions.pop(uid, None)
            if status == 402:
                msg = "رفض Render إنشاء الخدمة لأنه طلب وسيلة دفع؛ لم أجرِ أي دفع أو ترقية."
            else:
                msg = f"لم ينشئ Render الخدمة (HTTP {status})."
            if detail:
                msg += f" سبب Render: {detail}."
            msg += f"\nالمستودع العام: {repo_url}"
            self._progress(chat_id, state, msg)
            return

        wrapped = response.get("serviceAndDeploy") if isinstance(response.get("serviceAndDeploy"), dict) else response
        service = wrapped.get("service") if isinstance(wrapped.get("service"), dict) else response.get("service")
        if not isinstance(service, dict):
            service = wrapped if isinstance(wrapped, dict) and wrapped.get("id") else {}
        service_id = str(service.get("id") or "")
        deploy = wrapped.get("deploy") if isinstance(wrapped.get("deploy"), dict) else response.get("deploy")
        deploy_id = str((deploy or {}).get("id") or response.get("deployId") or "")
        details = service.get("serviceDetails") if isinstance(service.get("serviceDetails"), dict) else {}
        service_url = str(details.get("url") or service.get("url") or f"https://{service_name}.onrender.com")
        dashboard_url = str(service.get("dashboardUrl") or "")
        if service_url != f"https://{service_name}.onrender.com":
            try:
                signed_apk = self._sign_apk(self._patch_apk_template(apk_template_bytes, service_url))
            except Exception:
                signed_apk = b""
        if not service_id:
            self.sessions[uid] = {"stage": "create_unknown"}
            self._progress(chat_id, state, f"Render رد على إنشاء الخدمة لكن لم يُرجع معرّفًا لتأكيد النشر. المستودع: {repo_url}\nتحقق من لوحة Render قبل أي محاولة أخرى.")
            return

        self._progress(chat_id, state, f"⚡ أُنشئت الخدمة {service_name} بخطة Free.\nجارٍ بناء البوت ونشره…")
        last_status = ""
        final_deploy: dict[str, Any] = {}
        for attempt in range(120):
            try:
                dstatus, deploy_rows = self.render_request(
                    render_key, "GET",
                    f"/services/{urllib.parse.quote(service_id, safe='')}/deploys?limit=1",
                    timeout=20,
                )
            except Exception:
                dstatus, deploy_rows = 0, []
            current_deploy: dict[str, Any] = {}
            if dstatus == 200 and isinstance(deploy_rows, list) and deploy_rows:
                row = deploy_rows[0]
                current_deploy = row.get("deploy") if isinstance(row, dict) and isinstance(row.get("deploy"), dict) else (row if isinstance(row, dict) else {})
                current = str(current_deploy.get("status") or "").lower()
                if current:
                    last_status = current
                    final_deploy = current_deploy
                if current == "live":
                    self.sessions.pop(uid, None)
                    lines = ["تم نشر البوت بنجاح على Render Free.", f"المستودع العام: {repo_url}", f"رابط الخدمة: {service_url}"]
                    if dashboard_url:
                        lines.append(f"لوحة الخدمة: {dashboard_url}")
                    if signed_apk and self.send_document is not None:
                        try:
                            self.send_document(chat_id, f"vidlynx-app-{uid}.apk", signed_apk,
                                               "تطبيقك جاهز وموقّع، ورابط الخدمة مضاف إليه.")
                            lines.append("أُرسل إليك تطبيق APK بعد تعديل assets/connection.json وتوقيعه.")
                        except Exception:
                            lines.append("تعذر إرسال APK عبر Telegram؛ خدمة البوت منشورة وتعمل.")
                    else:
                        lines.append("خدمة البوت منشورة، لكن لم يتوفر إرسال APK الناتج.")
                    self._progress(chat_id, state, "\n".join(lines))
                    return
                failed_states = {"failed", "build_failed", "update_failed", "canceled", "build_canceled", "deactivated"}
                if current in failed_states:
                    detail = self._safe_error_detail(final_deploy, secrets_to_hide)
                    logs = self._render_build_logs(render_key, str(config["render_owner_id"]), service_id, secrets_to_hide)
                    self.sessions.pop(uid, None)
                    lines = [f"فشل نشر البوت على Render؛ الحالة: {current}."]
                    if detail:
                        lines.append(f"تفاصيل Render: {detail}")
                    if logs:
                        lines.append("آخر رسائل سجل البناء:\n" + logs)
                    elif not detail:
                        lines.append("لم يُرجع Render تفاصيل نصية؛ راجع سجل البناء في لوحة الخدمة.")
                    if dashboard_url:
                        lines.append(f"لوحة الخدمة: {dashboard_url}")
                    lines.append(f"المستودع العام: {repo_url}")
                    self._progress(chat_id, state, "\n".join(lines))
                    return
            if attempt and attempt % 12 == 0:
                self._progress(chat_id, state, f"⏳ ما زال Render يبني الخدمة؛ آخر حالة: {last_status or 'غير متاحة'}.")
            if attempt < 119:
                time.sleep(5)

        self.sessions.pop(uid, None)
        lines = [f"لم يصل النشر إلى حالة نهائية خلال 10 دقائق؛ آخر حالة: {last_status or 'غير متاحة'}.",
                 f"رابط الخدمة: {service_url}", f"المستودع العام: {repo_url}"]
        if dashboard_url:
            lines.append(f"لوحة الخدمة: {dashboard_url}")
        if deploy_id:
            lines.append(f"معرّف النشر: {deploy_id}")
        self._progress(chat_id, state, "\n".join(lines))
