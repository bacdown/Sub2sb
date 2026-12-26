"""安全下载公网订阅内容。

防 SSRF 与 DNS rebinding（TOCTOU）：每一跳先解析并校验全部地址为
公网 IP，再按已校验的 IP 直连（TLS 的 SNI 与证书校验仍用原域名，
Host 头保持原域名），连接阶段不再做第二次 DNS 解析，域名在校验与
连接之间换 IP 也打不到内网。
"""

import http.client
import ipaddress
import socket
import ssl
import urllib.parse

from subscription_utils import (
    SubscriptionFetchError,
    SubscriptionTooLargeError,
    validate_public_url_syntax,
)

MAX_SUBSCRIPTION_BYTES = 2 * 1024 * 1024
FETCH_TIMEOUT_SECONDS = 30
MAX_REDIRECTS = 5
REDIRECT_STATUSES = {301, 302, 303, 307, 308}


def _resolve_public_addresses(parsed):
    """解析域名并校验全部地址为公网 IP，返回地址列表。"""
    port = parsed.port
    try:
        addresses = {
            result[4][0]
            for result in socket.getaddrinfo(
                parsed.hostname,
                port if port is not None else (443 if parsed.scheme == "https" else 80),
                type=socket.SOCK_STREAM,
            )
        }
    except socket.gaierror as exc:
        raise ValueError("无法解析订阅链接的服务器地址") from exc

    if not addresses or any(
        not ipaddress.ip_address(address).is_global for address in addresses
    ):
        raise ValueError("订阅链接不能指向内网或非公网地址")

    return sorted(addresses)


def validate_public_url(url):
    """Allow public HTTP(S) subscription URLs and reject private destinations."""
    parsed = validate_public_url_syntax(url)
    _resolve_public_addresses(parsed)
    return parsed


def _open_pinned_connection(parsed, address):
    """连接到已校验的 IP；TLS SNI/证书校验与 Host 仍用原域名。"""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    raw_socket = socket.create_connection(
        (address, port), timeout=FETCH_TIMEOUT_SECONDS
    )
    if parsed.scheme == "https":
        context = ssl.create_default_context()
        raw_socket = context.wrap_socket(
            raw_socket, server_hostname=parsed.hostname
        )
    if ":" in address:  # IPv6 字面量
        connection = http.client.HTTPConnection(
            f"[{address}]", port, timeout=FETCH_TIMEOUT_SECONDS
        )
    else:
        connection = http.client.HTTPConnection(
            address, port, timeout=FETCH_TIMEOUT_SECONDS
        )
    connection.sock = raw_socket
    return connection


def _fetch_once(url):
    """单跳请求：校验后按已校验 IP 直连，返回 (status, headers, data)。"""
    parsed = validate_public_url_syntax(url)
    addresses = _resolve_public_addresses(parsed)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    host_header = parsed.hostname
    if parsed.port is not None:
        host_header = f"{host_header}:{parsed.port}"
    headers = {
        "User-Agent": "SubSmith/1.0",
        "Host": host_header,
        "Accept-Encoding": "identity",
        "Connection": "close",
    }
    last_error = None
    for address in addresses:
        connection = None
        try:
            connection = _open_pinned_connection(parsed, address)
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            data = response.read(MAX_SUBSCRIPTION_BYTES + 1)
            return response.status, response.headers, data
        except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
            last_error = exc
        finally:
            if connection is not None:
                connection.close()
    raise SubscriptionFetchError("下载订阅失败：远程服务器无法访问") from last_error


def fetch_remote_subscription(url):
    """Fetch a bounded subscription response without private redirects."""
    current_url = url
    for redirect_count in range(MAX_REDIRECTS + 1):
        status, headers, data = _fetch_once(current_url)
        if status in REDIRECT_STATUSES:
            if redirect_count >= MAX_REDIRECTS:
                raise ValueError("订阅链接重定向次数过多")
            location = headers.get("location")
            if not location:
                raise ValueError("订阅服务器返回了无效的重定向")
            # 下一跳在 _fetch_once 内重新解析、校验并按新 IP 直连
            current_url = urllib.parse.urljoin(current_url, location)
            continue
        break

    if status < 200 or status >= 300:
        raise SubscriptionFetchError(f"下载订阅失败：HTTP {status}")
    if len(data) > MAX_SUBSCRIPTION_BYTES:
        raise SubscriptionTooLargeError("订阅内容不能超过 2 MiB")
    return data.decode("utf-8", errors="replace")
