"""Public, single-post metadata. Signed CDN addresses never enter history or the UI."""

import html
import io
import json
import math
import re
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

from network import DY, IG, Problem, destination, page, request, source


# Public mobile share pages embed the same public post as a browser on a phone.
MOBILE = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"}


def check_rights(controls, licensed, has_download=False, *, preview=None):
    deny = ("is_private", "isPrivate", "is_friend", "is_friends_only", "private_status", "secret",
            "is_prohibited", "is_paid", "isPaid", "is_pay", "is_drm", "is_drm_video", "prevent_download",
            "is_download_disabled", "is_exclusive", "is_restricted")
    if any(c.get(key) not in (None, "", 0, "0", False) for c in controls for key in deny):
        raise Problem("RESTRICTED")
    permissions = [c[key] for c in controls for key in ("allow_download", "allowDownload", "can_download")
                   if key in c]
    if any(value not in (True, 1, "1") for value in permissions):
        raise Problem("RESTRICTED")
    if not (permissions or has_download or licensed is True):
        raise Problem("LICENSE", preview=preview)
    return bool(permissions or licensed is True)


def instagram(url, licensed=False):
    from yt_dlp import YoutubeDL
    from yt_dlp.extractor.instagram import InstagramIE
    from yt_dlp.networking.common import Response
    from yt_dlp.utils import ExtractorError

    class PublicOnly(YoutubeDL):
        # The extractor supplies metadata requests only. No external downloaders,
        # CLI config, browser profile, persisted cookies or arbitrary redirects.
        def urlopen(self, req):
            final, headers, body = page(req.url, IG, headers=req.headers, data=req.data, method=req.method)
            return Response(io.BytesIO(body), final, headers)

    class SinglePost(InstagramIE):
        def _extract_product(self, product, *args, **kwargs):
            item = product[0] if isinstance(product, list) else product
            if item.get("carousel_media"):
                raise Problem("RESTRICTED")
            user = item.get("user") or {}
            preview = {
                "title": str(item.get("title") or (item.get("caption") or {}).get("text") or "").strip()[:300],
                "author": str(user.get("username") or user.get("full_name") or "").strip()[:80],
                "duration": positive(item.get("video_duration")),
            }
            check_rights([item, user, item.get("clips_metadata") or {}], licensed, preview=preview)
            return super()._extract_product(product, *args, **kwargs)

    options = {"quiet": True, "no_warnings": True, "cachedir": False,
               "noplaylist": True, "skip_download": True, "proxy": ""}
    try:
        with PublicOnly(options, auto_init=False) as ydl:
            info = SinglePost(ydl).extract(url)
    except ExtractorError as exc:
        if isinstance(exc.cause, Problem):
            raise exc.cause
        if re.search(r"login required|private|registered users|follow this|login page", str(exc), re.I):
            raise Problem("LOGIN") from None
        raise Problem("PARSE") from None
    if (info.get("_type", "video") != "video" or info.get("has_drm")
            or info.get("availability") not in (None, "public") or info.get("is_live")):
        raise Problem("RESTRICTED")
    formats = []
    for f in info.get("formats", []):
        if (not f.get("url") or f.get("has_drm") or f.get("fragments") or f.get("manifest_url")
                or f.get("protocol") not in (None, "http", "https")
                or f.get("ext") not in (None, "mp4", "m4a")):
            continue
        try:
            destination(f["url"], IG, media=True)
        except Problem:
            continue
        formats.append(f)
    audio = max((f for f in formats if f.get("vcodec") == "none"),
                key=lambda f: f.get("abr") or f.get("tbr") or 0, default=None)
    variants = []
    for f in formats:
        if f.get("vcodec") == "none":
            continue
        separate = f.get("acodec") == "none" and audio is not None
        if f.get("acodec") == "none" and not separate and str(f.get("format_id")).startswith("dash"):
            continue
        variants.append((f, audio if separate else None))
    title = info.get("title")
    if title == "Video by " + str(info.get("channel")):
        title = None
    return {
        "title": title or info.get("description"),
        "author": info.get("channel") or info.get("uploader"),
        "duration": info.get("duration"),
        "cover": info.get("thumbnail") or next(
            (t["url"] for t in info.get("thumbnails", []) if t.get("url")), ""),
        "variants": variants,
    }


class Scripts(HTMLParser):
    """Read JSON embedded by the public share page. Never execute JavaScript."""
    def __init__(self):
        super().__init__()
        self.items = []
        self.active = False

    def handle_starttag(self, tag, attrs):
        self.active = tag == "script"

    def handle_endtag(self, tag):
        if tag == "script":
            self.active = False

    def handle_data(self, data):
        if self.active:
            self.items.append(data.strip())


def douyin_item(body, video_id):
    scripts = Scripts()
    scripts.feed(body.decode("utf-8", errors="replace"))
    for value in scripts.items:
        if value.startswith("%7B") or value.startswith("%7b"):
            value = unquote(value)
        value = re.sub(r"^(?:window\.)?(?:_ROUTER_DATA|__INITIAL_STATE__|__SSR_DATA__)\s*=\s*", "", value)
        if not value.startswith("{"):
            continue
        try:
            payload, _ = json.JSONDecoder().raw_decode(value)
        except (ValueError, RecursionError):
            continue
        pending = [payload]
        while pending:
            obj = pending.pop()
            if isinstance(obj, list):
                pending.extend(obj)
            elif isinstance(obj, dict):
                if str(obj.get("aweme_id") or obj.get("awemeId")) == video_id and isinstance(obj.get("video"), dict):
                    return obj
                pending.extend(obj.values())
    raise Problem("PARSE")


def first_address(value):
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return ""
    urls = value.get("url_list") or value.get("urlList") or []
    return next((html.unescape(u) for u in urls if isinstance(u, str) and u.startswith("https://")), "")


def douyin_public(item, licensed=False):
    status = item.get("status") or {}
    video = item["video"]
    controls = [item, status, video, item.get("video_control") or {}, item.get("videoControl") or {}]
    address = video.get("download_addr") or video.get("downloadAddr")
    duration = positive(video.get("duration"))
    preview = {
        "title": str(item.get("desc") or item.get("title") or "").strip()[:300],
        "author": str((item.get("author") or {}).get("nickname") or "").strip()[:80],
        "duration": duration / 1000 if duration else None,
    }
    use_streams = check_rights(controls, licensed, bool(first_address(address)), preview=preview)
    # Never reconstruct URLs, remove watermark flags or replace 'playwm'.
    choices = [(address, video)]
    if use_streams:
        choices.append((video.get("play_addr") or video.get("playAddr"), video))
        for rate in video.get("bit_rate") or []:
            if isinstance(rate, dict):
                choices.append((rate.get("play_addr"), rate))
    variants = []
    for addr, parent in choices:
        location = first_address(addr)
        if not location or not isinstance(addr, (str, dict)):
            continue
        fields = addr if isinstance(addr, dict) else {}
        if any(c.get("is_drm") or c.get("is_drm_video") for c in (fields, parent)):
            continue
        variants.append(({"url": location, "height": fields.get("height") or parent.get("height"),
                          "width": fields.get("width") or parent.get("width"),
                          "filesize": fields.get("data_size") or fields.get("dataSize")}, None))
    if not variants:
        raise Problem("PARSE")
    return {
        **preview,
        "cover": first_address(video.get("cover") or video.get("origin_cover")),
        "variants": variants,
    }


def douyin(url, licensed=False):
    final, _, body = page(url, DY, headers=MOBILE)
    _, canonical = source(final)
    match = re.fullmatch(r"/share/video/(\d+)/", urlsplit(canonical).path)
    if not match:
        raise Problem("PARSE")
    if urlsplit(final).hostname != "www.iesdouyin.com":
        _, _, body = page(canonical, DY, headers=MOBILE)
    return douyin_public(douyin_item(body, match[1]), licensed)


def positive(value):
    if isinstance(value, (int, float)) and 0 < value < 1e15 and math.isfinite(value):
        return value
    return None


def variant_size(stream, duration):
    size = positive(stream.get("filesize")) or positive(stream.get("filesize_approx"))
    if not size and duration and positive(stream.get("tbr")):
        size = duration * stream["tbr"] * 125
    return int(size) if size else None


def choices(platform, result):
    """Return public metadata separately from private, transient addresses."""
    duration = positive(result.get("duration"))
    options = {}
    for video, audio in result["variants"]:
        streams = [video, audio] if audio else [video]
        try:
            for stream in streams:
                destination(stream["url"], platform, media=True)
        except Problem:
            continue
        w, h = (int(positive(video.get(key)) or 0) for key in ("width", "height"))
        sizes = [variant_size(s, duration) for s in streams]
        size = sum(sizes) if all(sizes) else None
        label = f"{w} × {h}" if w and h else (f"{h}p" if h else "平台提供的画质")
        ident = f"{w}x{h}"
        # Prefer the original complete file when both versions have the same dimensions.
        if ident not in options or (audio is None and len(options[ident][2]) == 2):
            options[ident] = (w * h or h, dict(id=ident, label=label, size=size),
                              [s["url"] for s in streams])
    if not options:
        raise Problem("PARSE")
    ordered = sorted(options.values(), key=lambda row: row[0], reverse=True)
    return {
        "title": str(result.get("title") or "").strip()[:300],
        "author": str(result.get("author") or "").strip()[:80],
        "duration": duration,
        "formats": [row[1] for row in ordered],
        "formatId": ordered[0][1]["id"],
    }, {row[1]["id"]: row[2] for row in ordered}


def get_cover(url, platform, path):
    if not url:
        return False
    try:
        with request(url, platform, media=True) as (_, response):
            image = response.read(1024 * 1024 + 1)
        if len(image) <= 1024 * 1024 and (image.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n"))
                or (image.startswith(b"RIFF") and image[8:12] == b"WEBP")):
            path.write_bytes(image)
            return True
    except (Problem, OSError):
        pass  # Missing covers never fabricate metadata or prevent saving a valid video.
    return False
