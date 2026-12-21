"""Only individual public posts and their platform's own delivery hosts are reachable."""

import http.client
import ipaddress
import re
import socket
from contextlib import contextmanager
from urllib.parse import parse_qs, urljoin, urlsplit

IG = "Instagram"
DY = "抖音"
PAGES = {
    IG: {"instagram.com", "www.instagram.com", "m.instagram.com"},
    DY: {"douyin.com", "www.douyin.com", "v.douyin.com", "m.douyin.com",
         "iesdouyin.com", "www.iesdouyin.com"},
}
DELIVERY = {
    IG: ("cdninstagram.com", "fbcdn.net", "instagram.com"),
    DY: ("douyin.com", "iesdouyin.com", "douyinvod.com", "douyinpic.com",
         "douyinstatic.com", "byteimg.com", "bytecdn.cn", "aweme.snssdk.com"),
}
ERRORS = {
    "INVALID_URL": "请粘贴一条完整的 http 或 https 单视频链接。",
    "UNSUPPORTED": "暂未接入这个平台，请使用其他保存方式。",
    "BLOCKED": "链接、解析地址或跳转未通过安全检查，请核对平台分享链接与电脑网络。",
    "DNS_BLOCKED": "电脑将平台域名解析到了非公网地址，已停止连接。请检查电脑网络和 DNS 设置后重试。",
    "LOGIN": "需要登录、付费或访问许可，无法保存。请使用本人获准下载的公开作品。",
    "LICENSE": "平台未明确开放下载。仅本人发布或已获作者授权的作品可勾选授权后重新提交。",
    "RESTRICTED": "该视频受保护或未开放下载，无法保存。请向作者索取源文件。",
    "PARSE": "平台可能调整了规则或链接需登录，请核对公开分享链接后重试。",
    "NETWORK": "访问平台失败，请检查电脑网络，稍后重试。",
    "TIMEOUT": "处理超时，请稍后重试或选择较小的清晰度。",
    "SIZE": "文件超过大小上限，请选择较低清晰度。",
    "SPACE": "电脑磁盘空间不足，请删除历史文件或释放空间后重试。",
    "MEDIA": "文件不完整或无法解码，请重新解析，或选择其他清晰度。",
    "FORMAT": "这档清晰度已不可用，请重新解析后再选。",
    "FFMPEG": "未找到可用的 FFmpeg，请检查电脑上的安装和配置。",
    "INTERRUPTED": "服务重启时任务被中断，请重新解析。",
    "INTERNAL": "任务处理失败，请重试或检查电脑端日志。",
}


class Problem(Exception):
    def __init__(self, code, status=400, message=None, *, preview=None):
        self.code = code
        self.status = status
        self.message = message or ERRORS[code]
        self.preview = preview if code == "LICENSE" else None
        super().__init__(self.message)


def checked_url(url):
    if not isinstance(url, str) or len(url) > 8192 or re.search(r'[\s\\\x00-\x1f\x7f]', url):
        raise Problem("INVALID_URL")
    try:
        p = urlsplit(url)
        if p.scheme not in ("https", "http") or not p.hostname:
            raise Problem("INVALID_URL")
        if (not re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]+)?", p.netloc)
                or p.port not in (None, 443 if p.scheme == "https" else 80)
                or ".." in p.hostname or p.hostname[0] in ".-"):
            raise Problem("BLOCKED")
        return p
    except ValueError:
        raise Problem("INVALID_URL") from None


def source(text):
    """Discard tracking parameters and reject playlists, profiles and multiple links."""
    if not isinstance(text, str) or len(text) > 8192:
        raise Problem("INVALID_URL")
    # Markdown chat exports may escape the colon or repeat a link as its own label.
    text = re.sub(r'(?i)\b(https?)\\://', r'\1://', text)
    text = re.sub(r'\[(https?://[^\s\[\]()]+)\]\(\1\)', r'\1', text, flags=re.I)
    urls = re.findall(r'''https?://[^\s<>"'，。；！、（）【】《》“”]+''', text, re.I)
    if len(urls) != 1 or len(re.findall(r"https?://", text, re.I)) != 1:
        raise Problem("INVALID_URL")
    p = checked_url(urls[0].rstrip(".,;!)]}"))
    host = p.hostname
    if host in PAGES[IG]:
        if p.path.lower().startswith("/share/"):
            raise Problem("INVALID_URL", message="请打开 Instagram 分享页，复制包含 /reel/ 或 /p/ 的作品原链接。")
        match = re.fullmatch(r"/(?:[A-Za-z0-9._]+/)?(p|tv|reels?)/([\w-]{2,64})/?", p.path, re.ASCII)
        if match:
            return IG, f"https://www.instagram.com/{match[1]}/{match[2]}/"
    elif host in PAGES[DY]:
        if host == "v.douyin.com" and re.fullmatch(r"/[A-Za-z0-9_-]{3,70}/?", p.path):
            return DY, "https://v.douyin.com" + p.path
        match = re.fullmatch(r"/(?:share/)?video/(\d{5,24})/?", p.path, re.ASCII)
        video = match[1] if match else parse_qs(p.query).get("modal_id", [""])[0]
        if re.fullmatch(r"[0-9]{5,24}", video):
            return DY, f"https://www.iesdouyin.com/share/video/{video}/"
    else:
        raise Problem("UNSUPPORTED")
    raise Problem("INVALID_URL")


def destination(url, platform, media=False):
    p = checked_url(url)
    if media:
        permitted = any(p.hostname == d or p.hostname.endswith("." + d) for d in DELIVERY[platform])
    else:
        permitted = p.hostname in PAGES[platform] or (platform == IG and p.hostname == "i.instagram.com")
    if not permitted:
        raise Problem("BLOCKED")
    return p


def resolve(host, port):
    # Reject the entire answer set if it contains a non-public address. Connect to
    # this snapshot directly so TLS validates the hostname without a second lookup.
    answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    if not answers:
        raise Problem("NETWORK")
    for _, _, _, _, addr in answers:
        ip = ipaddress.ip_address(addr[0])
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback
                or ip.is_link_local or ip.is_unspecified
                or (ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo
                                         or ip in ipaddress.ip_network("64:ff9b::/96")))):
            raise Problem("DNS_BLOCKED")
    return answers


def connect(p):
    tls = p.scheme == "https"
    port = p.port or (443 if tls else 80)
    answers = resolve(p.hostname, port)

    def dial(_endpoint, timeout, source_address=None):
        last = None
        for family, kind, proto, _, addr in answers:
            sock = socket.socket(family, kind, proto)
            try:
                sock.settimeout(timeout)
                sock.connect(addr)
                return sock
            except OSError as exc:
                last = exc
                sock.close()
        raise last

    cls = http.client.HTTPSConnection if tls else http.client.HTTPConnection
    conn = cls(p.hostname, port, timeout=15)
    conn._create_connection = dial
    return conn


@contextmanager
def request(url, platform, *, media=False, headers=None, method="GET", data=None):
    """One checked, pinned connection per hop. Never forward credentials or cookies."""
    if method not in {"GET", "HEAD", "POST"} or (method == "POST" and (media or platform != IG)):
        raise Problem("BLOCKED")
    allowed = {"user-agent", "accept", "accept-language", "referer", "content-type",
               "x-ig-app-id", "x-fb-friendly-name", "x-fb-lsd", "x-requested-with"}
    hdr = {k.lower(): v for k, v in (headers or {}).items() if k.lower() in allowed}
    hdr.setdefault("user-agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36")
    hdr["accept-encoding"] = "identity"
    for _ in range(6):
        p = destination(url, platform, media)
        conn = connect(p)
        try:
            target = (p.path or "/") + (("?" + p.query) if p.query else "")
            conn.request(method, target, data, hdr)
            with conn.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader("Location")
                    if not location or method == "POST":
                        raise Problem("BLOCKED")
                    url = urljoin(url, location)
                    if p.scheme == "https" and urlsplit(url).scheme != "https":
                        raise Problem("BLOCKED")
                    continue
                if response.status in (401, 402, 403):
                    raise Problem("LOGIN")
                if response.status != 200:
                    raise Problem("NETWORK" if response.status >= 500 or response.status == 429 else "PARSE")
                if response.getheader("Content-Encoding", "identity").lower() != "identity":
                    raise Problem("NETWORK")
                yield url, response
                return
        finally:
            conn.close()
    raise Problem("BLOCKED")


def page(url, platform, **kwargs):
    with request(url, platform, **kwargs) as (final, resp):
        if re.search(r"/(?:accounts/)?(?:login|passport)(?:/|$)", urlsplit(final).path):
            raise Problem("LOGIN")
        body = resp.read(8 * 1024 * 1024 + 1)
        if len(body) > 8 * 1024 * 1024:
            raise Problem("SIZE")
        return final, dict(resp.headers), body
