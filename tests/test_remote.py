"""远程目录集成测试：FTP 用本地 pyftpdlib 服务，SFTP 用进程内 paramiko 服务。

运行：python -m unittest discover -s tests -v
需要：paramiko、pyftpdlib（pip install paramiko pyftpdlib）
"""

from __future__ import annotations

import os
import shutil
import socket
import tempfile
import threading
import time
import unittest

from syncflow.engine import SyncEngine
from syncflow.fs import is_remote, parse_remote
from syncflow.models import Job, SyncMode
from syncflow.store import Store

try:
    import paramiko
except ImportError:
    paramiko = None
try:
    from pyftpdlib.authorizers import DummyAuthorizer
    from pyftpdlib.handlers import FTPHandler
    from pyftpdlib.servers import FTPServer
except ImportError:
    FTPServer = None


class ParseTests(unittest.TestCase):
    def test_ftp_url(self):
        r = parse_remote("ftp://alice:p%40ss@host.example:2121/pub/data")
        self.assertEqual(r.scheme, "ftp")
        self.assertEqual(r.user, "alice")
        self.assertEqual(r.password, "p@ss")
        self.assertEqual(r.port, 2121)
        self.assertEqual(r.path, "/pub/data")

    def test_sftp_url_with_key(self):
        r = parse_remote("sftp://bob@nas.local/home/bob/sync?key=C:/keys/id_rsa")
        self.assertEqual(r.scheme, "sftp")
        self.assertEqual(r.port, 22)
        self.assertEqual(r.path, "/home/bob/sync")
        self.assertEqual(r.key_file, "C:/keys/id_rsa")

    def test_local_path_is_not_remote(self):
        self.assertFalse(is_remote(r"C:\Users\me\data"))
        self.assertFalse(is_remote("/home/me/data"))


@unittest.skipIf(FTPServer is None, "未安装 pyftpdlib")
class FTPTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="sf_ftp_")
        self.local = os.path.join(self.root, "local")
        self.remote = os.path.join(self.root, "remote")
        os.makedirs(self.local)
        os.makedirs(self.remote)

        authorizer = DummyAuthorizer()
        authorizer.add_user("u", "p", self.root, perm="elradfmwMT")
        handler = type("H", (FTPHandler,), {"authorizer": authorizer})
        self.server = FTPServer(("127.0.0.1", 0), handler)
        self.port = self.server.socket.getsockname()[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"ftp://u:p@127.0.0.1:{self.port}/remote"

    def tearDown(self):
        self.server.close_all()
        shutil.rmtree(self.root, ignore_errors=True)

    def test_ftp_two_way_sync_and_delete(self):
        engine = SyncEngine(Store(os.path.join(self.root, "data")))
        try:
            with open(os.path.join(self.local, "a.txt"), "w", encoding="utf-8") as f:
                f.write("ftp content")
            job = Job(name="FTP", path_a=self.local, path_b=self.url,
                      mode=SyncMode.TWO_WAY)
            result = engine.run(job)
            self.assertEqual(result.failed, 0, result.summary())
            target = os.path.join(self.remote, "a.txt")
            self.assertTrue(os.path.exists(target))
            with open(target, encoding="utf-8") as f:
                self.assertEqual(f.read(), "ftp content")

            os.remove(os.path.join(self.local, "a.txt"))
            result = engine.run(job)
            self.assertEqual(result.failed, 0, result.summary())
            self.assertFalse(os.path.exists(target))
        finally:
            engine.close()


@unittest.skipIf(paramiko is None, "未安装 paramiko")
class SFTPTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="sf_sftp_")
        self.local = os.path.join(self.root, "local")
        self.remote = os.path.join(self.root, "remote")
        os.makedirs(self.local)
        os.makedirs(self.remote)

        scoped = self.remote

        class Server(paramiko.ServerInterface):
            def check_auth_password(self, username, password):
                return paramiko.AUTH_SUCCESSFUL

            def check_auth_publickey(self, username, key):
                return paramiko.AUTH_SUCCESSFUL

            def check_channel_request(self, kind, chanid):
                return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

            def check_subsystem_request(self, channel, subsystem):
                return subsystem == "sftp"

        class ScopedSFTP(paramiko.SFTPServerInterface):
            """把虚拟根目录映射到临时目录的最小可用 SFTP 服务端。"""

            def __init__(self, server, root):
                self.root = os.path.abspath(root)

            def _full(self, path):
                return os.path.join(self.root, path.lstrip("/").replace("/", os.sep))

            @staticmethod
            def _err(exc):
                if isinstance(exc, FileNotFoundError):
                    return paramiko.SFTP_NO_SUCH_FILE
                return paramiko.SFTP_FAILURE

            def canonicalize(self, path):
                return self._full(path)

            def _stat(self, path):
                return paramiko.SFTPAttributes.from_stat(os.stat(path), path)

            def stat(self, path):
                try:
                    return self._stat(self._full(path))
                except OSError as exc:
                    return self._err(exc)

            def lstat(self, path):
                return self.stat(path)

            def list_folder(self, path):
                try:
                    base = self._full(path)
                    out = []
                    for name in os.listdir(base):
                        attrs = paramiko.SFTPAttributes.from_stat(
                            os.stat(os.path.join(base, name)), name
                        )
                        out.append(attrs)
                    return out
                except OSError as exc:
                    return self._err(exc)

            def open(self, path, flags, attr):
                try:
                    full = self._full(path)
                    if flags & os.O_CREAT and flags & os.O_TRUNC:
                        mode = "w+b"
                    elif flags & os.O_WRONLY or flags & os.O_RDWR:
                        mode = "r+b" if os.path.exists(full) else "w+b"
                    else:
                        mode = "rb"
                    f = open(full, mode)
                    handle = paramiko.SFTPHandle(flags)
                    handle.readfile = f
                    handle.writefile = f
                    return handle
                except OSError as exc:
                    return self._err(exc)

            def mkdir(self, path):
                try:
                    os.mkdir(self._full(path))
                    return paramiko.SFTP_OK
                except OSError as exc:
                    return self._err(exc)

            def rmdir(self, path):
                try:
                    os.rmdir(self._full(path))
                    return paramiko.SFTP_OK
                except OSError as exc:
                    return self._err(exc)

            def remove(self, path):
                try:
                    os.remove(self._full(path))
                    return paramiko.SFTP_OK
                except OSError as exc:
                    return self._err(exc)

            def rename(self, old, new):
                try:
                    os.rename(self._full(old), self._full(new))
                    return paramiko.SFTP_OK
                except OSError as exc:
                    return self._err(exc)

            def chattr(self, path, attr):
                try:
                    if attr.st_mtime is not None:
                        os.utime(self._full(path), (attr.st_mtime, attr.st_mtime))
                    return paramiko.SFTP_OK
                except OSError as exc:
                    return self._err(exc)

        key = paramiko.RSAKey.generate(1024)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        stop = threading.Event()

        def serve():
            while not stop.is_set():
                try:
                    conn, _ = self.sock.accept()
                except OSError:
                    return
                try:
                    transport = paramiko.Transport(conn)
                    transport.add_server_key(key)
                    transport.set_subsystem_handler(
                        "sftp", paramiko.SFTPServer, ScopedSFTP, scoped
                    )
                    transport.start_server(server=Server())
                    channel = transport.accept(10)
                    if channel:
                        while transport.is_active() and not stop.is_set():
                            time.sleep(0.05)
                except Exception:
                    continue

        self.thread = threading.Thread(target=serve, daemon=True)
        self.thread.start()
        self.stop = stop
        self.url = f"sftp://u:p@127.0.0.1:{self.port}/"

    def tearDown(self):
        self.stop.set()
        self.sock.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def test_sftp_two_way_sync_and_modify(self):
        engine = SyncEngine(Store(os.path.join(self.root, "data")))
        try:
            with open(os.path.join(self.local, "s.txt"), "w", encoding="utf-8") as f:
                f.write("sftp content")
            job = Job(name="SFTP", path_a=self.local, path_b=self.url,
                      mode=SyncMode.TWO_WAY)
            result = engine.run(job)
            self.assertEqual(result.failed, 0, result.summary())
            target = os.path.join(self.remote, "s.txt")
            self.assertTrue(os.path.exists(target))
            with open(target, encoding="utf-8") as f:
                self.assertEqual(f.read(), "sftp content")

            with open(target, "w", encoding="utf-8") as f:
                f.write("changed on server")
            os.utime(target, None)
            result = engine.run(job)
            self.assertEqual(result.failed, 0, result.summary())
            with open(os.path.join(self.local, "s.txt"), encoding="utf-8") as f:
                self.assertEqual(f.read(), "changed on server")
        finally:
            engine.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
