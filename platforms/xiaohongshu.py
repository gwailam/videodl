#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小红书平台模块。

链接形态:xhslink.com/o/<code> 短链或 xiaohongshu.com/rednote.com 的 discovery/item/<id>。
解析链路:短链(移动 UA)→ 笔记页 → __INITIAL_STATE__ → 视频流 MP4。
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request

from .common import (
    UA_DESKTOP, UA_MOBILE, TIMEOUT, http_get, safe_urlopen, sanitize_filename,
)

KEY = "xiaohongshu"
NAME = "小红书"

SHORT_LINK_RE = re.compile(
    r"https?://xhslink\.com/[A-Za-z0-9_\-]+/[A-Za-z0-9_\-]+/?")
DIRECT_LINK_RE = re.compile(
    r"https?://(?:www\.|m\.)?(?:xiaohongshu\.com|rednote\.com)/(?:discovery/item|explore)/[0-9a-f]+(?:\?[^\s<>\"']*)?")
INITIAL_STATE_RE = re.compile(
    r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*;?\s*</script>", re.S)

_DETECT_RE = re.compile(
    r"xhslink\.com/|(?:xiaohongshu|rednote)\.com/(?:discovery/item|explore)/")


def detect(text):
    return bool(_DETECT_RE.search(text or ""))


def _normalize_text(text):
    # 分享口令和页面里的 URL 可能带转义反斜杠,如 https\://www\.rednote.com。
    return re.sub(r"\\+(?=[^\\])", "", text or "")


def _extract_page_url(text):
    text = _normalize_text(text)
    m = SHORT_LINK_RE.search(text)
    if m:
        try:
            resp, final_url = http_get(m.group(0), timeout=TIMEOUT, ua=UA_MOBILE)
            html = resp.read().decode("utf-8", "replace")
            status = resp.status
            resp.close()
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise ValueError("小红书短链请求失败:%s" % e)
        final_url = _normalize_text(final_url)
        target = _find_note_url(final_url)
        if target:
            return target
        markers = []
        for name, present in (
                ("笔记页", bool(DIRECT_LINK_RE.search(final_url))),
                ("redirectPath", "redirectPath" in final_url),
                ("__INITIAL_STATE__", "__INITIAL_STATE__" in html),
                ("noteData", "noteData" in html)):
            markers.append("%s=%s" % (name, "有" if present else "无"))
        raise ValueError(
            "短链跳转后未找到笔记页。诊断: HTTP=%s 页面=%d字节 最终地址=%s 标记=%s"
            % (status, len(html), final_url[:300], " ".join(markers)))
    m = DIRECT_LINK_RE.search(text)
    if m:
        return m.group(0)
    raise ValueError("未找到小红书链接,请粘贴 xhslink.com 短链或完整分享口令")


def _find_note_url(url):
    """在跳转 URL 或登录页 redirectPath 中找出真实笔记地址。"""
    url = _normalize_text(url)
    m = DIRECT_LINK_RE.search(url or "")
    if m:
        return _normalize_text(m.group(0))
    try:
        query = urllib.parse.urlparse(url or "").query
        redirect_path = urllib.parse.parse_qs(query).get("redirectPath", [""])[0]
    except ValueError:
        redirect_path = ""
    if not redirect_path:
        return ""
    m = DIRECT_LINK_RE.search(redirect_path)
    if m:
        return _normalize_text(m.group(0))
    # redirectPath 可能被多次 URL 编码,逐层解码后再次匹配。
    decoded = redirect_path
    for _ in range(3):
        next_decoded = urllib.parse.unquote(decoded)
        if next_decoded == decoded:
            break
        decoded = next_decoded
        m = DIRECT_LINK_RE.search(decoded)
        if m:
            return _normalize_text(m.group(0))
    return ""


def _replace_js_undefined(raw):
    """把 JS 对象字面量中字符串外的 undefined 替换为 null。"""
    out = []
    i = 0
    quote = None
    escaped = False
    while i < len(raw):
        ch = raw[i]
        if quote is not None:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if (raw.startswith("undefined", i)
                and (i == 0 or not (raw[i - 1].isalnum() or raw[i - 1] in "_$"))
                and (i + 9 >= len(raw)
                     or not (raw[i + 9].isalnum() or raw[i + 9] in "_$"))):
            out.append("null")
            i += 9
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _parse_state(html):
    m = INITIAL_STATE_RE.search(html)
    if not m:
        raise ValueError("小红书页面结构可能有变化(未找到 __INITIAL_STATE__),请稍后重试")
    cleaned = _replace_js_undefined(m.group(1))
    try:
        return json.loads(cleaned)
    except (json.JSONDecodeError, ValueError):
        raise ValueError("小红书页面数据解析失败,请稍后重试")


def _get_note_data(state):
    note_data = (((state or {}).get("noteData") or {}).get("data") or {}).get("noteData") or {}
    if not note_data:
        note_data = (state or {}).get("noteData", {}).get("normalNotePreloadData") or {}
    return note_data


def _normalize_stream(item, codec):
    if not isinstance(item, dict) or item.get("format") != "mp4":
        return None
    url = item.get("master_url") or item.get("masterUrl") or ""
    backups = item.get("backup_urls") or item.get("backupUrls") or []
    if not isinstance(url, str) or not isinstance(backups, list):
        return None
    if not url and not backups:
        return None
    return {
        "codec": codec,
        "url": url.strip(),
        "backups": [u.strip() for u in backups if isinstance(u, str) and u.strip()],
        "duration": item.get("duration") or 0,
        "size": item.get("size") or 0,
    }


def _video_streams(note_data):
    """从 mediaV2 / media.stream 取 MP4 流,优先 H.264 兼容性最好。"""
    video = note_data.get("video") or {}
    candidates = []
    media_raw = video.get("mediaV2") or ""
    if media_raw:
        try:
            media = json.loads(media_raw)
        except (json.JSONDecodeError, ValueError):
            media = {}
        stream = media.get("stream") or {}
        for codec_key, codec_rank in (("h264", 0), ("h265", 1)):
            for item in stream.get(codec_key) or []:
                norm = _normalize_stream(item, codec_key)
                if norm:
                    candidates.append((codec_rank, norm))
    if not candidates:
        stream = (video.get("media") or {}).get("stream") or {}
        for codec_key, codec_rank in (("h264", 0), ("h265", 1)):
            for item in stream.get(codec_key) or []:
                norm = _normalize_stream(item, codec_key)
                if norm:
                    candidates.append((codec_rank, norm))
    candidates.sort(key=lambda t: (t[0], -(t[1].get("size") or 0)))
    return [item for _, item in candidates]


def parse(text, opts=None):
    page_url = _extract_page_url(text.strip())
    page_url = _normalize_text(page_url)
    html = ""
    for attempt in range(2):
        try:
            resp, final_url = http_get(page_url, timeout=TIMEOUT, ua=UA_MOBILE)
            html = resp.read().decode("utf-8", "replace")
            resp.close()
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise ValueError("小红书页面请求失败:%s" % e)
        if INITIAL_STATE_RE.search(html):
            break
        target = _find_note_url(final_url)
        if target and target != page_url:
            page_url = target
            continue
        break

    state = _parse_state(html)
    note_data = _get_note_data(state)
    if not note_data:
        raise ValueError("未找到该链接对应的笔记,可能已失效或需要登录")

    title = note_data.get("title") or note_data.get("desc") or ""
    user = note_data.get("user") or {}
    author = user.get("nickName") or ""
    image_list = note_data.get("imageList") or []
    cover = ""
    if image_list and isinstance(image_list[0], dict):
        cover = image_list[0].get("url") or ""
        if not cover:
            infos = image_list[0].get("infoList") or []
            if infos and isinstance(infos[0], dict):
                cover = infos[0].get("url") or ""
    if cover.startswith("http://"):
        cover = "https://" + cover[len("http://"):]

    streams = _video_streams(note_data)
    if not streams:
        if image_list:
            reason = "该笔记是图文,暂不支持下载"
        else:
            reason = "未找到视频流数据,可能链接已失效或需要登录"
        return {"platform": KEY, "platformName": NAME, "isVideo": False,
                "reason": reason, "title": title, "author": author,
                "cover": cover, "durationMs": 0, "stats": [],
                "downloadParams": None}

    best = streams[0]
    video_url = best.get("url") or ""
    backup_urls = list(best.get("backups") or [])
    if not video_url and backup_urls:
        video_url = backup_urls[0]
    if not video_url:
        raise ValueError("视频流中未返回 MP4 地址")
    video_url = video_url.replace("http://", "https://", 1) if video_url.startswith("http://") else video_url
    backup_urls = [u.replace("http://", "https://", 1) if u.startswith("http://") else u
                   for u in backup_urls]

    duration = best.get("duration") or 0
    duration_ms = int(duration) if duration else 0
    if not duration_ms:
        fallback = ((note_data.get("video") or {}).get("media") or {}).get("video") or {}
        sec = fallback.get("duration") or 0
        if sec:
            duration_ms = int(sec) * 1000
    stats = []
    interact = note_data.get("interactInfo") or {}
    for label, key in (("点赞", "likedCount"), ("收藏", "collectedCount"),
                       ("评论", "commentCount")):
        val = interact.get(key)
        if val not in (None, ""):
            stats.append("%s %s" % (label, val))

    note_id = note_data.get("noteId") or ""
    return {
        "platform": KEY, "platformName": NAME, "isVideo": True,
        "title": title, "author": author,
        "cover": cover,
        "durationMs": duration_ms,
        "stats": stats,
        "noteId": note_id,
        "codec": best.get("codec") or "",
        "sizeMB": round((best.get("size") or 0) / 1048576, 1),
        "videoUrl": video_url,
        "backupUrls": backup_urls,
        "downloadParams": {"url": video_url, "backupUrls": backup_urls,
                           "title": title, "id": note_id},
    }


def _probe_url(url):
    req = urllib.request.Request(
        url, headers={"User-Agent": UA_DESKTOP, "Range": "bytes=0-63"})
    try:
        with safe_urlopen(req, timeout=10) as resp:
            head = resp.read(64)
            ctype = (resp.headers.get("Content-Type") or "").lower()
            return bool(head) and ("video" in ctype or b"ftyp" in head[:32])
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError):
        return False


def relay_urls(params):
    """返回单个可用地址;签名主地址失效时切换到不带签名的备用 CDN。"""
    url = (params.get("url") or "").strip()
    backups = params.get("backupUrls") or []
    candidates = []
    if url:
        candidates.append(url)
    for u in backups:
        if isinstance(u, str) and u.strip() and u.strip() not in candidates:
            candidates.append(u.strip())
    if not candidates:
        raise ValueError("缺少小红书视频下载地址")
    if len(candidates) == 1:
        return candidates
    for candidate in candidates:
        if _probe_url(candidate):
            return [candidate]
    raise ValueError("小红书视频地址已失效,请重新解析后再试")


def relay_headers(params):
    return {}


def filename(params):
    return sanitize_filename(params.get("title"), "xiaohongshu_%s" % params.get("id", ""))
