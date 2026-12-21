"""Single-owner, disk-backed tasks. All state transitions run under the same lock."""

import json
import logging
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from uuid import uuid4

from network import ERRORS, Problem, source
from worker import classified, execute

ACTIVE = {"queued", "parsing", "downloading", "merging"}
FILES = ("cover", "video.mp4", "audio.m4a", "merged.mp4", "result.mp4")


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="milliseconds")


class Tasks:
    def __init__(self, settings, runner=execute):
        self.settings = settings
        self.runner = runner
        self.root = settings.folder
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.root / "history.sqlite3", check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
        self.lock = threading.RLock()
        self.pool = ThreadPoolExecutor(max_workers=settings.workers, thread_name_prefix="task")
        self.shutdown = threading.Event()
        self.cleaner = threading.Thread(target=self._sweep, daemon=True)
        for task in self.all():
            if task["status"] in ACTIVE:
                self._fail(task["id"], "INTERRUPTED")
        self.cleanup()
        self.cleaner.start()

    def _sweep(self):
        while not self.shutdown.wait(60):
            try:
                self.cleanup()
            except (OSError, sqlite3.Error):
                logging.warning("cleanup failed, retry in 60s")

    def close(self):
        self.shutdown.set()
        self.cleaner.join()
        self.pool.shutdown()
        self.db.close()

    def folder(self, task_id):
        if not re.fullmatch(r"[0-9a-f]{32}", task_id):
            raise Problem("NOT_FOUND", 404, "没有找到该任务。")
        path = self.root / task_id
        if path.resolve() != path:
            raise Problem("BLOCKED")
        return path

    def all(self):
        with self.lock:
            return [json.loads(body) for (body,) in self.db.execute("SELECT body FROM tasks ORDER BY rowid DESC")]

    def get(self, task_id):
        with self.lock:
            row = self.db.execute("SELECT body FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise Problem("NOT_FOUND", 404, "没有找到该任务。")
            return json.loads(row[0])

    def _save(self, task):
        with self.lock, self.db:
            self.db.execute("INSERT INTO tasks VALUES (?,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body",
                            (task["id"], json.dumps(task, ensure_ascii=False)))

    def _update(self, task_id, **kwargs):
        with self.lock:
            task = self.get(task_id)
            task.update(kwargs)
            self._save(task)

    def _remove_files(self, task_id, keep=()):
        folder = self.folder(task_id)
        for name in FILES:
            if name not in keep:
                (folder / name).unlink(missing_ok=True)
        if not keep and folder.exists():
            folder.rmdir()

    def cleanup(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            for task in self.all():
                if task["status"] in ACTIVE:
                    continue
                tid = task["id"]
                folder = self.folder(tid)
                expiry = datetime.fromisoformat(task["expiresAt"]).timestamp() if task["expiresAt"] else None
                if task["status"] == "completed":
                    path = folder / "result.mp4"
                    if not path.is_file() or path.stat().st_size != task["size"]:
                        self._update(tid, status="failed", error=ERRORS["MEDIA"], size=None, progress=None)
                        task = self.get(tid)
                if expiry and expiry <= now and task["status"] != "expired":
                    self._update(tid, status="expired", thumbnail="", progress=None,
                                 size=None, error="文件已过期，可重新解析。")
                    task = self.get(tid)
                if folder.exists():
                    keep = ("cover", "result.mp4") if task["status"] == "completed" else (
                        ("cover",) if task["status"] == "ready" else ())
                    try:
                        self._remove_files(tid, keep)
                    except OSError:
                        logging.warning("file in use, cleanup will retry")

    def _queue(self, task, download=False):
        active = sum(t["status"] in ACTIVE for t in self.all())
        if active >= 4 * self.settings.workers:
            raise Problem("BUSY", 429, "任务队列已满，请稍后再试。")
        task.update(status="queued", error="", errorCode="", progress=None, size=None)
        self._save(task)
        self.pool.submit(self._work, task["id"], download)
        return task

    def parse(self, text, licensed=False):
        platform, url = source(text)
        with self.lock:
            # Limit metadata as well as concurrent work. Only prune stale records.
            self.cleanup()
            rows = self.all()
            if len(rows) >= 300:
                stale = next((t for t in reversed(rows) if t["status"] in {"expired", "failed"}), None)
                if stale is None:
                    raise Problem("BUSY", 429, "历史任务已满，请先删除不需要的任务。")
                self.delete(stale["id"])
            task = dict(id=uuid4().hex, licensed=licensed is True, url=url, platform=platform, title="", thumbnail="", author="",
                        duration=None, formats=[], formatId="", createdAt=iso(time.time()), expiresAt=None)
            return self._queue(task)

    def start(self, task_id, action, fmt=None):
        with self.lock:
            self.cleanup()
            task = self.get(task_id)
            if action == "retry" and task["status"] in {"failed", "expired"}:
                task.update(title="", author="", duration=None, thumbnail="", formats=[], formatId="", expiresAt=None)
                return self._queue(task)
            if action == "download" and task["status"] == "ready":
                fmt = fmt or task["formatId"]
                if not any(item["id"] == fmt for item in task["formats"]):
                    raise Problem("FORMAT", 400)
                task.update(formatId=fmt)
                return self._queue(task, True)
            raise Problem("STATE", 409, "任务状态已改变，请刷新后再试。")

    def delete(self, task_id):
        with self.lock:
            task = self.get(task_id)
            if task["status"] in ACTIVE:
                raise Problem("BUSY", 409, "正在处理，结束后可以删除。")
            try:
                self._remove_files(task_id)
            except OSError:
                raise Problem("BUSY", 409, "文件正在使用，请稍后重试。") from None
            with self.db:
                self.db.execute("DELETE FROM tasks WHERE id=?", (task_id,))

    def _fail(self, task_id, code, preview=None):
        with self.lock:
            task = self.get(task_id)
            logging.warning("platform=%s error=%s", task["platform"], code)
            details = {}
            if code == "LICENSE" and preview:
                details = {name: preview.get(name) for name in ("title", "author", "duration")}
            if code in {"LICENSE", "RESTRICTED", "LOGIN"}:
                details.update(formats=[], formatId="")
                if code != "LICENSE":
                    details.update(title="", author="", duration=None)
            self._update(task_id, status="failed", progress=None, thumbnail="", expiresAt=None,
                         size=None, errorCode=code, error=ERRORS[code], **details)
            try:
                self._remove_files(task_id)
            except OSError:
                logging.warning("partial file cleanup pending")

    def _work(self, task_id, download):
        try:
            task = self.get(task_id)
            folder = self.folder(task_id)
            self._update(task_id, status="downloading" if download else "parsing")
            job = dict(id=task_id, folder=str(folder), platform=task["platform"], url=task["url"],
                       download=download, licensed=task.get("licensed", False), formatId=task["formatId"], limit=self.settings.max_bytes,
                       reserve=self.settings.reserve, ffmpeg=self.settings.ffmpeg, timeout=self.settings.timeout)
            result = self.runner(job, lambda **fields: self._update(task_id, **fields))
            with self.lock:
                if result["status"] == "completed":
                    path = folder / "result.mp4"
                    if not path.is_file() or path.stat().st_size != result["size"] or result["size"] <= 0:
                        raise Problem("MEDIA")
                self._remove_files(task_id, keep=("cover", "result.mp4"))
                self._update(task_id, expiresAt=iso(time.time() + self.settings.hours * 3600), **result)
        except Exception as exc:
            self._fail(task_id, classified(exc), exc.preview if isinstance(exc, Problem) else None)
