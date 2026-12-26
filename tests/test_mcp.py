import asyncio
import importlib
import json
import sys
import types
import unittest
from unittest.mock import patch
from urllib.parse import urlparse

import remote_subscription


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
        return {
            "keys": [
                {"name": key} for key in self.values if key.startswith(prefix)
            ]
        }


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

API_KEY = "test-mcp-key"
SAMPLE_CONTENT = (
    "proxies:\n"
    "  - name: node-a\n"
    "    type: ss\n"
    "    server: 203.0.113.10\n"
    "    port: 8388\n"
    "    cipher: aes-128-gcm\n"
    "    password: secret\n"
)


def _entrypoint(with_key=True):
    entrypoint = worker.Default()
    entrypoint.env = types.SimpleNamespace(
        ASSETS=_WorkerAssets(),
        SUBSCRIPTIONS=_WorkerKV(),
        SUBSMITH_API_KEY=API_KEY if with_key else None,
    )
    return entrypoint


def _call(entrypoint, payload, headers=None):
    request = _WorkerRequest(
        "POST",
        "https://subsmith.example.com/mcp",
        headers=headers if headers is not None else {"X-API-Key": API_KEY},
        body=json.dumps(payload),
    )
    return asyncio.run(entrypoint.fetch(request))


def _rpc(method, params=None, rpc_id=1):
    return {"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params or {}}


def _tool_call(entrypoint, name, arguments):
    response = _call(
        entrypoint, _rpc("tools/call", {"name": name, "arguments": arguments})
    )
    assert response.status == 200, response.body
    return json.loads(response.body)["result"]


class McpAuthTests(unittest.TestCase):
    def test_no_key_rejected(self):
        response = _call(_entrypoint(), _rpc("tools/list"), headers={})
        self.assertEqual(response.status, 401)

    def test_wrong_key_rejected(self):
        response = _call(
            _entrypoint(), _rpc("tools/list"), headers={"X-API-Key": "wrong"}
        )
        self.assertEqual(response.status, 401)

    def test_bearer_accepted(self):
        response = _call(
            _entrypoint(),
            _rpc("ping"),
            headers={"Authorization": f"Bearer {API_KEY}"},
        )
        self.assertEqual(response.status, 200)

    def test_no_server_key_configured_is_503(self):
        response = _call(_entrypoint(with_key=False), _rpc("ping"))
        self.assertEqual(response.status, 503)

    def test_cross_origin_rejected(self):
        response = _call(
            _entrypoint(),
            _rpc("ping"),
            headers={"X-API-Key": API_KEY, "Origin": "https://evil.example.com"},
        )
        self.assertEqual(response.status, 403)

    def test_get_is_405(self):
        entrypoint = _entrypoint()
        request = _WorkerRequest(
            "GET", "https://subsmith.example.com/mcp", headers={"X-API-Key": API_KEY}
        )
        response = asyncio.run(entrypoint.fetch(request))
        self.assertEqual(response.status, 405)


class McpProtocolTests(unittest.TestCase):
    def test_initialize_negotiates_version(self):
        response = _call(
            _entrypoint(),
            _rpc("initialize", {"protocolVersion": "2025-03-26"}),
        )
        result = json.loads(response.body)["result"]
        self.assertEqual(result["protocolVersion"], "2025-03-26")
        self.assertEqual(result["serverInfo"]["name"], "subsmith")

    def test_tools_list_has_three_readonly_tools(self):
        response = _call(_entrypoint(), _rpc("tools/list"))
        tools = json.loads(response.body)["result"]["tools"]
        self.assertEqual(
            [tool["name"] for tool in tools],
            ["list_templates", "convert_by_scheme", "validate_config"],
        )
        for tool in tools:
            self.assertTrue(tool["annotations"]["readOnlyHint"])

    def test_unknown_method_and_tool(self):
        response = _call(_entrypoint(), _rpc("resources/list"))
        self.assertEqual(json.loads(response.body)["error"]["code"], -32601)
        response = _call(
            _entrypoint(), _rpc("tools/call", {"name": "delete_scheme", "arguments": {}})
        )
        self.assertEqual(json.loads(response.body)["error"]["code"], -32602)


class McpToolTests(unittest.TestCase):
    def setUp(self):
        self.entrypoint = _entrypoint()
        profile = {
            "name": "mcp-test",
            "contents": [SAMPLE_CONTENT],
            "template": "phone",
            "node_filter": {},
            "created_at": "2026-12-23T00:00:00+00:00",
            "updated_at": "2026-12-23T00:00:00+00:00",
        }
        self.token = "AbCdEfGh12345678"
        asyncio.run(
            self.entrypoint.env.SUBSCRIPTIONS.put(
                worker.PROFILE_PREFIX + self.token, json.dumps(profile)
            )
        )

    def test_list_templates_returns_six(self):
        result = _tool_call(self.entrypoint, "list_templates", {})
        templates = result["structuredContent"]["templates"]
        self.assertEqual(
            [item["id"] for item in templates],
            ["phone", "linux", "windows", "momo", "mihomo", "mihomo-sub"],
        )
        self.assertFalse(result["isError"])

    def test_convert_by_scheme_returns_real_config(self):
        with self.assertLogs(level="INFO") as logs:
            result = _tool_call(
                self.entrypoint, "convert_by_scheme", {"scheme_token": self.token}
            )
        self.assertFalse(result["isError"])
        config = json.loads(result["content"][0]["text"])
        self.assertIn("outbounds", config)
        self.assertEqual(result["structuredContent"]["format"], "singbox-json")
        self.assertGreaterEqual(result["structuredContent"]["node_count"], 1)
        audit = [line for line in logs.output if "mcp_audit" in line]
        self.assertEqual(len(audit), 1)
        self.assertIn('"ok": true', audit[0])
        self.assertNotIn(self.token, audit[0])  # 令牌脱敏

    def test_convert_template_override_to_mihomo(self):
        result = _tool_call(
            self.entrypoint,
            "convert_by_scheme",
            {"scheme_token": self.token, "template": "mihomo"},
        )
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"]["format"], "mihomo-yaml")
        self.assertIn("proxies:", result["content"][0]["text"])

    def test_convert_rejects_raw_url_and_unknown_token(self):
        result = _tool_call(
            self.entrypoint,
            "convert_by_scheme",
            {"scheme_token": "https://example.com/sub?token=abc"},
        )
        self.assertTrue(result["isError"])
        result = _tool_call(
            self.entrypoint, "convert_by_scheme", {"scheme_token": "NoSuchToken123"}
        )
        self.assertTrue(result["isError"])

    def test_validate_config_reports_real_errors(self):
        bad = json.dumps(
            {
                "outbounds": [
                    {"type": "selector", "tag": "proxy", "outbounds": ["ghost"]},
                    {"type": "direct", "tag": "proxy"},
                ],
                "route": {"final": "missing"},
            }
        )
        result = _tool_call(self.entrypoint, "validate_config", {"config_text": bad})
        payload = result["structuredContent"]
        self.assertFalse(payload["valid"])
        messages = " ".join(issue["message"] for issue in payload["issues"])
        self.assertIn("ghost", messages)
        self.assertIn("重复", messages)
        self.assertIn("missing", messages)

    def test_validate_config_accepts_converted_output(self):
        converted = _tool_call(
            self.entrypoint, "convert_by_scheme", {"scheme_token": self.token}
        )
        result = _tool_call(
            self.entrypoint,
            "validate_config",
            {"config_text": converted["content"][0]["text"]},
        )
        self.assertTrue(result["structuredContent"]["valid"], result)


class PinnedFetchTests(unittest.TestCase):
    def test_connects_to_validated_ip_not_hostname(self):
        seen = {}

        class FakeResponse:
            status = 200
            headers = {}

            def read(self, _limit):
                return b"subscription-body"

        class FakeConnection:
            def __init__(self, host, port, timeout=None):
                seen["host"] = host
                self.sock = None

            def request(self, method, path, headers=None):
                seen["path"] = path
                seen["headers"] = headers

            def getresponse(self):
                return FakeResponse()

            def close(self):
                pass

        def fake_getaddrinfo(host, port, type=None):
            return [(2, 1, 6, "", ("93.184.216.34", port))]

        with patch.object(
            remote_subscription.socket, "getaddrinfo", fake_getaddrinfo
        ), patch.object(
            remote_subscription.socket,
            "create_connection",
            lambda address, timeout=None: seen.setdefault("address", address)
            or object(),
        ), patch.object(
            remote_subscription.http.client, "HTTPConnection", FakeConnection
        ):
            body = remote_subscription.fetch_remote_subscription(
                "http://example.com/sub?x=1"
            )
        self.assertEqual(body, "subscription-body")
        # 连接目标是已校验 IP，不是域名（无第二次解析窗口）
        self.assertEqual(seen["address"], ("93.184.216.34", 80))
        self.assertEqual(seen["headers"]["Host"], "example.com")

    def test_private_address_rejected_before_connect(self):
        def fake_getaddrinfo(host, port, type=None):
            return [(2, 1, 6, "", ("127.0.0.1", port))]

        with patch.object(
            remote_subscription.socket, "getaddrinfo", fake_getaddrinfo
        ):
            with self.assertRaises(ValueError):
                remote_subscription.fetch_remote_subscription(
                    "http://rebind.example.com/sub"
                )


if __name__ == "__main__":
    unittest.main()
