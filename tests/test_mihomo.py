"""mihomo 转换层、双模板形态与入口接线测试。"""

import base64
import importlib
import json
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote, urlparse

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import sub2mihomo
from api.index import convert_request
from sub2mihomo import (
    build_provider_config,
    clash_proxy_to_mihomo_proxy,
    convert_content_to_provider_yaml,
    convert_contents_to_mihomo_text,
    parse_content_to_mihomo_proxies,
)
from template_registry import (
    DEFAULT_TEMPLATE_ID,
    alias_file_map,
    resolve_template_id,
    template_files,
    template_format,
    template_formats,
)

UUID = "123e4567-e89b-12d3-a456-426614174000"
BUILTIN_TARGETS = {"DIRECT", "REJECT", "REJECT-DROP", "GLOBAL", "PASS", "COMPATIBLE"}

VLESS_REALITY_URI = (
    f"vless://{UUID}@jp.example.com:443?security=reality"
    "&sni=www.example.com&pbk=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    f"&sid=ab12&flow=xtls-rprx-vision&fp=chrome#{quote('日本-Reality')}"
)
VLESS_ENCRYPTION_URI = (
    f"vless://{UUID}@enc.example.com:443?security=tls"
    "&encryption=mlkem768x25519plus.native.1rtt.testkey"
    f"&sni=enc.example.com#{quote('美国-加密')}"
)
HY2_URI = (
    "hysteria2://pass@us.example.com:443?mport=20000-20100"
    f"&sni=us.example.com#{quote('美国-HY2')}"
)
TUIC_URI = (
    f"tuic://{UUID}:pass@tw.example.com:443?congestion_control=bbr"
    f"&udp_relay_mode=native&sni=tw.example.com#{quote('台湾-TUIC')}"
)
ANYTLS_URI = f"anytls://pass@sg.example.com:443?sni=sg.example.com#{quote('新加坡-AnyTLS')}"
TROJAN_URI = f"trojan://pass@hk.example.com:443?sni=hk.example.com#{quote('香港-Trojan')}"


def _vmess_uri():
    payload = {
        "v": "2",
        "ps": "香港-VMess",
        "add": "vm.example.com",
        "port": "443",
        "id": UUID,
        "aid": "0",
        "net": "ws",
        "type": "none",
        "host": "vm.example.com",
        "path": "/ws",
        "tls": "tls",
        "sni": "vm.example.com",
    }
    encoded = base64.b64encode(
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
    ).decode("ascii")
    return f"vmess://{encoded}"


def assert_references_consistent(test_case, config):
    """proxies / proxy-groups / rules 之间不得有悬空引用。"""
    proxy_names = {item["name"] for item in config.get("proxies", [])}
    groups = config.get("proxy-groups", [])
    group_names = {item["name"] for item in groups}
    known = proxy_names | group_names | BUILTIN_TARGETS
    providers = set(config.get("proxy-providers", {}))
    for group in groups:
        for member in group.get("proxies", []) or []:
            test_case.assertIn(member, known, f"分组 {group['name']} 引用了不存在的 {member}")
        for provider in group.get("use", []) or []:
            test_case.assertIn(provider, providers, f"分组 {group['name']} use 了不存在的 provider {provider}")
    rule_providers = set(config.get("rule-providers", {}))
    for rule in config.get("rules", []) or []:
        parts = [part.strip() for part in str(rule).split(",")]
        if parts[-1] == "no-resolve":
            parts = parts[:-1]
        target = parts[-1]
        test_case.assertIn(target, known, f"规则 {rule} 指向不存在的目标 {target}")
        if parts[0] == "RULE-SET":
            test_case.assertIn(parts[1], rule_providers, f"规则 {rule} 引用了不存在的 rule-provider")


class ProtocolConversionTests(unittest.TestCase):
    def _single(self, content):
        proxies, _notes = parse_content_to_mihomo_proxies(content)
        self.assertEqual(len(proxies), 1)
        return proxies[0]

    def test_vless_reality_uri(self):
        proxy = self._single(VLESS_REALITY_URI)
        self.assertEqual(proxy["type"], "vless")
        self.assertEqual(proxy["server"], "jp.example.com")
        self.assertEqual(proxy["port"], 443)
        self.assertEqual(proxy["flow"], "xtls-rprx-vision")
        self.assertEqual(proxy["servername"], "www.example.com")
        self.assertEqual(
            proxy["reality-opts"]["public-key"],
            "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
        )
        self.assertEqual(proxy["reality-opts"]["short-id"], "ab12")

    def test_vless_mlkem_encryption_recovered_from_uri(self):
        # sing-box 不支持 mlkem，parse 层会丢弃；mihomo 支持，须从原始
        # URI 回收 encryption 并原样透传（mihomo 官方 wiki VLESS 页）
        proxy = self._single(VLESS_ENCRYPTION_URI)
        self.assertEqual(
            proxy["encryption"], "mlkem768x25519plus.native.1rtt.testkey"
        )

    def test_hysteria2_port_hopping_maps_to_ports(self):
        proxy = self._single(HY2_URI)
        self.assertEqual(proxy["type"], "hysteria2")
        self.assertEqual(proxy["ports"], "20000-20100")
        self.assertEqual(proxy["sni"], "us.example.com")

    def test_tuic_uri(self):
        proxy = self._single(TUIC_URI)
        self.assertEqual(proxy["type"], "tuic")
        self.assertEqual(proxy["uuid"], UUID)
        self.assertEqual(proxy["congestion-controller"], "bbr")
        self.assertEqual(proxy["udp-relay-mode"], "native")
        self.assertEqual(proxy["sni"], "tw.example.com")

    def test_anytls_uri(self):
        proxy = self._single(ANYTLS_URI)
        self.assertEqual(proxy["type"], "anytls")
        self.assertEqual(proxy["password"], "pass")
        self.assertEqual(proxy["sni"], "sg.example.com")

    def test_trojan_uri(self):
        proxy = self._single(TROJAN_URI)
        self.assertEqual(proxy["type"], "trojan")
        self.assertEqual(proxy["sni"], "hk.example.com")

    def test_vmess_ws_tls_uri(self):
        proxy = self._single(_vmess_uri())
        self.assertEqual(proxy["type"], "vmess")
        self.assertEqual(proxy["servername"], "vm.example.com")
        self.assertEqual(proxy["ws-opts"]["path"], "/ws")
        self.assertEqual(proxy["ws-opts"]["headers"]["Host"], "vm.example.com")

    def test_clash_dict_vless_encryption_and_reality_passthrough(self):
        proxy = clash_proxy_to_mihomo_proxy(
            {
                "name": "ENC",
                "type": "vless",
                "server": "enc.example.com",
                "port": 443,
                "uuid": UUID,
                "tls": True,
                "servername": "enc.example.com",
                "encryption": "mlkem768x25519plus.native.1rtt.testkey",
                "reality-opts": {"public-key": "PK", "short-id": "ab"},
                "flow": "xtls-rprx-vision",
            }
        )
        self.assertEqual(
            proxy["encryption"], "mlkem768x25519plus.native.1rtt.testkey"
        )
        self.assertEqual(proxy["reality-opts"], {"public-key": "PK", "short-id": "ab"})

    def test_clash_dict_ss_plugin_passthrough(self):
        proxy = clash_proxy_to_mihomo_proxy(
            {
                "name": "SS-Obfs",
                "type": "ss",
                "server": "ss.example.com",
                "port": 8388,
                "cipher": "aes-128-gcm",
                "password": "pw",
                "plugin": "obfs",
                "plugin-opts": {"mode": "tls", "host": "cdn.example.com"},
            }
        )
        self.assertEqual(proxy["plugin"], "obfs")
        self.assertEqual(proxy["plugin-opts"]["mode"], "tls")


class FullPipelineTests(unittest.TestCase):
    def test_multi_source_pipeline_references(self):
        text, count, _notes = convert_contents_to_mihomo_text(
            [
                "\n".join([VLESS_REALITY_URI, HY2_URI]),
                "\n".join([TROJAN_URI, ANYTLS_URI, TUIC_URI]),
            ]
        )
        self.assertEqual(count, 5)
        config = yaml.safe_load(text)
        assert_references_consistent(self, config)
        groups = {item["name"]: item for item in config["proxy-groups"]}
        node_names = {
            item["name"] for item in config["proxies"] if item["name"] != "直连"
        }
        self.assertEqual(len(node_names), 5)
        for name in node_names:
            self.assertIn(name, groups["手动选择"]["proxies"])
        self.assertTrue(
            any("日本-Reality" in member for member in groups["日本手动"]["proxies"])
        )

    def test_convert_request_mihomo_returns_yaml(self):
        result = convert_request(
            {"content": VLESS_REALITY_URI, "template": "mihomo"}
        )
        self.assertEqual(result["format"], "mihomo")
        self.assertEqual(result["node_count"], 1)
        config = yaml.safe_load(result["config"])
        self.assertIn("日本-Reality", [item["name"] for item in config["proxies"]])

    def test_convert_request_mihomo_applies_template_options(self):
        # 三期起 mihomo 模板支持 template_options（mihomo_options 形状）：
        # 空 options 无损通过，非空 options 生效，无效 options 仍报错
        result = convert_request(
            {
                "content": VLESS_REALITY_URI,
                "template": "mihomo",
                "template_options": {},
            }
        )
        self.assertEqual(result["format"], "mihomo")
        result = convert_request(
            {
                "content": VLESS_REALITY_URI,
                "template": "mihomo",
                "template_options": {
                    "dns": {"domestic": ["223.5.5.5"]},
                },
            }
        )
        config = yaml.safe_load(result["config"])
        self.assertEqual(config["dns"]["direct-nameserver"], ["223.5.5.5"])
        with self.assertRaises(ValueError):
            convert_request(
                {
                    "content": VLESS_REALITY_URI,
                    "template": "mihomo",
                    "template_options": {"groups": ["不存在的组"]},
                }
            )

    def test_convert_request_mihomo_sub_requires_saved_profile(self):
        with self.assertRaisesRegex(ValueError, "保存方案"):
            convert_request({"content": TROJAN_URI, "template": "mihomo-sub"})


class RegistryCompatibilityTests(unittest.TestCase):
    def test_defaults_and_aliases_unchanged(self):
        self.assertEqual(DEFAULT_TEMPLATE_ID, "phone")
        with self.assertRaises(ValueError):
            resolve_template_id("open" + "wrt")
        self.assertEqual(resolve_template_id("phone"), "phone")
        self.assertEqual(template_format("phone"), "singbox")

    def test_mihomo_entries_registered(self):
        self.assertEqual(resolve_template_id("mihomo"), "mihomo")
        self.assertEqual(resolve_template_id("mihomo.yaml"), "mihomo")
        self.assertEqual(resolve_template_id("mihomo-sub"), "mihomo-sub")
        self.assertEqual(resolve_template_id("mihomo_sub.yaml"), "mihomo-sub")
        self.assertEqual(template_format("mihomo"), "mihomo")
        self.assertEqual(template_format("mihomo-sub"), "mihomo")
        formats = template_formats()
        self.assertEqual(formats["mihomo"], "mihomo")
        self.assertEqual(formats["phone"], "singbox")

    def test_every_template_file_reachable_by_alias(self):
        self.assertEqual(set(alias_file_map().values()), set(template_files()))


class ProviderTemplateTests(unittest.TestCase):
    def _template(self):
        path = PROJECT_ROOT / "templates" / "mihomo_sub.yaml"
        return yaml.safe_load(path.read_text(encoding="utf-8"))

    def test_multi_url_providers_use_endpoint_urls(self):
        endpoint_urls = [
            "https://sub.example/s/abcdefgh12345678/provider/1",
            "https://sub.example/s/abcdefgh12345678/provider/2",
        ]
        config, count = build_provider_config(self._template(), endpoint_urls)
        self.assertEqual(count, 2)
        providers = config["proxy-providers"]
        self.assertEqual(list(providers), ["sub1", "sub2"])
        self.assertEqual(providers["sub1"]["url"], endpoint_urls[0])
        self.assertEqual(providers["sub2"]["url"], endpoint_urls[1])
        assert_references_consistent(self, config)
        group_names = {item["name"] for item in config["proxy-groups"]}
        self.assertIn("sub1手动", group_names)
        self.assertIn("sub2手动", group_names)

    def test_single_url_provider(self):
        config, count = build_provider_config(
            self._template(), ["https://sub.example/s/abcdefgh12345678/provider/1"]
        )
        self.assertEqual(count, 1)
        self.assertEqual(list(config["proxy-providers"]), ["sub1"])
        assert_references_consistent(self, config)

    def test_provider_yaml_contains_only_proxies(self):
        text, count = convert_content_to_provider_yaml(
            "\n".join([VLESS_REALITY_URI, HY2_URI])
        )
        self.assertEqual(count, 2)
        data = yaml.safe_load(text)
        self.assertEqual(set(data), {"proxies"})
        names = [item["name"] for item in data["proxies"]]
        self.assertIn("日本-Reality", names)
        self.assertIn("美国-HY2", names)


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

API_HEADERS = {"Authorization": "Bearer test-secret"}
ORIGIN_URLS = ["https://panel-a.example/sub?token=aaa", "https://panel-b.example/sub?token=bbb"]
SOURCE_CONTENTS = {
    ORIGIN_URLS[0]: VLESS_REALITY_URI,
    ORIGIN_URLS[1]: TROJAN_URI,
}


def _entrypoint_with_store():
    entrypoint = worker.Default()
    entrypoint.env = types.SimpleNamespace(
        ASSETS=_WorkerAssets(),
        SUBSCRIPTIONS=_WorkerKV(),
        SUBSMITH_API_KEY="test-secret",
    )
    return entrypoint


async def _create_mihomo_sub_profile(entrypoint):
    created = await entrypoint.fetch(
        _WorkerRequest(
            "POST",
            "https://worker.example/api/subscriptions",
            API_HEADERS,
            json.dumps(
                {"name": "Multi", "urls": ORIGIN_URLS, "template": "mihomo-sub"}
            ),
        )
    )
    assert created.status == 201, created.body
    return json.loads(created.body)


class WorkerMihomoTests(unittest.IsolatedAsyncioTestCase):
    async def test_saved_mihomo_sub_profile_uses_endpoint_urls(self):
        entrypoint = _entrypoint_with_store()
        summary = await _create_mihomo_sub_profile(entrypoint)
        profile_id = summary["id"]

        response = await entrypoint.fetch(
            _WorkerRequest("GET", f"https://worker.example/s/{profile_id}")
        )
        self.assertEqual(response.status, 200)
        self.assertIn("text/yaml", response.headers["Content-Type"])
        config = yaml.safe_load(response.body)
        providers = config["proxy-providers"]
        self.assertEqual(
            providers["sub1"]["url"],
            f"https://worker.example/s/{profile_id}/provider/1",
        )
        self.assertEqual(
            providers["sub2"]["url"],
            f"https://worker.example/s/{profile_id}/provider/2",
        )
        # 源订阅地址（面板地址与 token）不得出现在客户端配置里
        self.assertNotIn("panel-a.example", response.body)
        self.assertNotIn("panel-b.example", response.body)
        self.assertNotIn("token=aaa", response.body)
        assert_references_consistent(self, config)

    async def test_provider_endpoint_returns_proxies_only_per_source(self):
        entrypoint = _entrypoint_with_store()
        summary = await _create_mihomo_sub_profile(entrypoint)
        profile_id = summary["id"]

        async def fake_fetch(url):
            return SOURCE_CONTENTS[url]

        with patch.object(worker, "_fetch_subscription", fake_fetch):
            first = await entrypoint.fetch(
                _WorkerRequest(
                    "GET", f"https://worker.example/s/{profile_id}/provider/1"
                )
            )
            second = await entrypoint.fetch(
                _WorkerRequest(
                    "GET", f"https://worker.example/s/{profile_id}/provider/2"
                )
            )
            missing = await entrypoint.fetch(
                _WorkerRequest(
                    "GET", f"https://worker.example/s/{profile_id}/provider/3"
                )
            )
        self.assertEqual(first.status, 200)
        first_data = yaml.safe_load(first.body)
        self.assertEqual(set(first_data), {"proxies"})
        self.assertEqual(
            [item["name"] for item in first_data["proxies"]], ["日本-Reality"]
        )
        second_data = yaml.safe_load(second.body)
        self.assertEqual(
            [item["name"] for item in second_data["proxies"]], ["香港-Trojan"]
        )
        self.assertEqual(missing.status, 404)

    async def test_mihomo_sub_profile_rejects_contents_source(self):
        entrypoint = _entrypoint_with_store()
        response = await entrypoint.fetch(
            _WorkerRequest(
                "POST",
                "https://worker.example/api/subscriptions",
                API_HEADERS,
                json.dumps(
                    {
                        "name": "Bad",
                        "contents": [TROJAN_URI],
                        "template": "mihomo-sub",
                    }
                ),
            )
        )
        self.assertEqual(response.status, 400)
        self.assertIn("mihomo-sub", json.loads(response.body)["error"])

    async def test_one_shot_mihomo_sub_requests_are_rejected(self):
        entrypoint = _entrypoint_with_store()
        post_response = await entrypoint.fetch(
            _WorkerRequest(
                "POST",
                "https://worker.example/api",
                API_HEADERS,
                json.dumps({"urls": ORIGIN_URLS, "template": "mihomo-sub"}),
            )
        )
        self.assertEqual(post_response.status, 400)
        self.assertIn("保存方案", json.loads(post_response.body)["error"])

        url = quote(ORIGIN_URLS[0], safe="")
        sub_response = await entrypoint.fetch(
            _WorkerRequest(
                "GET",
                f"https://worker.example/sub?url={url}&template=mihomo-sub",
                API_HEADERS,
            )
        )
        self.assertEqual(sub_response.status, 400)
        self.assertIn("保存方案", json.loads(sub_response.body)["error"])

    async def test_one_shot_mihomo_post_returns_yaml(self):
        entrypoint = _entrypoint_with_store()
        response = await entrypoint.fetch(
            _WorkerRequest(
                "POST",
                "https://worker.example/api",
                API_HEADERS,
                json.dumps({"content": TROJAN_URI, "template": "mihomo"}),
            )
        )
        self.assertEqual(response.status, 200)
        self.assertIn("text/yaml", response.headers["Content-Type"])
        config = yaml.safe_load(response.body)
        self.assertIn("香港-Trojan", [item["name"] for item in config["proxies"]])


class CliMihomoTests(unittest.TestCase):
    def test_cli_format_mihomo_writes_yaml(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "sub.txt"
            source.write_text(TROJAN_URI + "\n", encoding="utf-8")
            output = Path(tmp) / "out.yaml"
            completed = subprocess.run(
                [
                    sys.executable,
                    str(PROJECT_ROOT / "sub2singbox.py"),
                    str(source),
                    "--format",
                    "mihomo",
                    "-o",
                    str(output),
                ],
                capture_output=True,
                text=True,
                cwd=PROJECT_ROOT,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            config = yaml.safe_load(output.read_text(encoding="utf-8"))
            self.assertIn(
                "香港-Trojan", [item["name"] for item in config["proxies"]]
            )

    def test_cli_rejects_provider_template(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "sub.txt"
            source.write_text(TROJAN_URI + "\n", encoding="utf-8")
            completed = subprocess.run(
                [
                    sys.executable,
                    str(PROJECT_ROOT / "sub2singbox.py"),
                    str(source),
                    "--format",
                    "mihomo",
                    "-c",
                    str(PROJECT_ROOT / "templates" / "mihomo_sub.yaml"),
                ],
                capture_output=True,
                text=True,
                cwd=PROJECT_ROOT,
            )
            self.assertEqual(completed.returncode, 1)
            self.assertIn("部署端", completed.stderr)


if __name__ == "__main__":
    unittest.main()
