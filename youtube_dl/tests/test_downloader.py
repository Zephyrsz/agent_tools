import asyncio
import pytest

from app import downloader
from app.core import Settings


class ProcessOutput:
    def __init__(self, lines, code):
        self.stdout = self.stream(lines)
        self.returncode = code

    async def stream(self, lines):
        for line in lines:
            yield (line + "\n").encode()

    async def wait(self):
        return self.returncode


def setup_download(monkeypatch, tmp_path, outputs):
    calls = []

    async def spawn(*args, **kwargs):
        calls.append(args)
        lines, code = outputs[len(calls) - 1]
        return ProcessOutput(lines, code)

    monkeypatch.setattr(downloader.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(downloader, "TASK_LOG_DIR", tmp_path / "logs", raising=False)
    monkeypatch.setattr(downloader, "HISTORY_PATH", tmp_path / "history.json", raising=False)
    monkeypatch.setattr(downloader, "APP_HOME", tmp_path, raising=False)
    task = downloader.Task("abcdef123456", "https://www.youtube.com/watch?v=0Zy8bksnKVs", "Audio", "bestaudio[ext=m4a]/bestaudio", "仅音频")
    return downloader.DownloadManager(), task, calls


def test_history_persists_and_paginates(monkeypatch, tmp_path):
    monkeypatch.setattr(downloader, "HISTORY_PATH", tmp_path / "history.json", raising=False)
    monkeypatch.setattr(downloader, "APP_HOME", tmp_path, raising=False)
    monkeypatch.setattr(downloader, "TASK_LOG_DIR", tmp_path / "logs", raising=False)

    manager = downloader.DownloadManager()
    for index in range(25):
        manager.add(
            "https://www.youtube.com/watch?v=VhnAyq6cEjQ",
            f"Video {index}",
            "22",
            "720p MP4",
        )

    page1 = manager.list_page(page=1, page_size=20)
    page2 = manager.list_page(page=2, page_size=20)
    assert page1["total"] == 25
    assert page1["total_pages"] == 2
    assert len(page1["items"]) == 20
    assert len(page2["items"]) == 5
    assert page1["items"][0]["title"] == "Video 24"
    assert page2["items"][-1]["title"] == "Video 0"
    assert (tmp_path / "history.json").is_file()

    restored = downloader.DownloadManager()
    assert restored.list_page(page=1)["total"] == 25
    interrupted = next(task for task in restored.tasks.values() if task.title == "Video 0")
    assert interrupted.status == "queued"


def test_interrupted_active_tasks_become_failed_on_reload(monkeypatch, tmp_path):
    monkeypatch.setattr(downloader, "HISTORY_PATH", tmp_path / "history.json", raising=False)
    monkeypatch.setattr(downloader, "APP_HOME", tmp_path, raising=False)
    monkeypatch.setattr(downloader, "TASK_LOG_DIR", tmp_path / "logs", raising=False)

    manager = downloader.DownloadManager()
    task = manager.add("https://www.youtube.com/watch?v=VhnAyq6cEjQ", "Live", "22", "720p MP4")
    task.status = "downloading"
    manager._persist()

    restored = downloader.DownloadManager()
    assert restored.get(task.id).status == "failed"
    assert "重启" in restored.get(task.id).error


def test_refresh_chrome_cookies_clears_cache_and_sets_source(monkeypatch, tmp_path):
    monkeypatch.setattr(downloader, "HISTORY_PATH", tmp_path / "history.json", raising=False)
    monkeypatch.setattr(downloader, "APP_HOME", tmp_path, raising=False)

    calls = []

    class ProbeProcess:
        def __init__(self):
            self.returncode = 0

        async def communicate(self):
            return b"jNQXAC9IVRw\n", b""

        def kill(self):
            return None

        async def wait(self):
            return self.returncode

    async def spawn(*args, **kwargs):
        calls.append(args)
        return ProbeProcess()

    class FakeSettings:
        cookies_browser = ""
        cookies_path = "/tmp/old.txt"

        @classmethod
        def load(cls):
            return cls()

        def save(self):
            return None

    monkeypatch.setattr(downloader.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(downloader, "Settings", FakeSettings)

    service = downloader.VideoService()
    service._cache["https://www.youtube.com/watch?v=x"] = (0, {"title": "cached"})
    settings = asyncio.run(downloader.refresh_chrome_cookies(service))
    assert settings.cookies_browser == "chrome"
    assert settings.cookies_path == ""
    assert service._cache == {}
    assert calls and calls[0][calls[0].index("--cookies-from-browser") + 1] == "chrome"


def test_aria_http_error_retries_native_and_keeps_complete_private_log(monkeypatch, tmp_path):
    output = tmp_path / "audio.m4a"
    output.write_bytes(b"audio")
    lines = [f"line {i}" for i in range(60)] + [
        "URI=https://media.googlevideo.com/videoplayback?sig=secret-token",
        "Cookie: secret-cookie",
        "Authorization: Bearer secret-auth",
        "errorCode=22 The response status is not successful. status=403",
        "ERROR: aria2c exited with code 22",
    ]
    manager, task, calls = setup_download(monkeypatch, tmp_path, [(lines, 1), ([f"FILE:{output}"], 0)])
    settings = Settings(download_dir=str(tmp_path), cookies_browser="chrome", proxy_url="http://user:secret-pass@localhost:1234")
    asyncio.run(manager._download(task, settings))
    assert task.status == "completed"
    assert len(calls) == 2
    assert calls[0][calls[0].index("--external-downloader") + 1] == "aria2c"
    assert calls[1][calls[1].index("--external-downloader") + 1] == "native"
    for args in calls:
        assert args[args.index("--cookies-from-browser") + 1] == "chrome"
        assert args[args.index("--format") + 1] == task.format_id
        assert "--restrict-filenames" not in args
        assert args[args.index("--output") + 1] == "%(title)s.%(ext)s"
    log = tmp_path / "logs" / f"{task.id}.log"
    text = log.read_text()
    assert "line 0" in text and "line 59" in text
    assert "status=403" in text and "native" in text and "completed" in text
    assert not any(secret in text for secret in ("secret-token", "secret-cookie", "secret-auth", "secret-pass"))
    assert log.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("status", [403, 429])
def test_http_cause_survives_generic_aria_error(monkeypatch, tmp_path, status):
    lines = [f"errorCode=22 status={status}", "ERROR: aria2c exited with code 22"]
    outputs = [(lines, 1), ([f"ERROR: HTTP Error {status}"], 1)]
    manager, task, calls = setup_download(monkeypatch, tmp_path, outputs)
    with pytest.raises(downloader.DownloadError, match=str(status)):
        asyncio.run(manager._download(task, Settings(download_dir=str(tmp_path))))
    assert len(calls) == (1 if status == 429 else 2)
    assert "failed" in (tmp_path / "logs" / f"{task.id}.log").read_text()


def test_other_aria_failure_is_not_retried(monkeypatch, tmp_path):
    manager, task, calls = setup_download(monkeypatch, tmp_path, [(["ERROR: aria2c exited with code 9"], 1)])
    with pytest.raises(downloader.DownloadError, match="code 9"):
        asyncio.run(manager._download(task, Settings(download_dir=str(tmp_path))))
    assert len(calls) == 1


def test_cancelled_download_is_logged_without_retry(monkeypatch, tmp_path):
    manager, task, calls = setup_download(monkeypatch, tmp_path, [])

    async def cancelled_spawn(*args, **kwargs):
        calls.append(args)
        task.status = "cancelled"
        return ProcessOutput(["ERROR: aria2c exited with code 22"], 1)

    monkeypatch.setattr(downloader.asyncio, "create_subprocess_exec", cancelled_spawn)
    asyncio.run(manager._download(task, Settings(download_dir=str(tmp_path))))
    assert task.status == "cancelled" and len(calls) == 1
    assert "cancelled" in (tmp_path / "logs" / f"{task.id}.log").read_text()


def test_task_log_remains_accessible_after_restart(monkeypatch, tmp_path):
    import httpx
    from app.main import app

    monkeypatch.setattr(downloader, "TASK_LOG_DIR", tmp_path, raising=False)
    (tmp_path / "abcdef123456.log").write_text("retained task output")
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            response = await client.get("/api/tasks/abcdef123456/log")
            assert response.status_code == 200
            assert response.text == "retained task output"
            assert (await client.get("/api/tasks/000000000000/log")).status_code == 404
            assert (await client.get("/api/tasks/not-a-task/log")).status_code == 404

    asyncio.run(check())
