# 好看 · 多平台视频下载

粘贴任意平台链接或分享口令，**自动识别平台**并解析下载：

视频号 / 抖音 / 快手 / 头条 / B站 / 小红书。

纯 Python 标准库实现，零第三方依赖；前端为单页 HTML，支持桌面端和移动端。

## 功能

- 自动识别平台链接和分享口令（包括短链）
- 解析标题、作者、封面、时长和可用统计信息
- 支持**服务器中转下载**和**CDN 直链下载**两种模式
- B站支持清晰度切换和分P；小红书优先选择 H.264 MP4，并在主地址失效时切换备用 CDN
- 下载接口只接受服务端签发的临时凭证，拒绝客户端自行指定上游 URL
- 上游地址和重定向限制为公网 HTTP(S)，拒绝 `file://` 和本地/内网目标
- Agent API 使用 Bearer API Key 鉴权，提供标准化平台识别，并返回可点击的中转/直链下载链接

## 快速开始

```bash
cd videodl
python3 server.py --host 127.0.0.1 --port 8420
```

打开 <http://127.0.0.1:8420>。需要局域网或公网访问时，可改用 `--host 0.0.0.0`，或使用 Docker 部署。

## Docker 部署

仓库提供 `Dockerfile` 和 `docker-compose.yml`，镜像发布到 GitHub Container Registry：

```bash
docker compose pull
docker compose up -d --force-recreate
docker compose ps
```

默认端口为 `8420`。如果希望容器直接使用宿主机网络，可在 compose 中设置 `network_mode: host` 并移除端口映射。

## 目录结构

```
server.py              # 统一 HTTP 入口：静态服务 + /api/parse + /api/download 分发
static/index.html      # 统一前端（自动识别平台、设置面板、B站清晰度/分P）
platforms/
  __init__.py          # 平台注册表与链接特征识别
  common.py            # 公共工具（HTTP、公网地址校验、文件名清洗）
  weixin.py            # 视频号：finder-preview + 元宝换凭证
  douyin.py            # 抖音：iesdouyin 分享页 _ROUTER_DATA
  kuaishou.py          # 快手：INIT_STATE（键混淆、值明文）
  toutiao.py           # 头条：RENDER_DATA + 预签名 VOD 凭证
  bilibili.py          # B站：view/playurl API、html5 混流 MP4、分P/多清晰度
  xiaohongshu.py       # 小红书：xhslink 短链、xiaohongshu.com/rednote.com 笔记页
skills/
  videodl-agent/       # 可直接交给 AI Agent 的 API 使用技能
Dockerfile             # 容器镜像构建
docker-compose.yml     # Compose 部署配置
```

新增平台：在 `platforms/` 写一个模块（实现 `detect/parse/relay_urls/filename`，
见 `__init__.py` 头部约定），注册到 `platforms/__init__.py` 的 `PLATFORMS`，
并同步更新 `static/index.html` 中的 `PLATFORMS`、`DETECT` 和页面文案。

## 平台凭证（可选）

| 平台 | 凭证 | 作用 | 配置方式 |
|---|---|---|---|
| 视频号 | 元宝 Cookie（`hy_user`/`hy_token`） | 获取视频直链（必需） | 网页设置面板 / `config.json` 的 `yuanbao_cookie` / 环境变量 `YUANBAO_COOKIE` |
| B站 | `SESSDATA` | 解锁 1080P+（匿名最高 720P） | 网页设置面板 / `config.json` 的 `sessdata` / 环境变量 `BILI_SESSDATA` |

网页设置面板中粘贴的值存于浏览器 localStorage，优先于服务端配置。小红书公开笔记通常无需 Cookie；需要登录的受限笔记当前版本未提供 Cookie 配置。

Agent API 需要单独配置鉴权密钥（至少 16 位），环境变量优先于 `config.json`：

| 配置方式 | 键名 |
|---|---|
| 环境变量 | `VIDEODL_AGENT_API_KEY` |
| `config.json` | `agent_api_key` |

推荐用随机长字符串作为密钥，不要提交真实密钥到仓库。未配置密钥时 Agent API 返回 `auth_not_configured`，不会开放匿名访问。

### GitHub / Docker Compose 配置

在 VPS 上推荐把真实密钥放在不提交到仓库的 `.env` 文件中：

```dotenv
VIDEODL_AGENT_API_KEY=<生成一个随机长密钥>
```

可以用下面的命令生成一个随机密钥：

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(24))"
```

Compose 中引用该变量：

```yaml
environment:
  VIDEODL_AGENT_API_KEY: "${VIDEODL_AGENT_API_KEY}"
```

也可以把密钥直接写入本地 compose 的 `environment`，但不要把包含真实密钥的文件提交到 GitHub。
仓库中的 `docker-compose.yml` 和 `config.example.json` 只保留空占位符，不包含任何真实密钥。

修改配置后需要重新创建容器才能读取新环境变量：

```bash
docker compose up -d --force-recreate
docker exec videodl env | grep VIDEODL_AGENT_API_KEY
```

Agent 客户端使用独立的环境变量 `VIDEODL_API_BASE` 和 `VIDEODL_API_KEY`；其中
`VIDEODL_API_KEY` 应与服务器上的 `VIDEODL_AGENT_API_KEY` 一致，不需要写进 videodl 容器。

## API

| 端点 | 说明 |
|---|---|
| `POST /api/parse` | `{"url", "p"?, "cookie"?, "sessdata"?}` → 解析结果（含 `platform`、`downloadTicket`） |
| `GET /api/download` | `?ticket=&mode=relay\|redirect&qn=` → 下载（`qn` 仅 B站可选） |
| `GET /api/size` | `?ticket=&qn=?` → 探测下载文件大小（失败时返回 0） |
| `GET /api/config` | 服务端凭证配置状态 |

`mode=relay` 由服务器中转下载，B站多分段会自动按序拼接；`mode=redirect` 返回 302 直连 CDN（仅单段地址）。

`downloadTicket` 由服务端在解析成功后签发（1 小时内有效），下载接口只接受凭证对应的上游地址，
拒绝客户端自行传入 URL；上游及重定向只能访问公网 HTTP(S) 主机。

## Agent API

供 AI Agent 使用的独立接口，解析请求要求 `Authorization: Bearer <VIDEODL_AGENT_API_KEY>`：

| 端点 | 说明 |
|---|---|
| `POST /api/agent/parse` | `{"url", "p"?}` → 平台识别、支持状态、元数据和两个可点击下载链接 |
| `GET /api/agent/download?ticket=&mode=relay\|redirect&qn=` | 用解析签发的临时凭证下载；用户点击链接即可，不需要 API Key |

解析成功且内容可下载时，响应包含 `platform`、`platformName`、`title`、`author`、`downloadable`、
`metadata`、`durationText`、`quality`、`downloadFilename`、`downloadExpiresIn`、`downloadTicket`、
`relayDownloadUrl`、`directDownloadUrl` 和 `downloadLinksExpireAt`；Agent 不应直接获取平台 CDN 地址。
同时保留相对路径兼容字段 `downloadUrlPath`（中转）和 `directDownloadUrlPath`（直链）。
`downloadFilename` 只使用视频标题加 `.mp4`，不拼接平台、作者、时长、清晰度或 B站分P。
`metadata.cover` 是用于展示的公网 HTTPS 封面图地址；封面仅用于输出模板中的图片展示，不作为下载入口，
并与标题、平台、作者、时长、清晰度等信息一起放在同一个“视频信息”区块。
Agent 解析响应同时保留顶层 `cover` 字段，便于下游直接读取封面。
未识别平台返回 `supported: false` 与 `code: "unsupported_platform"`；平台已识别但内容不支持时返回
`code: "unsupported_content"`。鉴权失败返回 HTTP 401，密钥未配置返回 HTTP 503。

Agent 只负责解析并返回链接，不下载、转发或回传视频文件；用户自行点击链接下载，避免大文件无法通过聊天渠道发送。

- `relayDownloadUrl`：服务器中转流式下载，B站多分段会自动按序拼接。
- `directDownloadUrl`：浏览器按服务端签发的 302 直连 CDN；B站多分段会回退到中转下载。

两个链接是绑定单个临时凭证的短期能力链接，默认 1 小时有效；持有链接即可下载该视频，因此不要公开转发。
链接直接用于浏览器点击，不需要携带 API Key。若 CDN 跨域失败或签名过期，改用中转链接或重新解析。

仓库中的 `skills/videodl-agent/SKILL.md` 可直接交给 Agent 学习如何使用该接口；运行环境需提供
`VIDEODL_API_BASE` 与 `VIDEODL_API_KEY`，不要将真实部署地址或密钥写进仓库。
Skill 规定了固定字段顺序的 Markdown 输出模板：可下载结果在同一个“视频信息”区块中包含封面图、标题、
平台、作者、时长、清晰度、文件名，随后给出中转下载链接和直链下载链接；不支持或解析失败也有对应的固定模板。

## 安全与使用提示

- 不要把 Cookie 或 `SESSDATA` 提交到代码仓库或公开配置文件；建议使用专用测试账号。
- 公开部署时建议通过 HTTPS 反向代理或 Cloudflare 暴露服务，并根据需要限制访问来源。
- 中转模式会消耗服务器带宽；直连模式依赖 CDN 的跨域响应，失败时网页端会自动回退中转。
- Agent 只返回短期下载链接，不直接传输视频文件；大视频请由用户点击链接自行下载。
- 小红书图文笔记暂不支持下载；需要登录的受限内容也可能无法解析。
- 直链有时效，过期后重新解析即可；平台页面结构变化时，对应平台模块可能需要更新。
- 页面解析后会探测文件大小并显示下载进度条；探测失败时下载仍可正常进行。
- iPhone/iPad 浏览器通过 Blob 下载的文件通常保存在「文件」App →「下载」目录，不会自动进入相册。

## 常见问题

- 视频号提示需配置 Cookie：登录 [元宝网页版](https://yuanbao.tencent.com)，
  F12 → Cookies 复制 `hy_user`/`hy_token`，粘贴进设置面板。
- B站提示 720P 上限：配置 `SESSDATA` 解锁 1080P+。
- 小红书短链失败：确认链接有效；当前支持 `xhslink.com`、`xiaohongshu.com` 和 `rednote.com`。
- 直链失败但中转可用：可能是 CDN 跨域限制或签名过期，前端会自动回退中转。
