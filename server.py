#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BiliWave — Apple-style Desktop Music Player powered by Bilibili Audio Streams.
Async HTTP backend (aiohttp):
  - Native Bilibili WBI audio resolver (0.3s startup, zero external binary needed)
  - Optional yt-dlp fallback for non-Bilibili URLs (YouTube, etc.)
  - Local HTTP Range audio streaming proxy + silent background offline caching
  - Cover image proxy & cache (CORS-safe for dynamic ambient color extraction)
  - Playlists, favorites, local audio import, and per-track Intro/Outro trim points
"""

import asyncio
import base64
import hashlib
import html
import io
import json
import math
import mimetypes
import os
import re
import shutil
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional

import aiohttp
from aiohttp import web
import qrcode
import qrcode.image.svg

APP_NAME = "BiliWave"
APP_VERSION = "1.3.0"
HOST = os.environ.get("BILIWAVE_HOST", "127.0.0.1")
PORT = int(os.environ.get("BILIWAVE_PORT", "18790"))

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
DATA_DIR = BASE_DIR / "data"
CACHE_AUDIO_DIR = DATA_DIR / "cache" / "audio"
CACHE_COVER_DIR = DATA_DIR / "cache" / "covers"
CACHE_LYRIC_DIR = DATA_DIR / "cache" / "lyrics"
LOCAL_AUDIO_DIR = DATA_DIR / "local_audio"
LIBRARY_FILE = DATA_DIR / "library.json"

for _d in (WEB_DIR, DATA_DIR, CACHE_AUDIO_DIR, CACHE_COVER_DIR, CACHE_LYRIC_DIR, LOCAL_AUDIO_DIR):
    _d.mkdir(parents=True, exist_ok=True)

BILI_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
}

WBI_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52,
]

# Preferred Bilibili DASH audio quality order (Hi-Res / Dolby / 192k / 132k / 64k)
AUDIO_QUALITY_PRIORITY = [30251, 30250, 30280, 30232, 30216]


DEFAULT_PRIORITY_UPS = [
    {"mid": 9666167, "name": "VV音乐局", "tag": "Hi-Res 无损"},
    {"mid": 3493082817366845, "name": "JLRS-jayfm", "tag": "百万录音棚"},
]


PRIVATE_SETTINGS = {"sessdata", "biliJct", "buvid3", "dedeUserId"}


class LibraryStore:
    """Thread/async-safe JSON persistence for tracks, playlists and preferences."""

    def __init__(self, path: Path):
        self.path = path
        self.backup = path.with_name(path.name + ".bak")
        self.load_error = ""
        self.recovery_notice = ""
        self.data: Dict[str, Any] = self._load()
        if not self.load_error and not self.backup.exists() and self.data["tracks"]:
            self._save_backup()

    def _default(self) -> Dict[str, Any]:
        return {
            "version": 1,
            "tracks": [],
            "playlists": [],
            "settings": {
                "volume": 0.85,
                "playMode": "sequence",
                "visualizer": False,
                "vinylMode": False,
                "autoCache": True,
                "maxCacheMB": 500,
                "sessdata": "",
                "biliJct": "",
                "dedeUserId": "",
                "buvid3": f"{uuid.uuid4()}infoc",
                "user": None,
                "preferredQn": 0,
                "enableHiRes": True,
                "priorityUps": [dict(u) for u in DEFAULT_PRIORITY_UPS],
            },
        }

    def _read(self, path: Path) -> Dict[str, Any]:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict) or not isinstance(loaded.get("settings", {}), dict):
            raise ValueError("曲库格式错误")
        for field in ("tracks", "playlists"):
            entries = loaded.get(field)
            if not isinstance(entries, list) or any(
                not isinstance(item, dict) or not item.get("id") for item in entries
            ):
                raise ValueError(f"无效的曲库字段 {field}")
        if any(not isinstance(pl.get("trackIds"), list) for pl in loaded["playlists"]):
            raise ValueError("歌单曲目列表格式错误")
        loaded["settings"] = {**self._default()["settings"], **loaded.get("settings", {})}
        for track in loaded["tracks"]:
            update_chapter_duration(track)
        return loaded

    def _load(self) -> Dict[str, Any]:
        if not self.path.exists() and not self.backup.exists():
            data = self._default()
            self._write(data)
            return data
        try:
            return self._read(self.path)
        except (ValueError, TypeError, OSError):
            try:
                data = self._read(self.backup)
                if self.path.exists():
                    damaged = self.path.with_suffix(f".corrupt-{time.time_ns()}.json")
                    shutil.copyfile(self.path, damaged)
                self._write(data)
                self.recovery_notice = "已从备份恢复曲库，B 站账号需重新登录。"
                return data
            except (ValueError, TypeError, OSError):
                self.load_error = "曲库读取失败，已停止写入。请检查 data/library.json 和备份后重启。"
                return self._default()

    def _write(self, data: Dict[str, Any], path: Optional[Path] = None) -> None:
        path = path or self.path
        tmp = path.with_name(path.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        tmp.replace(path)

    def _save_backup(self) -> None:
        # Keep a recoverable copy of the latest library without duplicating login cookies.
        settings = {k: v for k, v in self.data["settings"].items() if k not in PRIVATE_SETTINGS and k != "user"}
        self._write({**self.data, "settings": settings}, self.backup)

    def save(self) -> None:
        if self.load_error:
            raise RuntimeError(self.load_error)
        self._save_backup()
        self._write(self.data)

    def get_track(self, track_id: str) -> Optional[Dict[str, Any]]:
        for t in self.data["tracks"]:
            if t["id"] == track_id:
                return t
        return None


def update_chapter_duration(track: Dict[str, Any]) -> None:
    if track.get("isChapter"):
        start = float(track.get("trimStart") or 0)
        end = float(track.get("trimEnd") or 0)
        if end > start:
            track["duration"] = max(1, round(end - start))


store = LibraryStore(LIBRARY_FILE)
# Media transfers may outlive the 30s API deadline, especially with browser backpressure.
MEDIA_TIMEOUT = aiohttp.ClientTimeout(total=None, connect=10, sock_read=10)

http_session: Optional[aiohttp.ClientSession] = None
wbi_cache: Dict[str, Any] = {"key": None, "ts": 0.0}
stream_url_cache: Dict[str, Dict[str, Any]] = {}
STREAM_URL_TTL = 2400
STREAM_URL_LIMIT = 256
import_slots = asyncio.Semaphore(3)
caching_tasks: Dict[str, asyncio.Task] = {}
limited_streams = set()
cache_generation = 0
AUDIO_EXTENSIONS = (".hires.m4a", ".m4a", ".mp3", ".flac", ".wav", ".ogg", ".webm", ".aac")


async def get_http() -> aiohttp.ClientSession:
    global http_session
    if http_session is None or http_session.closed:
        timeout = aiohttp.ClientTimeout(total=30, connect=10)
        http_session = aiohttp.ClientSession(timeout=timeout, headers=BILI_HEADERS)
    return http_session


def audio_key(track: Dict[str, Any]) -> str:
    return track.get("cacheKey") or track["id"]


def cache_path(directory: Path, key: str, suffix: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
        raise web.HTTPBadRequest(text="无效的缓存标识")
    path = directory / f"{key}{suffix}"
    if path.parent != directory or path.is_symlink() or path.is_reserved():
        raise web.HTTPBadRequest(text="无效的缓存路径")
    return path


def get_cached_audio_path(track_id: str, cache_key: Optional[str] = None, prefer_hires: bool = True) -> Optional[Path]:
    # Older builds also saved whole compilations under the individual chapter IDs.
    keys = [cache_key, track_id] if cache_key and cache_key != track_id else [track_id]
    extensions = AUDIO_EXTENSIONS if prefer_hires else AUDIO_EXTENSIONS[1:] + AUDIO_EXTENSIONS[:1]
    for ext in extensions:
        for k in keys:
            p = cache_path(CACHE_AUDIO_DIR, k, ext)
            if p.exists() and p.stat().st_size > 4096:
                return p
    return None


def get_cached_cover_path(track_id: str) -> Optional[Path]:
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        p = cache_path(CACHE_COVER_DIR, track_id, ext)
        if p.exists() and p.stat().st_size > 256:
            return p
    return None


def enforce_cache_limit() -> None:
    max_mb = int((store.data.get("settings") or {}).get("maxCacheMB", 500))
    if max_mb == 0:
        for p in CACHE_AUDIO_DIR.glob("*"):
            try:
                if p.is_file() and not p.name.endswith(".part"):
                    p.unlink()
            except Exception:
                pass
        return
    if max_mb < 0:
        return  # -1 = unlimited

    limit_bytes = max_mb * 1024 * 1024
    files = [
        p for p in CACHE_AUDIO_DIR.glob("*")
        if p.is_file() and not p.name.endswith(".part")
    ]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    total = 0
    for p in files:
        sz = p.stat().st_size
        if total + sz <= limit_bytes or total == 0 and sz <= limit_bytes * 1.5:
            total += sz
        else:
            try:
                p.unlink()
            except Exception:
                pass


def compute_cache_stats() -> Dict[str, Any]:
    count = 0
    total_bytes = 0
    for p in CACHE_AUDIO_DIR.glob("*"):
        if p.is_file() and not p.name.endswith(".part"):
            count += 1
            total_bytes += p.stat().st_size
    return {
        "cachedCount": count,
        "cachedBytes": total_bytes,
    }


def enrich_track(t: Dict[str, Any]) -> Dict[str, Any]:
    item = dict(t)
    if t.get("source") == "local":
        lp = Path(t.get("local_path", ""))
        item["cached"] = lp.exists()
    else:
        item["cached"] = get_cached_audio_path(t["id"], t.get("cacheKey")) is not None
    task = caching_tasks.get(audio_key(t))
    item["caching"] = bool(task and not task.done())
    item["coverProxy"] = f"/api/cover/{t['id']}" if t.get("cover") else ""
    return item


async def get_wbi_mixin_key() -> str:
    now = time.time()
    if wbi_cache["key"] and (now - wbi_cache["ts"] < 3600):
        return wbi_cache["key"]
    sess = await get_http()
    async with sess.get("https://api.bilibili.com/x/web-interface/nav") as resp:
        data = await resp.json()
    wbi_img = data["data"]["wbi_img"]
    img_key = wbi_img["img_url"].rsplit("/", 1)[1].split(".")[0]
    sub_key = wbi_img["sub_url"].rsplit("/", 1)[1].split(".")[0]
    raw = img_key + sub_key
    mixin = "".join(raw[i] for i in WBI_MIXIN_KEY_ENC_TAB)[:32]
    wbi_cache["key"] = mixin
    wbi_cache["ts"] = now
    return mixin


def sign_wbi_params(params: Dict[str, Any], mixin_key: str) -> str:
    clean = {}
    for k, v in sorted(params.items()):
        s = re.sub(r"[!'()*]", "", str(v))
        clean[k] = s
    clean["wts"] = str(int(time.time()))
    sorted_items = sorted(clean.items())
    qs = urllib.parse.urlencode(sorted_items, quote_via=urllib.parse.quote)
    w_rid = hashlib.md5((qs + mixin_key).encode("utf-8")).hexdigest()
    return f"{qs}&w_rid={w_rid}"


async def extract_bvid_and_page(raw_input: str) -> Dict[str, Any]:
    text = raw_input.strip()
    target_page: Optional[int] = None

    # Expand b23.tv / b22.top short links
    short_m = re.search(r"https?://(?:b23\.tv|b22\.top)/[A-Za-z0-9]+", text)
    if short_m:
        sess = await get_http()
        try:
            async with sess.get(short_m.group(0), allow_redirects=True) as resp:
                text = str(resp.url)
        except Exception:
            pass

    page_m = re.search(r"[?&]p=(\d+)", text)
    if page_m:
        target_page = int(page_m.group(1))

    bv_m = re.search(r"(BV1[0-9A-Za-z]{9})", text)
    if bv_m:
        return {"bvid": bv_m.group(1), "page": target_page}

    av_m = re.search(r"(?:^|/|video/)(?:av|AV)(\d+)", text)
    if av_m:
        return {"aid": int(av_m.group(1)), "page": target_page}

    # Check if it's a generic URL for yt-dlp fallback
    url_m = re.search(r"https?://[^\s]+", text)
    if url_m:
        return {"url": url_m.group(0)}

    return {}


async def resolve_bilibili_view(bvid: Optional[str] = None, aid: Optional[int] = None) -> Dict[str, Any]:
    sess = await get_http()
    if bvid:
        url = f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}"
    else:
        url = f"https://api.bilibili.com/x/web-interface/view?aid={aid}"
    async with sess.get(url) as resp:
        payload = await resp.json()
    if payload.get("code") != 0:
        raise ValueError(payload.get("message") or "无法获取 B 站视频信息")
    d = payload["data"]
    pic = d.get("pic", "")
    if pic.startswith("http://"):
        pic = "https://" + pic[7:]
    pages = d.get("pages") or []
    owner_name = (d.get("owner") or {}).get("name") or "Bilibili UP"
    main_title = d.get("title") or d.get("bvid")
    resolved_bvid = d.get("bvid")

    items = []
    if len(pages) <= 1:
        cid = pages[0]["cid"] if pages else d.get("cid")
        dur = pages[0]["duration"] if pages else d.get("duration", 0)
        items.append({
            "source": "bilibili",
            "bvid": resolved_bvid,
            "cid": cid,
            "page": 1,
            "title": main_title,
            "artist": owner_name,
            "cover": pic,
            "duration": int(dur or 0),
            "sourceUrl": f"https://www.bilibili.com/video/{resolved_bvid}",
        })
    else:
        for p in pages:
            pnum = p.get("page", 1)
            part_name = (p.get("part") or "").strip()
            title = part_name if part_name else f"{main_title} (P{pnum})"
            items.append({
                "source": "bilibili",
                "bvid": resolved_bvid,
                "cid": p["cid"],
                "page": pnum,
                "title": title,
                "artist": owner_name,
                "album": main_title,
                "cover": pic,
                "duration": int(p.get("duration") or 0),
                "sourceUrl": f"https://www.bilibili.com/video/{resolved_bvid}?p={pnum}",
            })
    return {
        "title": main_title,
        "artist": owner_name,
        "cover": pic,
        "isMultiPart": len(items) > 1,
        "items": items,
    }


def get_bili_request_headers() -> Dict[str, str]:
    headers = dict(BILI_HEADERS)
    settings = store.data.get("settings") or {}
    cookies: List[str] = []
    buvid3 = (settings.get("buvid3") or "").strip()
    if not buvid3:
        buvid3 = f"{uuid.uuid4()}infoc"
        settings["buvid3"] = buvid3
        store.save()
    cookies.append(f"buvid3={buvid3}")

    sessdata = (settings.get("sessdata") or "").strip()
    if sessdata:
        if "=" in sessdata:
            cookies.append(sessdata)
        else:
            cookies.append(f"SESSDATA={sessdata}")
    bili_jct = (settings.get("biliJct") or "").strip()
    if bili_jct:
        cookies.append(f"bili_jct={bili_jct}")
    dede = (settings.get("dedeUserId") or "").strip()
    if dede:
        cookies.append(f"DedeUserID={dede}")

    headers["Cookie"] = "; ".join(cookies)
    return headers


QN_LABEL_MAP = {
    127: ("8K 超高清", True),
    126: ("杜比视界", True),
    125: ("HDR 真彩", True),
    120: ("超清 4K", True),
    116: ("1080P 60帧", True),
    112: ("1080P 高码率", True),
    80: ("1080P 高清", False),
    64: ("720P 准高清", False),
    32: ("480P 标清", False),
    16: ("360P 流畅", False),
}


def cache_stream_url(key, info):
    cutoff = time.time() - STREAM_URL_TTL
    for old_key, entry in list(stream_url_cache.items()):
        if entry.get("ts", 0) <= cutoff:
            del stream_url_cache[old_key]
    stream_url_cache.pop(key, None)
    stream_url_cache[key] = info
    while len(stream_url_cache) > STREAM_URL_LIMIT:
        del stream_url_cache[next(iter(stream_url_cache))]


def media_candidates(stream):
    primary = stream.get("baseUrl") or stream.get("base_url")
    backups = stream.get("backupUrl") or stream.get("backup_url") or []
    return list(dict.fromkeys(url for url in [primary, *backups] if url))


def limited_playback(data):
    def enabled(value):
        return str(value).strip().lower() in {"1", "true", "yes"}

    head = data.get("vhead")
    if isinstance(head, dict):
        head = head.get("is_preview", bool(head))
    if any(enabled(value) for value in (data.get("is_preview"), data.get("is_upower_preview"), head)):
        return True
    full = float(data.get("timelength") or 0) / 1000
    actual = float((data.get("dash") or {}).get("duration") or 0)
    return 0 < actual < full * 0.85 and full - actual > 15


async def resolve_bilibili_audio_url(bvid: str, cid: int, target_qn: int = 0, enable_hires: bool = True,
                                     aac_only: bool = False) -> Dict[str, Any]:
    sessdata = (store.data.get("settings") or {}).get("sessdata", "").strip()
    req_qn = target_qn if target_qn > 0 else 127
    cache_key = f"{bvid}_{cid}_{req_qn}_{int(enable_hires)}_{hashlib.md5(sessdata.encode()).hexdigest()[:6]}"
    if aac_only:
        cache_key += "_aac"
    cached = stream_url_cache.get(cache_key)
    if cached and (time.time() - cached["ts"] < STREAM_URL_TTL):
        return cached

    mixin_key = await get_wbi_mixin_key()
    # qn + fnval=4048 unlocks highest tier including Hi-Res FLAC (30251) & Dolby (30250)
    qs = sign_wbi_params(
        {"bvid": bvid, "cid": cid, "qn": req_qn, "fnval": 4048, "fnver": 0, "fourk": 1},
        mixin_key,
    )
    sess = await get_http()
    async with sess.get(
        f"https://api.bilibili.com/x/player/wbi/playurl?{qs}",
        headers=get_bili_request_headers(),
    ) as resp:
        payload = await resp.json()

    if payload.get("code") != 0:
        raise ValueError(payload.get("message") or "无法解析音频流")

    data_obj = payload.get("data") or {}
    dash = data_obj.get("dash") or {}
    audios = list(dash.get("audio") or [])

    # Prefer Hi-Res FLAC and Dolby if returned, high bitrate tier selected, and Hi-Res enabled
    flac_audio = (dash.get("flac") or {}).get("audio")
    dolby_audios = (dash.get("dolby") or {}).get("audio") or []

    if enable_hires and (target_qn == 0 or target_qn >= 112):
        if flac_audio:
            audios.insert(0, flac_audio)
        if dolby_audios:
            audios = list(dolby_audios) + audios

    if aac_only:
        audios = [item for item in audios if item.get("id") not in (30250, 30251)
                  and (not item.get("codecs") or item["codecs"].lower().startswith("mp4a"))]
    if not audios:
        raise ValueError("该视频未返回 DASH 音频流")

    # Map lower video qn explicitly if user chooses lower tier (demonstrating Bilibili compression)
    if target_qn in (16, 32):
        # Low quality tier (360P / 480P) compresses audio to lowest stream (64k/96k)
        best = sorted(audios, key=lambda a: int(a.get("bandwidth", 0)))[0]
    elif target_qn == 64:
        # 720P picks mid-tier AAC (~87k-132k)
        mids = sorted(audios, key=lambda a: int(a.get("bandwidth", 0)))
        best = mids[min(1, len(mids) - 1)]
    elif target_qn == 80:
        # Standard 1080P (without High Bitrate / 60fps) uses standard AAC rather than Hi-Res
        std = [a for a in audios if a.get("id") not in (30251, 30250)] or audios
        best = sorted(std, key=lambda a: -int(a.get("bandwidth", 0)))[0]
    else:
        def rank(a: Dict[str, Any]) -> tuple:
            aid = a.get("id", 0)
            prio = AUDIO_QUALITY_PRIORITY.index(aid) if aid in AUDIO_QUALITY_PRIORITY else 999
            return (prio, -int(a.get("bandwidth", 0)))
        best = sorted(audios, key=rank)[0]

    urls = media_candidates(best)
    if not urls:
        raise ValueError("音频流地址为空")

    aid = best.get("id", 0)
    kbps = round(int(best.get("bandwidth", 0)) / 1000)
    if aid == 30251:
        quality_label = f"Hi-Res FLAC · {kbps}k" if kbps else "Hi-Res FLAC"
        ext = ".hires.m4a"
        mime = "audio/mp4"
    elif aid == 30250:
        quality_label = f"Dolby · {kbps}k" if kbps else "Dolby Audio"
        ext = ".m4a"
        mime = "audio/mp4"
    else:
        quality_label = f"AAC {kbps}k" if kbps else "AAC"
        ext = ".m4a"
        mime = "audio/mp4"

    accept_q = data_obj.get("accept_quality") or [112, 80, 64, 32, 16]
    accept_desc = data_obj.get("accept_description") or []
    qualities = []
    for idx, qn in enumerate(accept_q):
        if qn in QN_LABEL_MAP:
            lbl, vip = QN_LABEL_MAP[qn]
        else:
            lbl = accept_desc[idx] if idx < len(accept_desc) else f"{qn}P"
            vip = qn >= 112
        qualities.append({"qn": qn, "label": lbl, "vip": vip})

    active_qn = int(data_obj.get("quality") or (accept_q[0] if accept_q else 80))
    info = {
        "url": urls[0],
        "urls": urls,
        "quality": quality_label,
        "limited": limited_playback(data_obj),
        "seconds": float(dash.get("duration") or 0),
        "bitrate": kbps,
        "ext": ext,
        "mime": mime,
        "qualities": qualities,
        "activeQn": active_qn,
        "hasFlac": bool(flac_audio),
        "ts": time.time(),
    }
    cache_stream_url(cache_key, info)
    return info


async def resolve_bilibili_video_url(bvid: str, cid: int, target_qn: int = 0) -> Dict[str, Any]:
    sessdata = (store.data.get("settings") or {}).get("sessdata", "").strip()
    req_qn = target_qn if target_qn > 0 else 127
    cache_key = f"vid_{bvid}_{cid}_{req_qn}_{hashlib.md5(sessdata.encode()).hexdigest()[:6]}"
    cached = stream_url_cache.get(cache_key)
    if cached and (time.time() - cached["ts"] < STREAM_URL_TTL):
        return cached

    mixin_key = await get_wbi_mixin_key()
    qs = sign_wbi_params(
        {"bvid": bvid, "cid": cid, "qn": req_qn, "fnval": 4048, "fnver": 0, "fourk": 1},
        mixin_key,
    )
    sess = await get_http()
    async with sess.get(
        f"https://api.bilibili.com/x/player/wbi/playurl?{qs}",
        headers=get_bili_request_headers(),
    ) as resp:
        payload = await resp.json()
    if payload.get("code") != 0:
        raise ValueError(payload.get("message") or "无法解析视频流")

    data_obj = payload.get("data") or {}
    videos = ((data_obj.get("dash") or {}).get("video") or [])
    if not videos:
        raise ValueError("该视频未返回 DASH 视频流")

    accept_q = data_obj.get("accept_quality") or []
    # Pick closest available quality <= requested qn (or highest if target_qn == 0)
    if target_qn > 0:
        valid_qns = [int(v.get("id", 0)) for v in videos if int(v.get("id", 0)) <= target_qn]
        best_qn = max(valid_qns) if valid_qns else min(int(v.get("id", 0)) for v in videos)
    else:
        best_qn = max(int(v.get("id", 0)) for v in videos)

    candidates = [v for v in videos if int(v.get("id", 0)) == best_qn] or videos

    # Prefer avc1 (H.264 universal hardware decode) > hevc/hvc1 > av01
    def codec_rank(v: Dict[str, Any]) -> tuple:
        c = (v.get("codecs") or "").lower()
        if c.startswith("avc"):
            cr = 0
        elif c.startswith("hvc") or c.startswith("hev"):
            cr = 1
        else:
            cr = 2
        return (cr, -int(v.get("bandwidth", 0)))

    best = sorted(candidates, key=codec_rank)[0]
    urls = media_candidates(best)
    if not urls:
        raise ValueError("视频流地址为空")

    info = {
        "url": urls[0],
        "urls": urls,
        "qn": best_qn,
        "codecs": best.get("codecs") or "",
        "ts": time.time(),
    }
    cache_stream_url(cache_key, info)
    return info


async def resolve_via_ytdlp(url: str) -> Dict[str, Any]:
    """Optional fallback for non-Bilibili video URLs when yt-dlp is installed."""
    def _extract():
        import yt_dlp  # type: ignore
        opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": False,
            "format": "bestaudio/best",
            "noplaylist": True,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)

    info = await asyncio.to_thread(_extract)
    title = info.get("title") or "Untitled Track"
    artist = info.get("uploader") or info.get("channel") or "Unknown"
    cover = info.get("thumbnail") or ""
    dur = int(info.get("duration") or 0)
    direct = info.get("url") or ""
    return {
        "title": title,
        "artist": artist,
        "cover": cover,
        "isMultiPart": False,
        "items": [{
            "source": "ytdlp",
            "title": title,
            "artist": artist,
            "cover": cover,
            "duration": dur,
            "sourceUrl": url,
            "directUrl": direct,
        }],
    }


async def background_cache_audio(track: Dict[str, Any], audio_url: str, ext: str = ".m4a") -> None:
    tid = audio_key(track)
    target = cache_path(CACHE_AUDIO_DIR, tid, ext)
    part = cache_path(CACHE_AUDIO_DIR, tid, ext + ".part")
    try:
        if target.exists() and target.stat().st_size > 4096:
            return
        sess = await get_http()
        headers = get_bili_request_headers() if track.get("source") == "bilibili" else {"User-Agent": BILI_HEADERS["User-Agent"]}
        async with sess.get(audio_url, headers=headers, timeout=MEDIA_TIMEOUT) as resp:
            if resp.status not in (200, 206):
                return
            if resp.status == 206:
                span = re.fullmatch(r"bytes 0-(\d+)/(\d+)", resp.headers.get("Content-Range", ""))
                if not span or int(span[1]) + 1 != int(span[2]):
                    return
            with part.open("wb") as f:
                async for chunk in resp.content.iter_chunked(65536):
                    f.write(chunk)
                if resp.status == 206 and f.tell() != int(span[2]):
                    return
        if part.exists() and part.stat().st_size > 4096:
            part.replace(target)
            enforce_cache_limit()
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
        pass
    finally:
        if caching_tasks.get(tid) is asyncio.current_task():
            caching_tasks.pop(tid)
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass


async def cancel_cache_tasks(key: Optional[str] = None) -> None:
    global cache_generation
    if key is None:
        # A stream may still be resolving its URL when the user clears the cache.
        cache_generation += 1
    pending = {k: task for k, task in caching_tasks.items() if key is None or k == key}
    for task in pending.values():
        task.cancel()
    if pending:
        await asyncio.gather(*pending.values(), return_exceptions=True)
        for k, task in pending.items():
            if caching_tasks.get(k) is task:
                caching_tasks.pop(k)


# ===================== HTTP Route Handlers =====================

async def fetch_bili_user_profile() -> Optional[Dict[str, Any]]:
    settings = store.data.get("settings") or {}
    if not (settings.get("sessdata") or "").strip():
        settings["user"] = None
        store.save()
        return None
    sess = await get_http()
    try:
        async with sess.get(
            "https://api.bilibili.com/x/web-interface/nav",
            headers=get_bili_request_headers(),
        ) as resp:
            payload = await resp.json()
        d = payload.get("data") or {}
        if not d.get("isLogin"):
            return None
        face = d.get("face") or ""
        if face.startswith("http://"):
            face = "https://" + face[7:]
        user = {
            "mid": d.get("mid"),
            "uname": d.get("uname") or "B站用户",
            "face": face,
            "vipStatus": int(d.get("vipStatus") or 0),
            "vipLabel": ((d.get("vip_label") or {}).get("text") or ""),
            "level": ((d.get("level_info") or {}).get("current_level") or 0),
        }
        settings["user"] = user
        store.save()
        return user
    except Exception:
        return settings.get("user")


async def handle_auth_status(request: web.Request) -> web.Response:
    refresh = request.query.get("refresh") == "1"
    settings = store.data.get("settings") or {}
    has_cookie = bool((settings.get("sessdata") or "").strip())
    user = await fetch_bili_user_profile() if (refresh and has_cookie) else settings.get("user")
    if has_cookie and not user:
        user = await fetch_bili_user_profile()
    return web.json_response({
        "loggedIn": bool(has_cookie and user),
        "hasCookie": has_cookie,
        "user": user,
    })


async def handle_auth_qr_create(request: web.Request) -> web.Response:
    sess = await get_http()
    async with sess.get(
        "https://passport.bilibili.com/x/passport-login/web/qrcode/generate",
        headers=BILI_HEADERS,
    ) as resp:
        payload = await resp.json()
    if payload.get("code") != 0:
        return web.json_response({"error": "获取登录二维码失败"}, status=502)
    data = payload["data"]
    qr_url = data["url"]
    qr_key = data["qrcode_key"]

    qr = qrcode.QRCode(border=2, box_size=8, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(qr_url)
    qr.make(fit=True)
    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    svg_text = buf.getvalue().decode("utf-8")

    return web.json_response({
        "qrcodeKey": qr_key,
        "url": qr_url,
        "svg": svg_text,
    })


async def handle_auth_qr_poll(request: web.Request) -> web.Response:
    qr_key = (request.query.get("key") or "").strip()
    if not qr_key:
        return web.json_response({"error": "缺少 qrcode_key"}, status=400)
    sess = await get_http()
    async with sess.get(
        f"https://passport.bilibili.com/x/passport-login/web/qrcode/poll?qrcode_key={urllib.parse.quote(qr_key)}",
        headers=BILI_HEADERS,
    ) as resp:
        payload = await resp.json()
        resp_cookies = resp.cookies

    if payload.get("code") != 0:
        return web.json_response({"status": "error", "message": payload.get("message") or "轮询失败"})

    d = payload.get("data") or {}
    code = int(d.get("code", -1))
    if code == 86101:
        return web.json_response({"status": "waiting", "message": "请使用 Bilibili 手机 App 扫码"})
    if code == 86090:
        return web.json_response({"status": "scanned", "message": "已扫码，请在手机上点击确认登录"})
    if code == 86038:
        return web.json_response({"status": "expired", "message": "二维码已失效，请点击刷新"})
    if code != 0:
        return web.json_response({"status": "error", "message": d.get("message") or "登录未成功"})

    # Extract SESSDATA, bili_jct, DedeUserID from Set-Cookie or redirect URL query
    extracted: Dict[str, str] = {}
    for k, morsel in resp_cookies.items():
        extracted[k] = morsel.value

    login_url = d.get("url") or ""
    if login_url:
        parsed_q = urllib.parse.parse_qs(urllib.parse.urlparse(login_url).query)
        for key_name in ("SESSDATA", "bili_jct", "DedeUserID"):
            if key_name in parsed_q and parsed_q[key_name]:
                extracted[key_name] = parsed_q[key_name][0]

    sessdata = extracted.get("SESSDATA", "").strip()
    if not sessdata:
        return web.json_response({"status": "error", "message": "未能提取登录 Cookie，请重试"})

    save_settings({"sessdata": sessdata, "biliJct": extracted.get("bili_jct", ""),
                   "dedeUserId": extracted.get("DedeUserID", ""), "user": None})
    user = await fetch_bili_user_profile()

    return web.json_response({
        "status": "success",
        "message": "登录成功",
        "user": user,
    })


def _extract_bili_cookie_fields(raw_input: str) -> Dict[str, str]:
    """Accept either a bare SESSDATA value or a full Cookie header string."""
    txt = (raw_input or "").strip()
    if txt.lower().startswith("cookie:"):
        txt = txt[7:].strip()
    out: Dict[str, str] = {}
    if "=" not in txt and ";" not in txt:
        if txt:
            out["SESSDATA"] = txt
        return out
    for part in txt.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k in ("SESSDATA", "bili_jct", "DedeUserID") and v:
            out[k] = v
    if "SESSDATA" not in out and txt and ";" not in txt:
        out["SESSDATA"] = txt
    return out


async def handle_auth_cookie(request: web.Request) -> web.Response:
    body = await request.json()
    raw = str(body.get("cookie") or body.get("sessdata") or "").strip()
    result = await validated_cookie(raw)
    if isinstance(result, web.Response):
        return result
    save_settings(result)
    return web.json_response({"status": "success", "message": "登录成功", "user": result["user"]})


async def validated_cookie(raw: str):
    fields = _extract_bili_cookie_fields(raw)
    sessdata = fields.get("SESSDATA", "").strip()
    if not sessdata:
        return web.json_response({"error": "未识别到有效的 SESSDATA，请检查粘贴内容"}, status=400)

    cookie_parts = [f"SESSDATA={sessdata}"]
    if fields.get("bili_jct"):
        cookie_parts.append(f"bili_jct={fields['bili_jct']}")
    if fields.get("DedeUserID"):
        cookie_parts.append(f"DedeUserID={fields['DedeUserID']}")

    sess = await get_http()
    try:
        async with sess.get(
            "https://api.bilibili.com/x/web-interface/nav",
            headers={**BILI_HEADERS, "Cookie": "; ".join(cookie_parts)},
        ) as resp:
            payload = await resp.json()
    except Exception as exc:
        return web.json_response({"error": f"校验 B 站账号失败：{exc}"}, status=502)

    data = payload.get("data") or {}
    if payload.get("code") != 0 or not data.get("isLogin"):
        return web.json_response({"error": "Cookie 无效或已过期，请从已登录的 B 站网页重新复制 SESSDATA"}, status=401)

    profile = {
        "mid": data.get("mid"),
        "uname": data.get("uname") or "B站用户",
        "face": (data.get("face") or "").replace("http://", "https://"),
        "vipStatus": int(data.get("vipStatus") or 0),
        "vipLabel": ((data.get("vip_label") or {}).get("text") or ""),
        "level": ((data.get("level_info") or {}).get("current_level") or 0),
    }
    current = store.data["settings"]
    previous_token = current.get("biliJct", "") if current.get("sessdata") == sessdata else ""
    return {"sessdata": sessdata, "biliJct": fields.get("bili_jct", previous_token),
            "dedeUserId": fields.get("DedeUserID") or str(profile.get("mid") or ""), "user": profile}


async def handle_auth_logout(request: web.Request) -> web.Response:
    save_settings({"sessdata": "", "biliJct": "", "dedeUserId": "", "user": None})
    return web.json_response({"ok": True})


NOISE_TITLE_RE = re.compile(
    r"(盘点|\d+\s*首|合集|串烧|连播|大赏|歌单|歌会|鬼畜|整活|恶搞|reaction|反应|教程|教学|扒谱|乐评|解析|揭秘|"
    r"新闻|采访|小品|相声|双人对决|宣传片|预告片|开箱|吐槽|搞笑|抽象|编曲时|团建|遇上|遇到高手|"
    r"阳光彩虹小白马|给我们的组合起个名|猛男版|剑灵|药水哥|向佐)",
    re.IGNORECASE,
)


def parse_duration_str(val: Any) -> int:
    if isinstance(val, (int, float)):
        return int(val)
    s = str(val or "").strip()
    if ":" in s:
        parts = s.split(":")
        try:
            if len(parts) == 2:
                return int(parts[0]) * 60 + int(parts[1])
            if len(parts) == 3:
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        except ValueError:
            return 0
    try:
        return int(s)
    except ValueError:
        return 0


def is_pure_music_item(title: str, duration: int, allow_long: bool = False) -> bool:
    if not title or NOISE_TITLE_RE.search(title):
        return False
    if duration > 0:
        if duration < 80:
            return False
        if not allow_long and duration > 540:
            return False
    return True


class SearchPage(NamedTuple):
    items: List[Dict[str, Any]]
    has_more: bool


class SearchVerificationRequired(RuntimeError):
    pass


async def wbi_search_music(keyword: str, page: int = 1, order: str = "totalrank", page_size: int = 24) -> SearchPage:
    mixin_key = await get_wbi_mixin_key()
    qs = sign_wbi_params(
        {
            "search_type": "video",
            "keyword": keyword,
            "tids": 3,
            "order": order,
            "page": page,
            "page_size": page_size,
        },
        mixin_key,
    )
    sess = await get_http()
    async with sess.get(
        f"https://api.bilibili.com/x/web-interface/wbi/search/type?{qs}",
        headers=get_bili_request_headers(),
    ) as resp:
        payload = await resp.json()

    if payload.get("code") or not isinstance(payload.get("data"), dict):
        raise RuntimeError(payload.get("message") or "全站搜索暂时不可用")
    data = payload["data"]
    # A verification challenge can arrive with HTTP 200 and code 0.
    if data.get("v_voucher"):
        raise SearchVerificationRequired("B 站要求验证，请在 B 站完成验证后重试")
    if not any(key in data for key in ("result", "numPages", "numResults")):
        raise RuntimeError("全站搜索未返回结果数据")
    raw_list = data.get("result") or []
    size = int(data.get("pagesize") or data.get("pageSize") or page_size)
    if data.get("numPages") is not None:
        has_more = page < int(data["numPages"])
    elif data.get("numResults") is not None:
        has_more = page * size < int(data["numResults"])
    else:
        has_more = len(raw_list) >= size
    items: List[Dict[str, Any]] = []
    for v in raw_list:
        bvid = v.get("bvid")
        if not bvid:
            continue
        title = html.unescape(re.sub(r"<[^>]+>", "", v.get("title") or "")).strip()
        pic = v.get("pic") or ""
        if pic.startswith("//"):
            pic = "https:" + pic
        elif pic.startswith("http://"):
            pic = "https://" + pic[7:]
        dur = parse_duration_str(v.get("duration"))
        items.append({
            "source": "bilibili",
            "bvid": bvid,
            "cid": 0,
            "page": 1,
            "title": title,
            "artist": v.get("author") or "B站音乐人",
            "cover": pic,
            "duration": dur,
            "views": int(v.get("play") or 0),
            "sourceUrl": f"https://www.bilibili.com/video/{bvid}",
        })
    return SearchPage(items, has_more)


async def wbi_space_videos(
    mid: int,
    keyword: str = "",
    page: int = 1,
    order: str = "pubdate",
    page_size: int = 12,
    is_priority: bool = True,
) -> SearchPage:
    mixin_key = await get_wbi_mixin_key()
    params: Dict[str, Any] = {
        "mid": mid,
        "ps": page_size,
        "pn": page,
        "order": order,
    }
    if keyword:
        params["keyword"] = keyword
    qs = sign_wbi_params(params, mixin_key)
    sess = await get_http()
    async with sess.get(
        f"https://api.bilibili.com/x/space/wbi/arc/search?{qs}",
        headers={**get_bili_request_headers(), "Referer": f"https://space.bilibili.com/{mid}/video"},
    ) as resp:
        payload = await resp.json()

    if payload.get("code") or not isinstance(payload.get("data"), dict):
        raise RuntimeError(payload.get("message") or "UP 主搜索暂时不可用")
    data = payload["data"]
    vlist = (data.get("list") or {}).get("vlist") or []
    info = data.get("page") or {}
    size = int(info.get("ps") or page_size)
    has_more = page * size < int(info["count"]) if info.get("count") is not None else len(vlist) >= size
    items: List[Dict[str, Any]] = []
    for v in vlist:
        bvid = v.get("bvid")
        if not bvid:
            continue
        pic = v.get("pic") or ""
        if pic.startswith("//"):
            pic = "https:" + pic
        elif pic.startswith("http://"):
            pic = "https://" + pic[7:]
        items.append({
            "source": "bilibili",
            "bvid": bvid,
            "cid": 0,
            "page": 1,
            "mid": int(mid),
            "title": (v.get("title") or "").strip(),
            "artist": v.get("author") or "精选 UP",
            "cover": pic,
            "duration": parse_duration_str(v.get("length")),
            "views": int(v.get("play") or 0),
            "isPriority": is_priority,
            "sourceUrl": f"https://www.bilibili.com/video/{bvid}",
        })
    return SearchPage(items, has_more)


async def handle_ups_add(request: web.Request) -> web.Response:
    body = await request.json()
    raw = str(body.get("input") or "").strip()
    m = re.search(r"(?:space\.bilibili\.com/|uid[:=]?)?(\d{4,18})", raw)
    if not m:
        return web.json_response({"error": "请粘贴 B 站 UP 主空间链接或数字 UID"}, status=400)
    mid = int(m.group(1))
    ups = store.data["settings"].setdefault("priorityUps", [dict(u) for u in DEFAULT_PRIORITY_UPS])
    if any(int(u["mid"]) == mid for u in ups):
        return web.json_response({"priorityUps": ups, "message": "该 UP 已在聚合列表中"})

    name = f"UP {mid}"
    try:
        sess = await get_http()
        async with sess.get(f"https://api.bilibili.com/x/web-interface/card?mid={mid}", headers=get_bili_request_headers()) as r:
            cd = (await r.json()).get("data") or {}
            if (cd.get("card") or {}).get("name"):
                name = cd["card"]["name"]
    except Exception:
        pass

    ups.append({"mid": mid, "name": name, "tag": "关注 UP"})
    store.save()
    return web.json_response({"priorityUps": ups})


async def handle_ups_delete(request: web.Request) -> web.Response:
    mid = int(request.match_info["mid"])
    ups = store.data["settings"].get("priorityUps") or []
    store.data["settings"]["priorityUps"] = [u for u in ups if int(u["mid"]) != mid]
    store.save()
    return web.json_response({"priorityUps": store.data["settings"]["priorityUps"]})


async def handle_recommend(request: web.Request) -> web.Response:
    mode = request.query.get("mode", "ups")
    page = max(1, int(request.query.get("page", "1") or 1))
    up_mid = request.query.get("mid", "all")
    order = request.query.get("order", "click")
    headers = get_bili_request_headers()
    headers["Referer"] = "https://www.bilibili.com/c/music/"
    sess = await get_http()

    items: List[Dict[str, Any]] = []
    seen_bv = set()
    try:
        if mode == "ups":
            ups = store.data["settings"].get("priorityUps") or DEFAULT_PRIORITY_UPS
            targets = ups if up_mid == "all" else [u for u in ups if str(u["mid"]) == str(up_mid)]
            if not targets:
                targets = ups
            per_up = 18 if len(targets) == 1 else 10
            batches = await asyncio.gather(
                *[
                    wbi_space_videos(int(u["mid"]), page=page, order=order, page_size=per_up, is_priority=True)
                    for u in targets
                ],
                return_exceptions=True,
            )
            # Round-robin interleave tracks from each priority UP so they blend cleanly
            clean_batches: List[List[Dict[str, Any]]] = []
            for b in batches:
                if isinstance(b, SearchPage):
                    clean_batches.append([it for it in b.items if it["duration"] == 0 or it["duration"] >= 50])
            max_len = max((len(b) for b in clean_batches), default=0)
            for i in range(max_len):
                for b in clean_batches:
                    if i < len(b):
                        it = b[i]
                        if it["bvid"] not in seen_bv:
                            seen_bv.add(it["bvid"])
                            items.append(it)
        elif mode == "hires":
            keywords = ["Hi-Res 无损 音乐", "Hi-Res 音质 单曲", "无损音乐 动态歌词", "杜比 无损 流行歌"]
            kw = keywords[(page - 1) % len(keywords)]
            raw, _ = await wbi_search_music(kw, page=((page - 1) // len(keywords)) + 1, order="click", page_size=24)
            for it in raw:
                if it["bvid"] not in seen_bv and is_pure_music_item(it["title"], it["duration"], allow_long=False):
                    seen_bv.add(it["bvid"])
                    items.append(it)
        elif mode == "vocal":
            keywords = ["神仙翻唱 完整版", "VOCALOID 原创曲", "日语翻唱 治愈", "古风翻唱 温柔"]
            kw = keywords[(page - 1) % len(keywords)]
            raw, _ = await wbi_search_music(kw, page=((page - 1) // len(keywords)) + 1, order="totalrank", page_size=24)
            for it in raw:
                if it["bvid"] not in seen_bv and is_pure_music_item(it["title"], it["duration"], allow_long=False):
                    seen_bv.add(it["bvid"])
                    items.append(it)
        elif mode == "mix":
            keywords = ["循环歌单 网易云热歌", "深夜歌单 循环", "华语流行 无损 合集"]
            kw = keywords[(page - 1) % len(keywords)]
            raw, _ = await wbi_search_music(kw, page=((page - 1) // len(keywords)) + 1, order="click", page_size=20)
            for it in raw:
                if it["bvid"] not in seen_bv and it["duration"] >= 300:
                    seen_bv.add(it["bvid"])
                    items.append(it)
        else:
            # Purified Bilibili c/music recommendation stream (pull up to 4 rounds so we always get clean songs)
            for sub_off in range(4):
                did = (page - 1) * 4 + 1 + sub_off
                url = (
                    f"https://api.bilibili.com/x/web-interface/region/feed/rcmd"
                    f"?display_id={did}&request_cnt=20&from_region=1003"
                )
                async with sess.get(url, headers=headers) as resp:
                    payload = await resp.json()
                raw_list = ((payload.get("data") or {}).get("archives") or [])
                for v in raw_list:
                    bvid = v.get("bvid")
                    title = v.get("title") or ""
                    dur = int(v.get("duration") or 0)
                    if not bvid or bvid in seen_bv or not is_pure_music_item(title, dur, allow_long=False):
                        continue
                    seen_bv.add(bvid)
                    pic = v.get("cover") or v.get("pic") or ""
                    if pic.startswith("http://"):
                        pic = "https://" + pic[7:]
                    items.append({
                        "source": "bilibili",
                        "bvid": bvid,
                        "cid": v.get("cid") or 0,
                        "page": 1,
                        "title": title,
                        "artist": (v.get("author") or {}).get("name") or "B站音乐人",
                        "cover": pic,
                        "duration": dur,
                        "views": int((v.get("stat") or {}).get("view") or 0),
                        "sourceUrl": f"https://www.bilibili.com/video/{bvid}",
                    })
                    if len(items) >= 16:
                        break
                if len(items) >= 16:
                    break
            # Fallback backfill with curated cover/music search if c/music stream is too noisy
            if len(items) < 8:
                raw, _ = await wbi_search_music("好听的单曲 翻唱 完整版", page=page, order="totalrank", page_size=24)
                for it in raw:
                    if it["bvid"] not in seen_bv and is_pure_music_item(it["title"], it["duration"], allow_long=False):
                        seen_bv.add(it["bvid"])
                        items.append(it)
                        if len(items) >= 16:
                            break
    except Exception as exc:
        return web.json_response({"error": f"拉取音乐推荐失败：{exc}"}, status=502)

    return web.json_response({
        "mode": mode,
        "page": page,
        "loggedIn": bool((store.data.get("settings") or {}).get("sessdata")),
        "items": items[:18],
    })


def _matches_search_query(q: str, item: Dict[str, Any]) -> bool:
    """Verify priority-UP results actually match the search keyword instead of B站 returning top popular videos."""
    q_norm = re.sub(r"\s+", "", (q or "").lower())
    if not q_norm:
        return True
    hay = f"{item.get('title', '')} {item.get('artist', '')}".lower()
    hay_compact = re.sub(r"\s+", "", hay)
    if q_norm in hay_compact:
        return True
    tokens = [t.lower() for t in re.split(r"[\s/]+", (q or "").strip()) if len(t.strip()) >= 1]
    if len(tokens) >= 2 and all(t in hay for t in tokens):
        return True
    return False


async def handle_search_music(request: web.Request) -> web.Response:
    q = (request.query.get("q") or "").strip()
    try:
        page = max(1, int(request.query.get("page", "1") or 1))
    except ValueError:
        return web.json_response({"error": "搜索页码无效"}, status=400)
    order = (request.query.get("order") or "totalrank").strip()
    if order not in ("totalrank", "click", "dm", "stow", "pubdate"):
        order = "totalrank"
    if not q:
        return web.json_response({"error": "请输入搜索关键词"}, status=400)
    try:
        ups = store.data["settings"].get("priorityUps") or DEFAULT_PRIORITY_UPS
        up_mids = {int(u["mid"]) for u in ups if u.get("mid")}
        up_order = "pubdate" if order == "pubdate" else "click"
        tasks = [
            wbi_space_videos(int(u["mid"]), keyword=q, page=page, order=up_order, page_size=12, is_priority=True)
            for u in ups
        ]
        tasks.append(wbi_search_music(q, page=page, order=order, page_size=24))
        results = await asyncio.gather(*tasks, return_exceptions=True)

        up_batches = []
        has_more = False
        for result in results[:-1]:
            if isinstance(result, SearchPage):
                batch = [it for it in result.items if _matches_search_query(q, it)]
                if batch:
                    up_batches.append(batch)
                    has_more |= result.has_more
        global_page = results[-1]
        partial = not isinstance(global_page, SearchPage)
        warning = ""
        if partial:
            warning = (str(global_page) if isinstance(global_page, SearchVerificationRequired)
                       else "B 站搜索暂时不可用，请稍后重试")
        if partial and not up_batches:
            return web.json_response({"error": warning}, status=502)
        global_res = [] if partial else global_page.items
        if not partial:
            has_more |= global_page.has_more

        merged: List[Dict[str, Any]] = []
        seen_bv = set()

        if order == "totalrank":
            max_up = max((len(b) for b in up_batches), default=0)
            for i in range(max_up):
                for b in up_batches:
                    if i < len(b):
                        it = b[i]
                        if it["bvid"] not in seen_bv:
                            seen_bv.add(it["bvid"])
                            merged.append(it)
            for it in global_res:
                if it["bvid"] not in seen_bv:
                    seen_bv.add(it["bvid"])
                    merged.append(it)
        else:
            # Strict B站 sort order (最多播放 / 最多弹幕 / 最多收藏 / 最新)
            up_bvs = {it["bvid"] for b in up_batches for it in b}
            for it in global_res:
                if it["bvid"] not in seen_bv:
                    seen_bv.add(it["bvid"])
                    if it["bvid"] in up_bvs or int(it.get("mid") or 0) in up_mids:
                        it["isPriority"] = True
                    merged.append(it)
            for b in up_batches:
                for it in b:
                    if it["bvid"] not in seen_bv:
                        seen_bv.add(it["bvid"])
                        merged.append(it)
            if order == "click":
                merged.sort(key=lambda x: int(x.get("views") or 0), reverse=True)

        return web.json_response({"query": q, "page": page, "order": order, "items": merged,
                                  "hasMore": has_more, "warning": warning})
    except Exception as exc:
        return web.json_response({"error": f"搜索 B 站音乐失败：{exc}"}, status=502)


def image_url(url):
    url = url.strip()
    if url.startswith("//"):
        return "https:" + url
    return "https://" + url[7:] if url.startswith("http://") else url


async def handle_img_proxy(request: web.Request) -> web.Response:
    url = (request.query.get("url") or "").strip()
    if not url:
        return web.Response(status=400)
    url = image_url(url)
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not (host.endswith(".hdslb.com") or host == "hdslb.com"):
        return web.Response(status=403)
    try:
        sess = await get_http()
        async with sess.get(url, headers=BILI_HEADERS) as resp:
            if resp.status != 200:
                return web.Response(status=resp.status)
            body = await resp.read()
            ctype = resp.headers.get("Content-Type", "image/jpeg").split(";")[0]
            return web.Response(
                body=body,
                content_type=ctype,
                headers={"Cache-Control": "public, max-age=86400"},
            )
    except Exception:
        return web.Response(status=502)


async def handle_open_external(request: web.Request) -> web.Response:
    body = await request.json()
    url = str(body.get("url") or "").strip()
    if not re.fullmatch(r"https?://(?:[a-z0-9-]+\.)*(?:bilibili\.com|b23\.tv)(?:[/?#][^\s\\]*)?", url, re.I | re.ASCII):
        return web.json_response({"error": "无效的外部链接"}, status=400)
    try:
        if os.name == "nt":
            os.startfile(url)
        else:
            import webbrowser
            webbrowser.open(url)
        return web.json_response({"ok": True})
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=500)


BACKUP_FIELDS = ("id", "source", "bvid", "cid", "page", "title", "artist", "album", "cover",
                 "duration", "favorite", "trimStart", "trimEnd", "playCount", "addedAt", "isChapter",
                 "lyricOffset", "quality")


def backup_cover(value):
    cover = image_url(value).split("?")[0].split("#")[0]
    return cover if re.fullmatch(r"https://(?:[a-z0-9-]+\.)*(?:hdslb\.com|ytimg\.com)/[^\s\\]*",
                                 cover, re.I | re.ASCII) else ""


def youtube_url(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"https?://(?:(?:www\.|music\.|m\.)?youtube\.com|youtu\.be)/[^\s\\]+", value, re.ASCII
    ):
        raise ValueError("不支持的外部音源")
    url = urllib.parse.urlsplit(value)
    if url.hostname == "youtu.be" or url.path.startswith(("/shorts/", "/live/", "/embed/")):
        video = url.path.rstrip("/").split("/")[-1]
    else:
        video = urllib.parse.parse_qs(url.query).get("v", [""])[0]
    if not re.fullmatch(r"[\w-]{11}", video, re.ASCII):
        raise ValueError("无效的 YouTube 视频 ID")
    return f"https://www.youtube.com/watch?v={video}"


def portable_library():
    tracks = []
    for track in store.data["tracks"]:
        item = {key: track[key] for key in BACKUP_FIELDS if key in track}
        if item.get("cover"):
            item["cover"] = backup_cover(item["cover"])
        if track.get("source") == "ytdlp":
            item["sourceUrl"] = youtube_url(track.get("sourceUrl"))
        tracks.append(item)
    playlists = [{key: playlist[key] for key in ("id", "name", "trackIds", "createdAt") if key in playlist}
                 for playlist in store.data["playlists"]]
    return {"version": 1, "tracks": tracks, "playlists": playlists}


def backup_id(value):
    if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", value)
            or value.startswith("preview_") or Path(value).is_reserved()):
        raise ValueError("备份中的标识无效")
    return value


def backup_track(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("title"), str) or not raw["title"].strip():
        raise ValueError("无效的曲目")
    tid = backup_id(raw.get("id"))
    track = {key: raw[key] for key in BACKUP_FIELDS if key in raw}
    for key in ("artist", "album", "cover", "quality", "bvid"):
        if not isinstance(track.get(key, ""), str):
            raise ValueError("曲目文本字段无效")
    for key in ("favorite", "isChapter"):
        if not isinstance(track.get(key, False), bool):
            raise ValueError("曲目标记无效")
    for key in ("duration", "trimStart", "trimEnd", "lyricOffset", "addedAt", "playCount", "cid", "page"):
        value = track.get(key, 0)
        if type(value) not in (int, float) or not math.isfinite(value) or (key != "lyricOffset" and value < 0):
            raise ValueError("曲目数值无效")
        if key in ("cid", "page") and type(value) is not int:
            raise ValueError("分 P 信息无效")
    track.setdefault("artist", "")
    if track.get("trimEnd") and track["trimEnd"] <= track.get("trimStart", 0):
        raise ValueError("无效的剪辑区间")
    track["cover"] = backup_cover(track.get("cover", ""))
    source = track.get("source")
    if source != "bilibili" and (track.get("bvid") or track.get("cid") or track.get("isChapter")):
        raise ValueError("来源与分 P 信息不匹配")
    if source == "bilibili":
        if not re.fullmatch(r"BV[A-Za-z0-9]{1,20}", track.get("bvid", "")):
            raise ValueError("无效的 BV 号")
        track["sourceUrl"] = f"https://www.bilibili.com/video/{track['bvid']}?p={track.get('page') or 1}"
        if track.get("isChapter"):
            track["sourceUrl"] += f"&t={int(track.get('trimStart', 0))}"
    elif source == "local":
        path = next((LOCAL_AUDIO_DIR / f"{tid}{ext}" for ext in AUDIO_EXTENSIONS
                     if (LOCAL_AUDIO_DIR / f"{tid}{ext}").is_file()), None)
        if not path or path.resolve().parent != LOCAL_AUDIO_DIR.resolve() or path.is_symlink():
            raise ValueError("本机缺少备份引用的本地音频，请先还原 local_audio 目录")
        track["local_path"] = str(path)
    elif source == "ytdlp":
        track["sourceUrl"] = youtube_url(raw.get("sourceUrl"))
    else:
        raise ValueError("不支持的外部音源，未修改曲库")
    update_chapter_duration(track)
    return track


def track_identity(track):
    if track["source"] == "ytdlp":
        return "ytdlp", youtube_url(track.get("sourceUrl"))
    if track["source"] != "bilibili":
        return track["source"], track["id"]
    part = track.get("cid") or f"p{track.get('page') or 1}"
    chapter = (track.get("trimStart"), track.get("trimEnd")) if track.get("isChapter") else None
    return track["bvid"], part, chapter


def plan_import(backup, mode):
    if (mode not in ("merge", "replace") or not isinstance(backup, dict)
            or type(backup.get("version")) is not int or backup["version"] != 1):
        raise ValueError("需要 BiliWave v1 曲库备份")
    if not all(isinstance(backup.get(key), list) for key in ("tracks", "playlists")) or not backup["tracks"]:
        raise ValueError("曲库为空或格式错误")
    merge = mode == "merge"
    tracks = list(store.data["tracks"]) if merge else []
    playlists = [dict(item, trackIds=list(item["trackIds"])) for item in store.data["playlists"]] if merge else []
    by_id = {track["id"]: track for track in store.data["tracks"]}
    identities = {track_identity(track): track["id"] for track in tracks}
    shared = {(track.get("bvid"), track.get("cid")): audio_key(track) for track in by_id.values() if track.get("cid")}
    mapping = {}
    incoming_ids = set()
    existing_ids = {tid.lower(): tid for tid in by_id}
    reused = 0
    for raw in backup["tracks"]:
        track = backup_track(raw)
        tid = track["id"]
        if tid.lower() in incoming_ids or existing_ids.get(tid.lower(), tid) != tid:
            raise ValueError("备份中存在重复曲目 ID")
        incoming_ids.add(tid.lower())
        identity = track_identity(track)
        if merge and identity in identities:
            mapping[tid] = identities[identity]
            reused += 1
            continue
        if tid in by_id and track_identity(by_id[tid]) != identity:
            if track["source"] == "local":
                raise ValueError("本地音频 ID 冲突")
            track["id"] = f"tr_{uuid.uuid4().hex[:10]}"
        if track.get("cid") and track["source"] == "bilibili":
            key = shared.setdefault((track["bvid"], track["cid"]), track["id"])
            if key != track["id"] or track.get("isChapter"):
                track["cacheKey"] = key
        mapping[tid] = identities[identity] = track["id"]
        tracks.append(track)
    existing = {item["id"]: item for item in playlists}
    seen = set()
    for raw in backup["playlists"]:
        if not isinstance(raw, dict) or not isinstance(raw.get("name"), str) or not isinstance(raw.get("trackIds"), list):
            raise ValueError("歌单格式无效")
        pid = backup_id(raw.get("id"))
        if not pid.startswith("pl_") or pid in seen:
            raise ValueError("歌单 ID 无效或重复")
        seen.add(pid)
        if any(not isinstance(tid, str) or tid not in mapping for tid in raw["trackIds"]):
            raise ValueError("歌单引用了不存在的曲目")
        created = raw.get("createdAt", 0)
        if not raw["name"].strip() or type(created) is not int or created < 0:
            raise ValueError("歌单信息无效")
        playlist = existing.get(pid)
        if not playlist:
            playlist = dict(id=pid, name=raw["name"], trackIds=[], createdAt=created)
            playlists.append(playlist)
        playlist["trackIds"] = list(dict.fromkeys(playlist["trackIds"] + [mapping[tid] for tid in raw["trackIds"]]))
    result = {**store.data, "tracks": tracks, "playlists": playlists}
    return result, {"tracks": len(tracks), "playlists": len(playlists), "reused": reused}


async def handle_library_export(request):
    try:
        return web.json_response(portable_library(), headers={"Cache-Control": "no-store"})
    except ValueError:
        return web.json_response({"error": "曲库中有不支持导出的音源，请检查外部链接"}, status=400)


async def handle_library_restore(request):
    if request.content_type != "application/json" or not request.content_length or request.content_length > 11 * 1024 * 1024:
        return web.json_response({"error": "请选择有效的 JSON 备份（不超过 10 MB）"}, status=400)
    try:
        body = await request.clone(client_max_size=11 * 1024 * 1024).json()
        if not isinstance(body, dict):
            raise ValueError("备份格式错误")
        mode = body.get("mode", "merge")
        incoming = body.get("backup")
        result, summary = plan_import(incoming, mode)
        previous = portable_library()
        snapshot = json.dumps([previous, incoming, mode], sort_keys=True, ensure_ascii=False, allow_nan=False)
        revision = hashlib.sha256(snapshot.encode()).hexdigest()
    except (ValueError, TypeError, OverflowError, RecursionError):
        return web.json_response({"error": "无法导入，请检查备份格式、歌单引用和本地音频是否完整"}, status=400)
    if request.match_info["action"] == "preview":
        return web.json_response({**summary, "revision": revision})
    if body.get("revision") != revision or (mode == "replace" and body.get("confirmReplace") is not True):
        return web.json_response({"error": "未确认覆盖或曲库已变化，请重新预览"}, status=409)
    recovery = DATA_DIR / f"before-import-{time.time_ns()}.json"
    original = store.data
    try:
        store._write(previous, recovery)
    except (OSError, ValueError, TypeError):
        return web.json_response({"error": "无法写入恢复点，已取消导入"}, status=500)
    store.data = result
    try:
        store.save()
    except (OSError, ValueError, TypeError, RuntimeError):
        store.data = original
        try:
            store._save_backup()
        except OSError:
            pass
        return web.json_response({"error": "无法保存曲库，已取消导入"}, status=500)
    return web.json_response({**summary, "recovery": recovery.name})


async def handle_open_folder(request):
    folder = DATA_DIR if request.match_info["folder"] == "data" else DATA_DIR / "cache"
    try:
        os.startfile(str(folder))
    except (AttributeError, OSError):
        return web.json_response({"error": "无法打开目录，请在 Windows 文件资源管理器中打开 data 文件夹"}, status=500)
    return web.json_response({"ok": True})


async def handle_health(request: web.Request) -> web.Response:
    return web.json_response({
        "ok": True,
        "app": APP_NAME,
        "version": APP_VERSION,
        "tracks": len(store.data["tracks"]),
    })


def public_settings() -> Dict[str, Any]:
    settings = store.data["settings"]
    settings_view = {k: v for k, v in settings.items() if k not in PRIVATE_SETTINGS}
    settings_view["hasCookie"] = bool((settings.get("sessdata") or "").strip())
    return settings_view


async def handle_get_library(request: web.Request) -> web.Response:
    return web.json_response({
        "tracks": [enrich_track(t) for t in store.data["tracks"]],
        "playlists": store.data["playlists"],
        "settings": public_settings(),
        "notice": store.recovery_notice,
        "cache": compute_cache_stats(),
    })


async def handle_resolve(request: web.Request) -> web.Response:
    try:
        body = await request.json()
        raw = (body.get("input") or "").strip()
        if not raw:
            return web.json_response({"error": "请粘贴 B 站视频链接或 BV 号"}, status=400)

        parsed = await extract_bvid_and_page(raw)
        if parsed.get("bvid") or parsed.get("aid"):
            result = await resolve_bilibili_view(bvid=parsed.get("bvid"), aid=parsed.get("aid"))
            result["requestedPage"] = parsed.get("page")
            return web.json_response(result)

        if parsed.get("url"):
            try:
                result = await resolve_via_ytdlp(parsed["url"])
                return web.json_response(result)
            except ImportError:
                return web.json_response({"error": "非 B 站链接需要安装 yt-dlp 支持"}, status=400)
            except Exception as exc:
                return web.json_response({"error": f"解析链接失败：{exc}"}, status=400)

        return web.json_response({"error": "未识别到有效的 B 站 BV 号或视频链接"}, status=400)
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=500)


async def resolve_import_items(items):
    def missing_cid(item):
        return item.get("source", "bilibili") == "bilibili" and item.get("bvid") and not item.get("cid")

    resolved = dict.fromkeys(item["bvid"] for item in items if missing_cid(item))
    pending = iter(resolved)

    async def worker():
        for bvid in pending:
            try:
                async with import_slots:
                    view = await resolve_bilibili_view(bvid=bvid)
                parts = view.get("items") or []
                if parts and parts[0].get("cid"):
                    resolved[bvid] = parts[0]
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
                continue

    await asyncio.gather(*(worker() for _ in range(min(3, len(resolved)))))
    return [resolved[item["bvid"]] if missing_cid(item) else item for item in items]


async def handle_import_tracks(request: web.Request) -> web.Response:
    body = await request.json()
    items: List[Dict[str, Any]] = body.get("items") or []
    playlist_id: Optional[str] = body.get("playlistId")
    new_playlist_name: Optional[str] = (body.get("newPlaylistName") or "").strip() or None

    if not isinstance(items, list) or not items or not all(
        isinstance(item, dict) and isinstance(item.get("bvid", ""), str) for item in items
    ):
        return web.json_response({"error": "没有可导入的曲目"}, status=400)

    resolved = await resolve_import_items(items)
    items = [item for item in resolved if item]
    failed = len(resolved) - len(items)
    if not items:
        return web.json_response({"error": f"{failed} 首曲目解析失败，请稍后重试"}, status=502)

    created_playlist = None
    if new_playlist_name:
        created_playlist = {
            "id": f"pl_{uuid.uuid4().hex[:10]}",
            "name": new_playlist_name,
            "trackIds": [],
            "createdAt": int(time.time()),
        }
        store.data["playlists"].append(created_playlist)
        playlist_id = created_playlist["id"]

    added: List[Dict[str, Any]] = []
    reused = 0
    for raw in items:
        # Deduplicate same bvid+cid (only for non-chapter-split tracks)
        existing = None
        if raw.get("source", "bilibili") == "bilibili" and raw.get("bvid") and raw.get("cid"):
            for t in store.data["tracks"]:
                if t.get("bvid") == raw["bvid"] and t.get("cid") == raw["cid"] and not t.get("isChapter"):
                    existing = t
                    break
        if existing:
            track = existing
            reused += 1
        else:
            track = {
                "id": f"tr_{uuid.uuid4().hex[:10]}",
                "source": raw.get("source", "bilibili"),
                "bvid": raw.get("bvid", ""),
                "cid": raw.get("cid", 0),
                "page": raw.get("page", 1),
                "title": raw.get("title", "Untitled"),
                "artist": raw.get("artist", "Unknown"),
                "album": raw.get("album", ""),
                "cover": raw.get("cover", ""),
                "duration": int(raw.get("duration") or 0),
                "sourceUrl": raw.get("sourceUrl", ""),
                "favorite": False,
                "trimStart": 0.0,
                "trimEnd": 0.0,
                "playCount": 0,
                "addedAt": int(time.time()),
            }
            store.data["tracks"].insert(0, track)
        added.append(track)

        if playlist_id:
            for pl in store.data["playlists"]:
                if pl["id"] == playlist_id and track["id"] not in pl["trackIds"]:
                    pl["trackIds"].append(track["id"])

    store.save()
    return web.json_response({
        "added": [enrich_track(t) for t in added],
        "reused": reused,
        "failed": failed,
        "playlist": created_playlist,
    })


async def handle_upload_local(request: web.Request) -> web.Response:
    reader = await request.multipart()
    added: List[Dict[str, Any]] = []
    while True:
        part = await reader.next()
        if part is None:
            break
        if part.name != "files":
            continue
        filename = part.filename or f"audio_{uuid.uuid4().hex[:6]}.mp3"
        ext = Path(filename).suffix.lower() or ".mp3"
        if ext not in (".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aac", ".webm"):
            continue
        tid = f"tr_{uuid.uuid4().hex[:10]}"
        dest = LOCAL_AUDIO_DIR / f"{tid}{ext}"
        with dest.open("wb") as f:
            while True:
                chunk = await part.read_chunk(65536)
                if not chunk:
                    break
                f.write(chunk)
        stem = Path(filename).stem
        track = {
            "id": tid,
            "source": "local",
            "title": stem,
            "artist": "本地音乐",
            "album": "",
            "cover": "",
            "duration": 0,
            "local_path": str(dest),
            "sourceUrl": "",
            "favorite": False,
            "trimStart": 0.0,
            "trimEnd": 0.0,
            "playCount": 0,
            "addedAt": int(time.time()),
        }
        store.data["tracks"].insert(0, track)
        added.append(track)

    store.save()
    return web.json_response({"added": [enrich_track(t) for t in added]})


async def handle_patch_track(request: web.Request) -> web.Response:
    tid = request.match_info["id"]
    track = store.get_track(tid)
    if not track:
        return web.json_response({"error": "曲目不存在"}, status=404)
    body = await request.json()
    previous = track.copy()
    for field in ("title", "artist", "favorite", "trimStart", "trimEnd", "duration", "playCount", "lyricOffset"):
        if field == "duration" and tid in limited_streams:
            continue
        if field in body:
            track[field] = body[field]
    try:
        update_chapter_duration(track)
        store.save()
    except (ValueError, TypeError, OSError):
        track.clear()
        track.update(previous)
        return web.json_response({"error": "曲目信息保存失败"}, status=500)
    return web.json_response({"track": enrich_track(track)})


def smart_clean_meta(raw_title: str, raw_artist: str) -> tuple:
    title = (raw_title or "").strip()
    artist = (raw_artist or "").strip()

    # 1. Extract 《Song Title》 first
    m_song = re.search(r"《([^》]{1,48})》", title)
    if m_song:
        song = m_song.group(1).strip()
    else:
        # Remove bracketed prefixes/tags like 【Hi-Res无损】 [1080P]
        song = re.sub(r"【[^】]*】|\[[^\]]*\]|（[^）]*(?:无损|Hi-?Res|音质|歌词|现场|Live|MV|翻唱)[^）]*）", "", title, flags=re.IGNORECASE)
        song = re.sub(r"^[\s\-–—|｜·]+|[\s\-–—|｜·]+$", "", song).strip() or title

    # 2. Extract real singer from patterns like "》- 歌手" or "【歌名｜歌手】"
    singer = artist
    m_after = re.search(r"》\s*[\-–—|｜]\s*([^\s\-–—|｜‘'\"【(（]{1,28})", title)
    if m_after:
        singer = m_after.group(1).strip()
    else:
        m_br = re.search(r"【[^】|｜]{1,36}[|｜]\s*([^】]{1,24})】", title)
        if m_br:
            cand = m_br.group(1).strip()
            if cand and not re.search(r"(无损|Hi-?Res|音质|歌词|原唱|翻唱)", cand, re.IGNORECASE):
                singer = cand
    return song, singer


def parse_lrc_lines(lrc_text: str, trans_text: str = "") -> List[Dict[str, Any]]:
    ts_re = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")

    def _parse_map(txt: str) -> dict:
        out = {}
        offset = re.search(r"\[offset:\s*([+-]?\d+)\s*\]", txt or "", re.I)
        advance = int(offset.group(1)) / 1000 if offset else 0
        for line in (txt or "").splitlines():
            matches = list(ts_re.finditer(line))
            if not matches:
                continue
            content = ts_re.sub("", line).strip()
            markers = list(re.finditer(r"<(\d{1,3}):(\d{2}(?:\.\d{1,3})?)>", content))
            words = []
            if markers:
                for index, marker in enumerate(markers):
                    end = markers[index + 1].start() if index + 1 < len(markers) else len(content)
                    stamp = int(marker[1]) * 60 + float(marker[2]) - advance
                    words.append({"time": round(stamp, 3), "text": content[marker.end():end]})
                prefix = content[:markers[0].start()]
                content = prefix + "".join(word["text"] for word in words)
                if prefix or len(matches) > 1:
                    words = []
            if not content:
                continue
            for m in matches:
                mm = int(m.group(1))
                ss = int(m.group(2))
                ms_raw = m.group(3) or "0"
                frac = int(ms_raw) / (1000.0 if len(ms_raw) == 3 else 100.0 if len(ms_raw) == 2 else 10.0)
                stamp = round(mm * 60 + ss + frac - advance, 3)
                row = out.setdefault(stamp, {"time": stamp, "text": content, "trans": ""})
                if content != row["text"]:
                    row["trans"] = " / ".join(dict.fromkeys(filter(None, [row["trans"], content])))
                elif words:
                    row["words"] = words
        return out

    main_lines = _parse_map(lrc_text)
    trans_lines = _parse_map(trans_text)
    for stamp, translation in trans_lines.items():
        if not main_lines:
            break
        closest = min(main_lines, key=lambda value: abs(value - stamp))
        row = main_lines[closest]
        if abs(closest - stamp) < 0.45 and not row["trans"] and translation["text"] != row["text"]:
            row["trans"] = translation["text"]
    return [main_lines[stamp] for stamp in sorted(main_lines)]


def _norm_lyric_text(s: str) -> str:
    return re.sub(r"[\s\-–—_·•.,!?！？。，、/｜|()（）\[\]【】'\"`~～:：]+", "", (s or "").lower())


def extract_lyric_queries(raw_title: str, raw_artist: str) -> List[str]:
    """Generate clean search query candidates for noisy Bilibili titles."""
    song, singer = smart_clean_meta(raw_title, raw_artist)
    noisy_artists = {
        "vv音乐局", "jlrs-jayfm", "本地音乐", "b站音乐人", "b站up主",
        "苏维埃冰棺中的伊利亚", "恶役大纱布", "切剣", "一个无聊的念",
    }
    clean_singer = "" if singer.lower() in noisy_artists else singer

    stripped = re.sub(r"【[^】]*】|\[[^\]]*\]", " ", raw_title or "")
    stripped = re.sub(r"（\s*(?:by|BY|By|翻唱|原唱|中字|歌词|无损)[^）]*）", " ", stripped)
    stripped = re.sub(r"\(\s*(?:feat\.?|ft\.?|cv\.?|ver\.?|by)[^)]*\)", " ", stripped, flags=re.IGNORECASE)
    stripped = re.sub(r"(?:feat\.?|ft\.?)\s*[^/\-|｜(（【\[]+", " ", stripped, flags=re.IGNORECASE)
    parts = [p.strip(" -–—|｜·:：") for p in re.split(r"[/|｜]|(?:\s+[-–—]\s+)", stripped) if p.strip(" -–—|｜·:：")]

    # Extract creator after BY: if present
    by_m = re.search(r"(?:by|BY|By)[:：\s]+([^\s（）()【】]+)", raw_title or "")
    by_artist = by_m.group(1).strip() if by_m else ""

    noisy_songs = {"原唱版", "翻唱版", "完整版", "官方版", "纯享版", "高音质", "现场版", "live", "mv"}
    cands: List[str] = []
    if song and song.lower() not in noisy_songs and (by_artist or clean_singer):
        cands.append(f"{song} {by_artist or clean_singer}".strip())
    if song and song.lower() not in noisy_songs:
        cands.append(song)
    for p in parts:
        if len(p) >= 2 and p.lower() not in noisy_songs:
            if by_artist:
                cands.append(f"{p} {by_artist}")
            cands.append(p)
    if clean_singer and parts and parts[0].lower() not in noisy_songs:
        cands.append(f"{parts[0]} {clean_singer}")

    seen = set()
    out: List[str] = []
    for q in cands:
        q2 = re.sub(r"\s+", " ", q).strip()
        if q2 and q2.lower() not in seen:
            seen.add(q2.lower())
            out.append(q2)
    return out[:6]


def _score_lyric_candidate(track_title: str, track_artist: str, queries: List[str], cand_name: str, cand_artist: str) -> float:
    cn = _norm_lyric_text(cand_name)
    ca = _norm_lyric_text(cand_artist)
    if not cn:
        return 0.0
    refs = [_norm_lyric_text(q) for q in queries] + [_norm_lyric_text(track_title)]
    refs = [r for r in refs if r]

    best = 0.0
    for r in refs:
        if cn == r:
            best = max(best, 1.0)
        elif len(cn) >= 2 and (cn in r or r in cn):
            ratio = min(len(cn), len(r)) / max(len(cn), len(r), 1)
            best = max(best, 0.55 + 0.4 * ratio)
        else:
            # Character bigram / token overlap (handle kanji/simplified variants like 愛 vs 爱)
            cn_s = cn.replace("愛", "爱")
            r_s = r.replace("愛", "爱")
            if cn_s == r_s:
                best = max(best, 0.98)
            elif len(cn_s) >= 2 and (cn_s in r_s or r_s in cn_s):
                best = max(best, 0.72)
            else:
                set_c = set(cn_s)
                set_r = set(r_s)
                inter = len(set_c & set_r)
                if inter >= 2:
                    best = max(best, 0.45 * (inter / max(len(set_c), 1)))
    ta = _norm_lyric_text(track_artist)
    tt = _norm_lyric_text(track_title)
    if ca and (ca in tt or (ta and ca in ta)):
        best = min(1.0, best + 0.18)
    return round(best, 3)


def parse_srt_lines(srt_text: str) -> List[Dict[str, Any]]:
    stamp = r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
    ts_re = re.compile(stamp + r"\s*-->\s*" + stamp)

    def seconds(parts):
        hours, minutes, seconds_part, fraction = parts
        return int(hours) * 3600 + int(minutes) * 60 + int(seconds_part) + int(fraction.ljust(3, "0")) / 1000

    blocks = re.split(r"\r?\n\r?\n+", (srt_text or "").strip())
    out: List[Dict[str, Any]] = []
    for blk in blocks:
        rows = [r.strip() for r in blk.splitlines() if r.strip()]
        if not rows:
            continue
        for idx, row in enumerate(rows[:2]):
            match = ts_re.search(row)
            if not match:
                continue
            start = seconds(match.groups()[:4])
            end = seconds(match.groups()[4:])
            body = rows[idx + 1:]
            if body and end > start:
                out.append({"time": start, "end": end, "text": body[0], "trans": " ".join(body[1:])})
            break
    return out


def parse_custom_lyrics_input(raw_text: str, duration: float = 0.0) -> tuple:
    txt = (raw_text or "").strip()
    if not txt:
        return [], "自定义歌词"
    if re.search(r"\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\]", txt):
        lines = parse_lrc_lines(txt)
        return lines, "自定义 LRC 歌词"
    if re.search(r"\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}\s*-->", txt):
        lines = parse_srt_lines(txt)
        return lines, "自定义 SRT 字幕"
    raw_rows = [r.strip() for r in txt.splitlines() if r.strip()]
    if not raw_rows:
        return [], "自定义文本歌词"
    length = duration if duration > 0 else len(raw_rows) * 3.2 + 6
    intro = min(2, length * 0.05)
    step = (length - 3 * intro) / len(raw_rows)
    lines = [
        {"time": round(intro + i * step, 3), "text": r, "trans": ""}
        for i, r in enumerate(raw_rows)
    ]
    return lines, "自定义文本歌词（均匀滚动）"


def cached_lyric_lines(track, cached):
    lines = cached.get("lines") or []
    source = cached.get("source", "")
    if source.startswith("自定义文本歌词") and track.get("duration"):
        return parse_custom_lyrics_input("\n".join(row["text"] for row in lines), float(track["duration"]))[0]
    if not cached.get("timeline") and source.startswith(("B站字幕", "B站 AI 字幕", "本地 Whisper")):
        return chapter_lines(track, lines)
    if not cached.get("timeline") and source == "自定义 LRC 歌词":
        merged = {}
        for row in lines:
            first = merged.setdefault(row["time"], row)
            if first["text"] != row["text"] and not first.get("trans"):
                first["trans"] = row["text"]
        return list(merged.values())
    return lines


async def _fetch_bili_subtitle_candidates(sess: aiohttp.ClientSession, track: Dict[str, Any]) -> List[Dict[str, Any]]:
    if track.get("source") != "bilibili" or not track.get("bvid") or not track.get("cid"):
        return []
    out: List[Dict[str, Any]] = []
    try:
        mk = await get_wbi_mixin_key()
        qs = sign_wbi_params({"bvid": track["bvid"], "cid": int(track["cid"])}, mk)
        async with sess.get(f"https://api.bilibili.com/x/player/wbi/v2?{qs}", headers=get_bili_request_headers()) as r:
            pdata = (await r.json()).get("data") or {}
        subs = ((pdata.get("subtitle") or {}).get("subtitles") or [])
        for s in subs:
            sub_url = s.get("subtitle_url") or ""
            if sub_url.startswith("//"):
                sub_url = "https:" + sub_url
            if not sub_url:
                continue
            try:
                async with sess.get(sub_url, headers=BILI_HEADERS) as sr:
                    sjson = await sr.json()
                lines = []
                for row in (sjson.get("body") or []):
                    c = (row.get("content") or "").strip()
                    if c:
                        lines.append({"time": round(float(row.get("from", 0)), 3), "text": c, "trans": ""})
                if not lines:
                    continue
                lan = str(s.get("lan") or "")
                is_ai = int(s.get("ai_type") or 0) == 1 or lan.startswith("ai-")
                lan_doc = s.get("lan_doc") or lan or "CC"
                out.append({
                    "id": f"bili:{lan}",
                    "provider": "bili_ai" if is_ai else "bili_cc",
                    "isAi": is_ai,
                    "title": track.get("title", ""),
                    "artist": f"B站{'AI识别' if is_ai else '内嵌'}字幕 ({lan_doc})",
                    "lineCount": len(lines),
                    "hasTrans": False,
                    "score": (0.95 if len(lines) >= 8 else 0.15) if not is_ai else 0.2,
                    "source": f"B站{' AI 字幕' if is_ai else '字幕'} ({lan_doc})",
                    "lines": lines,
                })
            except Exception:
                continue
    except Exception:
        pass
    return out


async def _search_netease_candidates(
    sess: aiohttp.ClientSession,
    queries: List[str],
    track_title: str,
    track_artist: str,
    manual: bool = False,
    limit: int = 5,
) -> List[Dict[str, Any]]:
    netease_headers = {
        "User-Agent": BILI_HEADERS["User-Agent"],
        "Referer": "https://music.163.com/",
        "Origin": "https://music.163.com",
    }
    candidates: List[Dict[str, Any]] = []
    seen_ids = set()
    for q_try in queries:
        if not q_try:
            continue
        try:
            s_url = "https://music.163.com/api/search/get/web?type=1&limit=6&s=" + urllib.parse.quote(q_try)
            async with sess.get(s_url, headers=netease_headers, timeout=aiohttp.ClientTimeout(total=8)) as r:
                s_res = await r.json(content_type=None)
            songs = ((s_res.get("result") or {}).get("songs") or [])
            for item in songs:
                sid = item.get("id")
                if not sid or sid in seen_ids:
                    continue
                seen_ids.add(sid)
                name = item.get("name") or ""
                ar = "/".join(a.get("name", "") for a in (item.get("artists") or [])[:2])
                score = _score_lyric_candidate(track_title, track_artist, queries, name, ar)
                if not manual and score < 0.34:
                    continue
                l_url = f"https://music.163.com/api/song/lyric?id={sid}&lv=1&tv=1"
                async with sess.get(l_url, headers=netease_headers, timeout=aiohttp.ClientTimeout(total=8)) as lr:
                    l_res = await lr.json(content_type=None)
                raw_lrc = ((l_res.get("lrc") or {}).get("lyric") or "")
                trans_lrc = ((l_res.get("tlyric") or {}).get("lyric") or "")
                parsed = parse_lrc_lines(raw_lrc, trans_lrc)
                if len(parsed) < 4:
                    continue
                candidates.append({
                    "id": f"netease:{sid}",
                    "provider": "netease",
                    "title": name,
                    "artist": ar or "网易云音乐",
                    "duration": round((item.get("duration") or 0) / 1000.0),
                    "lineCount": len(parsed),
                    "hasTrans": bool(trans_lrc.strip()),
                    "score": score,
                    "source": f"网易云 · {name}{f' · {ar}' if ar else ''}",
                    "lines": parsed,
                })
                if len(candidates) >= limit:
                    break
        except Exception:
            pass
        if len(candidates) >= limit or (not manual and any(c["score"] >= 0.75 for c in candidates)):
            break
    candidates.sort(key=lambda x: (x["score"], x["hasTrans"], x["lineCount"]), reverse=True)
    return candidates[:limit]


async def _search_lrclib_candidates(
    sess: aiohttp.ClientSession,
    queries: List[str],
    track_title: str,
    track_artist: str,
    manual: bool = False,
    limit: int = 4,
) -> List[Dict[str, Any]]:
    candidates: List[Dict[str, Any]] = []
    seen_ids = set()
    for q_try in queries[:3]:
        if not q_try:
            continue
        try:
            url = "https://lrclib.net/api/search?q=" + urllib.parse.quote(q_try)
            async with sess.get(url, headers={"User-Agent": "BiliWave/1.0"}, timeout=aiohttp.ClientTimeout(total=8)) as r:
                rows = await r.json(content_type=None)
            if not isinstance(rows, list):
                continue
            for item in rows[:8]:
                rid = item.get("id")
                if not rid or rid in seen_ids:
                    continue
                seen_ids.add(rid)
                name = item.get("trackName") or ""
                ar = item.get("artistName") or ""
                score = _score_lyric_candidate(track_title, track_artist, queries, name, ar)
                if not manual and score < 0.42:
                    continue
                synced = item.get("syncedLyrics") or ""
                parsed = parse_lrc_lines(synced) if synced else []
                if len(parsed) < 4:
                    continue
                candidates.append({
                    "id": f"lrclib:{rid}",
                    "provider": "lrclib",
                    "title": name,
                    "artist": ar or "LRCLIB",
                    "duration": round(float(item.get("duration") or 0)),
                    "lineCount": len(parsed),
                    "hasTrans": False,
                    "score": score,
                    "source": f"LRCLIB · {name}{f' · {ar}' if ar else ''}",
                    "lines": parsed,
                })
                if len(candidates) >= limit:
                    break
        except Exception:
            pass
        if candidates and not manual:
            break
    candidates.sort(key=lambda x: (x["score"], x["lineCount"]), reverse=True)
    return candidates[:limit]


def chapter_lines(track, lines):
    if not track.get("isChapter"):
        return lines
    start = float(track.get("trimStart") or 0)
    end = float(track.get("trimEnd") or 0)
    return [dict(row, time=round(row["time"] - start, 3)) for row in lines
            if row["time"] >= start and (end <= start or row["time"] < end)]


def lyric_rank(track, candidate):
    if candidate["provider"].startswith("bili"):
        if candidate["isAi"]:
            return 0.25
        return (0.82 if candidate["lineCount"] >= 8 else 0.52) + (0.03 if "zh" in candidate["id"] else 0)
    score = candidate["score"]
    artist = _norm_lyric_text(candidate["artist"])
    if artist and artist in _norm_lyric_text((track.get("artist") or "") + (track.get("title") or "")):
        score += 0.1
    duration = float(track.get("duration") or 0)
    length = candidate.get("duration")
    if duration and length:
        difference = abs(duration - length)
        score += 0.12 if difference <= 3 else -min(0.8, difference / max(20, duration * 0.25))
    for variant in (r"\blive\b|现场", r"翻唱|\bcover\b", r"加速|sped up", r"remix|混音", r"伴奏|instrumental"):
        if bool(re.search(variant, track["title"], re.I)) != bool(re.search(variant, candidate["title"], re.I)):
            score -= 0.22
    return score + (0.03 if candidate["hasTrans"] else 0)


async def ranked_lyrics(track, query="", manual=False):
    title, artist = track.get("title", ""), track.get("artist", "")
    queries = [query] if query else extract_lyric_queries(title, artist)
    session = await get_http()
    args = (session, queries[:3], query or title, "" if query else artist, manual or bool(query))
    jobs = [_search_netease_candidates(*args), _search_lrclib_candidates(*args)]
    if not query or manual:
        jobs.append(_fetch_bili_subtitle_candidates(session, track))
    groups = await asyncio.gather(*(asyncio.wait_for(job, 15 if manual else 8) for job in jobs),
                                  return_exceptions=True)
    ranked = []
    for group in groups:
        if isinstance(group, Exception):
            continue
        for candidate in group:
            if candidate["provider"].startswith("bili"):
                candidate["lines"] = chapter_lines(track, candidate["lines"])
                candidate["lineCount"] = len(candidate["lines"])
                if not candidate["lines"] or (not manual and candidate["lineCount"] < 4):
                    continue
            elif not manual and not query and candidate["score"] < 0.5:
                continue
            candidate["score"] = round(lyric_rank(track, candidate), 3)
            if manual or query or candidate["score"] >= 0.45 or candidate["provider"] == "bili_ai":
                ranked.append(candidate)
    return sorted(ranked, key=lambda item: item["score"], reverse=True), queries


async def handle_track_lyrics(request: web.Request) -> web.Response:
    tid = request.match_info["id"]
    track = store.get_track(tid)
    if not track:
        return web.json_response({"error": "曲目不存在"}, status=404)

    custom_q = (request.query.get("q") or "").strip()
    refresh = request.query.get("refresh") == "1"
    cache_file = cache_path(CACHE_LYRIC_DIR, tid, ".json")
    custom_file = cache_path(CACHE_LYRIC_DIR, tid, ".custom.json")

    if not custom_q and not refresh:
        for fpath in (custom_file, cache_file):
            if fpath.exists():
                try:
                    cached = json.loads(fpath.read_text(encoding="utf-8"))
                    if cached.get("lines") and (cached.get("timeline") or fpath == custom_file or len(cached["lines"]) >= 4):
                        cached["lines"] = cached_lyric_lines(track, cached)
                        if not cached["lines"]:
                            continue
                        cached["offset"] = float(track.get("lyricOffset", cached.get("offset")) or 0.0)
                        return web.json_response(cached)
                except Exception:
                    pass

    candidates, _ = await ranked_lyrics(track, custom_q)
    best = candidates[0] if candidates else {}
    lines = best.get("lines", [])
    payload = {
        "timeline": "track",
        "lines": lines,
        "source": best.get("source", ""),
        "offset": float(track.get("lyricOffset") or 0.0),
    }
    if lines and not custom_file.exists():
        try:
            cache_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    return web.json_response(payload)


async def handle_search_lyric_candidates(request: web.Request) -> web.Response:
    tid = request.match_info["id"]
    track = store.get_track(tid)
    if not track:
        return web.json_response({"error": "曲目不存在"}, status=404)
    q = (request.query.get("q") or "").strip()
    all_cands, queries = await ranked_lyrics(track, q, manual=True)
    for c in all_cands:
        c["preview"] = " / ".join(ln["text"] for ln in (c.get("lines") or [])[:2])
    return web.json_response({"candidates": all_cands, "queries": queries})


async def handle_save_track_lyrics(request: web.Request) -> web.Response:
    tid = request.match_info["id"]
    track = store.get_track(tid)
    if not track:
        return web.json_response({"error": "曲目不存在"}, status=404)
    body = await request.json()
    if "lines" in body and isinstance(body["lines"], list):
        lines = body["lines"]
        source_label = str(body.get("source") or "手动选择歌词")
        is_custom = bool(body.get("custom", True))
    else:
        raw_text = str(body.get("rawText") or "")
        if body.get("format") == "lrc":
            lines, source_label = parse_lrc_lines(raw_text), "本地 LRC 歌词"
        elif body.get("format") == "srt":
            lines, source_label = parse_srt_lines(raw_text), "本地 SRT 字幕"
        else:
            lines, source_label = parse_custom_lyrics_input(raw_text, float(track.get("duration") or 0))
        is_custom = True

    if not lines:
        return web.json_response({"error": "未识别到有效歌词内容"}, status=400)

    payload = {
        "lines": lines,
        "source": source_label,
        "offset": float(track.get("lyricOffset") or 0.0),
    }
    payload["timeline"] = "track"
    cache_file = cache_path(CACHE_LYRIC_DIR, tid, ".json")
    custom_file = cache_path(CACHE_LYRIC_DIR, tid, ".custom.json")
    cache_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    if is_custom:
        custom_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    elif custom_file.exists():
        try:
            custom_file.unlink()
        except Exception:
            pass
    return web.json_response(payload)


async def handle_delete_track_lyrics(request: web.Request) -> web.Response:
    tid = request.match_info["id"]
    if not store.get_track(tid):
        raise web.HTTPNotFound()
    for p in (cache_path(CACHE_LYRIC_DIR, tid, ".json"), cache_path(CACHE_LYRIC_DIR, tid, ".custom.json")):
        if p.exists():
            p.unlink()
    return web.json_response({"ok": True})


_whisper_model_instance = None


def _run_whisper_sync(audio_path: str) -> List[Dict[str, Any]]:
    global _whisper_model_instance
    from faster_whisper import WhisperModel
    if _whisper_model_instance is None:
        try:
            _whisper_model_instance = WhisperModel("small", device="cpu", compute_type="int8", local_files_only=True)
        except Exception:
            _whisper_model_instance = WhisperModel("base", device="cpu", compute_type="int8", local_files_only=True)
    segments, _info = _whisper_model_instance.transcribe(
        audio_path,
        vad_filter=True,
        beam_size=3,
        condition_on_previous_text=False,
    )
    out = []
    for seg in segments:
        txt = (seg.text or "").strip()
        if txt:
            out.append({"time": round(float(seg.start), 3), "text": txt, "trans": ""})
    return out


async def handle_transcribe_track_lyrics(request: web.Request) -> web.Response:
    tid = request.match_info["id"]
    track = store.get_track(tid)
    if not track:
        return web.json_response({"error": "曲目不存在"}, status=404)

    custom_file = cache_path(CACHE_LYRIC_DIR, tid, ".custom.json")
    previous_save = custom_file.stat().st_mtime_ns if custom_file.exists() else None
    audio_path: Optional[Path] = None
    tmp_path: Optional[Path] = None
    if track.get("source") == "local":
        lp = Path(track.get("local_path", ""))
        if lp.exists():
            audio_path = lp
    else:
        cached = get_cached_audio_path(tid, track.get("cacheKey"))
        if cached and cached.exists():
            audio_path = cached
        elif track.get("source") == "bilibili" and track.get("bvid"):
            if not track.get("cid"):
                view_res = await resolve_bilibili_view(bvid=track["bvid"])
                if view_res["items"]:
                    track["cid"] = view_res["items"][0]["cid"]
                    store.save()
            stream_info = await resolve_bilibili_audio_url(track["bvid"], int(track["cid"]), target_qn=0, enable_hires=False)
            tmp_path = cache_path(CACHE_LYRIC_DIR, f"_tmp_{tid}_{uuid.uuid4().hex}", ".m4a")
            sess = await get_http()
            async with sess.get(stream_info["url"], headers={"User-Agent": BILI_HEADERS["User-Agent"]}) as r:
                with open(tmp_path, "wb") as fh:
                    async for chunk in r.content.iter_chunked(65536):
                        fh.write(chunk)
            audio_path = tmp_path

    if not audio_path or not audio_path.exists():
        return web.json_response({"error": "找不到可听写的音频文件"}, status=404)

    try:
        loop = asyncio.get_running_loop()
        lines = chapter_lines(track, await loop.run_in_executor(None, _run_whisper_sync, str(audio_path)))
    except Exception as exc:
        return web.json_response({"error": f"本地 AI 听写失败：{exc}"}, status=500)
    finally:
        if tmp_path and tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass

    if not lines:
        return web.json_response({"error": "未听写出有效人声歌词（可能是纯音乐）"}, status=400)

    payload = {
        "lines": lines,
        "source": "本地 Whisper AI 听写",
        "timeline": "track",
        "offset": float(track.get("lyricOffset") or 0.0),
    }
    latest_save = custom_file.stat().st_mtime_ns if custom_file.exists() else None
    if latest_save != previous_save:
        return web.json_response({"error": "听写期间歌词已更改，已保留新版本"}, status=409)
    cache_path(CACHE_LYRIC_DIR, tid, ".json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    custom_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return web.json_response(payload)


async def handle_clean_names(request: web.Request) -> web.Response:
    body = await request.json()
    ids = body.get("ids")
    targets = store.data["tracks"] if not ids else [t for t in store.data["tracks"] if t["id"] in set(ids)]
    changed = 0
    for t in targets:
        new_title, new_artist = smart_clean_meta(t.get("title", ""), t.get("artist", ""))
        if new_title and (new_title != t.get("title") or (new_artist and new_artist != t.get("artist"))):
            t["title"] = new_title
            if new_artist:
                t["artist"] = new_artist
            changed += 1
    if changed:
        store.save()
    return web.json_response({"changed": changed})


async def handle_fav_folders(request: web.Request) -> web.Response:
    settings = store.data.get("settings") or {}
    uid = settings.get("dedeUserId") or (settings.get("user") or {}).get("mid")
    if not uid or not settings.get("sessdata"):
        return web.json_response({"error": "请先扫码登录 B 站账号后再读取收藏夹"}, status=401)
    sess = await get_http()
    async with sess.get(
        f"https://api.bilibili.com/x/v3/fav/folder/created/list-all?up_mid={uid}",
        headers=get_bili_request_headers(),
    ) as r:
        data = await r.json()
    if data.get("code") != 0:
        return web.json_response({"error": data.get("message") or "获取收藏夹失败"}, status=502)
    folders = (data.get("data") or {}).get("list") or []
    return web.json_response({
        "folders": [
            {"id": f.get("id"), "title": f.get("title"), "count": f.get("media_count", 0)}
            for f in folders
        ]
    })


async def handle_fav_items(request: web.Request) -> web.Response:
    media_id = request.query.get("media_id")
    page = max(1, int(request.query.get("page", "1") or 1))
    if not media_id:
        return web.json_response({"error": "缺少 media_id"}, status=400)
    sess = await get_http()
    async with sess.get(
        f"https://api.bilibili.com/x/v3/fav/resource/list?media_id={media_id}&pn={page}&ps=20",
        headers=get_bili_request_headers(),
    ) as r:
        data = await r.json()
    if data.get("code") != 0:
        return web.json_response({"error": data.get("message") or "读取收藏夹内容失败"}, status=502)
    d = data.get("data") or {}
    items = []
    for m in (d.get("medias") or []):
        if m.get("attr") == 9 or not m.get("bvid"):
            continue  # skip invalid/deleted videos
        pic = m.get("cover") or ""
        if pic.startswith("http://"):
            pic = "https://" + pic[7:]
        items.append({
            "source": "bilibili",
            "bvid": m.get("bvid"),
            "cid": 0,
            "page": 1,
            "title": m.get("title") or "",
            "artist": (m.get("upper") or {}).get("name") or "B站UP主",
            "cover": pic,
            "duration": int(m.get("duration") or 0),
            "sourceUrl": f"https://www.bilibili.com/video/{m.get('bvid')}",
        })
    return web.json_response({"items": items, "hasMore": bool(d.get("has_more"))})


async def handle_split_chapters(request: web.Request) -> web.Response:
    """Split a compilation/mix Bilibili video into individual trimmed tracks using official chapters or description timestamps."""
    tid = request.match_info["id"]
    track = store.get_track(tid)
    if not track or track.get("source") != "bilibili" or not track.get("bvid"):
        return web.json_response({"error": "仅支持 B 站视频拆分"}, status=400)

    bvid = track["bvid"]
    cid = int(track.get("cid") or 0)
    sess = await get_http()
    async with sess.get(
        f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}",
        headers=get_bili_request_headers(),
    ) as resp:
        view_data = (await resp.json()).get("data") or {}

    if not cid:
        cid = int(view_data.get("cid") or 0)
    total_dur = int(view_data.get("duration") or track.get("duration") or 0)
    desc = view_data.get("desc") or ""

    # 1. Try official Bilibili player view_points (chapters)
    chapters: List[Dict[str, Any]] = []
    try:
        mk = await get_wbi_mixin_key()
        qs = sign_wbi_params({"bvid": bvid, "cid": cid}, mk)
        async with sess.get(f"https://api.bilibili.com/x/player/wbi/v2?{qs}", headers=get_bili_request_headers()) as resp:
            pdata = (await resp.json()).get("data") or {}
        for vp in (pdata.get("view_points") or []):
            if vp.get("type") == 2 and vp.get("content"):
                chapters.append({
                    "start": float(vp.get("from", 0)),
                    "end": float(vp.get("to", 0)),
                    "title": vp["content"].strip(),
                })
    except Exception:
        pass

    # 2. Fallback: parse timestamps from UP uploader's description (e.g. "03:45 歌曲名")
    if len(chapters) < 2 and desc:
        parsed_pts: List[tuple] = []
        for line in desc.splitlines():
            m = re.search(r"(?:^|\s)(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:\s*[-–—~·.:|]?\s*)(.+)$", line.strip())
            if m:
                hh = int(m.group(1) or 0)
                mm = int(m.group(2))
                ss = int(m.group(3))
                sec = hh * 3600 + mm * 60 + ss
                title = re.sub(r"^[P\d.\s、]+", "", m.group(4)).strip()
                if title and len(title) >= 1:
                    parsed_pts.append((sec, title[:80]))
        # Sort and deduplicate monotonically
        parsed_pts.sort(key=lambda x: x[0])
        clean_pts: List[tuple] = []
        for sec, t in parsed_pts:
            if not clean_pts or sec > clean_pts[-1][0] + 8:
                clean_pts.append((sec, t))
        for i, (sec, t) in enumerate(clean_pts):
            nxt = clean_pts[i + 1][0] if i + 1 < len(clean_pts) else float(total_dur or 0)
            chapters.append({"start": float(sec), "end": float(nxt), "title": t})

    if len(chapters) < 2:
        return web.json_response({"error": "该视频没有官方章节或简介时间戳，无法自动拆分"}, status=400)

    shared_cache_key = track.get("cacheKey") or track["id"]
    track["cacheKey"] = shared_cache_key

    pl = {
        "id": f"pl_{uuid.uuid4().hex[:10]}",
        "name": (track.get("title") or bvid)[:28],
        "trackIds": [],
        "createdAt": int(time.time()),
    }
    store.data["playlists"].append(pl)

    created_tracks: List[Dict[str, Any]] = []
    for idx, ch in enumerate(chapters):
        start_s = max(0.0, ch["start"])
        end_s = max(0.0, ch["end"])
        seg_dur = int(end_s - start_s) if end_s > start_s else int(total_dur)
        nt = {
            "id": f"tr_{uuid.uuid4().hex[:10]}",
            "source": "bilibili",
            "bvid": bvid,
            "cid": cid,
            "page": track.get("page", 1),
            "title": ch["title"],
            "artist": track.get("artist", "B站音乐人"),
            "album": track.get("title", ""),
            "cover": track.get("cover", ""),
            "duration": max(1, seg_dur),
            "sourceUrl": f"https://www.bilibili.com/video/{bvid}?t={int(start_s)}",
            "favorite": False,
            "trimStart": round(start_s, 1),
            "trimEnd": round(end_s, 1) if end_s > start_s + 2 else 0.0,
            "isChapter": True,
            "cacheKey": shared_cache_key,
            "playCount": 0,
            "addedAt": int(time.time()),
        }
        store.data["tracks"].insert(idx, nt)
        pl["trackIds"].append(nt["id"])
        created_tracks.append(nt)

    store.save()
    return web.json_response({
        "count": len(created_tracks),
        "playlist": pl,
        "tracks": [enrich_track(t) for t in created_tracks],
    })


async def handle_delete_track(request: web.Request) -> web.Response:
    tid = request.match_info["id"]
    track = store.get_track(tid)
    if not track:
        return web.json_response({"error": "曲目不存在"}, status=404)

    store.data["tracks"] = [t for t in store.data["tracks"] if t["id"] != tid]
    for pl in store.data["playlists"]:
        pl["trackIds"] = [x for x in pl["trackIds"] if x != tid]
    store.save()

    # Keep shared audio until the last chapter or original track is removed.
    for key in {tid, audio_key(track)}:
        if any(audio_key(t) == key for t in store.data["tracks"]):
            continue
        await cancel_cache_tasks(key)
        for ext in AUDIO_EXTENSIONS:
            try:
                cache_path(CACHE_AUDIO_DIR, key, ext).unlink(missing_ok=True)
            except OSError:
                pass
    cv = get_cached_cover_path(tid)
    if cv:
        try:
            cv.unlink()
        except Exception:
            pass
    if track.get("source") == "local" and track.get("local_path"):
        try:
            Path(track["local_path"]).unlink(missing_ok=True)
        except Exception:
            pass

    return web.json_response({"ok": True, "cache": compute_cache_stats()})


async def handle_playlists_create(request: web.Request) -> web.Response:
    body = await request.json()
    name = (body.get("name") or "").strip()
    if not name:
        return web.json_response({"error": "歌单名不能为空"}, status=400)
    pl = {
        "id": f"pl_{uuid.uuid4().hex[:10]}",
        "name": name,
        "trackIds": [],
        "createdAt": int(time.time()),
    }
    store.data["playlists"].append(pl)
    store.save()
    return web.json_response({"playlist": pl})


async def handle_playlist_patch(request: web.Request) -> web.Response:
    pid = request.match_info["id"]
    pl = next((p for p in store.data["playlists"] if p["id"] == pid), None)
    if not pl:
        return web.json_response({"error": "歌单不存在"}, status=404)
    body = await request.json()
    if "name" in body and body["name"].strip():
        pl["name"] = body["name"].strip()
    if "addTrackId" in body:
        tid = body["addTrackId"]
        if tid not in pl["trackIds"]:
            pl["trackIds"].append(tid)
    if "removeTrackId" in body:
        tid = body["removeTrackId"]
        pl["trackIds"] = [x for x in pl["trackIds"] if x != tid]
    store.save()
    return web.json_response({"playlist": pl})


async def handle_playlist_delete(request: web.Request) -> web.Response:
    pid = request.match_info["id"]
    store.data["playlists"] = [p for p in store.data["playlists"] if p["id"] != pid]
    store.save()
    return web.json_response({"ok": True})


def save_settings(patch: Dict[str, Any]) -> None:
    settings = store.data["settings"]
    previous = settings.copy()
    settings.update(patch)
    try:
        store.save()
    except OSError:
        settings.clear()
        settings.update(previous)
        raise
    if "sessdata" in patch:
        stream_url_cache.clear()


def valid_setting(key, value):
    if key in ("visualizer", "vinylMode", "enableHiRes", "autoSkip", "rememberProgress", "groupParts"):
        return isinstance(value, bool)
    if key == "volume":
        return type(value) in (float, int) and 0 <= value <= 1
    if key == "playMode":
        return value in ("sequence", "single", "shuffle", "once")
    if key == "volumeNorm":
        return value in ("off", "standard", "dynamic")
    if key == "preferredQn":
        return type(value) is int and 0 <= value <= 1000
    if key == "maxCacheMB":
        return type(value) is int and -1 <= value <= 2**31 - 1
    if key == "sessdata":
        return isinstance(value, str) and 0 < len(value.strip()) <= 8192
    return False


async def handle_settings_patch(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest()
    if not isinstance(body, dict) or not all(valid_setting(key, value) for key, value in body.items()):
        return web.json_response({"error": "设置字段或取值无效"}, status=400)
    if "sessdata" in body:
        result = await validated_cookie(body["sessdata"].strip())
        if isinstance(result, web.Response):
            return result
        body.update(result)
    if "maxCacheMB" in body:
        body["autoCache"] = body["maxCacheMB"] != 0
    save_settings(body)
    if "maxCacheMB" in body:
        if not body["autoCache"]:
            await cancel_cache_tasks()
        enforce_cache_limit()
    return web.json_response({"settings": public_settings(), "cache": compute_cache_stats()})


async def handle_cache_clear(request: web.Request) -> web.Response:
    await cancel_cache_tasks()
    for p in CACHE_AUDIO_DIR.glob("*"):
        try:
            if p.is_file():
                p.unlink()
        except Exception:
            pass
    return web.json_response({"ok": True, "cache": compute_cache_stats()})


async def handle_cover(request: web.Request) -> web.StreamResponse:
    tid = request.match_info["id"]
    track = store.get_track(tid)
    if not track:
        raise web.HTTPNotFound()
    cached = get_cached_cover_path(tid)
    if cached:
        resp = web.FileResponse(cached)
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp

    if not track.get("cover"):
        return web.Response(status=404)

    cover_url = image_url(track["cover"])

    try:
        sess = await get_http()
        async with sess.get(cover_url, headers=BILI_HEADERS) as upstream:
            if upstream.status != 200:
                return web.Response(status=upstream.status)
            ctype = upstream.headers.get("Content-Type", "image/jpeg")
            ext = ".jpg"
            if "png" in ctype:
                ext = ".png"
            elif "webp" in ctype:
                ext = ".webp"
            raw = await upstream.read()
            out_path = cache_path(CACHE_COVER_DIR, tid, ext)
            out_path.write_bytes(raw)
            return web.Response(
                body=raw,
                content_type=ctype.split(";")[0],
                headers={
                    "Cache-Control": "public, max-age=86400",
                },
            )
    except Exception:
        return web.Response(status=502)


async def handle_track_qualities(request: web.Request) -> web.Response:
    tid = request.match_info["id"]
    track = store.get_track(tid)
    if not track:
        return web.json_response({"error": "曲目不存在"}, status=404)
    if track.get("source") != "bilibili":
        return web.json_response({
            "qualities": [],
            "preferredQn": 0,
            "audioQuality": "本地无损",
            "hasFlac": False,
        })
    try:
        if not track.get("cid"):
            view_res = await resolve_bilibili_view(bvid=track["bvid"])
            if view_res["items"]:
                track["cid"] = view_res["items"][0]["cid"]
                store.save()
        pref_qn = int((store.data.get("settings") or {}).get("preferredQn", 0) or 0)
        en_hires = bool((store.data.get("settings") or {}).get("enableHiRes", True))
        info = await resolve_bilibili_audio_url(track["bvid"], int(track["cid"]), target_qn=pref_qn, enable_hires=en_hires,
                                               aac_only=request.query.get("aac") == "1")
        return web.json_response({
            "qualities": info.get("qualities", []),
            "activeQn": info.get("activeQn", 80),
            "preferredQn": pref_qn,
            "enableHiRes": en_hires,
            "audioQuality": info.get("quality", ""),
            "limited": is_limited_track(track, info),
            "hasFlac": info.get("hasFlac", False),
        })
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=502)


def invalidate_media_url(url: str) -> None:
    # A browser reload should resolve a fresh CDN address after a failed transfer.
    for key, info in list(stream_url_cache.items()):
        if info["url"] == url or url in info.get("urls", []):
            del stream_url_cache[key]


async def proxy_media(request, url, headers, mime, extra_headers=None, *, failover=False, on_ready=None):
    """Resume interrupted CDN reads within the original browser response."""
    sess = await get_http()
    headers = {**headers, "Accept-Encoding": "identity"}
    if "Range" in request.headers:
        headers["Range"] = request.headers["Range"]
    response = None
    offset = 0
    end = None
    total = None
    etag = None
    for attempt in range(3):
        try:
            async with sess.get(url, headers=headers, timeout=MEDIA_TIMEOUT) as upstream:
                span = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)", upstream.headers.get("Content-Range", ""))
                if response is None:
                    if failover and (upstream.status in (401, 403, 404, 410) or upstream.status >= 500):
                        raise aiohttp.ClientError(f"CDN HTTP {upstream.status}")
                    if on_ready and upstream.status in (200, 206):
                        on_ready()
                    out = {"Accept-Ranges": "bytes", **(extra_headers or {})}
                    for key in ("Content-Length", "Content-Range", "Content-Type"):
                        if key in upstream.headers:
                            out[key] = upstream.headers[key]
                    if not out.get("Content-Type") or "octet-stream" in out["Content-Type"].lower():
                        out["Content-Type"] = mime
                    if upstream.status == 206 and span:
                        offset, end, total = int(span[1]), int(span[2]), span[3]
                    elif upstream.status == 200 and upstream.content_length is not None:
                        end = upstream.content_length - 1
                        total = str(upstream.content_length)
                    etag = upstream.headers.get("ETag")
                    if etag and not etag.startswith("W/"):
                        headers["If-Range"] = etag
                    response = web.StreamResponse(status=upstream.status, headers=out)
                    await response.prepare(request)
                elif (upstream.status != 206 or not span or
                      (int(span[1]), int(span[2]), span[3]) != (offset, end, total) or
                      (etag and upstream.headers.get("ETag", etag) != etag)):
                    # Never append a full file or bytes from a different representation.
                    break

                async for chunk in upstream.content.iter_chunked(65536):
                    try:
                        await response.write(chunk)
                    except ConnectionError:
                        return response  # Browser changed tracks or sought elsewhere.
                    offset += len(chunk)
                if end is None or offset == end + 1 or request.method == "HEAD":
                    await response.write_eof()
                    return response
        except (aiohttp.ClientError, asyncio.TimeoutError):
            if response is None:
                raise
        if end is None or offset > end or attempt == 2 or request.transport is None:
            break
        headers["Range"] = f"bytes={offset}-{end}"
        await asyncio.sleep(0.25 * (attempt + 1))

    # Headers are already on the wire. A second HTTP response would corrupt the stream.
    invalidate_media_url(url)
    response.force_close()
    if request.transport is not None:
        request.transport.close()
    return response


async def proxy_bili(request, resolve, *, cached=None, video=False, on_ready=None):
    for _ in range(2):
        info = await resolve()
        if cached and cached.exists() and info["ext"] != ".hires.m4a":
            return cached_response(cached)
        extra = {} if video else {"X-BiliWave-Cache": "MISS", "X-BiliWave-Quality": info.get("quality", "AAC")}
        urls = info.get("urls") or [info["url"]]
        for url in urls:
            def selected():
                if url != urls[0]:
                    info["urls"] = [url] + [other for other in urls if other != url]
                    info["url"] = url
                if on_ready:
                    on_ready(url, info)

            try:
                return await proxy_media(request, url, get_bili_request_headers(),
                                         info.get("mime", "video/mp4" if video else "audio/mp4"),
                                         extra, failover=True, on_ready=selected)
            except (aiohttp.ClientError, asyncio.TimeoutError):
                if request.transport is None:
                    raise
        invalidate_media_url(info["url"])
    raise aiohttp.ClientError("播放地址刷新后仍不可用")


def stream_track(tid: str) -> Optional[Dict[str, Any]]:
    preview = re.fullmatch(r"preview_(BV[a-zA-Z0-9]{10})_(\d{1,20})", tid)
    if preview:
        return dict(id=tid, source="bilibili", bvid=preview[1], cid=int(preview[2]), preview=True)
    return store.get_track(tid)


async def ensure_stream_cid(track: Dict[str, Any]) -> None:
    if track.get("cid"):
        return
    view = await resolve_bilibili_view(bvid=track["bvid"])
    if not view["items"]:
        raise ValueError("没有可播放的分 P")
    track["cid"] = view["items"][0]["cid"]
    if not track.get("preview"):
        store.save()


async def handle_video_stream(request: web.Request) -> web.StreamResponse:
    """Range-proxied muted DASH video stream for inline MV playback (never cached to disk)."""
    tid = request.match_info["id"]
    track = stream_track(tid)
    if not track or track.get("source") != "bilibili" or not track.get("bvid"):
        return web.Response(status=404, text="MV not available for this track")

    req_qn_param = request.query.get("qn")
    target_qn = int(req_qn_param) if req_qn_param is not None else int((store.data.get("settings") or {}).get("preferredQn", 0) or 0)
    try:
        await ensure_stream_cid(track)
        return await proxy_bili(request, lambda: resolve_bilibili_video_url(
            track["bvid"], int(track["cid"]), target_qn=target_qn), video=True)
    except Exception as exc:
        return web.Response(status=502, text=f"Video stream error: {exc}")


def cached_response(path: Path) -> web.FileResponse:
    resp = web.FileResponse(path)
    resp.headers["Content-Type"] = "audio/mp4" if path.suffix == ".m4a" else (mimetypes.guess_type(str(path))[0] or "audio/mp4")
    resp.headers["X-BiliWave-Cache"] = "HIT"
    return resp


def is_limited_track(track, info):
    actual = info.get("seconds", 0)
    full = float(track.get("duration") or 0)
    return info.get("limited", False) or (not track.get("isChapter") and 0 < actual < full * 0.85 and full - actual > 15)


async def handle_stream(request: web.Request) -> web.StreamResponse:
    tid = request.match_info["id"]
    track = stream_track(tid)
    if not track:
        return web.Response(status=404, text="Track not found")

    # 1. Local imported audio
    if track.get("source") == "local":
        lp = Path(track.get("local_path", ""))
        if not lp.exists():
            return web.Response(status=404, text="Local file missing")
        return web.FileResponse(lp)

    req_qn_param = request.query.get("qn")
    target_qn = int(req_qn_param) if req_qn_param is not None else int((store.data.get("settings") or {}).get("preferredQn", 0) or 0)
    hires_param = request.query.get("hires")
    en_hires = (hires_param == "1") if hires_param is not None else bool((store.data.get("settings") or {}).get("enableHiRes", True))

    # 2. Use a compatible cache immediately. Keep other tiers for offline fallback.
    generation = cache_generation
    aac_only = track.get("source") == "bilibili" and request.query.get("aac") == "1"
    use_cache = (target_qn == 0 or target_qn >= 112) and en_hires and not aac_only
    cached_audio = get_cached_audio_path(tid, track.get("cacheKey"), prefer_hires=use_cache)
    if aac_only:
        cached_audio = None
    user_vip = ((store.data.get("settings") or {}).get("user") or {}).get("vipStatus") == 1
    if cached_audio:
        hires_file = cached_audio.name.endswith(".hires.m4a")
        compatible = (hires_file or not user_vip) if use_cache else (not hires_file and target_qn not in (16, 32, 64))
        if compatible or request.query.get("offline") == "1" or track.get("source") != "bilibili":
            return cached_response(cached_audio)

    # 3. Live proxy stream with Range support + silent background cache
    def start_cache(audio_url, info):
        if track.get("preview") or store.get_track(tid) is not track:
            return
        if is_limited_track(track, info):
            limited_streams.add(tid)
            return
        limited_streams.discard(tid)
        if info.get("quality") and track.get("quality") != info["quality"]:
            track["quality"] = info["quality"]
            store.save()
        if use_cache and store.data["settings"].get("autoCache", True) and generation == cache_generation:
            key = audio_key(track)
            if key not in caching_tasks or caching_tasks[key].done():
                caching_tasks[key] = asyncio.create_task(background_cache_audio(track, audio_url, info["ext"]))

    try:
        if track.get("source") == "bilibili":
            await ensure_stream_cid(track)
            return await proxy_bili(request, lambda: resolve_bilibili_audio_url(
                track["bvid"], int(track["cid"]), target_qn=target_qn, enable_hires=en_hires, aac_only=aac_only),
                cached=cached_audio if use_cache else None, on_ready=start_cache)
        info = await resolve_via_ytdlp(track["sourceUrl"])
        audio_url = info["items"][0]["directUrl"]
        up_headers = {"User-Agent": BILI_HEADERS["User-Agent"]}
        return await proxy_media(request, audio_url, up_headers, "audio/mp4", {
            "X-BiliWave-Cache": "MISS", "X-BiliWave-Quality": track.get("quality") or "AAC",
        }, on_ready=lambda: start_cache(audio_url, {"ext": ".m4a"}))
    except Exception as exc:
        if cached_audio and cached_audio.exists():
            return cached_response(cached_audio)
        return web.Response(status=502, text=f"Stream error: {exc}")


async def handle_index(request: web.Request) -> web.FileResponse:
    return web.FileResponse(WEB_DIR / "index.html")


async def on_cleanup(app: web.Application) -> None:
    global http_session
    await cancel_cache_tasks()
    if http_session and not http_session.closed:
        await http_session.close()


@web.middleware
async def check_library(request, handler):
    address, port = request.transport.get_extra_info("sockname")[:2]
    hosts = {"localhost", "127.0.0.1", "[::1]", HOST.lower(), address}
    authority = request.headers.get("Host", "").lower()
    if authority not in {f"{host}:{port}" for host in hosts} and not (port == 80 and authority in hosts):
        raise web.HTTPForbidden()
    if request.path.startswith("/api/"):
        origin = request.headers.get("Origin")
        if origin is not None and origin.lower() != f"http://{authority}":
            raise web.HTTPForbidden()
        referer = request.headers.get("Referer")
        if origin is None and referer and not referer.lower().startswith(f"http://{authority}/"):
            raise web.HTTPForbidden()
        if request.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}:
            raise web.HTTPForbidden()
        if "id" in request.match_info and not re.fullmatch(r"[A-Za-z0-9_-]+", request.match_info["id"]):
            raise web.HTTPBadRequest()
    if store.load_error and request.path.startswith("/api/") and request.path != "/api/health":
        return web.json_response({"error": store.load_error}, status=503)
    response = await handler(request)
    if request.path in {"/", "/index.html", "/app.js", "/style.css"}:
        response.headers["Cache-Control"] = "no-cache"
    return response


def create_app() -> web.Application:
    app = web.Application(client_max_size=1024 * 1024 * 200, middlewares=[check_library])
    app.on_cleanup.append(on_cleanup)

    app.router.add_get("/", handle_index)
    app.router.add_get("/api/health", handle_health)
    app.router.add_get("/api/library", handle_get_library)
    app.router.add_get("/api/library/export", handle_library_export)
    app.router.add_post("/api/library/{action:preview|restore}", handle_library_restore)
    app.router.add_post("/api/folder/{folder:data|cache}", handle_open_folder)
    app.router.add_get("/api/auth/status", handle_auth_status)
    app.router.add_post("/api/auth/qr/create", handle_auth_qr_create)
    app.router.add_get("/api/auth/qr/poll", handle_auth_qr_poll)
    app.router.add_post("/api/auth/cookie", handle_auth_cookie)
    app.router.add_post("/api/auth/logout", handle_auth_logout)
    app.router.add_get("/api/recommend", handle_recommend)
    app.router.add_post("/api/ups", handle_ups_add)
    app.router.add_delete("/api/ups/{mid}", handle_ups_delete)
    app.router.add_get("/api/search", handle_search_music)
    app.router.add_get("/api/img_proxy", handle_img_proxy)
    app.router.add_post("/api/open_external", handle_open_external)
    app.router.add_post("/api/resolve", handle_resolve)
    app.router.add_post("/api/tracks/import", handle_import_tracks)
    app.router.add_post("/api/tracks/upload_local", handle_upload_local)
    app.router.add_patch("/api/tracks/{id}", handle_patch_track)
    app.router.add_post("/api/tracks/clean_names", handle_clean_names)
    app.router.add_get("/api/tracks/{id}/lyrics", handle_track_lyrics)
    app.router.add_get("/api/tracks/{id}/lyrics/search", handle_search_lyric_candidates)
    app.router.add_post("/api/tracks/{id}/lyrics", handle_save_track_lyrics)
    app.router.add_delete("/api/tracks/{id}/lyrics", handle_delete_track_lyrics)
    app.router.add_post("/api/tracks/{id}/lyrics/transcribe", handle_transcribe_track_lyrics)
    app.router.add_post("/api/tracks/{id}/split_chapters", handle_split_chapters)
    app.router.add_get("/api/fav/folders", handle_fav_folders)
    app.router.add_get("/api/fav/items", handle_fav_items)
    app.router.add_delete("/api/tracks/{id}", handle_delete_track)
    app.router.add_post("/api/playlists", handle_playlists_create)
    app.router.add_patch("/api/playlists/{id}", handle_playlist_patch)
    app.router.add_delete("/api/playlists/{id}", handle_playlist_delete)
    app.router.add_patch("/api/settings", handle_settings_patch)
    app.router.add_post("/api/cache/clear", handle_cache_clear)
    app.router.add_get("/api/cover/{id}", handle_cover)
    app.router.add_get("/api/tracks/{id}/qualities", handle_track_qualities)
    app.router.add_get("/api/video_stream/{id}", handle_video_stream)
    app.router.add_get("/api/stream/{id}", handle_stream)
    app.router.add_static("/", WEB_DIR, show_index=False)
    return app


if __name__ == "__main__":
    print(f"[{APP_NAME} v{APP_VERSION}] Serving on http://{HOST}:{PORT}")
    web.run_app(create_app(), host=HOST, port=PORT, print=None)
