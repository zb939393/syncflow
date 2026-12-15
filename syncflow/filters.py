"""过滤器：通配符包含/排除规则、隐藏文件与大小限制。"""

from __future__ import annotations

import fnmatch
import os
import stat
from typing import Iterable, List

from .models import FilterRule, Job


def norm_rel(path: str) -> str:
    """把相对路径统一成正斜杠形式，便于跨平台匹配。"""
    return str(path).replace("\\", "/").strip("/")


class FilterSet:
    """编译一组规则并提供 match(rel, is_dir) -> bool。"""

    def __init__(self, job: Job):
        self.rules: List[FilterRule] = [r for r in job.filters if r.enabled and r.pattern.strip()]
        self.include_only = job.include_only
        self.exclude_hidden = job.exclude_hidden
        self.max_size = job.max_size_mb * 1024 * 1024 if job.max_size_mb > 0 else 0

    @staticmethod
    def _pattern_matches(pattern: str, rel: str, is_dir: bool) -> bool:
        pat = norm_rel(pattern)
        if not pat:
            return False

        # 以 / 结尾的规则只匹配目录本身
        dir_rule = pat.endswith("/")
        if dir_rule:
            pat = pat.rstrip("/")
            if not is_dir:
                return False
        elif pat.endswith("/**"):
            pat = pat[:-3]

        rel_n = norm_rel(rel)
        pat_l = pat.lower()
        rel_l = rel_n.lower()

        if fnmatch.fnmatchcase(rel_l, pat_l) or fnmatch.fnmatchcase(rel_n, pat):
            return True

        # 不带斜杠的规则同时匹配任意层级的文件名/目录名
        if "/" not in pat:
            base = rel_n.rsplit("/", 1)[-1]
            if fnmatch.fnmatchcase(base.lower(), pat_l) or fnmatch.fnmatchcase(base, pat):
                return True

        # 规则命中路径中的任意一级父目录：.git/* 会排除 .git 下所有内容
        parts = rel_n.split("/")
        for i in range(1, len(parts)):
            parent = "/".join(parts[:i])
            if fnmatch.fnmatchcase(parent.lower(), pat_l) or fnmatch.fnmatchcase(parent, pat):
                return True
        return False

    def _rule_applies(self, rule: FilterRule, rel: str, is_dir: bool) -> bool:
        if rule.target == "dir" and not is_dir:
            return False
        if rule.target == "file" and is_dir:
            return False
        return self._pattern_matches(rule.pattern, rel, is_dir)

    def match(self, rel: str, is_dir: bool, full_path: str = "") -> bool:
        """返回 True 表示该条目参与同步。"""
        rel_n = norm_rel(rel)
        name = rel_n.rsplit("/", 1)[-1]

        if self.exclude_hidden:
            if name.startswith(".") and name not in (".", ".."):
                return False
            if full_path:
                try:
                    st = os.stat(full_path)
                    if getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_HIDDEN:
                        return False
                except (OSError, AttributeError):
                    pass

        excluded = any(
            r.kind == "exclude" and self._rule_applies(r, rel_n, is_dir) for r in self.rules
        )
        included = any(
            r.kind == "include" and self._rule_applies(r, rel_n, is_dir) for r in self.rules
        )

        if excluded and not included:
            return False
        if self.include_only and not included:
            return False
        return True

    def size_ok(self, size: int) -> bool:
        return self.max_size == 0 or size <= self.max_size


def default_filters() -> List[FilterRule]:
    """一组常用排除规则，新建任务时作为默认值。"""
    return [
        FilterRule(pattern="Thumbs.db", kind="exclude", target="file"),
        FilterRule(pattern="desktop.ini", kind="exclude", target="file"),
        FilterRule(pattern="*.tmp", kind="exclude", target="file"),
        FilterRule(pattern="~$*", kind="exclude", target="file"),
    ]


def describe_rules(rules: Iterable[FilterRule]) -> str:
    parts = []
    for r in rules:
        if not r.enabled:
            continue
        verb = "包含" if r.kind == "include" else "排除"
        parts.append(f"{verb} {r.pattern}")
    return "；".join(parts) if parts else "无"
