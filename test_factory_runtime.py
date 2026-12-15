import json
import copy
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any

from factory_runtime import FactoryController

ADMIN_ID = 5653088167
CHILD_ID = 901234567
BOT_TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
RENDER_KEY = "rnd_test_secret_key_value"
GITHUB_KEY = "ghp_test_secret_key_value"
CHILD_TOKEN = "987654:zyxwvutsrqponmlkjihgfedcbaZYXWVUT"


class FactoryRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.previous_config_record = os.environ.pop("FACTORY_CONFIG_RECORD", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.sent: list[tuple[int, str, Any]] = []
        self.telegram_calls: list[tuple[str, dict[str, Any] | None]] = []
        self.github_calls: list[tuple[str, str, Any]] = []
        self.render_calls: list[tuple[str, str, Any]] = []
        self.controller = FactoryController(
            bot_token=BOT_TOKEN,
            admin_id=ADMIN_ID,
            state_dir=Path(self.tmp.name),
            telegram=self.fake_telegram,
            send_message=lambda chat, text, keyboard=None: self.sent.append((chat, text, keyboard)),
            delete_message=lambda chat, mid: True,
            http_request=self.unused_http,
            service_id="srv-factory",
        )
        self.controller.render_request = self.fake_render  # type: ignore[method-assign]
        self.controller._github_request = self.fake_github  # type: ignore[method-assign]
        self.controller._download_document = self.fake_download  # type: ignore[method-assign]
        self.server_js = 'const token = "BOT_TOKEN_MARKER"; const owner = process.env.OWNER_ID;\n'
        self.package_json = json.dumps({"name": "child-bot", "version": "1.0.0", "scripts": {"start": "node server.js"}})

    def tearDown(self) -> None:
        self.tmp.cleanup()
        os.environ.pop("FACTORY_CONFIG_RECORD", None)
        if self.previous_config_record is not None:
            os.environ["FACTORY_CONFIG_RECORD"] = self.previous_config_record

    def fake_telegram(self, method: str, data: dict[str, Any] | None = None) -> Any:
        self.telegram_calls.append((method, data))
        if method == "getFile":
            return {"file_path": "documents/fake.txt"}
        return True

    def unused_http(self, *args: Any, **kwargs: Any) -> tuple[int, Any]:
        raise AssertionError("unmocked HTTP request")

    def fake_download(self, file_id: str, max_bytes: int) -> bytes:
        if file_id == "server":
            return self.server_js.encode()
        if file_id == "package":
            return self.package_json.encode()
        raise AssertionError("unexpected file id")

    def fake_render(self, key: str, method: str, path: str, body: Any = None,
                    timeout: int = 25) -> tuple[int, Any]:
        self.render_calls.append((method, path, copy.deepcopy(body)))
        if method == "GET" and path == "/owners?limit=100":
            return 200, [{"owner": {"id": "tea-test", "name": "test workspace"}}]
        if method == "POST" and path == "/services":
            return 201, {"service": {"id": "srv-test", "name": body["name"],
                                      "serviceDetails": {"url": "https://child.onrender.com"}},
                         "deploy": {"id": "dep-test"}}
        return 200, []

    def fake_github(self, key: str, method: str, path: str, body: Any = None,
                    timeout: int = 25) -> tuple[int, Any]:
        self.github_calls.append((method, path, body))
        if method == "GET" and path == "/user":
            return 200, {"login": "test-owner"}
        if method == "POST" and path == "/user/repos":
            return 201, {"name": body["name"], "owner": {"login": "test-owner"},
                         "html_url": f"https://github.com/test-owner/{body['name']}",
                         "default_branch": "main"}
        if method == "PUT" and "/contents/" in path:
            return 201, {"content": {"name": path.rsplit("/", 1)[1]}}
        return 404, {}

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

    def install_config(self) -> None:
        self.controller._persist_settings({
            "version": 1,
            "server_js": self.server_js,
            "package_json": json.dumps(json.loads(self.package_json), ensure_ascii=False, indent=2) + "\n",
            "token_placeholder": "BOT_TOKEN_MARKER",
            "owner_id": str(ADMIN_ID),
            "render_key": RENDER_KEY,
            "render_owner_id": "tea-test",
            "github_token": GITHUB_KEY,
            "github_login": "test-owner",
        })

    def test_admin_template_and_credentials_are_saved_encrypted(self) -> None:
        self.controller.saved_render_key = lambda: RENDER_KEY
        self.controller.handle_message(self.message(ADMIN_ID, "/admin"))
        self.assertEqual(self.controller.sessions[ADMIN_ID]["stage"], "admin_server")
        self.controller.handle_message(self.message(ADMIN_ID, document={
            "file_name": "server.js", "file_id": "server", "file_size": len(self.server_js)
        }))
        self.assertEqual(self.controller.sessions[ADMIN_ID]["stage"], "admin_package")
        self.controller.handle_message(self.message(ADMIN_ID, document={
            "file_name": "package.json", "file_id": "package", "file_size": len(self.package_json)
        }))
        self.controller.handle_message(self.message(ADMIN_ID, "BOT_TOKEN_MARKER"))
        self.controller.handle_message(self.message(ADMIN_ID, str(ADMIN_ID)))
        self.assertNotIn(ADMIN_ID, self.controller.sessions)
        loaded = self.controller.load_settings()
        self.assertIsNotNone(loaded)
        self.assertTrue(any(method == "PUT" and path.endswith("/env-vars/FACTORY_CONFIG_RECORD")
                            for method, path, _ in self.render_calls))
        content = self.controller.config_file.read_text()
        self.assertNotIn(self.server_js, content)
        self.assertEqual(loaded["owner_id"], str(ADMIN_ID))  # type: ignore[index]
        self.assertIn("لم تُحفظ بيانات GitHub", self.sent[-1][1])

    def test_admin_save_fails_without_injected_key_or_local_draft(self) -> None:
        self.controller.handle_message(self.message(ADMIN_ID, "/admin"))
        self.controller.handle_message(self.message(ADMIN_ID, document={
            "file_name": "server.js", "file_id": "server", "file_size": len(self.server_js)
        }))
        self.controller.handle_message(self.message(ADMIN_ID, document={
            "file_name": "package.json", "file_id": "package", "file_size": len(self.package_json)
        }))
        self.controller.handle_message(self.message(ADMIN_ID, "BOT_TOKEN_MARKER"))
        self.controller.handle_message(self.message(ADMIN_ID, str(ADMIN_ID)))
        self.assertIn(ADMIN_ID, self.controller.sessions)
        self.assertEqual(self.controller.sessions[ADMIN_ID]["stage"], "admin_owner_id")
        self.assertFalse(self.controller.config_file.exists())
        self.assertFalse(any(method == "PUT" for method, _, _ in self.render_calls))
        self.assertIn("لم أغيّر الإعدادات", self.sent[-1][1])

    def test_only_fixed_admin_can_enter_admin_flow(self) -> None:
        self.controller.handle_message(self.message(CHILD_ID, "/admin"))
        self.assertNotIn(CHILD_ID, self.controller.sessions)
        self.assertIn("متاح", self.sent[-1][1])

    def test_user_creation_makes_public_repo_and_free_service_without_leaking_token(self) -> None:
        self.install_config()
        callback = {
            "id": "cb1",
            "from": {"id": CHILD_ID},
            "message": {"chat": {"id": CHILD_ID, "type": "private"}},
            "data": "make_bot",
        }
        self.controller.handle_callback(callback)
        self.controller.handle_message(self.message(CHILD_ID, CHILD_TOKEN, message_id=77))
        repo_create = next(body for method, path, body in self.github_calls if method == "POST" and path == "/user/repos")
        self.assertFalse(repo_create["private"])
        server_upload = next(body for method, path, body in self.github_calls if method == "PUT" and path.endswith("/contents/server.js"))
        import base64
        public_code = base64.b64decode(server_upload["content"]).decode()
        self.assertIn("process.env.TELEGRAM_BOT_TOKEN", public_code)
        self.assertNotIn(CHILD_TOKEN, public_code)
        service_body = next(body for method, path, body in self.render_calls if method == "POST" and path == "/services")
        self.assertEqual(service_body["serviceDetails"]["plan"], "free")
        self.assertEqual(service_body["ownerId"], "tea-test")
        self.assertIn({"key": "TELEGRAM_BOT_TOKEN", "value": CHILD_TOKEN}, service_body["envVars"])
        self.assertIn({"key": "OWNER_ID", "value": str(ADMIN_ID)}, service_body["envVars"])
        self.assertFalse(self.controller.sessions)
        self.assertIn("قيد النشر", self.sent[-1][1])

    def test_no_service_created_if_public_repo_upload_fails(self) -> None:
        self.install_config()
        original = self.controller._github_request

        def fail_upload(key: str, method: str, path: str, body: Any = None,
                        timeout: int = 25) -> tuple[int, Any]:
            if method == "PUT" and "/contents/" in path:
                return 403, {}
            return original(key, method, path, body, timeout)

        self.controller._github_request = fail_upload  # type: ignore[method-assign]
        self.controller.handle_callback({
            "id": "cb2", "from": {"id": CHILD_ID},
            "message": {"chat": {"id": CHILD_ID, "type": "private"}}, "data": "make_bot"
        })
        self.controller.handle_message(self.message(CHILD_ID, CHILD_TOKEN))
        self.assertFalse(any(method == "POST" and path == "/services" for method, path, _ in self.render_calls))
        self.assertIn("لم أطلب خدمة Render", self.sent[-1][1])


if __name__ == "__main__":
    unittest.main()
