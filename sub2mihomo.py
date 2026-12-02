#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
将 Clash YAML、Base64 订阅、URI 订阅转换为 mihomo（Clash.Meta）YAML 配置。

与 sub2singbox.py 的关系：
- sub2singbox 的 parse_*（URI 路径）产出 sing-box outbound，convert_*
  （Clash YAML 路径）把 Clash 形状的 proxy 字典翻成 sing-box outbound。
- 本模块与 convert_* 并列：Clash YAML 输入直接走 Clash 字典归一化
  （clash_proxy_to_mihomo_proxy，字段保真度最高）；URI 输入复用现有
  parse_* 得到 outbound 后，再由 outbound_to_mihomo_proxy 翻成 mihomo
  proxy。两条路径最终都汇入 merge_proxies_into_template 注入模板，
  分组语义与 sing-box 侧 merge_nodes_into_template 对齐（手动选择 /
  自动选择 / 地区手动与自动组 / 多来源时另建「来源 N」组）。
- sing-box 侧代码与行为完全不动。

模板有两种形态（见 template_registry.py）：
- mihomo（templates/mihomo.yaml）：内联注入。服务端抓取订阅、解析节点，
  把节点写进 proxies，分组按名填充。
- mihomo-sub（templates/mihomo_sub.yaml）：proxy-providers 形态。只能配合
  已保存方案使用：每条源订阅 URL 在部署端生成一个 provider（sub1、
  sub2……），但写进客户端配置的 provider url 不是源订阅地址，而是部署端
  自己的按来源端点 /s/{方案ID}/provider/{序号}——客户端刷新 provider 时
  经部署端实时回源拉取、转换后返回，面板地址与路径不进客户端配置。
  一次性转换（POST /api、GET /sub、CLI）没有方案 ID 可供端点寻址，因此
  对 mihomo-sub 一律明确报错引导先保存方案，不做静默改走内联版（两种
  形态的更新与信任模型不同：服务端代抓 vs 客户端经部署端直连端点）。

已查实的 mihomo 兼容结论（mihomo 官方 wiki，2026-12 查证）：
- VLESS 的 mlkem 加密：mihomo 支持。wiki VLESS 页给出客户端字段
  encryption: "mlkem768x25519plus.native/xorpub/random.1rtt/0rtt.…"，
  与 Xray 的写法一致，原样透传即可。这与 sing-box 相反——sing-box 不
  支持该字段，所以 sing-box 侧 parse_vless / convert_vless 都不保留它；
  本模块在 URI 路径上从原始 URI 单独回收 encryption 参数，在 Clash
  路径上直接透传同名字段。
- AnyTLS：mihomo 支持（wiki 有 AnyTLS 代理页）。字段用 sni（不是
  servername），idle-session-check-interval / idle-session-timeout
  是整数秒；mihomo 明确不支持 AnyTLS + Reality 组合。
- Hysteria2 端口跳跃：mihomo 用 ports 字段，连字符格式（如
  "20000-20100"，多段以逗号分隔），sing-box 的 server_ports
  （"20000:20100"）需要改写分隔符；hop-interval 是整数秒或 "15-30"
  形式的字符串。
- TUIC：heartbeat-interval 是整数毫秒；0-RTT 对应 reduce-rtt: true。
- Hysteria2 / Hysteria 的 up/down 是带单位的字符串（如 "30 Mbps"）。
"""

import copy
import sys
import urllib.parse
from pathlib import Path

import yaml

from sub2singbox import (
    SUBSCRIPTION_INFO_KEYWORDS,
    b64decode_auto,
    normalize_certificate_policies,
    parse_uri,
    region_for_node,
)

PROJECT_ROOT = Path(__file__).resolve().parent

# proxy-providers 形态模板的注册表 ID（见 template_registry.py）。
PROVIDER_TEMPLATE_ID = "mihomo-sub"

# mihomo_sub.yaml 中的占位符：转换时展开。
ALL_PROVIDERS_TOKEN = "__ALL_PROVIDERS__"
PROVIDER_GROUPS_TOKEN = "__PROVIDER_GROUPS__"

# mihomo 内置出站名，不需要对应的 proxy / group 实体。
BUILTIN_TARGETS = frozenset({
    "DIRECT",
    "REJECT",
    "REJECT-DROP",
    "GLOBAL",
    "PASS",
    "COMPATIBLE",
})

# 目标位于第 3 段（逗号分隔下标 2）的简单规则类型。
_SIMPLE_RULE_TYPES = frozenset({
    "DOMAIN",
    "DOMAIN-SUFFIX",
    "DOMAIN-KEYWORD",
    "DOMAIN-REGEX",
    "DOMAIN-WILDCARD",
    "IP-CIDR",
    "IP-CIDR6",
    "IP-ASN",
    "IP-SUFFIX",
    "SRC-IP-CIDR",
    "SRC-IP-ASN",
    "SRC-IP-SUFFIX",
    "GEOIP",
    "GEOSITE",
    "DST-PORT",
    "SRC-PORT",
    "IN-PORT",
    "NETWORK",
    "PROCESS-NAME",
    "PROCESS-PATH",
    "PROCESS-NAME-REGEX",
    "PROCESS-PATH-REGEX",
    "UID",
    "IN-TYPE",
    "IN-USER",
    "IN-NAME",
    "SUB-RULE",
})

_GROUP_TYPES = frozenset({"select", "url-test", "fallback", "load-balance", "relay"})

_REGIONAL_MANUAL = ("日本手动", "狮城手动", "香港手动", "台湾手动", "美国手动")
_REGIONAL_AUTO = tuple(tag.replace("手动", "自动") for tag in _REGIONAL_MANUAL)


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def _duration_seconds(value):
    """把 '30s' / '30' / 30 统一为整数秒；无法解析返回 None。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().lower()
    if text.endswith("s"):
        text = text[:-1]
    try:
        return int(float(text))
    except ValueError:
        return None


def _duration_millis(value):
    """把 sing-box 的 '5s' / 5000 统一为整数毫秒；无法解析返回 None。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().lower()
    if text.endswith("ms"):
        try:
            return int(float(text[:-2]))
        except ValueError:
            return None
    seconds = _duration_seconds(text)
    return seconds * 1000 if seconds is not None else None


def _mbps_string(value):
    """把整数 Mbps 转为 mihomo 的带宽字符串，如 '100 Mbps'。"""
    if value is None:
        return None
    try:
        return f"{int(float(value))} Mbps"
    except (TypeError, ValueError):
        return None


def _sni_tls_fields(outbound):
    """从 sing-box outbound 的 tls 块生成 sni 风格的 mihomo TLS 字段。

    适用于 trojan / tuic / hysteria / hysteria2 / anytls / http：这些协议
    在 mihomo 里 TLS 是内含的，没有 tls 开关，SNI 字段名是 sni。
    """
    tls = outbound.get("tls")
    if not isinstance(tls, dict) or not tls.get("enabled"):
        return {}
    fields = {}
    if tls.get("server_name"):
        fields["sni"] = tls["server_name"]
    if tls.get("insecure"):
        fields["skip-cert-verify"] = True
    if tls.get("alpn"):
        fields["alpn"] = list(tls["alpn"])
    utls = tls.get("utls")
    if isinstance(utls, dict) and utls.get("fingerprint"):
        fields["client-fingerprint"] = utls["fingerprint"]
    return fields


def _servername_tls_fields(outbound):
    """从 sing-box outbound 的 tls 块生成 servername 风格的 mihomo TLS 字段。

    适用于 vmess / vless：mihomo 里 tls 是显式开关，SNI 字段名是
    servername，Reality 用 reality-opts。
    """
    tls = outbound.get("tls")
    if not isinstance(tls, dict) or not tls.get("enabled"):
        return {}
    fields = {"tls": True}
    if tls.get("server_name"):
        fields["servername"] = tls["server_name"]
    if tls.get("insecure"):
        fields["skip-cert-verify"] = True
    if tls.get("alpn"):
        fields["alpn"] = list(tls["alpn"])
    utls = tls.get("utls")
    if isinstance(utls, dict) and utls.get("fingerprint"):
        fields["client-fingerprint"] = utls["fingerprint"]
    reality = tls.get("reality")
    if isinstance(reality, dict) and reality.get("enabled"):
        fields["reality-opts"] = {
            "public-key": reality.get("public_key", ""),
            "short-id": reality.get("short_id", ""),
        }
    return fields


def _transport_fields(outbound):
    """把 sing-box outbound 的 transport 块翻成 mihomo 的 network + *-opts。"""
    transport = outbound.get("transport")
    if not isinstance(transport, dict):
        return {}
    transport_type = transport.get("type")

    if transport_type == "ws":
        opts = {"path": transport.get("path") or "/"}
        headers = transport.get("headers")
        if isinstance(headers, dict) and headers:
            opts["headers"] = headers
        if transport.get("max_early_data") is not None:
            try:
                opts["max-early-data"] = int(transport["max_early_data"])
            except (TypeError, ValueError):
                pass
        if transport.get("early_data_header_name"):
            opts["early-data-header-name"] = transport["early_data_header_name"]
        return {"network": "ws", "ws-opts": opts}

    if transport_type == "grpc":
        return {
            "network": "grpc",
            "grpc-opts": {
                "grpc-service-name": transport.get("service_name") or "",
            },
        }

    if transport_type == "http":
        opts = {}
        path = transport.get("path") or "/"
        opts["path"] = list(path) if isinstance(path, list) else [path]
        host = transport.get("host")
        if host:
            opts["host"] = list(host) if isinstance(host, list) else [host]
        headers = transport.get("headers")
        if isinstance(headers, dict) and headers:
            opts["headers"] = headers
        return {"network": "http", "http-opts": opts}

    return {}


def _parse_plugin_opts_string(plugin_opts):
    """把 sing-box 的 'k=v;k=v' plugin_opts 字符串拆回字典。"""
    result = {}
    for part in str(plugin_opts or "").split(";"):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            key, value = part.split("=", 1)
            result[key.strip()] = value.strip()
        else:
            result[part] = True
    return result


def _ss_plugin_fields(outbound):
    """把 sing-box outbound 的 plugin / plugin_opts 翻成 mihomo 插件字段。"""
    plugin = str(outbound.get("plugin") or "").strip().lower()
    if not plugin:
        return {}
    raw_opts = _parse_plugin_opts_string(outbound.get("plugin_opts"))

    if plugin == "obfs-local":
        opts = {}
        if raw_opts.get("obfs"):
            opts["mode"] = raw_opts["obfs"]
        if raw_opts.get("obfs-host"):
            opts["host"] = raw_opts["obfs-host"]
        return {"plugin": "obfs", "plugin-opts": opts}

    if plugin == "v2ray-plugin":
        opts = {}
        if raw_opts.get("mode"):
            opts["mode"] = raw_opts["mode"]
        if raw_opts.get("tls") is True:
            opts["tls"] = True
        if raw_opts.get("host"):
            opts["host"] = raw_opts["host"]
        if raw_opts.get("path"):
            opts["path"] = raw_opts["path"]
        if raw_opts.get("mux") == "0":
            opts["mux"] = False
        return {"plugin": "v2ray-plugin", "plugin-opts": opts}

    if plugin == "shadow-tls":
        opts = {}
        if raw_opts.get("host"):
            opts["host"] = raw_opts["host"]
        if raw_opts.get("password"):
            opts["password"] = raw_opts["password"]
        if raw_opts.get("version"):
            try:
                opts["version"] = int(raw_opts["version"])
            except (TypeError, ValueError):
                opts["version"] = raw_opts["version"]
        return {"plugin": "shadow-tls", "plugin-opts": opts}

    return {}


# ---------------------------------------------------------------------------
# Clash 字典 -> mihomo proxy（归一化，字段基本透传）
# ---------------------------------------------------------------------------


def clash_proxy_to_mihomo_proxy(proxy):
    """将单个 Clash 形状的 proxy 字典归一化为 mihomo proxy。

    Clash YAML 本身就是 mihomo 的原生格式，这里只做类型别名归一、
    必填校验与端口类型修正，其余字段（包括 vless 的 encryption、
    reality-opts、smux 等 mihomo 原生字段）原样保留。
    """
    if not isinstance(proxy, dict):
        raise ValueError("Clash 节点必须是对象")
    result = copy.deepcopy(proxy)

    proxy_type = str(result.get("type", "")).strip().lower()
    if proxy_type == "hy2":
        proxy_type = "hysteria2"
    elif proxy_type == "shadowsocks":
        proxy_type = "ss"
    elif proxy_type == "socks":
        proxy_type = "socks5"
    if not proxy_type:
        raise ValueError("Clash 节点缺少 type")
    result["type"] = proxy_type

    name = result.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Clash 节点缺少 name")
    if not result.get("server"):
        raise ValueError(f"节点 {name} 缺少 server")
    if result.get("port") is not None:
        try:
            result["port"] = int(result["port"])
        except (TypeError, ValueError):
            raise ValueError(f"节点 {name} 的 port 无效") from None
    return result


# ---------------------------------------------------------------------------
# sing-box outbound -> mihomo proxy
# ---------------------------------------------------------------------------


def _convert_outbound_ss(outbound, name):
    if not outbound.get("method"):
        raise ValueError("Shadowsocks 缺少 method")
    if outbound.get("password") is None:
        raise ValueError("Shadowsocks 缺少 password")
    proxy = {
        "name": name,
        "type": "ss",
        "server": outbound["server"],
        "port": int(outbound.get("server_port", 443)),
        "cipher": outbound["method"],
        "password": str(outbound["password"]),
        "udp": True,
    }
    proxy.update(_ss_plugin_fields(outbound))
    return proxy


def _convert_outbound_vmess(outbound, name):
    if not outbound.get("uuid"):
        raise ValueError("VMess 缺少 uuid")
    proxy = {
        "name": name,
        "type": "vmess",
        "server": outbound["server"],
        "port": int(outbound.get("server_port", 443)),
        "uuid": outbound["uuid"],
        "cipher": outbound.get("security") or "auto",
        "udp": True,
    }
    if outbound.get("alter_id"):
        proxy["alterId"] = int(outbound["alter_id"])
    proxy.update(_transport_fields(outbound))
    proxy.update(_servername_tls_fields(outbound))
    return proxy


def _convert_outbound_vless(outbound, name):
    if not outbound.get("uuid"):
        raise ValueError("VLESS 缺少 uuid")
    proxy = {
        "name": name,
        "type": "vless",
        "server": outbound["server"],
        "port": int(outbound.get("server_port", 443)),
        "uuid": outbound["uuid"],
        "udp": True,
    }
    if outbound.get("flow"):
        proxy["flow"] = outbound["flow"]
    if outbound.get("packet_encoding"):
        proxy["packet-encoding"] = outbound["packet_encoding"]
    # mlkem 加密：mihomo 支持（见模块 docstring），sing-box 不支持所以
    # parse_vless 没有保留该字段，由本模块在 URI 解析时单独回收到
    # _vless_encryption；Clash 输入则走 clash_proxy_to_mihomo_proxy 透传。
    encryption = outbound.get("_vless_encryption")
    if encryption and str(encryption).lower() != "none":
        proxy["encryption"] = encryption
    proxy.update(_transport_fields(outbound))
    proxy.update(_servername_tls_fields(outbound))
    return proxy


def _convert_outbound_trojan(outbound, name):
    if outbound.get("password") is None:
        raise ValueError("Trojan 缺少 password")
    proxy = {
        "name": name,
        "type": "trojan",
        "server": outbound["server"],
        "port": int(outbound.get("server_port", 443)),
        "password": str(outbound["password"]),
        "udp": True,
    }
    proxy.update(_transport_fields(outbound))
    proxy.update(_sni_tls_fields(outbound))
    return proxy


def _convert_outbound_hysteria2(outbound, name):
    proxy = {
        "name": name,
        "type": "hysteria2",
        "server": outbound["server"],
        "password": str(outbound.get("password") or ""),
        "udp": True,
    }
    server_ports = outbound.get("server_ports")
    if server_ports:
        # sing-box 用 "20000:20100"，mihomo 用 "20000-20100"，多段逗号分隔
        ports = ",".join(
            str(item).replace(":", "-") for item in server_ports
        )
        proxy["ports"] = ports
    else:
        proxy["port"] = int(outbound.get("server_port", 443))

    hop_interval = _duration_seconds(outbound.get("hop_interval"))
    hop_interval_max = _duration_seconds(outbound.get("hop_interval_max"))
    if hop_interval is not None:
        if hop_interval_max is not None and hop_interval_max != hop_interval:
            proxy["hop-interval"] = f"{hop_interval}-{hop_interval_max}"
        else:
            proxy["hop-interval"] = hop_interval

    for outbound_key, proxy_key in (("up_mbps", "up"), ("down_mbps", "down")):
        bandwidth = _mbps_string(outbound.get(outbound_key))
        if bandwidth:
            proxy[proxy_key] = bandwidth

    obfs = outbound.get("obfs")
    if isinstance(obfs, dict) and obfs.get("type"):
        proxy["obfs"] = obfs["type"]
        if obfs.get("password"):
            proxy["obfs-password"] = obfs["password"]

    proxy.update(_sni_tls_fields(outbound))
    return proxy


def _convert_outbound_hysteria(outbound, name):
    proxy = {
        "name": name,
        "type": "hysteria",
        "server": outbound["server"],
        "port": int(outbound.get("server_port", 443)),
        "udp": True,
    }
    if outbound.get("auth_str") is not None:
        proxy["auth-str"] = str(outbound["auth_str"])
    elif outbound.get("auth") is not None:
        proxy["auth-str"] = str(outbound["auth"])
    for outbound_key, proxy_key in (("up_mbps", "up"), ("down_mbps", "down")):
        bandwidth = _mbps_string(outbound.get(outbound_key))
        if bandwidth:
            proxy[proxy_key] = bandwidth
    if outbound.get("obfs"):
        proxy["obfs"] = str(outbound["obfs"])
    proxy.update(_sni_tls_fields(outbound))
    return proxy


def _convert_outbound_tuic(outbound, name):
    if not outbound.get("uuid"):
        raise ValueError("TUIC 缺少 uuid")
    if outbound.get("password") is None:
        raise ValueError("TUIC 缺少 password")
    proxy = {
        "name": name,
        "type": "tuic",
        "server": outbound["server"],
        "port": int(outbound.get("server_port", 443)),
        "uuid": outbound["uuid"],
        "password": str(outbound["password"]),
        "udp": True,
    }
    if outbound.get("congestion_control"):
        proxy["congestion-controller"] = outbound["congestion_control"]
    if outbound.get("udp_relay_mode"):
        proxy["udp-relay-mode"] = outbound["udp_relay_mode"]
    if outbound.get("zero_rtt_handshake"):
        # mihomo 里 0-RTT 对应 reduce-rtt
        proxy["reduce-rtt"] = True
    heartbeat = _duration_millis(outbound.get("heartbeat"))
    if heartbeat is not None:
        proxy["heartbeat-interval"] = heartbeat
    proxy.update(_sni_tls_fields(outbound))
    return proxy


def _convert_outbound_anytls(outbound, name):
    if outbound.get("password") is None:
        raise ValueError("AnyTLS 缺少 password")
    proxy = {
        "name": name,
        "type": "anytls",
        "server": outbound["server"],
        "port": int(outbound.get("server_port", 443)),
        "password": str(outbound["password"]),
        "udp": True,
    }
    for outbound_key, proxy_key in (
        ("idle_session_check_interval", "idle-session-check-interval"),
        ("idle_session_timeout", "idle-session-timeout"),
    ):
        seconds = _duration_seconds(outbound.get(outbound_key))
        if seconds is not None:
            proxy[proxy_key] = seconds
    proxy.update(_sni_tls_fields(outbound))
    return proxy


def _convert_outbound_http(outbound, name):
    proxy = {
        "name": name,
        "type": "http",
        "server": outbound["server"],
        "port": int(outbound.get("server_port", 80)),
    }
    if outbound.get("username"):
        proxy["username"] = str(outbound["username"])
    if outbound.get("password") is not None:
        proxy["password"] = str(outbound["password"])
    tls_fields = _sni_tls_fields(outbound)
    if tls_fields:
        proxy["tls"] = True
        proxy.update(tls_fields)
    return proxy


def _convert_outbound_socks(outbound, name):
    version = str(outbound.get("version") or "5")
    if version in ("4", "4a"):
        # mihomo 只有 socks5 出站，无法表达 SOCKS4
        raise ValueError("mihomo 不支持 SOCKS4 节点")
    proxy = {
        "name": name,
        "type": "socks5",
        "server": outbound["server"],
        "port": int(outbound.get("server_port", 1080)),
        "udp": outbound.get("network") != "tcp",
    }
    if outbound.get("username"):
        proxy["username"] = str(outbound["username"])
    if outbound.get("password") is not None:
        proxy["password"] = str(outbound["password"])
    return proxy


_OUTBOUND_CONVERTERS = {
    "shadowsocks": _convert_outbound_ss,
    "vmess": _convert_outbound_vmess,
    "vless": _convert_outbound_vless,
    "trojan": _convert_outbound_trojan,
    "hysteria2": _convert_outbound_hysteria2,
    "hysteria": _convert_outbound_hysteria,
    "tuic": _convert_outbound_tuic,
    "anytls": _convert_outbound_anytls,
    "http": _convert_outbound_http,
    "socks": _convert_outbound_socks,
}


def outbound_to_mihomo_proxy(outbound):
    """将单个 sing-box outbound 转换为 mihomo proxy。"""
    outbound_type = str(outbound.get("type", "")).lower()
    name = str(outbound.get("tag") or "未命名节点")
    if not outbound.get("server"):
        raise ValueError("缺少 server")
    converter = _OUTBOUND_CONVERTERS.get(outbound_type)
    if converter is None:
        raise ValueError(f"暂不支持转换为 mihomo 的节点类型：{outbound_type}")
    return converter(outbound, name)
# ---------------------------------------------------------------------------
# 订阅内容解析（与 parse_subscription_content 同样的分发，产出 mihomo proxy）
# ---------------------------------------------------------------------------


def _vless_encryption_from_uri(uri):
    """从 vless:// URI 回收 encryption 参数（sing-box 路径会丢弃它）。"""
    try:
        query = urllib.parse.urlsplit(uri).query
        params = urllib.parse.parse_qs(query)
    except ValueError:
        return None
    values = params.get("encryption")
    if values and values[0] and values[0].lower() != "none":
        return values[0]
    return None


def _uri_lines_to_mihomo(lines):
    proxies = []
    notes = []
    for line in lines:
        outbound = parse_uri(line)
        if not outbound:
            continue
        if str(outbound.get("type", "")).lower() == "vless":
            encryption = _vless_encryption_from_uri(line)
            if encryption:
                outbound["_vless_encryption"] = encryption
        try:
            proxies.append(outbound_to_mihomo_proxy(outbound))
        except Exception as exc:
            name = outbound.get("tag") or line[:60]
            notes.append(f"[跳过] {name}: {exc}")
            print(notes[-1], file=sys.stderr)
    return proxies, notes


def _clash_proxies_to_mihomo(proxy_dicts):
    proxies = []
    notes = []
    for index, proxy in enumerate(proxy_dicts, 1):
        if not isinstance(proxy, dict):
            continue
        try:
            proxies.append(clash_proxy_to_mihomo_proxy(proxy))
        except Exception as exc:
            name = proxy.get("name", f"第 {index} 个节点")
            notes.append(f"[跳过] {name}: {exc}")
            print(notes[-1], file=sys.stderr)
    return proxies, notes


def parse_content_to_mihomo_proxies(content):
    """解析一段订阅内容，返回 (mihomo proxy 列表, 跳过说明列表)。

    分发顺序与 sub2singbox.parse_subscription_content 一致：
    Clash YAML -> 明文 URI 列表 -> Base64 解码后再试。
    """
    content = (content or "").strip()
    if not content:
        return [], []

    try:
        yaml_data = yaml.safe_load(content)
        if isinstance(yaml_data, dict) and isinstance(yaml_data.get("proxies"), list):
            return _clash_proxies_to_mihomo(yaml_data["proxies"])
    except yaml.YAMLError:
        pass

    lines = [line.strip() for line in content.splitlines() if line.strip()]
    proxies, notes = _uri_lines_to_mihomo(lines)
    if proxies:
        return proxies, notes

    decoded = b64decode_auto(content)
    if decoded and decoded != content:
        try:
            yaml_data = yaml.safe_load(decoded)
            if isinstance(yaml_data, dict) and isinstance(
                yaml_data.get("proxies"), list
            ):
                return _clash_proxies_to_mihomo(yaml_data["proxies"])
        except yaml.YAMLError:
            pass
        decoded_lines = [
            line.strip() for line in decoded.splitlines() if line.strip()
        ]
        proxies, decoded_notes = _uri_lines_to_mihomo(decoded_lines)
        notes.extend(decoded_notes)

    return proxies, notes


# ---------------------------------------------------------------------------
# 过滤与去重（语义对齐 sub2singbox 的 _filter_node_outbounds 与
# filter_subscription_info_nodes / make_unique_tags）
# ---------------------------------------------------------------------------


def _filter_info_proxies(proxies):
    filtered = []
    for proxy in proxies:
        name = str(proxy.get("name", ""))
        if any(keyword in name for keyword in SUBSCRIPTION_INFO_KEYWORDS):
            print(f"[跳过] {name}: 订阅状态信息不是代理节点", file=sys.stderr)
            continue
        filtered.append(proxy)
    return filtered


def _apply_node_filter(proxies, node_filter):
    if node_filter is None:
        return proxies
    if not isinstance(node_filter, dict):
        raise ValueError("node_filter 必须是对象")

    include_names = node_filter.get("include_names", [])
    exclude_names = node_filter.get("exclude_names", [])
    for label, values in (
        ("include_names", include_names),
        ("exclude_names", exclude_names),
    ):
        if (
            not isinstance(values, list)
            or any(not isinstance(value, str) or not value.strip() for value in values)
            or len(values) > 50
        ):
            raise ValueError(f"node_filter.{label} 必须是最多 50 项的非空字符串数组")

    included = [value.strip().casefold() for value in include_names]
    excluded = [value.strip().casefold() for value in exclude_names]
    filtered = [
        proxy
        for proxy in proxies
        if isinstance(proxy.get("name"), str)
        and (not included or any(term in proxy["name"].casefold() for term in included))
        and not any(term in proxy["name"].casefold() for term in excluded)
    ]

    certificate_policies = normalize_certificate_policies(
        node_filter.get("tls_insecure", {})
    )
    for proxy in filtered:
        policy = certificate_policies.get(str(proxy.get("type", "")).lower())
        if policy:
            proxy["skip-cert-verify"] = policy == "skip"
    return filtered


def _make_unique_names(proxies, reserved_names=None):
    """确保所有节点 name 唯一（对齐 make_unique_tags 的后缀规则）。"""
    used = set(reserved_names or ())
    for index, proxy in enumerate(proxies, 1):
        original = proxy.get("name") or f"节点 {index}"
        name = original
        suffix = 2
        while name in used:
            name = f"{original} {suffix}"
            suffix += 1
        proxy["name"] = name
        used.add(name)


# ---------------------------------------------------------------------------
# 引用校验与分组收尾
# ---------------------------------------------------------------------------


def _rule_target(rule):
    """取规则字符串的目标段下标与值；无法判定时返回 (None, None)。"""
    parts = rule.split(",")
    rule_type = parts[0].strip()
    if rule_type == "MATCH":
        return (1, parts[1].strip()) if len(parts) > 1 else (None, None)
    if rule_type == "RULE-SET" or rule_type in _SIMPLE_RULE_TYPES:
        return (2, parts[2].strip()) if len(parts) > 2 else (None, None)
    return None, None


def _validate_references(config):
    """校验 proxies / proxy-groups / rules / rule-providers 之间无悬空引用。"""
    proxies = config.get("proxies") or []
    groups = config.get("proxy-groups") or []
    providers = config.get("proxy-providers") or {}
    rule_providers = config.get("rule-providers") or {}

    proxy_names = {
        item.get("name") for item in proxies if isinstance(item, dict)
    }
    group_names = {
        item.get("name") for item in groups if isinstance(item, dict)
    }
    known_targets = proxy_names | group_names | BUILTIN_TARGETS

    problems = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        for member in group.get("proxies") or []:
            if member not in known_targets:
                problems.append(f"策略组 {group.get('name')} 引用了不存在的 {member}")
        for used in group.get("use") or []:
            if used not in providers:
                problems.append(
                    f"策略组 {group.get('name')} use 了不存在的 provider {used}"
                )
    for rule in config.get("rules") or []:
        if not isinstance(rule, str):
            continue
        parts = rule.split(",")
        if parts[0].strip() == "RULE-SET" and len(parts) > 1:
            if parts[1].strip() not in rule_providers:
                problems.append(f"规则引用了不存在的 rule-provider：{rule}")
        _, target = _rule_target(rule)
        if target and target not in known_targets:
            problems.append(f"规则指向了不存在的目标 {target}：{rule}")

    if problems:
        raise ValueError("配置引用校验失败：" + "；".join(problems[:5]))


def _drop_empty_groups(config):
    """删除最终为空的策略组并清理引用（mihomo 不接受空组）。

    sing-box 侧会保留空的地区 selector 组；mihomo 里空组会让配置校验
    失败，因此这里删除空组、从其它组成员中摘除，规则若指向被删组则
    改指默认回退组（默认代理 / 手动选择），无回退组时删除该规则。
    """
    groups = config.get("proxy-groups")
    if not isinstance(groups, list):
        return
    for _ in range(2):
        dropped = {
            group.get("name")
            for group in groups
            if isinstance(group, dict)
            and group.get("type") in _GROUP_TYPES
            and not group.get("proxies")
            and not group.get("use")
            and not group.get("include-all")
            and not group.get("include-all-proxies")
            and not group.get("include-all-providers")
        }
        dropped.discard(None)
        if not dropped:
            break
        groups[:] = [
            group
            for group in groups
            if not (isinstance(group, dict) and group.get("name") in dropped)
        ]
        for group in groups:
            if isinstance(group, dict) and isinstance(group.get("proxies"), list):
                group["proxies"] = [
                    member for member in group["proxies"] if member not in dropped
                ]
        remaining = {group.get("name") for group in groups if isinstance(group, dict)}
        fallback = None
        for candidate in ("默认代理", "手动选择", "订阅手动"):
            if candidate in remaining:
                fallback = candidate
                break
        rules = config.get("rules")
        if isinstance(rules, list):
            new_rules = []
            for rule in rules:
                if isinstance(rule, str):
                    index, target = _rule_target(rule)
                    if index is not None and target in dropped:
                        if fallback is None:
                            continue
                        parts = rule.split(",")
                        parts[index] = fallback
                        rule = ",".join(parts)
                new_rules.append(rule)
            config["rules"] = new_rules


def _referenced_node_names(groups, node_names):
    """被任一策略组引用到的节点名集合（include-all 组视为全引用）。"""
    referenced = set()
    for group in groups:
        if not isinstance(group, dict):
            continue
        if (
            group.get("include-all")
            or group.get("include-all-proxies")
            or group.get("include-all-providers")
        ):
            return set(node_names)
        members = group.get("proxies")
        if isinstance(members, list):
            referenced.update(member for member in members if member in node_names)
    return referenced


# ---------------------------------------------------------------------------
# 内联形态：节点注入模板
# ---------------------------------------------------------------------------


def merge_proxies_into_template(template, source_proxies):
    """把按来源分列的 mihomo proxy 注入模板，与 merge_nodes_into_template 对齐。

    - 「手动选择」「自动选择」填入全部节点；地区手动/自动组按
      region_for_node 填充（与 sing-box 侧同一套地区关键词）。
    - 多个来源时另建「来源 N」select 组，并挂到手动/自动选择组头部。
    - 功能组里地区组的顺序按 sing-box 侧规则重排（可用的自动组在前）。
    - sing-box 允许空 selector 组，mihomo 不行：最终为空的组会被删除
      并清理引用（见 _drop_empty_groups）。
    """
    if not isinstance(template, dict):
        raise ValueError("mihomo 模板必须是对象")
    config = copy.deepcopy(template)
    config.pop("rule-anchor", None)

    template_proxies = config.get("proxies") or []
    if not isinstance(template_proxies, list) or any(
        not isinstance(item, dict) for item in template_proxies
    ):
        raise ValueError("mihomo 模板中的 proxies 必须是对象数组")
    groups = config.get("proxy-groups") or []
    if not isinstance(groups, list) or any(
        not isinstance(item, dict) for item in groups
    ):
        raise ValueError("mihomo 模板中的 proxy-groups 必须是对象数组")

    reserved_names = {
        item.get("name") for item in template_proxies if item.get("name")
    } | {
        item.get("name") for item in groups if item.get("name")
    }
    all_proxies = [proxy for proxies in source_proxies for proxy in proxies]
    _make_unique_names(all_proxies, reserved_names)
    node_names = [proxy["name"] for proxy in all_proxies]
    node_name_set = set(node_names)

    group_by_name = {
        item.get("name"): item for item in groups if item.get("name")
    }

    # 多来源：逐来源建组（节点已在来源内保持原顺序）
    source_group_names = []
    if len(source_proxies) > 1:
        used_group_names = set(group_by_name)
        for index, proxies in enumerate(source_proxies, 1):
            if not proxies:
                continue
            base_name = f"来源 {index}"
            group_name = base_name
            suffix = 2
            while group_name in used_group_names:
                group_name = f"{base_name} {suffix}"
                suffix += 1
            used_group_names.add(group_name)
            group = {
                "name": group_name,
                "type": "select",
                "proxies": [proxy["name"] for proxy in proxies],
            }
            groups.append(group)
            group_by_name[group_name] = group
            source_group_names.append(group_name)

    regional_manual = {tag: [] for tag in _REGIONAL_MANUAL}
    regional_auto = {tag: [] for tag in _REGIONAL_AUTO}
    for proxy in all_proxies:
        region = region_for_node(proxy["name"])
        if region:
            regional_manual[region].append(proxy["name"])
            regional_auto[region.replace("手动", "自动")].append(proxy["name"])

    additions = {
        "手动选择": node_names,
        "自动选择": node_names,
        **regional_manual,
        **regional_auto,
    }
    for group_name, names in additions.items():
        group = group_by_name.get(group_name)
        if group and group.get("type") in ("select", "url-test"):
            existing = group.get("proxies") or []
            if not isinstance(existing, list):
                raise ValueError(f"策略组 {group_name} 的 proxies 必须是数组")
            group["proxies"] = list(dict.fromkeys([*existing, *names]))

    if source_group_names:
        for group_name in ("手动选择", "自动选择"):
            group = group_by_name.get(group_name)
            if group and group.get("type") in ("select", "url-test"):
                existing = group.get("proxies") or []
                group["proxies"] = list(
                    dict.fromkeys([*source_group_names, *existing])
                )

    # 与 sing-box 侧一致：含地区手动组的 selector 组里，可用的地区自动组
    # 排到最前，其余顺序保持模板原样。
    available_auto = [tag for tag, names in regional_auto.items() if names]
    regional_all = set(_REGIONAL_MANUAL) | set(_REGIONAL_AUTO)
    for group in groups:
        if group.get("type") != "select":
            continue
        existing = group.get("proxies")
        if not isinstance(existing, list):
            continue
        if any(tag in existing for tag in _REGIONAL_MANUAL):
            ordered_auto = [tag for tag in existing if tag in available_auto]
            remaining_auto = [
                tag for tag in available_auto if tag not in ordered_auto
            ]
            manual_groups = [tag for tag in _REGIONAL_MANUAL if tag in existing]
            other_groups = [tag for tag in existing if tag not in regional_all]
            group["proxies"] = list(
                dict.fromkeys(
                    [*ordered_auto, *remaining_auto, *manual_groups, *other_groups]
                )
            )

    # 兜底挂载（对齐 sing-box 侧）：仍未被任何组引用的节点挂到 url-test
    # 组与空的 select 组；模板含 include-all 组时节点天然全被引用。
    unreferenced = [
        name for name in node_names if name not in _referenced_node_names(groups, node_name_set)
    ]
    if unreferenced and groups:
        mount_groups = [
            group for group in groups if group.get("type") == "url-test"
        ]
        mount_groups.extend(
            group
            for group in groups
            if group.get("type") == "select"
            and not group.get("proxies")
            and not group.get("use")
            and group not in mount_groups
        )
        for group in mount_groups:
            members = group.get("proxies") or []
            group["proxies"] = list(dict.fromkeys([*members, *unreferenced]))
        unreferenced = [
            name
            for name in node_names
            if name not in _referenced_node_names(groups, node_name_set)
        ]
    if unreferenced and groups:
        raise ValueError(
            "模板中的策略组无法挂载节点：请保留至少一个 url-test 组、"
            "空的 select 组，或带 include-all 的策略组"
        )

    config["proxies"] = [*template_proxies, *all_proxies]
    config["proxy-groups"] = groups
    _drop_empty_groups(config)
    _validate_references(config)
    return config


def load_default_template():
    """读取内置 templates/mihomo.yaml（内联形态）。"""
    path = PROJECT_ROOT / "templates" / "mihomo.yaml"
    template = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(template, dict):
        raise ValueError("内置 mihomo 模板格式错误")
    return template


MAX_CUSTOM_TEMPLATE_BYTES = 2 * 1024 * 1024


def load_custom_template_yaml(value):
    """校验并解析用户上传的 mihomo YAML 模板，返回模板字典。

    与 sing-box 侧 template_json 的校验口径对齐：根节点必须为对象；
    proxies / proxy-groups 若存在必须为对象数组；文本不超过 2 MiB。
    worker、api/index.py 与 CLI 共用这一处校验。
    """
    if not isinstance(value, str):
        raise ValueError("自定义 mihomo 模板必须是 YAML 文本")
    if len(value.encode("utf-8")) > MAX_CUSTOM_TEMPLATE_BYTES:
        raise ValueError("自定义模板不能超过 2 MiB")
    try:
        data = yaml.safe_load(value)
    except yaml.YAMLError as exc:
        raise ValueError(f"自定义模板不是有效 YAML：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("自定义 mihomo 模板根节点必须是对象")
    for key in ("proxies", "proxy-groups"):
        items = data.get(key)
        if items is None:
            continue
        if not isinstance(items, list) or any(
            not isinstance(item, dict) for item in items
        ):
            raise ValueError(f"自定义 mihomo 模板中的 {key} 必须是对象数组")
    return data


def convert_contents_to_mihomo(contents, template=None, node_filter=None):
    """将多段订阅内容合并转换为 mihomo 配置字典。

    返回 (config, node_count, notes)；notes 是转换中跳过节点的说明。
    流程与 sing-box 侧 convert_contents 对齐：逐来源解析 -> 节点筛选 ->
    去订阅信息伪节点 -> 注入模板。
    """
    source_proxies = []
    notes = []
    for content in contents:
        proxies, content_notes = parse_content_to_mihomo_proxies(content)
        notes.extend(content_notes)
        source_proxies.append(proxies)

    source_proxies = [
        _apply_node_filter(proxies, node_filter) for proxies in source_proxies
    ]
    total = sum(len(proxies) for proxies in source_proxies)
    if node_filter is not None and not total:
        raise ValueError("节点筛选后没有匹配的节点")
    source_proxies = [_filter_info_proxies(proxies) for proxies in source_proxies]
    source_proxies = [proxies for proxies in source_proxies if proxies]
    total = sum(len(proxies) for proxies in source_proxies)
    if not total:
        raise ValueError("没有可用节点")

    config = merge_proxies_into_template(
        template if template is not None else load_default_template(),
        source_proxies,
    )
    return config, total, notes


# ---------------------------------------------------------------------------
# proxy-providers 形态：订阅 URL -> providers
# ---------------------------------------------------------------------------


_DEFAULT_PROVIDER_PROTOTYPE = {
    "type": "http",
    "interval": 0,
    "health-check": {
        "enable": True,
        "url": "https://www.gstatic.com/generate_204",
        "interval": 300,
    },
    "proxy": "直连",
    "override": {"udp": True},
}


def build_provider_config(template, urls):
    """按 mihomo_sub.yaml 模板把 provider 地址列表生成 proxy-providers 配置。

    返回 (config, provider_count)。urls 是要写进客户端配置的 provider
    地址（部署端流程中由入口层拼成 /s/{方案ID}/provider/{序号} 端点，
    源订阅地址只保存在部署端的方案记录里，不进客户端配置）。provider
    命名按顺序稳定生成 sub1、sub2……；每个 provider 以模板
    proxy-providers 中的占位项为原型（保留蓝本的 health-check / proxy /
    override 写法），只替换 url、path 与 additional-prefix。模板分组里的
    __ALL_PROVIDERS__ / __PROVIDER_GROUPS__ 占位符会被展开，并为每个
    provider 追加一个「subN手动」select 组（沿用蓝本给 provider 配手动
    组的习惯）。
    """
    if not isinstance(template, dict):
        raise ValueError("mihomo 模板必须是对象")
    cleaned_urls = []
    for url in urls or []:
        if not isinstance(url, str) or not url.strip():
            raise ValueError("订阅链接必须是字符串")
        url = url.strip()
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"mihomo-sub 模板只接受 http(s) 订阅链接：{url[:60]}")
        cleaned_urls.append(url)
    if not cleaned_urls:
        raise ValueError("mihomo-sub 模板需要至少一个订阅链接")

    config = copy.deepcopy(template)
    config.pop("rule-anchor", None)

    prototype = None
    template_providers = config.get("proxy-providers")
    if isinstance(template_providers, dict) and template_providers:
        first = next(iter(template_providers.values()))
        if isinstance(first, dict):
            prototype = first
    if prototype is None:
        prototype = _DEFAULT_PROVIDER_PROTOTYPE

    providers = {}
    provider_names = []
    for index, url in enumerate(cleaned_urls, 1):
        name = f"sub{index}"
        provider = copy.deepcopy(prototype)
        provider["type"] = "http"
        provider["url"] = url
        provider["path"] = f"./providers/{name}.yaml"
        override = dict(provider.get("override") or {})
        override.setdefault("udp", True)
        override["additional-prefix"] = f"{name} | "
        provider["override"] = override
        providers[name] = provider
        provider_names.append(name)
    config["proxy-providers"] = providers

    provider_group_names = [f"{name}手动" for name in provider_names]
    groups = config.get("proxy-groups") or []
    if not isinstance(groups, list) or any(
        not isinstance(item, dict) for item in groups
    ):
        raise ValueError("mihomo 模板中的 proxy-groups 必须是对象数组")

    def _expand(values, token, replacement):
        expanded = []
        for value in values or []:
            if value == token:
                expanded.extend(replacement)
            else:
                expanded.append(value)
        return expanded

    for group in groups:
        if isinstance(group.get("proxies"), list):
            group["proxies"] = _expand(
                group["proxies"], PROVIDER_GROUPS_TOKEN, provider_group_names
            )
        if isinstance(group.get("use"), list):
            group["use"] = _expand(group["use"], ALL_PROVIDERS_TOKEN, provider_names)

    existing_names = {group.get("name") for group in groups}
    for name, group_name in zip(provider_names, provider_group_names):
        if group_name in existing_names:
            continue
        groups.append({"name": group_name, "type": "select", "use": [name]})
    config["proxy-groups"] = groups

    _drop_empty_groups(config)
    _validate_references(config)
    return config, len(provider_names)


# ---------------------------------------------------------------------------
# YAML 输出
# ---------------------------------------------------------------------------


class _NoAliasDumper(yaml.SafeDumper):
    """展开 YAML 锚点共享引用，避免输出里出现 &a1 / *a1 别名。"""

    def ignore_aliases(self, data):
        return True


def dump_mihomo_yaml(config):
    """把 mihomo 配置字典序列化为 YAML 文本。"""
    return yaml.dump(
        config,
        Dumper=_NoAliasDumper,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=4096,
    )


def convert_contents_to_mihomo_text(contents, template=None, node_filter=None):
    """convert_contents_to_mihomo 的文本版，返回 (yaml_text, node_count, notes)。"""
    config, node_count, notes = convert_contents_to_mihomo(
        contents, template, node_filter=node_filter
    )
    return dump_mihomo_yaml(config), node_count, notes


def convert_content_to_provider_yaml(content, node_filter=None):
    """把一份源订阅内容转换为 proxies-only 的 provider YAML 文本。

    供部署端 /s/{方案ID}/provider/{序号} 端点实时回源时使用：只输出
    proxies 一节（节点已经过节点筛选与订阅信息伪节点过滤、名称去重），
    由 mihomo 客户端作为一个 proxy-provider 的内容加载。
    返回 (yaml_text, node_count)。
    """
    proxies, _notes = parse_content_to_mihomo_proxies(content)
    proxies = _apply_node_filter(proxies, node_filter)
    proxies = _filter_info_proxies(proxies)
    _make_unique_names(proxies)
    return dump_mihomo_yaml({"proxies": proxies}), len(proxies)
