#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""视频下载统一入口(仅 Python 标准库,零依赖)。

启动:python3 server.py [--port 8420]
浏览器打开 http://127.0.0.1:8420

粘贴任意平台链接自动识别:视频号 / 抖音 / 快手 / 头条 / B站 / 小红书。
平台逻辑位于 platforms/ 模块,本文件只负责 HTTP 层与分发。

API:
  POST /api/parse   {"url", "p"?, "cookie"?, "sessdata"?} → 解析结果
  GET  /api/download?ticket=&mode=relay|redirect&qn=?
  GET  /api/size?ticket=&qn=?  → 探测下载文件大小
  GET  /api/config  → 服务端凭证配置状态

Agent API(解析需 Bearer 鉴权;下载链接凭短期 ticket):
  POST /api/agent/parse     {"url", "p"?} → 平台识别、元数据与下载链接
  GET  /api/agent/download?ticket=&mode=relay|redirect&qn=? → 浏览器可点击的下载入口

凭证(config.json 或环境变量,前端传入优先):
  yuanbao_cookie / YUANBAO_COOKIE   视频号元宝 Cookie
  sessdata      / BILI_SESSDATA     B站 SESSDATA(解锁 1080P+)
  agent_api_key / VIDEODL_AGENT_API_KEY  Agent API 鉴权密钥(至少 16 位)
"""

import argparse
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import platforms  # noqa: E402
from platforms.common import (  # noqa: E402
    UA_DESKTOP, is_public_http_url, safe_urlopen, sanitize_filename,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
DOWNLOAD_TICKET_TTL = 3600
MAX_DOWNLOAD_TICKETS = 2048
_DOWNLOAD_TICKETS = {}
_DOWNLOAD_TICKETS_LOCK = threading.Lock()

_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}


def load_config():
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)
            return cfg if isinstance(cfg, dict) else {}
    except (OSError, ValueError):
        return {}


def server_credential(kind):
    """kind: yuanbao | sessdata。环境变量优先于 config.json。"""
    cfg = load_config()
    if kind == "yuanbao":
        return (os.environ.get("YUANBAO_COOKIE", "").strip()
                or str(cfg.get("yuanbao_cookie", "") or "").strip())
    if kind == "sessdata":
        return (os.environ.get("BILI_SESSDATA", "").strip()
                or str(cfg.get("sessdata", "") or "").strip())
    return ""


def agent_api_key():
    """环境变量优先于 config.json；未配置或过短时拒绝 Agent API 访问。"""
    key = os.environ.get("VIDEODL_AGENT_API_KEY", "").strip()
    if not key:
        cfg = load_config()
        key = str(cfg.get("agent_api_key", "") or "").strip()
    return key if len(key) >= 16 else ""


def _truncate_utf8(text, max_bytes):
    """按 UTF-8 字节上限截断字符串,避免文件名超过文件系统限制。"""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    out = []
    used = 0
    for ch in text:
        size = len(ch.encode("utf-8"))
        if used + size > max_bytes:
            break
        out.append(ch)
        used += size
    return "".join(out).rstrip()


def fmt_duration(ms):
    """把毫秒时长格式化为文件名友好的短文本。"""
    try:
        seconds = max(0, int(int(ms) / 1000))
    except (TypeError, ValueError):
        return ""
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return "%dh%02dm" % (hours, minutes)
    if minutes:
        return "%dm%02ds" % (minutes, secs)
    return "%ds" % secs if seconds else ""


def _agent_metadata(mod, result):
    """提取 Agent 需要的统一视频元数据。"""
    quality = (result.get("qualityName") or result.get("definition")
               or result.get("codec") or "")
    cover = str(result.get("cover") or "").strip()
    if cover.startswith("http://"):
        cover = "https://" + cover[len("http://"):]
    if not cover.startswith("https://"):
        cover = ""
    metadata = {
        "platform": result.get("platform") or mod.KEY,
        "platformName": result.get("platformName") or mod.NAME,
        "title": str(result.get("title") or ""),
        "author": str(result.get("author") or ""),
        "cover": cover,
        "durationMs": int(result.get("durationMs") or 0),
        "durationText": fmt_duration(result.get("durationMs")),
        "quality": str(quality or ""),
    }
    if mod.KEY == "bilibili":
        metadata["page"] = int(result.get("selectedPage") or 1)
        metadata["pageCount"] = int(result.get("pageCount") or 1)
    return metadata


def build_agent_filename(metadata, mod_key, qn=None, quality_names=None):
    """生成包含平台、标题、作者、时长、清晰度/分P等信息的文件名。"""
    platform = sanitize_filename(metadata.get("platformName"), mod_key)
    title = sanitize_filename(metadata.get("title"), "%s_video" % mod_key)
    author = sanitize_filename(metadata.get("author"), "")
    duration = metadata.get("durationText") or ""
    quality = metadata.get("quality") or ""
    if mod_key == "bilibili":
        names = quality_names or {}
        if qn in names:
            quality = names[qn]
        page = int(metadata.get("page") or 1)
        page_count = int(metadata.get("pageCount") or 1)
        page_text = "P%02d" % page if page_count > 1 else ""
    else:
        page_text = ""
    parts = [
        _truncate_utf8(platform, 40),
        _truncate_utf8(title, 120),
        _truncate_utf8(author, 40),
        _truncate_utf8(duration, 24),
        _truncate_utf8(page_text, 16),
        _truncate_utf8(quality, 32),
    ]
    name = "_".join(p for p in parts if p)
    if len(name.encode("utf-8")) > 220:
        excess = len(name.encode("utf-8")) - 220
        max_title_bytes = max(24, len(parts[1].encode("utf-8")) - excess)
        parts[1] = _truncate_utf8(parts[1], max_title_bytes)
        name = "_".join(p for p in parts if p)
    return _truncate_utf8(name, 220) + ".mp4"


def _ticket_params(mod, result, opts):
    """仅保留平台下载所需字段,URL 必须由解析器给出且为 http/https。"""
    dp = result.get("downloadParams")
    if not isinstance(dp, dict):
        raise ValueError("解析结果缺少下载参数")
    if mod.KEY == "bilibili":
        bvid = str(dp.get("bvid") or "").strip()
        cid = str(dp.get("cid") or "").strip()
        if not re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid) or not cid.isdigit():
            raise ValueError("解析结果缺少有效的 B 站视频参数")
        try:
            qn = int(dp.get("qn"))
            page = int(dp.get("p") or 1)
            page_count = int(dp.get("pageCount") or 1)
        except (TypeError, ValueError):
            raise ValueError("解析结果缺少有效的 B 站清晰度或分 P 参数")
        sessdata = ((opts.get("sessdata") or "").strip()
                    or (opts.get("server_sessdata") or "").strip())
        params = {
            "bvid": bvid, "cid": cid, "qn": qn,
            "title": str(dp.get("title") or "")[:256],
            "p": page, "pageCount": page_count,
            "sessdata": sessdata,
        }
        allowed_qn = {qn}
        for item in result.get("qualities") or []:
            if isinstance(item, dict):
                try:
                    allowed_qn.add(int(item.get("qn")))
                except (TypeError, ValueError):
                    continue
        return params, allowed_qn

    url = str(dp.get("url") or "").strip()
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        parsed = None
    if (parsed is None or parsed.scheme.lower() not in ("http", "https")
            or not parsed.hostname):
        raise ValueError("解析返回的下载地址无效")
    params = {"url": url, "title": str(dp.get("title") or "")[:256]}
    if dp.get("id") is not None:
        params["id"] = str(dp.get("id"))[:256]
    if mod.KEY == "xiaohongshu":
        backups = []
        raw_backups = dp.get("backupUrls") or []
        if isinstance(raw_backups, list):
            for item in raw_backups[:8]:
                if not isinstance(item, str):
                    continue
                try:
                    p = urllib.parse.urlsplit(item.strip())
                except ValueError:
                    continue
                if p.scheme.lower() in ("http", "https") and p.hostname:
                    backups.append(item.strip())
        params["backupUrls"] = backups
    return params, set()


def create_download_ticket(mod, result, opts):
    """解析成功后签发服务端下载凭证,客户端不能自行指定上游 URL。"""
    if not result.get("isVideo"):
        return None
    params, allowed_qn = _ticket_params(mod, result, opts)
    metadata = _agent_metadata(mod, result)
    quality_names = {}
    if mod.KEY == "bilibili":
        for item in result.get("qualities") or []:
            if isinstance(item, dict) and item.get("qn") is not None:
                quality_names[int(item["qn"])] = str(item.get("name") or "")
    token = secrets.token_urlsafe(24)
    now = time.time()
    with _DOWNLOAD_TICKETS_LOCK:
        for key, entry in list(_DOWNLOAD_TICKETS.items()):
            if entry["expires"] <= now:
                del _DOWNLOAD_TICKETS[key]
        while len(_DOWNLOAD_TICKETS) >= MAX_DOWNLOAD_TICKETS:
            oldest = next(iter(_DOWNLOAD_TICKETS))
            del _DOWNLOAD_TICKETS[oldest]
        _DOWNLOAD_TICKETS[token] = {
            "platform": mod.KEY,
            "params": params,
            "allowed_qn": allowed_qn,
            "metadata": metadata,
            "quality_names": quality_names,
            "expires": now + DOWNLOAD_TICKET_TTL,
        }
    return token


def get_download_ticket(token):
    if not token:
        return None
    now = time.time()
    with _DOWNLOAD_TICKETS_LOCK:
        entry = _DOWNLOAD_TICKETS.get(token)
        if entry is None:
            return None
        if entry["expires"] <= now:
            del _DOWNLOAD_TICKETS[token]
            return None
        return {
            "platform": entry["platform"],
            "params": dict(entry["params"]),
            "allowed_qn": set(entry["allowed_qn"]),
            "metadata": dict(entry["metadata"]),
            "quality_names": dict(entry["quality_names"]),
        }


class Handler(BaseHTTPRequestHandler):
    server_version = "Haokan/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    # ---------- 工具 ----------

    def send_json(self, obj, status=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(raw)

    def absolute_url(self, path):
        """按当前请求的 Host 与反向代理协议拼出可直接点击的完整链接。"""
        host = (self.headers.get("Host") or "").strip()
        parsed_host = urllib.parse.urlsplit("http://" + host) if host else None
        if (parsed_host is None or parsed_host.netloc != host
                or not parsed_host.hostname or parsed_host.path
                or parsed_host.query or parsed_host.fragment):
            addr, port = self.server.server_address[:2]
            if ":" in addr and not addr.startswith("["):
                addr = "[%s]" % addr
            host = "%s:%d" % (addr, port)
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if proto not in ("http", "https"):
            proto = "http"
        return "%s://%s%s" % (proto, host, path)

    def read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 1024 * 1024:
            return {}
        try:
            obj = json.loads(self.rfile.read(length).decode("utf-8"))
            return obj if isinstance(obj, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}

    def serve_static(self, rel):
        rel = urllib.parse.unquote(rel)
        full = os.path.normpath(os.path.join(STATIC_DIR, rel))
        if not full.startswith(STATIC_DIR) or not os.path.isfile(full):
            self.send_json({"error": "not found"}, 404)
            return
        ext = os.path.splitext(full)[1].lower()
        ctype = _CONTENT_TYPES.get(ext, "application/octet-stream")
        try:
            with open(full, "rb") as f:
                raw = f.read()
        except OSError:
            self.send_json({"error": "read error"}, 500)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    # ---------- 路由 ----------

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        path = parsed.path
        if path in ("/", "/index.html"):
            self.serve_static("index.html")
        elif path == "/api/config":
            self.send_json({
                "weixinCookie": bool(server_credential("yuanbao")),
                "bilibiliSessdata": bool(server_credential("sessdata")),
            })
        elif path == "/api/download":
            self.handle_download(qs)
        elif path == "/api/size":
            self.handle_size(qs)
        elif path == "/api/agent/download":
            mode = (qs.get("mode") or ["relay"])[0]
            if mode not in ("relay", "redirect"):
                self.send_agent_error("invalid_request", "未知下载模式:%s" % mode, 400)
                return
            self.handle_download(qs, agent=True)
        else:
            self.serve_static(path.lstrip("/"))

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/parse":
            self.handle_parse(self.read_json_body(), agent=False)
            return
        if parsed.path == "/api/agent/parse":
            if not self.require_agent_auth():
                return
            self.handle_parse(self.read_json_body(), agent=True)
            return
        self.send_json({"error": "未知路径"}, 404)

    def require_agent_auth(self):
        key = agent_api_key()
        if not key:
            self.send_json({
                "ok": False, "code": "auth_not_configured",
                "error": "Agent API 未配置鉴权密钥(至少 16 位)",
            }, 503)
            return False
        auth = self.headers.get("Authorization") or ""
        parts = auth.strip().split(None, 1)
        supplied = parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else ""
        if not supplied or not hmac.compare_digest(
                supplied.encode("utf-8"), key.encode("utf-8")):
            self.send_json({
                "ok": False, "code": "unauthorized",
                "error": "API Key 缺失或无效",
            }, 401)
            return False
        return True

    def send_agent_error(self, code, message, status):
        self.send_json({"ok": False, "code": code, "error": message}, status)

    def handle_parse(self, body, agent=False):
        text = str(body.get("url") or "").strip()
        if not text:
            if agent:
                self.send_json({
                    "ok": False, "code": "invalid_request",
                    "error": "请输入链接或分享口令",
                }, 400)
            else:
                self.send_json({"error": "请输入链接或分享口令"}, 400)
            return
        mod = platforms.detect(text)
        if mod is None:
            if agent:
                self.send_json({
                    "ok": True, "supported": False, "code": "unsupported_platform",
                    "error": "暂不支持该平台",
                    "supportedPlatforms": [m.NAME for m in platforms.PLATFORMS],
                })
            else:
                self.send_json(
                    {"error": "未识别的链接平台,支持:视频号 / 抖音 / 快手 / 头条 / B站 / 小红书"}, 422)
            return
        opts = {
            "cookie": "" if agent else str(body.get("cookie") or ""),
            "sessdata": "" if agent else str(body.get("sessdata") or ""),
            "p": body.get("p"),
            "server_cookie": server_credential("yuanbao"),
            "server_sessdata": server_credential("sessdata"),
        }
        try:
            result = mod.parse(text, opts)
            ticket = create_download_ticket(mod, result, opts)
        except ValueError as e:
            if agent:
                self.send_json({
                    "ok": False, "code": "parse_failed", "error": str(e),
                }, 422)
            else:
                self.send_json({"error": str(e)}, 422)
            return
        except Exception as e:  # noqa: BLE001
            if agent:
                self.send_json({
                    "ok": False, "code": "internal_error",
                    "error": "解析出错:%s" % e,
                }, 500)
            else:
                self.send_json({"error": "解析出错:%s" % e}, 500)
            return
        result.setdefault("platform", mod.KEY)
        result.setdefault("platformName", mod.NAME)
        if ticket:
            result["downloadTicket"] = ticket
        result.pop("downloadParams", None)
        if agent:
            # Agent 只拿可点击的下载入口,不暴露平台原始 CDN 地址。
            result.pop("videoUrl", None)
            result.pop("backupUrls", None)
            result["ok"] = True
            result["supported"] = True
            metadata = _agent_metadata(mod, result)
            result["metadata"] = metadata
            result["durationText"] = metadata["durationText"]
            result["quality"] = metadata["quality"]
            if result.get("isVideo") and ticket:
                entry = get_download_ticket(ticket)
                filename = build_agent_filename(
                    entry["metadata"], mod.KEY, entry["params"].get("qn"),
                    entry["quality_names"])
                relay_path = "/api/agent/download?" + urllib.parse.urlencode({
                    "ticket": ticket, "mode": "relay",
                })
                direct_path = "/api/agent/download?" + urllib.parse.urlencode({
                    "ticket": ticket, "mode": "redirect",
                })
                result.update({
                    "downloadable": True,
                    "downloadUrlPath": relay_path,
                    "directDownloadUrlPath": direct_path,
                    "relayDownloadUrl": self.absolute_url(relay_path),
                    "directDownloadUrl": self.absolute_url(direct_path),
                    "downloadFilename": filename,
                    "downloadExpiresIn": DOWNLOAD_TICKET_TTL,
                    "downloadLinksExpireAt": int(time.time() + DOWNLOAD_TICKET_TTL),
                })
            else:
                result.update({
                    "downloadable": False, "code": "unsupported_content",
                    "error": result.get("reason") or "该内容暂不支持下载",
                })
        self.send_json(result)

    # ---------- 下载 ----------

    def resolve_final_url(self, url, headers):
        """服务端解析重定向链至最终地址(浏览器 CORS 无法通过无 ACAO 的中间 302)。"""

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, newheaders, newurl):
                return None

        opener = urllib.request.build_opener(NoRedirect)
        cur = url
        for _ in range(5):
            if not is_public_http_url(cur):
                raise ValueError("下载跳转地址不允许访问")
            req = urllib.request.Request(cur, headers=dict(headers or {}))
            req.add_header("User-Agent", UA_DESKTOP)
            try:
                with opener.open(req, timeout=20) as r:
                    r.read(0)
                    return cur
            except urllib.error.HTTPError as e:
                loc = e.headers.get("Location")
                if not loc:
                    return cur
                next_url = urllib.parse.urljoin(cur, loc)
                if not is_public_http_url(next_url):
                    raise ValueError("下载跳转地址不允许访问")
                cur = next_url
            except (urllib.error.URLError, OSError):
                return cur
        return cur

    def handle_download(self, qs, agent=False):
        def fail(code, message, status):
            if agent:
                self.send_agent_error(code, message, status)
            else:
                self.send_json({"error": message}, status)

        ticket = (qs.get("ticket") or [""])[0].strip()
        entry = get_download_ticket(ticket)
        if entry is None:
            fail("ticket_invalid", "下载凭证无效或已过期,请重新解析后再下载", 401)
            return
        key = entry["platform"]
        mod = platforms.get(key)
        if mod is None:
            fail("invalid_request", "未知平台:%s" % key, 400)
            return
        mode = (qs.get("mode") or ["relay"])[0]
        if mode not in ("relay", "redirect"):
            fail("invalid_request", "未知下载模式:%s" % mode, 400)
            return
        params = entry["params"]
        qn_raw = (qs.get("qn") or [""])[0].strip()
        if qn_raw and key == "bilibili":
            try:
                qn = int(qn_raw)
            except ValueError:
                fail("invalid_request", "无效的清晰度参数", 400)
                return
            if qn not in entry["allowed_qn"]:
                fail("invalid_request", "清晰度不在当前视频的可选范围内", 400)
                return
            params["qn"] = qn

        try:
            urls = mod.relay_urls(params)
        except ValueError as e:
            fail("download_unavailable", str(e), 422)
            return
        except Exception as e:  # noqa: BLE001
            fail("internal_error", "下载准备失败:%s" % e, 500)
            return
        if not urls:
            fail("download_unavailable", "未获取到下载地址", 422)
            return
        for u in urls:
            if not isinstance(u, str) or not is_public_http_url(u):
                fail("download_unavailable", "下载地址无效或指向非公网主机", 422)
                return

        filename = build_agent_filename(
            entry["metadata"], key, params.get("qn"), entry["quality_names"])
        headers = {}
        try:
            headers = mod.relay_headers(params) or {}
        except Exception:  # noqa: BLE001
            headers = {}

        # 302 直连(仅单段;多段自动转中转拼接)。
        # 中间跳 302 常不带 ACAO,浏览器 fetch 会在跳转处被 CORS 拦截,
        # 故服务端先解析到最终 CDN 地址,让浏览器只面对单跳。
        if mode == "redirect" and len(urls) == 1:
            try:
                target = self.resolve_final_url(urls[0], headers)
            except ValueError as e:
                fail("download_unavailable", str(e), 422)
                return
            self.send_response(302)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        # 中转:按序流式拼接所有分段;首段连接成功后才发响应头,
        # 失败时返回 502 明确报错,避免客户端拿到静默空文件
        sent = False
        try:
            for idx, u in enumerate(urls):
                req = urllib.request.Request(u)
                req.add_header("User-Agent", UA_DESKTOP)
                for k, v in headers.items():
                    req.add_header(k, v)
                upstream = None
                first = b""
                last_err = None
                ok = False
                attempts = 2 if idx == 0 else 1   # 首段瞬态错误重试一次
                for _ in range(attempts):
                    try:
                        up = safe_urlopen(req, timeout=30)
                        head = up.read(64 * 1024)
                        if not head:
                            up.close()
                            raise urllib.error.URLError("空响应")
                        upstream, first, ok = up, head, True
                        break
                    except urllib.error.HTTPError as e:
                        last_err = e              # 确定性错误(签名失效等),重试无意义
                        break
                    except (urllib.error.URLError, OSError) as e:
                        last_err = e
                        time.sleep(0.5)
                if not ok:
                    raise last_err
                if not sent:
                    # 首块数据已就绪才发响应头:杜绝静默空文件;
                    # 上游带 Content-Length 时透传,浏览器可显示进度与速度
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Accept-Ranges", "bytes")
                    ulen = upstream.headers.get("Content-Length")
                    if ulen and len(urls) == 1:
                        self.send_header("Content-Length", ulen)
                    quoted = urllib.parse.quote(filename.encode("utf-8"))
                    self.send_header("Content-Disposition",
                                     "attachment; filename*=UTF-8''%s" % quoted)
                    self.end_headers()
                    sent = True
                with upstream:
                    self.wfile.write(first)
                    while True:
                        chunk = upstream.read(64 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass  # 用户取消下载
        except urllib.error.HTTPError as e:
            self.log_message("上游下载错误: %s", e.code)
            if not sent:
                fail("download_failed", "下载链接已失效(%s),重新解析后再试" % e.code, 502)
        except (urllib.error.URLError, OSError) as e:
            self.log_message("上游下载异常: %s", e)
            if not sent:
                fail("download_failed", "上游连接失败,请重试:%s" % e, 502)

    def handle_size(self, qs):
        """返回下载文件大小;探测失败时返回 0,不影响正常下载。"""
        ticket = (qs.get("ticket") or [""])[0].strip()
        entry = get_download_ticket(ticket)
        if entry is None:
            self.send_json({"error": "下载凭证无效或已过期,请重新解析后再下载"}, 401)
            return
        key = entry["platform"]
        mod = platforms.get(key)
        if mod is None:
            self.send_json({"error": "未知平台:%s" % key}, 400)
            return
        params = entry["params"]
        qn_raw = (qs.get("qn") or [""])[0].strip()
        if qn_raw and key == "bilibili":
            try:
                qn = int(qn_raw)
            except ValueError:
                self.send_json({"error": "无效的清晰度参数"}, 400)
                return
            if qn not in entry["allowed_qn"]:
                self.send_json({"error": "清晰度不在当前视频的可选范围内"}, 400)
                return
            params["qn"] = qn

        try:
            urls = mod.relay_urls(params)
        except ValueError as e:
            self.send_json({"error": str(e)}, 422)
            return
        except Exception as e:  # noqa: BLE001
            self.send_json({"error": "大小探测准备失败:%s" % e}, 500)
            return
        if not urls:
            self.send_json({"error": "未获取到下载地址"}, 422)
            return
        for u in urls:
            if not isinstance(u, str) or not is_public_http_url(u):
                self.send_json({"error": "下载地址无效或指向非公网主机"}, 422)
                return
        headers = {}
        try:
            headers = mod.relay_headers(params) or {}
        except Exception:  # noqa: BLE001
            headers = {}

        size = 0
        for u in urls:
            req = urllib.request.Request(u)
            req.add_header("User-Agent", UA_DESKTOP)
            req.add_header("Range", "bytes=0-0")
            for k, v in headers.items():
                req.add_header(k, v)
            try:
                with safe_urlopen(req, timeout=12) as up:
                    ctype = (up.headers.get("Content-Type") or "").lower()
                    crange = up.headers.get("Content-Range") or ""
                    clen = up.headers.get("Content-Length") or ""
                    if "video" not in ctype and not crange and not clen:
                        continue
                    if crange and "/" in crange:
                        total = crange.rsplit("/", 1)[-1].strip()
                        if total.isdigit():
                            size += int(total)
                    elif clen.isdigit():
                        size += int(clen)
            except (urllib.error.HTTPError, urllib.error.URLError, OSError,
                    ValueError):
                continue
        self.send_json({"size": size, "sizeMB": round(size / 1048576, 1) if size else 0})


def main():
    ap = argparse.ArgumentParser(description="视频下载统一入口")
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("PORT", 8420)),
                    help="监听端口(默认 8420)")
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()

    try:
        httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as e:
        sys.exit("端口 %d 启动失败:%s" % (args.port, e))

    print("视频下载已启动: http://%s:%d" % (args.host, args.port))
    print("平台:%s" % " / ".join(m.NAME for m in platforms.PLATFORMS))
    print("服务端凭证: 视频号元宝 %s · B站 SESSDATA %s" % (
        "已配置" if server_credential("yuanbao") else "未配置",
        "已配置" if server_credential("sessdata") else "未配置"))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
        httpd.server_close()


if __name__ == "__main__":
    main()
