"""安全归档：把目录打包成单个可验证、可恢复的压缩包。

信任链（每一步都可能失败，失败即停止，绝不产出"看起来成功"的结果）：

    扫描源目录 -> 打包 -> 再次扫描源目录（一致性）
    -> 试解压并逐文件比对（哈希/大小/时间/权限）
    -> 复制到目的地并校验压缩包哈希
    -> 需要恢复时：解压到暂存目录 -> 校验 -> 备份旧目录 -> 原子切换

设计原则：
- 源目录永远只读，不会被删除或覆盖。
- 未通过校验的包不会被当作可用恢复点。
- 恢复采用"先备份、后切换"，任何时刻都至少有一个可用副本。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import tarfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .store import Store

MANIFEST_NAME = ".syncflow-manifest.json"
CHUNK = 1 << 20
MAX_SESSIONS = 100


# --------------------------------------------------------------------- 工具

def _sha256_file(path: str | Path, cancel: Optional[threading.Event] = None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            if cancel and cancel.is_set():
                raise InterruptedError("已取消")
            block = f.read(CHUNK)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def _join_rel(base: str, name: str) -> str:
    return f"{base}/{name}" if base else name


def _mtime(st: os.stat_result) -> float:
    return round(st.st_mtime, 3)


def scan_tree(
    root: str | Path,
    cancel: Optional[threading.Event] = None,
    progress: Optional[Callable[[int], None]] = None,
) -> Dict[str, Dict[str, Any]]:
    """扫描目录，记录每个条目的类型、大小、时间、权限和内容哈希。"""
    entries: Dict[str, Dict[str, Any]] = {}
    count = 0

    def walk(current: str, rel: str) -> None:
        nonlocal count
        if cancel and cancel.is_set():
            raise InterruptedError("已取消")
        with os.scandir(current) as it:
            children = sorted(it, key=lambda e: e.name)
        for e in children:
            if cancel and cancel.is_set():
                raise InterruptedError("已取消")
            r = _join_rel(rel, e.name)
            if e.is_symlink():
                entries[r] = {
                    "kind": "link",
                    "link": os.readlink(e.path),
                    "mtime": _mtime(e.stat(follow_symlinks=False)),
                    "mode": stat.S_IMODE(e.stat(follow_symlinks=False).st_mode),
                }
            elif e.is_dir(follow_symlinks=False):
                st = e.stat(follow_symlinks=False)
                entries[r] = {"kind": "dir", "mtime": _mtime(st), "mode": stat.S_IMODE(st.st_mode)}
                walk(e.path, r)
            elif e.is_file(follow_symlinks=False):
                st = e.stat(follow_symlinks=False)
                entries[r] = {
                    "kind": "file",
                    "size": st.st_size,
                    "mtime": _mtime(st),
                    "mode": stat.S_IMODE(st.st_mode),
                    "sha256": _sha256_file(e.path, cancel),
                }
            else:
                continue
            count += 1
            if progress and count % 50 == 0:
                progress(count)

    walk(str(root), "")
    return entries


def manifest_diff(
    before: Dict[str, Dict[str, Any]],
    after: Dict[str, Dict[str, Any]],
    *,
    check_meta: bool = True,
) -> List[str]:
    """比较两个快照，返回差异描述（空列表表示完全一致）。"""
    problems: List[str] = []
    for rel in sorted(set(before) | set(after)):
        a, b = before.get(rel), after.get(rel)
        if a is None:
            problems.append(f"新增：{rel}")
            continue
        if b is None:
            problems.append(f"缺失：{rel}")
            continue
        if a.get("kind") != b.get("kind"):
            problems.append(f"类型变化：{rel}")
            continue
        if a.get("kind") == "file":
            if a.get("sha256") != b.get("sha256"):
                problems.append(f"内容变化：{rel}")
                continue
            if a.get("size") != b.get("size"):
                problems.append(f"大小变化：{rel}")
        elif a.get("kind") == "link":
            if a.get("link") != b.get("link"):
                problems.append(f"链接目标变化：{rel}")
        # 目录 mtime 不参与比对：Windows/macOS 上仅仅读取目录就会更新它，
        # 而目录内容的变化已经能由其内部文件的哈希差异反映出来。
        if check_meta and a.get("kind") == "file":
            if abs(float(a.get("mtime", 0)) - float(b.get("mtime", 0))) > 0.01:
                problems.append(f"修改时间变化：{rel}")
            if a.get("mode") != b.get("mode"):
                problems.append(f"权限变化：{rel}")
    return problems


def _tar_filter(info: tarfile.TarInfo) -> tarfile.TarInfo:
    """统一归属信息，保留用户需要的时间与权限。"""
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    return info


def pack_tree(
    source: str | Path,
    target: str | Path,
    entries: Dict[str, Dict[str, Any]],
    cancel: Optional[threading.Event] = None,
) -> str:
    """把目录写入 tar.gz；manifest 作为包内第一个成员，保证包自包含。"""
    tmp = str(target) + ".tmp"
    Path(tmp).parent.mkdir(parents=True, exist_ok=True)
    manifest = {
        "version": 1,
        "created": time.time(),
        "entries": entries,
    }
    raw = json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode("utf-8")

    with tarfile.open(tmp, "w:gz", format=tarfile.PAX_FORMAT) as tf:
        info = tarfile.TarInfo(MANIFEST_NAME)
        info.size = len(raw)
        info.mtime = time.time()
        info.mode = 0o644
        tf.addfile(info, io.BytesIO(raw))
        done = 0
        for rel in sorted(entries):
            if cancel and cancel.is_set():
                raise InterruptedError("已取消")
            tf.add(str(Path(source) / rel.replace("/", os.sep)), arcname=rel,
                   recursive=False, filter=_tar_filter)
            done += 1
    return tmp


def extract_and_verify(
    archive: str | Path,
    target: str | Path,
    cancel: Optional[threading.Event] = None,
    *,
    check_meta: bool = True,
) -> Dict[str, Any]:
    """解压到 target 并与包内 manifest 逐项比对，返回校验结果。

    target 必须是一个尚不存在的目录；校验失败时调用方负责清理。
    """
    target = Path(target)
    if target.exists():
        raise ValueError("校验目标目录已存在，拒绝覆盖")
    target.mkdir(parents=True)

    with tarfile.open(str(archive), "r:gz") as tf:
        members = tf.getmembers()
        if not members or members[0].name not in (MANIFEST_NAME, "./" + MANIFEST_NAME):
            raise ValueError("压缩包缺少校验清单，不是 SyncFlow 归档包")
        manifest = json.loads(tf.extractfile(members[0]).read().decode("utf-8"))
        entries: Dict[str, Dict[str, Any]] = manifest.get("entries", {})
        # 安全检查：拒绝绝对路径与目录逃逸
        for m in members[1:]:
            name = m.name.lstrip("./")
            if name.startswith("/") or ".." in Path(name).parts or os.path.isabs(m.name):
                raise ValueError(f"压缩包包含不安全路径：{m.name}")
        if cancel and cancel.is_set():
            raise InterruptedError("已取消")
        kwargs = {"filter": "tar"} if hasattr(tarfile, "data_filter") else {}
        tf.extractall(str(target), members=members[1:], **kwargs)

    actual = scan_tree(target, cancel)
    problems = manifest_diff(entries, actual, check_meta=check_meta)
    return {"ok": not problems, "problems": problems[:50], "count": len(actual),
            "entries": entries, "created": manifest.get("created", 0)}


def _copy_verified(
    src: str | Path,
    dst: str | Path,
    cancel: Optional[threading.Event] = None,
) -> str:
    """带哈希校验的流式复制：先写临时文件，校验通过后原子改名。"""
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part")
    expected = _sha256_file(src, cancel)
    h = hashlib.sha256()
    with open(src, "rb") as fsrc, open(tmp, "wb") as fdst:
        while True:
            if cancel and cancel.is_set():
                raise InterruptedError("已取消")
            block = fsrc.read(CHUNK)
            if not block:
                break
            h.update(block)
            fdst.write(block)
        fdst.flush()
        os.fsync(fdst.fileno())
    if h.hexdigest() != expected:
        tmp.unlink(missing_ok=True)
        raise ValueError("复制后哈希不一致，已丢弃损坏文件")
    os.replace(tmp, dst)
    return expected


def _remove(path: str | Path) -> None:
    p = Path(path)
    if p.is_dir() or p.is_symlink():
        shutil.rmtree(p, ignore_errors=True)
    else:
        p.unlink(missing_ok=True)


# --------------------------------------------------------------------- 会话

@dataclass
class ArchiveSession:
    id: str
    kind: str                         # pack / restore / verify
    status: str = "pending"           # pending/running/ok/fail/cancelled
    source: str = ""
    archive_dir: str = ""
    target: str = ""
    archive: str = ""
    sha256: str = ""
    backup: str = ""
    created: float = field(default_factory=time.time)
    finished: float = 0.0
    error: str = ""
    steps: List[Dict[str, Any]] = field(default_factory=list)

    def step(self, name: str, detail: str = "", status: str = "running") -> None:
        # 同名步骤的"开始/完成"更新同一条，避免进度列表出现重复项
        if self.steps and self.steps[-1]["name"] == name and self.steps[-1]["status"] == "running":
            self.steps[-1].update({"detail": detail, "status": status,
                                   "at": time.strftime("%H:%M:%S")})
        else:
            self.steps.append({"name": name, "detail": detail,
                               "status": status, "at": time.strftime("%H:%M:%S")})
        self.steps = self.steps[-60:]

    def to_dict(self) -> Dict[str, Any]:
        d = dict(self.__dict__)
        d["created_str"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.created))
        d["finished_str"] = (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.finished))
                             if self.finished else "")
        return d


class ArchiveManager:
    """归档会话管理：后台执行、进度持久化、取消与回滚。"""

    def __init__(self, data_dir: str | Path, log: Callable[[str, str], None]):
        self.root = Path(data_dir) / "archive"
        self.root.mkdir(parents=True, exist_ok=True)
        self.log = log
        self.history_path = self.root / "sessions.json"
        self._lock = threading.RLock()
        self._events: Dict[str, threading.Event] = {}
        self.sessions: Dict[str, ArchiveSession] = {}
        self._load()

    # -- 持久化
    def _load(self) -> None:
        try:
            data = json.loads(self.history_path.read_text(encoding="utf-8"))
            for item in data.get("sessions", []):
                s = ArchiveSession(**{k: v for k, v in item.items()
                                      if k in ArchiveSession.__dataclass_fields__ and k != "created_str" and k != "finished_str"})
                self.sessions[s.id] = s
        except Exception:
            pass

    def _save(self) -> None:
        Store._atomic_write(self.history_path,
                            {"sessions": [s.to_dict() for s in self.sessions.values()]})

    def state(self) -> Dict[str, Any]:
        with self._lock:
            items = sorted(self.sessions.values(), key=lambda s: s.created, reverse=True)
            return {"sessions": [s.to_dict() for s in items[:MAX_SESSIONS]]}

    def _emit(self, s: ArchiveSession, level: str, msg: str) -> None:
        self.log(level, f"[归档 {s.kind}] {msg}")

    # -- 启动
    def start_pack(self, source: str, archive_dir: str, name: str = "",
                   check_meta: bool = True) -> ArchiveSession:
        return self._start(ArchiveSession(
            id=uuid.uuid4().hex[:12], kind="pack",
            source=os.path.abspath(source), archive_dir=os.path.abspath(archive_dir),
            target=name or Path(source).name,
        ), lambda s, ev: self._pack(s, ev, check_meta))

    def start_restore(self, archive: str, target: str,
                      check_meta: bool = True) -> ArchiveSession:
        return self._start(ArchiveSession(
            id=uuid.uuid4().hex[:12], kind="restore",
            archive=os.path.abspath(archive), target=os.path.abspath(target),
        ), lambda s, ev: self._restore(s, ev, check_meta))

    def start_verify(self, archive: str) -> ArchiveSession:
        return self._start(ArchiveSession(
            id=uuid.uuid4().hex[:12], kind="verify", archive=os.path.abspath(archive),
        ), lambda s, ev: self._verify(s, ev))

    def _start(self, s: ArchiveSession, fn: Callable) -> ArchiveSession:
        with self._lock:
            self.sessions[s.id] = s
            self._events[s.id] = threading.Event()
            self._save()
        threading.Thread(target=self._execute, args=(s, fn), daemon=True,
                         name=f"archive-{s.id}").start()
        return s

    def _execute(self, s: ArchiveSession, fn: Callable) -> None:
        ev = self._events.get(s.id)
        try:
            with self._lock:
                s.status = "running"
                self._save()
            fn(s, ev)
            with self._lock:
                s.status = "cancelled" if (ev and ev.is_set()) else "ok"
                s.finished = time.time()
                s.step("完成", "全部步骤通过" if s.status == "ok" else "已取消",
                       "ok" if s.status == "ok" else "fail")
                self._save()
            self._emit(s, "信息", f"完成：{s.id}")
        except InterruptedError:
            with self._lock:
                s.status = "cancelled"
                s.error = "用户取消"
                s.finished = time.time()
                self._save()
            self._emit(s, "警告", f"已取消：{s.id}")
        except Exception as exc:
            with self._lock:
                s.status = "fail"
                s.error = str(exc)
                s.finished = time.time()
                s.step("失败", str(exc), "fail")
                self._save()
            self._emit(s, "错误", f"失败：{exc}")

    def cancel(self, sid: str) -> bool:
        ev = self._events.get(sid)
        if not ev:
            return False
        ev.set()
        return True

    # -- 打包
    def _pack(self, s: ArchiveSession, ev: threading.Event, check_meta: bool) -> None:
        source = Path(s.source)
        if not source.is_dir():
            raise ValueError(f"源目录不存在：{source}")
        archive_dir = Path(s.archive_dir)
        archive_dir.mkdir(parents=True, exist_ok=True)

        s.step("扫描源目录")
        self._emit(s, "信息", f"扫描源目录：{source}")
        before = scan_tree(source, ev)
        s.step("扫描源目录", f"{len(before)} 个条目", "ok")
        if ev.is_set():
            raise InterruptedError()

        stamp = time.strftime("%Y%m%d-%H%M%S")
        safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in s.target) or "archive"
        final = archive_dir / f"{safe_name}-{stamp}-{s.id}.tar.gz"
        s.archive = str(final)

        s.step("打包")
        self._emit(s, "信息", "开始打包")
        tmp = pack_tree(source, final, before, ev)
        s.step("打包", "写入完成", "ok")

        s.step("一致性校验")
        after = scan_tree(source, ev)
        problems = manifest_diff(before, after, check_meta=check_meta)
        if problems:
            _remove(tmp)
            raise ValueError("源目录在打包期间发生变化："
                             + "；".join(problems[:5]) + "。请停止写入后重试。")
        s.step("一致性校验", "源目录未变化", "ok")

        s.step("试解压比对")
        verify_dir = self.root / f"verify-{s.id}"
        try:
            result = extract_and_verify(tmp, verify_dir, ev, check_meta=check_meta)
            if not result["ok"]:
                raise ValueError("试解压比对失败：" + "；".join(result["problems"][:5]))
        finally:
            _remove(verify_dir)
        s.step("试解压比对", f"{result['count']} 个条目逐项一致", "ok")

        s.step("复制到目的地")
        s.sha256 = _copy_verified(tmp, final, ev)
        _remove(tmp)
        s.step("复制到目的地", f"SHA-256 {s.sha256[:16]}…", "ok")
        self._emit(s, "信息", f"归档已就绪：{final}")

    # -- 恢复
    def _restore(self, s: ArchiveSession, ev: threading.Event, check_meta: bool) -> None:
        archive = Path(s.archive)
        if not archive.is_file():
            raise ValueError(f"归档文件不存在：{archive}")
        target = Path(s.target)
        parent = target.parent
        parent.mkdir(parents=True, exist_ok=True)

        s.step("校验归档")
        staging = parent / f".syncflow-restore-{s.id}"
        _remove(staging)
        result = extract_and_verify(archive, staging, ev, check_meta=check_meta)
        if not result["ok"]:
            _remove(staging)
            raise ValueError("归档校验失败：" + "；".join(result["problems"][:5]))
        s.step("校验归档", f"{result['count']} 个条目逐项一致", "ok")

        backup = ""
        moved_old = False
        try:
            if target.exists():
                stamp = time.strftime("%Y%m%d-%H%M%S")
                backup = str(parent / f"{target.name}.bak-{stamp}-{s.id}")
                s.step("备份现有目录")
                os.replace(target, backup)
                s.backup = backup
                moved_old = True
                s.step("备份现有目录", backup, "ok")

            s.step("切换到恢复目录")
            os.replace(staging, target)
            s.step("切换到恢复目录", "完成", "ok")
        except Exception:
            _remove(staging)
            if moved_old and backup:
                os.replace(backup, target)   # 失败时把原目录换回来
                s.backup = ""
            raise
        self._emit(s, "信息", f"已恢复到：{target}")

    # -- 校验既有归档
    def _verify(self, s: ArchiveSession, ev: threading.Event) -> None:
        archive = Path(s.archive)
        if not archive.is_file():
            raise ValueError(f"归档文件不存在：{archive}")
        s.step("读取归档摘要")
        s.sha256 = _sha256_file(archive, ev)
        s.step("读取归档摘要", f"SHA-256 {s.sha256[:16]}…", "ok")
        s.step("试解压比对")
        verify_dir = self.root / f"verify-{s.id}"
        try:
            result = extract_and_verify(archive, verify_dir, ev)
            if not result["ok"]:
                raise ValueError("校验失败：" + "；".join(result["problems"][:5]))
        finally:
            _remove(verify_dir)
        s.step("试解压比对", f"{result['count']} 个条目逐项一致", "ok")

    def rollback(self, sid: str) -> ArchiveSession:
        """把某次恢复前的备份目录换回原位。"""
        with self._lock:
            old = self.sessions.get(sid)
            if not old or not old.backup or not Path(old.backup).is_dir():
                raise ValueError("该会话没有可用的回滚备份")
            target, backup = old.target, old.backup
        s = ArchiveSession(id=uuid.uuid4().hex[:12], kind="restore",
                           target=target, archive=old.archive,
                           source=f"回滚自 {backup}")
        return self._start(s, lambda sess, ev: self._rollback_exec(sess, ev, target, backup))

    def _rollback_exec(self, s: ArchiveSession, ev: threading.Event,
                       target: str, backup: str) -> None:
        target_p, backup_p = Path(target), Path(backup)
        if not backup_p.is_dir():
            raise ValueError("备份目录已不存在")
        s.step("回滚")
        displaced = target_p.with_name(target_p.name + ".failed-" + s.id)
        try:
            if target_p.exists():
                os.replace(target_p, displaced)
            os.replace(backup_p, target_p)
        except Exception:
            if displaced.exists() and not target_p.exists():
                os.replace(displaced, target_p)
            raise
        s.step("回滚", "已恢复备份目录", "ok")
        self._emit(s, "信息", f"已回滚：{target}")
