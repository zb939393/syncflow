"""SyncFlow 入口：无参数启动图形界面，带参数时以命令行方式运行。

用法示例：
    python main.py                     启动界面
    python main.py --list              列出任务
    python main.py --preview "任务名"   预览某个任务的变更
    python main.py --sync all          同步全部启用任务
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from syncflow import __version__  # noqa: E402
from syncflow.engine import SyncEngine  # noqa: E402
from syncflow.models import MODE_LABELS  # noqa: E402
from syncflow.store import Store  # noqa: E402


def run_cli(args: argparse.Namespace) -> int:
    store = Store(BASE_DIR / "data")
    engine = SyncEngine(store, lambda level, msg: print(f"[{level}] {msg}"))

    if args.list:
        if not store.jobs:
            print("尚无任务，请先运行图形界面创建。")
            return 0
        print(f"{'名称':<24}{'模式':<14}{'状态':<8}{'最近同步'}")
        for job in store.jobs:
            state = "启用" if job.enabled else "停用"
            print(f"{job.name:<24}{MODE_LABELS[job.mode]:<14}{state:<8}"
                  f"{time_fmt(job.last_sync)}")
        return 0

    target = args.sync if args.sync is not None else args.preview
    dry_run = args.sync is None
    if target is None:
        return 0

    jobs = store.jobs if target.lower() == "all" else [
        j for j in store.jobs if j.name == target or j.id == target
    ]
    if not jobs:
        print(f"找不到任务：{target}")
        return 1

    failed = 0
    for job in jobs:
        if not job.enabled and target.lower() != "all":
            print(f"任务「{job.name}」已停用，跳过")
            continue
        result = engine.run(job, dry_run=dry_run)
        print(f"[{job.name}] {result.summary()}")
        failed += result.failed
    return 1 if failed else 0


def time_fmt(ts: float) -> str:
    import time
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "从未"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"SyncFlow v{__version__} 文件同步工具")
    parser.add_argument("--list", action="store_true", help="列出所有同步任务")
    parser.add_argument("--sync", metavar="名称|all", help="立即同步指定任务")
    parser.add_argument("--preview", metavar="名称|all", help="预览指定任务的变更")
    parser.add_argument("--port", type=int, default=8899, help="界面服务端口（默认 8899）")
    parser.add_argument("--no-browser", action="store_true", help="启动服务但不自动打开浏览器")
    parser.add_argument("--version", action="version", version=f"SyncFlow {__version__}")
    args = parser.parse_args(argv)

    if args.list or args.sync is not None or args.preview is not None:
        return run_cli(args)

    from syncflow.server import SyncServer
    server = SyncServer(Store(BASE_DIR / "data"))
    server.serve(port=args.port, open_browser=not args.no_browser)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
