import base64
import copy
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from factory_runtime import FactoryController

ADMIN_ID = 5653088167
CHILD_ID = 901234567
OTHER_CHILD_ID = 7766554433
BOT_TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
RENDER_KEY = "rnd_test_secret_key_value"
GITHUB_KEY = "ghp_test_secret_key_value"
CHILD_TOKEN = "987654:zyxwvutsrqponmlkjihgfedcbaZYXWVUT"


class FactoryRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.previous_config_record = os.environ.pop("FACTORY_CONFIG_RECORD", None)
        self.previous_apk_env = {
            name: os.environ.get(name) for name in (
                "APK_SIGNING_KEYSTORE_B64", "APK_SIGNING_KEYSTORE_PATH",
                "APK_SIGNING_KEYSTORE_PASSWORD", "APK_SIGNING_KEY_PASSWORD",
                "APK_SIGNING_KEY_ALIAS", "APK_SIGNING_MIN_SDK_VERSION",
            )
        }
        os.environ["APK_SIGNING_KEYSTORE_B64"] = "ZmFrZS10ZXN0LWtleQ=="
        os.environ.pop("APK_SIGNING_KEYSTORE_PATH", None)
        os.environ["APK_SIGNING_KEYSTORE_PASSWORD"] = "test-only-password"
        os.environ.pop("APK_SIGNING_KEY_PASSWORD", None)
        os.environ.pop("APK_SIGNING_KEY_ALIAS", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.sent: list[tuple[int, str, Any]] = []
        self.documents_sent: list[tuple[int, str, bytes, str]] = []
        self.telegram_calls: list[tuple[str, dict[str, Any] | None]] = []
        self.github_calls: list[tuple[str, str, Any]] = []
        self.render_calls: list[tuple[str, str, Any]] = []
        self.render_status = 200
        self.render_create_status = 201
        self.render_create_response: Any = None
        self.deploy_status = "live"
        self.deploy_logs = [{"message": "build completed"}]
        self.github_user_status = 200
        self.github_create_status = 201
        self.fail_upload_status: int | None = None
        self.fail_readme_removal = False
        self.apk_template = self.make_apk_template(include_signatures=True)
        self.factory_services: list[dict[str, Any]] = [
            {"cursor": "factory-cursor", "service": {"id": "srv-factory", "name": f"vidlynx-{CHILD_ID}-{'a' * 32}"}},
            {"cursor": "other-cursor", "service": {"id": "srv-other", "name": "unrelated-service"}},
        ]
        self.service_pages: dict[str, list[dict[str, Any]]] | None = None
        self.deleted_service_ids: list[str] = []
        self.controller = FactoryController(
            bot_token=BOT_TOKEN,
            admin_id=ADMIN_ID,
            state_dir=Path(self.tmp.name),
            telegram=self.fake_telegram,
            send_message=lambda chat, text, keyboard=None: self.sent.append((chat, text, keyboard)),
            send_document=self.fake_send_document,
            delete_message=lambda chat, mid: True,
            http_request=self.unused_http,
            service_id="srv-factory",
        )
        self.controller.render_request = self.fake_render  # type: ignore[method-assign]
        self.controller._github_request = self.fake_github  # type: ignore[method-assign]
        self.controller._download_document = self.fake_download  # type: ignore[method-assign]
        self.controller._sign_apk = lambda data: data  # type: ignore[method-assign]
        self.server_js = (
            "const data = require('./data.json');\n"
            "const token = process.env.TELEGRAM_BOT_TOKEN;\n"
            "const configToken = data.token;\n"
            "const owner = data.id;\n"
            "const host = data.host;\n"
        )
        self.data_json = json.dumps({
            "token": "${TELEGRAM_BOT_TOKEN}", "id": "OWNER_ID", "host": "RENDER_SERVICE_URL"
        }, ensure_ascii=False)
        self.package_json = json.dumps({"name": "child-bot", "version": "1.0.0", "scripts": {"start": "node server.js"}})

    def tearDown(self) -> None:
        self.tmp.cleanup()
        os.environ.pop("FACTORY_CONFIG_RECORD", None)
        if self.previous_config_record is not None:
            os.environ["FACTORY_CONFIG_RECORD"] = self.previous_config_record
        for name, value in self.previous_apk_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    @staticmethod
    def make_apk_template(*, host: str = "urlwahm", include_signatures: bool = False) -> bytes:
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("AndroidManifest.xml", b"synthetic-manifest")
            archive.writestr("classes.dex", b"dex\nsynthetic")
            archive.writestr("assets/connection.json", json.dumps({"host": host, "theme": "test"}))
            if include_signatures:
                archive.writestr("META-INF/MANIFEST.MF", b"old-signature-manifest")
                archive.writestr("META-INF/OLD.SF", b"old-signature")
                archive.writestr("META-INF/OLD.RSA", b"old-certificate")
        return data.getvalue()

    def fake_telegram(self, method: str, data: dict[str, Any] | None = None) -> Any:
        self.telegram_calls.append((method, data))
        if method == "getFile":
            return {"file_path": "documents/fake.txt"}
        return True

    def unused_http(self, *args: Any, **kwargs: Any) -> tuple[int, Any]:
        raise AssertionError("unmocked HTTP request")

    def fake_download(self, file_id: str, max_bytes: int | None = None) -> bytes:
        if file_id == "apk-template":
            self.assertEqual(max_bytes, 20_000_000)
            return self.apk_template
        self.assertIsNone(max_bytes)
        if file_id == "server":
            return self.server_js.encode()
        if file_id == "data":
            return self.data_json.encode()
        if file_id == "package":
            return self.package_json.encode()
        raise AssertionError("unexpected file id")

    def fake_send_document(self, chat_id: int, filename: str, content: bytes, caption: str) -> None:
        self.documents_sent.append((chat_id, filename, content, caption))

    def fake_render(self, key: str, method: str, path: str, body: Any = None,
                    timeout: int = 25) -> tuple[int, Any]:
        self.render_calls.append((method, path, copy.deepcopy(body)))
        if method == "GET" and path == "/owners?limit=100":
            if self.render_status != 200:
                return self.render_status, {"message": "invalid Render API key"}
            return 200, [{"owner": {"id": "tea-test", "name": "test workspace"}}]
        if method == "GET" and path.startswith("/services?"):
            query = parse_qs(urlsplit(path).query)
            cursor = query.get("cursor", [""])[0]
            if self.service_pages is not None:
                return 200, copy.deepcopy(self.service_pages.get(cursor, []))
            return 200, [
                copy.deepcopy(row) for row in self.factory_services
                if str((row.get("service") or {}).get("id") or "") not in self.deleted_service_ids
            ]
        if method == "DELETE" and path.startswith("/services/"):
            service_id = path.rsplit("/", 1)[-1]
            self.deleted_service_ids.append(service_id)
            return 204, {}
        if method == "PUT" and path.endswith("/env-vars/FACTORY_CONFIG_RECORD"):
            return 200, {"ok": True}
        if method == "POST" and path == "/services":
            response = self.render_create_response or {
                "service": {"id": "srv-test", "name": body["name"],
                            "dashboardUrl": "https://dashboard.render.com/web/srv-test",
                            "serviceDetails": {"url": f"https://{body['name']}.onrender.com"}},
                "deploy": {"id": "dep-test"},
            }
            return self.render_create_status, response
        if method == "GET" and path.endswith("/deploys?limit=1"):
            return 200, [{"deploy": {"id": "dep-test", "status": self.deploy_status}}]
        if method == "GET" and path.startswith("/logs?"):
            return 200, {"logs": self.deploy_logs}
        return 200, {}

    def fake_github(self, key: str, method: str, path: str, body: Any = None,
                    timeout: int = 25) -> tuple[int, Any]:
        self.github_calls.append((method, path, copy.deepcopy(body)))
        if method == "GET" and path == "/user":
            if self.github_user_status != 200:
                return self.github_user_status, {"message": "Bad credentials"}
            return 200, {"login": "test-owner"}
        if method == "POST" and path == "/user/repos":
            if self.github_create_status != 201:
                return self.github_create_status, {"message": "Resource not accessible by integration"}
            return 201, {"name": body["name"], "owner": {"login": "test-owner"},
                         "html_url": f"https://github.com/test-owner/{body['name']}",
                         "default_branch": "main"}
        if method == "GET" and "/contents/README.md?ref=" in path:
            return 200, {"sha": "default-readme-sha"}
        if method == "DELETE" and path.endswith("/contents/README.md"):
            if self.fail_readme_removal:
                return 403, {"message": "Contents write permission required"}
            return 200, {"commit": {"sha": "removed-readme"}}
        if method == "PUT" and "/contents/" in path:
            if self.fail_upload_status:
                return self.fail_upload_status, {"message": "Contents write permission required"}
            return 201, {"content": {"name": path.rsplit("/", 1)[1]}}
        return 404, {"message": "Not found"}

    @staticmethod
    def message(uid: int, text: str = "", *, document: dict[str, Any] | None = None,
                message_id: int = 1) -> dict[str, Any]:
        value: dict[str, Any] = {
            "from": {"id": uid},
            "chat": {"id": uid, "type": "private"},
            "message_id": message_id,
        }
        if text:
            value["text"] = text
        if document:
            value["document"] = document
        return value

    def callback(self, uid: int, data: str) -> None:
        self.controller.handle_callback({
            "id": "cb-test", "from": {"id": uid},
            "message": {"chat": {"id": uid, "type": "private"}}, "data": data,
        })

    def upload_template(self) -> None:
        self.callback(ADMIN_ID, "admin_template")
        for name, file_id, content in (
            ("server.js", "server", self.server_js),
            ("data.json", "data", self.data_json),
            ("package.json", "package", self.package_json),
        ):
            self.controller.handle_message(self.message(ADMIN_ID, document={
                "file_name": name, "file_id": file_id, "file_size": len(content)
            }))
        self.upload_apk_template()

    def upload_apk_template(self) -> None:
        self.callback(ADMIN_ID, "admin_apk_template")
        self.controller.handle_message(self.message(ADMIN_ID, document={
            "file_name": "application-template.apk", "file_id": "apk-template",
            "file_size": len(self.apk_template),
        }))

    def connect_render(self) -> None:
        self.callback(ADMIN_ID, "admin_render")
        self.controller.handle_message(self.message(ADMIN_ID, RENDER_KEY, message_id=11))

    def connect_github(self) -> None:
        self.callback(ADMIN_ID, "admin_github")
        self.controller.handle_message(self.message(ADMIN_ID, GITHUB_KEY, message_id=12))

    def install_config(self) -> None:
        ok, _ = self.controller._persist_settings({
            "version": 1,
            "server_js": self.server_js,
            "data_json": json.dumps(json.loads(self.data_json), ensure_ascii=False, indent=2) + "\n",
            "package_json": json.dumps(json.loads(self.package_json), ensure_ascii=False, indent=2) + "\n",
            "apk_template_file_id": "apk-template",
            "apk_template_sha256": hashlib.sha256(self.apk_template).hexdigest(),
            "render_key": RENDER_KEY,
            "render_owner_id": "tea-test",
            "github_token": GITHUB_KEY,
            "github_login": "test-owner",
        })
        self.assertTrue(ok)

    def test_admin_menu_has_template_and_connection_buttons(self) -> None:
        self.controller.handle_message(self.message(ADMIN_ID, "/admin"))
        keyboard = self.sent[-1][2]
        labels = {button["text"] for row in keyboard for button in row}
        self.assertEqual(labels, {
            "رفع قالب", "رفع قالب APK", "ربط Render", "ربط GitHub", "حالة الإعداد", "🗑 حذف خدمات المصنع (—)"
        })
        self.assertIn("VIDLYNX • FACTORY", self.sent[-1][1])
        self.assertIn("قالب APK", self.sent[-1][1])

    def test_admin_dashboard_shows_factory_service_count(self) -> None:
        self.install_config()
        self.controller.handle_message(self.message(ADMIN_ID, "/admin"))
        keyboard = self.sent[-1][2]
        labels = {button["text"] for row in keyboard for button in row}
        self.assertIn("🗑 حذف خدمات المصنع (1)", labels)
        self.assertIn("│ خدمات المصنع   1", self.sent[-1][1])

    def test_admin_button_edits_existing_message_instead_of_sending_another(self) -> None:
        self.controller.handle_message(self.message(ADMIN_ID, "/admin"))
        sent_before = len(self.sent)
        self.controller.handle_callback({
            "id": "cb-status",
            "from": {"id": ADMIN_ID},
            "message": {"message_id": 99, "chat": {"id": ADMIN_ID, "type": "private"}},
            "data": "admin_status",
        })
        self.assertEqual(len(self.sent), sent_before)
        edited = [call for call in self.telegram_calls if call[0] == "editMessageText"]
        self.assertEqual(len(edited), 1)
        self.assertEqual(edited[0][1]["message_id"], 99)

    def test_template_upload_uses_environment_variables_without_replacement_prompt(self) -> None:
        self.connect_render()
        self.connect_github()
        self.upload_template()
        saved = self.controller.load_settings()
        self.assertTrue(self.controller._settings_complete(saved or {}))
        self.assertIn("process.env.TELEGRAM_BOT_TOKEN", saved["server_js"])
        self.assertEqual(json.loads(saved["data_json"])["token"], "${TELEGRAM_BOT_TOKEN}")
        self.assertEqual(self.controller.sessions[ADMIN_ID]["stage"], "admin_menu")
        self.assertFalse(any("أرسل العلامة" in text or "أرسل الكلمة" in text for _, text, _ in self.sent))
        self.assertNotIn(self.server_js, self.controller.config_file.read_text())

    def test_apk_admin_upload_persists_encrypted_file_reference_and_hash(self) -> None:
        self.connect_render()
        self.callback(ADMIN_ID, "admin_apk_template")
        self.assertEqual(self.controller.sessions[ADMIN_ID]["stage"], "admin_apk")
        self.controller.handle_message(self.message(ADMIN_ID, document={
            "file_name": "app.apk", "file_id": "apk-template", "file_size": len(self.apk_template)
        }))
        saved = self.controller.load_settings() or {}
        self.assertEqual(saved["apk_template_file_id"], "apk-template")
        self.assertEqual(saved["apk_template_sha256"], hashlib.sha256(self.apk_template).hexdigest())
        self.assertNotIn("apk-template", self.controller.config_file.read_text())
        self.assertEqual(self.controller.sessions[ADMIN_ID]["stage"], "admin_menu")
        self.assertIn("قالب APK", self.sent[-1][1])

    def test_apk_template_patch_changes_host_and_drops_old_signatures(self) -> None:
        service_url = f"https://vidlynx-{CHILD_ID}-{'b' * 32}.onrender.com"
        patched = self.controller._patch_apk_template(self.apk_template, service_url)
        with zipfile.ZipFile(io.BytesIO(patched)) as archive:
            connection = json.loads(archive.read("assets/connection.json"))
            self.assertEqual(connection, {"host": service_url, "theme": "test"})
            self.assertNotIn("META-INF/MANIFEST.MF", archive.namelist())
            self.assertNotIn("META-INF/OLD.SF", archive.namelist())
            self.assertNotIn("META-INF/OLD.RSA", archive.namelist())

    def test_apk_template_requires_exact_urlwahm_placeholder(self) -> None:
        self.apk_template = self.make_apk_template(host="https://old-service.onrender.com")
        self.callback(ADMIN_ID, "admin_apk_template")
        self.controller.handle_message(self.message(ADMIN_ID, document={
            "file_name": "app.apk", "file_id": "apk-template", "file_size": len(self.apk_template)
        }))
        self.assertNotIn("apk_template_file_id", self.controller.load_settings() or {})
        self.assertIn("urlwahm", self.sent[-1][1])
        self.assertEqual(self.controller.sessions[ADMIN_ID]["stage"], "admin_apk")

    @unittest.skipUnless(shutil.which("keytool") and shutil.which("apksigner") and shutil.which("zipalign"),
                         "Android signing tools are not installed")
    def test_synthetic_apk_is_aligned_signed_and_verified_with_test_keystore(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            keystore = Path(directory) / "synthetic-test.jks"
            generated = subprocess.run([
                "keytool", "-genkeypair", "-noprompt", "-alias", "synthetic-test",
                "-keyalg", "RSA", "-keysize", "2048", "-validity", "7",
                "-dname", "CN=Cue Synthetic APK Test", "-storetype", "JKS",
                "-keystore", str(keystore), "-storepass", "test-only-password",
                "-keypass", "test-only-password",
            ], capture_output=True, text=True, timeout=40)
            self.assertEqual(generated.returncode, 0, generated.stderr)
            os.environ.pop("APK_SIGNING_KEYSTORE_B64", None)
            os.environ["APK_SIGNING_KEYSTORE_PATH"] = str(keystore)
            os.environ["APK_SIGNING_KEYSTORE_PASSWORD"] = "test-only-password"
            os.environ["APK_SIGNING_KEY_ALIAS"] = "synthetic-test"
            os.environ["APK_SIGNING_MIN_SDK_VERSION"] = "21"
            service_url = f"https://vidlynx-{CHILD_ID}-{'c' * 32}.onrender.com"
            patched = self.controller._patch_apk_template(self.apk_template, service_url)
            signed = FactoryController._sign_apk(patched)
            with zipfile.ZipFile(io.BytesIO(signed)) as archive:
                self.assertEqual(json.loads(archive.read("assets/connection.json"))["host"], service_url)
                self.assertTrue(any(name.upper().endswith((".SF", ".RSA", ".DSA", ".EC"))
                                    for name in archive.namelist()))

    def test_large_encrypted_settings_are_split_and_reloadable(self) -> None:
        original = set(os.environ)
        config = {"render_key": RENDER_KEY, "server_js": base64.b64encode(os.urandom(110_000)).decode()}
        try:
            ok, message = self.controller._persist_settings(config)
            self.assertTrue(ok, message)
            marker = os.environ["FACTORY_CONFIG_RECORD"]
            self.assertTrue(marker.startswith("split:1:"))
            self.assertEqual(self.controller.load_settings(), config)
            writes = [(path, body["value"]) for method, path, body in self.render_calls
                      if method == "PUT" and "/env-vars/FACTORY_CONFIG_PART_" in path]
            self.assertGreaterEqual(len(writes), 2)
            self.assertTrue(all(len(value.encode()) <= 50_000 for _, value in writes))
            self.assertLess(self.render_calls.index(next(call for call in self.render_calls
                if call[0] == "PUT" and "/env-vars/FACTORY_CONFIG_PART_" in call[1])),
                self.render_calls.index(next(call for call in self.render_calls
                if call[0] == "PUT" and call[1].endswith("/FACTORY_CONFIG_RECORD"))))
        finally:
            for name in set(os.environ) - original:
                if name.startswith("FACTORY_CONFIG_PART_"):
                    os.environ.pop(name, None)

    def test_render_connection_reports_rejected_key(self) -> None:
        self.render_status = 401
        self.callback(ADMIN_ID, "admin_render")
        self.controller.handle_message(self.message(ADMIN_ID, RENDER_KEY, message_id=21))
        self.assertIn("لم يُقبل ربط Render", self.sent[-1][1])
        self.assertIn("HTTP 401", self.sent[-1][1])

    def test_github_connection_reports_rejected_key(self) -> None:
        self.github_user_status = 401
        self.callback(ADMIN_ID, "admin_github")
        self.controller.handle_message(self.message(ADMIN_ID, GITHUB_KEY, message_id=22))
        self.assertIn("لم يُقبل ربط GitHub", self.sent[-1][1])
        self.assertIn("401", self.sent[-1][1])

    def test_render_and_github_connections_report_acceptance_and_persist_encrypted_settings(self) -> None:
        self.connect_render()
        self.connect_github()
        self.assertIn("تم قبول مفتاح Render", "\n".join(text for _, text, _ in self.sent))
        self.assertIn("تم قبول ربط GitHub", "\n".join(text for _, text, _ in self.sent))
        saved = self.controller.load_settings()
        self.assertEqual(saved["github_login"], "test-owner")
        self.assertTrue(any(method == "PUT" and path.endswith("FACTORY_CONFIG_RECORD")
                            for method, path, _ in self.render_calls))
        self.assertNotIn(GITHUB_KEY, self.controller.config_file.read_text())

    def test_template_validation_explains_environment_requirements(self) -> None:
        error = self.controller._validate_template(
            self.server_js,
            json.dumps({"token": CHILD_TOKEN, "id": 1, "host": "https://example.onrender.com"}),
            self.package_json,
        )
        self.assertIn("${TELEGRAM_BOT_TOKEN}", error or "")

    def test_template_upload_requests_server_then_data_then_package(self) -> None:
        self.connect_render()
        self.callback(ADMIN_ID, "admin_template")
        self.assertEqual(self.controller.sessions[ADMIN_ID]["stage"], "admin_server")
        self.controller.handle_message(self.message(ADMIN_ID, document={
            "file_name": "server.js", "file_id": "server", "file_size": len(self.server_js)
        }))
        self.assertEqual(self.controller.sessions[ADMIN_ID]["stage"], "admin_data")
        self.controller.handle_message(self.message(ADMIN_ID, document={
            "file_name": "data.json", "file_id": "data", "file_size": len(self.data_json)
        }))
        self.assertEqual(self.controller.sessions[ADMIN_ID]["stage"], "admin_package")
        self.controller.handle_message(self.message(ADMIN_ID, document={
            "file_name": "package.json", "file_id": "package", "file_size": len(self.package_json)
        }))
        self.assertEqual(self.controller.sessions[ADMIN_ID]["stage"], "admin_menu")
        self.assertTrue(self.controller._template_is_ready(self.controller.load_settings() or {}))

    def test_server_js_upload_accepts_98400_bytes(self) -> None:
        prefix = self.server_js.encode("utf-8")
        padding = b"//" + b"x" * (98_400 - len(prefix) - 3) + b"\n"
        self.server_js = (prefix + padding).decode("utf-8")
        self.assertEqual(len(self.server_js.encode("utf-8")), 98_400)
        self.callback(ADMIN_ID, "admin_template")
        self.controller.handle_message(self.message(ADMIN_ID, document={
            "file_name": "server.js", "file_id": "server", "file_size": 98_400
        }))
        state = self.controller.sessions[ADMIN_ID]
        self.assertEqual(state["stage"], "admin_data")
        self.assertEqual(state["admin"]["server_js"], self.server_js)
        self.assertNotIn("أكبر من الحد المسموح", "\n".join(text for _, text, _ in self.sent))

    def test_document_download_reads_full_98400_bytes_without_limit(self) -> None:
        response = io.BytesIO(b"x" * 98_400)
        with patch("factory_runtime.urllib.request.urlopen", return_value=response):
            downloaded = FactoryController._download_document(self.controller, "server")
        self.assertEqual(len(downloaded), 98_400)

    def test_data_json_rejects_missing_fields_and_real_token(self) -> None:
        missing = json.dumps({"token": "${TELEGRAM_BOT_TOKEN}", "id": 1})
        error = self.controller._validate_template(self.server_js, missing, self.package_json)
        self.assertIn("token وid وhost", error or "")
        leaked = json.dumps({"token": CHILD_TOKEN, "id": 1, "host": "https://example.onrender.com"})
        error = self.controller._validate_template(self.server_js, leaked, self.package_json)
        self.assertIn("${TELEGRAM_BOT_TOKEN}", error or "")

    def test_only_fixed_admin_can_enter_admin_flow(self) -> None:
        self.controller.handle_message(self.message(CHILD_ID, "/admin"))
        self.assertNotIn(CHILD_ID, self.controller.sessions)
        self.assertIn("متاح", self.sent[-1][1])

    def test_creation_generates_public_repo_and_free_render_service_without_token_leak(self) -> None:
        self.install_config()
        self.callback(CHILD_ID, "make_bot")
        self.controller.handle_message(self.message(CHILD_ID, CHILD_TOKEN, message_id=77))
        repo_create = next(body for method, path, body in self.github_calls if method == "POST" and path == "/user/repos")
        self.assertFalse(repo_create["private"])
        server_upload = next(body for method, path, body in self.github_calls if method == "PUT" and path.endswith("/contents/server.js"))
        public_code = base64.b64decode(server_upload["content"]).decode()
        self.assertIn("process.env.TELEGRAM_BOT_TOKEN", public_code)
        self.assertNotIn(CHILD_TOKEN, public_code)
        data_upload = next(body for method, path, body in self.github_calls if method == "PUT" and path.endswith("/contents/data.json"))
        public_data = json.loads(base64.b64decode(data_upload["content"]).decode())
        self.assertEqual(public_data["token"], "${TELEGRAM_BOT_TOKEN}")
        self.assertEqual(public_data["id"], CHILD_ID)
        self.assertRegex(public_data["host"], rf"^https://vidlynx-{CHILD_ID}-[0-9a-f]{{32}}\.onrender\.com$")
        uploaded_names = [path.rsplit("/", 1)[1] for method, path, _ in self.github_calls
                          if method == "PUT" and "/contents/" in path]
        self.assertEqual(uploaded_names, ["server.js", "data.json", "package.json"])
        self.assertTrue(any(method == "DELETE" and path.endswith("/contents/README.md")
                            for method, path, _ in self.github_calls))
        service_body = next(body for method, path, body in self.render_calls if method == "POST" and path == "/services")
        self.assertEqual(service_body["serviceDetails"]["plan"], "free")
        self.assertEqual(service_body["ownerId"], "tea-test")
        self.assertIn({"key": "TELEGRAM_BOT_TOKEN", "value": CHILD_TOKEN}, service_body["envVars"])
        self.assertIn({"key": "OWNER_ID", "value": str(CHILD_ID)}, service_body["envVars"])
        self.assertFalse(self.controller.sessions)
        self.assertIn("تم نشر البوت بنجاح", self.sent[-1][1])
        self.assertIn("أُرسل إليك تطبيق APK", self.sent[-1][1])
        self.assertNotIn(CHILD_TOKEN, "\n".join(text for _, text, _ in self.sent))
        self.assertEqual(len(self.documents_sent), 1)
        recipient, filename, apk_bytes, caption = self.documents_sent[0]
        self.assertEqual(recipient, CHILD_ID)
        self.assertEqual(filename, f"vidlynx-app-{CHILD_ID}.apk")
        self.assertIn("موقّع", caption)
        with zipfile.ZipFile(io.BytesIO(apk_bytes)) as apk:
            saved_connection = json.loads(apk.read("assets/connection.json"))
            self.assertEqual(saved_connection["host"], json.loads(
                base64.b64decode(data_upload["content"]).decode()
            )["host"])
            self.assertNotIn("META-INF/OLD.SF", apk.namelist())
            self.assertNotIn("META-INF/OLD.RSA", apk.namelist())

    def test_each_generated_bot_uses_its_creator_as_owner_id(self) -> None:
        self.install_config()
        for creator_id in (CHILD_ID, OTHER_CHILD_ID):
            self.callback(creator_id, "make_bot")
            self.controller.handle_message(self.message(creator_id, CHILD_TOKEN))
            service_body = next(
                body for method, path, body in reversed(self.render_calls)
                if method == "POST" and path == "/services"
            )
            owner_values = [item["value"] for item in service_body["envVars"] if item["key"] == "OWNER_ID"]
            self.assertEqual(owner_values, [str(creator_id)])
            data_upload = next(body for method, path, body in reversed(self.github_calls)
                               if method == "PUT" and path.endswith("/contents/data.json"))
            self.assertEqual(json.loads(base64.b64decode(data_upload["content"]).decode())["id"], creator_id)
        self.assertNotIn(OTHER_CHILD_ID, self.controller.sessions)

    def test_factory_delete_requires_confirmation_and_only_deletes_exact_factory_names(self) -> None:
        self.install_config()
        self.factory_services = [
            {"cursor": "1", "service": {"id": "srv-managed-1", "name": f"vidlynx-{CHILD_ID}-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}},
            {"cursor": "2", "service": {"id": "srv-unrelated", "name": "my-other-service"}},
            {"cursor": "3", "service": {"id": "srv-lookalike", "name": f"vidlynx-{CHILD_ID}-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-extra"}},
            {"cursor": "4", "service": {"id": "srv-managed-2", "name": f"vidlynx-{OTHER_CHILD_ID}-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}},
        ]

        self.callback(ADMIN_ID, "factory_delete_all")
        self.assertEqual(self.deleted_service_ids, [])
        self.assertIn("عدد خدمات Render المطابقة: 2", self.sent[-1][1])
        self.assertIn("لن تُحذف الخدمات الأخرى أو مستودعات GitHub", self.sent[-1][1])
        confirm_keyboard = self.sent[-1][2]
        self.assertEqual(confirm_keyboard[0][0]["callback_data"], "factory_delete_confirm")

        self.callback(ADMIN_ID, "factory_delete_confirm")
        self.assertEqual(set(self.deleted_service_ids), {"srv-managed-1", "srv-managed-2"})
        self.assertIn("حُذف 2", self.sent[-1][1])

    def test_factory_delete_confirmation_cannot_be_triggered_by_another_user(self) -> None:
        self.install_config()
        self.callback(CHILD_ID, "factory_delete_all")
        self.callback(CHILD_ID, "factory_delete_confirm")
        self.assertEqual(self.deleted_service_ids, [])
        self.assertFalse(any(method == "DELETE" for method, _, _ in self.render_calls))

    def test_factory_service_inventory_follows_render_cursor_pages(self) -> None:
        first_page = [
            {"cursor": f"cursor-{index}", "service": {"id": f"srv-{index}", "name": f"unrelated-{index}"}}
            for index in range(100)
        ]
        last_cursor = first_page[-1]["cursor"]
        self.service_pages = {
            "": first_page,
            last_cursor: [{"cursor": "last", "service": {"id": "srv-last", "name": f"vidlynx-{CHILD_ID}-cccccccccccccccccccccccccccccccc"}}],
        }
        services = self.controller._factory_services({"render_key": RENDER_KEY, "render_owner_id": "tea-test"})
        self.assertEqual(services, [{"id": "srv-last", "name": f"vidlynx-{CHILD_ID}-cccccccccccccccccccccccccccccccc"}])
        self.assertTrue(any(f"cursor={last_cursor}" in path for method, path, _ in self.render_calls if method == "GET"))

    def test_factory_progress_uses_multiple_animated_edit_frames(self) -> None:
        with patch("factory_runtime.time.sleep"):
            self.controller._animate_progress(ADMIN_ID, {"progress_message_id": 777}, "إطلاق الخدمة")
        frames = [
            call[1]["text"].splitlines()[2].split()[0]
            for call in self.telegram_calls if call[0] == "editMessageText"
        ]
        self.assertEqual(frames, ["◐", "◓", "◑", "◒"])

    def test_no_render_service_created_when_github_file_upload_fails(self) -> None:
        self.install_config()
        self.fail_upload_status = 403
        self.callback(CHILD_ID, "make_bot")
        self.controller.handle_message(self.message(CHILD_ID, CHILD_TOKEN))
        self.assertFalse(any(method == "POST" and path == "/services" for method, path, _ in self.render_calls))
        self.assertIn("Contents write permission required", self.sent[-1][1])

    def test_no_render_service_created_if_default_readme_cannot_be_removed(self) -> None:
        self.install_config()
        self.fail_readme_removal = True
        self.callback(CHILD_ID, "make_bot")
        self.controller.handle_message(self.message(CHILD_ID, CHILD_TOKEN))
        self.assertFalse(any(method == "POST" and path == "/services" for method, path, _ in self.render_calls))
        self.assertIn("تعذّر حذف README الافتراضي", self.sent[-1][1])

    def test_render_create_failure_includes_api_reason(self) -> None:
        self.install_config()
        self.render_create_status = 400
        self.render_create_response = {"message": "invalid service configuration"}
        self.callback(CHILD_ID, "make_bot")
        self.controller.handle_message(self.message(CHILD_ID, CHILD_TOKEN))
        self.assertIn("invalid service configuration", self.sent[-1][1])
        self.assertIn("HTTP 400", self.sent[-1][1])

    def test_failed_deploy_reports_build_log_reason(self) -> None:
        self.install_config()
        self.deploy_status = "build_failed"
        self.deploy_logs = [{"message": "npm ERR! Missing script: start"}]
        self.callback(CHILD_ID, "make_bot")
        self.controller.handle_message(self.message(CHILD_ID, CHILD_TOKEN))
        self.assertIn("فشل نشر البوت", self.sent[-1][1])
        self.assertIn("Missing script: start", self.sent[-1][1])


if __name__ == "__main__":
    unittest.main()
