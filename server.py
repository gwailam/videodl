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

Agent API(需 Bearer 鉴权):
  POST /api/agent/parse     {"url", "p"?} → 平台识别与下载凭证
  GET  /api/agent/download?ticket=&qn=?  → 中转下载(仅 relay)

凭证(config.json 或环境变量,前端传入优先):
  yuanbao_cookie / YUANBAO_COOKIE   视频号元宝 Cookie
  sessdata      / BILI_SESSDATA     B站 SESSDATA(解锁 1080P+)
  agent_api_key / VIDEODL_AGENT_API_KEY  Agent API 鉴权密钥(至少 16 位)
"""

import argparse
import hmac
import http.client
import json
import os
import re
import secrets
import sys
import tempfile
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
AGENT_TASK_TTL = 3600
MAX_AGENT_TASKS = 32
AGENT_TASK_MAX_CONCURRENT = 4
_DOWNLOAD_TICKETS = {}
_DOWNLOAD_TICKETS_LOCK = threading.Lock()
_AGENT_TASKS = {}
_AGENT_TASKS_LOCK = threading.Lock()
_AGENT_TASK_SEMAPHORE = threading.BoundedSemaphore(AGENT_TASK_MAX_CONCURRENT)
_AGENT_TASK_DIR = os.path.join(tempfile.gettempdir(), "videodl-agent-tasks")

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
    metadata = {
        "platform": result.get("platform") or mod.KEY,
        "platformName": result.get("platformName") or mod.NAME,
        "title": str(result.get("title") or ""),
        "author": str(result.get("author") or ""),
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


def _resolve_agent_params(entry, qs):
    """校验 Agent 任务参数,返回 (params, filename)。"""
    key = entry["platform"]
    mod = platforms.get(key)
    if mod is None:
        raise ValueError("未知平台:%s" % key)
    mode = (qs.get("mode") or ["relay"])[0]
    if mode != "relay":
        raise ValueError("Agent 下载仅支持 relay 模式")
    params = dict(entry["params"])
    qn_raw = (qs.get("qn") or [""])[0].strip()
    if qn_raw and key == "bilibili":
        try:
            qn = int(qn_raw)
        except ValueError:
            raise ValueError("无效的清晰度参数")
        if qn not in entry["allowed_qn"]:
            raise ValueError("清晰度不在当前视频的可选范围内")
        params["qn"] = qn
    filename = build_agent_filename(
        entry["metadata"], key, params.get("qn"), entry["quality_names"])
    return mod, params, filename


def _fetch_agent_file(mod, params, filename, dest):
    """后台拉取视频到临时文件,支持分段拼接、断点续传和瞬时重试。"""
    headers = {}
    try:
        headers = mod.relay_headers(params) or {}
    except Exception:  # noqa: BLE001
        headers = {}
    last_err = None
    for attempt in range(3):
        try:
            urls = mod.relay_urls(params)
            if not urls:
                raise ValueError("未获取到下载地址")
            for u in urls:
                if not isinstance(u, str) or not is_public_http_url(u):
                    raise ValueError("下载地址无效或指向非公网主机")
            total = 0
            task_id = os.path.basename(dest).rsplit(".", 1)[0]
            with _AGENT_TASKS_LOCK:
                task = _AGENT_TASKS.get(task_id)
                if task:
                    task["progressBytes"] = 0
                    task["updatedAt"] = time.time()
            with open(dest, "wb") as out:
                for u in urls:
                    segment_start = total
                    resumed = False
                    for resume in range(4):
                        req = urllib.request.Request(u)
                        req.add_header("User-Agent", UA_DESKTOP)
                        for k, v in headers.items():
                            req.add_header(k, v)
                        offset = total - segment_start
                        if offset:
                            req.add_header("Range", "bytes=%d-" % offset)
                        interrupted = False
                        try:
                            with safe_urlopen(req, timeout=60) as up:
                                if offset and getattr(up, "status", 200) == 200:
                                    # 上游不支持 Range,不能把整段重复追加到已有内容后。
                                    raise RuntimeError("上游不支持断点续传,改用整段重试")
                                content_length = up.headers.get("Content-Length")
                                content_range = up.headers.get("Content-Range")
                                segment_remaining = None
                                if content_range and "/" in content_range:
                                    tail = content_range.rsplit("/", 1)[-1].strip()
                                    if tail.isdigit():
                                        segment_remaining = int(tail) - offset
                                elif content_length and content_length.isdigit():
                                    segment_remaining = int(content_length)
                                while True:
                                    try:
                                        chunk = up.read(64 * 1024)
                                    except (OSError, http.client.HTTPException):
                                        interrupted = True
                                        break
                                    if not chunk:
                                        break
                                    out.write(chunk)
                                    total += len(chunk)
                                    with _AGENT_TASKS_LOCK:
                                        task = _AGENT_TASKS.get(task_id)
                                        if task:
                                            task["progressBytes"] = total
                                            task["updatedAt"] = time.time()
                        except urllib.error.HTTPError:
                            raise
                        except (urllib.error.URLError, OSError,
                                http.client.HTTPException):
                            interrupted = True
                        downloaded = total - segment_start
                        if not interrupted:
                            if segment_remaining is not None and downloaded < segment_remaining:
                                interrupted = True
                            else:
                                resumed = True
                                break
                        if downloaded == 0:
                            raise RuntimeError("上游连接失败:未收到数据")
                        if resume < 3:
                            time.sleep(1.0 + resume)
                    if not resumed:
                        raise RuntimeError("上游连接失败:多次续传未完成")
            return total
        except urllib.error.HTTPError as e:
            last_err = RuntimeError("上游下载错误:%s" % e.code)
        except (urllib.error.URLError, OSError) as e:
            last_err = RuntimeError("上游连接失败:%s" % e)
        except (ValueError, RuntimeError) as e:
            last_err = e
        try:
            os.remove(dest)
        except OSError:
            pass
        if attempt < 2:
            time.sleep(1.0 + attempt)
    raise last_err or RuntimeError("下载失败")


def _run_agent_task(task_id):
    with _AGENT_TASKS_LOCK:
        task = _AGENT_TASKS.get(task_id)
        if not task:
            return
        task["status"] = "downloading"
        task["updatedAt"] = time.time()
    try:
        with _AGENT_TASK_SEMAPHORE:
            entry = get_download_ticket(task["ticket"])
            if entry is None:
                raise ValueError("下载凭证无效或已过期,请重新解析后再下载")
            mod, params, filename = _resolve_agent_params(entry, task["query"])
            dest = os.path.join(_AGENT_TASK_DIR, task_id + ".mp4")
            size = _fetch_agent_file(mod, params, filename, dest)
        with _AGENT_TASKS_LOCK:
            task = _AGENT_TASKS.get(task_id)
            if task:
                task["status"] = "ready"
                task["sizeBytes"] = size
                task["updatedAt"] = time.time()
    except Exception as e:  # noqa: BLE001
        try:
            os.remove(os.path.join(_AGENT_TASK_DIR, task_id + ".mp4"))
        except OSError:
            pass
        with _AGENT_TASKS_LOCK:
            task = _AGENT_TASKS.get(task_id)
            if task:
                task["status"] = "failed"
                task["error"] = str(e)
                task["updatedAt"] = time.time()


def _agent_task_view(task_id):
    with _AGENT_TASKS_LOCK:
        task = _AGENT_TASKS.get(task_id)
        if not task:
            return None
        now = time.time()
        if task["status"] in ("ready", "failed") and task["expires"] <= now:
            path = task.get("filePath")
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass
            del _AGENT_TASKS[task_id]
            return None
        view = {
            "ok": True,
            "taskId": task["taskId"],
            "status": task["status"],
            "createdAt": task["createdAt"],
            "updatedAt": task["updatedAt"],
            "expiresAt": task["expires"],
            "progressBytes": task.get("progressBytes", 0),
        }
        if task["status"] == "ready":
            view.update({
                "sizeBytes": task["sizeBytes"],
                "downloadFilename": task["filename"],
                "fileUrlPath": "/api/agent/download/task/%s/file" % task["taskId"],
            })
        elif task["status"] == "failed":
            view["error"] = task.get("error") or "下载失败"
        return view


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
            if not self.require_agent_auth():
                return
            mode = (qs.get("mode") or ["relay"])[0]
            if mode != "relay":
                self.send_agent_error("invalid_request", "Agent 下载仅支持 relay 模式", 400)
                return
            self.handle_download(qs, agent=True)
        elif path == "/api/agent/download/task":
            if not self.require_agent_auth():
                return
            ticket = (qs.get("ticket") or [""])[0].strip()
            self.handle_agent_task(ticket, qs)
        elif path.startswith("/api/agent/download/task/"):
            if not self.require_agent_auth():
                return
            parts = path.split("/")
            if len(parts) == 7 and parts[6] == "file":
                self.handle_agent_task_file(parts[5])
            elif len(parts) == 6:
                self.handle_agent_task_status(parts[5])
            else:
                self.send_agent_error("invalid_request", "未知路径", 404)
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
        if parsed.path == "/api/agent/download/task":
            if not self.require_agent_auth():
                return
            body = self.read_json_body()
            ticket = str(body.get("ticket") or "").strip()
            qs = {"mode": [str(body.get("mode") or "relay")]}
            if body.get("qn") is not None:
                qs["qn"] = [str(body["qn"])]
            self.handle_agent_task(ticket, qs)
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

    def handle_agent_task(self, ticket, qs):
        entry = get_download_ticket(ticket)
        if entry is None:
            self.send_agent_error(
                "ticket_invalid", "下载凭证无效或已过期,请重新解析后再下载", 401)
            return
        try:
            _resolve_agent_params(entry, qs)
        except ValueError as e:
            self.send_agent_error("invalid_request", str(e), 400)
            return
        now = time.time()
        with _AGENT_TASKS_LOCK:
            for key, item in list(_AGENT_TASKS.items()):
                if item["status"] in ("ready", "failed") and item["expires"] <= now:
                    path = item.get("filePath")
                    if path:
                        try:
                            os.remove(path)
                        except OSError:
                            pass
                    del _AGENT_TASKS[key]
            while len(_AGENT_TASKS) >= MAX_AGENT_TASKS:
                oldest_key = next(
                    (k for k, v in _AGENT_TASKS.items()
                     if v["status"] in ("ready", "failed")), None)
                if oldest_key is None:
                    self.send_agent_error(
                        "task_limit", "下载任务队列已满,请稍后重试", 429)
                    return
                old = _AGENT_TASKS.pop(oldest_key)
                path = old.get("filePath")
                if path:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
            task_id = secrets.token_urlsafe(12)
            task = {
                "taskId": task_id,
                "ticket": ticket,
                "query": dict(qs),
                "status": "queued",
                "createdAt": now,
                "updatedAt": now,
                "expires": now + AGENT_TASK_TTL,
                "filename": build_agent_filename(
                    entry["metadata"], entry["platform"],
                    (qs.get("qn") or [entry["params"].get("qn")])[0],
                    entry["quality_names"]),
                "filePath": os.path.join(_AGENT_TASK_DIR, task_id + ".mp4"),
            }
            _AGENT_TASKS[task_id] = task
        try:
            os.makedirs(_AGENT_TASK_DIR, exist_ok=True)
        except OSError as e:
            with _AGENT_TASKS_LOCK:
                _AGENT_TASKS.pop(task_id, None)
            self.send_agent_error("internal_error", "任务目录创建失败:%s" % e, 500)
            return
        thread = threading.Thread(target=_run_agent_task, args=(task_id,), daemon=True)
        thread.start()
        self.send_json({
            "ok": True, "taskId": task_id, "status": "queued",
            "pollPath": "/api/agent/download/task/%s" % task_id,
            "createdAt": now, "expiresAt": now + AGENT_TASK_TTL,
        })

    def handle_agent_task_status(self, task_id):
        view = _agent_task_view(task_id)
        if view is None:
            self.send_agent_error("task_not_found", "下载任务不存在或已过期", 404)
            return
        self.send_json(view)

    def handle_agent_task_file(self, task_id):
        view = _agent_task_view(task_id)
        if view is None:
            self.send_agent_error("task_not_found", "下载任务不存在或已过期", 404)
            return
        if view["status"] != "ready":
            self.send_agent_error(
                "task_not_ready", "下载任务尚未完成,当前状态:%s" % view["status"], 409)
            return
        with _AGENT_TASKS_LOCK:
            task = _AGENT_TASKS.get(task_id)
            if not task:
                self.send_agent_error("task_not_found", "下载任务不存在或已过期", 404)
                return
            path = task["filePath"]
            filename = task["filename"]
        if not os.path.isfile(path):
            self.send_agent_error("task_not_found", "下载文件不存在或已过期", 404)
            return
        try:
            size = os.path.getsize(path)
            start = 0
            end = size - 1
            range_header = self.headers.get("Range")
            partial = False
            if range_header:
                m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
                if not m or (not m.group(1) and not m.group(2)):
                    self.send_agent_error("invalid_request", "无效的 Range 请求", 416)
                    return
                if m.group(1):
                    start = int(m.group(1))
                    if m.group(2):
                        end = min(int(m.group(2)), size - 1)
                else:
                    suffix = int(m.group(2))
                    start = max(0, size - suffix)
                if start >= size or start > end:
                    self.send_agent_error("invalid_request", "Range 超出文件范围", 416)
                    return
                partial = True
            with open(path, "rb") as f:
                self.send_response(206 if partial else 200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("Accept-Ranges", "bytes")
                if partial:
                    self.send_header("Content-Range",
                                     "bytes %d-%d/%d" % (start, end, size))
                quoted = urllib.parse.quote(filename.encode("utf-8"))
                self.send_header("Content-Disposition",
                                 "attachment; filename*=UTF-8''%s" % quoted)
                self.end_headers()
                f.seek(start)
                remaining = end - start + 1
                while True:
                    chunk = f.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except OSError:
            self.send_agent_error("internal_error", "读取下载文件失败", 500)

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
            # Agent 只拿服务端受鉴权的下载入口,不暴露平台原始 CDN 地址。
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
                result.update({
                    "downloadable": True,
                    "downloadUrlPath": "/api/agent/download?" + urllib.parse.urlencode({
                        "ticket": ticket, "mode": "relay",
                    }),
                    "downloadFilename": filename,
                    "downloadExpiresIn": DOWNLOAD_TICKET_TTL,
                })
                result["downloadTaskPath"] = "/api/agent/download/task"
                result["downloadTaskBody"] = {
                    "ticket": ticket, "mode": "relay",
                }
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
