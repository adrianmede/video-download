import io
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from network import IG, DY, Problem
from worker import check_disk, execute, fetch_files, finish, network_job, remaining, run_network


class MediaResponse(io.BytesIO):
    def __init__(self, body, length):
        super().__init__(body)
        self.length = length

    def getheader(self, name, default=None):
        return {"Content-Length": self.length, "Content-Type": "video/mp4"}.get(name, default)


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.folder = Path(self.temporary.name)
        self.job = dict(folder=self.temporary.name, id="a" * 32, limit=1024**2, reserve=0,
                        platform=DY, url="https://www.iesdouyin.com/share/video/12345/", timeout=15,
                        ffmpeg=shutil.which(os.environ.get("FFMPEG_BIN", "ffmpeg")), download=False)

    def tearDown(self):
        self.temporary.cleanup()

    def test_unknown_size_must_not_invent_progress_or_exceed_limit(self):
        @contextmanager
        def unknown(*_args, **_kwargs):
            yield "unused", MediaResponse(b"abcdefgh", None)
        progress = []
        with patch("worker.request", unknown), self.assertRaises(Problem) as error:
            fetch_files(["source"], IG, self.folder, 4, 0, progress.append)
        self.assertEqual(error.exception.code, "SIZE")
        self.assertEqual(progress, [])

    def test_short_reads_and_empty_files_fail(self):
        for received in (b"", b"abc"):
            @contextmanager
            def partial(*_args, **_kwargs):
                yield "unused", MediaResponse(received, "10")
            with patch("worker.request", partial), self.assertRaises(Problem) as error:
                fetch_files(["source"], IG, self.folder, 100, 0, lambda value: None)
            self.assertEqual(error.exception.code, "MEDIA")
            (self.folder / "video.mp4").unlink(missing_ok=True)

    def test_deadline_low_disk_and_process_boundary(self):
        with self.assertRaises(Problem) as err:
            remaining(time.monotonic() - 1)
        self.assertEqual(err.exception.code, "TIMEOUT")
        with self.assertRaises(Problem) as err:
            check_disk(self.folder, 1 << 60)
        self.assertEqual(err.exception.code, "SPACE")
        # Exercise the Windows spawn path without any external network access.
        job = {**self.job, "url": "https://example.invalid/unsupported"}
        with self.assertRaises(Problem) as err:
            run_network(job, time.monotonic() + 10, lambda **fields: None)
        self.assertEqual(err.exception.code, "BLOCKED")

    def test_ffmpeg_real_separate_streams_local_fixture_and_invalid_output(self):
        binary = self.job["ffmpeg"]
        if not binary:
            self.skipTest("Install FFmpeg or set FFMPEG_BIN to run media verification.")
        video = self.folder / "sample.mp4"
        audio = self.folder / "tone.m4a"
        subprocess.run([binary, "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=160x90:rate=10", "-f", "lavfi", "-i", "sine=frequency=440",
                        "-map", "0:v", "-t", "2", "-c:v", "libx264", str(video),
                        "-map", "1:a", "-t", "2", "-c:a", "aac", str(audio)],
                       check=True, timeout=20)
        data = {"https://a.douyinvod.com/v": video.read_bytes(), "https://a.douyinvod.com/a": audio.read_bytes()}
        public = {"variants": [(
            dict(url="https://a.douyinvod.com/v", width=160, height=90, filesize=video.stat().st_size),
            dict(url="https://a.douyinvod.com/a", filesize=audio.stat().st_size),
        )]}

        @contextmanager
        def offline(url, *_args, **_kwargs):
            yield url, MediaResponse(data[url], str(len(data[url])))

        def capture(job, deadline, update):
            class Pipe:
                def send(self, message):
                    if message[0] == "progress":
                        update(progress=message[1])
                    else:
                        self.result = message

            pipe = Pipe()
            network_job(job, pipe)
            return pipe.result

        updates = []
        with patch("worker.request", offline), patch("worker.douyin", return_value=public), patch("worker.run_network", capture):
            ready = execute(self.job, lambda **fields: updates.append(fields))
            self.assertEqual(ready["status"], "ready")
            self.assertEqual(ready["formats"][0]["size"], sum(map(len, data.values())))
            self.job.update(download=True, formatId=ready["formatId"])
            saved = execute(self.job, lambda **fields: updates.append(fields))
        self.assertEqual(saved["status"], "completed")
        self.assertTrue(any(0 < item.get("progress", 0) < 100 for item in updates[:-1]))
        self.assertEqual(updates[-1]["status"], "merging")
        output = self.folder / "result.mp4"
        self.assertEqual(output.stat().st_size, saved["size"])
        subprocess.run([binary, "-nostdin", "-v", "error", "-xerror", "-i", str(output),
                        "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"], check=True, timeout=15)
        output.unlink()
        (self.folder / "video.mp4").write_bytes(b"this is not a video")
        with self.assertRaises(Problem) as err:
            finish(self.job, 1, time.monotonic() + 10, lambda **fields: None)
        self.assertEqual(err.exception.code, "MEDIA")
        self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
