"""虚拟文件系统层：让同步引擎用同一套接口操作本地目录、FTP、SFTP。

远程目录用 URL 指定：
    ftp://user:password@host:21/path/to/dir
    sftp://user:password@host:22/path/to/dir
    sftp://user@host:22/path?key=C:/keys/id_rsa
"""

from __future__ import annotations

import datetime as dt
import io
import os
import posixpath
import shutil
import stat
import threading
from dataclasses import dataclass
from typing import Any, BinaryIO, Dict, Iterator, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

from .models import Job

try:
    import paramiko
except ImportError:  # pragma: no cover - 环境未安装时仍可用本地与 FTP
    paramiko = None


@dataclass
class NodeInfo:
    size: int
    mtime: float
    is_dir: bool


@dataclass
class RemoteSpec:
    scheme: str
    host: str
    port: int
    user: str
    password: str
    path: str
    key_file: str = ""

    @property
    def url(self) -> str:
        auth = self.user
        if self.password:
            auth += ":" + self.password
        prefix = f"{self.scheme}://{auth}@{self.host}:{self.port}" if auth else \
                 f"{self.scheme}://{self.host}:{self.port}"
        return prefix + self.path


def parse_remote(spec: str) -> Optional[RemoteSpec]:
    """解析远程目录 URL；本地路径返回 None。"""
    if not spec or "://" not in spec:
        return None
    try:
        u = urlsplit(spec)
    except ValueError:
        return None
    if u.scheme.lower() not in ("ftp", "sftp"):
        return None
    try:
        port = u.port or (21 if u.scheme.lower() == "ftp" else 22)
    except ValueError:
        port = 21 if u.scheme.lower() == "ftp" else 22
    path = unquote(u.path) or "/"
    if not path.startswith("/"):
        path = "/" + path
    if path != "/":
        path = path.rstrip("/")
    q = parse_qs(u.query)
    return RemoteSpec(
        scheme=u.scheme.lower(),
        host=u.hostname or "",
        port=port,
        user=unquote(u.username or ""),
        password=unquote(u.password or ""),
        path=path,
        key_file=q.get("key", [""])[0],
    )


def is_remote(spec: str) -> bool:
    return parse_remote(spec) is not None


def _ftp_time(value: str) -> float:
    try:
        return dt.datetime.strptime((value or "")[:14], "%Y%m%d%H%M%S").timestamp()
    except (ValueError, TypeError):
        return 0.0


# --------------------------------------------------------------------- 基类

class BaseFS:
    sep = "/"

    def __init__(self, spec: str):
        self.spec = spec

    # -- 路径工具
    def realpath(self, path: str) -> str:
        """远程实现会把 ftp://host/path 转成服务端的 /path。"""
        return path

    def norm(self, path: str) -> str:
        return posixpath.normpath(self.realpath(path).replace("\\", "/"))

    def join(self, root: str, rel: str) -> str:
        return posixpath.join(self.norm(root), norm_rel(rel))

    def relpath(self, path: str, root: str) -> str:
        p, r = self.norm(path), self.norm(root)
        try:
            return posixpath.relpath(p, r)
        except ValueError:
            return p

    def dirname(self, path: str) -> str:
        return posixpath.dirname(self.norm(path))

    def within(self, path: str, root: str) -> bool:
        try:
            p, r = self.norm(path), self.norm(root)
            return posixpath.commonpath([p, r]) == r
        except ValueError:
            return False

    # -- 必须实现
    def exists(self, path: str) -> bool:
        raise NotImplementedError

    def info(self, path: str) -> NodeInfo:
        raise NotImplementedError

    def listdir(self, path: str) -> List[str]:
        raise NotImplementedError

    def walk(self, root: str) -> Iterator[Tuple[str, List[str], List[str]]]:
        raise NotImplementedError

    def makedirs(self, path: str) -> None:
        raise NotImplementedError

    def remove_file(self, path: str) -> None:
        raise NotImplementedError

    def remove_dir(self, path: str) -> None:
        raise NotImplementedError

    def open_read(self, path: str) -> BinaryIO:
        raise NotImplementedError

    def write_stream(self, path: str, src: BinaryIO) -> None:
        raise NotImplementedError

    def utime(self, path: str, mtime: float) -> None:
        raise NotImplementedError

    def move(self, src: str, dst: str) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass


def norm_rel(rel: str) -> str:
    return str(rel).replace("\\", "/").strip("/")


# --------------------------------------------------------------------- 本地

class LocalFS(BaseFS):
    sep = os.sep

    def norm(self, path: str) -> str:
        return os.path.normpath(path)

    def join(self, root: str, rel: str) -> str:
        return os.path.join(root, norm_rel(rel).replace("/", os.sep))

    def relpath(self, path: str, root: str) -> str:
        return os.path.relpath(path, root)

    def dirname(self, path: str) -> str:
        return os.path.dirname(path)

    def within(self, path: str, root: str) -> bool:
        try:
            p, r = os.path.abspath(path), os.path.abspath(root)
            return os.path.commonpath([p, r]) == r
        except ValueError:
            return False

    def exists(self, path: str) -> bool:
        return os.path.exists(path)

    def info(self, path: str) -> NodeInfo:
        st = os.stat(path)
        return NodeInfo(st.st_size, st.st_mtime, stat.S_ISDIR(st.st_mode))

    def listdir(self, path: str) -> List[str]:
        return os.listdir(path)

    def walk(self, root: str) -> Iterator[Tuple[str, List[str], List[str]]]:
        yield from os.walk(root, followlinks=False, topdown=True)

    def makedirs(self, path: str) -> None:
        os.makedirs(path, exist_ok=True)

    def remove_file(self, path: str) -> None:
        os.remove(path)

    def remove_dir(self, path: str) -> None:
        shutil.rmtree(path)

    def open_read(self, path: str) -> BinaryIO:
        return open(path, "rb")

    def write_stream(self, path: str, src: BinaryIO) -> None:
        with open(path, "wb") as dst:
            shutil.copyfileobj(src, dst, 1 << 20)

    def utime(self, path: str, mtime: float) -> None:
        os.utime(path, (mtime, mtime))

    def move(self, src: str, dst: str) -> None:
        shutil.move(src, dst)


# --------------------------------------------------------------------- SFTP

class SFTPFS(BaseFS):
    def __init__(self, spec: str):
        super().__init__(spec)
        if paramiko is None:
            raise RuntimeError("SFTP 需要 paramiko，请先执行：python -m pip install paramiko")
        r = parse_remote(spec)
        if not r or not r.host:
            raise ValueError("SFTP 地址无效")
        self.remote = r
        self.transport = paramiko.Transport((r.host, r.port))
        try:
            if r.key_file:
                key_path = os.path.expanduser(r.key_file)
                pkey = None
                for cls in (paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey):
                    try:
                        pkey = cls.from_private_key_file(key_path, password=r.password or None)
                        break
                    except Exception:
                        continue
                if pkey is None:
                    raise RuntimeError(f"无法读取私钥：{key_path}")
                self.transport.connect(username=r.user, pkey=pkey)
            else:
                self.transport.connect(username=r.user, password=r.password)
            self.client = paramiko.SFTPClient.from_transport(self.transport)
        except Exception:
            self.transport.close()
            raise

    def realpath(self, path: str) -> str:
        r = parse_remote(path)
        return r.path if r else path

    def exists(self, path: str) -> bool:
        try:
            self.client.stat(self.realpath(path))
            return True
        except IOError:
            return False

    def info(self, path: str) -> NodeInfo:
        st = self.client.stat(self.realpath(path))
        return NodeInfo(
            st.st_size if not stat.S_ISDIR(st.st_mode) else 0,
            float(st.st_mtime or 0),
            stat.S_ISDIR(st.st_mode),
        )

    def listdir(self, path: str) -> List[str]:
        return self.client.listdir(self.realpath(path))

    def walk(self, root: str) -> Iterator[Tuple[str, List[str], List[str]]]:
        root = self.realpath(root)

        def rec(current: str):
            dirs: List[str] = []
            files: List[str] = []
            for attr in self.client.listdir_attr(current):
                name = attr.filename
                if name in (".", "..") or stat.S_ISLNK(attr.st_mode):
                    continue
                if stat.S_ISDIR(attr.st_mode):
                    dirs.append(name)
                elif stat.S_ISREG(attr.st_mode):
                    files.append(name)
            yield current, dirs, files
            for d in dirs:
                yield from rec(posixpath.join(current, d))
        yield from rec(root)

    def makedirs(self, path: str) -> None:
        parts = [p for p in self.norm(path).split("/") if p]
        current = "/"
        for part in parts:
            current = posixpath.join(current, part)
            try:
                if not stat.S_ISDIR(self.client.stat(current).st_mode):
                    raise NotADirectoryError(current)
            except IOError:
                self.client.mkdir(current)

    def remove_file(self, path: str) -> None:
        self.client.remove(self.realpath(path))

    def remove_dir(self, path: str) -> None:
        self.client.rmdir(self.realpath(path))

    def open_read(self, path: str) -> BinaryIO:
        return self.client.file(self.realpath(path), "rb")

    def write_stream(self, path: str, src: BinaryIO) -> None:
        with self.client.file(self.realpath(path), "wb") as dst:
            shutil.copyfileobj(src, dst, 1 << 20)

    def utime(self, path: str, mtime: float) -> None:
        self.client.utime(self.realpath(path), (mtime, mtime))

    def move(self, src: str, dst: str) -> None:
        self.makedirs(self.dirname(dst))
        self.client.rename(self.realpath(src), self.realpath(dst))

    def close(self) -> None:
        try:
            self.client.close()
        finally:
            self.transport.close()


# --------------------------------------------------------------------- FTP

class _FTPReader:
    """把 ftplib.transfercmd 返回的 socket 包装成可读的二进制流。"""

    def __init__(self, conn: Any, ftp: Any):
        self._conn = conn
        self._ftp = ftp
        self._closed = False

    def read(self, size: int = -1) -> bytes:
        return self._conn.read(size) if size and size > 0 else self._conn.read()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._conn.close()
            finally:
                try:
                    self._ftp.voidresp()
                except Exception:
                    pass


class FTPFS(BaseFS):
    def __init__(self, spec: str):
        import ftplib
        super().__init__(spec)
        r = parse_remote(spec)
        if not r or not r.host:
            raise ValueError("FTP 地址无效")
        self.remote = r
        self.ftp = ftplib.FTP()
        self.ftp.connect(r.host, r.port, timeout=30)
        self.ftp.login(r.user or "anonymous", r.password or "anonymous@")
        self.ftp.set_pasv(True)
        self._cache: Dict[str, NodeInfo] = {}

    def realpath(self, path: str) -> str:
        r = parse_remote(path)
        return r.path if r else path

    def _safe(self, path: str) -> str:
        return path.replace("\r", "").replace("\n", "")

    def _mlsd(self, path: str) -> List[Tuple[str, Dict[str, str]]]:
        path = self.norm(path)
        entries = []
        try:
            for name, facts in self.ftp.mlsd(path):
                if name in (".", ".."):
                    continue
                entries.append((name, {k.lower(): v for k, v in facts.items()}))
        except Exception:
            for name in self.ftp.nlst(path):
                entries.append((name, {}))
        return entries

    def exists(self, path: str) -> bool:
        if self.norm(path) in self._cache:
            return True
        try:
            self.info(path)
            return True
        except Exception:
            return False

    def info(self, path: str) -> NodeInfo:
        path = self.norm(path)
        if path in self._cache:
            return self._cache[path]
        try:
            mtime = _ftp_time(self.ftp.sendcmd("MDTM " + self._safe(path))[4:])
            size = int(self.ftp.size(self._safe(path)) or 0)
            self._cache[path] = NodeInfo(size, mtime, False)
            return self._cache[path]
        except Exception:
            pass
        here = self.ftp.pwd()
        try:
            self.ftp.cwd(self._safe(path))
            self._cache[path] = NodeInfo(0, 0.0, True)
            return self._cache[path]
        except Exception:
            raise FileNotFoundError(path)
        finally:
            try:
                self.ftp.cwd(here)
            except Exception:
                pass

    def listdir(self, path: str) -> List[str]:
        return [name for name, _ in self._mlsd(path)]

    def walk(self, root: str) -> Iterator[Tuple[str, List[str], List[str]]]:
        self._cache = {}
        root = self.realpath(root)

        def rec(current: str):
            dirs: List[str] = []
            files: List[str] = []
            for name, facts in self._mlsd(current):
                full = posixpath.join(current, name)
                typ = facts.get("type", "")
                if typ == "dir":
                    dirs.append(name)
                    self._cache[full] = NodeInfo(0, _ftp_time(facts.get("modify", "")), True)
                elif typ == "file":
                    files.append(name)
                    try:
                        size = int(facts.get("size", 0))
                    except ValueError:
                        size = 0
                    self._cache[full] = NodeInfo(size, _ftp_time(facts.get("modify", "")), False)
                elif typ.startswith("OS.unix=symlink"):
                    continue
                else:
                    try:
                        info = self.info(full)
                        (dirs if info.is_dir else files).append(name)
                    except Exception:
                        continue
            yield current, dirs, files
            for d in dirs:
                yield from rec(posixpath.join(current, d))

        yield from rec(root)

    def makedirs(self, path: str) -> None:
        parts = [p for p in self.norm(path).split("/") if p]
        current = ""
        for part in parts:
            current = posixpath.join(current, part)
            try:
                self.ftp.cwd(self._safe(current))
            except Exception:
                try:
                    self.ftp.mkd(self._safe(current))
                except Exception as exc:
                    if "550" not in str(exc):
                        raise

    def remove_file(self, path: str) -> None:
        path = self.realpath(path)
        self.ftp.delete(self._safe(path))
        self._cache.pop(self.norm(path), None)

    def remove_dir(self, path: str) -> None:
        path = self.realpath(path)
        self.ftp.rmd(self._safe(path))
        self._cache.pop(self.norm(path), None)

    def open_read(self, path: str) -> BinaryIO:
        path = self.realpath(path)
        conn = self.ftp.transfercmd("RETR " + self._safe(path))
        return _FTPReader(conn, self.ftp)

    def write_stream(self, path: str, src: BinaryIO) -> None:
        path = self.realpath(path)
        self.makedirs(self.dirname(path))
        self.ftp.storbinary("STOR " + self._safe(path), src, blocksize=1 << 20)
        self._cache.pop(self.norm(path), None)

    def utime(self, path: str, mtime: float) -> None:
        path = self.realpath(path)
        stamp = dt.datetime.fromtimestamp(mtime).strftime("%Y%m%d%H%M%S")
        try:
            self.ftp.sendcmd(f"MDTM {self._safe(path)} {stamp}")
        except Exception:
            pass  # 部分 FTP 服务端不支持设置时间戳
        self._cache.pop(self.norm(path), None)

    def move(self, src: str, dst: str) -> None:
        self.makedirs(self.dirname(dst))
        self.ftp.rename(self._safe(self.realpath(src)), self._safe(self.realpath(dst)))
        self._cache.pop(self.norm(src), None)

    def close(self) -> None:
        try:
            self.ftp.quit()
        except Exception:
            try:
                self.ftp.close()
            except Exception:
                pass


# --------------------------------------------------------------------- 工厂

def create_fs(spec: str) -> BaseFS:
    r = parse_remote(spec)
    if r is None:
        return LocalFS(spec)
    if r.scheme == "ftp":
        return FTPFS(spec)
    return SFTPFS(spec)


class FSRegistry:
    """按目录地址缓存连接，避免每次同步重新登录。"""

    def __init__(self):
        self._items: Dict[str, BaseFS] = {}

    def get(self, spec: str) -> BaseFS:
        if spec not in self._items:
            self._items[spec] = create_fs(spec)
        return self._items[spec]

    def clear(self) -> None:
        for fs in self._items.values():
            try:
                fs.close()
            except Exception:
                pass
        self._items.clear()


# 本地目录已创建的缓存：makedirs 即使目录存在也要一次系统调用，
# 批量同步时逐文件调用会成为瓶颈。用集合记住已确认存在的父目录。
_local_dirs_cache: set = set()
_local_dirs_lock = threading.Lock()


def _ensure_local_dir(path: str) -> None:
    if path in _local_dirs_cache:
        return
    with _local_dirs_lock:
        if path not in _local_dirs_cache:
            os.makedirs(path, exist_ok=True)
            # 缓存过大时清空重建，避免长期运行内存无限增长
            if len(_local_dirs_cache) > 8000:
                _local_dirs_cache.clear()
            _local_dirs_cache.add(path)


def invalidate_dir_cache() -> None:
    """目录被删除后调用，避免缓存指向不存在的目录。"""
    with _local_dirs_lock:
        _local_dirs_cache.clear()


def copy_file(src_fs: BaseFS, src_path: str, dst_fs: BaseFS, dst_path: str,
              mtime: Optional[float] = None) -> None:
    """跨本地/远程复制文件，并尽量保留修改时间。"""
    if isinstance(src_fs, LocalFS) and isinstance(dst_fs, LocalFS):
        _ensure_local_dir(os.path.dirname(dst_path))
        shutil.copy2(src_path, dst_path)
        return
    dst_fs.makedirs(dst_fs.dirname(dst_path))
    with src_fs.open_read(src_path) as stream:
        dst_fs.write_stream(dst_path, stream)
    if mtime:
        try:
            dst_fs.utime(dst_path, mtime)
        except Exception:
            pass
