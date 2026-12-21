"""One cancellable network process per job. FFmpeg receives local MP4 files only."""
import errno
import http.client
import multiprocessing
import os
import shutil
import socket
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path

from network import DY, IG, Problem, request
from providers import choices, douyin, get_cover, instagram


def check_disk(folder, reserve, needed=0):
    if shutil.disk_usage(folder).free < reserve + needed:
        raise Problem("SPACE")


def fetch_files(urls, platform, folder, limit, reserve, progress):
    referer = "https://www.instagram.com/" if platform == IG else "https://www.douyin.com/"
    with ExitStack() as stack:
        responses = []
        for url in urls:
            _, response = stack.enter_context(request(url, platform, media=True, headers={"Referer": referer}))
            media_type = response.getheader("Content-Type", "").split(";")[0].lower()
            if "html" in media_type or "json" in media_type:
                raise Problem("PARSE")
            length = response.getheader("Content-Length")
            length = int(length) if length and length.isdigit() else 0
            responses.append((response, length))
        total = sum(n for _, n in responses)
        if total > limit:
            raise Problem("SIZE")
        known_total = total if all(n for _, n in responses) else 0
        check_disk(folder, reserve, total * (2 if len(urls) > 1 else 1))
        received, last = 0, -1
        for index, (response, length) in enumerate(responses):
            path = folder / ("audio.m4a" if index else "video.mp4")
            written = 0
            with path.open("xb") as out:
                while chunk := response.read(256 * 1024):
                    if received + len(chunk) > limit:
                        raise Problem("SIZE")
                    check_disk(folder, reserve, len(chunk))
                    out.write(chunk)
                    received += len(chunk)
                    written += len(chunk)
                    if known_total:
                        current = min(99, 100 * received // known_total)
                        if current != last:
                            progress(current)
                            last = current
            if written == 0 or (length and written != length):
                raise Problem("MEDIA")


def network_job(job, pipe):
    folder = Path(job["folder"])
    platform = job["platform"]
    result = (instagram if platform == IG else douyin)(job["url"], job.get("licensed", False))
    metadata, urls = choices(platform, result)
    if not job["download"]:
        # When metadata lacks a useful size, try HEAD for the first few qualities.
        for item in metadata["formats"][:4]:
            if item["size"] is not None:
                continue
            lengths = []
            for url in urls[item["id"]]:
                try:
                    with request(url, platform, media=True, method="HEAD") as (_, resp):
                        length = resp.getheader("Content-Length", "")
                    if not length.isdigit() or int(length) <= 0:
                        break
                    lengths.append(int(length))
                except (Problem, OSError, http.client.HTTPException):
                    break
            else:
                item["size"] = sum(lengths)
        metadata["thumbnail"] = (f"/api/tasks/{job['id']}/cover"
                                 if get_cover(result.get("cover"), platform, folder / "cover") else "")
        pipe.send(("ready", metadata))
        return
    selected = urls.get(job["formatId"])
    if not selected:
        raise Problem("FORMAT")
    fetch_files(selected, platform, folder, job["limit"], job["reserve"],
                lambda value: pipe.send(("progress", value)))
    pipe.send(("downloaded", len(selected)))


def classified(exc):
    if isinstance(exc, Problem):
        return exc.code
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "TIMEOUT"
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return "SPACE"
    if isinstance(exc, (OSError, http.client.HTTPException)):
        return "NETWORK"
    if isinstance(exc, (ValueError, KeyError, TypeError, AttributeError, IndexError)):
        return "PARSE"
    return "INTERNAL"


def child(job, pipe):
    # The child needs neither local authentication credentials nor platform cookies.
    os.environ.pop("APP_PASSWORD", None)
    try:
        network_job(job, pipe)
    except Exception as exc:
        preview = exc.preview if isinstance(exc, Problem) else None
        pipe.send(("error", (classified(exc), preview)))
    finally:
        pipe.close()


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise Problem("TIMEOUT")
    return seconds


def run_network(job, deadline, update):
    # Spawn also on Unix: no globals, open SQLite connections or listener descriptors
    # from the server. A hard wall-clock deadline covers DNS and slow responses.
    ctx = multiprocessing.get_context("spawn")
    receive, send = ctx.Pipe(duplex=False)
    process = ctx.Process(target=child, args=(job, send), daemon=True)
    process.start()
    send.close()
    try:
        while receive.poll(remaining(deadline)):
            kind, data = receive.recv()
            if kind == "error":
                code, preview = data
                raise Problem(code, preview=preview)
            if kind == "progress":
                update(progress=data)
            else:
                return kind, data
        raise Problem("TIMEOUT")
    finally:
        receive.close()
        process.join(0.25)
        if process.is_alive():
            process.kill()
            process.join()
        process.close()


def ffmpeg(binary, args, deadline):
    try:
        result = subprocess.run(
            [binary, "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror",
             "-progress", "pipe:1", *args],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=remaining(deadline),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env={k: v for k, v in os.environ.items() if k != "APP_PASSWORD"},
        )
    except (FileNotFoundError, PermissionError):
        raise Problem("FFMPEG") from None
    except subprocess.TimeoutExpired:
        raise Problem("TIMEOUT") from None
    if result.returncode:
        raise Problem("MEDIA")
    return result.stdout


def local_input(path):
    # No external references or protocol fallbacks even if a response contains a playlist.
    return ["-protocol_whitelist", "file", "-f", "mov", "-enable_drefs", "0",
            "-use_absolute_path", "0", "-i", str(path)]


def finish(job, count, deadline, update):
    folder = Path(job["folder"])
    video = folder / "video.mp4"
    if count == 2:
        audio = folder / "audio.m4a"
        check_disk(folder, job["reserve"], video.stat().st_size + audio.stat().st_size)
        update(status="merging", progress=None)
        output = folder / "merged.mp4"
        ffmpeg(job["ffmpeg"], [*local_input(video), *local_input(audio), "-map", "0:v:0",
                              "-map", "1:a:0", "-c", "copy", "-movflags", "+faststart",
                              "-fs", str(job["limit"] + 1), str(output)], deadline)
    else:
        output = video
    size = output.stat().st_size
    if size > job["limit"]:
        raise Problem("SIZE")
    if size <= 0:
        raise Problem("MEDIA")
    proof = ffmpeg(job["ffmpeg"], [*local_input(output), "-map", "0:V:0", "-frames:v", "1",
                                  "-f", "null", "-"], deadline)
    if b"frame=1" not in proof.splitlines():
        raise Problem("MEDIA")
    output.replace(folder / "result.mp4")
    return size


def execute(job, update):
    folder = Path(job["folder"])
    folder.mkdir(exist_ok=True)
    deadline = time.monotonic() + job["timeout"]
    check_disk(folder, job["reserve"])
    kind, data = run_network(job, deadline, update)
    if kind == "ready":
        return {"status": "ready", **data}
    if kind != "downloaded" or data not in (1, 2):
        raise Problem("INTERNAL")
    size = finish(job, data, deadline, update)
    return {"status": "completed", "size": size, "progress": 100}
