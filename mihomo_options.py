#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mihomo 模板的自定义制作选项（三期）。

与 template_options.py（sing-box 侧）并列：get_mihomo_options 从模板提取
可调项供 /api/options 返回；apply_mihomo_options 把用户选项应用到模板
字典，返回新字典（不改入参）。语义与 sing-box 侧的差异：

- groups / rule_providers 是 keep-list：出现即表示「只保留这些」，缺省
  （键不存在）表示全部保留。结构组（转换时按名填充的手动/自动/地区组，
  以及带 use / include-all* 的订阅组）与「默认代理」不可关闭，keep-list
  漏掉它们直接报错，不静默补回。
- 关闭组/规则集做级联剪除：组从其它组的 proxies 成员与 rules 目标中
  移除；规则集从 RULE-SET rules、nameserver-policy 键、dns 段其它
  rule-set 引用与 tun.route-exclude-address-set 中移除。剪除后做完整性
  自检，引用悬空则报错不产出。
- DNS 按类别（国内/国际）改写槽位：国内写 direct-nameserver、
  proxy-server-nameserver 与 nameserver-policy 中含 cn_domain 的键；
  国际写 nameserver、fallback 与含 fakeipfilter_!cn 的键，写入时自动
  补 `#默认代理` 后缀（经默认代理组解析）；default-nameserver 不动。
  某类名单为空则该类槽位保留模板原值。每类（预置＋自定义合计）≤2。
- add_rule_providers 可新增模板里没有的规则集：条目
  {name, url, behavior, format, target}，provider 按模板同形构造
  （http / interval 86400、无 path），并生成 RULE-SET 规则插入到尾部
  兜底类规则（cn_domain / cn_ip / GEOIP / MATCH）之前。校验与剪除在
  添加之前完成，target 必须存在于剪除后的最终组集合。
"""

import copy
import ipaddress
import urllib.parse

from sub2mihomo import (
    ALL_PROVIDERS_TOKEN,
    BUILTIN_TARGETS,
    PROVIDER_GROUPS_TOKEN,
    _REGIONAL_AUTO,
    _REGIONAL_MANUAL,
    _rule_target,
)

MAX_DNS_SERVERS_PER_CATEGORY = 2
INTERNATIONAL_SUFFIX = "#默认代理"
PROTECTED_GROUP_NAMES = frozenset({"默认代理"})
# 转换层按名填充的组：成员由节点注入决定，用户关不掉。
_NAME_FILLED_GROUPS = frozenset(
    {"手动选择", "自动选择", *_REGIONAL_MANUAL, *_REGIONAL_AUTO}
)

DNS_PRESETS = {
    "domestic": [
        {"name": "阿里云 DNS（DoH）", "server": "https://dns.alidns.com/dns-query"},
        {"name": "腾讯 DNSPod（DoH）", "server": "https://doh.pub/dns-query"},
        {"name": "阿里云 DNS（UDP）", "server": "223.5.5.5"},
        {"name": "腾讯 DNSPod（UDP）", "server": "119.29.29.29"},
    ],
    "international": [
        {"name": "Cloudflare（DoH）", "server": "https://1.1.1.1/dns-query"},
        {"name": "Google（DoH）", "server": "https://8.8.8.8/dns-query"},
        {"name": "Cloudflare（UDP）", "server": "1.1.1.1"},
        {"name": "Google（UDP）", "server": "8.8.8.8"},
    ],
}
_DNS_CATEGORIES = ("domestic", "international")
_ENHANCED_MODES = ("fake-ip", "redir-host")
_PROVIDER_BEHAVIORS = ("domain", "ipcidr", "classical")
_PROVIDER_FORMATS = ("yaml", "text", "mrs")
# 尾部兜底类规则：新增 RULE-SET 规则整体插入到首个这类规则之前。
_TAIL_FALLBACK_PROVIDERS = ("cn_domain", "cn_ip")
_TAIL_FALLBACK_TYPES = ("GEOIP", "MATCH")


def _group_kind(group):
    """返回 protected / structural / functional。"""
    name = group.get("name")
    if name in PROTECTED_GROUP_NAMES:
        return "protected"
    if name in _NAME_FILLED_GROUPS:
        return "structural"
    if (
        group.get("use")
        or group.get("include-all")
        or group.get("include-all-proxies")
        or group.get("include-all-providers")
    ):
        return "structural"
    return "functional"


def _strip_dns_suffix(server):
    return server.split("#", 1)[0]


def get_mihomo_options(template):
    """提取 /api/options 的 mihomo 形状（不含 format/template 键，端点补）。"""
    if not isinstance(template, dict):
        raise ValueError("mihomo 模板必须是对象")
    groups = []
    for group in template.get("proxy-groups") or []:
        if not isinstance(group, dict) or not isinstance(group.get("name"), str):
            continue
        kind = _group_kind(group)
        groups.append(
            {
                "name": group["name"],
                "type": group.get("type", ""),
                "kind": kind,
                "required": kind != "functional",
            }
        )
    rule_providers = []
    for name, item in (template.get("rule-providers") or {}).items():
        entry = {"name": name}
        if isinstance(item, dict):
            entry["behavior"] = item.get("behavior", "")
            entry["format"] = item.get("format", "")
        rule_providers.append(entry)
    dns = template.get("dns") or {}
    current = {
        "domestic": list(dns.get("direct-nameserver") or []),
        "international": [
            _strip_dns_suffix(server)
            for server in dns.get("nameserver") or []
            if isinstance(server, str)
        ],
        "ipv6": bool(dns.get("ipv6", False)),
        "enhanced_mode": dns.get("enhanced-mode", "fake-ip"),
    }
    return {
        "groups": groups,
        "rule_providers": rule_providers,
        "dns": {"presets": copy.deepcopy(DNS_PRESETS), "current": current},
    }


def _validate_dns_server(value, label):
    """校验一个 DNS 服务器条目，返回去掉 # 后缀的规范值。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} 必须是服务器地址字符串")
    server = value.strip()
    if server.startswith("https://"):
        parsed = urllib.parse.urlsplit(server)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError(f"{label} 不是合法的 DoH 地址：{server}")
        return _strip_dns_suffix(server)
    candidate = _strip_dns_suffix(server)
    try:
        ipaddress.ip_address(candidate)
    except ValueError:
        raise ValueError(
            f"{label} 必须是 https:// DoH 地址或 IP 地址：{server}"
        ) from None
    return candidate


def _resolve_dns_category(dns_options, category):
    """合并某类预置多选与自定义条目，返回去重后的服务器列表（可为空）。"""
    preset_servers = {item["server"] for item in DNS_PRESETS[category]}
    servers = []
    selected = dns_options.get(category)
    if selected is not None:
        if not isinstance(selected, list):
            raise ValueError(f"dns.{category} 必须是数组")
        for value in selected:
            server = _validate_dns_server(value, f"dns.{category} 条目")
            if server not in preset_servers:
                raise ValueError(
                    f"dns.{category} 包含未知服务器：{server}"
                    "（预置之外的地址请通过 dns.custom 添加）"
                )
            if server not in servers:
                servers.append(server)
    custom = dns_options.get("custom")
    if custom is not None:
        if not isinstance(custom, list):
            raise ValueError("dns.custom 必须是数组")
        for item in custom:
            if not isinstance(item, dict):
                raise ValueError("dns.custom 条目必须是对象")
            item_category = item.get("category")
            if item_category not in _DNS_CATEGORIES:
                raise ValueError("dns.custom 条目的 category 必须是 domestic 或 international")
            if item_category != category:
                continue
            server = _validate_dns_server(item.get("server"), "dns.custom 条目")
            if server not in servers:
                servers.append(server)
    if len(servers) > MAX_DNS_SERVERS_PER_CATEGORY:
        raise ValueError(
            f"每类 DNS 最多 {MAX_DNS_SERVERS_PER_CATEGORY} 项，"
            f"dns.{category} 当前 {len(servers)} 项"
        )
    return servers


def _policy_key_items(key):
    """拆 nameserver-policy 的键为规则集名列表（剥 rule-set: 前缀）。"""
    items = [part.strip() for part in str(key).split(",") if part.strip()]
    if items and items[0].startswith("rule-set:"):
        items[0] = items[0][len("rule-set:"):]
    return items


def _rewrite_policy(dns, token, values):
    policy = dns.get("nameserver-policy")
    if not isinstance(policy, dict):
        return
    for key in list(policy):
        if token in _policy_key_items(key):
            policy[key] = list(values)


def _prune_rule_set_refs(value, removed):
    """递归剪除结构中对已移除规则集的引用（dns 段专用）。

    - 列表中的 "rule-set:a,b" 字符串逐项过滤，过滤后为空则整项删除；
    - 字典键若以 "rule-set:" 开头（nameserver-policy 的键）同样逐项
      过滤，为空则删键。返回剪除后的新值（容器就地重建）。
    """
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if isinstance(key, str) and key.startswith("rule-set:"):
                kept = [
                    name
                    for name in _policy_key_items(key)
                    if name not in removed
                ]
                if not kept:
                    continue
                result["rule-set:" + ",".join(kept)] = _prune_rule_set_refs(
                    item, removed
                )
            else:
                result[key] = _prune_rule_set_refs(item, removed)
        return result
    if isinstance(value, list):
        result = []
        for item in value:
            if isinstance(item, str) and item.startswith("rule-set:"):
                kept = [
                    name
                    for name in _policy_key_items(item)
                    if name not in removed
                ]
                if kept:
                    result.append("rule-set:" + ",".join(kept))
                continue
            result.append(_prune_rule_set_refs(item, removed))
        return result
    return value


def _rule_references_removed_provider(rule, removed):
    if not isinstance(rule, str):
        return False
    parts = rule.split(",")
    return (
        len(parts) > 1
        and parts[0].strip() == "RULE-SET"
        and parts[1].strip() in removed
    )


def _logical_rule_target(rule):
    """AND/OR/NOT 逻辑规则的目标是最后一个逗号段。"""
    if isinstance(rule, str) and rule.split(",", 1)[0].strip() in ("AND", "OR", "NOT"):
        return rule.rsplit(",", 1)[-1].strip()
    return None


def _check_integrity(config):
    """剪除后完整性自检：组/规则引用不得悬空，不过则报错不产出。"""
    problems = []
    proxy_names = {
        item.get("name")
        for item in config.get("proxies") or []
        if isinstance(item, dict)
    }
    groups = [
        item
        for item in config.get("proxy-groups") or []
        if isinstance(item, dict)
    ]
    group_names = {item.get("name") for item in groups}
    provider_names = set((config.get("rule-providers") or {}).keys())
    proxy_provider_names = set((config.get("proxy-providers") or {}).keys())
    known_targets = proxy_names | group_names | BUILTIN_TARGETS

    for group in groups:
        for member in group.get("proxies") or []:
            if member == PROVIDER_GROUPS_TOKEN:
                continue
            if member not in known_targets:
                problems.append(f"策略组 {group.get('name')} 引用了不存在的成员 {member}")
        for used in group.get("use") or []:
            if used != ALL_PROVIDERS_TOKEN and used not in proxy_provider_names:
                problems.append(f"策略组 {group.get('name')} 引用了不存在的订阅源 {used}")

    for rule in config.get("rules") or []:
        if not isinstance(rule, str):
            continue
        parts = rule.split(",")
        if parts[0].strip() == "RULE-SET" and len(parts) > 1:
            if parts[1].strip() not in provider_names:
                problems.append(f"规则引用了不存在的规则集 {parts[1].strip()}")
        _index, target = _rule_target(rule)
        if target is None:
            target = _logical_rule_target(rule)
        if target and target not in known_targets:
            problems.append(f"规则 {rule} 的目标 {target} 不存在")

    def _scan_rule_set_refs(value, where):
        if isinstance(value, dict):
            for key, item in value.items():
                if isinstance(key, str) and key.startswith("rule-set:"):
                    for name in _policy_key_items(key):
                        if name not in provider_names:
                            problems.append(f"{where} 引用了不存在的规则集 {name}")
                _scan_rule_set_refs(item, where)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str) and item.startswith("rule-set:"):
                    for name in _policy_key_items(item):
                        if name not in provider_names:
                            problems.append(f"{where} 引用了不存在的规则集 {name}")
                else:
                    _scan_rule_set_refs(item, where)

    _scan_rule_set_refs(config.get("dns"), "dns")
    tun = config.get("tun") or {}
    for name in tun.get("route-exclude-address-set") or []:
        if name not in provider_names:
            problems.append(f"tun.route-exclude-address-set 引用了不存在的规则集 {name}")

    if problems:
        raise ValueError("配置引用校验失败：" + "；".join(sorted(set(problems))))


def _is_tail_fallback_rule(rule):
    """是否为尾部兜底类规则（cn_domain / cn_ip / GEOIP / MATCH）。"""
    if not isinstance(rule, str):
        return False
    parts = [part.strip() for part in rule.split(",")]
    if not parts:
        return False
    if parts[0] in _TAIL_FALLBACK_TYPES:
        return True
    return (
        parts[0] == "RULE-SET"
        and len(parts) > 1
        and parts[1] in _TAIL_FALLBACK_PROVIDERS
    )


def _apply_add_rule_providers(result, additions):
    """校验并写入 add_rule_providers：新增 provider 与 RULE-SET 规则。

    在剪除与 DNS 处理之后调用，target 按剪除后的最终组集合校验；
    引用完整性由调用方随后的 _check_integrity 统一自检。
    """
    if not isinstance(additions, list):
        raise ValueError("add_rule_providers 必须是数组")
    providers = result.get("rule-providers")
    if not isinstance(providers, dict):
        providers = {}
        result["rule-providers"] = providers
    final_group_names = {
        item["name"]
        for item in result.get("proxy-groups") or []
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    }
    new_rules = []
    for item in additions:
        if not isinstance(item, dict):
            raise ValueError("add_rule_providers 条目必须是对象")
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("新增规则集名称不能为空")
        name = name.strip()
        if "," in name:
            raise ValueError(f"新增规则集名称不能包含逗号：{name}")
        if name in providers:
            raise ValueError(f"规则集名称已存在：{name}")
        url = item.get("url")
        if not isinstance(url, str) or not url.strip():
            raise ValueError(f"新增规则集 {name} 的链接不能为空")
        url = url.strip()
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"新增规则集 {name} 的链接必须是 http/https 地址：{url}")
        behavior = item.get("behavior")
        if behavior not in _PROVIDER_BEHAVIORS:
            raise ValueError(
                f"新增规则集 {name} 的 behavior 必须是 domain、ipcidr 或 classical"
            )
        provider_format = item.get("format")
        if provider_format not in _PROVIDER_FORMATS:
            raise ValueError(
                f"新增规则集 {name} 的 format 必须是 yaml、text 或 mrs"
            )
        target = item.get("target")
        if target not in final_group_names:
            raise ValueError(f"新增规则集 {name} 的目标组不存在：{target}")
        providers[name] = {
            "type": "http",
            "interval": 86400,
            "behavior": behavior,
            "format": provider_format,
            "url": url,
        }
        new_rules.append(f"RULE-SET,{name},{target}")
    if new_rules:
        rules = result.get("rules")
        if not isinstance(rules, list):
            rules = []
            result["rules"] = rules
        insert_at = len(rules)
        for index, rule in enumerate(rules):
            if _is_tail_fallback_rule(rule):
                insert_at = index
                break
        rules[insert_at:insert_at] = new_rules


def apply_mihomo_options(template, options):
    """把 mihomo 自定义选项应用到模板，返回新模板字典。"""
    if not isinstance(template, dict):
        raise ValueError("mihomo 模板必须是对象")
    if not isinstance(options, dict):
        raise ValueError("template_options 必须是对象")
    result = copy.deepcopy(template)

    groups = [
        item
        for item in result.get("proxy-groups") or []
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    ]
    group_names = [item["name"] for item in groups]
    kinds = {item["name"]: _group_kind(item) for item in groups}

    removed_groups = set()
    if options.get("groups") is not None:
        keep = options["groups"]
        if not isinstance(keep, list) or any(
            not isinstance(name, str) for name in keep
        ):
            raise ValueError("groups 必须是策略组名称数组")
        unknown = [name for name in keep if name not in kinds]
        if unknown:
            raise ValueError(f"groups 包含模板中不存在的策略组：{'、'.join(unknown)}")
        keep_set = set(keep)
        missing_required = [
            name
            for name in group_names
            if kinds[name] != "functional" and name not in keep_set
        ]
        if missing_required:
            raise ValueError(
                "以下策略组为固定/必选，不能关闭："
                + "、".join(missing_required)
            )
        removed_groups = set(group_names) - keep_set

    if removed_groups:
        result["proxy-groups"] = [
            item
            for item in result.get("proxy-groups") or []
            if not (isinstance(item, dict) and item.get("name") in removed_groups)
        ]
        for group in result["proxy-groups"]:
            if isinstance(group.get("proxies"), list):
                group["proxies"] = [
                    member
                    for member in group["proxies"]
                    if member not in removed_groups
                ]
        if isinstance(result.get("rules"), list):
            kept_rules = []
            for rule in result["rules"]:
                _index, target = _rule_target(rule)
                if target is None:
                    target = _logical_rule_target(rule)
                if target in removed_groups:
                    continue
                kept_rules.append(rule)
            result["rules"] = kept_rules

    removed_providers = set()
    providers = result.get("rule-providers") or {}
    if options.get("rule_providers") is not None:
        keep = options["rule_providers"]
        if not isinstance(keep, list) or any(
            not isinstance(name, str) for name in keep
        ):
            raise ValueError("rule_providers 必须是规则集名称数组")
        unknown = [name for name in keep if name not in providers]
        if unknown:
            raise ValueError(f"rule_providers 包含模板中不存在的规则集：{'、'.join(unknown)}")
        removed_providers = set(providers) - set(keep)

    if removed_providers:
        result["rule-providers"] = {
            name: item
            for name, item in providers.items()
            if name not in removed_providers
        }
        if isinstance(result.get("rules"), list):
            result["rules"] = [
                rule
                for rule in result["rules"]
                if not _rule_references_removed_provider(rule, removed_providers)
            ]
        if isinstance(result.get("dns"), dict):
            result["dns"] = _prune_rule_set_refs(result["dns"], removed_providers)
        tun = result.get("tun")
        if isinstance(tun, dict) and isinstance(
            tun.get("route-exclude-address-set"), list
        ):
            tun["route-exclude-address-set"] = [
                name
                for name in tun["route-exclude-address-set"]
                if name not in removed_providers
            ]

    dns_options = options.get("dns")
    if dns_options is not None:
        if not isinstance(dns_options, dict):
            raise ValueError("dns 必须是对象")
        dns = result.get("dns")
        if not isinstance(dns, dict):
            raise ValueError("所选模板没有 dns 段，不支持自定义 DNS 配置")
        domestic = _resolve_dns_category(dns_options, "domestic")
        international = _resolve_dns_category(dns_options, "international")
        if domestic:
            dns["direct-nameserver"] = domestic
            dns["proxy-server-nameserver"] = list(domestic)
            _rewrite_policy(dns, "cn_domain", domestic)
        if international:
            suffixed = [
                server + INTERNATIONAL_SUFFIX for server in international
            ]
            dns["nameserver"] = suffixed
            dns["fallback"] = list(suffixed)
            _rewrite_policy(dns, "fakeipfilter_!cn", suffixed)
        if "ipv6" in dns_options:
            if not isinstance(dns_options["ipv6"], bool):
                raise ValueError("dns.ipv6 必须是布尔值")
            dns["ipv6"] = dns_options["ipv6"]
        if "enhanced_mode" in dns_options:
            if dns_options["enhanced_mode"] not in _ENHANCED_MODES:
                raise ValueError("dns.enhanced_mode 必须是 fake-ip 或 redir-host")
            dns["enhanced-mode"] = dns_options["enhanced_mode"]

    if options.get("add_rule_providers") is not None:
        _apply_add_rule_providers(result, options["add_rule_providers"])

    _check_integrity(result)
    return result
