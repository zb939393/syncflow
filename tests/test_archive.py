"""安全归档回归测试：打包 -> 校验 -> 恢复 -> 回滚，以及各类失败路径。"""

from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from syncflow.archive import ArchiveManager, manifest_diff, scan_tree


class ArchiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="sf_archive_test_")
        self.src = os.path.join(self.root, "src")
        self.arc = os.path.join(self.root, "archives")
        self.dst = os.path.join(self.root, "restore")
        os.makedirs(os.path.join(self.src, "sub"), exist_ok=True)
        os.makedirs(self.arc, exist_ok=True)
        self._write(os.path.join(self.src, "a.txt"), "hello")
        self._write(os.path.join(self.src, "sub", "b.dat"), bytes(range(256)))
        os.mkdir(os.path.join(self.src, "empty"))
        self.logs: list = []
        self.mgr = ArchiveManager(os.path.join(self.root, "data"),
                                  lambda lv, msg: self.logs.append((lv, msg)))

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    @staticmethod
    def _write(path: str, content: str | bytes) -> None:
        mode = "wb" if isinstance(content, bytes) else "w"
        with open(path, mode) as f:
            f.write(content)

    def _wait(self, s, limit: float = 20.0):
        deadline = time.time() + limit
        while time.time() < deadline:
            cur = [x for x in self.mgr.state()["sessions"] if x["id"] == s.id][0]
            if cur["status"] in ("ok", "fail", "cancelled"):
                return cur
            time.sleep(0.05)
        self.fail(f"会话超时：{s.id}")

    def _hashes(self, root: str) -> dict:
        return {k: v.get("sha256") for k, v in scan_tree(root).items()}

    def test_01_pack_verify_restore(self) -> None:
        s = self._wait(self.mgr.start_pack(self.src, self.arc, "测试包"))
        self.assertEqual("ok", s["status"], s.get("error", ""))
        self.assertTrue(os.path.isfile(s["archive"]))
        self.assertEqual(["扫描源目录", "打包", "一致性校验", "试解压比对", "复制到目的地", "完成"],
                         [x["name"] for x in s["steps"]])
        v = self._wait(self.mgr.start_verify(s["archive"]))
        self.assertEqual("ok", v["status"], v.get("error", ""))
        r = self._wait(self.mgr.start_restore(s["archive"], self.dst))
        self.assertEqual("ok", r["status"], r.get("error", ""))
        self.assertEqual(self._hashes(self.src), self._hashes(self.dst))
        self.assertTrue(os.path.isdir(os.path.join(self.dst, "empty")))

    def test_02_restore_keeps_backup_and_rollback(self) -> None:
        s = self._wait(self.mgr.start_pack(self.src, self.arc))
        self.assertEqual("ok", s["status"], s.get("error", ""))
        os.makedirs(os.path.join(self.dst, "old"), exist_ok=True)
        self._write(os.path.join(self.dst, "old", "marker"), "original")
        r = self._wait(self.mgr.start_restore(s["archive"], self.dst))
        self.assertEqual("ok", r["status"], r.get("error", ""))
        self.assertTrue(r["backup"])
        self.assertTrue(os.path.exists(os.path.join(r["backup"], "old", "marker")))
        self._write(os.path.join(self.dst, "a.txt"), "DAMAGED")
        rb = self._wait(self.mgr.rollback(self._last_restore().id))
        self.assertEqual("ok", rb["status"], rb.get("error", ""))
        self.assertTrue(os.path.exists(os.path.join(self.dst, "old", "marker")))
        self.assertFalse(os.path.exists(os.path.join(self.dst, "a.txt")))

    def _last_restore(self):
        for s in self.mgr.sessions.values():
            if s.kind == "restore" and s.backup and s.status == "ok":
                return s
        raise AssertionError("no restorable session")

    def test_03_verify_rejects_corrupt_archive(self) -> None:
        bad = os.path.join(self.root, "bad.tar.gz")
        self._write(bad, b"not an archive" * 50)
        v = self._wait(self.mgr.start_verify(bad))
        self.assertEqual("fail", v["status"])
        self.assertTrue(v["error"])

    def test_04_detect_source_change_during_pack(self) -> None:
        # 第一次扫描后、打包前修改源文件，一致性校验应当拒绝产出
        import syncflow.archive as mod
        original = mod.scan_tree
        calls = {"n": 0}

        def tamper_once(root, cancel=None, progress=None):
            calls["n"] += 1
            result = original(root, cancel, progress)
            if calls["n"] == 1:
                self._write(os.path.join(self.src, "a.txt"), "CHANGED DURING PACK")
            return result

        try:
            mod.scan_tree = tamper_once
            s = self._wait(self.mgr.start_pack(self.src, self.arc))
            self.assertEqual("fail", s["status"])
            self.assertIn("发生变化", s.get("error", ""))
        finally:
            mod.scan_tree = original

    def test_05_manifest_diff_ignores_dir_mtime(self) -> None:
        a = {"d": {"kind": "dir", "mtime": 100.0, "mode": 0o755},
             "f": {"kind": "file", "size": 3, "mtime": 100.0,
                   "mode": 0o644, "sha256": "abc"}}
        b = {"d": {"kind": "dir", "mtime": 100.5, "mode": 0o755},
             "f": {"kind": "file", "size": 3, "mtime": 100.0,
                   "mode": 0o644, "sha256": "abc"}}
        self.assertEqual([], manifest_diff(a, b))
        b["f"]["sha256"] = "def"
        self.assertTrue(any("内容变化" in x for x in manifest_diff(a, b)))

    def test_06_cancel_pack(self) -> None:
        big = os.path.join(self.src, "big.bin")
        self._write(big, b"x" * (2 << 20))
        s = self.mgr.start_pack(self.src, self.arc)
        self.mgr.cancel(s.id)
        r = self._wait(s)
        self.assertIn(r["status"], ("cancelled", "ok"))


if __name__ == "__main__":
    unittest.main()
