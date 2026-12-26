"""鉴权改造测试：读写分层、?api_key= 停用、会话 cookie、令牌加长与重置。

注意：?api_key= 查询参数凭证是按用户明确指示做的破坏性变更——本文件
断言它在所有接口都不再被授权。
"""

import importlib
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import subscription_lab
from subscription_lab import SQLiteSubscriptionStore, validate_profile

SECRET = "test-secret"
TROJAN_URI = "trojan://pass@hk.example.com:443?sni=hk.example.com#HK"
HY2_YAML = """proxies:
  - name: Japan HY2
    type: hysteria2
    server: japan.example
    port: 443
    password: test-password
"""

# --- worker 层（harness 与 tests/test_worker.py 相同） ---


class _WorkerResponse:
    def __init__(self, body="", status=200, headers=None):
        self.body = body
        self.status = status
        self.headers = headers or {}

    async def text(self):
        return self.body


class _WorkerEntrypoint:
    env = None


class _WorkerAssets:
    async def fetch(self, resource):
        from urllib.parse import urlparse

        path = worker.ROOT / "templates" / urlparse(resource).path.lstrip("/")
        if not path.is_file():
            return _WorkerResponse(status=404)
        return _WorkerResponse(path.read_text(encoding="utf-8"))


class _WorkerKV:
    def __init__(self):
        self.values = {}

    async def get(self, key):
        return self.values.get(key)

    async def put(self, key, value):
        self.values[key] = value

    async def delete(self, key):
        self.values.pop(key, None)

    async def list(self, options):
        prefix = options.get("prefix", "")
        return {"keys": [{"name": key} for key in self.values if key.startswith(prefix)]}


class _WorkerRequest:
    def __init__(self, method, url, headers=None, body=""):
        self.method = method
        self.url = url
        self.headers = headers or {}
        self.body = body

    async def text(self):
        return self.body


workers_stub = types.ModuleType("workers")
workers_stub.Response = _WorkerResponse
workers_stub.WorkerEntrypoint = _WorkerEntrypoint
workers_stub.fetch = None
with patch.dict(sys.modules, {"workers": workers_stub}):
    worker = importlib.import_module("worker")

BEARER = {"Authorization": f"Bearer {SECRET}"}
CONVERT_BODY = json.dumps({"content": TROJAN_URI, "template": "phone"})


def _entrypoint():
    entrypoint = worker.Default()
    entrypoint.env = types.SimpleNamespace(
        ASSETS=_WorkerAssets(),
        SUBSCRIPTIONS=_WorkerKV(),
        SUBSMITH_API_KEY=SECRET,
    )
    return entrypoint


class WorkerAuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_write_without_credentials_is_401(self):
        entrypoint = _entrypoint()
        response = await entrypoint.fetch(
            _WorkerRequest("POST", "https://worker.example/api", {}, CONVERT_BODY)
        )
        self.assertEqual(response.status, 401)
        response = await entrypoint.fetch(
            _WorkerRequest(
                "POST",
                "https://worker.example/api/subscriptions",
                {},
                json.dumps({"name": "x", "contents": [HY2_YAML]}),
            )
        )
        self.assertEqual(response.status, 401)

    async def test_query_param_api_key_no_longer_authorizes(self):
        entrypoint = _entrypoint()
        response = await entrypoint.fetch(
            _WorkerRequest(
                "POST",
                f"https://worker.example/api?api_key={SECRET}",
                {},
                CONVERT_BODY,
            )
        )
        self.assertEqual(response.status, 401)
        response = await entrypoint.fetch(
            _WorkerRequest(
                "GET",
                f"https://worker.example/api/options?template=phone&api_key={SECRET}",
            )
        )
        self.assertEqual(response.status, 401)
        url = quote("https://subscriptions.example/sub", safe="")
        response = await entrypoint.fetch(
            _WorkerRequest(
                "GET",
                f"https://worker.example/sub?url={url}&api_key={SECRET}",
            )
        )
        self.assertEqual(response.status, 401)

    async def test_header_key_authorizes_write(self):
        entrypoint = _entrypoint()
        for headers in (BEARER, {"X-API-Key": SECRET}):
            response = await entrypoint.fetch(
                _WorkerRequest("POST", "https://worker.example/api", headers, CONVERT_BODY)
            )
            self.assertEqual(response.status, 200)

    async def test_session_cookie_lifecycle(self):
        entrypoint = _entrypoint()
        wrong = await entrypoint.fetch(
            _WorkerRequest(
                "POST",
                "https://worker.example/api/session",
                {},
                json.dumps({"api_key": "wrong"}),
            )
        )
        self.assertEqual(wrong.status, 401)

        login = await entrypoint.fetch(
            _WorkerRequest(
                "POST",
                "https://worker.example/api/session",
                {},
                json.dumps({"api_key": SECRET}),
            )
        )
        self.assertEqual(login.status, 200)
        cookie_header = login.headers["Set-Cookie"]
        self.assertIn("subsmith_session=", cookie_header)
        self.assertIn("HttpOnly", cookie_header)
        self.assertIn("Secure", cookie_header)
        self.assertIn("SameSite=Lax", cookie_header)
        self.assertIn("Max-Age=2592000", cookie_header)
        token = cookie_header.split(";", 1)[0].split("=", 1)[1]

        response = await entrypoint.fetch(
            _WorkerRequest(
                "POST",
                "https://worker.example/api",
                {"Cookie": f"subsmith_session={token}"},
                CONVERT_BODY,
            )
        )
        self.assertEqual(response.status, 200)

        tampered = token[:-1] + ("0" if token[-1] != "0" else "1")
        response = await entrypoint.fetch(
            _WorkerRequest(
                "POST",
                "https://worker.example/api",
                {"Cookie": f"subsmith_session={tampered}"},
                CONVERT_BODY,
            )
        )
        self.assertEqual(response.status, 401)

        expired = worker._make_session_token(
            SECRET, now=time.time() - worker.SESSION_TTL_SECONDS - 60
        )
        response = await entrypoint.fetch(
            _WorkerRequest(
                "POST",
                "https://worker.example/api",
                {"Cookie": f"subsmith_session={expired}"},
                CONVERT_BODY,
            )
        )
        self.assertEqual(response.status, 401)

        logout = await entrypoint.fetch(
            _WorkerRequest("POST", "https://worker.example/api/session/logout")
        )
        self.assertEqual(logout.status, 200)
        self.assertIn("Max-Age=0", logout.headers["Set-Cookie"])

    async def test_legacy_short_link_still_works(self):
        entrypoint = _entrypoint()
        legacy_id = "abcdefgh12345678"  # 旧版 16 字符令牌
        record = {
            "name": "Legacy",
            "contents": [HY2_YAML],
            "template": "phone",
            "node_filter": {},
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
        await entrypoint.env.SUBSCRIPTIONS.put(
            worker.PROFILE_PREFIX + legacy_id, json.dumps(record)
        )
        response = await entrypoint.fetch(
            _WorkerRequest("GET", f"https://worker.example/s/{legacy_id}")
        )
        self.assertEqual(response.status, 200)
        self.assertIn("Japan HY2", response.body)

    async def test_new_token_length_and_reset(self):
        entrypoint = _entrypoint()
        created = await entrypoint.fetch(
            _WorkerRequest(
                "POST",
                "https://worker.example/api/subscriptions",
                BEARER,
                json.dumps(
                    {"name": "Phone", "contents": [HY2_YAML], "template": "phone"}
                ),
            )
        )
        self.assertEqual(created.status, 201)
        summary = json.loads(created.body)
        old_id = summary["id"]
        self.assertEqual(len(old_id), 24)

        ok = await entrypoint.fetch(
            _WorkerRequest("GET", f"https://worker.example/s/{old_id}")
        )
        self.assertEqual(ok.status, 200)

        unauthenticated = await entrypoint.fetch(
            _WorkerRequest(
                "POST",
                f"https://worker.example/api/subscriptions/{old_id}/reset-token",
            )
        )
        self.assertEqual(unauthenticated.status, 401)

        reset = await entrypoint.fetch(
            _WorkerRequest(
                "POST",
                f"https://worker.example/api/subscriptions/{old_id}/reset-token",
                BEARER,
            )
        )
        self.assertEqual(reset.status, 200)
        new_summary = json.loads(reset.body)
        new_id = new_summary["id"]
        self.assertEqual(len(new_id), 24)
        self.assertNotEqual(new_id, old_id)
        self.assertEqual(new_summary["short_path"], f"/s/{new_id}")

        old_link = await entrypoint.fetch(
            _WorkerRequest("GET", f"https://worker.example/s/{old_id}")
        )
        self.assertEqual(old_link.status, 404)
        new_link = await entrypoint.fetch(
            _WorkerRequest("GET", f"https://worker.example/s/{new_id}")
        )
        self.assertEqual(new_link.status, 200)

        missing = await entrypoint.fetch(
            _WorkerRequest(
                "POST",
                "https://worker.example/api/subscriptions/zzzzzzzzzzzzzzzzzz/reset-token",
                BEARER,
            )
        )
        self.assertEqual(missing.status, 404)


class StoreTokenTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SQLiteSubscriptionStore(
            os.path.join(self.tmp.name, "profiles.sqlite3")
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_create_uses_long_token_and_reset_migrates(self):
        record = validate_profile(
            {"name": "P", "contents": [HY2_YAML], "template": "phone"}
        )
        profile = self.store.create(record)
        self.assertEqual(len(profile["id"]), 24)

        migrated = self.store.reset_token(profile["id"])
        self.assertEqual(len(migrated["id"]), 24)
        self.assertNotEqual(migrated["id"], profile["id"])
        self.assertIsNone(self.store.get(profile["id"]))
        loaded = self.store.get(migrated["id"])
        self.assertEqual(loaded["name"], "P")
        self.assertEqual(loaded["created_at"], profile["created_at"])

    def test_reset_missing_profile_returns_none(self):
        self.assertIsNone(self.store.reset_token("zzzzzzzzzzzzzzzz"))

    def test_validate_profile_mihomo_sub_source_rules(self):
        with self.assertRaisesRegex(ValueError, "mihomo-sub"):
            validate_profile(
                {"name": "Bad", "contents": [HY2_YAML], "template": "mihomo-sub"}
            )
        record = validate_profile(
            {
                "name": "Ok",
                "urls": ["https://panel.example/sub"],
                "template": "mihomo-sub",
            }
        )
        self.assertEqual(record["template"], "mihomo-sub")


# --- api/index.py 层（真实 HTTP，harness 与 tests/test_web_server.py 相同） ---

from web_server import WebHandler  # noqa: E402


class ApiAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), WebHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def _request(self, path, data=None, headers=None, method=None):
        request = Request(
            self.base_url + path,
            data=data,
            headers=headers or {},
            method=method,
        )
        try:
            with urlopen(request) as response:
                return response.status, response.headers, response.read()
        except HTTPError as error:
            return error.code, error.headers, error.read()

    def test_query_param_api_key_rejected_and_header_works(self):
        with patch("api.index.API_KEY", SECRET):
            status, _, _ = self._request("/api?api_key=" + SECRET)
            self.assertEqual(status, 401)
            status, _, _ = self._request(
                "/api", headers={"Authorization": f"Bearer {SECRET}"}
            )
            self.assertEqual(status, 200)
            status, _, _ = self._request(
                "/sub?url=https%3A%2F%2Fsubscriptions.example%2Fsub&api_key=" + SECRET
            )
            self.assertEqual(status, 401)

    def test_session_cookie_flow_over_http(self):
        with patch("api.index.API_KEY", SECRET):
            status, _, _ = self._request(
                "/api/session",
                data=json.dumps({"api_key": "wrong"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            self.assertEqual(status, 401)

            status, headers, _ = self._request(
                "/api/session",
                data=json.dumps({"api_key": SECRET}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            self.assertEqual(status, 200)
            set_cookie = headers.get("Set-Cookie")
            self.assertIn("subsmith_session=", set_cookie)
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("SameSite=Lax", set_cookie)
            cookie_pair = set_cookie.split(";", 1)[0]

            status, _, _ = self._request(
                "/api",
                data=json.dumps({"content": TROJAN_URI, "template": "phone"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Cookie": cookie_pair},
                method="POST",
            )
            self.assertEqual(status, 200)

            tampered = cookie_pair[:-1] + ("0" if cookie_pair[-1] != "0" else "1")
            status, _, _ = self._request(
                "/api",
                data=json.dumps({"content": TROJAN_URI, "template": "phone"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Cookie": tampered},
                method="POST",
            )
            self.assertEqual(status, 401)

    def test_profile_token_length_and_reset_over_http(self):
        with tempfile.TemporaryDirectory() as directory:
            env = {"SUBSMITH_DB_PATH": os.path.join(directory, "profiles.sqlite3")}
            with patch("api.index.API_KEY", SECRET), patch.dict(os.environ, env):
                status, _, body = self._request(
                    "/api/subscriptions",
                    data=json.dumps(
                        {"name": "P", "contents": [HY2_YAML], "template": "phone"}
                    ).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {SECRET}",
                    },
                    method="POST",
                )
                self.assertEqual(status, 201)
                created = json.loads(body)
                old_id = created["id"]
                self.assertEqual(len(old_id), 24)

                status, _, _ = self._request(f"/s/{old_id}")
                self.assertEqual(status, 200)

                status, _, body = self._request(
                    f"/api/subscriptions/{old_id}/reset-token",
                    data=b"",
                    headers={"Authorization": f"Bearer {SECRET}"},
                    method="POST",
                )
                self.assertEqual(status, 200)
                new_id = json.loads(body)["id"]
                self.assertEqual(len(new_id), 24)
                self.assertNotEqual(new_id, old_id)

                status, _, _ = self._request(f"/s/{old_id}")
                self.assertEqual(status, 404)
                status, _, _ = self._request(f"/s/{new_id}")
                self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
