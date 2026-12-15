"""SyncFlow 引擎回归测试：全部使用临时真实目录，不产生模拟数据。

运行：python -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest

from syncflow.engine import SyncEngine
from syncflow.filters import default_filters
from syncflow.models import ConflictPolicy, DeletePolicy, Job, SyncMode
from syncflow.store import Store


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="syncflow_test_")
        self.a = os.path.join(self.root, "A")
        self.b = os.path.join(self.root, "B")
        os.makedirs(self.a)
        os.makedirs(self.b)
        self.store = Store(os.path.join(self.root, "data"))
        self.engine = SyncEngine(self.store)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def job(self, name="T", **kwargs):
        opts = dict(path_a=self.a, path_b=self.b, filters=default_filters())
        opts.update(kwargs)
        return Job(name=name, **opts)

    def write(self, side, rel, content):
        base = self.a if side == "a" else self.b
        path = os.path.join(base, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path

    def read(self, side, rel):
        base = self.a if side == "a" else self.b
        with open(os.path.join(base, rel), encoding="utf-8") as f:
            return f.read()

    def exists(self, side, rel):
        return os.path.exists(os.path.join(self.a if side == "a" else self.b, rel))

    def test_01_initial_sync_respects_filters(self):
        job = self.job()
        self.write("a", "hello.txt", "v1")
        self.write("a", "sub/nest.txt", "n1")
        self.write("a", "junk.tmp", "ignored")
        result = self.engine.run(job)
        self.assertEqual(result.failed, 0)
        self.assertEqual(self.read("b", "hello.txt"), "v1")
        self.assertTrue(self.exists("b", "sub/nest.txt"))
        self.assertFalse(self.exists("b", "junk.tmp"))

    def test_02_modification_propagates(self):
        job = self.job()
        self.write("a", "f.txt", "v1")
        self.engine.run(job)
        self.write("a", "f.txt", "v2")
        self.engine.run(job)
        self.assertEqual(self.read("b", "f.txt"), "v2")

    def test_03_two_way_delete_propagates(self):
        job = self.job()
        self.write("a", "f.txt", "v")
        self.engine.run(job)
        os.remove(os.path.join(self.b, "f.txt"))
        self.engine.run(job)
        self.assertFalse(self.exists("a", "f.txt"))

    def test_04_keep_orphan_survives_repeated_runs(self):
        job = self.job(delete_policy=DeletePolicy.KEEP)
        self.write("a", "f.txt", "v")
        self.engine.run(job)
        os.remove(os.path.join(self.b, "f.txt"))
        self.engine.run(job)
        self.engine.run(job)
        self.assertTrue(self.exists("a", "f.txt"))

    def test_05_conflict_newest_wins(self):
        job = self.job(conflict_policy=ConflictPolicy.NEWEST)
        self.write("a", "c.txt", "A-new")
        self.write("b", "c.txt", "B-old")
        future = time.time() + 30
        os.utime(os.path.join(self.a, "c.txt"), (future, future))
        self.engine.run(job)
        self.assertEqual(self.read("b", "c.txt"), "A-new")

    def test_06_archive_before_delete(self):
        archive = os.path.join(self.root, "archive")
        job = self.job(delete_policy=DeletePolicy.ARCHIVE,
                       archive_enabled=True, archive_dir=archive)
        self.write("a", "doc.txt", "important")
        self.engine.run(job)
        os.remove(os.path.join(self.b, "doc.txt"))
        result = self.engine.run(job)
        self.assertGreaterEqual(result.archived, 1)
        self.assertFalse(self.exists("a", "doc.txt"))
        stamp_dirs = os.listdir(os.path.join(archive, "T"))
        self.assertTrue(any(
            os.path.exists(os.path.join(archive, "T", d, "doc.txt")) for d in stamp_dirs
        ))

    def test_07_one_way_keeps_unrelated_target_file(self):
        job = self.job(mode=SyncMode.A_TO_B)
        self.write("a", "src.txt", "s")
        self.write("b", "extra.txt", "e")
        self.engine.run(job)
        self.assertTrue(self.exists("b", "src.txt"))
        self.assertTrue(self.exists("b", "extra.txt"))
        os.remove(os.path.join(self.a, "src.txt"))
        self.engine.run(job)
        self.assertFalse(self.exists("b", "src.txt"))
        self.assertTrue(self.exists("b", "extra.txt"))

    def test_08_empty_directory_sync(self):
        job = self.job()
        os.makedirs(os.path.join(self.a, "empty"), exist_ok=True)
        self.engine.run(job)
        self.assertTrue(os.path.isdir(os.path.join(self.b, "empty")))

    def test_09_dry_run_changes_nothing(self):
        job = self.job()
        self.write("a", "x.txt", "x")
        result = self.engine.run(job, dry_run=True)
        self.assertTrue(result.dry_run)
        self.assertGreaterEqual(result.copied, 1)
        self.assertFalse(self.exists("b", "x.txt"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
