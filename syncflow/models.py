"""数据模型：同步任务、过滤规则以及各种策略枚举。

这一层只描述"配置是什么"，不包含任何同步逻辑，方便序列化到 JSON。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List


class SyncMode(str, Enum):
    TWO_WAY = "two_way"          # 双向同步
    A_TO_B = "a_to_b"            # 单向：目录 A -> 目录 B
    B_TO_A = "b_to_a"            # 单向：目录 B -> 目录 A


class ConflictPolicy(str, Enum):
    NEWEST = "newest"            # 以最后修改时间较新的为准
    A_WINS = "a_wins"            # 始终以 A 为准
    B_WINS = "b_wins"            # 始终以 B 为准
    SKIP = "skip"                # 跳过并记录冲突


class DeletePolicy(str, Enum):
    PROPAGATE = "propagate"      # 一侧删除，另一侧同步删除
    KEEP = "keep"                # 保留另一侧的文件（不传播删除）
    ARCHIVE = "archive"          # 先移入归档目录，再传播删除


class ScheduleType(str, Enum):
    DISABLED = "disabled"
    INTERVAL = "interval"        # 每 N 分钟
    DAILY = "daily"              # 每天 HH:MM
    WEEKLY = "weekly"            # 每周指定星期几 HH:MM


@dataclass
class FilterRule:
    """一条包含/排除规则。pattern 支持 * ? [seq] 通配符。"""

    pattern: str
    kind: str = "exclude"        # include / exclude
    target: str = "both"         # both / file / dir
    enabled: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pattern": self.pattern,
            "kind": self.kind,
            "target": self.target,
            "enabled": self.enabled,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "FilterRule":
        return cls(
            pattern=str(data.get("pattern", "")),
            kind=str(data.get("kind", "exclude")),
            target=str(data.get("target", "both")),
            enabled=bool(data.get("enabled", True)),
        )


@dataclass
class Job:
    """一个同步任务：把目录 A 与目录 B 按指定策略同步。"""

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    name: str = "新建任务"
    path_a: str = ""
    path_b: str = ""
    mode: SyncMode = SyncMode.TWO_WAY
    enabled: bool = True

    filters: List[FilterRule] = field(default_factory=list)
    include_only: bool = False   # 为真时，只有命中 include 规则的文件才参与同步
    exclude_hidden: bool = True
    max_size_mb: float = 0.0     # 0 表示不限制

    delete_policy: DeletePolicy = DeletePolicy.PROPAGATE
    conflict_policy: ConflictPolicy = ConflictPolicy.NEWEST
    verify_hash: bool = True     # 冲突时用内容哈希二次确认

    realtime: bool = False
    realtime_interval: int = 10  # 秒

    schedule_type: ScheduleType = ScheduleType.DISABLED
    schedule_interval: int = 60  # 分钟（INTERVAL 模式）
    schedule_time: str = "09:00" # DAILY / WEEKLY 模式
    schedule_days: List[int] = field(default_factory=list)  # 0=周一 ... 6=周日

    archive_enabled: bool = False
    archive_dir: str = ""

    created_at: float = field(default_factory=time.time)
    last_sync: float = 0.0
    last_result: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "path_a": self.path_a,
            "path_b": self.path_b,
            "mode": self.mode.value,
            "enabled": self.enabled,
            "filters": [f.to_dict() for f in self.filters],
            "include_only": self.include_only,
            "exclude_hidden": self.exclude_hidden,
            "max_size_mb": self.max_size_mb,
            "delete_policy": self.delete_policy.value,
            "conflict_policy": self.conflict_policy.value,
            "verify_hash": self.verify_hash,
            "realtime": self.realtime,
            "realtime_interval": self.realtime_interval,
            "schedule_type": self.schedule_type.value,
            "schedule_interval": self.schedule_interval,
            "schedule_time": self.schedule_time,
            "schedule_days": self.schedule_days,
            "archive_enabled": self.archive_enabled,
            "archive_dir": self.archive_dir,
            "created_at": self.created_at,
            "last_sync": self.last_sync,
            "last_result": self.last_result,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Job":
        def enumval(enum_cls, key, default):
            try:
                return enum_cls(str(data.get(key, default)))
            except ValueError:
                return enum_cls(default)

        return cls(
            id=str(data.get("id") or uuid.uuid4().hex[:12]),
            name=str(data.get("name", "新建任务")),
            path_a=str(data.get("path_a", "")),
            path_b=str(data.get("path_b", "")),
            mode=enumval(SyncMode, "mode", SyncMode.TWO_WAY.value),
            enabled=bool(data.get("enabled", True)),
            filters=[FilterRule.from_dict(f) for f in data.get("filters", []) if isinstance(f, dict)],
            include_only=bool(data.get("include_only", False)),
            exclude_hidden=bool(data.get("exclude_hidden", True)),
            max_size_mb=float(data.get("max_size_mb", 0) or 0),
            delete_policy=enumval(DeletePolicy, "delete_policy", DeletePolicy.PROPAGATE.value),
            conflict_policy=enumval(ConflictPolicy, "conflict_policy", ConflictPolicy.NEWEST.value),
            verify_hash=bool(data.get("verify_hash", True)),
            realtime=bool(data.get("realtime", False)),
            realtime_interval=int(data.get("realtime_interval", 10) or 10),
            schedule_type=enumval(ScheduleType, "schedule_type", ScheduleType.DISABLED.value),
            schedule_interval=int(data.get("schedule_interval", 60) or 60),
            schedule_time=str(data.get("schedule_time", "09:00") or "09:00"),
            schedule_days=[int(d) for d in data.get("schedule_days", [])],
            archive_enabled=bool(data.get("archive_enabled", False)),
            archive_dir=str(data.get("archive_dir", "")),
            created_at=float(data.get("created_at", time.time()) or time.time()),
            last_sync=float(data.get("last_sync", 0) or 0),
            last_result=str(data.get("last_result", "")),
        )


MODE_LABELS = {
    SyncMode.TWO_WAY: "双向同步",
    SyncMode.A_TO_B: "单向 A → B",
    SyncMode.B_TO_A: "单向 B → A",
}

CONFLICT_LABELS = {
    ConflictPolicy.NEWEST: "较新的文件优先",
    ConflictPolicy.A_WINS: "始终以 A 为准",
    ConflictPolicy.B_WINS: "始终以 B 为准",
    ConflictPolicy.SKIP: "跳过并记录",
}

DELETE_LABELS = {
    DeletePolicy.PROPAGATE: "同步删除",
    DeletePolicy.KEEP: "保留孤立文件",
    DeletePolicy.ARCHIVE: "归档后删除",
}

SCHEDULE_LABELS = {
    ScheduleType.DISABLED: "不定时",
    ScheduleType.INTERVAL: "按间隔",
    ScheduleType.DAILY: "每天",
    ScheduleType.WEEKLY: "每周",
}
