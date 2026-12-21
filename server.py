"""Password-protected, single-user video saver. Run with python server.py."""
import hmac
import logging
import os
import re
import secrets
import shutil
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_file
from waitress import serve
from werkzeug.exceptions import HTTPException

from network import Problem
from tasks import Tasks

ROOT = Path(__file__).resolve().parent
STATIC = {"index.html", "style.css", "app.js", "manifest.webmanifest", "icon.svg"}
COOKIE = "saver_session"
SESSION_TTL = 8 * 3600


def number(key, default, low=1, high=65535):
    try:
        value = int(os.environ.get(key, str(default)))
        if low <= value <= high:
            return value
    except ValueError:
        pass
    raise ValueError(f"{key} 必须是 {low} 到 {high} 之间的整数")


@dataclass(frozen=True)
class Settings:
    password: str = field(repr=False)
    folder: Path
    ffmpeg: str
    port: int = 8790
    max_bytes: int = 500 * 1024**2
    reserve: int = 1024**3
    hours: int = 24
    timeout: int = 300
    workers: int = 2

    @classmethod
    def load(cls, env_file=ROOT / ".env"):
        load_dotenv(env_file, override=False, interpolate=False, encoding="utf-8-sig")
        password = os.environ.get("APP_PASSWORD", "")
        if len(password.strip()) < 16 or len(password) > 256:
            raise ValueError("请在 .env 里设置 16 到 256 位随机强口令 APP_PASSWORD。")
        folder = (ROOT / (os.environ.get("DATA_DIR") or "data")).resolve()
        if folder == ROOT or folder.is_relative_to(ROOT / "public"):
            raise ValueError("请将 DATA_DIR 设为单独的数据目录。")
        binary = shutil.which(os.environ.get("FFMPEG_BIN") or "ffmpeg")
        if not binary:
            raise ValueError("未找到 FFmpeg，请设置 FFMPEG_BIN 为可执行文件的完整路径。")
        return cls(password=password, folder=folder, ffmpeg=str(Path(binary).resolve()),
                   port=number("PORT", 8790, 1024), max_bytes=number("MAX_FILE_MB", 500, 1, 4096) * 1024**2,
                   reserve=number("MIN_FREE_MB", 1024, 64, 102400) * 1024**2,
                   hours=number("RETENTION_HOURS", 24, 1, 168),
                   timeout=number("TASK_TIMEOUT", 300, 5, 3600), workers=number("WORKERS", 2, 1, 8))


class RateLimit:
    """One owner and a loopback listener: limits are shared across cookies and IP headers."""
    def __init__(self):
        self.windows = {}
        self.lock = threading.Lock()

    def check(self, key, capacity, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            hits = self.windows.setdefault(key, deque())
            while hits and hits[0] <= now - 60:
                hits.popleft()
            if len(hits) >= capacity:
                raise Problem("RATE_LIMITED", 429, "操作太频繁，请等一分钟再试。")
            hits.append(now)


def download_name(title):
    # Prefix also avoids reserved Windows basenames such as CON and NUL.
    name = re.sub(r'[^\w\s\-().]', "_", title or "", flags=re.UNICODE)
    return "video-" + (re.sub(r"\s+", " ", name).strip(". ")[:64].rstrip(". ") or "saved") + ".mp4"


def create_app(settings, tasks):
    app = Flask(__name__, static_folder=None)
    app.config.update(MAX_CONTENT_LENGTH=32768)
    sessions = {}
    lock = threading.Lock()
    limiter = RateLimit()

    def authenticated():
        token = request.cookies.get(COOKIE)
        now = time.monotonic()
        with lock:
            for key in [key for key, expiry in sessions.items() if expiry <= now]:
                sessions.pop(key)
            return token in sessions

    @app.before_request
    def guard():
        host = request.host.split(":")[0].lower()
        if host not in {"127.0.0.1", "localhost"} and not (
                re.fullmatch(r"[a-z0-9-]+\.trycloudflare\.com", host) and request.is_secure):
            raise Problem("HOST", 403, "请使用本机或已配置的 HTTPS 隧道入口。")
        if request.method not in {"GET", "HEAD"}:
            origin = request.headers.get("Origin")
            if (request.headers.get("Sec-Fetch-Site", "same-origin") not in {"same-origin", "none"}
                    or (origin and origin != request.host_url.rstrip("/"))):
                raise Problem("ORIGIN", 403, "请在本工具页面操作。")
            if request.method == "POST" and request.mimetype != "application/json":
                raise Problem("JSON", 415, "请发送 JSON 请求。")
        if request.path.startswith("/api/") and request.path not in {"/api/session", "/api/login"}:
            if not authenticated():
                raise Problem("AUTH_REQUIRED", 401, "请先输入口令登录。")

    @app.after_request
    def security(response):
        response.headers.update({
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'self'; object-src 'none'; base-uri 'none'; "
                                       "frame-ancestors 'none'; form-action 'self'",
            "Cross-Origin-Resource-Policy": "same-origin",
        })
        return response

    @app.errorhandler(Problem)
    def problem(error):
        return jsonify(ok=False, error=dict(code=error.code, message=error.message)), error.status

    @app.errorhandler(HTTPException)
    def bad_request(error):
        return problem(Problem("REQUEST", error.code, "请求无效或文件不存在，请刷新后重试。"))

    @app.errorhandler(Exception)
    def unknown(error):
        logging.error("server error=%s", type(error).__name__)
        return problem(Problem("INTERNAL", 500))

    def body():
        data = request.get_json()
        if not isinstance(data, dict):
            raise Problem("JSON", 400, "请求内容有误，请刷新。")
        return data

    @app.get("/")
    @app.get("/<name>")
    def static_file(name="index.html"):
        if name not in STATIC:
            raise Problem("NOT_FOUND", 404, "文件不存在。")
        return send_file(ROOT / "public" / name, mimetype={
            "manifest.webmanifest": "application/manifest+json", "app.js": "text/javascript",
        }.get(name))

    @app.get("/api/session")
    def session():
        return jsonify(ok=True, authenticated=authenticated(), retentionHours=settings.hours,
                       maxFileBytes=settings.max_bytes)

    @app.post("/api/login")
    def login():
        limiter.check("login", 6)
        supplied = body().get("password")
        if not isinstance(supplied, str) or not hmac.compare_digest(supplied.encode(), settings.password.encode()):
            raise Problem("PASSWORD", 401, "口令不正确，请重试。")
        token = secrets.token_urlsafe(32)
        authenticated()
        with lock:
            sessions.pop(request.cookies.get(COOKIE), None)
            sessions[token] = time.monotonic() + SESSION_TTL
        response = jsonify(ok=True)
        response.set_cookie(COOKIE, token, max_age=SESSION_TTL, secure=request.is_secure,
                            httponly=True, samesite="Strict", path="/")
        return response

    @app.post("/api/logout")
    def logout():
        with lock:
            sessions.pop(request.cookies.get(COOKIE), None)
        response = jsonify(ok=True)
        response.delete_cookie(COOKIE)
        return response

    @app.get("/api/tasks")
    def history():
        return jsonify(ok=True, tasks=tasks.all())

    @app.post("/api/parse")
    def parse():
        limiter.check("parse", 8)
        data = body()
        return jsonify(ok=True, task=tasks.parse(data.get("text"), data.get("licensed") is True)), 202

    @app.post("/api/tasks/<task_id>/<action>")
    def advance(task_id, action):
        if action not in {"download", "retry"}:
            raise Problem("REQUEST", 404, "不支持的操作。")
        limiter.check("parse" if action == "retry" else "download", 8 if action == "retry" else 4)
        return jsonify(ok=True, task=tasks.start(task_id, action, body().get("formatId"))), 202

    @app.delete("/api/tasks/<task_id>")
    def delete(task_id):
        tasks.delete(task_id)
        return jsonify(ok=True)

    @app.get("/api/tasks/<task_id>/<resource>")
    def file(task_id, resource):
        with tasks.lock:
            task = tasks.get(task_id)
            if task["expiresAt"]:
                if datetime.fromisoformat(task["expiresAt"]).timestamp() <= time.time():
                    tasks.cleanup()
                    raise Problem("EXPIRED", 410, "文件已过期，请重新解析。")
            folder = tasks.folder(task_id)
            if resource == "file" and task["status"] == "completed":
                path = folder / "result.mp4"
                if path.is_file() and path.stat().st_size == task["size"] and not path.is_symlink():
                    limiter.check("save", 30)
                    return send_file(path, mimetype="video/mp4", as_attachment=True,
                                     download_name=download_name(task["title"]), conditional=True)
            if resource == "cover" and task["thumbnail"]:
                path = folder / "cover"
                if path.is_file() and not path.is_symlink():
                    with path.open("rb") as f:
                        header = f.read(4)
                    kind = "png" if header.startswith(b"\x89PNG") else "webp" if header == b"RIFF" else "jpeg"
                    return send_file(path, mimetype="image/" + kind)
            raise Problem("NOT_FOUND", 404, "文件未就绪或已删除，请刷新。")

    return app


@contextmanager
def single_owner(folder):
    """Crash-safe, OS-owned lock, acquired before interrupted-job recovery."""
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / ".owner.lock").open("a+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("数据目录已被使用或无法锁定，请检查是否已有服务运行。") from None
        yield  # Closing the handle releases the lock, including on abnormal exit.


def main():
    try:
        settings = Settings.load()
    except ValueError as error:
        raise SystemExit(str(error))
    with single_owner(settings.folder):
        tasks = Tasks(settings)
        try:
            print(f"视频保存工具 http://127.0.0.1:{settings.port}", flush=True)
            serve(create_app(settings, tasks), host="127.0.0.1", port=settings.port, threads=8,
                  max_request_body_size=32768, trusted_proxy="127.0.0.1",
                  trusted_proxy_headers={"x-forwarded-proto"})
        finally:
            tasks.close()


if __name__ == "__main__":
    main()
