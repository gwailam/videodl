---
name: videodl-agent
description: Use a self-hosted Videodl Agent API to identify the platform of a video link or share text, check whether it is supported, and return clickable relay and direct download links for a supported video through an authenticated server endpoint. Use when a user provides a Douyin, Kuaishou, Toutiao, Bilibili, WeChat Channels, or Xiaohongshu link and asks an agent to retrieve the video.
---

# Videodl Agent API

Use the Videodl Agent API instead of parsing platform URLs yourself or calling platform CDNs directly.
The Agent never downloads or forwards the video file. It only parses the link and returns clickable download
links for the user.

## Connection settings

Read these values from the runtime environment or from the user:

- `VIDEODL_API_BASE`: server base URL, without a trailing slash.
- `VIDEODL_API_KEY`: the Bearer API key configured on the server.

If either value is missing, ask the user for it. Never invent, guess, log, or expose the API key. Do not hardcode deployment URLs or keys in a skill, repository, or public message.

Supported platform names are: 视频号, 抖音, 快手, 头条, B站, 小红书.

## Step 1: Identify the platform and get the download links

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
- `ok: true`, `supported: true`, `downloadable: true`: the platform is supported and the video can be downloaded. Use `platformName`, `title`, `author`, and other returned metadata for the response, then return the two download links to the user.
- `ok: true`, `supported: true`, `downloadable: false`, `code: "unsupported_content"`: the platform is recognized, but this item is not downloadable (for example, an image post or a restricted item). Report `error` or `reason` and stop.
- `ok: false`: report `code` and `error` to the user. For `unauthorized`, ask for a valid API key and do not retry with guessed keys. For `ticket_invalid`, re-run Step 1. For `parse_failed`, report the platform parsing error and stop.

The parse response contains `metadata`, `durationText`, `quality`, `downloadFilename`,
`downloadExpiresIn`, `downloadTicket`, `relayDownloadUrl`, `directDownloadUrl`, and `downloadLinksExpireAt`.
The filename already contains the platform, title, author, duration, quality and Bilibili page when available.
Do not expose raw platform CDN URLs; the Agent API intentionally omits them.

The two URLs are short-lived bearer-capability links: possession of a link grants access to that single
ticket for up to `downloadExpiresIn` seconds (normally one hour), so do not post them publicly or reuse
them outside this conversation. They are meant to be opened in a browser or clicked directly, and do not
require the API key.

- `relayDownloadUrl`: the server streams the video and concatenates multi-segment videos such as Bilibili.
- `directDownloadUrl`: the browser follows a server-issued redirect to the CDN. For multi-segment videos
  this falls back to the relay stream automatically. If the CDN blocks cross-origin requests or the
  signature expires, tell the user to try `relayDownloadUrl` or re-parse.

Never download the file yourself, never fetch the links to relay the binary, and never forward the video
to the user as an attachment. Do not pass a user-supplied upstream URL to either endpoint.

If a user clicks a link and gets a JSON error:

- `ticket_invalid`: re-run Step 1 to issue fresh links.
- `download_unavailable` or `download_failed`: report that the upstream link failed; suggest trying
  `relayDownloadUrl`, or re-parsing and trying again.
- `invalid_request`: report the error and do not invent parameters.

Links expire after `downloadExpiresIn` seconds (normally one hour); re-parse to issue fresh links.

## Response guidance

Use these response templates consistently:

- Unsupported platform:

  ```text
  暂不支持该平台。目前支持：视频号、抖音、快手、头条、B站、小红书。
  ```

- Supported but content is not downloadable:

  ```text
  已识别平台：{platformName}
  暂不支持下载该内容：{reason}
  ```

- Supported and links ready:

  ```text
  已识别平台：{platformName}
  视频标题：{title}
  作者：{author}
  时长：{durationText}
  清晰度：{quality}
  文件名：{downloadFilename}
  中转下载链接：{relayDownloadUrl}
  直链下载链接：{directDownloadUrl}
  链接有效期：约 {downloadExpiresIn} 秒，过期后请重新解析
  ```

  Add one short line explaining that `中转下载链接` goes through the server and `直链下载链接` downloads
  directly from the platform CDN; if the direct link fails, use the relay link.

Never claim the video was downloaded, received, or delivered. The Agent only provides links; the user
downloads the file by clicking them.
