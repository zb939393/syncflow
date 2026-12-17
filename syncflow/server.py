"""本地 HTTP 服务：把同步引擎包装成 JSON API，供浏览器界面调用。

只监听 127.0.0.1，不对外网开放；不依赖 Flask/Django 等第三方库。
"""

from __future__ import annotations

import json
import mimetypes
import os
import queue
import string
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .archive import ArchiveManager
from .controller import AppController
from .models import Job
from .store import Store

BASE_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = BASE_DIR / "web"


class LogBuffer:
    """把控制器的日志队列转成可按序号拉取的列表。"""

    def __init__(self, q: queue.Queue):
        self.q = q
        self.items: List[Dict[str, Any]] = []
        self.seq = 0
        self._lock = threading.Lock()
        threading.Thread(target=self._drain, daemon=True, name="syncflow-log").start()

    def _drain(self) -> None:
        while True:
            try:
                stamp, level, msg = self.q.get(timeout=0.2)
            except queue.Empty:
                continue
            with self._lock:
                self.seq += 1
                self.items.append({"seq": self.seq, "time": stamp, "level": level, "msg": msg})
                if len(self.items) > 3000:
                    self.items = self.items[-1500:]

    def since(self, seq: int) -> Dict[str, Any]:
        with self._lock:
            if seq <= 0:
                page = self.items[-300:]
            else:
                page = [i for i in self.items if i["seq"] > seq]
            return {"seq": self.seq, "items": page}


class SyncServer:
    def __init__(self, store: Store):
        self.store = store
        self.controller = AppController(store, lambda fn: fn())
        self.logs = LogBuffer(self.controller.log_queue)
        self.controller.on_sync_finished = lambda job_id, result: None
        self.archives = ArchiveManager(store.data_dir,
                                       lambda lv, msg: self.controller.log(lv, msg))
        self._httpd: ThreadingHTTPServer | None = None

    def reset_fp(self, job: Job) -> None:
        self.controller._fingerprints.pop(job.id, None)
        self.controller._schedule_marks.pop(job.id, None)

    def state(self) -> Dict[str, Any]:
        jobs = []
        for j in self.store.jobs:
            d = j.to_dict()
            d["running"] = self.controller.is_running(j.id)
            d["progress"] = self.controller.progress_of(j.id)
            jobs.append(d)
        return {
            "version": __version__,
            "jobs": jobs,
            "settings": self.store.settings,
            "bg": bool(self.controller._bg_thread and self.controller._bg_thread.is_alive()),
            "now": time.strftime("%H:%M:%S"),
        }

    def serve(self, port: int = 8765, open_browser: bool = True) -> None:
        server = self
        allow_reuse = True

        class Handler(BaseHTTPRequestHandler):
            server_version = f"SyncFlow/{__version__}"

            def log_message(self, fmt: str, *args: Any) -> None:
                pass  # 界面日志已单独记录，避免刷屏

            # ---------- 工具 ----------
            def _send(self, code: int, body: bytes, ctype: str, extra: Dict[str, str] | None = None) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def _json(self, obj: Any, code: int = 200) -> None:
                self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                           "application/json; charset=utf-8")

            def _error(self, msg: str, code: int = 400) -> None:
                self._json({"ok": False, "error": msg}, code)

            def _body(self) -> Any:
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b"{}"
                return json.loads(raw.decode("utf-8"))

            def _static(self, rel: str) -> None:
                rel = unquote(rel).lstrip("/")
                if not rel or "/" in rel or "\\" in rel:
                    rel = "index.html"
                path = WEB_DIR / rel
                if not path.is_file() or WEB_DIR not in path.resolve().parents:
                    self._error("资源不存在", 404)
                    return
                ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
                if ctype.startswith("text/") or ctype in ("application/javascript",):
                    ctype += "; charset=utf-8"
                self._send(200, path.read_bytes(), ctype)

            # ---------- 路由 ----------
            def do_GET(self) -> None:
                u = urlparse(self.path)
                q = parse_qs(u.query)
                path = u.path
                try:
                    if path == "/api/state":
                        self._json(server.state())
                    elif path == "/api/logs":
                        try:
                            seq = int(q.get("since", ["0"])[0])
                        except ValueError:
                            seq = 0
                        self._json(server.logs.since(seq))
                    elif path == "/api/dirs":
                        self._dirs(q.get("path", [""])[0])
                    elif path == "/api/archive/state":
                        self._json(server.archives.state())
                    elif path == "/api/config":
                        server.store.save()
                        raw = server.store.config_path.read_bytes()
                        self._send(200, raw, "application/json; charset=utf-8",
                                   {"Content-Disposition": 'attachment; filename="syncflow-config.json"'})
                    elif path == "/api/open":
                        p = q.get("path", [""])[0]
                        if p and not os.path.isabs(p):
                            p = str(BASE_DIR / p)
                        if p and os.path.isdir(p):
                            try:
                                if os.name == "nt":
                                    os.startfile(p)
                                elif sys.platform == "darwin":
                                    subprocess.run(["open", p], check=False)
                                else:
                                    subprocess.run(["xdg-open", p], check=False)
                            except OSError:
                                pass  # 无桌面环境时静默忽略，不影响同步功能
                            self._json({"ok": True})
                        else:
                            self._error("目录不存在")
                    else:
                        self._static(path)
                except Exception as exc:
                    self._error(str(exc), 500)

            def do_POST(self) -> None:
                u = urlparse(self.path)
                try:
                    body = self._body()
                    if u.path == "/api/jobs":
                        job = Job.from_dict(body)
                        if not job.id or server.store.get_job(job.id):
                            job.id = Job().id
                        server.store.add_job(job)
                        server.reset_fp(job)
                        server.controller.log("信息", f"已创建任务：{job.name}")
                        self._json({"ok": True, "id": job.id})
                    elif u.path == "/api/sync":
                        target = str(body.get("id", ""))
                        dry = bool(body.get("dry", False))
                        jobs = server.store.jobs if target == "all" else [
                            j for j in server.store.jobs if j.id == target
                        ]
                        if not jobs:
                            self._error("找不到任务")
                            return
                        for j in jobs:
                            server.controller.sync_job(j, dry)
                        self._json({"ok": True, "count": len(jobs)})
                    elif u.path == "/api/archive/pack":
                        source = str(body.get("source", ""))
                        dest = str(body.get("archive_dir", ""))
                        if not source or not dest:
                            self._error("请填写源目录和归档目录")
                            return
                        s = server.archives.start_pack(
                            source, dest, str(body.get("name", "")),
                            bool(body.get("check_meta", True)))
                        self._json({"ok": True, "id": s.id})
                    elif u.path == "/api/archive/restore":
                        s = server.archives.start_restore(
                            str(body.get("archive", "")),
                            str(body.get("target", "")),
                            bool(body.get("check_meta", True)))
                        self._json({"ok": True, "id": s.id})
                    elif u.path == "/api/archive/verify":
                        s = server.archives.start_verify(str(body.get("archive", "")))
                        self._json({"ok": True, "id": s.id})
                    elif u.path == "/api/archive/cancel":
                        self._json({"ok": server.archives.cancel(str(body.get("id", "")))})
                    elif u.path == "/api/archive/rollback":
                        s = server.archives.rollback(str(body.get("id", "")))
                        self._json({"ok": True, "id": s.id})
                    elif u.path == "/api/settings":
                        server.store.settings.update(body)
                        server.store.save()
                        try:
                            server.controller.engine.copy_workers = max(
                                1, min(16, int(server.store.settings.get("copy_workers", 4))))
                        except (ValueError, TypeError):
                            pass
                        current = bool(server.controller._bg_thread and server.controller._bg_thread.is_alive())
                        want = bool(body.get("background_enabled", current))
                        if want != current:
                            if want:
                                server.controller.start_background()
                            else:
                                server.controller.stop_background()
                        self._json({"ok": True})
                    elif u.path == "/api/config":
                        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                        tmp = server.store.data_dir / "imported-config.json"
                        tmp.write_bytes(raw)
                        n = server.store.import_config(tmp)
                        tmp.unlink(missing_ok=True)
                        self._json({"ok": True, "count": n})
                    else:
                        self._error("未知接口", 404)
                except Exception as exc:
                    self._error(str(exc), 500)

            def do_PUT(self) -> None:
                u = urlparse(self.path)
                try:
                    if not u.path.startswith("/api/jobs/"):
                        self._error("未知接口", 404)
                        return
                    job_id = u.path.split("/")[-1]
                    existing = server.store.get_job(job_id)
                    if not existing:
                        self._error("找不到任务", 404)
                        return
                    body = self._body()
                    body["id"] = job_id
                    body.setdefault("created_at", existing.created_at)
                    body.setdefault("last_sync", existing.last_sync)
                    body.setdefault("last_result", existing.last_result)
                    job = Job.from_dict(body)
                    server.store.update_job(job)
                    server.reset_fp(job)
                    server.controller.log("信息", f"已更新任务：{job.name}")
                    self._json({"ok": True})
                except Exception as exc:
                    self._error(str(exc), 500)

            def do_DELETE(self) -> None:
                u = urlparse(self.path)
                try:
                    if not u.path.startswith("/api/jobs/"):
                        self._error("未知接口", 404)
                        return
                    job_id = u.path.split("/")[-1]
                    server.store.remove_job(job_id)
                    server.reset_fp(Job(id=job_id))
                    self._json({"ok": True})
                except Exception as exc:
                    self._error(str(exc), 500)

            def _dirs(self, path: str) -> None:
                path = (path or "").strip()
                if not path:
                    if os.name == "nt":
                        drives = [
                            f"{c}:\\" for c in string.ascii_uppercase
                            if os.path.isdir(f"{c}:\\")
                        ]
                        self._json({"path": "", "parent": None, "dirs": drives})
                    else:
                        # macOS / Linux：从文件系统根目录开始浏览
                        path = os.sep
                path = os.path.normpath(path)
                if not os.path.isdir(path):
                    self._json({"path": path, "parent": "", "dirs": [], "error": "目录不存在"})
                    return
                try:
                    entries = sorted(
                        d for d in os.listdir(path)
                        if os.path.isdir(os.path.join(path, d)) and not d.startswith(".")
                    )
                except OSError as exc:
                    entries = []
                parent = os.path.dirname(path) if os.path.dirname(path) != path else ""
                self._json({"path": path, "parent": parent, "dirs": entries})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        url = f"http://127.0.0.1:{port}/"
        server.controller.log("信息", f"服务已启动：{url}")
        if self.store.settings.get("background_enabled", True):
            self.controller.start_background()
        print(f"SyncFlow 已启动：{url}")
        print("按 Ctrl+C 停止服务")
        if open_browser:
            threading.Timer(0.8, lambda: webbrowser.open(url)).start()
        try:
            self._httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            self.controller.stop_background()
            self._httpd.server_close()
