"""三期：mihomo 自定义制作（mihomo_options）、template_yaml 上传与接线测试。"""

import importlib
import json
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

from api.index import convert_request
from mihomo_options import apply_mihomo_options, get_mihomo_options
from sub2mihomo import load_custom_template_yaml, load_default_template
from subscription_lab import validate_profile

UUID = "123e4567-e89b-12d3-a456-426614174000"
VLESS_URI = (
    f"vless://{UUID}@jp.example.com:443?security=tls"
    f"&sni=jp.example.com#{quote('日本-VLESS')}"
)

CUSTOM_YAML = """proxies:
  - name: 直连
    type: direct
proxy-groups:
  - name: 默认代理
    type: select
    proxies: []
rules:
  - MATCH,默认代理
"""


def _provider_template():
    path = PROJECT_ROOT / "templates" / "mihomo_sub.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


class MihomoOptionsShapeTests(unittest.TestCase):
    def test_options_shape_and_group_kinds(self):
        options = get_mihomo_options(load_default_template())
        kinds = {item["name"]: item["kind"] for item in options["groups"]}
        self.assertEqual(kinds["默认代理"], "protected")
        self.assertEqual(kinds["手动选择"], "structural")
        self.assertEqual(kinds["日本手动"], "structural")
        self.assertEqual(kinds["Wallet"], "functional")
        required = {item["name"]: item["required"] for item in options["groups"]}
        self.assertTrue(required["默认代理"])
        self.assertFalse(required["Wallet"])
        self.assertIn("cn_domain", [item["name"] for item in options["rule_providers"]])
        current = options["dns"]["current"]
        # current 的国际名单去掉 #默认代理 后缀展示
        self.assertEqual(
            current["international"],
            ["https://1.1.1.1/dns-query", "https://8.8.8.8/dns-query"],
        )
        self.assertEqual(
            current["domestic"],
            ["https://dns.alidns.com/dns-query", "https://doh.pub/dns-query"],
        )
        preset_servers = {
            item["server"]
            for category in options["dns"]["presets"].values()
            for item in category
        }
        self.assertIn("223.5.5.5", preset_servers)
        self.assertIn("https://8.8.8.8/dns-query", preset_servers)

    def test_provider_template_groups_are_structural(self):
        options = get_mihomo_options(_provider_template())
        kinds = {item["name"]: item["kind"] for item in options["groups"]}
        self.assertEqual(kinds["订阅手动"], "structural")
        self.assertEqual(kinds["订阅自动"], "structural")
        self.assertEqual(kinds["全部手动选择"], "structural")


class MihomoDnsOptionsTests(unittest.TestCase):
    def setUp(self):
        self.template = load_default_template()

    def test_dns_slots_mapping_and_suffix(self):
        result = apply_mihomo_options(
            self.template,
            {
                "dns": {
                    "domestic": ["223.5.5.5", "https://doh.pub/dns-query"],
                    "international": ["1.1.1.1"],
                }
            },
        )
        dns = result["dns"]
        self.assertEqual(
            dns["direct-nameserver"], ["223.5.5.5", "https://doh.pub/dns-query"]
        )
        self.assertEqual(dns["proxy-server-nameserver"], dns["direct-nameserver"])
        self.assertEqual(dns["nameserver"], ["1.1.1.1#默认代理"])
        self.assertEqual(dns["fallback"], ["1.1.1.1#默认代理"])
        policy = dns["nameserver-policy"]
        domestic_keys = [
            key
            for key in policy
            if "cn_domain" in key.split("rule-set:")[-1].split(",")
        ]
        self.assertEqual(len(domestic_keys), 1)
        self.assertEqual(
            policy[domestic_keys[0]], ["223.5.5.5", "https://doh.pub/dns-query"]
        )
        self.assertEqual(policy["rule-set:fakeipfilter_!cn"], ["1.1.1.1#默认代理"])
        # default-nameserver 不动
        self.assertEqual(
            dns["default-nameserver"], self.template["dns"]["default-nameserver"]
        )

    def test_empty_category_keeps_template_values(self):
        result = apply_mihomo_options(
            self.template, {"dns": {"domestic": ["223.5.5.5"]}}
        )
        self.assertEqual(
            result["dns"]["nameserver"], self.template["dns"]["nameserver"]
        )
        self.assertEqual(
            result["dns"]["fallback"], self.template["dns"]["fallback"]
        )

    def test_custom_dns_entries(self):
        result = apply_mihomo_options(
            self.template,
            {
                "dns": {
                    "custom": [
                        {
                            "category": "international",
                            "server": "https://dns.example.com/dns-query",
                        },
                        {"category": "domestic", "server": "223.6.6.6"},
                    ]
                }
            },
        )
        self.assertEqual(
            result["dns"]["nameserver"],
            ["https://dns.example.com/dns-query#默认代理"],
        )
        self.assertEqual(result["dns"]["direct-nameserver"], ["223.6.6.6"])

    def test_custom_dns_validation(self):
        bad_options = [
            {"dns": {"custom": [{"category": "domestic", "server": "not-an-ip"}]}},
            {"dns": {"custom": [{"category": "domestic", "server": "http://x.example/dns-query"}]}},
            {"dns": {"custom": [{"category": "other", "server": "1.2.3.4"}]}},
            {"dns": {"custom": [{"category": "domestic"}]}},
            {"dns": {"domestic": ["https://unknown.example/dns-query"]}},
            {"dns": {"domestic": "223.5.5.5"}},
        ]
        for options in bad_options:
            with self.subTest(options=options):
                with self.assertRaises(ValueError):
                    apply_mihomo_options(self.template, options)

    def test_dns_per_category_limit(self):
        with self.assertRaises(ValueError):
            apply_mihomo_options(
                self.template,
                {
                    "dns": {
                        "domestic": ["223.5.5.5", "119.29.29.29"],
                        "custom": [
                            {"category": "domestic", "server": "223.6.6.6"}
                        ],
                    }
                },
            )

    def test_ipv6_and_enhanced_mode(self):
        result = apply_mihomo_options(
            self.template, {"dns": {"ipv6": True, "enhanced_mode": "redir-host"}}
        )
        self.assertIs(result["dns"]["ipv6"], True)
        self.assertEqual(result["dns"]["enhanced-mode"], "redir-host")
        with self.assertRaises(ValueError):
            apply_mihomo_options(self.template, {"dns": {"ipv6": "yes"}})
        with self.assertRaises(ValueError):
            apply_mihomo_options(self.template, {"dns": {"enhanced_mode": "tun"}})


class MihomoCascadeTests(unittest.TestCase):
    def setUp(self):
        self.template = load_default_template()
        self.options = get_mihomo_options(self.template)

    def _keep_groups(self, *removed):
        return [
            item["name"]
            for item in self.options["groups"]
            if item["name"] not in removed
        ]

    def _keep_providers(self, *removed):
        return [
            item["name"]
            for item in self.options["rule_providers"]
            if item["name"] not in removed
        ]

    def test_group_cascade_removes_members_and_rules(self):
        result = apply_mihomo_options(
            self.template, {"groups": self._keep_groups("Wallet")}
        )
        names = [item["name"] for item in result["proxy-groups"]]
        self.assertNotIn("Wallet", names)
        for group in result["proxy-groups"]:
            self.assertNotIn("Wallet", group.get("proxies") or [])
        for rule in result["rules"]:
            self.assertFalse(rule.rstrip(",no-resolve").endswith(",Wallet"), rule)

    def test_provider_cascade_removes_rules_policy_and_dns_refs(self):
        result = apply_mihomo_options(
            self.template,
            {"rule_providers": self._keep_providers("cn_domain", "cn_ip")},
        )
        self.assertNotIn("cn_domain", result["rule-providers"])
        for rule in result["rules"]:
            self.assertFalse(rule.startswith("RULE-SET,cn_domain"), rule)
            self.assertFalse(rule.startswith("RULE-SET,cn_ip"), rule)
        policy = result["dns"]["nameserver-policy"]
        for key in policy:
            items = key.split("rule-set:")[-1].split(",")
            self.assertNotIn("cn_domain", items)
        self.assertNotIn("rule-set:cn_domain", result["dns"]["fake-ip-filter"])
        self.assertNotIn("cn_ip", result["tun"]["route-exclude-address-set"])

    def test_protected_and_structural_groups_cannot_be_removed(self):
        for name in ("默认代理", "手动选择", "日本自动"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, "不能关闭"):
                    apply_mihomo_options(
                        self.template, {"groups": self._keep_groups(name)}
                    )

    def test_unknown_names_rejected(self):
        with self.assertRaises(ValueError):
            apply_mihomo_options(self.template, {"groups": ["不存在"]})
        with self.assertRaises(ValueError):
            apply_mihomo_options(self.template, {"rule_providers": ["不存在"]})
        with self.assertRaises(ValueError):
            apply_mihomo_options(self.template, {"groups": "Wallet"})

    def test_integrity_check_rejects_dangling_template(self):
        broken = {
            "proxies": [{"name": "直连", "type": "direct"}],
            "proxy-groups": [
                {
                    "name": "默认代理",
                    "type": "select",
                    "proxies": ["直连", "不存在的组"],
                }
            ],
            "rules": ["MATCH,默认代理"],
        }
        with self.assertRaisesRegex(ValueError, "引用校验失败"):
            apply_mihomo_options(broken, {})

    def test_empty_options_preserve_template(self):
        result = apply_mihomo_options(self.template, {})
        self.assertEqual(result["dns"], self.template["dns"])
        self.assertEqual(
            [item["name"] for item in result["proxy-groups"]],
            [item["name"] for item in self.template["proxy-groups"]],
        )
        self.assertEqual(result["rules"], self.template["rules"])

    def test_provider_template_accepts_options(self):
        template = _provider_template()
        options = get_mihomo_options(template)
        keep = [
            item["name"] for item in options["groups"] if item["name"] != "Wallet"
        ]
        result = apply_mihomo_options(
            template,
            {"groups": keep, "dns": {"international": ["8.8.8.8"]}},
        )
        self.assertNotIn(
            "Wallet", [item["name"] for item in result["proxy-groups"]]
        )
        self.assertEqual(result["dns"]["nameserver"], ["8.8.8.8#默认代理"])


class MihomoAddRuleProvidersTests(unittest.TestCase):
    def setUp(self):
        self.template = load_default_template()
        self.options = get_mihomo_options(self.template)

    def _keep_groups(self, *removed):
        return [
            item["name"]
            for item in self.options["groups"]
            if item["name"] not in removed
        ]

    def _keep_providers(self, *removed):
        return [
            item["name"]
            for item in self.options["rule_providers"]
            if item["name"] not in removed
        ]

    def _addition(self, **overrides):
        item = {
            "name": "my_rules",
            "url": "https://example.com/rules/my.yaml",
            "behavior": "domain",
            "format": "yaml",
            "target": "YouTube",
        }
        item.update(overrides)
        return item

    def test_add_one_provider_shape_and_rule_position(self):
        result = apply_mihomo_options(
            self.template, {"add_rule_providers": [self._addition()]}
        )
        provider = result["rule-providers"]["my_rules"]
        self.assertEqual(
            provider,
            {
                "type": "http",
                "interval": 86400,
                "behavior": "domain",
                "format": "yaml",
                "url": "https://example.com/rules/my.yaml",
            },
        )
        self.assertNotIn("path", provider)
        rules = result["rules"]
        cn_index = rules.index("RULE-SET,cn_domain,直连")
        self.assertEqual(rules[cn_index - 1], "RULE-SET,my_rules,YouTube")
        self.assertEqual(len(rules), len(self.template["rules"]) + 1)

    def test_add_multiple_providers_keep_order(self):
        result = apply_mihomo_options(
            self.template,
            {
                "add_rule_providers": [
                    self._addition(),
                    self._addition(
                        name="my_ips",
                        url="https://example.com/rules/ips.mrs",
                        behavior="ipcidr",
                        format="mrs",
                        target="Telegram",
                    ),
                ]
            },
        )
        rules = result["rules"]
        cn_index = rules.index("RULE-SET,cn_domain,直连")
        self.assertEqual(
            rules[cn_index - 2 : cn_index],
            ["RULE-SET,my_rules,YouTube", "RULE-SET,my_ips,Telegram"],
        )
        self.assertEqual(result["rule-providers"]["my_ips"]["behavior"], "ipcidr")
        self.assertEqual(result["rule-providers"]["my_ips"]["format"], "mrs")

    def test_add_rejects_duplicate_names(self):
        with self.assertRaisesRegex(ValueError, "已存在"):
            apply_mihomo_options(
                self.template,
                {"add_rule_providers": [self._addition(name="cn_domain")]},
            )
        with self.assertRaisesRegex(ValueError, "已存在"):
            apply_mihomo_options(
                self.template,
                {
                    "add_rule_providers": [
                        self._addition(),
                        self._addition(url="https://example.com/other.yaml"),
                    ]
                },
            )

    def test_add_rejects_invalid_fields(self):
        bad_items = [
            self._addition(name=""),
            self._addition(name="  "),
            self._addition(url=""),
            self._addition(url="ftp://example.com/rules.yaml"),
            self._addition(url="example.com/rules.yaml"),
            self._addition(behavior="domainset"),
            self._addition(format="srs"),
            self._addition(target="不存在的组"),
        ]
        for item in bad_items:
            with self.subTest(item=item):
                with self.assertRaises(ValueError):
                    apply_mihomo_options(
                        self.template, {"add_rule_providers": [item]}
                    )
        with self.assertRaises(ValueError):
            apply_mihomo_options(self.template, {"add_rule_providers": "my_rules"})
        with self.assertRaises(ValueError):
            apply_mihomo_options(self.template, {"add_rule_providers": ["my_rules"]})

    def test_add_with_group_pruning(self):
        # target 被剪除 → 报错（按剪除后的最终组集合校验）
        with self.assertRaisesRegex(ValueError, "目标组不存在"):
            apply_mihomo_options(
                self.template,
                {
                    "groups": self._keep_groups("Wallet"),
                    "add_rule_providers": [self._addition(target="Wallet")],
                },
            )
        # target 保留时可叠加剪除，且新增 provider 不被 keep-list 剪掉
        result = apply_mihomo_options(
            self.template,
            {
                "groups": self._keep_groups("Wallet"),
                "rule_providers": self._keep_providers("telegram_ip"),
                "add_rule_providers": [self._addition()],
            },
        )
        self.assertNotIn("Wallet", [g["name"] for g in result["proxy-groups"]])
        self.assertNotIn("telegram_ip", result["rule-providers"])
        self.assertIn("my_rules", result["rule-providers"])
        self.assertIn("RULE-SET,my_rules,YouTube", result["rules"])

    def test_add_without_tail_fallback_appends_at_end(self):
        template = {
            "proxies": [{"name": "直连", "type": "direct"}],
            "proxy-groups": [
                {"name": "默认代理", "type": "select", "proxies": ["直连"]}
            ],
            "rule-providers": {},
            "rules": ["DOMAIN,example.com,默认代理"],
        }
        result = apply_mihomo_options(
            template,
            {"add_rule_providers": [self._addition(target="默认代理")]},
        )
        self.assertEqual(
            result["rules"],
            ["DOMAIN,example.com,默认代理", "RULE-SET,my_rules,默认代理"],
        )

    def test_add_inserts_before_geoip_fallback(self):
        template = {
            "proxies": [{"name": "直连", "type": "direct"}],
            "proxy-groups": [
                {"name": "默认代理", "type": "select", "proxies": ["直连"]}
            ],
            "rule-providers": {},
            "rules": ["GEOIP,CN,直连", "MATCH,默认代理"],
        }
        result = apply_mihomo_options(
            template,
            {"add_rule_providers": [self._addition(target="默认代理")]},
        )
        self.assertEqual(
            result["rules"],
            ["RULE-SET,my_rules,默认代理", "GEOIP,CN,直连", "MATCH,默认代理"],
        )

    def test_no_additions_matches_previous_behavior(self):
        baseline = apply_mihomo_options(self.template, {})
        with_empty = apply_mihomo_options(
            self.template, {"add_rule_providers": []}
        )
        self.assertEqual(with_empty, baseline)
        self.assertEqual(with_empty["rules"], self.template["rules"])
        self.assertEqual(
            set(with_empty["rule-providers"]), set(self.template["rule-providers"])
        )


class TemplateYamlTests(unittest.TestCase):
    def test_load_custom_template_yaml(self):
        parsed = load_custom_template_yaml(CUSTOM_YAML)
        self.assertEqual(parsed["proxy-groups"][0]["name"], "默认代理")
        for bad in (
            "- 1\n- 2\n",
            "proxies: {}\n",
            "proxies: [1]\n",
            "proxy-groups: x\n",
            "a: [",
            42,
            "x" * (2 * 1024 * 1024 + 1),
        ):
            with self.subTest(bad=str(bad)[:30]):
                with self.assertRaises(ValueError):
                    load_custom_template_yaml(bad)

    def test_convert_request_with_template_yaml(self):
        result = convert_request(
            {"content": VLESS_URI, "template_yaml": CUSTOM_YAML}
        )
        self.assertEqual(result["format"], "mihomo")
        self.assertEqual(result["node_count"], 1)
        config = yaml.safe_load(result["config"])
        names = [item["name"] for item in config["proxies"]]
        self.assertIn("日本-VLESS", names)

    def test_convert_request_template_yaml_without_proxies(self):
        result = convert_request(
            {
                "content": VLESS_URI,
                "template_yaml": "proxy-groups: []\nrules: []\n",
            }
        )
        config = yaml.safe_load(result["config"])
        self.assertIn("日本-VLESS", [item["name"] for item in config["proxies"]])

    def test_template_yaml_mutual_exclusion(self):
        with self.assertRaises(ValueError):
            convert_request(
                {
                    "content": VLESS_URI,
                    "template_yaml": CUSTOM_YAML,
                    "template": "mihomo",
                }
            )
        with self.assertRaises(ValueError):
            convert_request(
                {
                    "content": VLESS_URI,
                    "template_yaml": CUSTOM_YAML,
                    "template_json": {"outbounds": []},
                }
            )
        with self.assertRaises(ValueError):
            convert_request(
                {
                    "content": VLESS_URI,
                    "template_yaml": CUSTOM_YAML,
                    "template_options": {},
                }
            )

    def test_validate_profile_stores_template_yaml(self):
        profile = validate_profile(
            {
                "name": "yaml 方案",
                "contents": [VLESS_URI],
                "template_yaml": CUSTOM_YAML,
            }
        )
        self.assertEqual(profile["template_yaml"], CUSTOM_YAML)
        with self.assertRaises(ValueError):
            validate_profile(
                {
                    "name": "冲突",
                    "contents": [VLESS_URI],
                    "template_yaml": CUSTOM_YAML,
                    "template_options": {},
                }
            )
        with self.assertRaises(ValueError):
            validate_profile(
                {
                    "name": "坏 yaml",
                    "contents": [VLESS_URI],
                    "template_yaml": "proxies: {}",
                }
            )


# --- worker 层（harness 与 tests/test_mihomo.py 相同） ---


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

API_HEADERS = {"Authorization": "Bearer test-secret"}


def _entrypoint_with_store():
    entrypoint = worker.Default()
    entrypoint.env = types.SimpleNamespace(
        ASSETS=_WorkerAssets(),
        SUBSCRIPTIONS=_WorkerKV(),
        SUBSMITH_API_KEY="test-secret",
    )
    return entrypoint


class WorkerPhase3Tests(unittest.IsolatedAsyncioTestCase):
    async def _create_profile(self, entrypoint, payload):
        response = await entrypoint.fetch(
            _WorkerRequest(
                "POST",
                "https://worker.example/api/subscriptions",
                API_HEADERS,
                json.dumps(payload),
            )
        )
        self.assertEqual(response.status, 201, response.body)
        return json.loads(response.body)

    async def test_options_endpoint_returns_mihomo_shape(self):
        entrypoint = _entrypoint_with_store()
        response = await entrypoint.fetch(
            _WorkerRequest(
                "GET",
                "https://worker.example/api/options?template=mihomo",
                API_HEADERS,
            )
        )
        self.assertEqual(response.status, 200)
        data = json.loads(response.body)
        self.assertEqual(data["format"], "mihomo")
        kinds = {item["name"]: item["kind"] for item in data["groups"]}
        self.assertEqual(kinds["默认代理"], "protected")
        self.assertIn("rule_providers", data)
        self.assertIn("presets", data["dns"])
        self.assertIn("current", data["dns"])

    async def test_one_shot_post_applies_mihomo_options(self):
        entrypoint = _entrypoint_with_store()
        response = await entrypoint.fetch(
            _WorkerRequest(
                "POST",
                "https://worker.example/api",
                API_HEADERS,
                json.dumps(
                    {
                        "content": VLESS_URI,
                        "template": "mihomo",
                        "template_options": {
                            "dns": {"domestic": ["223.5.5.5"]}
                        },
                    }
                ),
            )
        )
        self.assertEqual(response.status, 200, response.body)
        config = yaml.safe_load(response.body)
        self.assertEqual(config["dns"]["direct-nameserver"], ["223.5.5.5"])

    async def test_one_shot_post_accepts_template_yaml(self):
        entrypoint = _entrypoint_with_store()
        response = await entrypoint.fetch(
            _WorkerRequest(
                "POST",
                "https://worker.example/api",
                API_HEADERS,
                json.dumps({"content": VLESS_URI, "template_yaml": CUSTOM_YAML}),
            )
        )
        self.assertEqual(response.status, 200, response.body)
        config = yaml.safe_load(response.body)
        self.assertIn(
            "日本-VLESS", [item["name"] for item in config["proxies"]]
        )

    async def test_saved_mihomo_profile_applies_options_on_pull(self):
        entrypoint = _entrypoint_with_store()
        summary = await self._create_profile(
            entrypoint,
            {
                "name": "mihomo 自定义",
                "contents": [VLESS_URI],
                "template": "mihomo",
                "template_options": {"dns": {"international": ["8.8.8.8"]}},
            },
        )
        self.assertTrue(summary["has_template_options"])
        response = await entrypoint.fetch(
            _WorkerRequest(
                "GET", f"https://worker.example/s/{summary['id']}"
            )
        )
        self.assertEqual(response.status, 200)
        config = yaml.safe_load(response.body)
        self.assertEqual(config["dns"]["nameserver"], ["8.8.8.8#默认代理"])

    async def test_saved_template_yaml_profile_pulls_as_mihomo(self):
        entrypoint = _entrypoint_with_store()
        summary = await self._create_profile(
            entrypoint,
            {
                "name": "yaml 模板方案",
                "contents": [VLESS_URI],
                "template_yaml": CUSTOM_YAML,
            },
        )
        self.assertEqual(summary["custom_template_format"], "yaml")
        response = await entrypoint.fetch(
            _WorkerRequest(
                "GET", f"https://worker.example/s/{summary['id']}"
            )
        )
        self.assertEqual(response.status, 200)
        self.assertIn("text/yaml", response.headers["Content-Type"])
        config = yaml.safe_load(response.body)
        self.assertIn(
            "日本-VLESS", [item["name"] for item in config["proxies"]]
        )

    async def test_saved_mihomo_sub_profile_applies_options(self):
        entrypoint = _entrypoint_with_store()
        summary = await self._create_profile(
            entrypoint,
            {
                "name": "sub 自定义",
                "urls": ["https://panel.example/sub?token=x"],
                "template": "mihomo-sub",
                "template_options": {"dns": {"domestic": ["119.29.29.29"]}},
            },
        )
        response = await entrypoint.fetch(
            _WorkerRequest(
                "GET", f"https://worker.example/s/{summary['id']}"
            )
        )
        self.assertEqual(response.status, 200, response.body)
        config = yaml.safe_load(response.body)
        self.assertEqual(config["dns"]["direct-nameserver"], ["119.29.29.29"])
        self.assertEqual(
            config["proxy-providers"]["sub1"]["url"],
            f"https://worker.example/s/{summary['id']}/provider/1",
        )


if __name__ == "__main__":
    unittest.main()
