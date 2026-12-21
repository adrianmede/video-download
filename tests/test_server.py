import os
import secrets
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from network import Problem
from server import RateLimit, Settings, create_app, download_name, single_owner
from tasks import Tasks

VIDEO = "https://www.instagram.com/reel/Ab_cd1/"


def wait_for(tasks, task_id, status):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        task = tasks.get(task_id)
        if task["status"] == status:
            return task
        time.sleep(0.02)
    raise AssertionError(task)


class ConfigTests(unittest.TestCase):
    def test_dotenv_default_settings_and_os_precedence(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, clear=True):
            file = Path(directory) / ".env"
            password = secrets.token_hex(16)
            file.write_text("APP_PASSWORD=" + password + "\nPORT=8099\nRETENTION_HOURS=5\n", encoding="utf8")
            os.environ["FFMPEG_BIN"] = os.sys.executable
            os.environ["PORT"] = "8088"
            settings = Settings.load(file)
            self.assertEqual(settings.password, password)
            self.assertNotIn(password, repr(settings))
            self.assertEqual(settings.hours, 5)
            self.assertEqual(settings.port, 8088)
            self.assertEqual(settings.workers, 2)
            os.environ["APP_PASSWORD"] = "too-short"
            with self.assertRaises(ValueError):
                Settings.load(file)

    def test_duplicate_start_cannot_recover_another_processes_jobs(self):
        with tempfile.TemporaryDirectory() as d:
            with single_owner(Path(d)):
                with self.assertRaises(SystemExit), single_owner(Path(d)):
                    self.fail("duplicate startup should stop before recovery")
            with single_owner(Path(d)):
                self.assertTrue((Path(d) / ".owner.lock").exists())

    def test_rolling_limits(self):
        limiter = RateLimit()
        limiter.check("parse", 2, 0)
        limiter.check("parse", 2, 10)
        with self.assertRaises(Problem):
            limiter.check("parse", 2, 59)
        limiter.check("download", 1, 59)
        limiter.check("parse", 2, 60)

    def test_output_name_cannot_escape(self):
        for name in ("../../secret", "CON", "A\nB:photo?.exe", "x" * 500):
            safe = download_name(name)
            self.assertTrue(safe.startswith("video-") and safe.endswith(".mp4"))
            self.assertFalse(set('/\\:\n\r?<>*"|') & set(safe))
            self.assertLess(len(safe), 80)


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(password=secrets.token_hex(16), folder=Path(self.tmp.name).resolve(),
                                 ffmpeg="unused", workers=1)
        self.calls = []
        self.release = threading.Event()
        self.release.set()
        self.restart()

    def restart(self):
        if hasattr(self, "tasks"):
            self.tasks.close()
        self.tasks = Tasks(self.settings, self.fixture)
        self.client = create_app(self.settings, self.tasks).test_client()

    def tearDown(self):
        self.release.set()
        self.tasks.close()
        self.tmp.cleanup()

    def fixture(self, job, update):
        self.calls.append(self.tasks.get(job["id"])["status"])
        folder = Path(job["folder"])
        folder.mkdir(exist_ok=True)
        if not self.release.wait(5):
            raise Problem("TIMEOUT")
        if not job["download"]:
            return {"status": "ready", "formats": [{"id": "hi", "label": "HD", "size": 5}], "formatId": "hi"}
        update(progress=50)
        self.calls.append(self.tasks.get(job["id"])["progress"])
        update(status="merging", progress=None)
        self.calls.append(self.tasks.get(job["id"])["status"])
        (folder / "result.mp4").write_bytes(b"local")
        return {"status": "completed", "progress": 100, "size": 5}

    def login(self, **kwargs):
        reply = self.client.post("/api/login", json={"password": self.settings.password}, **kwargs)
        self.assertTrue(reply.json["ok"])
        return reply

    def test_password_logout_expiry_rate_limit_and_origin(self):
        self.assertEqual(self.client.get("/api/tasks").status_code, 401)
        self.assertEqual(self.client.get("/api/tasks/1234/file").status_code, 401)
        self.assertEqual(self.client.get("/.env").status_code, 404)
        self.assertEqual(self.client.get("/api/session", base_url="http://example.org").status_code, 403)
        self.assertEqual(self.client.post("/api/login", json={}, headers={"Origin": "https://other.test"}).status_code, 403)
        reply = self.login()
        self.assertIn("HttpOnly", reply.headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", reply.headers["Set-Cookie"])
        self.assertTrue(self.client.get("/api/session").json["authenticated"])
        self.assertEqual(self.client.post("/api/logout", json={}).status_code, 200)
        self.assertEqual(self.client.get("/api/tasks").status_code, 401)
        for _ in range(5):
            self.assertEqual(self.client.post("/api/login", json={"password": ""}).status_code, 401)
        self.assertEqual(self.client.post("/api/login", json={}).status_code, 429)

    def test_https_tunnel_cookie(self):
        reply = self.login(base_url="https://unit.trycloudflare.com")
        self.assertIn("Secure", reply.headers["Set-Cookie"])

    def test_real_endpoints_state_machine_no_concurrent_duplicate_and_delete(self):
        self.login()
        parsed = self.client.post("/api/parse", json={"text": "分享 " + VIDEO})
        self.assertEqual(parsed.status_code, 202)
        task_id = parsed.json["task"]["id"]
        wait_for(self.tasks, task_id, "ready")
        path = "/api/tasks/" + task_id
        self.assertEqual(self.client.post(path + "/download", json={"formatId": "other"}).status_code, 400)
        self.release.clear()
        self.assertEqual(self.client.post(path + "/download", json={"formatId": "hi"}).status_code, 202)
        self.assertEqual(self.client.post(path + "/download", json={}).status_code, 409)
        self.assertEqual(self.client.delete(path).status_code, 409)
        self.release.set()
        wait_for(self.tasks, task_id, "completed")
        self.assertEqual(self.calls, ["parsing", "downloading", 50, "merging"])
        self.restart()
        self.login()
        self.assertEqual(self.client.get("/api/tasks").json["tasks"][0]["status"], "completed")
        with self.client.get(path + "/file") as file:
            self.assertEqual(file.data, b"local")
            self.assertEqual(file.mimetype, "video/mp4")
        self.assertEqual(self.client.delete(path).status_code, 200)
        self.assertFalse(self.tasks.folder(task_id).exists())
        self.assertEqual(self.client.get("/api/tasks").json["tasks"], [])

    def test_explicit_license_only_accepts_a_boolean_and_is_preserved_on_retry(self):
        self.login()
        for value in ("true", False, True):
            self.tasks.runner = lambda *_: (_ for _ in ()).throw(Problem("LICENSE"))
            reply = self.client.post("/api/parse", json={"text": VIDEO, "licensed": value})
            task_id = reply.json["task"]["id"]
            task = wait_for(self.tasks, task_id, "failed")
            self.assertIs(task["licensed"], value is True)
            self.tasks.runner = self.fixture
            self.client.post("/api/tasks/" + task_id + "/retry", json={"licensed": True})
            self.assertIs(wait_for(self.tasks, task_id, "ready")["licensed"], value is True)

    def test_failure_retry_expiry_and_partial_cleanup(self):
        self.tasks.runner = lambda *_: (_ for _ in ()).throw(TimeoutError())
        task_id = self.tasks.parse(VIDEO)["id"]
        self.assertIn("超时", wait_for(self.tasks, task_id, "failed")["error"])
        self.tasks.runner = self.fixture
        self.tasks.start(task_id, "retry")
        wait_for(self.tasks, task_id, "ready")
        self.tasks.start(task_id, "download")
        wait_for(self.tasks, task_id, "completed")
        self.tasks.cleanup(time.time() + 25 * 3600)
        self.assertFalse(self.tasks.folder(task_id).exists())
        self.assertEqual(self.tasks.get(task_id)["status"], "expired")
        self.tasks.start(task_id, "retry")
        wait_for(self.tasks, task_id, "ready")

    def test_unconfirmed_task_never_exposes_media_and_rechecks_permissions(self):
        self.login()
        def pending(*args):
            raise Problem("LICENSE", preview=dict(title="公开样片", author="作者", duration=3,
                                                 url="private", thumbnail="private", formats=["private"]))
        self.tasks.runner = pending
        tid = self.tasks.parse(VIDEO)["id"]
        task = wait_for(self.tasks, tid, "failed")
        self.assertEqual((task["title"], task["author"], task["duration"]), ("公开样片", "作者", 3))
        self.assertEqual(task["errorCode"], "LICENSE")
        self.assertNotIn("private", str(task))
        route = "/api/tasks/" + tid
        self.assertEqual(self.client.post(route + "/download", json={}).status_code, 409)
        self.assertEqual(self.client.get(route + "/file").status_code, 404)
        self.tasks.runner = lambda *_: (_ for _ in ()).throw(Problem("RESTRICTED"))
        self.tasks.start(tid, "retry")
        self.assertEqual(wait_for(self.tasks, tid, "failed")["title"], "")

    def test_interruption_recovered_and_no_empty_completion(self):
        task_id = self.tasks.parse(VIDEO)["id"]
        wait_for(self.tasks, task_id, "ready")
        self.tasks._update(task_id, status="downloading")
        (self.tasks.folder(task_id) / "video.mp4").write_bytes(b"incomplete")
        self.restart()
        self.assertIn("中断", self.tasks.get(task_id)["error"])
        self.assertFalse(self.tasks.folder(task_id).exists())
        self.tasks.start(task_id, "retry")
        wait_for(self.tasks, task_id, "ready")
        self.tasks.runner = lambda *_: {"status": "completed", "size": 0}
        self.tasks.start(task_id, "download")
        self.assertIn("不完整", wait_for(self.tasks, task_id, "failed")["error"])

    def test_worker_concurrency_queue_and_parse_throttle(self):
        self.login()
        self.release.clear()
        for _ in range(4):
            self.assertEqual(self.client.post("/api/parse", json={"text": VIDEO}).status_code, 202)
        self.assertEqual(self.client.post("/api/parse", json={"text": VIDEO}).status_code, 429)
        deadline = time.monotonic() + 2
        while not self.calls and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.calls, ["parsing"])
        for _ in range(3):
            self.client.post("/api/parse", json={"text": "invalid"})
        self.assertEqual(self.client.post("/api/parse", json={"text": VIDEO}).json["error"]["code"], "RATE_LIMITED")


if __name__ == "__main__":
    unittest.main()
