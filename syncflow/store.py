"""配置与同步状态的本地持久化（JSON 文件，无数据库依赖）。"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from .models import Job

DEFAULT_SETTINGS: Dict[str, Any] = {
    "log_level": "信息",
    "auto_apply_filters": True,
    "confirm_on_delete": False,
    "background_enabled": True,
    "check_interval": 3,
    "copy_workers": 4,          # 本地批量复制的并发线程数，1 为串行
}


class Store:
    """负责 config.json、states/*.json、logs 目录的读写。"""

    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self.config_path = self.data_dir / "config.json"
        self.states_dir = self.data_dir / "states"
        self.logs_dir = self.data_dir / "logs"
        for d in (self.data_dir, self.states_dir, self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self.jobs: List[Job] = []
        self.settings: Dict[str, Any] = dict(DEFAULT_SETTINGS)
        self.load()

    # ---------- 配置 ----------

    def load(self) -> None:
        with self._lock:
            if not self.config_path.exists():
                return
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return
            self.settings = dict(DEFAULT_SETTINGS)
            self.settings.update(raw.get("settings", {}))
            self.jobs = [Job.from_dict(j) for j in raw.get("jobs", []) if isinstance(j, dict)]

    def save(self) -> None:
        with self._lock:
            payload = {
                "version": 1,
                "settings": self.settings,
                "jobs": [j.to_dict() for j in self.jobs],
            }
            self._atomic_write(self.config_path, payload)

    @staticmethod
    def _atomic_write(path: Path, payload: Any) -> None:
        """先写临时文件再替换，避免中途异常写坏配置。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tmp_", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def add_job(self, job: Job) -> None:
        with self._lock:
            self.jobs.append(job)
            self.save()

    def update_job(self, job: Job) -> None:
        with self._lock:
            for i, existing in enumerate(self.jobs):
                if existing.id == job.id:
                    self.jobs[i] = job
                    break
            else:
                self.jobs.append(job)
            self.save()

    def remove_job(self, job_id: str, remove_state: bool = True) -> None:
        with self._lock:
            self.jobs = [j for j in self.jobs if j.id != job_id]
            self.save()
        if remove_state:
            try:
                self.state_path(job_id).unlink(missing_ok=True)
            except OSError:
                pass

    def get_job(self, job_id: str) -> Optional[Job]:
        with self._lock:
            return next((j for j in self.jobs if j.id == job_id), None)

    def export_config(self, target: str | Path) -> None:
        self.save()
        Path(target).write_text(self.config_path.read_text(encoding="utf-8"), encoding="utf-8")

    def import_config(self, source: str | Path) -> int:
        raw = json.loads(Path(source).read_text(encoding="utf-8"))
        jobs = [Job.from_dict(j) for j in raw.get("jobs", []) if isinstance(j, dict)]
        with self._lock:
            self.jobs = jobs
            if isinstance(raw.get("settings"), dict):
                self.settings.update(raw["settings"])
            self.save()
        return len(jobs)

    # ---------- 状态 ----------

    def state_path(self, job_id: str) -> Path:
        safe = "".join(c for c in job_id if c.isalnum() or c in "-_") or "default"
        return self.states_dir / f"{safe}.json"

    def load_state(self, job_id: str) -> Dict[str, Any]:
        path = self.state_path(job_id)
        if not path.exists():
            return {"version": 1, "last_sync": 0, "sides": {"a": {}, "b": {}}}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            sides = data.get("sides", {})
            return {
                "version": 1,
                "last_sync": float(data.get("last_sync", 0) or 0),
                "sides": {
                    "a": sides.get("a", {}) if isinstance(sides, dict) else {},
                    "b": sides.get("b", {}) if isinstance(sides, dict) else {},
                },
            }
        except (OSError, ValueError, json.JSONDecodeError):
            return {"version": 1, "last_sync": 0, "sides": {"a": {}, "b": {}}}

    def save_state(self, job_id: str, state: Dict[str, Any]) -> None:
        self._atomic_write(self.state_path(job_id), state)
