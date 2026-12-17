"""应用控制器：后台调度、实时监控、日志队列与同步任务编排。"""

from __future__ import annotations

import datetime as dt
import os
import queue
import threading
import time
from typing import Callable, Dict, Optional, Set, Tuple

from .engine import SyncEngine, SyncResult
from .filters import FilterSet
from .models import Job, ScheduleType
from .store import Store


class AppController:
    """把引擎、配置、定时器和界面连接起来。"""

    def __init__(self, store: Store, after: Callable[[Callable], object]):
        self.store = store
        self.after = after                       # tkinter 的 root.after(0, fn)
        self.log_queue: queue.Queue = queue.Queue()
        self.engine = SyncEngine(store, self.log)
        self._log_lock = threading.Lock()
        self._lock = threading.RLock()
        self._running: Set[str] = set()
        self._fingerprints: Dict[str, Tuple] = {}
        self._schedule_marks: Dict[str, str] = {}
        self._stop_event = threading.Event()
        self._bg_thread: Optional[threading.Thread] = None
        self.on_sync_finished: Optional[Callable[[str, SyncResult], None]] = None
        self.on_state_changed: Optional[Callable[[], None]] = None
        self._progress: Dict[str, Dict] = {}
        self._progress_lock = threading.Lock()
        self._log_file = None               # 保持打开的日志文件句柄，避免逐条开关
        self._log_file_day = ""

    # ------------------------------------------------------------------ 进度

    def progress_of(self, job_id: str) -> Dict:
        with self._progress_lock:
            p = self._progress.get(job_id)
            if not p:
                return {"phase": "idle", "detail": "", "current": "",
                        "done": 0, "total": 0, "elapsed": 0}
            out = dict(p)
            out["elapsed"] = round(time.time() - float(p.get("started", time.time())), 1)
            return out

    def _set_progress(self, job_id: str, name: str, **fields) -> None:
        with self._progress_lock:
            p = self._progress.setdefault(job_id, {
                "phase": "init", "detail": "", "current": "", "side": "",
                "kind": "", "done": 0, "total": 0,
                "started": time.time(), "name": name,
            })
            p.update(fields)
            p["name"] = name

    # ------------------------------------------------------------------ 日志

    def log(self, level: str, message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.log_queue.put((stamp, level, message))
        line = f"[{stamp}] [{level}] {message}\n"
        try:
            day = time.strftime("%Y-%m-%d")
            with self._log_lock:
                if day != self._log_file_day:
                    if self._log_file is not None:
                        self._log_file.close()
                    self.store.logs_dir.mkdir(parents=True, exist_ok=True)
                    self._log_file = (self.store.logs_dir / f"{day}.log").open(
                        "a", encoding="utf-8")
                    self._log_file_day = day
                self._log_file.write(line)
                self._log_file.flush()
        except OSError:
            pass

    # ------------------------------------------------------------------ 同步

    def sync_job(self, job: Job, dry_run: bool = False, *, async_: bool = True) -> None:
        if async_:
            t = threading.Thread(
                target=self._do_sync, args=(job, dry_run), daemon=True,
                name=f"sync-{job.id}"
            )
            t.start()
        else:
            self._do_sync(job, dry_run)

    def _do_sync(self, job: Job, dry_run: bool) -> None:
        with self._lock:
            if job.id in self._running:
                self.log("信息", f"[{job.name}] 上一次同步尚未结束，本次跳过")
                return
            self._running.add(job.id)
        self.log("信息", f"[{job.name}] 开始{'预览' if dry_run else '同步'}")
        self._set_progress(job.id, job.name, phase="init", done=0, total=0,
                           current="", side="", kind="", started=time.time(),
                           detail="准备中")

        def on_progress(event: Dict) -> None:
            self._set_progress(job.id, job.name,
                               phase=event.get("phase", ""),
                               detail=event.get("detail", ""),
                               current=event.get("current", ""),
                               side=event.get("side", ""),
                               kind=event.get("kind", ""),
                               done=int(event.get("done", 0) or 0),
                               total=int(event.get("total", 0) or 0))

        try:
            result = self.engine.run(job, dry_run=dry_run, on_progress=on_progress)
            self.log("完成" if result.failed == 0 else "错误",
                     f"[{job.name}] {result.summary()}")
            with self._progress_lock:
                done_total = int(self._progress.get(job.id, {}).get("total", 0))
            self._set_progress(job.id, job.name, phase="done",
                               detail=result.summary(),
                               done=done_total, total=done_total)
            # 只有开启实时检测的任务才需要更新指纹（作为下次变化检测的基准）；
            # 非实时任务重扫两侧目录纯属浪费。
            if not dry_run and job.realtime:
                self._fingerprints[job.id] = self._fingerprint_pair(job)
        except Exception as exc:
            result = SyncResult(job_name=job.name, failed=1)
            self.log("错误", f"[{job.name}] 同步异常：{exc}")
            self._set_progress(job.id, job.name, phase="error", detail=str(exc))
        finally:
            with self._lock:
                self._running.discard(job.id)
            if self.on_sync_finished:
                try:
                    self.after(lambda: self.on_sync_finished(job.id, result))
                except RuntimeError:
                    pass

    def sync_all(self, dry_run: bool = False) -> None:
        jobs = [j for j in self.store.jobs if j.enabled]
        if not jobs:
            self.log("信息", "没有已启用的同步任务")
            return
        self.log("信息", f"开始批量处理 {len(jobs)} 个任务")
        for job in jobs:
            self.sync_job(job, dry_run)

    def is_running(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._running

    # ------------------------------------------------------------------ 指纹

    def _fingerprint(self, root: str, job: Job) -> Tuple:
        if not root:
            return ()
        try:
            if not self.engine._fs(root).exists(root):
                return ()
        except Exception:
            return ()
        fs = FilterSet(job)
        scan = self.engine.scan(root, job)
        return tuple(sorted(
            (rel, info.size, round(info.mtime, 6), info.is_dir)
            for rel, info in scan.items()
            if fs.match(rel, info.is_dir)
        ))

    def _fingerprint_pair(self, job: Job) -> Tuple:
        return (self._fingerprint(job.path_a, job), self._fingerprint(job.path_b, job))

    # ------------------------------------------------------------------ 后台

    def start_background(self) -> None:
        if self._bg_thread and self._bg_thread.is_alive():
            return
        self._stop_event.clear()
        self._fingerprints = {
            j.id: self._fingerprint_pair(j) for j in self.store.jobs if j.realtime
        }
        self._bg_thread = threading.Thread(
            target=self._background_loop, daemon=True, name="syncflow-scheduler"
        )
        self._bg_thread.start()
        self.log("信息", "后台监控已启动")

    def stop_background(self) -> None:
        self._stop_event.set()
        self.log("信息", "后台监控已停止")

    def _background_loop(self) -> None:
        interval = max(1, int(self.store.settings.get("check_interval", 3) or 3))
        while not self._stop_event.wait(interval):
            try:
                self._background_tick()
            except Exception as exc:
                self.log("错误", f"后台监控异常：{exc}")

    def _background_tick(self) -> None:
        if not self.store.settings.get("background_enabled", True):
            return
        now = dt.datetime.now()
        for job in list(self.store.jobs):
            if not job.enabled or self.is_running(job.id):
                continue

            # 定时触发
            if self._schedule_due(job, now):
                self._schedule_marks[job.id] = now.strftime("%Y-%m-%d %H:%M")
                self.log("信息", f"[{job.name}] 定时触发")
                self.sync_job(job)

            # 实时触发
            if job.realtime:
                fp = self._fingerprint_pair(job)
                previous = self._fingerprints.get(job.id)
                self._fingerprints[job.id] = fp
                if previous is not None and fp != previous:
                    self.log("信息", f"[{job.name}] 检测到目录变化")
                    self.sync_job(job)

    def _schedule_due(self, job: Job, now: dt.datetime) -> bool:
        st = job.schedule_type
        if st == ScheduleType.DISABLED:
            return False

        if st == ScheduleType.INTERVAL:
            minutes = max(1, int(job.schedule_interval or 60))
            key = now.strftime("%Y-%m-%d %H:%M")
            last = self._schedule_marks.get(job.id, "")
            if last:
                try:
                    prev = dt.datetime.strptime(last, "%Y-%m-%d %H:%M")
                    if (now - prev).total_seconds() < minutes * 60:
                        return False
                except ValueError:
                    pass
            elif job.last_sync:
                if (now.timestamp() - job.last_sync) < minutes * 60:
                    return False
            else:
                self._schedule_marks[job.id] = key
                return False
            return True

        try:
            hh, mm = (int(x) for x in job.schedule_time.split(":")[:2])
        except (ValueError, AttributeError):
            hh, mm = 9, 0
        today = now.strftime("%Y-%m-%d")
        mark = self._schedule_marks.get(job.id, "")
        if st == ScheduleType.DAILY:
            return now.hour >= hh and (now.hour > hh or now.minute >= mm) and mark != today
        if st == ScheduleType.WEEKLY:
            # Python weekday: 0=周一 ... 6=周日，与界面一致
            if now.weekday() in job.schedule_days and \
               (now.hour > hh or (now.hour == hh and now.minute >= mm)):
                return mark != today
        return False
