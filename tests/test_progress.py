"""实时进度回调与控制器进度状态测试。"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from syncflow.controller import AppController
from syncflow.filters import default_filters
from syncflow.models import Job
from syncflow.store import Store


class ProgressTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="sf_progress_")
        self.a = os.path.join(self.root, "A")
        self.b = os.path.join(self.root, "B")
        os.makedirs(self.a)
        os.makedirs(self.b)
        self.store = Store(os.path.join(self.root, "data"))
        self.events = []

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _job(self, name="进度任务") -> Job:
        return Job(name=name, path_a=self.a, path_b=self.b, filters=default_filters())

    def _files(self, n: int) -> None:
        for i in range(n):
            with open(os.path.join(self.a, f"f{i:03d}.txt"), "w", encoding="utf-8") as f:
                f.write(str(i))

    def test_01_engine_emits_phase_events(self) -> None:
        from syncflow.engine import SyncEngine

        self._files(30)
        eng = SyncEngine(self.store)
        job = self._job()
        eng.run(job, on_progress=lambda e: self.events.append(e))

        phases = {e["phase"] for e in self.events}
        self.assertIn("scan", phases)
        self.assertIn("execute", phases)
        self.assertIn("done", phases)
        exec_events = [e for e in self.events if e["phase"] == "execute"]
        # 每执行一次动作都上报 current / done / total
        self.assertTrue(all("current" in e and "done" in e for e in exec_events))
        self.assertEqual(exec_events[-1]["total"], 30)
        self.assertEqual(exec_events[-1]["done"], 29)  # 第 30 个开始时的完成数
        self.assertTrue(any(e["phase"] == "done" and "完成" in e["detail"]
                            for e in self.events))

    def test_02_dry_run_also_reports_progress(self) -> None:
        from syncflow.engine import SyncEngine

        self._files(5)
        eng = SyncEngine(self.store)
        eng.run(self._job(), dry_run=True,
                on_progress=lambda e: self.events.append(e))
        self.assertIn("execute", {e["phase"] for e in self.events})
        self.assertFalse(os.path.exists(os.path.join(self.b, "f000.txt")))

    def test_03_controller_progress_state(self) -> None:
        ctl = AppController(self.store, lambda fn: fn())
        self._files(20)
        job = self._job()
        ctl.store.add_job(job)
        ctl.sync_job(job, async_=False)

        p = ctl.progress_of(job.id)
        self.assertEqual("done", p["phase"])
        self.assertEqual(20, p["total"])
        self.assertIn("完成", p["detail"])
        self.assertGreaterEqual(p["elapsed"], 0)

    def test_04_idle_job_has_empty_progress(self) -> None:
        ctl = AppController(self.store, lambda fn: fn())
        p = ctl.progress_of("never-ran")
        self.assertEqual("idle", p["phase"])
        self.assertEqual(0, p["total"])


if __name__ == "__main__":
    unittest.main()
