#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""平台公共工具:HTTP 请求与文件名清洗。"""

import ipaddress
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

UA_DESKTOP = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36")
UA_MOBILE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
             "Mobile/15E148 Safari/604.1")

TIMEOUT = 15

# 限流/瞬态错误:B站 412、通用 429/5xx
RETRY_CODES = (412, 429, 500, 502, 503, 504)


def is_public_http_url(url):
    """只允许指向公网主机的 http/https 地址,拒绝 file:// 与内网目标。"""
    try:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            return False
        if parsed.username or parsed.password or not parsed.hostname:
            return False
        port = parsed.port or (443 if scheme == "https" else 80)
    except (TypeError, ValueError):
        return False
    try:
        infos = socket.getaddrinfo(parsed.hostname, port,
                                   type=socket.SOCK_STREAM)
    except (socket.gaierror, OSError, UnicodeError):
        return False
    if not infos:
        return False
    for info in infos:
        addr = info[4][0].split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return False
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global:
            return False
    return True


class _PublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_public_http_url(newurl):
            raise urllib.error.URLError("上游跳转地址不允许访问")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def safe_urlopen(req, timeout=TIMEOUT):
    """校验初始地址及每一次重定向,再打开请求。"""
    target = req.full_url if isinstance(req, urllib.request.Request) else req
    if not is_public_http_url(target):
        raise urllib.error.URLError("不允许访问非公网地址")
    opener = urllib.request.build_opener(_PublicRedirectHandler())
    return opener.open(req, timeout=timeout)


def http_get(url, headers=None, timeout=TIMEOUT, ua=UA_DESKTOP, retries=2):
    """发起 GET,自动跟随重定向,返回 (响应对象, 最终 URL)。

    412/429/5xx 等瞬态状态码退避重试(默认 2 次),避免 B站式限流直接报错。
    """
    h = {"User-Agent": ua}
    if headers:
        h.update(headers)
    last = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=h)
        try:
            resp = safe_urlopen(req, timeout=timeout)
            return resp, resp.geturl()
        except urllib.error.HTTPError as e:
            if e.code in RETRY_CODES and attempt < retries:
                last = e
                e.close()
                time.sleep(0.8 * (attempt + 1))
                continue
            raise
    raise last


def http_get_json(url, headers=None, timeout=TIMEOUT, ua=UA_DESKTOP):
    """GET 并解析 JSON。"""
    resp, _ = http_get(url, headers=headers, timeout=timeout, ua=ua)
    try:
        import json
        return json.loads(resp.read().decode("utf-8", "replace"))
    finally:
        resp.close()


def sanitize_filename(title, fallback, maxlen=80):
    """清洗标题为安全文件名(不含扩展名)。"""
    name = re.sub(r'[\\/:*?"<>|\r\n\t\x00-\x1f]', " ", title or "").strip()
    name = re.sub(r"\s+", " ", name)
    if not name:
        name = fallback
    return name[:maxlen]
