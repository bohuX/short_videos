# 海外平台解析扩展与 Web 前端部署指南

本项目 Fork 自 [jiuhunwl/short_videos](https://github.com/jiuhunwl/short_videos)，在完整保留原有国内平台解析接口的基础上，新增了基于 Docker Sidecar（`sv-overseas`）的海外短视频/图集解析与流式下载能力，并补充了手机端友好的单页前端（`index.html`、`dl.php`）及 OpenWrt / PHP 8 兼容修复。

---

## 一、支持平台清单

### 国内平台（原版 PHP 直连解析）
- 抖音、快手、小红书、B 站（bilibili）、微博、今日头条、皮皮虾、皮皮搞笑、最右、即梦 AI、豆包、网易云音乐

### 新增海外平台（`sv-overseas` 统一解析 + 流式转码/中转）
| 平台 | 支持类型 | 说明 |
| :--- | :--- | :--- |
| **YouTube / Shorts** | 视频、音频 | 短视频自动 1080p `ffmpeg` 无损混流；长视频提供秒开预览 + 1080p 下载 + 纯音频 |
| **TikTok** | 无水印视频、图文幻灯片、原声 | `yt-dlp`（自动携带会话 Cookie）优先，图文/异常自动回退 `tikwm` |
| **X / Twitter** | 视频、GIF、多图、`t.co` 短链 | `FxTwitter` API 毫秒级解析，失败回退 `yt-dlp` |
| **Instagram / Threads** | Reels 视频、单图/多图轮播 | 视频走 `yt-dlp`，纯图贴自动回退 `gallery-dl` |
| **Reddit / Pinterest / Facebook / Twitch / Vimeo / Bluesky / SoundCloud / Dailymotion** | 视频、图集、音频 | `yt-dlp` + `gallery-dl` 双引擎自动兜底 |

---

## 二、架构说明

```text
浏览器 / 手机端
  ├── 请求页面 & 聚合解析 API ──▶ Web 服务（Nginx / Apache / OpenWrt uhttpd :8090 + PHP 8）
  │                                   ├── 国内平台 ──▶ api/douyin、api/bilibili 等原生 PHP 直连
  │                                   └── 海外平台 ──▶ api/overseas.php ──▶ 127.0.0.1:8091/parse
  └── 播放与一键下载海外媒体 ────────▶ sv-overseas 容器 (:8091)
                                          └── 原生支持 HTTP 206 Range 拖拽与附件下载（不经 PHP CGI 截断）
```

- **为什么海外媒体直连 `:8091`**：OpenWrt `uhttpd` 等轻量 CGI 服务器不会把 `Range` 请求头透传给 PHP，直连容器 `:8091` 可原生返回 `206 Partial Content`、`Content-Range` 与 `Content-Disposition: attachment`，确保 iOS Safari 视频拖拽与文件下载顺畅。
- **动态地址拼装**：`api/overseas.php` 会提取当前访问的 `HTTP_HOST` 传给容器，无论局域网 IP、域名还是 Tailscale 内网 IP 访问，返回的 `:8091/media/<token>` 均可直接播放与下载。

---

## 三、快速部署

### 1. 配置 PHP 聚合入口（`api/sv.php`）
编辑 `api/sv.php` 中的 `$allowedHosts`，填入你的站点域名或内网 IP（含端口）：

```php
$allowedHosts = ['127.0.0.1:8090', '127.0.0.1', '192.168.1.1:8090', 'your-domain.com'];
```

### 2. 启动海外解析 Sidecar（Docker）

```bash
cd sv-overseas
cp .env.example .env
# 如部署在国内软路由或本地服务器，编辑 .env 填入 HTTP_PROXY / HTTPS_PROXY，例如：
# HTTP_PROXY=http://127.0.0.1:7890
# HTTPS_PROXY=http://127.0.0.1:7890

docker compose up -d --build
```

验证容器运行状态：

```bash
curl -s http://127.0.0.1:8091/health
# 正常输出示例：{"ok": true, "yt_dlp": "...", "cookies": [], "proxy": true}
```

### 3. 配置 Web 服务
将项目根目录托管到 PHP 8.0+ Web 服务（需开启 `curl`、`json`、`mbstring` 扩展），并放行安全防火墙对端口 `8091`（仅内网或通过反代暴露 `/media/`）的访问即可。

---

## 四、进阶使用：Cookies 热加载（应对登录墙）

部分平台（如 Instagram 部分帖子、年龄限制 YouTube 视频等）在匿名状态下会触发登录墙，可按需导入浏览器 **Netscape 格式** `cookies.txt` 到 `sv-overseas/cookies/` 目录：

- `sv-overseas/cookies/instagram.txt`
- `sv-overseas/cookies/youtube.txt`
- `sv-overseas/cookies/x.txt`
- `sv-overseas/cookies/tiktok.txt`
- `sv-overseas/cookies/facebook.txt`

容器以只读挂载该目录，每次解析实时检测，**放入即生效，无需重启容器**。混流临时文件存放在 `sv-overseas/cache/`，容器内后台线程会自动清理超过 30 分钟或总占用超过 2 GB 的缓存。

---

## 五、致谢

核心国内平台解析逻辑与统一 JSON 规范来源于上游项目 [jiuhunwl/short_videos](https://github.com/jiuhunwl/short_videos)，特此感谢原作者与贡献者。
