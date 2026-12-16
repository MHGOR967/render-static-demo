#!/usr/bin/env python3
"""Single-user Telegram bot for creating Render Free web services.

The Render API key is encrypted at rest; conversation data and secrets are not
logged or printed.
"""
from __future__ import annotations

import base64
import json
import os
import random
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

ALLOWED_USER_ID = 5653088167
REGION = "frankfurt"
RENDER_API = "https://api.render.com/v1"
GITHUB_API = "https://api.github.com"
BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
PUBLIC_SITE_URL = os.environ.get("PUBLIC_SITE_URL", "").strip().rstrip("/")
RECOVERY_SERVICE_NAME = "cue-deploy-a91d01d9"
STATE_DIR = Path(os.environ.get(
    "BOT_STATE_DIR", str(Path.home() / ".local" / "state" / "cue-render-deploy-bot")
)).expanduser()
SAVED_KEY_FILE = STATE_DIR / "render-api-key.json"
HOSTED_KEY_VAR = "RENDER_SAVED_KEY_RECORD"

# Active conversation state is in memory; the validated API key is persisted separately.
sessions: dict[int, dict[str, Any]] = {}
BOT_READY = False


def public_site_line() -> str:
    return f"\nصفحة البوت: {PUBLIC_SITE_URL}" if PUBLIC_SITE_URL else ""


class NetworkFailure(Exception):
    pass


def decode_json(data: bytes) -> Any:
    try:
        return json.loads(data.decode("utf-8"))
    except Exception:
        return {}


def request_json(url: str, method: str = "GET", body: Any = None,
                 headers: dict[str, str] | None = None, timeout: int = 25) -> tuple[int, Any]:
    payload = None if body is None else json.dumps(body).encode("utf-8")
    req_headers = {"Accept": "application/json", "User-Agent": "Cue-Render-Deploy-Bot/1.0"}
    if payload is not None:
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=payload, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, decode_json(resp.read())
    except urllib.error.HTTPError as exc:
        try:
            payload = exc.read(20000)
        except Exception:
            payload = b""
        return exc.code, decode_json(payload)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        # Do not include exception text: some libraries include the full URL.
        raise NetworkFailure(type(exc).__name__) from None


def tg(method: str, data: dict[str, Any] | None = None) -> Any:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    encoded = urllib.parse.urlencode({
        k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
        for k, v in (data or {}).items()
    }).encode("utf-8")
    req = urllib.request.Request(
        url, data=encoded,
        headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "Cue-Render-Deploy-Bot/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=35) as resp:
            result = decode_json(resp.read())
    except Exception:
        raise NetworkFailure("telegram") from None
    if not isinstance(result, dict) or not result.get("ok"):
        description = str(result.get("description") or "").lower() if isinstance(result, dict) else ""
        if int(result.get("error_code") or 0) == 400 and "message is not modified" in description:
            raise NetworkFailure("message_not_modified")
        raise NetworkFailure("telegram_api")
    return result.get("result")


def send(chat_id: int, text: str, keyboard: list[list[dict[str, str]]] | None = None) -> Any:
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if keyboard:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    return tg("sendMessage", payload)


def send_document(chat_id: int, filename: str, content: bytes, caption: str = "") -> Any:
    if len(content) > 50_000_000:
        raise NetworkFailure("telegram_document_size")
    boundary = "----CueAPK" + secrets.token_hex(16)
    safe_name = Path(filename).name.replace('"', "").replace("\r", "").replace("\n", "")
    fields = {"chat_id": str(chat_id), "caption": caption}
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.extend([
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
            value.encode("utf-8"), b"\r\n",
        ])
    parts.extend([
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="document"; filename="{safe_name}"\r\n'.encode(),
        b"Content-Type: application/vnd.android.package-archive\r\n\r\n",
        content, b"\r\n", f"--{boundary}--\r\n".encode(),
    ])
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument",
        data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                 "User-Agent": "Cue-Render-Deploy-Bot/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            result = decode_json(response.read())
    except Exception:
        raise NetworkFailure("telegram_document") from None
    if not isinstance(result, dict) or not result.get("ok"):
        raise NetworkFailure("telegram_document")
    return result.get("result")


def button(text: str, callback_data: str) -> dict[str, str]:
    return {"text": text, "callback_data": callback_data}


def delete_message(chat_id: int, message_id: int) -> bool:
    try:
        tg("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
        return True
    except Exception:
        return False


def render_request(token: str, method: str, path: str, body: Any = None,
                   timeout: int = 25) -> tuple[int, Any]:
    return request_json(
        RENDER_API + path,
        method=method,
        body=body,
        headers={"Authorization": f"Bearer {token}"},
        timeout=timeout,
    )


def render_message(payload: Any, token: str) -> str:
    if isinstance(payload, dict):
        parts: list[str] = []
        for key in ("message", "error", "detail", "code"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                parts.append(value)
        if not parts and isinstance(payload.get("errors"), list):
            for item in payload["errors"][:3]:
                if isinstance(item, dict):
                    parts.extend(str(v) for v in item.values() if isinstance(v, str))
        text = "; ".join(parts)
    else:
        text = ""
    text = text.replace(token, "[مخفي]")
    text = re.sub(r"\b(?:rnd|rnd_live|re)_[A-Za-z0-9_-]{12,}\b", "[بيانات مخفية]", text, flags=re.I)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:500]


def extract_service_and_deploy(payload: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Accept Render's serviceAndDeploy response with service.id nested below the root."""
    if not isinstance(payload, dict):
        return None, None
    wrapped = payload.get("serviceAndDeploy")
    root = wrapped if isinstance(wrapped, dict) else payload
    service = root.get("service") if isinstance(root.get("service"), dict) else root
    if not isinstance(service, dict) or not service.get("id"):
        return None, None
    deploy_id = payload.get("deployId") or root.get("deployId")
    return service, str(deploy_id) if deploy_id else None


def matching_services(payload: Any, name: str) -> list[dict[str, Any]] | None:
    """Return exact-name matches, or None when the Render response cannot be read safely."""
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        rows = next((payload[key] for key in ("services", "items", "data")
                     if isinstance(payload.get(key), list)), None)
        if rows is None:
            return None
    else:
        return None
    matches: list[dict[str, Any]] = []
    for row in rows:
        service = row.get("service") if isinstance(row, dict) and isinstance(row.get("service"), dict) else row
        if isinstance(service, dict) and service.get("name") == name and service.get("id"):
            matches.append(service)
    return matches


def parse_repo_url(text: str) -> tuple[str, str, str, str | None] | None:
    raw = text.strip()
    try:
        parsed = urllib.parse.urlparse(raw)
    except Exception:
        return None
    if parsed.scheme not in ("https", "http") or (parsed.hostname or "").lower() not in ("github.com", "www.github.com"):
        return None
    parts = [urllib.parse.unquote(p) for p in parsed.path.strip("/").split("/") if p]
    if len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1]
    repo = repo.removesuffix(".git")
    valid = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
    if not valid.fullmatch(owner) or not valid.fullmatch(repo):
        return None
    branch = None
    if len(parts) >= 4 and parts[2] == "tree":
        branch = "/".join(parts[3:])
    repo_url = f"https://github.com/{owner}/{repo}"
    return owner, repo, repo_url, branch


def github_get(url: str) -> tuple[int, Any]:
    return request_json(url, headers={
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }, timeout=15)


def github_content(owner: str, repo: str, path: str, branch: str | None) -> Any:
    url = f"{GITHUB_API}/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}/contents/{urllib.parse.quote(path, safe='/')}"
    if branch:
        url += "?ref=" + urllib.parse.quote(branch, safe="")
    status, payload = github_get(url)
    if status != 200 or not isinstance(payload, dict):
        return None
    encoded = payload.get("content")
    if not isinstance(encoded, str):
        return None
    try:
        return base64.b64decode(encoded).decode("utf-8", "replace")
    except Exception:
        return None


def infer_config(owner: str, repo: str, branch: str | None) -> tuple[dict[str, str] | None, str | None, bool]:
    """Return config, default branch, and whether repository metadata was public."""
    api_repo = f"{GITHUB_API}/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}"
    status, info = github_get(api_repo)
    public_metadata = status == 200 and isinstance(info, dict)
    default_branch = info.get("default_branch") if public_metadata else None
    ref = branch or default_branch
    root_url = f"{api_repo}/contents"
    if ref:
        root_url += "?ref=" + urllib.parse.quote(ref, safe="")
    root_status, root = github_get(root_url)
    names = set()
    if root_status == 200 and isinstance(root, list):
        names = {str(item.get("name", "")) for item in root if isinstance(item, dict)}

    if "Dockerfile" in names:
        return {"runtime": "docker", "build": "", "start": ""}, default_branch, public_metadata

    if "package.json" in names:
        raw = github_content(owner, repo, "package.json", ref)
        try:
            package = json.loads(raw or "{}")
        except Exception:
            package = {}
        scripts = package.get("scripts", {}) if isinstance(package, dict) else {}
        if isinstance(scripts, dict) and scripts.get("start"):
            build = "npm ci" if "package-lock.json" in names else "npm install"
            if scripts.get("build"):
                build += " && npm run build"
            return {"runtime": "node", "build": build, "start": "npm start"}, default_branch, public_metadata
        main = package.get("main") if isinstance(package, dict) else None
        if isinstance(main, str) and re.fullmatch(r"[A-Za-z0-9_./-]+\.js", main):
            return {"runtime": "node", "build": "npm install", "start": f"node {main}"}, default_branch, public_metadata
        for candidate in ("server.js", "index.js", "app.js"):
            if candidate in names:
                return {"runtime": "node", "build": "npm install", "start": f"node {candidate}"}, default_branch, public_metadata

    if "requirements.txt" in names or "pyproject.toml" in names:
        req = github_content(owner, repo, "requirements.txt", ref) if "requirements.txt" in names else ""
        py_app = None
        for candidate in ("app.py", "main.py"):
            if candidate in names:
                code = github_content(owner, repo, candidate, ref) or ""
                if "FastAPI(" in code or "fastapi" in (req or "").lower():
                    py_app = (candidate[:-3] + ":app", "uvicorn")
                    break
                if "Flask(" in code or "flask" in (req or "").lower():
                    py_app = (candidate[:-3] + ":app", "gunicorn")
                    break
        if py_app:
            build = "pip install -r requirements.txt" if "requirements.txt" in names else "pip install ."
            start = f"{py_app[1]} {py_app[0]} --host 0.0.0.0 --port $PORT" if py_app[1] == "uvicorn" else f"gunicorn {py_app[0]} --bind 0.0.0.0:$PORT"
            if py_app[1] == "gunicorn" and "gunicorn" not in (req or "").lower():
                build += " && pip install gunicorn"
            if py_app[1] == "uvicorn" and "uvicorn" not in (req or "").lower():
                build += " && pip install uvicorn"
            return {"runtime": "python", "build": build, "start": start}, default_branch, public_metadata

    return None, default_branch, public_metadata


def parse_custom_config(text: str) -> dict[str, str] | None:
    raw = text.strip()
    if "|" in raw:
        pieces = [p.strip() for p in raw.split("|", 2)]
    else:
        pieces = [p.strip() for p in raw.splitlines()[:3]]
    if len(pieces) != 3:
        return None
    runtime = pieces[0].lower()
    runtime = {"node.js": "node", "js": "node", "py": "python"}.get(runtime, runtime)
    if runtime not in {"node", "python", "ruby", "go", "rust", "elixir", "docker"}:
        return None
    if runtime != "docker" and (not pieces[1] or not pieces[2]):
        return None
    return {"runtime": runtime, "build": pieces[1], "start": pieces[2]}


def clean_session(uid: int) -> None:
    sessions.pop(uid, None)


class SavedKeyError(Exception):
    """A saved key could not be read or written safely."""


def _saved_key_cipher(salt: bytes) -> Fernet:
    if not BOT_TOKEN:
        raise SavedKeyError()
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(), length=32, salt=salt, iterations=600_000
    )
    key = base64.urlsafe_b64encode(kdf.derive(BOT_TOKEN.encode("utf-8")))
    return Fernet(key)


def save_render_key(token: str) -> None:
    """Encrypt the key and atomically save it with owner-only file permissions."""
    temp_path: Path | None = None
    try:
        STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(STATE_DIR, 0o700)
        salt = secrets.token_bytes(16)
        ciphertext = _saved_key_cipher(salt).encrypt(token.encode("utf-8"))
        record = {
            "version": 1,
            "salt": base64.b64encode(salt).decode("ascii"),
            "ciphertext": ciphertext.decode("ascii"),
        }
        serialized_record = json.dumps(record, separators=(",", ":"))
        service_id = os.environ.get("RENDER_SERVICE_ID", "").strip()
        if service_id:
            path = f"/services/{urllib.parse.quote(service_id, safe='')}/env-vars/{HOSTED_KEY_VAR}"
            status, _ = render_request(token, "PUT", path, {"value": serialized_record})
            if status != 200:
                raise SavedKeyError()
            os.environ[HOSTED_KEY_VAR] = serialized_record
        temp_path = STATE_DIR / (".render-api-key-" + secrets.token_hex(8) + ".tmp")
        fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(serialized_record.encode("utf-8") + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, SAVED_KEY_FILE)
        os.chmod(SAVED_KEY_FILE, 0o600)
    except Exception:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except Exception:
                pass
        raise SavedKeyError() from None


def load_saved_render_key() -> str | None:
    """Load and decrypt the saved key; never expose parse/decryption errors."""
    hosted_record = os.environ.get(HOSTED_KEY_VAR, "")
    if not SAVED_KEY_FILE.exists() and not hosted_record:
        return None
    try:
        if SAVED_KEY_FILE.exists():
            os.chmod(SAVED_KEY_FILE, 0o600)
            record = json.loads(SAVED_KEY_FILE.read_text(encoding="utf-8"))
        else:
            record = json.loads(hosted_record)
        if not isinstance(record, dict) or record.get("version") != 1:
            raise ValueError
        salt = base64.b64decode(record["salt"], validate=True)
        ciphertext = record["ciphertext"].encode("ascii")
        return _saved_key_cipher(salt).decrypt(ciphertext).decode("utf-8")
    except Exception:
        raise SavedKeyError() from None


def forget_saved_render_key() -> None:
    """Remove the persistent key file, leaving no API key on disk."""
    try:
        service_id = os.environ.get("RENDER_SERVICE_ID", "").strip()
        if service_id and os.environ.get(HOSTED_KEY_VAR):
            token = load_saved_render_key()
            if not token:
                raise SavedKeyError()
            path = f"/services/{urllib.parse.quote(service_id, safe='')}/env-vars/{HOSTED_KEY_VAR}"
            status, _ = render_request(token, "DELETE", path)
            if status not in (204, 404):
                raise SavedKeyError()
            os.environ.pop(HOSTED_KEY_VAR, None)
        SAVED_KEY_FILE.unlink(missing_ok=True)
    except Exception:
        raise SavedKeyError() from None
    try:
        STATE_DIR.rmdir()
    except OSError:
        pass


def ready_message(chat_id: int) -> None:
    send(chat_id,
         f"تم قبول مفتاح Render وحُفظ مشفرًا لهذا البوت. يوجد طلب سابق للخدمة {RECOVERY_SERVICE_NAME}. "
         "تحقق من الخدمة الموجودة أولًا؛ هذا الفحص للقراءة فقط ولن ينشئ خدمة جديدة. "
         f"لن أبدأ إنشاء مشروع آخر قبل التحقق من الطلب السابق.{public_site_line()}",
         [[button("التحقق من الخدمة الموجودة", "recover")],
          [button("إنهاء الجلسة", "cancel")],
          [button("حذف المفتاح المحفوظ", "forget")]])


def activate_render_key(chat_id: int, key: str, *, persist: bool, from_saved: bool,
                        removed: bool = True) -> None:
    uid = ALLOWED_USER_ID
    if not key or len(key) > 1000:
        send(chat_id, "تعذر التحقق من المفتاح. استخدم /start لإعادة المحاولة.")
        return
    try:
        status, payload = render_request(key, "GET", "/owners?limit=100", timeout=20)
    except NetworkFailure:
        key = ""
        if from_saved:
            send(chat_id, "تعذر الوصول إلى Render الآن. بقي المفتاح المحفوظ كما هو؛ أعد المحاولة باستخدام /start.")
        else:
            send(chat_id, "تعذر الوصول إلى Render الآن. أعد المحاولة باستخدام /start.")
        return
    if status != 200 or not isinstance(payload, list):
        key = ""
        if from_saved:
            try:
                forget_saved_render_key()
            except SavedKeyError:
                send(chat_id, "لم يعد Render يقبل المفتاح المحفوظ، وتعذر حذفه من التخزين. استخدم /forget ثم أرسل /start لإدخال مفتاح جديد.")
                return
            send(chat_id, "لم يعد Render يقبل المفتاح المحفوظ؛ حُذف من التخزين. أرسل /start ثم أدخل مفتاحًا جديدًا.")
            return
        note = ""
        if not removed:
            note = " لم أتمكن من حذف الرسالة من تيليجرام؛ احذفها يدويًا من المحادثة الآن."
        send(chat_id, "مفتاح Render مرفوض أو لا يملك صلاحية قراءة مساحات العمل." + note + " أرسل /start لإعادة المحاولة.")
        return
    owners = []
    for row in payload:
        owner = row.get("owner") if isinstance(row, dict) else None
        if isinstance(owner, dict) and owner.get("id"):
            owners.append({"id": owner["id"], "name": str(owner.get("name") or "مساحة Render")})
    if not owners:
        key = ""
        if from_saved:
            try:
                forget_saved_render_key()
            except SavedKeyError:
                send(chat_id, "المفتاح المحفوظ لا يملك مساحة عمل متاحة، وتعذر حذفه من التخزين. استخدم /forget ثم أرسل /start.")
                return
            send(chat_id, "المفتاح المحفوظ لا يملك مساحة عمل متاحة؛ حُذف من التخزين. أرسل /start لإدخال مفتاح صالح.")
            return
        send(chat_id, "المفتاح مقبول، لكن Render لم يُرجع مساحة عمل متاحة له؛ لا يمكن إنشاء خدمة بهذه الصلاحيات.")
        return

    if persist:
        try:
            save_render_key(key)
        except SavedKeyError:
            key = ""
            send(chat_id, "تم التحقق من المفتاح، لكن تعذر حفظه مشفرًا على هذا الجهاز؛ لم أبدأ استخدامه. تحقق من مساحة التخزين وصلاحيات المجلد ثم أعد المحاولة عبر /start.")
            return

    sessions[uid] = {
        "token": key,
        "owners": owners,
        "stage": "ready" if len(owners) == 1 else "choose_workspace",
        "recovery_pending": True,
        "recovery_name": RECOVERY_SERVICE_NAME,
    }
    key = ""  # session retains the only process-memory copy after validation
    if len(owners) == 1:
        sessions[uid]["owner"] = owners[0]
        ready_message(chat_id)
    else:
        keyboard = [[button(o["name"][:55], f"ws:{i}")] for i, o in enumerate(owners[:20])]
        keyboard.append([button("حذف المفتاح المحفوظ", "forget")])
        send(chat_id, "تم قبول مفتاح Render وحُفظ مشفرًا. اختر مساحة العمل التي ستُضاف إليها الخدمة (ستُستخدم Free فقط):", keyboard)


def handle_render_key(chat_id: int, message: dict[str, Any], text: str) -> None:
    key = text.strip()
    # Remove the user's message before making any API request, when Telegram permits it.
    removed = delete_message(chat_id, message.get("message_id", 0))
    activate_render_key(chat_id, key, persist=True, from_saved=False, removed=removed)


def start_new_project(chat_id: int, uid: int) -> None:
    state = sessions.get(uid)
    if not state or not state.get("token"):
        send(chat_id, "ابدأ أولًا بـ /start ثم أدخل مفتاح Render في الرسالة الخاصة.")
        return
    if state.get("recovery_pending"):
        send(chat_id, "تحقق أولًا من طلب الخدمة السابق لتجنب إنشاء نسخة مكررة.",
             [[button("التحقق من الخدمة الموجودة", "recover")]])
        return
    state["stage"] = "await_repo"
    state.pop("repo", None)
    state.pop("config", None)
    state.pop("branch", None)
    send(chat_id, "أرسل رابط مستودع GitHub، مثل https://github.com/owner/repo . لن أُنشئ خدمة قبل هذا الرابط وموافقتك النهائية على Free.")


def report_existing_service_status(chat_id: int, uid: int) -> None:
    state = sessions.get(uid)
    found = state.get("recovered_service") if state else None
    if not state or not state.get("token") or not isinstance(found, dict) or not found.get("id"):
        send(chat_id, "لم تُحدد خدمة لاستئناف فحصها. استخدم زر التحقق من الخدمة الموجودة.")
        return
    service_id = str(found["id"])
    try:
        sstatus, service = render_request(
            state["token"], "GET", f"/services/{urllib.parse.quote(service_id, safe='')}", timeout=20)
        dstatus, deploy_rows = render_request(
            state["token"], "GET",
            f"/services/{urllib.parse.quote(service_id, safe='')}/deploys?limit=1", timeout=20)
    except NetworkFailure:
        send(chat_id, "تعذر الاتصال بـ Render أثناء فحص الخدمة الموجودة. لم يُرسل أي طلب إنشاء.",
             [[button("تحديث الحالة", "refresh")]])
        return
    if sstatus != 200 or not isinstance(service, dict):
        send(chat_id, f"عُثر على الخدمة {found.get('name', RECOVERY_SERVICE_NAME)}، لكن تعذر قراءة تفاصيلها الآن (HTTP {sstatus}). لم يُرسل أي طلب إنشاء.",
             [[button("تحديث الحالة", "refresh")]])
        return
    details = service.get("serviceDetails") if isinstance(service.get("serviceDetails"), dict) else {}
    name = str(service.get("name") or found.get("name") or RECOVERY_SERVICE_NAME)
    url = str(details.get("url") or service.get("url") or f"https://{name}.onrender.com")
    dashboard = str(service.get("dashboardUrl") or found.get("dashboardUrl") or "")
    deploy = None
    if dstatus == 200 and isinstance(deploy_rows, list) and deploy_rows:
        row = deploy_rows[0]
        deploy = row.get("deploy") if isinstance(row, dict) else None
    current = str((deploy or {}).get("status") or "حالة النشر غير متاحة حاليًا")
    extra = f"\nالرابط: {url}" if current == "live" else ""
    dashboard_line = f"\nلوحة الخدمة: {dashboard}" if dashboard else ""
    send(chat_id,
         f"تم العثور على الخدمة الموجودة {name}.\nحالة آخر نشر: {current}{extra}{dashboard_line}\n"
         "هذا الفحص للقراءة فقط؛ لم أُنشئ خدمة أخرى ولم أغيّر الخطة.",
         [[button("تحديث الحالة", "refresh")], [button("إنهاء الجلسة", "cancel")]])


def recover_existing_service(chat_id: int, uid: int) -> None:
    state = sessions.get(uid)
    if not state or not state.get("token"):
        send(chat_id, "انتهت جلسة Render. استخدم /start وأدخل مفتاح Render مجددًا للبحث عن الخدمة الموجودة.")
        return
    if state.get("recovered_service"):
        report_existing_service_status(chat_id, uid)
        return
    owners = state.get("owners")
    if not isinstance(owners, list) or not owners:
        send(chat_id, "لا توجد مساحة عمل صالحة لفحصها. استخدم /start وأدخل مفتاح Render مجددًا.")
        return
    name = str(state.get("recovery_name") or RECOVERY_SERVICE_NAME)
    state["stage"] = "recovering"
    send(chat_id, f"أبحث عن الخدمة الموجودة {name} في مساحات Render المتاحة. هذا استعلام قراءة فقط؛ لن أُنشئ خدمة.")
    matches: list[dict[str, Any]] = []
    for owner in owners:
        owner_id = str(owner.get("id") or "") if isinstance(owner, dict) else ""
        if not owner_id:
            state["stage"] = "ready"
            send(chat_id, "تعذر تحديد مساحة عمل لفحصها؛ لم أُنشئ خدمة. أعد المحاولة بعد التحقق من مفتاح Render.",
                 [[button("إعادة التحقق", "recover")]])
            return
        path = "/services?ownerId=" + urllib.parse.quote(owner_id, safe="") + "&limit=100"
        try:
            status, payload = render_request(state["token"], "GET", path, timeout=25)
        except NetworkFailure:
            state["stage"] = "ready"
            send(chat_id, "انقطع الاتصال أثناء فحص مساحات Render؛ لا يمكن تأكيد وجود الخدمة بعد. لم أُنشئ أي خدمة.",
                 [[button("إعادة التحقق", "recover")]])
            return
        found = matching_services(payload, name) if status == 200 else None
        if found is None:
            state["stage"] = "ready"
            send(chat_id, f"تعذر قراءة قائمة الخدمات في مساحة {owner.get('name', 'Render')} (HTTP {status}). لم أُنشئ أي خدمة؛ أعد التحقق لاحقًا.",
                 [[button("إعادة التحقق", "recover")]])
            return
        matches.extend(found)
    if not matches:
        state["stage"] = "ready"
        send(chat_id,
             f"لم يظهر تطابق للاسم الدقيق {name} في مساحات العمل التي فُحصت. لم أُنشئ خدمة ولم أكرر الطلب. "
             "تحقق من مساحة Render التي استُخدمت أو أعد الفحص بعد قليل.",
             [[button("إعادة التحقق", "recover")], [button("إنهاء الجلسة", "cancel")]])
        return
    if len(matches) > 1:
        ids = ", ".join(str(service.get("id")) for service in matches[:5])
        state["stage"] = "ready"
        send(chat_id, f"وجدت أكثر من خدمة بالاسم {name}؛ أوقفت الاختيار لتجنب الخطأ. معرّفات الخدمات: {ids}. راجع لوحة Render قبل المتابعة.",
             [[button("إعادة التحقق", "recover")], [button("إنهاء الجلسة", "cancel")]])
        return
    state["recovered_service"] = matches[0]
    state["recovery_pending"] = False
    state["stage"] = "ready"
    report_existing_service_status(chat_id, uid)


def ask_config(chat_id: int, state: dict[str, Any], is_private_unknown: bool) -> None:
    state["stage"] = "await_config"
    lead = "لم أستطع قراءة محتويات المستودع عبر GitHub API؛ قد يكون خاصًا أو غير متاح للعامة. " if is_private_unknown else "لم أستطع استنتاج إعدادات التشغيل تلقائيًا من ملفات الجذر. "
    send(chat_id, lead + "أرسل ثلاثة أسطر بالترتيب: runtime، أمر البناء، أمر التشغيل. "
         "مثال:\nnode\nnpm install\nnpm start\n\nلـ Docker أرسل: docker | |")


def prepare_repo(chat_id: int, uid: int, text: str) -> None:
    state = sessions.get(uid)
    if not state or not state.get("token"):
        send(chat_id, "ابدأ بـ /start أولًا.")
        return
    parsed = parse_repo_url(text)
    if not parsed:
        send(chat_id, "أرسل رابط GitHub صالحًا بالشكل https://github.com/owner/repo (يمكن إضافة /tree/branch).")
        return
    owner, repo, repo_url, url_branch = parsed
    send(chat_id, "أفحص بنية المستودع لتجهيز أوامر البناء والتشغيل…")
    try:
        config, default_branch, public_metadata = infer_config(owner, repo, url_branch)
    except NetworkFailure:
        config, default_branch, public_metadata = None, None, False
    state["repo"] = repo_url
    state["branch"] = url_branch or default_branch
    if config is None:
        ask_config(chat_id, state, not public_metadata)
        return
    state["config"] = config
    state["stage"] = "await_confirm"
    show_confirmation(chat_id, state)


def show_confirmation(chat_id: int, state: dict[str, Any]) -> None:
    config = state["config"]
    branch = state.get("branch") or "الفرع الافتراضي"
    runtime_label = "Docker" if config["runtime"] == "docker" else config["runtime"]
    text = (
        "راجع إعداد النشر قبل التنفيذ:\n"
        f"المستودع: {state['repo']}\n"
        f"الفرع: {branch}\n"
        f"بيئة التشغيل: {runtime_label}\n"
        f"المنطقة: Frankfurt\n"
        "الخطة: Free فقط\n\n"
        "قد تُحتسب رسوم تجاوز حصة نقل البيانات أو البناء إذا كانت وسيلة دفع مضافة لمساحة Render. "
        "لن أختار خطة مدفوعة أو أوافق على ترقية. اضغط متابعة لإنشاء الخدمة الآن."
    )
    send(chat_id, text, [[button("متابعة على Free", "confirm")], [button("إلغاء", "cancel_project")]])


def run_deploy(chat_id: int, uid: int) -> None:
    state = sessions.get(uid)
    if not state or not state.get("token") or not state.get("repo") or not state.get("config"):
        send(chat_id, "انتهت خطوة الإعداد. ابدأ من جديد عبر /start.")
        return
    token = state["token"]
    name = "cue-deploy-" + secrets.token_hex(4)
    config = state["config"]
    details: dict[str, Any] = {
        "runtime": config["runtime"],
        "region": REGION,
        "plan": "free",
    }
    if config["runtime"] == "docker":
        details["envSpecificDetails"] = {"dockerfilePath": "./Dockerfile"}
    else:
        details["envSpecificDetails"] = {
            "buildCommand": config["build"],
            "startCommand": config["start"],
        }
    body: dict[str, Any] = {
        "type": "web_service",
        "name": name,
        "ownerId": state["owner"]["id"],
        "repo": state["repo"],
        "autoDeployTrigger": "commit",
        "serviceDetails": details,
    }
    if state.get("branch"):
        body["branch"] = state["branch"]

    state["stage"] = "creating"
    state["recovery_pending"] = True
    state["recovery_name"] = name
    send(chat_id, f"أرسلت طلب إنشاء {name} إلى Render بخطة Free فقط. أتابع النشر الآن…")
    try:
        status, payload = render_request(token, "POST", "/services", body=body, timeout=35)
    except NetworkFailure:
        state["stage"] = "ready"
        send(chat_id, "انقطع الاتصال قبل استلام رد Render على طلب الإنشاء. قد يكون الطلب وصل؛ افحص الخدمة الموجودة قبل أي محاولة أخرى.",
             [[button("التحقق من الخدمة الموجودة", "recover")]])
        return
    created_service, deploy_id = extract_service_and_deploy(payload)
    if status != 201 or not created_service:
        state["stage"] = "ready"
        note = render_message(payload, token)
        if status == 402:
            send(chat_id, "Render طلب وسيلة دفع لإنشاء الخدمة. أوقفت العملية؛ لم أطلب خطة مدفوعة ولم أجرِ أي دفع.",
                 [[button("التحقق من الخدمة الموجودة", "recover")]])
        elif status == 401 or status == 403:
            send(chat_id, "رفض Render إنشاء الخدمة بسبب صلاحية المفتاح أو صلاحية إنشاء الخدمات. لم أجرِ أي دفع. " + (note or "تحقق من صلاحيات المفتاح."),
                 [[button("التحقق من الخدمة الموجودة", "recover")]])
        elif status in (404, 400):
            send(chat_id, "لم يقبل Render المستودع أو إعداداته (قد لا يملك Render وصولًا إليه، خصوصًا إن كان خاصًا). لم أطلب خطة مدفوعة. " + (note or "تحقق من رابط المستودع وإعدادات التشغيل."),
                 [[button("التحقق من الخدمة الموجودة", "recover")]])
        else:
            send(chat_id, f"تعذر تأكيد إنشاء الخدمة (HTTP {status}). لن أعيد الطلب تلقائيًا؛ افحص الخدمة الموجودة أولًا. " + (note or ""),
                 [[button("التحقق من الخدمة الموجودة", "recover")]])
        return

    service_id = str(created_service["id"])
    state["recovered_service"] = created_service
    state["recovery_pending"] = False
    if deploy_id:
        state["initial_deploy_id"] = deploy_id
    dash_url = str(created_service.get("dashboardUrl") or "")
    service_details = created_service.get("serviceDetails") if isinstance(created_service.get("serviceDetails"), dict) else {}
    predicted_url = str(service_details.get("url") or created_service.get("url") or f"https://{name}.onrender.com")
    state["stage"] = "deploying"
    last_status = ""
    start = time.time()
    deadline = start + 20 * 60
    while time.time() < deadline:
        try:
            dstatus, deploy_rows = render_request(token, "GET", f"/services/{urllib.parse.quote(service_id, safe='')}/deploys?limit=1", timeout=20)
        except NetworkFailure:
            time.sleep(12)
            continue
        deploy = None
        if dstatus == 200 and isinstance(deploy_rows, list) and deploy_rows:
            row = deploy_rows[0]
            deploy = row.get("deploy") if isinstance(row, dict) else None
        current = str((deploy or {}).get("status") or "")
        if current and current != last_status:
            last_status = current
        if current == "live":
            try:
                sstatus, service = render_request(token, "GET", f"/services/{urllib.parse.quote(service_id, safe='')}", timeout=20)
                if sstatus == 200 and isinstance(service, dict):
                    predicted_url = str((service.get("serviceDetails") or {}).get("url") or predicted_url)
                    dash_url = str(service.get("dashboardUrl") or dash_url)
            except NetworkFailure:
                pass
            state["stage"] = "ready"
            send(chat_id, f"تم النشر بنجاح على Render Free.\nالرابط: {predicted_url}\nاسم الخدمة: {name}\n" + (f"لوحة الخدمة: {dash_url}\n" if dash_url else "") + "\nاضغط «مشروع جديد» لإنشاء خدمة أخرى.", [[button("مشروع جديد", "new")], [button("إلغاء الجلسة", "cancel")]])
            return
        if current and ("failed" in current or "canceled" in current or current in {"deactivated", "build_canceled"}):
            state["stage"] = "ready"
            send(chat_id, f"أنشأ Render الخدمة لكن فشل النشر. الحالة: {current}\nلوحة الخدمة: {dash_url or 'افتح لوحة Render للتحقق'}\nلم أحاول الترقية أو الدفع.", [[button("مشروع جديد", "new")], [button("إلغاء الجلسة", "cancel")]])
            return
        elapsed = int(time.time() - start)
        if elapsed and elapsed % 60 < 15:
            send(chat_id, f"ما زال Render ينشر الخدمة… الحالة الحالية: {current or 'قيد بدء النشر'}")
        time.sleep(12)

    state["stage"] = "ready"
    send(chat_id, f"انتهت مهلة المتابعة بعد 20 دقيقة؛ الخدمة أُنشئت بخطة Free لكن لم تصل حالة نهائية للنشر.\nالرابط المتوقع: {predicted_url}\nلوحة الخدمة: {dash_url or 'افتح لوحة Render للتحقق'}\nلم أحاول الترقية أو الدفع.", [[button("مشروع جديد", "new")], [button("إلغاء الجلسة", "cancel")]])


def handle_callback(query: dict[str, Any]) -> None:
    user = query.get("from", {})
    uid = user.get("id")
    message = query.get("message", {})
    chat = message.get("chat", {})
    chat_id = chat.get("id")
    if uid != ALLOWED_USER_ID or chat.get("type") != "private" or chat_id != ALLOWED_USER_ID:
        return
    data = str(query.get("data", ""))
    try:
        tg("answerCallbackQuery", {"callback_query_id": query.get("id", "")})
    except Exception:
        pass
    state = sessions.get(uid)
    if data == "cancel":
        clean_session(uid)
        send(chat_id, "انتهت الجلسة؛ بقي مفتاح Render محفوظًا ومشفّرًا. أرسل /start للمتابعة أو /forget لحذفه نهائيًا.",
             [[button("حذف المفتاح المحفوظ", "forget")]])
        return
    if data == "forget":
        clean_session(uid)
        try:
            forget_saved_render_key()
        except SavedKeyError:
            send(chat_id, "تعذر حذف ملف المفتاح من هذا الجهاز. أعد المحاولة عبر /forget.")
            return
        send(chat_id, "حُذف مفتاح Render المحفوظ من التخزين وذاكرة الجلسة. أرسل /start عند الحاجة إلى مفتاح جديد.")
        return
    if data == "cancel_project":
        if state:
            state.pop("repo", None)
            state.pop("branch", None)
            state.pop("config", None)
            state["stage"] = "ready"
        send(chat_id, "تم الإلغاء؛ لم أُنشئ خدمة. يمكنك البدء مجددًا عند الحاجة.", [[button("مشروع جديد", "new")]])
        return
    if data.startswith("ws:") and state and state.get("stage") == "choose_workspace":
        try:
            idx = int(data.split(":", 1)[1])
            owner = state["owners"][idx]
        except Exception:
            send(chat_id, "اختيار مساحة العمل غير صالح.")
            return
        state["owner"] = owner
        state["stage"] = "ready"
        ready_message(chat_id)
        return
    if data == "recover":
        recover_existing_service(chat_id, uid)
        return
    if data == "refresh":
        report_existing_service_status(chat_id, uid)
        return
    if data == "new":
        start_new_project(chat_id, uid)
        return
    if data == "confirm" and state and state.get("stage") == "await_confirm":
        run_deploy(chat_id, uid)
        return
    send(chat_id, "انتهت صلاحية هذا الاختيار. استخدم /start أو اضغط «مشروع جديد».")


def handle_message(message: dict[str, Any]) -> None:
    user = message.get("from", {})
    uid = user.get("id")
    chat = message.get("chat", {})
    chat_id = chat.get("id")
    if uid != ALLOWED_USER_ID or chat.get("type") != "private" or chat_id != ALLOWED_USER_ID:
        return
    text = str(message.get("text", ""))
    if text.startswith("/start"):
        clean_session(uid)
        try:
            saved_key = load_saved_render_key()
        except SavedKeyError:
            sessions[uid] = {"stage": "await_key"}
            send(chat_id, "تعذرت قراءة نسخة المفتاح المحفوظة. استخدم /forget لحذفها، ثم أرسل /start لإدخال المفتاح من جديد.",
                 [[button("حذف المفتاح المحفوظ", "forget")]])
            return
        if saved_key:
            send(chat_id, "وجدت مفتاح Render محفوظًا ومشفّرًا؛ أتحقق من صلاحيته الآن…")
            activate_render_key(chat_id, saved_key, persist=False, from_saved=True)
            saved_key = ""
            return
        sessions[uid] = {"stage": "await_key"}
        send(chat_id, "أرسل مفتاح Render API في رسالة خاصة. سأتحقق منه ثم أحذف رسالة المفتاح من المحادثة متى سمحت تيليجرام، وبعد التحقق سأحفظه مشفّرًا على هذا الجهاز. استخدم /cancel لإنهاء الجلسة مع إبقاء المفتاح، أو /forget لحذفه نهائيًا." + public_site_line())
        return
    if text.startswith("/cancel"):
        clean_session(uid)
        send(chat_id, "انتهت الجلسة؛ بقي مفتاح Render محفوظًا ومشفّرًا. أرسل /start للمتابعة أو /forget لحذفه نهائيًا.",
             [[button("حذف المفتاح المحفوظ", "forget")]])
        return
    if text.startswith("/forget"):
        clean_session(uid)
        try:
            forget_saved_render_key()
        except SavedKeyError:
            send(chat_id, "تعذر حذف ملف المفتاح من هذا الجهاز. أعد المحاولة عبر /forget.")
            return
        send(chat_id, "حُذف مفتاح Render المحفوظ من التخزين وذاكرة الجلسة. أرسل /start عند الحاجة إلى مفتاح جديد.")
        return
    state = sessions.get(uid)
    if not state:
        send(chat_id, "استخدم /start للبدء.")
        return
    stage = state.get("stage")
    if stage == "await_key":
        handle_render_key(chat_id, message, text)
    elif stage == "await_repo":
        prepare_repo(chat_id, uid, text)
    elif stage == "await_config":
        config = parse_custom_config(text)
        if not config:
            send(chat_id, "لم أتعرف على الإعدادات. أرسل runtime ثم أمر البناء ثم أمر التشغيل في ثلاثة أسطر، أو: docker | |")
            return
        state["config"] = config
        state["stage"] = "await_confirm"
        show_confirmation(chat_id, state)
    elif stage in ("ready", "choose_workspace", "await_confirm", "creating", "deploying", "recovering"):
        send(chat_id, "استخدم الأزرار الظاهرة أو /cancel. لم تُنفذ أي خدمة جديدة من هذه الرسالة.")


from factory_runtime import FactoryController

FACTORY_SERVICE_ID = (os.environ.get("FACTORY_SERVICE_ID") or os.environ.get("RENDER_SERVICE_ID")
                      or "srv-dcghd549v7es739i7ji0")
factory_controller = FactoryController(
    bot_token=BOT_TOKEN,
    admin_id=ALLOWED_USER_ID,
    state_dir=STATE_DIR,
    telegram=tg,
    send_message=send,
    send_document=send_document,
    delete_message=delete_message,
    http_request=request_json,
    render_request=render_request,
    service_id=FACTORY_SERVICE_ID,
    saved_render_key=load_saved_render_key,
)


def handle_callback(query: dict[str, Any]) -> None:
    factory_controller.handle_callback(query)


def handle_message(message: dict[str, Any]) -> None:
    factory_controller.handle_message(message)


def main() -> None:
    global BOT_READY
    if not BOT_TOKEN:
        print("Startup error: TELEGRAM_BOT_TOKEN environment variable is required.", flush=True)
        raise SystemExit(2)
    try:
        me = tg("getMe")
    except Exception:
        print("Startup error: Telegram bot authentication/network failed.", flush=True)
        raise SystemExit(3)
    username = str(me.get("username") or "") if isinstance(me, dict) else ""
    if not username:
        print("Startup error: Telegram did not return a bot username.", flush=True)
        raise SystemExit(4)
    BOT_READY = True
    offset: int | None = None
    print(f"Bot ready: @{username} (admin ID {ALLOWED_USER_ID}; private factory flow enabled).", flush=True)
    while True:
        params: dict[str, Any] = {"timeout": 25, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            params["offset"] = offset
        try:
            updates = tg("getUpdates", params) or []
        except Exception:
            time.sleep(4)
            continue
        for update in updates:
            try:
                offset = int(update.get("update_id", 0)) + 1
                if isinstance(update.get("message"), dict):
                    handle_message(update["message"])
                elif isinstance(update.get("callback_query"), dict):
                    handle_callback(update["callback_query"])
            except Exception:
                # Never log update contents, user messages, API keys, tokens, or exceptions.
                try:
                    chat = (update.get("message") or update.get("callback_query", {}).get("message") or {}).get("chat", {})
                    chat_id = chat.get("id")
                    if chat_id and chat.get("type") == "private":
                        send(int(chat_id), "حدث خطأ غير متوقع أثناء معالجة الطلب. لم أسجل محتوى الرسالة أو أي سر.")
                except Exception:
                    pass


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Bot stopped.", flush=True)
