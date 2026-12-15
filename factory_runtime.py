#!/usr/bin/env python3
"""Telegram bot factory flow. External APIs are injectable for local mock tests."""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import stat
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

GITHUB_API = "https://api.github.com"
RENDER_API = "https://api.render.com/v1"
CONFIG_ENV = "FACTORY_CONFIG_RECORD"
MAX_JS_BYTES = 80_000
MAX_PACKAGE_BYTES = 20_000
MAX_TELEGRAM_FILE_BYTES = 100_000

TelegramCall = Callable[[str, dict[str, Any] | None], Any]
SendCall = Callable[[int, str, list[list[dict[str, str]]] | None], None]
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
        self.delete_message = delete_message
        self.http_request = http_request
        self.render_request = render_request or self._render_request
        self.service_id = service_id
        self.saved_render_key = saved_render_key
        self.sessions: dict[int, dict[str, Any]] = {}

    @staticmethod
    def button(text: str, data: str) -> dict[str, str]:
        return {"text": text, "callback_data": data}

    def _send(self, chat_id: int, text: str, keyboard: list[list[dict[str, str]]] | None = None) -> None:
        self.send_message(chat_id, text, keyboard)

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
        path = f"/services/{urllib.parse.quote(service_id, safe='')}/env-vars/{CONFIG_ENV}"
        try:
            status, _ = self.render_request(render_key, "PUT", path, {"value": serialized}, timeout=25)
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
            os.environ[CONFIG_ENV] = serialized
        except Exception:
            return False, "تعذر حفظ الإعدادات المشفّرة على الجهاز."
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
        self._send(chat_id, "مرحبًا. اضغط «صناعة بوت» ثم أرسل توكن البوت الذي تريد تشغيله.",
                   [[self.button("صناعة بوت", "make_bot")]])

    def _start_admin(self, chat_id: int) -> None:
        self.sessions[self.admin_id] = {"stage": "admin_server", "admin": {}}
        self._send(
            chat_id,
            "إعداد القالب: أرسل ملف server.js أولًا، ثم package.json.\n"
            "اجعل الكود يقرأ التوكن من process.env.TELEGRAM_BOT_TOKEN ومعرّف المالك من process.env.OWNER_ID. "
            "سيبقى المستودع عامًا؛ لا تضع أي مفاتيح أو توكنات حقيقية في الملفين. سأضع إحالة متغير البيئة في الكود لا التوكن الحقيقي."
        )

    def _download_document(self, file_id: str, max_bytes: int) -> bytes:
        info = self.telegram("getFile", {"file_id": file_id})
        file_path = str((info or {}).get("file_path") or "")
        if not file_path or file_path.startswith("/") or ".." in Path(file_path).parts:
            raise ValueError("invalid file reference")
        url = f"https://api.telegram.org/file/bot{self.bot_token}/{file_path}"
        request = urllib.request.Request(url, headers={"User-Agent": "VidLynxBot-Factory"})
        with urllib.request.urlopen(request, timeout=30) as response:
            data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("file too large")
        return data

    def _receive_template_file(self, message: dict[str, Any], state: dict[str, Any],
                               expected_name: str) -> bool:
        doc = message.get("document") or {}
        filename = Path(str(doc.get("file_name") or "")).name
        expected_size = MAX_JS_BYTES if expected_name == "server.js" else MAX_PACKAGE_BYTES
        if filename != expected_name or not doc.get("file_id"):
            self._send(int(message["chat"]["id"]), f"أرسل الملف باسم {expected_name} كما هو.")
            return False
        if int(doc.get("file_size") or 0) > expected_size:
            self._send(int(message["chat"]["id"]), f"حجم {expected_name} أكبر من الحد المسموح.")
            return False
        try:
            raw = self._download_document(str(doc["file_id"]), expected_size)
            text = raw.decode("utf-8")
        except Exception:
            self._send(int(message["chat"]["id"]), f"تعذر قراءة {expected_name}. أعد إرساله بترميز UTF-8.")
            return False
        admin = state.setdefault("admin", {})
        if expected_name == "server.js":
            admin["server_js"] = text
            state["stage"] = "admin_package"
            self._send(int(message["chat"]["id"]), "وصل server.js. أرسل الآن ملف package.json.")
            return True
        try:
            package = json.loads(text)
        except json.JSONDecodeError:
            self._send(int(message["chat"]["id"]), "package.json ليس JSON صالحًا؛ أعد إرساله.")
            return False
        if not isinstance(package, dict) or not isinstance(package.get("scripts"), dict) or not package["scripts"].get("start"):
            self._send(int(message["chat"]["id"]), "أضف scripts.start إلى package.json كي يتمكن Render من تشغيل البوت، ثم أعد إرساله.")
            return False
        admin["package_json"] = json.dumps(package, ensure_ascii=False, indent=2) + "\n"
        state["stage"] = "admin_placeholder"
        self._send(int(message["chat"]["id"]), "أرسل الكلمة أو العلامة الموجودة في server.js التي كانت مخصصة لموضع توكن البوت.")
        return True

    def _validate_template(self, server_js: str, package_json: str, marker: str) -> str | None:
        if not marker or len(marker) > 80 or not re.fullmatch(r"[A-Za-z0-9_:-]+", marker):
            return "استخدم علامة بسيطة من 1 إلى 80 حرفًا إنجليزيًا أو رقمًا أو _ أو : أو - ."
        if marker not in server_js:
            return "لم أجد العلامة التي أرسلتها في server.js. أرسل العلامة الموجودة حرفيًا."
        source = server_js + "\n" + package_json
        credential_patterns = (
            r"\b\d{5,}:[A-Za-z0-9_-]{20,}\b",
            r"\bgh[pousr]_[A-Za-z0-9]{25,}\b",
            r"\bgithub_pat_[A-Za-z0-9_]{25,}\b",
            r"\bAKIA[0-9A-Z]{16}\b",
            r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b",
            r"\bxox[baprs]-[A-Za-z0-9-]{15,}\b",
        )
        if any(re.search(pattern, source) for pattern in credential_patterns):
            return "يحتوي أحد الملفين على نمط مفتاح أو توكن حقيقي. احذف الأسرار من القالب ثم أعد رفع الملفات؛ لن أضعها في مستودع عام."
        try:
            package = json.loads(package_json)
        except Exception:
            return "package.json غير صالح. أعد تشغيل /admin وارفع نسخة صحيحة."
        if not package.get("scripts", {}).get("start"):
            return "package.json يحتاج scripts.start. أعد تشغيل /admin وارفع نسخة صحيحة."
        return None

    def _render_owners(self, key: str) -> list[dict[str, Any]]:
        status, data = self.render_request(key, "GET", "/owners?limit=100", timeout=20)
        if status != 200 or not isinstance(data, list):
            raise ValueError("render key rejected")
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
        self._send(chat_id, "أرسل مفتاح GitHub الشخصي بصلاحية إنشاء مستودعات عامة وكتابة الملفات. سأتحقق منه ثم أحذف رسالتك.")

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
            except Exception:
                self._send(chat_id, "لم أتمكن من التحقق من مفتاح Render أو لم يظهر له workspace. أرسل المفتاح مجددًا.")
                return
            state["admin"]["render_key"] = key
            state["admin"]["owners"] = owners
            if len(owners) == 1:
                state["admin"]["render_owner_id"] = owners[0]["id"]
                self._ask_github_key(chat_id)
                return
            state["stage"] = "admin_render_workspace"
            keyboard = [[self.button(owner["name"][:55], f"render_ws:{i}")] for i, owner in enumerate(owners[:20])]
            self._send(chat_id, "اختر مساحة Render التي ستُنشأ فيها الخدمات:", keyboard)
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
                self._send(chat_id, "لم أتمكن من التحقق من مفتاح GitHub. أرسل المفتاح مجددًا.")
                return
            admin = state.get("admin", {})
            server_js = str(admin.get("server_js") or "")
            package_json = str(admin.get("package_json") or "")
            marker = str(admin.get("token_placeholder") or "")
            error = self._validate_template(server_js, package_json, marker)
            if error:
                self._send(chat_id, error + " أرسل /admin لإعادة الإعداد.")
                self.sessions.pop(self.admin_id, None)
                return
            config = {
                "version": 1,
                "server_js": server_js,
                "package_json": package_json,
                "token_placeholder": marker,
                "owner_id": str(admin.get("owner_id") or self.admin_id),
                "render_key": str(admin.get("render_key") or ""),
                "render_owner_id": str(admin.get("render_owner_id") or ""),
                "github_token": key,
                "github_login": str(user["login"]),
            }
            self._send(chat_id, "اكتملت الإعدادات والتحقق من المفاتيح؛ أحفظ الآن القالب والمفاتيح مشفّرة.")
            ok, note = self._persist_settings(config)
            self.sessions.pop(self.admin_id, None)
            if ok:
                self._send(chat_id, "تم إعداد القالب بنجاح.\n" + note + "\n"
                           "المستودع لكل بوت سيكون عامًا، لكن التوكن الحقيقي سيُحفظ سرًا في Render فقط.")
            else:
                self._send(chat_id, note)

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
            self._send(chat_id, "استخدم /start ثم اضغط «صناعة بوت».")
            return
        stage = state.get("stage")
        if stage in ("admin_server", "admin_package"):
            if uid != self.admin_id:
                self.sessions.pop(uid, None)
                return
            self._receive_template_file(message, state, "server.js" if stage == "admin_server" else "package.json")
            return
        if stage == "admin_placeholder":
            if uid != self.admin_id:
                self.sessions.pop(uid, None)
                return
            marker = text
            server_js = str(state.get("admin", {}).get("server_js") or "")
            if not marker or len(marker) > 80 or marker not in server_js:
                self._send(chat_id, "أرسل العلامة الموجودة حرفيًا داخل server.js.")
                return
            state["admin"]["token_placeholder"] = marker
            state["stage"] = "admin_owner_id"
            self._send(chat_id, f"أرسل ID المالك الذي سيُمرر لكل بوت. المعتمد لهذا البوت هو {self.admin_id}.")
            return
        if stage == "admin_owner_id":
            if uid != self.admin_id:
                self.sessions.pop(uid, None)
                return
            owner_id = text
            if not owner_id.isdigit() or owner_id != str(self.admin_id):
                self._send(chat_id, f"استخدم ID المالك المعتمد {self.admin_id}.")
                return
            state["admin"]["owner_id"] = owner_id
            draft = dict(self.load_settings() or {})
            draft.update({
                "version": 1,
                "server_js": str(state["admin"].get("server_js") or ""),
                "package_json": str(state["admin"].get("package_json") or ""),
                "token_placeholder": str(state["admin"].get("token_placeholder") or ""),
                "owner_id": owner_id,
            })
            if not draft.get("render_key") and self.saved_render_key is not None:
                try:
                    draft["render_key"] = str(self.saved_render_key() or "")
                except Exception:
                    draft["render_key"] = ""
            ok, note = self._persist_settings(draft)
            if not ok:
                self._send(chat_id, note + " أرسل /admin بعد تجهيز التخزين الدائم.")
                return
            self.sessions.pop(self.admin_id, None)
            child_note = (
                "تم الحفاظ على إعدادات GitHub السابقة، ويمكن إنشاء بوتات فرعية."
                if draft.get("github_token") else
                "لم تُحفظ بيانات GitHub؛ لم أعتبر إعداد نشر البوتات الفرعية مكتملًا."
            )
            self._send(chat_id, "تم حفظ القالب بنجاح.\n" + note + "\n" + child_note)
            return
        if stage in ("admin_render_key", "admin_github_key"):
            if uid != self.admin_id:
                self.sessions.pop(uid, None)
                return
            self._admin_key_step(message, state, text)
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
            self.telegram("answerCallbackQuery", {"callback_query_id": query.get("id", "")})
        except Exception:
            pass
        data = str(query.get("data") or "")
        state = self.sessions.get(uid)
        if data == "make_bot":
            config = self.load_settings()
            if not config:
                self._send(chat_id, "لم يجهز المسؤول القالب بعد. حاول لاحقًا.")
                return
            self.sessions[uid] = {"stage": "await_child_token"}
            self._send(chat_id, "أرسل توكن البوت الذي تريد تشغيله. سأحذف رسالة التوكن بعد استلامها، ولن أضعه في المستودع العام.")
            return
        if data.startswith("render_ws:") and uid == self.admin_id and state and state.get("stage") == "admin_render_workspace":
            try:
                index = int(data.split(":", 1)[1])
                owner = state["admin"]["owners"][index]
            except Exception:
                self._send(chat_id, "اختيار مساحة Render غير صالح. أرسل /admin للبدء من جديد.")
                return
            state["admin"]["render_owner_id"] = owner["id"]
            self._ask_github_key(chat_id)
            return
        self._send(chat_id, "انتهت صلاحية هذا الزر. أرسل /start.")

    @staticmethod
    def _public_server_source(source: str, marker: str) -> str:
        """Replace a quoted/unquoted token marker with a runtime env reference, never a secret."""
        if not marker or marker not in source:
            raise ValueError("template marker missing")
        quoted = re.compile(r"(['\"`])" + re.escape(marker) + r"\1")
        source = quoted.sub("process.env.TELEGRAM_BOT_TOKEN", source)
        return source.replace(marker, "process.env.TELEGRAM_BOT_TOKEN")

    def _upload_github_file(self, token: str, owner: str, repo: str, path: str,
                            content: str, branch: str) -> tuple[int, Any]:
        encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
        endpoint = f"/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}/contents/{urllib.parse.quote(path, safe='/')}"
        return self._github_request(token, "PUT", endpoint, {
            "message": f"Add {path} for generated bot",
            "content": encoded,
            "branch": branch,
        }, timeout=30)

    def _create_bot(self, uid: int, chat_id: int, state: dict[str, Any], config: dict[str, Any]) -> None:
        token = str(state.get("child_token") or "")
        # Keep the token only for this request; it is never included in GitHub content.
        state.pop("child_token", None)
        repo_name = f"vidlynx-bot-{uid}-{secrets.token_hex(3)}"
        marker = str(config.get("token_placeholder") or "")
        try:
            public_server = self._public_server_source(str(config["server_js"]), marker)
        except Exception:
            self.sessions.pop(uid, None)
            self._send(chat_id, "تعذر تجهيز القالب؛ على المسؤول إعادة إعداده عبر /admin.")
            return
        if not all(str(config.get(key) or "") for key in ("github_token", "render_key", "render_owner_id")):
            self.sessions.pop(uid, None)
            self._send(chat_id, "القالب محفوظ، لكن إعداد نشر البوتات الفرعية غير مكتمل: بيانات GitHub أو Render غير موجودة. لم أطلب إنشاء مستودع أو خدمة.")
            return
        self._send(chat_id, "أتحقق من القالب ثم أنشئ مستودع GitHub عامًا وأرسل بعده طلب خدمة Free إلى Render…")
        try:
            status, user = self._github_request(str(config["github_token"]), "GET", "/user", timeout=20)
        except Exception:
            status, user = 0, {}
        if status != 200 or not isinstance(user, dict) or not user.get("login"):
            self.sessions.pop(uid, None)
            self._send(chat_id, "تعذر التحقق من اتصال GitHub؛ لم أطلب إنشاء مستودع أو خدمة.")
            return
        login = str(user["login"])
        try:
            status, repo_data = self._github_request(str(config["github_token"]), "POST", "/user/repos", {
                "name": repo_name,
                "description": "Bot generated by VidLynxBot factory",
                "private": False,
                "auto_init": True,
                "has_issues": False,
                "has_projects": False,
                "has_wiki": False,
            }, timeout=30)
        except Exception:
            self.sessions[uid] = {"stage": "create_unknown"}
            self._send(chat_id, "انقطع الاتصال أثناء إنشاء المستودع؛ ربما وصل الطلب. لن أعيده تلقائيًا لتجنب مستودع مكرر؛ تحقّق من GitHub قبل المحاولة مجددًا.")
            return
        if status != 201 or not isinstance(repo_data, dict) or not repo_data.get("name"):
            self.sessions.pop(uid, None)
            self._send(chat_id, f"لم يُنشأ المستودع (HTTP {status}). تحقق من صلاحيات GitHub لإنشاء مستودع عام ورفع محتوى.")
            return
        repo_owner = str((repo_data.get("owner") or {}).get("login") or login)
        repo_actual_name = str(repo_data.get("name") or repo_name)
        repo_url = str(repo_data.get("html_url") or f"https://github.com/{repo_owner}/{repo_actual_name}")
        branch = str(repo_data.get("default_branch") or "main")
        try:
            st1, _ = self._upload_github_file(str(config["github_token"]), repo_owner, repo_actual_name, "server.js", public_server, branch)
            if st1 not in (200, 201):
                self.sessions.pop(uid, None)
                self._send(chat_id, f"أُنشئ المستودع العام {repo_url}، لكن رفع server.js فشل (HTTP {st1}); لم أطلب خدمة Render.")
                return
            st2, _ = self._upload_github_file(str(config["github_token"]), repo_owner, repo_actual_name, "package.json", str(config["package_json"]), branch)
            if st2 not in (200, 201):
                self.sessions.pop(uid, None)
                self._send(chat_id, f"أُنشئ المستودع العام {repo_url} ورفع server.js، لكن رفع package.json فشل (HTTP {st2}); لم أطلب خدمة Render.")
                return
        except Exception:
            self.sessions.pop(uid, None)
            self._send(chat_id, f"أُنشئ المستودع العام {repo_url}، لكن تعذر تأكيد رفع الملفات؛ لم أطلب خدمة Render. تحقّق من GitHub قبل إعادة المحاولة.")
            return
        owner_id = str(config.get("owner_id") or self.admin_id)
        service_name = f"vidlynx-{uid}-{secrets.token_hex(3)}"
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
        # Drop references as soon as the request is prepared; the token is sent only to Render.
        try:
            status, response = self.render_request(str(config["render_key"]), "POST", "/services", body, timeout=40)
        except Exception:
            self.sessions[uid] = {"stage": "create_unknown"}
            self._send(chat_id, f"أُنشئ المستودع العام {repo_url}، وانقطع الاتصال أثناء طلب Render. قد تكون الخدمة أُنشئت؛ لن أكرر الطلب تلقائيًا. تحقق من Render قبل المحاولة مرة أخرى.")
            return
        finally:
            body["envVars"] = []
            token = ""
        if status != 201 or not isinstance(response, dict):
            self.sessions.pop(uid, None)
            if status == 402:
                msg = "طلب Render وسيلة دفع؛ أوقفت العملية ولم أطلب ترقية أو دفعة."
            else:
                msg = f"لم ينشئ Render الخدمة (HTTP {status}). المستودع العام جاهز: {repo_url}"
            self._send(chat_id, msg)
            return
        service = response.get("service") if isinstance(response.get("service"), dict) else response
        details = service.get("serviceDetails") if isinstance(service, dict) else {}
        service_url = (details or {}).get("url") or service.get("url") or ""
        self.sessions.pop(uid, None)
        lines = ["وصل طلب إنشاء الخدمة بخطة Free.", f"المستودع العام: {repo_url}"]
        if service_url:
            lines.append(f"النطاق: {service_url}")
        lines.append("الحالة: قيد النشر؛ لم أعتبرها جاهزة قبل تحقق Render.")
        self._send(chat_id, "\n".join(lines))
