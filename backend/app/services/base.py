"""模块服务基类：共享查询、登记、动作和统计骨架，业务差异留在各模块文件。"""
from __future__ import annotations

import inspect
from typing import Any

from app.store import store


class BaseModuleService:
    MODULE = ""
    ENTITY = ""
    LIST_FIELDS: list[str] = []
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER: list[str] = []
    ACTION_RULES: dict[str, str] = {}
    NEGATIVE_ACTIONS: list[str] = []

    def validate_create(self, values: dict[str, Any]) -> tuple[bool, str]:
        """子类可覆写此方法，在创建前进行跨模块数据验证。
        Returns (ok, error_message)."""
        return True, ""

    def validate_action(
        self,
        entry: dict[str, Any],
        action: str,
        values: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        """子类可覆写此方法，在执行业务动作前进行跨模块数据验证。
        action 的动作如果需要补充材料，会通过 values 一并传入。
        Returns (ok, error_message)."""
        return True, ""

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        rows = list(store.rows(self.MODULE))
        for field, expected in (filters or {}).items():
            if field in self.LIST_FIELDS:
                rows = [
                    row for row in rows
                    if expected.casefold() in str(row.get(field, "")).casefold()
                ]
        if keyword and self.LIST_FIELDS:
            field = self.LIST_FIELDS[0]
            rows = [row for row in rows if keyword.casefold() in str(row.get(field, "")).casefold()]
        if status:
            rows = [row for row in rows if row.get("status") == status]
        total = len(rows)
        start = (page - 1) * size
        return rows[start:start + size], total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return store.find(self.MODULE, entry_id)

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing

        with store.lock:
            return self._create_entry_locked(values)

    def _create_entry_locked(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        ok, msg = self.validate_create(values)
        if not ok:
            return None, [msg]

        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        return entry, []

    def run_action(
        self,
        entry_id: int,
        action: str,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        with store.lock:
            return self._run_action_locked(entry_id, action, values)

    def _run_action_locked(
        self,
        entry_id: int,
        action: str,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        ok, msg = self._validate_action_compat(entry, action, values)
        if not ok:
            return None, msg

        entry["status"] = target
        entry["pending"] = target != self.STATUS_ORDER[-1]
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"

    def _validate_action_compat(
        self,
        entry: dict[str, Any],
        action: str,
        values: dict[str, Any] | None,
    ) -> tuple[bool, str]:
        """兼容两种子类签名：只关心动作的模块不必接收 values。"""
        try:
            signature = inspect.signature(self.validate_action)
        except (TypeError, ValueError):
            return self.validate_action(entry, action, values)
        accepts_values = len(signature.parameters) >= 3
        if accepts_values:
            return self.validate_action(entry, action, values)
        return self.validate_action(entry, action)  # type: ignore[call-arg]

    def domain_snapshot(self) -> dict[str, Any]:
        """返回本模块的状态统计与业务对象，供其他模块读取。"""
        rows = store.rows(self.MODULE)
        by_status = {
            status: sum(1 for row in rows if row.get("status") == status)
            for status in self.STATUS_ORDER
        }
        return {
            "module": self.MODULE,
            "entity": self.ENTITY,
            "artifact": f"{self.ENTITY}状态记录",
            "count": len(rows),
            "by_status": by_status,
            "abnormal": sum(1 for row in rows if row.get("abnormal")),
        }