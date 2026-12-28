---
name: videodl-agent
description: Use a self-hosted Videodl Agent API to identify the platform of a video link or share text, check whether it is supported, and download a supported video through an authenticated server endpoint. Use when a user provides a Douyin, Kuaishou, Toutiao, Bilibili, WeChat Channels, or Xiaohongshu link and asks an agent to retrieve the video.
---

# Videodl Agent API

Use the Videodl Agent API instead of parsing platform URLs yourself or calling platform CDNs directly.

## Connection settings

Read these values from the runtime environment or from the user:

- `VIDEODL_API_BASE`: server base URL, without a trailing slash.
- `VIDEODL_API_KEY`: the Bearer API key configured on the server.

If either value is missing, ask the user for it. Never invent, guess, log, or expose the API key. Do not hardcode deployment URLs or keys in a skill, repository, or public message.

Supported platform names are: 视频号, 抖音, 快手, 头条, B站, 小红书.

## Step 1: Identify the platform and get the download target

Send the user's full link or share text as `url`:

```http
POST {VIDEODL_API_BASE}/api/agent/parse
Authorization: Bearer {VIDEODL_API_KEY}
Content-Type: application/json

{"url": "<link-or-share-text>", "p": 1}
```

`p` is optional and applies to Bilibili multi-part videos; omit it when not needed.

With curl, preserve special characters by generating JSON with a tool rather than manually concatenating strings:

```bash
payload=$(python3 -c 'import json,sys; print(json.dumps({"url": sys.argv[1]}))' "$LINK")
curl -sS -X POST "$VIDEODL_API_BASE/api/agent/parse" \
  -H "Authorization: Bearer $VIDEODL_API_KEY" \
  -H "Content-Type: application/json" \
  --data "$payload"
```

Interpret the JSON response:

- `ok: true`, `supported: false`, `code: "unsupported_platform"`: tell the user `暂不支持该平台` and stop. Do not try to download it.
- `ok: true`, `supported: true`, `downloadable: true`: the platform is supported and the video can be downloaded. Use `platformName`, `title`, `author`, and other returned metadata for the response, then continue to Step 2.
- `ok: true`, `supported: true`, `downloadable: false`, `code: "unsupported_content"`: the platform is recognized, but this item is not downloadable (for example, an image post or a restricted item). Report `error` or `reason` and stop.
- `ok: false`: report `code` and `error` to the user. For `unauthorized`, ask for a valid API key and do not retry with guessed keys. For `ticket_invalid`, re-run Step 1. For `parse_failed`, report the platform parsing error and stop.

The parse response contains `metadata`, `durationText`, `quality`, `downloadUrlPath`, `downloadFilename`,
`downloadExpiresIn`, `downloadTicket`, `downloadTaskPath`, and `downloadTaskBody`. The filename already
contains the platform, title, author, duration, quality and Bilibili page when available. Do not expose raw
platform CDN URLs; the Agent API intentionally omits them.

## Step 2: Download the video

Prefer the background task flow. It avoids holding one long HTTP connection and lets the Agent poll while
the server finishes downloading and retrying transient failures.

Create a task with the same Bearer key:

```http
POST {VIDEODL_API_BASE}/api/agent/download/task
Authorization: Bearer {VIDEODL_API_KEY}
Content-Type: application/json

{"ticket": "<downloadTicket>", "mode": "relay"}
```

The response contains `taskId` and `pollPath`. Poll with the Bearer key every 2–5 seconds until `status`
is `ready` or `failed`. `progressBytes` shows how many bytes the server has downloaded so far:

```http
GET {VIDEODL_API_BASE}{pollPath}
Authorization: Bearer {VIDEODL_API_KEY}
```

When `status` is `ready`, fetch the finished file from `fileUrlPath` with the same Bearer key:

```http
GET {VIDEODL_API_BASE}{fileUrlPath}
Authorization: Bearer {VIDEODL_API_KEY}
```

Use `downloadFilename` from the ready response as the local filename. If a file transfer is interrupted,
retry with a `Range` header from the number of bytes already saved:

```http
Range: bytes=<bytes-already-saved>-
```

The file endpoint supports `206 Partial Content` and `Accept-Ranges`. Do not claim success until the saved
file size matches `sizeBytes`. Task files and metadata expire after `expiresAt` (normally one hour); if a
task reports `task_not_found`, re-parse to get a fresh ticket.

For compatibility, the synchronous authenticated download URL is also available:

```text
{VIDEODL_API_BASE}{downloadUrlPath}
```

Request it with the same Bearer key:

```http
GET {VIDEODL_API_BASE}{downloadUrlPath}
Authorization: Bearer {VIDEODL_API_KEY}
```

Example with curl:

```bash
curl -sS -L "$VIDEODL_API_BASE$DOWNLOAD_URL_PATH" \
  -H "Authorization: Bearer $VIDEODL_API_KEY" \
  -o "$DOWNLOAD_FILENAME"
```

The successful response is binary `video/mp4` data; save it using `downloadFilename`. Agent downloads use
the server relay mode only. Do not switch to `mode=redirect`, and do not pass a user-supplied upstream URL.

If the download returns a JSON error:

- `ticket_invalid` or `download_unavailable`: re-run Step 1 to get a fresh ticket and retry once.
- `download_failed`: report that the upstream link failed and suggest retrying later.
- `task_not_found`: re-run Step 1 to create a fresh task.
- `task_not_ready`: continue polling; do not download the file endpoint yet.
- `invalid_request`: report the error and do not invent parameters.
- `unauthorized`: stop and ask for a valid API key.

Download tickets expire after `downloadExpiresIn` seconds (normally one hour). Re-parse when a ticket expires.

## Response guidance

- Unsupported platform: reply briefly with `暂不支持该平台`.
- Supported and downloadable: return the platform, title/author metadata, and the saved filename; perform the download with the authenticated endpoint rather than returning a raw CDN address.
- Supported but not downloadable: explain that the platform is supported but the specific content cannot be downloaded.
- Never claim a download succeeded until the binary response has been saved successfully.
