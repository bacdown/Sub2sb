#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Cloudflare Workers 入口：在线将订阅转换为 sing-box JSON。

支持：
  GET  /             网页 UI（与 Vercel 相同结构）
  GET  /sub?url=...&template=phone|linux|windows|momo
  GET  /api          API 说明
  POST /api          JSON 转换（content / url / urls / template_json）
  OPTIONS *          CORS
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import sys
import time
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import parse_qs, urljoin, urlparse

import yaml

from workers import Response, WorkerEntrypoint, fetch

# Cloudflare Worker 文件所在目录：项目根目录
WORKER_DIR = Path(__file__).resolve().parent

# Worker 入口与共用 Python 模块位于同一打包根目录
ROOT = WORKER_DIR

# 转换核心与订阅工具以项目根目录为唯一来源
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


from converter import convert_contents  # noqa: E402
from mihomo_options import apply_mihomo_options, get_mihomo_options  # noqa: E402
from sub2mihomo import (  # noqa: E402
    PROVIDER_TEMPLATE_ID,
    build_provider_config,
    convert_content_to_provider_yaml,
    convert_contents_to_mihomo_text,
    dump_mihomo_yaml,
    load_custom_template_yaml as _load_custom_template_yaml,
)
from sub2singbox import normalize_certificate_policies  # noqa: E402
from template_options import apply_template_options, get_template_options  # noqa: E402
from subscription_utils import (  # noqa: E402
    SubscriptionFetchError,
    SubscriptionTooLargeError,
    collect_subscription_urls,
    validate_public_url_syntax,
)

# 模板注册表是单一事实源（见 template_registry.py）
from template_registry import (  # noqa: E402
    TEMPLATES as _TEMPLATES,
    alias_file_map as _alias_file_map,
    resolve_template_file as _resolve_template_file,
    resolve_template_id as _resolve_template_id,
    short_aliases as _short_aliases,
    template_format as _template_format,
    template_formats as _template_formats,
)

DEFAULT_TEMPLATE = "config_phone.json"
TEMPLATE_ALIASES = _alias_file_map()
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_SUBSCRIPTION_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 5
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
PROFILE_PREFIX = "SubSmith:profile:"
MAX_PROFILE_COUNT = 1000

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, PATCH, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization, X-API-Key",
}


def _json_response(status: int, payload: dict | list, extra_headers: dict | None = None):
    body = json.dumps(payload, ensure_ascii=False)
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        **CORS_HEADERS,
    }
    if extra_headers:
        headers.update(extra_headers)
    return Response(body, status=status, headers=headers)


def _resolve_template_name(name: str | None) -> str:
    if not name or not str(name).strip():
        return DEFAULT_TEMPLATE
    return _resolve_template_file(str(name))


async def _load_asset_text(env, name: str) -> str:
    assets = getattr(env, "ASSETS", None)
    if assets is None:
        raise FileNotFoundError(name)
    response = await assets.fetch(f"https://assets.local/{name}")
    if int(response.status) != 200:
        raise FileNotFoundError(name)
    return await response.text()


async def _load_template(env, name: str | None) -> dict:
    resolved = _resolve_template_name(name)
    try:
        text = await _load_asset_text(env, resolved)
    except FileNotFoundError as exc:
        raise ValueError(f"找不到模板文件：{resolved}") from exc
    if resolved.endswith((".yaml", ".yml")):
        data = yaml.safe_load(text)
        if not isinstance(data, dict):
            raise ValueError("mihomo 模板 YAML 根节点必须是对象")
        return data
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("配置模板 JSON 根节点必须是对象")
    return data


def _yaml_response(body: str, filename: str):
    return Response(
        body,
        status=200,
        headers={
            "Content-Type": "text/yaml; charset=utf-8",
            "Cache-Control": "public, max-age=60",
            "Content-Disposition": f'inline; filename="{filename}"',
            **CORS_HEADERS,
        },
    )


def _api_key_from_env(env) -> str | None:
    try:
        value = getattr(env, "SUBSMITH_API_KEY", None) or getattr(env, "SUB2SB_API_KEY", None)  # legacy fallback
    except Exception:
        value = None
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# --- UI 会话 cookie：HMAC 签名，签名材料由 SUBSMITH_API_KEY 派生 ---
SESSION_COOKIE_NAME = "subsmith_session"
SESSION_TTL_SECONDS = 30 * 24 * 60 * 60


def _session_signing_key(api_key: str) -> bytes:
    return hashlib.sha256(f"subsmith-session:{api_key}".encode("utf-8")).digest()


def _make_session_token(api_key: str, now: float | None = None) -> str:
    expiry = int(now if now is not None else time.time()) + SESSION_TTL_SECONDS
    signature = hmac.new(
        _session_signing_key(api_key),
        f"subsmith-session:{expiry}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{expiry}.{signature}"


def _verify_session_token(token: str, api_key: str, now: float | None = None) -> bool:
    if not token or "." not in token:
        return False
    expiry_text, _, signature = token.partition(".")
    try:
        expiry = int(expiry_text)
    except ValueError:
        return False
    if expiry <= int(now if now is not None else time.time()):
        return False
    expected = hmac.new(
        _session_signing_key(api_key),
        f"subsmith-session:{expiry}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(signature, expected)


def _session_cookie_value(request) -> str | None:
    header = request.headers.get("Cookie") or request.headers.get("cookie") or ""
    for part in str(header).split(";"):
        name, _, value = part.strip().partition("=")
        if name == SESSION_COOKIE_NAME:
            return value
    return None


def _session_cookie_header(token: str, max_age: int) -> str:
    return (
        f"{SESSION_COOKIE_NAME}={token}; Max-Age={max_age}; Path=/; "
        "HttpOnly; Secure; SameSite=Lax"
    )


def _is_authorized(request, env, query: dict) -> bool:
    """管理侧鉴权：请求头 Bearer / X-API-Key，或 UI 会话 cookie。

    ?api_key= 查询参数已按产品决定全面停用（见汇报）：它会把密钥写进
    URL、日志与浏览器历史，客户端拉取改走 /s/{id} 令牌链接。
    """
    expected = _api_key_from_env(env)
    if not expected:
        return True

    auth = request.headers.get("Authorization") or request.headers.get("authorization")
    if auth:
        parts = str(auth).split()
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1] == expected:
            return True

    header_key = request.headers.get("X-API-Key") or request.headers.get("x-api-key")
    if header_key == expected:
        return True

    cookie_token = _session_cookie_value(request)
    if cookie_token and _verify_session_token(cookie_token, expected):
        return True
    return False


def _collect_urls(query: dict) -> list[str]:
    return collect_subscription_urls(query)


def _validate_public_http_url(url: str) -> str:
    validate_public_url_syntax(url)
    return url


async def _fetch_subscription(url: str) -> str:
    current_url = url
    for redirect_count in range(MAX_REDIRECTS + 1):
        _validate_public_http_url(current_url)
        try:
            response = await fetch(
                current_url,
                headers={"User-Agent": "SubSmith/1.0"},
                redirect="manual",
            )
        except OSError as exc:
            logging.exception("Remote subscription fetch failed")
            raise ValueError("下载订阅失败：远程服务器无法访问") from exc

        status = int(response.status)
        if status in REDIRECT_STATUSES:
            if redirect_count >= MAX_REDIRECTS:
                raise ValueError("订阅链接重定向次数过多")
            location = response.headers.get("location")
            if not location:
                raise ValueError("订阅服务器返回了无效的重定向")
            current_url = urljoin(current_url, location)
            continue
        break

    if status < 200 or status >= 300:
        message = f"下载订阅失败：HTTP {status}"
        if status == 403:
            message += (
                "。请检查订阅地址和授权是否有效；如果该地址在本地可访问但 Worker 返回 403，"
                "可能是服务商限制了 Cloudflare Worker 的出口请求。"
                "如果已取得 Base64 订阅内容，可切换到网页的粘贴模式直接转换。"
            )
        raise SubscriptionFetchError(message)

    content_length = response.headers.get("content-length")
    if content_length:
        try:
            declared_length = int(content_length)
        except ValueError as exc:
            raise ValueError("订阅服务器返回了无效的内容长度") from exc
        if declared_length > MAX_SUBSCRIPTION_BYTES:
            raise SubscriptionTooLargeError("订阅内容不能超过 2 MiB")

    try:
        text = await response.text()
    except OSError as exc:
        logging.exception("Remote subscription response read failed")
        raise SubscriptionFetchError("读取订阅内容失败") from exc

    if not isinstance(text, str):
        text = str(text)
    if len(text.encode("utf-8", errors="replace")) > MAX_SUBSCRIPTION_BYTES:
        raise SubscriptionTooLargeError("订阅内容不能超过 2 MiB")
    if not text.strip():
        raise ValueError("订阅内容为空")
    return text


def _load_custom_template(value) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"自定义模板不是有效 JSON：{exc.msg}") from exc
    if not isinstance(value, dict):
        raise ValueError("自定义模板必须是 JSON 对象")
    outbounds = value.get("outbounds")
    if not isinstance(outbounds, list):
        raise ValueError("自定义模板缺少必要项：outbounds 必须是数组")
    if any(not isinstance(item, dict) for item in outbounds):
        raise ValueError("自定义模板中的 outbounds 每一项都必须是对象")
    return value


def _convert(
    contents: list[str],
    template: dict,
    node_filter: dict | None = None,
    template_format: str = "singbox",
) -> tuple[str, object, int]:
    """按模板格式转换，返回 (kind, body, node_count)。

    kind == "json" 时 body 是 sing-box 配置字典；kind == "yaml" 时
    body 是 mihomo YAML 文本。
    """
    if template_format == "mihomo":
        text, node_count, _notes = convert_contents_to_mihomo_text(
            contents, template, node_filter=node_filter
        )
        return "yaml", text, node_count
    config, node_count = convert_contents(contents, template, node_filter=node_filter)
    return "json", config, node_count


def _validate_profile(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("订阅配置必须是 JSON 对象")
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
        raise ValueError("名称必须为 1 到 80 个字符")
    urls = payload.get("urls")
    contents = payload.get("contents")
    if urls is not None and contents is not None:
        raise ValueError("远程订阅链接与 YAML 内容只能选择一种来源")
    if urls is not None:
        urls = collect_subscription_urls({"urls": urls})
        if not urls:
            raise ValueError("请至少提供一个订阅链接")
        for url in urls:
            validate_public_url_syntax(url)
        source = {"urls": urls}
    elif (
        isinstance(contents, list)
        and contents
        and all(isinstance(item, str) and item.strip() for item in contents)
    ):
        if sum(len(item.encode("utf-8")) for item in contents) > MAX_BODY_BYTES:
            raise ValueError("订阅内容总大小不能超过 2 MiB")
        source = {"contents": contents}
    else:
        raise ValueError("请提供 urls 或 contents 作为订阅来源")

    node_filter = payload.get("node_filter", {})
    if not isinstance(node_filter, dict):
        raise ValueError("node_filter 必须是对象")
    normalized_filter = {}
    for key in ("include_names", "exclude_names"):
        values = node_filter.get(key, [])
        if (
            not isinstance(values, list)
            or len(values) > 50
            or any(not isinstance(value, str) or not value.strip() for value in values)
        ):
            raise ValueError(f"node_filter.{key} 必须是最多 50 项的非空字符串数组")
        normalized_filter[key] = [value.strip() for value in values]
    normalized_filter["tls_insecure"] = normalize_certificate_policies(
        node_filter.get("tls_insecure", {})
    )

    template_name = payload.get("template", DEFAULT_TEMPLATE)
    if not isinstance(template_name, str):
        raise ValueError("template 必须是模板名称")
    try:
        resolved_template_id = _resolve_template_id(template_name)
    except ValueError as exc:
        raise ValueError(
            "template 必须是 phone、linux、windows、momo、mihomo 或 mihomo-sub"
        ) from exc
    if resolved_template_id == PROVIDER_TEMPLATE_ID and contents is not None:
        # mihomo-sub 是 proxy-providers 形态，只能用订阅链接作为来源
        raise ValueError("mihomo-sub 模板只能使用订阅链接（urls）作为来源")
    if payload.get("template_json") is not None:
        _load_custom_template(payload["template_json"])
        if payload.get("template_options") is not None:
            raise ValueError("自定义模板不能与 template_options 同时使用")
    if payload.get("template_yaml") is not None:
        _load_custom_template_yaml(payload["template_yaml"])
        if payload.get("template_json") is not None:
            raise ValueError("自定义模板只能提供一种：template_json 或 template_yaml")
        if payload.get("template_options") is not None:
            raise ValueError("自定义模板不能与 template_options 同时使用")
    if payload.get("template_options") is not None and not isinstance(
        payload["template_options"], dict
    ):
        raise ValueError("template_options 必须是对象")

    result = {
        "name": name.strip(),
        **source,
        "template": template_name.strip(),
        "node_filter": normalized_filter,
    }
    for key in ("template_json", "template_yaml", "template_options"):
        if payload.get(key) is not None:
            result[key] = payload[key]
    return result


def _load_index_html() -> str:
    candidates = (
        ROOT / "public" / "index.html",
    )
    for path in candidates:
        if path.is_file():
            return path.read_text(encoding="utf-8")
    raise FileNotFoundError("找不到网页文件 index.html")


# --- MCP 协议层（只读版）---
_MCP_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
_MCP_RATE_LIMIT = 60  # 每 api_key 每分钟上限（单 isolate 内存窗口）
_MCP_RATE_WINDOW_SECONDS = 60
_mcp_rate_buckets: dict[str, list[float]] = {}


def _mcp_rate_limit_ok(api_key: str, now: float | None = None) -> bool:
    moment = now if now is not None else time.time()
    bucket_key = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]
    bucket = [
        stamp
        for stamp in _mcp_rate_buckets.get(bucket_key, [])
        if moment - stamp < _MCP_RATE_WINDOW_SECONDS
    ]
    if len(bucket) >= _MCP_RATE_LIMIT:
        _mcp_rate_buckets[bucket_key] = bucket
        return False
    bucket.append(moment)
    _mcp_rate_buckets[bucket_key] = bucket
    return True


def _mask_token(token: str) -> str:
    text = token.strip()
    if len(text) <= 6:
        return "***"
    return f"{text[:3]}***{text[-2:]}"


def _mcp_result(rpc_id, result: dict):
    return _json_response(
        200, {"jsonrpc": "2.0", "id": rpc_id, "result": result}
    )


def _mcp_error(rpc_id, code: int, message: str):
    return _json_response(
        200,
        {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "error": {"code": code, "message": message},
        },
    )


_MCP_TOOLS = [
    {
        "name": "list_templates",
        "description": (
            "列出 SubSmith 六件套内置模板（phone/linux/windows/momo/"
            "mihomo/mihomo-sub）及各自的选项结构。只读。"
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "convert_by_scheme",
        "description": (
            "按已保存方案的 /s/ 令牌转换订阅，返回 sing-box JSON 或 "
            "mihomo YAML 配置文本。可选 template 覆盖方案原模板。"
            "不接受原始订阅 URL（令牌会进对话日志），只接受方案令牌。只读。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "scheme_token": {
                    "type": "string",
                    "description": "已保存方案的 /s/ 令牌（8-24 位），不是订阅 URL",
                },
                "template": {
                    "type": "string",
                    "description": "可选目标模板：phone|linux|windows|momo|mihomo|mihomo-sub",
                },
                "report_only": {
                    "type": "boolean",
                    "description": (
                        "true 时只返回脱敏报告（节点数/类型分布/标签清单），"
                        "不返回配置全文，节点凭据不进 agent 上下文。默认 false"
                    ),
                },
            },
            "required": ["scheme_token"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "validate_config",
        "description": (
            "对一份 sing-box JSON 或 mihomo YAML 配置文本做结构校验，"
            "返回问题清单（不落盘、不执行）。只读。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "config_text": {"type": "string", "description": "配置全文"},
                "format": {
                    "type": "string",
                    "enum": ["singbox-json", "mihomo-yaml"],
                    "description": "可选；缺省按内容自动判断",
                },
            },
            "required": ["config_text"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
]


def _mcp_validate_config(arguments: dict) -> dict:
    text = arguments.get("config_text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("config_text 必须是非空配置文本")
    if len(text.encode("utf-8")) > MAX_BODY_BYTES:
        raise ValueError("config_text 不能超过 2 MiB")
    fmt = arguments.get("format")
    if fmt not in (None, "singbox-json", "mihomo-yaml"):
        raise ValueError("format 必须是 singbox-json 或 mihomo-yaml")
    if fmt is None:
        fmt = "singbox-json" if text.lstrip().startswith("{") else "mihomo-yaml"
    issues: list[dict] = []

    def issue(level, path, message):
        issues.append({"level": level, "path": path, "message": message})

    if fmt == "singbox-json":
        try:
            config = json.loads(text)
        except json.JSONDecodeError as exc:
            issue("error", "$", f"JSON 解析失败：{exc.msg}（第 {exc.lineno} 行）")
            config = None
        summary = {}
        if isinstance(config, dict):
            outbounds = config.get("outbounds")
            if not isinstance(outbounds, list) or not outbounds:
                issue("error", "outbounds", "缺少非空 outbounds 数组")
                outbounds = []
            tags: list[str] = []
            for index, item in enumerate(outbounds):
                if not isinstance(item, dict):
                    issue("error", f"outbounds[{index}]", "每一项必须是对象")
                    continue
                if not isinstance(item.get("type"), str) or not item["type"]:
                    issue("error", f"outbounds[{index}].type", "缺少 type")
                tag = item.get("tag")
                if not isinstance(tag, str) or not tag:
                    issue("warning", f"outbounds[{index}].tag", "缺少 tag")
                elif tag in tags:
                    issue("error", f"outbounds[{index}].tag", f"tag 重复：{tag}")
                else:
                    tags.append(tag)
            tag_set = set(tags)
            for index, item in enumerate(outbounds):
                if not isinstance(item, dict):
                    continue
                for member in item.get("outbounds") or []:
                    if isinstance(member, str) and member not in tag_set:
                        issue(
                            "error",
                            f"outbounds[{index}].outbounds",
                            f"引用了不存在的 outbound：{member}",
                        )
                default = item.get("default")
                if isinstance(default, str) and default not in tag_set:
                    issue(
                        "error",
                        f"outbounds[{index}].default",
                        f"default 指向不存在的 outbound：{default}",
                    )
            route = config.get("route")
            if isinstance(route, dict):
                final = route.get("final")
                if isinstance(final, str) and final not in tag_set:
                    issue("error", "route.final", f"final 指向不存在的 outbound：{final}")
            elif route is not None:
                issue("error", "route", "route 必须是对象")
            summary = {"outbounds": len(outbounds), "tags": len(tags)}
        elif config is not None:
            issue("error", "$", "sing-box 配置根节点必须是 JSON 对象")
    else:
        try:
            config = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            issue("error", "$", f"YAML 解析失败：{exc}")
            config = None
        summary = {}
        if isinstance(config, dict):
            proxies = config.get("proxies")
            if proxies is not None and not isinstance(proxies, list):
                issue("error", "proxies", "proxies 必须是数组")
                proxies = []
            proxies = proxies or []
            names: list[str] = []
            for index, item in enumerate(proxies):
                if not isinstance(item, dict):
                    issue("error", f"proxies[{index}]", "每一项必须是对象")
                    continue
                name = item.get("name")
                if not isinstance(name, str) or not name:
                    issue("error", f"proxies[{index}].name", "缺少 name")
                elif name in names:
                    issue("error", f"proxies[{index}].name", f"节点名重复：{name}")
                else:
                    names.append(name)
                if not isinstance(item.get("type"), str) or not item["type"]:
                    issue("error", f"proxies[{index}].type", "缺少 type")
            groups = config.get("proxy-groups")
            if groups is not None and not isinstance(groups, list):
                issue("error", "proxy-groups", "proxy-groups 必须是数组")
                groups = []
            groups = groups or []
            group_names = [
                group["name"]
                for group in groups
                if isinstance(group, dict) and isinstance(group.get("name"), str)
            ]
            known = set(names) | set(group_names) | {"DIRECT", "REJECT", "PASS"}
            for index, group in enumerate(groups):
                if not isinstance(group, dict):
                    issue("error", f"proxy-groups[{index}]", "每一项必须是对象")
                    continue
                for member in group.get("proxies") or []:
                    if isinstance(member, str) and member not in known:
                        issue(
                            "error",
                            f"proxy-groups[{index}].proxies",
                            f"引用了不存在的节点/组：{member}",
                        )
            rules = config.get("rules")
            if rules is not None and not isinstance(rules, list):
                issue("error", "rules", "rules 必须是数组")
            if not proxies and not config.get("proxy-providers"):
                issue("warning", "proxies", "没有 proxies 也没有 proxy-providers")
            summary = {
                "proxies": len(proxies),
                "proxy_groups": len(groups),
                "rules": len(rules) if isinstance(rules, list) else 0,
            }
        elif config is not None:
            issue("error", "$", "mihomo 配置根节点必须是 YAML 对象")

    valid = not any(item["level"] == "error" for item in issues)
    payload = {"valid": valid, "format": fmt, "issues": issues, "summary": summary}
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "structuredContent": payload,
        "isError": False,
    }



class Default(WorkerEntrypoint):
    async def fetch(self, request):
        method = (request.method or "GET").upper()
        parsed = urlparse(request.url)
        path = (parsed.path or "/").rstrip("/") or "/"
        query = parse_qs(parsed.query)

        if method == "OPTIONS":
            return Response("", status=204, headers=CORS_HEADERS)

        # 首页不需要 API Key，与 Vercel/本地网页版一致
        if method == "GET" and path == "/":
            try:
                html = _load_index_html()
            except FileNotFoundError:
                return _json_response(500, {"error": "网页界面暂时不可用"})
            return Response(
                html,
                status=200,
                headers={
                    "Content-Type": "text/html; charset=utf-8",
                    "Cache-Control": "public, max-age=300",
                    **CORS_HEADERS,
                },
            )

        if method == "GET" and path.startswith("/s/"):
            rest = path.removeprefix("/s/")
            provider_match = re.fullmatch(
                r"([A-Za-z0-9_-]{8,24})/provider/(\d+)", rest
            )
            if provider_match:
                try:
                    return await self._handle_provider(
                        provider_match.group(1), int(provider_match.group(2))
                    )
                except SubscriptionFetchError as exc:
                    return _json_response(exc.status_code, {"error": str(exc)})
                except ValueError as exc:
                    return _json_response(400, {"error": str(exc)})
                except RuntimeError as exc:
                    return _json_response(503, {"error": str(exc)})
                except Exception:
                    logging.exception("Provider fetch failed")
                    return _json_response(500, {"error": "订阅拉取失败"})
            profile_id = rest
            if not re.fullmatch(r"[A-Za-z0-9_-]{8,24}", profile_id):
                return _json_response(404, {"error": "订阅配置不存在"})
            try:
                origin = f"{parsed.scheme}://{parsed.netloc}"
                return await self._handle_saved_profile(profile_id, origin)
            except SubscriptionFetchError as exc:
                return _json_response(exc.status_code, {"error": str(exc)})
            except ValueError as exc:
                return _json_response(400, {"error": str(exc)})
            except RuntimeError as exc:
                return _json_response(503, {"error": str(exc)})
            except Exception:
                logging.exception("Saved subscription conversion failed")
                return _json_response(500, {"error": "订阅配置转换失败"})

        if path == "/mcp":
            return await self._handle_mcp(request, method, parsed)

        if method == "POST" and path == "/api/session":
            return await self._handle_session_login(request)

        if method == "POST" and path == "/api/session/logout":
            return self._handle_session_logout()

        if not _is_authorized(request, self.env, query):
            return _json_response(401, {"error": "Unauthorized"})

        try:
            if path == "/api/subscriptions" or path.startswith("/api/subscriptions/"):
                if not _api_key_from_env(self.env):
                    return _json_response(503, {"error": "订阅管理需要先配置 SUBSMITH_API_KEY"})
                return await self._handle_profiles(request, method, path)

            if method == "GET" and path == "/api/options":
                template_name = (query.get("template") or [DEFAULT_TEMPLATE])[0]
                template = await _load_template(self.env, template_name)
                if _template_format(template_name) == "mihomo":
                    options = get_mihomo_options(template)
                    options["format"] = "mihomo"
                    options["template"] = _resolve_template_name(template_name)
                    return _json_response(200, options, {"Cache-Control": "private, max-age=600"})
                options = get_template_options(template)
                options["format"] = "singbox"
                options["template"] = _resolve_template_name(template_name)
                return _json_response(200, options, {"Cache-Control": "private, max-age=600"})

            if method == "GET" and path in ("/sub", "/api/sub"):
                return await self._handle_sub(query)

            if method == "GET" and path == "/api":
                return self._handle_info()

            if method == "POST" and path in ("/api", "/"):
                return await self._handle_post(request)

            return _json_response(404, {"error": "Not found"})
        except SubscriptionFetchError as exc:
            return _json_response(exc.status_code, {"error": str(exc)})
        except ValueError as exc:
            return _json_response(400, {"error": str(exc)})
        except RuntimeError as exc:
            return _json_response(503, {"error": str(exc)})
        except Exception:
            logging.exception("Worker request failed")
            return _json_response(500, {"error": "转换失败，请检查订阅链接和模板"})

    async def _handle_session_login(self, request):
        """UI 用 API Key 换取签名会话 cookie，之后管理调用凭 cookie。"""
        expected = _api_key_from_env(self.env)
        if not expected:
            return _json_response(503, {"error": "未配置 SUBSMITH_API_KEY，无需登录"})
        provided = None
        auth = request.headers.get("Authorization") or request.headers.get("authorization")
        if auth:
            parts = str(auth).split()
            if len(parts) == 2 and parts[0].lower() == "bearer":
                provided = parts[1]
        if provided is None:
            raw = await request.text()
            if raw and str(raw).strip():
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    return _json_response(400, {"error": "请求 JSON 无效"})
                if isinstance(payload, dict):
                    candidate = payload.get("api_key")
                    if isinstance(candidate, str):
                        provided = candidate
        if provided is None or not hmac.compare_digest(provided, expected):
            return _json_response(401, {"error": "API Key 无效"})
        token = _make_session_token(expected)
        return _json_response(
            200,
            {"ok": True},
            {"Set-Cookie": _session_cookie_header(token, SESSION_TTL_SECONDS)},
        )

    def _handle_session_logout(self):
        return _json_response(
            200,
            {"ok": True},
            {"Set-Cookie": _session_cookie_header("", 0)},
        )

    def _profile_kv(self):
        binding = getattr(self.env, "SUBSCRIPTIONS", None)
        if binding is None:
            raise RuntimeError("请为 Worker 配置名为 SUBSCRIPTIONS 的 KV namespace")
        return binding

    async def _read_profile(self, profile_id):
        value = await self._profile_kv().get(PROFILE_PREFIX + profile_id)
        if not value:
            return None
        return json.loads(value) if isinstance(value, str) else value

    def _profile_summary(self, profile_id, profile):
        source = "urls" if "urls" in profile else "contents"
        return {
            "id": profile_id,
            "name": profile["name"],
            "source_type": source,
            "source_count": len(profile[source]),
            "template": profile.get("template", DEFAULT_TEMPLATE),
            "custom_template_format": (
                "yaml"
                if "template_yaml" in profile
                else "json"
                if "template_json" in profile
                else None
            ),
            "has_template_options": "template_options" in profile,
            "node_filter": profile.get("node_filter", {}),
            "created_at": profile["created_at"],
            "updated_at": profile["updated_at"],
            "short_path": f"/s/{profile_id}",
        }

    async def _handle_profiles(self, request, method, path):
        binding = self._profile_kv()
        profile_id = path.removeprefix("/api/subscriptions").strip("/")
        if method == "POST" and profile_id.endswith("/reset-token"):
            # 单条令牌重置：记录迁到新 ID，旧 /s/ 链接随即失效
            target_id = profile_id[: -len("/reset-token")]
            existing = await self._read_profile(target_id)
            if existing is None:
                return _json_response(404, {"error": "订阅配置不存在"})
            record = dict(existing)
            record["updated_at"] = datetime.now(timezone.utc).isoformat(
                timespec="seconds"
            )
            for _ in range(5):
                new_id = secrets.token_urlsafe(18)
                if await self._read_profile(new_id) is None:
                    break
            else:
                raise RuntimeError("无法生成唯一的短链接 ID")
            await binding.put(
                PROFILE_PREFIX + new_id, json.dumps(record, ensure_ascii=False)
            )
            await binding.delete(PROFILE_PREFIX + target_id)
            return _json_response(200, self._profile_summary(new_id, record))
        if method == "GET":
            if profile_id:
                profile = await self._read_profile(profile_id)
                if profile is None:
                    return _json_response(404, {"error": "订阅配置不存在"})
                return _json_response(200, {"id": profile_id, **profile})
            page = await binding.list({"prefix": PROFILE_PREFIX, "limit": MAX_PROFILE_COUNT})
            summaries = []
            for key in page.get("keys", []):
                key_name = key["name"] if isinstance(key, dict) else key.name
                current_id = key_name.removeprefix(PROFILE_PREFIX)
                profile = await self._read_profile(current_id)
                if profile is not None:
                    summaries.append(self._profile_summary(current_id, profile))
            summaries.sort(key=lambda item: item["updated_at"], reverse=True)
            return _json_response(200, summaries)

        if method not in ("POST", "PATCH", "PUT", "DELETE"):
            return _json_response(405, {"error": "Method not allowed"})
        if method == "DELETE":
            if not profile_id:
                return _json_response(404, {"error": "Not found"})
            existing = await self._read_profile(profile_id)
            if existing is None:
                return _json_response(404, {"error": "订阅配置不存在"})
            await binding.delete(PROFILE_PREFIX + profile_id)
            return _json_response(200, {"deleted": True})

        raw = await request.text()
        if not raw or len(raw.encode("utf-8")) > MAX_BODY_BYTES:
            return _json_response(413, {"error": "请求体为空或超过 2 MiB"})
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("请求 JSON 根节点必须是对象")
        if method == "POST":
            if profile_id:
                return _json_response(404, {"error": "Not found"})
            record = _validate_profile(payload)
            for _ in range(5):
                # 新令牌加长到 24 字符；旧 16 字符令牌记录继续可用
                profile_id = secrets.token_urlsafe(18)
                if await self._read_profile(profile_id) is None:
                    break
            else:
                raise RuntimeError("无法生成唯一的短链接 ID")
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            record.update({"created_at": now, "updated_at": now})
        else:
            if not profile_id:
                return _json_response(404, {"error": "Not found"})
            existing = await self._read_profile(profile_id)
            if existing is None:
                return _json_response(404, {"error": "订阅配置不存在"})
            record = _validate_profile({**existing, **payload})
            record["created_at"] = existing["created_at"]
            record["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        await binding.put(PROFILE_PREFIX + profile_id, json.dumps(record, ensure_ascii=False))
        return _json_response(
            201 if method == "POST" else 200,
            self._profile_summary(profile_id, record),
        )

    async def _convert_saved_profile(self, profile_id, origin="", template_override=None):
        """把已保存方案转换为配置文本，返回 (kind, text, node_count)。

        kind 为 "json"（sing-box）或 "yaml"（mihomo）；provider 形态
        node_count 为 None。template_override 给定时改用该内置模板，
        忽略方案的自定义模板与 template_options（MCP 只读转换用）。
        """
        profile = await self._read_profile(profile_id)
        if profile is None:
            raise LookupError("订阅配置不存在")
        if template_override:
            template_id = _resolve_template_id(template_override)
            template_format = _template_format(template_override)
            has_custom_template = False
            effective_template = template_override
        else:
            template_id = None
            template_format = "singbox"
            has_custom_template = (
                "template_json" in profile or "template_yaml" in profile
            )
            effective_template = profile.get("template", DEFAULT_TEMPLATE)
            if not has_custom_template:
                template_id = _resolve_template_id(effective_template)
                template_format = _template_format(effective_template)
            elif "template_yaml" in profile:
                template_format = "mihomo"
        if template_id == PROVIDER_TEMPLATE_ID:
            # proxy-providers 形态：provider 地址指向本服务的按来源端点
            # /s/{id}/provider/{n}，源订阅地址只留在方案记录里、不进
            # 客户端配置；端点被拉取时实时回源（见 _handle_provider）
            if "urls" not in profile:
                raise ValueError("mihomo-sub 模板的订阅配置必须使用订阅链接来源")
            template = await _load_template(self.env, effective_template)
            if not template_override and profile.get("template_options") is not None:
                template = apply_mihomo_options(
                    template, profile["template_options"]
                )
            endpoint_urls = [
                f"{origin}/s/{profile_id}/provider/{index}"
                for index in range(1, len(profile["urls"]) + 1)
            ]
            config, _provider_count = build_provider_config(
                template, endpoint_urls
            )
            return "yaml", dump_mihomo_yaml(config), None
        if "urls" in profile:
            contents = [await _fetch_subscription(url) for url in profile["urls"]]
        else:
            contents = profile["contents"]
        template = (
            _load_custom_template(profile["template_json"])
            if has_custom_template and "template_json" in profile
            else _load_custom_template_yaml(profile["template_yaml"])
            if has_custom_template and "template_yaml" in profile
            else await _load_template(self.env, effective_template)
        )
        if (
            not template_override
            and not has_custom_template
            and profile.get("template_options") is not None
        ):
            if template_format == "mihomo":
                template = apply_mihomo_options(
                    template, profile["template_options"]
                )
            else:
                template = apply_template_options(template, profile["template_options"])
        kind, body, node_count = _convert(
            contents, template, profile.get("node_filter", {}), template_format
        )
        if kind == "yaml":
            return "yaml", body, node_count
        return "json", json.dumps(body, ensure_ascii=False, indent=2), node_count

    async def _handle_saved_profile(self, profile_id, origin=""):
        try:
            kind, text, _node_count = await self._convert_saved_profile(
                profile_id, origin
            )
        except LookupError:
            return _json_response(404, {"error": "订阅配置不存在"})
        if kind == "yaml":
            return _yaml_response(text, f"mihomo-{profile_id}.yaml")
        return Response(
            text,
            status=200,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Cache-Control": "public, max-age=60",
                "Content-Disposition": f'inline; filename="sing-box-{profile_id}.json"',
                **CORS_HEADERS,
            },
        )

    async def _handle_provider(self, profile_id, index):
        """mihomo-sub 的按来源 provider 端点：实时回源拉取该方案的第
        index 条源订阅，转换后只返回 proxies 一节。与 /s/{id} 同属能力
        链接模型（方案 ID 即凭证），不要求 API Key。"""
        profile = await self._read_profile(profile_id)
        if profile is None:
            return _json_response(404, {"error": "订阅配置不存在"})
        template_id = None
        if "template_json" not in profile and "template_yaml" not in profile:
            try:
                template_id = _resolve_template_id(
                    profile.get("template", DEFAULT_TEMPLATE)
                )
            except ValueError:
                template_id = None
        if template_id != PROVIDER_TEMPLATE_ID or "urls" not in profile:
            return _json_response(404, {"error": "订阅配置不存在"})
        urls = profile["urls"]
        if index < 1 or index > len(urls):
            return _json_response(404, {"error": "订阅配置不存在"})
        content = await _fetch_subscription(urls[index - 1])
        text, _node_count = convert_content_to_provider_yaml(
            content, profile.get("node_filter", {})
        )
        return _yaml_response(text, f"provider-{index}.yaml")

    # --- MCP 只读端点（Streamable HTTP，无状态）---
    # 设计：~/workspace/proactivity/subsmith-mcp-design-20261223.md
    # 只暴露 list_templates / convert_by_scheme / validate_config 三个
    # 只读工具；鉴权复用管理侧 X-API-Key / Bearer（不认会话 cookie，
    # agent 客户端没有浏览器会话）；不接受原始订阅 URL 作参数。

    async def _handle_mcp(self, request, method, parsed):
        if method != "POST":
            return _json_response(
                405, {"error": "MCP 端点只接受 POST（无状态 Streamable HTTP）"}
            )
        # Origin 校验（MCP 规范防 DNS rebinding）：带 Origin 时必须与
        # 本站同源；非浏览器 agent 客户端通常不带 Origin，放行。
        origin_header = request.headers.get("Origin") or request.headers.get("origin")
        if origin_header:
            expected_origin = f"{parsed.scheme}://{parsed.netloc}"
            if str(origin_header).rstrip("/") != expected_origin:
                return _json_response(403, {"error": "Origin 不允许"})
        api_key = _api_key_from_env(self.env)
        if not api_key:
            return _json_response(503, {"error": "MCP 需要先配置 SUBSMITH_API_KEY"})
        provided = None
        auth = request.headers.get("Authorization") or request.headers.get("authorization")
        if auth:
            parts = str(auth).split()
            if len(parts) == 2 and parts[0].lower() == "bearer":
                provided = parts[1]
        if provided is None:
            provided = request.headers.get("X-API-Key") or request.headers.get("x-api-key")
        if not provided or not hmac.compare_digest(str(provided), api_key):
            return _json_response(401, {"error": "Unauthorized"})
        if not _mcp_rate_limit_ok(api_key):
            return _json_response(429, {"error": "MCP 调用过于频繁，请稍后再试"})

        raw = await request.text()
        if not raw or len(str(raw).encode("utf-8")) > MAX_BODY_BYTES:
            return _mcp_error(None, -32600, "请求体为空或超过 2 MiB")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return _mcp_error(None, -32700, "Parse error")
        if not isinstance(payload, dict):
            return _mcp_error(None, -32600, "Invalid Request")
        rpc_id = payload.get("id")
        rpc_method = payload.get("method")
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
        origin = f"{parsed.scheme}://{parsed.netloc}"

        if rpc_method == "initialize":
            requested = params.get("protocolVersion")
            version = (
                requested
                if requested in _MCP_PROTOCOL_VERSIONS
                else _MCP_PROTOCOL_VERSIONS[0]
            )
            return _mcp_result(
                rpc_id,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "subsmith", "version": "1.0.0"},
                    "instructions": (
                        "SubSmith 只读转换工具：列模板、按方案令牌转换、"
                        "校验配置结构。不接受原始订阅 URL，只接受已保存"
                        "方案的 /s/ 令牌。"
                    ),
                },
            )
        if isinstance(rpc_method, str) and rpc_method.startswith("notifications/"):
            return Response("", status=202, headers=CORS_HEADERS)
        if rpc_method == "ping":
            return _mcp_result(rpc_id, {})
        if rpc_method == "tools/list":
            return _mcp_result(rpc_id, {"tools": _MCP_TOOLS})
        if rpc_method == "tools/call":
            return await self._mcp_tools_call(rpc_id, params, origin)
        return _mcp_error(rpc_id, -32601, f"Method not found: {rpc_method}")

    async def _mcp_tools_call(self, rpc_id, params, origin):
        name = params.get("name")
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
        started = time.time()
        token_hint = arguments.get("scheme_token")
        audit = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "tool": name,
            "scheme_token": _mask_token(token_hint) if isinstance(token_hint, str) else None,
        }
        try:
            if name == "list_templates":
                result = await self._mcp_list_templates()
            elif name == "convert_by_scheme":
                result = await self._mcp_convert_by_scheme(arguments, origin)
            elif name == "validate_config":
                result = _mcp_validate_config(arguments)
            else:
                return _mcp_error(rpc_id, -32602, f"Unknown tool: {name}")
        except (ValueError, LookupError, SubscriptionFetchError, RuntimeError) as exc:
            audit.update(
                ok=False,
                error=str(exc)[:200],
                duration_ms=int((time.time() - started) * 1000),
            )
            logging.info("mcp_audit %s", json.dumps(audit, ensure_ascii=False))
            code = (
                "invalid_argument" if isinstance(exc, ValueError)
                else "not_found" if isinstance(exc, LookupError)
                else "fetch_failed" if isinstance(exc, SubscriptionFetchError)
                else "internal"
            )
            payload = {"error": {"code": code, "message": str(exc)}}
            return _mcp_result(
                rpc_id,
                {
                    "content": [
                        {"type": "text", "text": json.dumps(payload, ensure_ascii=False)}
                    ],
                    "structuredContent": payload,
                    "isError": True,
                },
            )
        text = result["content"][0]["text"] if result.get("content") else ""
        audit.update(
            ok=True,
            result_bytes=len(text.encode("utf-8")),
            duration_ms=int((time.time() - started) * 1000),
        )
        logging.info("mcp_audit %s", json.dumps(audit, ensure_ascii=False))
        return _mcp_result(rpc_id, result)

    async def _mcp_list_templates(self):
        templates = []
        for template_id, info in _TEMPLATES.items():
            template = await _load_template(self.env, template_id)
            if info["format"] == "mihomo":
                options = get_mihomo_options(template)
            else:
                options = get_template_options(template)
            templates.append(
                {
                    "id": template_id,
                    "label": info["label"],
                    "file": info["file"],
                    "format": info["format"],
                    "options": options,
                }
            )
        payload = {"templates": templates, "default_template": DEFAULT_TEMPLATE}
        text = json.dumps(payload, ensure_ascii=False)
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": payload,
            "isError": False,
        }

    async def _mcp_convert_by_scheme(self, arguments, origin):
        token = arguments.get("scheme_token")
        if not isinstance(token, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{8,24}", token.strip()
        ):
            raise ValueError(
                "scheme_token 必须是已保存方案的 /s/ 令牌（8-24 位）；"
                "不接受原始订阅 URL"
            )
        template = arguments.get("template")
        if template is not None and not isinstance(template, str):
            raise ValueError("template 必须是模板名称")
        kind, text, node_count = await self._convert_saved_profile(
            token.strip(), origin, template_override=template
        )
        structured = {
            "format": "mihomo-yaml" if kind == "yaml" else "singbox-json",
            "node_count": node_count,
            "bytes": len(text.encode("utf-8")),
        }
        if arguments.get("report_only"):
            # Redacted report: node tags/types only, no credentials,
            # no config text into the agent context.
            tags, types = [], {}
            try:
                if kind == "yaml":
                    proxies = (yaml.safe_load(text) or {}).get("proxies") or []
                    items = [
                        (p.get("name"), p.get("type"))
                        for p in proxies if isinstance(p, dict)
                    ]
                else:
                    outbounds = (json.loads(text) or {}).get("outbounds") or []
                    items = [
                        (o.get("tag"), o.get("type"))
                        for o in outbounds if isinstance(o, dict)
                    ]
                for tag, typ in items:
                    if isinstance(tag, str):
                        tags.append(tag)
                    if isinstance(typ, str):
                        types[typ] = types.get(typ, 0) + 1
            except Exception:
                pass
            structured.update({"report_only": True, "tags": tags, "types": types})
            return {
                "content": [
                    {"type": "text", "text": json.dumps(structured, ensure_ascii=False)}
                ],
                "structuredContent": structured,
                "isError": False,
            }
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": structured,
            "isError": False,
        }

    def _handle_info(self):
        return _json_response(
            200,
            {
                "name": "SubSmith",
                "platform": "cloudflare-workers",
                "methods": [
                    "GET /",
                    "GET /sub",
                    "GET /api/sub",
                    "GET /s/{id}",
                    "GET /s/{id}/provider/{n}",
                    "GET/POST /api/subscriptions",
                    "GET/PATCH/DELETE /api/subscriptions/{id}",
                    "POST /api/subscriptions/{id}/reset-token",
                    "POST /api/session",
                    "POST /api/session/logout",
                    "GET /api/options",
                    "GET /api",
                    "POST /api",
                    "POST /mcp",
                ],
                "templates": sorted(set(TEMPLATE_ALIASES.values())),
                "template_aliases": _short_aliases(),
                "template_formats": _template_formats(),
                "default_template": DEFAULT_TEMPLATE,
                "web_ui": "/",
                "subscription": {
                    "path": "/sub",
                    "query": {
                        "url": "原订阅链接（必填）",
                        "urls": "多个订阅，逗号分隔（可选）",
                        "template": "phone | linux | windows | momo | mihomo | mihomo-sub（默认 phone；mihomo-sub 需先保存为方案、再经 /s/{id} 拉取）",
                        "auth": "管理接口需请求头 Bearer / X-API-Key 或 UI 会话 cookie（POST /api/session 换取）；?api_key= 查询参数已停用。客户端拉取请使用已保存方案的 /s/{id} 令牌链接",
                    },
                    "example": "/sub?url=https%3A%2F%2Fexample.com%2Fsubscribe&template=phone",
                },
                "request": {
                    "content": "YAML 或订阅文本",
                    "url": "远程订阅链接",
                    "template": "内置模板文件名或短名",
                    "template_json": "自定义 sing-box JSON 模板对象",
                    "template_yaml": "自定义 mihomo YAML 模板文本",
                },
            },
        )

    async def _handle_sub(self, query: dict):
        urls = _collect_urls(query)
        if not urls:
            raise ValueError(
                "请提供订阅链接参数 url，例如 /sub?url=https%3A%2F%2Fexample.com%2Fsub&template=phone"
            )
        template_name = (query.get("template") or [DEFAULT_TEMPLATE])[0]
        if _resolve_template_id(template_name) == PROVIDER_TEMPLATE_ID:
            # provider 地址必须指向已保存方案的按来源端点，一次性链接
            # 没有方案 ID 可供寻址，明确报错引导先保存方案
            raise ValueError(
                "mihomo-sub 模板的 provider 地址指向已保存方案的按来源端点，"
                "一次性链接无法生成：请先在订阅管理中保存方案，再通过 /s/{id} 链接拉取"
            )
        contents = [await _fetch_subscription(u) for u in urls]
        template = await _load_template(self.env, template_name)
        options_param = (query.get("options") or [None])[0]
        if options_param:
            try:
                template_options = json.loads(options_param)
            except json.JSONDecodeError as exc:
                raise ValueError("options 参数必须是 JSON 对象") from exc
            if not isinstance(template_options, dict):
                raise ValueError("options 参数必须是 JSON 对象")
            if _template_format(template_name) == "mihomo":
                template = apply_mihomo_options(template, template_options)
            else:
                template = apply_template_options(template, template_options)
        kind, body, _node_count = _convert(
            contents, template, template_format=_template_format(template_name)
        )
        if kind == "yaml":
            return _yaml_response(body, "mihomo.yaml")
        body = json.dumps(body, ensure_ascii=False, indent=2)
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": "public, max-age=60",
            "Content-Disposition": 'inline; filename="sing-box.json"',
            **CORS_HEADERS,
        }
        return Response(body, status=200, headers=headers)

    async def _handle_post(self, request):
        raw = await request.text()
        if not raw or not str(raw).strip():
            raise ValueError("请求体不能为空")
        if len(str(raw).encode("utf-8")) > MAX_BODY_BYTES:
            raise ValueError("请求体不能超过 2 MiB")

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"请求 JSON 无效：{exc.msg}") from exc

        if not isinstance(payload, dict):
            raise ValueError("请求 JSON 根节点必须是对象")

        template_obj = None
        template_name = payload.get("template", DEFAULT_TEMPLATE)
        template_id = None
        template_format = "singbox"
        if "template_yaml" in payload:
            if "template" in payload:
                raise ValueError("template 与 template_yaml 不能同时使用")
            if "template_json" in payload:
                raise ValueError("template_json 与 template_yaml 不能同时使用")
            template_obj = _load_custom_template_yaml(payload["template_yaml"])
            template_format = "mihomo"
        elif "template_json" in payload:
            if "template" in payload:
                raise ValueError("template 与 template_json 不能同时使用")
            template_obj = _load_custom_template(payload["template_json"])
        else:
            template_id = _resolve_template_id(template_name)
            template_format = _template_format(template_name)
            template_obj = await _load_template(self.env, template_name)

        if payload.get("template_options") is not None:
            if "template_json" in payload or "template_yaml" in payload:
                raise ValueError("自定义模板不能与 template_options 同时使用")
            if not isinstance(payload["template_options"], dict):
                raise ValueError("template_options 必须是对象")
            if template_format == "mihomo":
                template_obj = apply_mihomo_options(
                    template_obj, payload["template_options"]
                )
            else:
                template_obj = apply_template_options(
                    template_obj, payload["template_options"]
                )

        if template_id == PROVIDER_TEMPLATE_ID:
            # provider 地址必须指向已保存方案的按来源端点，一次性转换
            # 没有方案 ID 可供寻址，明确报错引导先保存方案
            raise ValueError(
                "mihomo-sub 模板的 provider 地址指向已保存方案的按来源端点，"
                "一次性转换无法生成：请先在订阅管理中保存方案，再通过 /s/{id} 链接拉取"
            )

        contents: list[str] = []
        if "url" in payload or "urls" in payload:
            urls = payload.get("urls")
            if urls is None:
                url = payload.get("url")
                urls = [url] if isinstance(url, str) else []
            if not isinstance(urls, list) or not urls:
                raise ValueError("请提供至少一个有效订阅链接")
            for item in urls:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError("请提供至少一个有效订阅链接")
                contents.append(await _fetch_subscription(item.strip()))
        else:
            raw_contents = payload.get("contents")
            if raw_contents is None:
                raw_contents = [payload.get("content")]
            if (
                not isinstance(raw_contents, list)
                or not raw_contents
                or any(
                    not isinstance(c, str) or not c.strip() for c in raw_contents
                )
            ):
                raise ValueError("请在 content 字段中提供 YAML 或订阅文本")
            contents = raw_contents

        kind, body, node_count = _convert(
            contents, template_obj, payload.get("node_filter"), template_format
        )
        if kind == "yaml":
            return _yaml_response(body, "mihomo.yaml")
        return _json_response(200, {"config": body, "node_count": node_count})
