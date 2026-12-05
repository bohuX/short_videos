#!/usr/bin/env python3
import base64
import json
import os
import re
import secrets
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

import requests
import yt_dlp

PROXY_URL = (
    os.environ.get("HTTP_PROXY")
    or os.environ.get("HTTPS_PROXY")
    or ""
).strip()
PROXIES = {"http": PROXY_URL, "https": PROXY_URL} if PROXY_URL else None
COOKIES_DIR = os.environ.get("COOKIES_DIR", "/data/cookies")
CACHE_DIR = os.environ.get("CACHE_DIR", "/data/cache")
BIND_HOST = os.environ.get("BIND_HOST", "0.0.0.0")
BIND_PORT = int(os.environ.get("BIND_PORT", "8091"))
DEFAULT_MEDIA_HOST = os.environ.get("DEFAULT_MEDIA_HOST", "127.0.0.1").strip() or "127.0.0.1"

TOKEN_TTL = 3600
CACHE_TTL = 1800
CACHE_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

MEDIA_TOKENS = {}
TOKENS_LOCK = threading.Lock()
MUX_LOCKS = {}
MUX_LOCKS_GUARD = threading.Lock()
REQ_CTX = threading.local()

os.makedirs(CACHE_DIR, exist_ok=True)
os.makedirs(COOKIES_DIR, exist_ok=True)


def b64u_decode(s: str) -> str:
    if not s:
        return ""
    s = s.replace("-", "+").replace("_", "/")
    pad = len(s) % 4
    if pad:
        s += "=" * (4 - pad)
    try:
        return base64.b64decode(s.encode("ascii")).decode("utf-8", "replace")
    except Exception:
        return ""


def sanitize_filename(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n\t\x00-\x1f]+', " ", (name or "video")).strip()
    name = re.sub(r"\s+", " ", name)
    if not name:
        return "video"
    return name[:60]


def pick_cookie_file(platform: str):
    aliases = {
        "x": ["x", "twitter"],
        "twitter": ["x", "twitter"],
        "instagram": ["instagram", "ig"],
        "youtube": ["youtube", "yt"],
        "tiktok": ["tiktok", "tt"],
        "facebook": ["facebook", "fb"],
        "threads": ["threads", "instagram"],
    }
    candidates = aliases.get(platform, [platform])
    for name in candidates:
        p = os.path.join(COOKIES_DIR, f"{name}.txt")
        if os.path.isfile(p) and os.path.getsize(p) > 0:
            return p
    return None


def list_cookies():
    res = []
    if os.path.isdir(COOKIES_DIR):
        for fn in sorted(os.listdir(COOKIES_DIR)):
            if fn.endswith(".txt") and os.path.getsize(os.path.join(COOKIES_DIR, fn)) > 0:
                res.append(fn)
    return res


def get_mux_lock(key: str) -> threading.Lock:
    with MUX_LOCKS_GUARD:
        lk = MUX_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            MUX_LOCKS[key] = lk
        return lk


def cleanup_worker():
    while True:
        time.sleep(180)
        now = time.time()
        with TOKENS_LOCK:
            expired = [k for k, v in MEDIA_TOKENS.items() if now - v["created_at"] > TOKEN_TTL]
            for k in expired:
                MEDIA_TOKENS.pop(k, None)
        try:
            files = []
            total = 0
            for fn in os.listdir(CACHE_DIR):
                fp = os.path.join(CACHE_DIR, fn)
                if not os.path.isfile(fp):
                    continue
                st = os.stat(fp)
                if now - st.st_mtime > CACHE_TTL:
                    try:
                        os.remove(fp)
                    except OSError:
                        pass
                else:
                    files.append((st.st_mtime, st.st_size, fp))
                    total += st.st_size
            if total > CACHE_MAX_BYTES:
                files.sort(key=lambda x: x[0])
                for _, sz, fp in files:
                    if total <= CACHE_MAX_BYTES * 0.8:
                        break
                    try:
                        os.remove(fp)
                        total -= sz
                    except OSError:
                        pass
        except Exception:
            pass


threading.Thread(target=cleanup_worker, daemon=True).start()


def register_media(kind: str, **kwargs) -> str:
    token = secrets.token_hex(12)
    entry = {"kind": kind, "created_at": time.time(), **kwargs}
    with TOKENS_LOCK:
        MEDIA_TOKENS[token] = entry
    return token


def sanitize_host(h: str) -> str:
    h = (h or "").strip()
    if re.fullmatch(r"[A-Za-z0-9.\-\[\]]+", h):
        return h
    return DEFAULT_MEDIA_HOST


def media_url(token: str) -> str:
    host = getattr(REQ_CTX, "host", None) or DEFAULT_MEDIA_HOST
    return f"http://{host}:{BIND_PORT}/media/{token}"


def detect_platform(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        host = ""
    if any(k in host for k in ("youtube.com", "youtu.be")):
        return "youtube"
    if any(k in host for k in ("tiktok.com", "tiktokv.com")):
        return "tiktok"
    if host in ("x.com", "www.x.com", "mobile.x.com", "t.co") or any(
        k in host for k in ("twitter.com", "fxtwitter.com", "vxtwitter.com")
    ):
        return "x"
    if any(k in host for k in ("instagram.com", "instagr.am")):
        return "instagram"
    if any(k in host for k in ("threads.net", "threads.com")):
        return "threads"
    if any(k in host for k in ("facebook.com", "fb.watch", "fb.com")):
        return "facebook"
    if any(k in host for k in ("reddit.com", "redd.it")):
        return "reddit"
    if host == "pin.it" or "pinterest.com" in host:
        return "pinterest"
    if "twitch.tv" in host:
        return "twitch"
    if "vimeo.com" in host:
        return "vimeo"
    if "bsky.app" in host:
        return "bluesky"
    if "soundcloud.com" in host:
        return "soundcloud"
    if any(k in host for k in ("dailymotion.com", "dai.ly")):
        return "dailymotion"
    return "generic"


PLATFORM_LABELS = {
    "youtube": "YouTube",
    "tiktok": "TikTok",
    "x": "X / Twitter",
    "instagram": "Instagram",
    "threads": "Threads",
    "facebook": "Facebook",
    "reddit": "Reddit",
    "pinterest": "Pinterest",
    "twitch": "Twitch",
    "vimeo": "Vimeo",
    "bluesky": "Bluesky",
    "soundcloud": "SoundCloud",
    "dailymotion": "Dailymotion",
    "generic": "海外平台",
}


def format_date(val) -> str:
    if not val:
        return ""
    s = str(val).strip()
    if re.fullmatch(r"\d{8}", s):
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    return m.group(1) if m else ""


def guess_ext_from_url(u: str, default: str = "mp4") -> str:
    path = urlparse(u).path.lower()
    for ext in ("mp4", "mov", "webm", "m4a", "mp3", "aac", "jpg", "jpeg", "png", "webp", "gif"):
        if path.endswith("." + ext):
            return "jpg" if ext == "jpeg" else ext
    return default


def proxy_asset(u: str, headers=None, default_ext="jpg", content_type=None) -> str:
    if not u:
        return ""
    ext = guess_ext_from_url(u, default_ext)
    tok = register_media(
        "proxy",
        url=u,
        headers=headers or {"User-Agent": DEFAULT_UA},
        ext=ext,
        content_type=content_type,
    )
    return media_url(tok)


def resolve_redirects(url: str) -> str:
    try:
        r = requests.get(
            url,
            proxies=PROXIES,
            headers={"User-Agent": DEFAULT_UA},
            timeout=12,
            allow_redirects=True,
            stream=True,
        )
        final_u = r.url
        r.close()
        return final_u or url
    except Exception:
        return url


def parse_x(url: str):
    if urlparse(url).hostname and urlparse(url).hostname.lower() == "t.co":
        url = resolve_redirects(url)

    m = re.search(r"/status/(\d+)", url)
    if m:
        tid = m.group(1)
        try:
            r = requests.get(
                f"https://api.fxtwitter.com/status/{tid}",
                proxies=PROXIES,
                headers={"User-Agent": DEFAULT_UA},
                timeout=12,
            )
            if r.status_code == 200:
                j = r.json()
                tw = j.get("tweet") or {}
                media = tw.get("media") or {}
                videos = media.get("videos") or []
                photos = media.get("photos") or []
                if not videos and not photos and media.get("mosaic"):
                    photos = media["mosaic"].get("formats", {}).get("jpeg") or []

                author = tw.get("author") or {}
                au_name = author.get("name") or author.get("screen_name") or ""
                au_avatar = proxy_asset(author.get("avatar_url"), default_ext="jpg") if author.get("avatar_url") else ""
                title = (tw.get("text") or "").strip() or f"X 推文 {tid}"
                pub = ""
                if tw.get("created_timestamp"):
                    pub = time.strftime("%Y-%m-%d", time.gmtime(int(tw["created_timestamp"])))

                img_urls = []
                for p in photos:
                    pu = p if isinstance(p, str) else (p.get("url") or "")
                    if pu:
                        img_urls.append(proxy_asset(pu, default_ext="jpg"))

                if videos:
                    best_v = videos[0]
                    v_url = best_v.get("url") or ""
                    if not v_url and best_v.get("formats"):
                        mp4s = [f for f in best_v["formats"] if "mp4" in (f.get("container") or f.get("url") or "")]
                        mp4s.sort(key=lambda x: x.get("bitrate") or 0, reverse=True)
                        if mp4s:
                            v_url = mp4s[0].get("url") or ""
                    if v_url:
                        cover_raw = best_v.get("thumbnail_url") or (
                            photos[0].get("url") if photos and isinstance(photos[0], dict) else ""
                        )
                        cover = proxy_asset(cover_raw, default_ext="jpg") if cover_raw else ""
                        main_tok = register_media(
                            "proxy", url=v_url, headers={"User-Agent": DEFAULT_UA}, ext="mp4", content_type="video/mp4"
                        )
                        backups = []
                        for extra_v in videos[1:]:
                            eu = extra_v.get("url")
                            if eu:
                                backups.append(
                                    media_url(
                                        register_media(
                                            "proxy",
                                            url=eu,
                                            headers={"User-Agent": DEFAULT_UA},
                                            ext="mp4",
                                            content_type="video/mp4",
                                        )
                                    )
                                )
                        return {
                            "platform": "X / Twitter",
                            "type": "video",
                            "title": title,
                            "author": {"name": au_name, "avatar": au_avatar},
                            "cover": cover,
                            "url": media_url(main_tok),
                            "images": img_urls,
                            "duration": int(best_v.get("duration") or 0),
                            "quality": "original",
                            "resolution": f"{best_v['height']}p" if best_v.get("height") else "",
                            "publish_time": pub,
                            "video_backup": backups,
                        }

                if img_urls:
                    return {
                        "platform": "X / Twitter",
                        "type": "images",
                        "title": title,
                        "author": {"name": au_name, "avatar": au_avatar},
                        "cover": img_urls[0],
                        "url": "",
                        "images": img_urls,
                        "duration": 0,
                        "quality": "original",
                        "publish_time": pub,
                    }
        except Exception:
            pass

    return parse_with_ytdlp_and_gallery(url, "x")


def parse_tikwm(url: str):
    r = requests.get(
        "https://www.tikwm.com/api/",
        params={"url": url, "hd": 1},
        proxies=PROXIES,
        headers={"User-Agent": DEFAULT_UA},
        timeout=15,
    )
    if r.status_code >= 400 or not r.text.strip().startswith("{"):
        raise RuntimeError(f"TikWM 备用接口暂不可用 (HTTP {r.status_code})")
    j = r.json()
    if j.get("code") != 0 or not j.get("data"):
        raise RuntimeError(j.get("msg") or "TikWM 解析失败")
    d = j["data"]
    author = d.get("author") or {}
    au_name = author.get("nickname") or author.get("unique_id") or ""
    au_avatar = proxy_asset(author.get("avatar"), default_ext="jpg") if author.get("avatar") else ""
    title = (d.get("title") or "").strip() or "TikTok 作品"
    cover = proxy_asset(d.get("origin_cover") or d.get("cover"), default_ext="jpg")
    pub = time.strftime("%Y-%m-%d", time.gmtime(int(d["create_time"]))) if d.get("create_time") else ""

    music_obj = None
    music_info = d.get("music_info") or {}
    m_url = d.get("music") or music_info.get("play")
    if m_url:
        music_obj = {
            "title": music_info.get("title") or "原声",
            "author": music_info.get("author") or "",
            "url": proxy_asset(m_url, default_ext="mp3", content_type="audio/mpeg"),
        }

    imgs = d.get("images") or []
    if imgs:
        return {
            "platform": "TikTok",
            "type": "images",
            "title": title,
            "author": {"name": au_name, "avatar": au_avatar},
            "cover": cover,
            "url": "",
            "images": [proxy_asset(iu, default_ext="jpg") for iu in imgs],
            "duration": int(d.get("duration") or 0),
            "quality": "original",
            "publish_time": pub,
            "music": music_obj,
        }

    v_hd = d.get("hdplay")
    v_sd = d.get("play")
    best_v = v_hd or v_sd
    if not best_v:
        raise RuntimeError("TikWM 未返回视频地址")
    main_url = proxy_asset(best_v, default_ext="mp4", content_type="video/mp4")
    backups = []
    if v_hd and v_sd and v_hd != v_sd:
        backups.append(proxy_asset(v_sd, default_ext="mp4", content_type="video/mp4"))
    return {
        "platform": "TikTok",
        "type": "video",
        "title": title,
        "author": {"name": au_name, "avatar": au_avatar},
        "cover": cover,
        "url": main_url,
        "duration": int(d.get("duration") or 0),
        "quality": "original",
        "publish_time": pub,
        "music": music_obj,
        "video_backup": backups,
    }


def extract_ytdlp_info(url: str, platform: str):
    cookie_file = pick_cookie_file(platform)
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 20,
        "js_runtimes": {"node": {}},
    }
    if PROXY_URL:
        opts["proxy"] = PROXY_URL
    if cookie_file:
        opts["cookiefile"] = cookie_file
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        cookie_hdr = "; ".join(f"{c.name}={c.value}" for c in ydl.cookiejar if c.name and c.value is not None)
    if info and "entries" in info and info["entries"]:
        info = next((e for e in info["entries"] if e), None)
    if isinstance(info, dict) and cookie_hdr:
        info["_cookie_header"] = cookie_hdr
    return info


def build_format_headers(fmt: dict, info: dict) -> dict:
    hdrs = dict((fmt or {}).get("http_headers") or (info or {}).get("http_headers") or {"User-Agent": DEFAULT_UA})
    c = (info or {}).get("_cookie_header") or (fmt or {}).get("cookies") or ""
    if c and "Cookie" not in hdrs and "cookie" not in hdrs:
        hdrs["Cookie"] = c
    return hdrs


def pick_best_formats(info: dict, max_height: int = 1080):
    formats = info.get("formats") or []
    prog = []
    video_only = []
    audio_only = []

    for f in formats:
        u = f.get("url") or ""
        proto = (f.get("protocol") or "").lower()
        if not u or proto in ("mhtml", "storyboard"):
            continue
        vc = f.get("vcodec") or "none"
        ac = f.get("acodec") or "none"
        ext = (f.get("ext") or "").lower()
        h = int(f.get("height") or 0)
        tbr = float(f.get("tbr") or f.get("abr") or f.get("vbr") or 0)

        if vc != "none" and ac != "none":
            if ext == "mp4" or "http" in proto:
                score = (1 if ext == "mp4" else 0, 1 if vc.startswith("avc1") else 0, h, tbr)
                prog.append((score, f))
        elif vc != "none" and ac == "none":
            if h <= max_height or max_height <= 0:
                score = (1 if ext == "mp4" else 0, 1 if vc.startswith("avc1") else 0, h, tbr)
                video_only.append((score, f))
        elif vc == "none" and ac != "none":
            score = (1 if ext == "m4a" else 0, tbr)
            audio_only.append((score, f))

    prog.sort(key=lambda x: x[0], reverse=True)
    video_only.sort(key=lambda x: x[0], reverse=True)
    audio_only.sort(key=lambda x: x[0], reverse=True)

    return (
        [x[1] for x in prog],
        [x[1] for x in video_only],
        [x[1] for x in audio_only],
    )


def parse_youtube(url: str):
    info = extract_ytdlp_info(url, "youtube")
    if not info:
        raise RuntimeError("YouTube 未能提取到视频信息")

    webpage_url = info.get("webpage_url") or url
    title = info.get("title") or "YouTube 视频"
    duration = int(info.get("duration") or 0)
    au_name = info.get("uploader") or info.get("channel") or ""
    cover_raw = info.get("thumbnail") or ""
    cover = proxy_asset(cover_raw, default_ext="jpg") if cover_raw else ""
    pub = format_date(info.get("upload_date"))

    prog, video_only, audio_only = pick_best_formats(info, max_height=1080)
    best_prog = prog[0] if prog else None
    best_v = video_only[0] if video_only else None
    best_a = audio_only[0] if audio_only else None

    mux_spec = None
    mux_height = 0
    if best_v and best_a:
        if not best_prog or int(best_v.get("height") or 0) > int(best_prog.get("height") or 0):
            mux_spec = f"{best_v['format_id']}+{best_a['format_id']}"
            mux_height = int(best_v.get("height") or 0)

    mux_url = ""
    if mux_spec:
        mux_tok = register_media(
            "mux",
            source_url=webpage_url,
            format_spec=mux_spec,
            platform="youtube",
            ext="mp4",
        )
        mux_url = media_url(mux_tok)

    prog_url = ""
    prog_height = 0
    if best_prog:
        prog_tok = register_media(
            "proxy",
            url=best_prog["url"],
            headers=build_format_headers(best_prog, info),
            ext=best_prog.get("ext") or "mp4",
            content_type="video/mp4",
        )
        prog_url = media_url(prog_tok)
        prog_height = int(best_prog.get("height") or 0)

    backups = []
    music_obj = None
    if best_a:
        a_ext = best_a.get("ext") or "m4a"
        a_ct = "audio/mp4" if a_ext == "m4a" else "audio/mpeg"
        music_obj = {
            "title": f"{title} (纯音频)",
            "author": au_name,
            "url": media_url(
                register_media(
                    "proxy",
                    url=best_a["url"],
                    headers=build_format_headers(best_a, info),
                    ext=a_ext,
                    content_type=a_ct,
                )
            ),
        }

    download_url = ""
    download_label = ""
    res_label = ""
    if duration <= 180:
        main_url = mux_url or prog_url
        res_h = mux_height or prog_height
        res_label = f"{res_h}p" if res_h else ""
        if mux_url and prog_url and mux_url != prog_url:
            backups.append(prog_url)
    else:
        if prog_url:
            main_url = prog_url
            if mux_url:
                download_url = mux_url
                download_label = f"下载 {mux_height}p 高清" if mux_height else "下载高清 MP4"
                backups.append(mux_url)
            res_h = mux_height or prog_height
            res_label = f"{res_h}p" if res_h else ""
        else:
            main_url = mux_url
            res_label = f"{mux_height}p" if mux_height else ""

    if not main_url:
        raise RuntimeError("未找到可用的 YouTube 视频流")

    return {
        "platform": "YouTube",
        "type": "video",
        "title": title,
        "author": {"name": au_name, "avatar": ""},
        "cover": cover,
        "url": main_url,
        "download_url": download_url,
        "download_label": download_label,
        "duration": duration,
        "quality": "original",
        "resolution": res_label,
        "publish_time": pub,
        "music": music_obj,
        "video_backup": backups,
    }


def parse_tiktok(url: str):
    if "/photo/" in url.lower():
        return parse_tikwm(url)
    try:
        info = extract_ytdlp_info(url, "tiktok")
        if info:
            formats = info.get("formats") or []
            clean_mp4 = []
            for f in formats:
                fid = (f.get("format_id") or "").lower()
                if "watermark" in fid:
                    continue
                if f.get("vcodec") != "none" and f.get("acodec") != "none" and f.get("url"):
                    ext = (f.get("ext") or "").lower()
                    vc = (f.get("vcodec") or "").lower()
                    clean_mp4.append(
                        (
                            (
                                1 if ext == "mp4" else 0,
                                1 if "h264" in vc or "avc" in vc else 0,
                                int(f.get("height") or 0),
                                float(f.get("tbr") or 0),
                            ),
                            f,
                        )
                    )
            clean_mp4.sort(key=lambda x: x[0], reverse=True)
            if clean_mp4:
                best = clean_mp4[0][1]
                hdrs = build_format_headers(best, info)
                tok = register_media("proxy", url=best["url"], headers=hdrs, ext="mp4", content_type="video/mp4")
                cover = (
                    proxy_asset(info.get("thumbnail"), headers=hdrs, default_ext="jpg") if info.get("thumbnail") else ""
                )
                return {
                    "platform": "TikTok",
                    "type": "video",
                    "title": info.get("title") or info.get("description") or "TikTok 视频",
                    "author": {"name": info.get("uploader") or info.get("creator") or "", "avatar": ""},
                    "cover": cover,
                    "url": media_url(tok),
                    "duration": int(info.get("duration") or 0),
                    "quality": "original",
                    "resolution": f"{best['height']}p" if best.get("height") else "",
                    "publish_time": format_date(info.get("upload_date")),
                }
    except Exception:
        pass
    return parse_tikwm(url)


def parse_with_gallery_dl(url: str, platform: str):
    cmd = ["gallery-dl", "-j"]
    if PROXY_URL:
        cmd.extend(["--proxy", PROXY_URL])
    cookie_file = pick_cookie_file(platform)
    if cookie_file:
        cmd.extend(["--cookies", cookie_file])
    cmd.append(url)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
    if proc.returncode != 0 and not proc.stdout.strip():
        err_txt = (proc.stderr or "").strip() or "gallery-dl 解析失败"
        raise RuntimeError(err_txt)

    data = json.loads(proc.stdout)
    images = []
    videos = []
    title = ""
    author = ""
    pub = ""
    for item in data:
        if not isinstance(item, list) or len(item) < 3:
            continue
        code = item[0]
        if code not in (2, 3):
            continue
        media_link = item[1]
        meta = item[2] if isinstance(item[2], dict) else {}
        if not title:
            title = (
                meta.get("description")
                or meta.get("title")
                or meta.get("caption")
                or meta.get("content")
                or ""
            )
        if not author:
            author = (
                meta.get("username")
                or meta.get("author")
                or (meta.get("user") or {}).get("username")
                or meta.get("uploader")
                or ""
            )
        if not pub and meta.get("date"):
            pub = format_date(meta.get("date"))
        if isinstance(media_link, str) and media_link.startswith("http"):
            ext = (meta.get("extension") or guess_ext_from_url(media_link, "jpg")).lower()
            if ext in ("mp4", "mov", "webm"):
                videos.append(proxy_asset(media_link, default_ext=ext, content_type="video/mp4"))
            else:
                images.append(proxy_asset(media_link, default_ext=ext))

    images = images[:30]
    if not images and not videos:
        raise RuntimeError((proc.stderr or "").strip() or "未提取到图片或视频内容")

    label = PLATFORM_LABELS.get(platform, "海外平台")
    if videos and not images:
        return {
            "platform": label,
            "type": "video",
            "title": (title or f"{label} 作品")[:180],
            "author": {"name": str(author), "avatar": ""},
            "cover": "",
            "url": videos[0],
            "duration": 0,
            "quality": "original",
            "publish_time": pub,
            "video_backup": videos[1:],
        }

    return {
        "platform": label,
        "type": "images",
        "title": (title or f"{label} 图集")[:180],
        "author": {"name": str(author), "avatar": ""},
        "cover": images[0] if images else "",
        "url": videos[0] if videos else "",
        "images": images,
        "duration": 0,
        "quality": "original",
        "publish_time": pub,
    }


def parse_with_ytdlp_and_gallery(url: str, platform: str):
    label = PLATFORM_LABELS.get(platform, "海外平台")
    yt_err = None
    try:
        info = extract_ytdlp_info(url, platform)
        if info:
            webpage_url = info.get("webpage_url") or url
            title = info.get("title") or info.get("description") or f"{label} 作品"
            duration = int(info.get("duration") or 0)
            au_name = info.get("uploader") or info.get("channel") or info.get("creator") or ""
            hdrs = build_format_headers(None, info)
            cover = proxy_asset(info.get("thumbnail"), headers=hdrs, default_ext="jpg") if info.get("thumbnail") else ""
            pub = format_date(info.get("upload_date"))

            prog, video_only, audio_only = pick_best_formats(info, max_height=1080)
            if prog:
                best = prog[0]
                b_hdrs = build_format_headers(best, info)
                main_url = media_url(
                    register_media(
                        "proxy", url=best["url"], headers=b_hdrs, ext=best.get("ext") or "mp4", content_type="video/mp4"
                    )
                )
                res_label = f"{best['height']}p" if best.get("height") else ""
                return {
                    "platform": label,
                    "type": "video",
                    "title": title[:180],
                    "author": {"name": au_name, "avatar": ""},
                    "cover": cover,
                    "url": main_url,
                    "duration": duration,
                    "quality": "original",
                    "resolution": res_label,
                    "publish_time": pub,
                }
            if video_only and audio_only:
                bv, ba = video_only[0], audio_only[0]
                tok = register_media(
                    "mux",
                    source_url=webpage_url,
                    format_spec=f"{bv['format_id']}+{ba['format_id']}",
                    platform=platform,
                    ext="mp4",
                )
                return {
                    "platform": label,
                    "type": "video",
                    "title": title[:180],
                    "author": {"name": au_name, "avatar": ""},
                    "cover": cover,
                    "url": media_url(tok),
                    "duration": duration,
                    "quality": "original",
                    "resolution": f"{bv['height']}p" if bv.get("height") else "",
                    "publish_time": pub,
                }
            if video_only:
                bv = video_only[0]
                b_hdrs = build_format_headers(bv, info)
                return {
                    "platform": label,
                    "type": "video",
                    "title": title[:180],
                    "author": {"name": au_name, "avatar": ""},
                    "cover": cover,
                    "url": media_url(
                        register_media(
                            "proxy",
                            url=bv["url"],
                            headers=b_hdrs,
                            ext=bv.get("ext") or "mp4",
                            content_type="video/mp4",
                        )
                    ),
                    "duration": duration,
                    "quality": "original",
                    "resolution": f"{bv['height']}p" if bv.get("height") else "",
                    "publish_time": pub,
                }
            if audio_only:
                ba = audio_only[0]
                b_hdrs = build_format_headers(ba, info)
                a_ext = ba.get("ext") or "mp3"
                a_ct = "audio/mp4" if a_ext == "m4a" else "audio/mpeg"
                a_url = media_url(
                    register_media("proxy", url=ba["url"], headers=b_hdrs, ext=a_ext, content_type=a_ct)
                )
                return {
                    "platform": label,
                    "type": "video",
                    "title": title[:180],
                    "author": {"name": au_name, "avatar": ""},
                    "cover": cover,
                    "url": a_url,
                    "duration": duration,
                    "quality": "original",
                    "publish_time": pub,
                    "music": {"title": title[:120], "author": au_name, "url": a_url},
                }
    except Exception as e:
        yt_err = str(e)

    if platform in ("instagram", "threads", "reddit", "pinterest", "facebook", "bluesky", "x"):
        try:
            return parse_with_gallery_dl(url, platform)
        except Exception as ge:
            if not yt_err:
                yt_err = str(ge)

    raise RuntimeError(yt_err or f"{label} 未能提取到媒体内容")


def format_friendly_error(platform: str, err: Exception) -> str:
    msg = str(err)
    low = msg.lower()
    if any(
        k in low for k in ("login", "sign in", "cookies", "private", "age", "challenge", "rate-limit", "401", "403")
    ):
        cname = "x.txt" if platform == "x" else f"{platform}.txt"
        return (
            f"需要登录凭证或触发平台风控：可导出浏览器 Cookies（Netscape 格式）放入 "
            f"cookies/{cname}（容器内 /data/cookies/{cname}）后重试。（原始信息：{msg[:160]}）"
        )
    return msg[:240]


def parse_url(url: str) -> dict:
    platform = detect_platform(url)
    try:
        if platform == "youtube":
            data = parse_youtube(url)
        elif platform == "tiktok":
            data = parse_tiktok(url)
        elif platform == "x":
            data = parse_x(url)
        else:
            data = parse_with_ytdlp_and_gallery(url, platform)
        return {"code": 200, "msg": "解析成功", "data": data}
    except Exception as e:
        return {"code": 500, "msg": format_friendly_error(platform, e), "data": []}


def build_disposition(name: str, ext: str) -> str:
    clean = sanitize_filename(name)
    ascii_name = re.sub(r"[^\x20-\x7e]", "_", clean).replace('"', "").replace("\\", "").strip() or "video"
    return f'attachment; filename="{ascii_name}.{ext}"; filename*=UTF-8\'\'{quote(clean)}.{ext}'


def ensure_muxed_file(token: str, item: dict) -> str:
    out_path = os.path.join(CACHE_DIR, f"{token}.mp4")
    if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
        return out_path

    lk = get_mux_lock(token)
    with lk:
        if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
            return out_path
        tmp_base = os.path.join(CACHE_DIR, f"{token}.tmp")
        tmp_mp4 = tmp_base + ".mp4"
        cookie_file = pick_cookie_file(item.get("platform", ""))
        opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "socket_timeout": 30,
            "js_runtimes": {"node": {}},
            "format": item["format_spec"],
            "merge_output_format": "mp4",
            "outtmpl": tmp_base + ".%(ext)s",
        }
        if PROXY_URL:
            opts["proxy"] = PROXY_URL
        if cookie_file:
            opts["cookiefile"] = cookie_file
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([item["source_url"]])
        if not os.path.isfile(tmp_mp4):
            for fn in os.listdir(CACHE_DIR):
                if fn.startswith(f"{token}.tmp."):
                    cand = os.path.join(CACHE_DIR, fn)
                    subprocess.run(
                        ["ffmpeg", "-y", "-i", cand, "-c", "copy", tmp_mp4],
                        check=True,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    try:
                        os.remove(cand)
                    except OSError:
                        pass
                    break
        if not os.path.isfile(tmp_mp4):
            raise RuntimeError("混流输出文件不存在")
        os.replace(tmp_mp4, out_path)
        return out_path


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def send_json(self, obj: dict, status: int = 200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_text(self, text: str, status: int = 404, send_body: bool = True):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if send_body:
            self.wfile.write(body)

    def do_HEAD(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        if parsed.path.startswith("/media/"):
            self.handle_media(parsed, qs, send_body=False)
            return
        self.send_text("", 200 if parsed.path == "/health" else 404, send_body=False)

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)

        if parsed.path == "/health":
            self.send_json(
                {
                    "ok": True,
                    "yt_dlp": yt_dlp.version.__version__,
                    "cookies": list_cookies(),
                    "proxy": bool(PROXY_URL),
                }
            )
            return

        if parsed.path == "/parse":
            raw_url = (qs.get("url") or [""])[0].strip()
            if not raw_url or not re.match(r"^https?://", raw_url, re.I):
                self.send_json({"code": 400, "msg": "请输入有效的 http/https 链接", "data": []})
                return
            REQ_CTX.host = sanitize_host((qs.get("host") or [DEFAULT_MEDIA_HOST])[0])
            try:
                self.send_json(parse_url(raw_url))
            finally:
                REQ_CTX.host = None
            return

        if parsed.path.startswith("/media/"):
            self.handle_media(parsed, qs, send_body=True)
            return

        self.send_text("Not Found", 404)

    def handle_media(self, parsed, qs, send_body: bool = True):
        token = parsed.path[len("/media/") :].strip("/")
        with TOKENS_LOCK:
            item = MEDIA_TOKENS.get(token)
        if not item:
            self.send_text("媒体链接已过期，请重新解析", 404, send_body=send_body)
            return

        is_dl = (qs.get("dl") or ["0"])[0] == "1"
        dl_name = b64u_decode((qs.get("n") or [""])[0]) or "video"

        if item["kind"] == "mux":
            out_path = os.path.join(CACHE_DIR, f"{token}.mp4")
            if not send_body and not (os.path.isfile(out_path) and os.path.getsize(out_path) > 0):
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream" if is_dl else "video/mp4")
                self.send_header("Accept-Ranges", "bytes")
                if is_dl:
                    self.send_header("Content-Disposition", build_disposition(dl_name, item.get("ext", "mp4")))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Expose-Headers", "Content-Length, Content-Range, Content-Disposition, Accept-Ranges")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            try:
                fp = ensure_muxed_file(token, item)
            except Exception as e:
                self.send_text(f"高清混流失败: {e}", 502, send_body=send_body)
                return
            self.serve_local_file(fp, "video/mp4", item.get("ext", "mp4"), is_dl, dl_name, send_body=send_body)
            return

        if item["kind"] == "proxy":
            self.serve_proxy_stream(item, is_dl, dl_name, send_body=send_body)
            return

        self.send_text("未知媒体类型", 400, send_body=send_body)

    def serve_local_file(self, fp: str, ctype: str, ext: str, is_dl: bool, dl_name: str, send_body: bool = True):
        size = os.path.getsize(fp)
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        status = 200
        if rng and rng.startswith("bytes="):
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                s_str, e_str = m.group(1), m.group(2)
                if s_str:
                    start = int(s_str)
                    end = int(e_str) if e_str else size - 1
                elif e_str:
                    suffix = int(e_str)
                    start = max(0, size - suffix)
                    end = size - 1
                if start >= size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    return
                end = min(end, size - 1)
                status = 206

        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream" if is_dl else ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if is_dl:
            self.send_header("Content-Disposition", build_disposition(dl_name, ext))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Expose-Headers", "Content-Length, Content-Range, Content-Disposition, Accept-Ranges")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

        if not send_body:
            return
        try:
            with open(fp, "rb") as f:
                f.seek(start)
                rem = length
                while rem > 0:
                    chunk = f.read(min(65536, rem))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    rem -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def serve_proxy_stream(self, item: dict, is_dl: bool, dl_name: str, send_body: bool = True):
        req_headers = dict(item.get("headers") or {"User-Agent": DEFAULT_UA})
        rng = self.headers.get("Range")
        if rng:
            req_headers["Range"] = rng

        try:
            r = requests.get(
                item["url"],
                headers=req_headers,
                proxies=PROXIES,
                stream=True,
                timeout=(15, 600),
                allow_redirects=True,
            )
        except Exception as e:
            self.send_text(f"上游连接失败: {e}", 502, send_body=send_body)
            return

        try:
            if r.status_code >= 400:
                self.send_text(f"上游返回 HTTP {r.status_code}", 502, send_body=send_body)
                return

            upstream_ct = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            ct = item.get("content_type") or upstream_ct or "application/octet-stream"
            ext = item.get("ext") or "mp4"
            if ext == "mp4" and ct.startswith("image/"):
                ext = ct.split("/")[1].replace("jpeg", "jpg")

            self.send_response(r.status_code)
            self.send_header("Content-Type", "application/octet-stream" if is_dl else ct)
            if r.headers.get("Content-Length"):
                self.send_header("Content-Length", r.headers["Content-Length"])
            if r.headers.get("Content-Range"):
                self.send_header("Content-Range", r.headers["Content-Range"])
            if r.headers.get("Accept-Ranges"):
                self.send_header("Accept-Ranges", r.headers["Accept-Ranges"])
            else:
                self.send_header("Accept-Ranges", "bytes")
            if is_dl:
                self.send_header("Content-Disposition", build_disposition(dl_name, ext))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers", "Content-Length, Content-Range, Content-Disposition, Accept-Ranges")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

            if not send_body:
                return
            try:
                for chunk in r.iter_content(chunk_size=65536):
                    if chunk:
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
        finally:
            r.close()


if __name__ == "__main__":
    srv = ThreadingHTTPServer((BIND_HOST, BIND_PORT), Handler)
    print(f"sv-overseas listening on {BIND_HOST}:{BIND_PORT}, proxy={PROXY_URL}")
    srv.serve_forever()
