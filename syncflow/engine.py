"""同步核心引擎：扫描 -> 决策 -> 执行 -> 更新状态。

通过 fs.py 的虚拟文件系统层同时支持本地目录、FTP 和 SFTP。
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .filters import FilterSet, norm_rel
from .fs import BaseFS, FSRegistry, LocalFS, copy_file, create_fs, invalidate_dir_cache
from .models import ConflictPolicy, DeletePolicy, Job, SyncMode

LogFn = Callable[[str, str], None]
ProgressFn = Callable[[Dict[str, Any]], None]

_MTIME_EPS = 1e-6


@dataclass
class FileInfo:
    rel: str
    full: str
    size: int
    mtime: float
    is_dir: bool
    fs: Optional[BaseFS] = None
    _hash: str = ""

    def digest(self) -> str:
        if self._hash and not self.is_dir:
            return self._hash
        if self.is_dir:
            return ""
        fs = self.fs or LocalFS(self.full)
        h = hashlib.blake2b(digest_size=16)
        with fs.open_read(self.full) as stream:
            while True:
                chunk = stream.read(1 << 20)
                if not chunk:
                    break
                h.update(chunk)
        self._hash = h.hexdigest()
        return self._hash

    def meta(self) -> Dict[str, Any]:
        return {"size": self.size, "mtime": self.mtime, "is_dir": self.is_dir}

    def target_path(self, dst_fs: BaseFS, dst_root: str) -> str:
        return dst_fs.join(dst_root, self.rel)


@dataclass
class Action:
    kind: str                 # copy / mkdir / archive / delete / conflict / skip
    rel: str
    reason: str = ""
    src: str = ""
    dst: str = ""
    side: str = ""            # a / b
    is_dir: bool = False
    src_fs: Optional[BaseFS] = None
    dst_fs: Optional[BaseFS] = None
    src_root: str = ""
    dst_root: str = ""


@dataclass
class SyncResult:
    job_name: str = ""
    dry_run: bool = False
    copied: int = 0
    created_dirs: int = 0
    deleted: int = 0
    archived: int = 0
    conflicts: int = 0
    skipped: int = 0
    failed: int = 0
    bytes: int = 0
    seconds: float = 0.0
    actions: List[Action] = field(default_factory=list)

    def summary(self) -> str:
        head = "预览" if self.dry_run else "完成"
        return (
            f"{head}：复制 {self.copied}，建目录 {self.created_dirs}，"
            f"删除 {self.deleted}，归档 {self.archived}，"
            f"冲突 {self.conflicts}，跳过 {self.skipped}，失败 {self.failed}，"
            f"耗时 {self.seconds:.2f}s"
        )


def _safe_name(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip() or "unnamed"


class SyncEngine:
    def __init__(self, store: Any, log: Optional[LogFn] = None):
        self.store = store
        self.log: LogFn = log or (lambda level, msg: None)
        self._registry = FSRegistry()
        try:
            self.copy_workers = int(
                (getattr(store, "settings", {}) or {}).get("copy_workers", 4))
        except (ValueError, TypeError):
            self.copy_workers = 4

    def _fs(self, spec: str) -> BaseFS:
        return self._registry.get(spec)

    def close(self) -> None:
        self._registry.clear()

    # ------------------------------------------------------------------ 扫描

    def scan(self, root: str, job: Job, on_progress: Optional[ProgressFn] = None,
             side: str = "") -> Dict[str, FileInfo]:
        result: Dict[str, FileInfo] = {}
        if on_progress:
            on_progress({"phase": "scan", "side": side, "current": "",
                         "done": 0, "total": 0, "detail": "扫描目录中"})
        if not root:
            return result
        try:
            fs = self._fs(root)
            if not fs.exists(root):
                self.log("警告", f"目录不存在或不可访问：{root}")
                return result
        except Exception as exc:
            self.log("错误", f"无法连接目录 {root}: {exc}")
            return result

        filters = FilterSet(job)
        archive_root = ""
        if isinstance(fs, LocalFS) and job.archive_enabled and job.archive_dir:
            archive_root = os.path.abspath(job.archive_dir)

        try:
            for dirpath, dirnames, filenames in fs.walk(root):
                kept = []
                for d in dirnames:
                    full = fs.join(dirpath, d)
                    rel = norm_rel(fs.relpath(full, root))
                    if archive_root and fs.within(full, archive_root):
                        continue
                    if not filters.match(rel, True, full if isinstance(fs, LocalFS) else ""):
                        continue
                    try:
                        info = fs.info(full)
                    except Exception:
                        continue
                    kept.append(d)
                    result[rel] = FileInfo(rel, full, 0, info.mtime, True, fs)
                dirnames[:] = kept

                for name in filenames:
                    full = fs.join(dirpath, name)
                    rel = norm_rel(fs.relpath(full, root))
                    if archive_root and fs.within(full, archive_root):
                        continue
                    try:
                        info = fs.info(full)
                    except Exception as exc:
                        self.log("警告", f"无法读取 {full}: {exc}")
                        continue
                    if info.is_dir:
                        continue
                    if not filters.match(rel, False, full if isinstance(fs, LocalFS) else "") \
                            or not filters.size_ok(info.size):
                        continue
                    result[rel] = FileInfo(rel, full, info.size, info.mtime, False, fs)

                if on_progress and len(result) % 25 == 0:
                    on_progress({"phase": "scan", "side": side, "current": rel,
                                 "done": len(result), "total": 0,
                                 "detail": f"已扫描 {len(result)} 项"})
        except Exception as exc:
            self.log("错误", f"扫描目录失败 {root}: {exc}")
        if on_progress:
            on_progress({"phase": "scan", "side": side, "current": "",
                         "done": len(result), "total": len(result),
                         "detail": f"扫描完成，共 {len(result)} 项"})
        return result

    # ------------------------------------------------------------------ 比较

    @staticmethod
    def _same_content(a: FileInfo, b: FileInfo, job: Job) -> bool:
        if a.is_dir or b.is_dir:
            return a.is_dir == b.is_dir
        if a.size != b.size:
            return False
        if abs(a.mtime - b.mtime) <= _MTIME_EPS:
            return True
        if job.verify_hash:
            return a.digest() == b.digest()
        return False

    @staticmethod
    def _changed_since(f: FileInfo, prev: Optional[Dict[str, Any]], job: Job) -> bool:
        if prev is None:
            return True
        if f.is_dir:
            return False
        return (f.size != prev.get("size")
                or abs(f.mtime - float(prev.get("mtime", 0) or 0)) > _MTIME_EPS)

    @staticmethod
    def _make_state(scan: Dict[str, FileInfo]) -> Dict[str, Dict[str, Any]]:
        return {rel: info.meta() for rel, info in scan.items()}

    # ------------------------------------------------------------------ 决策

    def plan(self, job: Job, on_progress: Optional[ProgressFn] = None) -> Tuple[List[Action], Dict[str, FileInfo], Dict[str, FileInfo]]:
        emit = on_progress or (lambda e: None)
        emit({"phase": "scan", "side": "a", "current": "", "done": 0, "total": 0,
              "detail": "扫描目录 A"})
        scan_a = self.scan(job.path_a, job, on_progress, side="a")
        emit({"phase": "scan", "side": "b", "current": "", "done": 0, "total": 0,
              "detail": "扫描目录 B"})
        scan_b = self.scan(job.path_b, job, on_progress, side="b")
        state = self.store.load_state(job.id)
        pa, pb = state["sides"].get("a", {}), state["sides"].get("b", {})
        if job.mode == SyncMode.TWO_WAY:
            actions = self._plan_two_way(job, scan_a, scan_b, pa, pb)
        else:
            actions = self._plan_one_way(job, scan_a, scan_b, pa, pb)
        emit({"phase": "plan", "current": "", "done": len(actions), "total": len(actions),
              "detail": f"分析完成，计划 {len(actions)} 项操作"})
        return actions, scan_a, scan_b

    def _copy_action(self, f: FileInfo, src_root: str, dst_root: str, reason: str) -> Action:
        dst_fs = self._fs(dst_root)
        return Action(
            kind="mkdir" if f.is_dir else "copy",
            rel=f.rel, reason=reason, src=f.full,
            dst=f.target_path(dst_fs, dst_root),
            src_fs=f.fs, dst_fs=dst_fs,
            src_root=src_root, dst_root=dst_root, is_dir=f.is_dir,
        )

    def _delete_action(self, job: Job, rel: str, full: str, side: str,
                       reason: str, is_dir: bool,
                       fs: Optional[BaseFS] = None, root: str = "") -> List[Action]:
        if job.delete_policy == DeletePolicy.KEEP:
            return [Action("skip", rel, f"保留孤立文件（{reason}）", side=side)]
        fs = fs or self._fs(job.path_a if side == "a" else job.path_b)
        root = root or (job.path_a if side == "a" else job.path_b)
        if not fs.within(full, root) or fs.norm(full) == fs.norm(root):
            return [Action("skip", rel, "安全检查：路径不在任务目录内，拒绝删除", side=side)]
        if job.delete_policy == DeletePolicy.ARCHIVE and job.archive_dir:
            return [Action("archive", rel, reason, src=full, side=side, is_dir=is_dir,
                           src_fs=fs, src_root=root)]
        return [Action("delete", rel, reason, dst=full, side=side, is_dir=is_dir,
                       dst_fs=fs, dst_root=root)]

    def _resolve_conflict(self, job: Job, fa: FileInfo, fb: FileInfo) -> List[Action]:
        policy = job.conflict_policy
        if policy == ConflictPolicy.A_WINS:
            return [self._copy_action(fa, job.path_a, job.path_b, "冲突：以 A 为准")]
        if policy == ConflictPolicy.B_WINS:
            return [self._copy_action(fb, job.path_b, job.path_a, "冲突：以 B 为准")]
        if policy == ConflictPolicy.SKIP:
            return [Action("conflict", fa.rel, "双方同时修改，按策略跳过")]
        if abs(fa.mtime - fb.mtime) <= _MTIME_EPS:
            if job.verify_hash and fa.digest() != fb.digest():
                return [Action("conflict", fa.rel, "修改时间相同但内容不同，无法判定新旧")]
            return [Action("skip", fa.rel, "内容相同")]
        if fa.mtime > fb.mtime:
            return [self._copy_action(fa, job.path_a, job.path_b, "冲突：A 更新")]
        return [self._copy_action(fb, job.path_b, job.path_a, "冲突：B 更新")]

    def _plan_two_way(self, job: Job, a: Dict[str, FileInfo], b: Dict[str, FileInfo],
                      pa: Dict[str, Any], pb: Dict[str, Any]) -> List[Action]:
        actions: List[Action] = []
        for rel in sorted(set(a) | set(b) | set(pa) | set(pb)):
            fa, fb = a.get(rel), b.get(rel)
            old_a, old_b = pa.get(rel), pb.get(rel)
            in_a, in_b = fa is not None, fb is not None
            was_a, was_b = old_a is not None, old_b is not None
            is_dir = bool((fa and fa.is_dir) or (fb and fb.is_dir)
                          or (old_a and old_a.get("is_dir")) or (old_b and old_b.get("is_dir")))

            if is_dir:
                if in_a and not in_b:
                    if was_b:
                        actions.extend(self._delete_action(job, rel, fa.full, "a", "B 侧目录已删除", True, fa.fs, job.path_a))
                    elif not was_a:
                        actions.append(self._copy_action(fa, job.path_a, job.path_b, "新建目录"))
                elif in_b and not in_a:
                    if was_a:
                        actions.extend(self._delete_action(job, rel, fb.full, "b", "A 侧目录已删除", True, fb.fs, job.path_b))
                    elif not was_b:
                        actions.append(self._copy_action(fb, job.path_b, job.path_a, "新建目录"))
                continue

            if in_a and in_b:
                if self._same_content(fa, fb, job):
                    continue
                ac, bc = self._changed_since(fa, old_a, job), self._changed_since(fb, old_b, job)
                if ac and not bc:
                    actions.append(self._copy_action(fa, job.path_a, job.path_b, "A 侧修改"))
                elif bc and not ac:
                    actions.append(self._copy_action(fb, job.path_b, job.path_a, "B 侧修改"))
                else:
                    actions.extend(self._resolve_conflict(job, fa, fb))
            elif in_a and not in_b:
                if was_b:
                    actions.extend(self._delete_action(job, rel, fa.full, "a", "B 侧已删除", False, fa.fs, job.path_a))
                elif not was_a:
                    actions.append(self._copy_action(fa, job.path_a, job.path_b, "A 侧新增"))
            elif in_b and not in_a:
                if was_a:
                    actions.extend(self._delete_action(job, rel, fb.full, "b", "A 侧已删除", False, fb.fs, job.path_b))
                elif not was_b:
                    actions.append(self._copy_action(fb, job.path_b, job.path_a, "B 侧新增"))
        return actions

    def _plan_one_way(self, job: Job, a: Dict[str, FileInfo], b: Dict[str, FileInfo],
                      pa: Dict[str, Any], pb: Dict[str, Any]) -> List[Action]:
        src_side, dst_side = ("a", "b") if job.mode == SyncMode.A_TO_B else ("b", "a")
        src_root = job.path_a if src_side == "a" else job.path_b
        dst_root = job.path_b if dst_side == "b" else job.path_a
        src, dst = (a, b) if src_side == "a" else (b, a)
        old_src = pa if src_side == "a" else pb

        actions: List[Action] = []
        for rel in sorted(set(src) | set(dst) | set(old_src)):
            fs_rel, fd = src.get(rel), dst.get(rel)
            if fs_rel:
                if fd and self._same_content(fs_rel, fd, job):
                    continue
                actions.append(self._copy_action(fs_rel, src_root, dst_root, "单向同步"))
            elif fd:
                if fd.is_dir and old_src.get(rel):
                    actions.extend(self._delete_action(job, rel, fd.full, dst_side,
                                                       "源目录已删除", True, fd.fs, dst_root))
                elif old_src.get(rel):
                    actions.extend(self._delete_action(job, rel, fd.full, dst_side,
                                                       "源文件已删除", False, fd.fs, dst_root))
                else:
                    actions.append(Action("skip", rel, "目标侧独有文件，按安全策略保留", side=dst_side))
        return actions

    # ------------------------------------------------------------------ 执行

    def _archive(self, action: Action, job: Job) -> None:
        src_fs = action.src_fs or self._fs(action.src)
        rel = norm_rel(src_fs.relpath(action.src, action.src_root))
        stamp = time.strftime("%Y%m%d_%H%M%S")
        base = os.path.join(job.archive_dir, _safe_name(job.name), stamp)
        dest = os.path.join(base, rel.replace("/", os.sep))
        local = LocalFS(job.archive_dir)
        os.makedirs(base, exist_ok=True)

        if action.is_dir:
            for dirpath, _, files in src_fs.walk(action.src):
                for name in files:
                    s = src_fs.join(dirpath, name)
                    r = norm_rel(src_fs.relpath(s, action.src))
                    d = os.path.join(dest, r.replace("/", os.sep))
                    info = src_fs.info(s)
                    copy_file(src_fs, s, local, d, info.mtime)
            src_fs.remove_dir(action.src)
            if isinstance(src_fs, LocalFS):
                invalidate_dir_cache()
        else:
            info = src_fs.info(action.src)
            copy_file(src_fs, action.src, local, dest, info.mtime)
            src_fs.remove_file(action.src)

    def _do_action(self, job: Job, act: Action) -> Tuple[int, bool]:
        """执行一个动作，返回 (复制字节数, 是否跳过)。异常代表失败。

        抽成独立方法供串行与并行执行共用；不触碰 result，线程安全由调用方汇总。
        """
        if act.kind == "mkdir":
            dst_fs = act.dst_fs or self._fs(job.path_b)
            if not dst_fs.within(act.dst, act.dst_root):
                raise ValueError(f"目标路径不在任务目录内：{act.dst}")
            dst_fs.makedirs(act.dst)
            self.log("信息", f"[{job.name}] 建立目录 {act.rel}")
            return (0, False)

        if act.kind == "copy":
            dst_fs = act.dst_fs or self._fs(job.path_b)
            if not dst_fs.within(act.dst, act.dst_root):
                raise ValueError(f"目标路径不在任务目录内：{act.dst}")
            if job.archive_enabled and job.archive_dir and dst_fs.exists(act.dst):
                self._archive(
                    Action("archive", act.rel, "覆盖前归档", src=act.dst,
                           is_dir=False, src_fs=dst_fs, src_root=act.dst_root),
                    job,
                )
            src_fs = act.src_fs or self._fs(job.path_a)
            try:
                src_info = src_fs.info(act.src)
                size, mtime = src_info.size, src_info.mtime
            except Exception:
                size, mtime = 0, 0.0
            copy_file(src_fs, act.src, dst_fs, act.dst, mtime)
            self.log("信息", f"[{job.name}] 复制 {act.rel}（{act.reason}）")
            return (size, False)

        if act.kind == "archive":
            self._archive(act, job)
            self.log("信息", f"[{job.name}] 归档 {act.rel}")
            return (0, False)

        if act.kind == "delete":
            fs = act.dst_fs or self._fs(job.path_a if act.side == "a" else job.path_b)
            if not fs.within(act.dst, act.dst_root):
                raise ValueError(f"删除路径不在任务目录内：{act.dst}")
            if not fs.exists(act.dst):
                return (0, True)
            if act.is_dir:
                fs.remove_dir(act.dst)
                if isinstance(fs, LocalFS):
                    invalidate_dir_cache()
            else:
                fs.remove_file(act.dst)
            self.log("信息", f"[{job.name}] 删除 {act.rel}（{act.reason}）")
            return (0, False)

        return (0, False)

    def _can_parallel_copy(self, job: Job, act: Action) -> bool:
        """仅本地↔本地的普通文件复制可并行；远程共用连接必须串行。"""
        if act.kind != "copy" or (job.archive_enabled and job.archive_dir):
            return False
        src_fs = act.src_fs or self._fs(job.path_a)
        dst_fs = act.dst_fs or self._fs(job.path_b)
        return isinstance(src_fs, LocalFS) and isinstance(dst_fs, LocalFS)

    def execute(self, job: Job, actions: List[Action], dry_run: bool = False,
                on_progress: Optional[ProgressFn] = None) -> SyncResult:
        started = time.time()
        result = SyncResult(job_name=job.name, dry_run=dry_run, actions=actions)
        emit = on_progress or (lambda e: None)
        total = len(actions)
        done = 0

        def bump(act: Action) -> None:
            nonlocal done
            done += 1
            emit({"phase": "execute", "current": act.rel, "done": done,
                  "total": total, "kind": act.kind,
                  "detail": f"[{done}/{total}] {act.kind.upper()} {act.rel}"})

        def count_copied(act: Action, size: int) -> None:
            result.copied += 1
            result.bytes += size
            self.log("信息", f"[{job.name}] 复制 {act.rel}（{act.reason}）")

        def run_serial(act: Action) -> None:
            """串行执行非并行动作，直接汇总到 result。"""
            if act.kind == "conflict":
                result.conflicts += 1
                self.log("冲突", f"[{job.name}] {act.rel}: {act.reason}")
                return
            if act.kind == "skip":
                result.skipped += 1
                self.log("调试", f"[{job.name}] 跳过 {act.rel}: {act.reason}")
                return
            if dry_run:
                self.log("预览", f"[{job.name}] 将要 {act.kind.upper()} {act.rel}（{act.reason}）")
                if act.kind == "copy":
                    result.copied += 1
                elif act.kind == "mkdir":
                    result.created_dirs += 1
                elif act.kind == "delete":
                    result.deleted += 1
                elif act.kind == "archive":
                    result.archived += 1
                return
            try:
                size, skipped = self._do_action(job, act)
                if skipped:
                    result.skipped += 1
                elif act.kind == "copy":
                    count_copied(act, size)
                elif act.kind == "mkdir":
                    result.created_dirs += 1
                elif act.kind == "archive":
                    result.archived += 1
                elif act.kind == "delete":
                    result.deleted += 1
            except Exception as exc:
                result.failed += 1
                self.log("错误", f"[{job.name}] 处理 {act.rel} 失败：{exc}")

        workers = max(1, min(16, int(getattr(self, "copy_workers", 1))))
        i = 0
        n = len(actions)
        while i < n:
            act = actions[i]
            # 连续的可并行本地复制 -> 攒一批交给线程池
            if not dry_run and workers > 1 and self._can_parallel_copy(job, act):
                batch = []
                while (i < n and len(batch) < workers * 2
                       and self._can_parallel_copy(job, actions[i])):
                    batch.append(actions[i])
                    i += 1
                with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [(a, pool.submit(self._do_action, job, a)) for a in batch]
                    for a, fut in futures:
                        try:
                            size, _ = fut.result()
                            count_copied(a, size)
                        except Exception as exc:
                            result.failed += 1
                            self.log("错误", f"[{job.name}] 处理 {a.rel} 失败：{exc}")
                        bump(a)
                continue

            run_serial(act)
            bump(act)
            i += 1

        result.seconds = time.time() - started
        return result

    # ------------------------------------------------------------------ 主流程

    def run(self, job: Job, dry_run: bool = False,
            on_progress: Optional[ProgressFn] = None) -> SyncResult:
        emit = on_progress or (lambda e: None)
        if not job.path_a or not job.path_b:
            emit({"phase": "error", "current": "", "done": 0, "total": 0,
                  "detail": "未设置同步目录"})
            return SyncResult(job_name=job.name, failed=1, seconds=0,
                              actions=[Action("conflict", "", "未设置同步目录")])
        if job.path_a.rstrip("/\\").lower() == job.path_b.rstrip("/\\").lower():
            self.log("错误", f"[{job.name}] 两个目录相同，已跳过")
            emit({"phase": "error", "current": "", "done": 0, "total": 0,
                  "detail": "两个目录不能相同"})
            return SyncResult(job_name=job.name, failed=1, seconds=0,
                              actions=[Action("conflict", "", "两个目录不能相同")])

        actions, _, _ = self.plan(job, on_progress)
        result = self.execute(job, actions, dry_run=dry_run, on_progress=on_progress)

        if not dry_run and result.failed == 0:
            emit({"phase": "save", "current": "", "done": len(actions), "total": len(actions),
                  "detail": "记录同步状态"})
            state = {
                "version": 1,
                "last_sync": time.time(),
                "sides": {
                    "a": self._make_state(self.scan(job.path_a, job)),
                    "b": self._make_state(self.scan(job.path_b, job)),
                },
            }
            self.store.save_state(job.id, state)
            job.last_sync = time.time()
            job.last_result = result.summary()
            self.store.update_job(job)
        emit({"phase": "done", "current": "", "done": len(actions), "total": len(actions),
              "detail": result.summary()})
        return result
