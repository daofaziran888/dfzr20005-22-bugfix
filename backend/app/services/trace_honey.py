"""溯源批次领域服务：关联蜂场、采收、灌装形成完整溯源链，自动生成溯源编号。

一个「蜂场 + 采收 + 灌装」三段批次组只对应一个对外有效溯源号码：
- 同组批次被重复登记时，返回已有记录与号码，不再新增一条对外有效溯源；
- 只有号码持有人可以执行「生成溯源」，重复登记的行只能停留在待生成状态；
- 历史撤回记录保留原始号码与关联原材料，供已受理客诉追溯，不参与对外发号。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store

TRAC_PREFIX = "TRAC"
GENERATED = "已生成"
PENDING = "待生成"
WITHDRAWN = "已撤回"


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def canonical_number(apiary: Any, extract: Any, filling: Any) -> str:
    """同一组三段批次永远得到同一个号码。"""
    return f"{TRAC_PREFIX}-{int(apiary)}-{int(extract)}-{int(filling)}"


def group_key(entry: dict[str, Any]) -> tuple[int, int, int] | None:
    apiary = _to_int(entry.get("关联蜂场"))
    extract = _to_int(entry.get("关联采收"))
    filling = _to_int(entry.get("关联灌装"))
    if apiary is None or extract is None or filling is None:
        return None
    return (apiary, extract, filling)


class TraceHoneyService(BaseModuleService):
    MODULE = "trace_honey"
    ENTITY = "溯源记录"
    OPERATION_TERM = "生成溯源"
    LIST_FIELDS = [
        "溯源编号", "关联蜂场", "关联采收", "关联灌装", "批次状态",
        "重复引用", "号码持有人", "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["关联蜂场", "关联采收", "关联灌装"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"生成溯源": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ---------- 同组批次的号码归属 ----------

    def group_records(self, key: tuple[int, int, int]) -> list[dict[str, Any]]:
        return [row for row in store.rows(self.MODULE) if group_key(row) == key]

    def active_group_records(self, key: tuple[int, int, int]) -> list[dict[str, Any]]:
        return [row for row in self.group_records(key) if row.get("status") != WITHDRAWN]

    def holder_for_group(self, key: tuple[int, int, int]) -> dict[str, Any] | None:
        """号码持有人：优先已生成的记录，其次是同组最早登记的有效记录。"""
        active = self.active_group_records(key)
        if not active:
            return None
        generated = [row for row in active if row.get("批次状态") == GENERATED]
        if generated:
            return min(generated, key=lambda row: int(row.get("id", 0)))
        confirmed = [row for row in active if row.get("status") == "已确认"]
        pool = confirmed or active
        return min(pool, key=lambda row: int(row.get("id", 0)))

    def resolve_number(self, number: Any) -> dict[str, Any] | None:
        """按对外号码找到唯一可办记录；同号历史记录、重复登记行都不会被误选。"""
        text = str(number or "").strip()
        if not text:
            return None
        candidates = [
            row for row in store.rows(self.MODULE)
            if str(row.get("溯源编号", "")).strip() == text and row.get("status") != WITHDRAWN
        ]
        if not candidates:
            return None
        generated = [row for row in candidates if row.get("批次状态") == GENERATED]
        if generated:
            return min(generated, key=lambda row: int(row.get("id", 0)))
        confirmed = [row for row in candidates if row.get("status") == "已确认"]
        pool = confirmed or candidates
        return min(pool, key=lambda row: int(row.get("id", 0)))

    def is_holder(self, entry: dict[str, Any]) -> bool:
        key = group_key(entry)
        if key is None:
            return False
        holder = self.holder_for_group(key)
        return holder is not None and int(holder.get("id", 0)) == int(entry.get("id", 0))

    def _refresh_group(self, key: tuple[int, int, int]) -> None:
        """把同组重复登记的对外状态刷新到同一份号码归属上。"""
        active = self.active_group_records(key)
        holder = self.holder_for_group(key)
        duplicates = max(len(active) - 1, 0)
        for row in active:
            row["重复引用"] = duplicates
            row["号码持有人"] = (
                holder.get("负责人") or "溯源管理员" if holder else row.get("负责人") or "溯源管理员"
            )
            row["唯一可办"] = "是" if holder is not None and row is holder else "否"
            if row is not holder and not row.get("批次状态"):
                row["批次状态"] = PENDING

    # ---------- 登记 ----------

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        """覆写以生成唯一溯源编号；同组重复提交直接返回已有号码持有人。"""
        values = dict(values)
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing

        with store.lock:
            ok, msg = self.validate_create(values)
            if not ok:
                return None, [msg]

            key = (
                _to_int(values.get("关联蜂场")),  # type: ignore[arg-type]
                _to_int(values.get("关联采收")),  # type: ignore[arg-type]
                _to_int(values.get("关联灌装")),  # type: ignore[arg-type]
            )
            if None in key:  # validate_create 已经拦截，这里只是类型收窄
                return None, ["关联批次 ID 无效"]

            holder = self.holder_for_group(key)  # type: ignore[arg-type]
            if holder is not None:
                # 同一有效批次重复提交：不新增记录、不重复发号，只返回唯一号码。
                self._refresh_group(key)  # type: ignore[arg-type]
                return {
                    **holder,
                    "重复提交": True,
                    "可受理号码": holder.get("溯源编号"),
                    "message": (
                        f"同组批次已由溯源记录 {holder.get('id')} 持有唯一可办号码 "
                        f"{holder.get('溯源编号')}，本次重复提交不再新增对外有效溯源"
                    ),
                }, []

            # 无论前端传什么号码，都归一到三段批次推导出的唯一号码，避免重复发号。
            values["溯源编号"] = canonical_number(*key)  # type: ignore[misc]

            entry, missing = self._create_entry_locked(values)
            if entry is None:
                return None, missing

            entry["批次状态"] = PENDING
            entry["重复引用"] = 0
            entry["号码持有人"] = values.get("负责人") or "溯源管理员"
            entry["唯一可办"] = "是"
            self._refresh_group(key)  # type: ignore[arg-type]
            return entry, []

    def validate_create(self, values: dict[str, Any]) -> tuple[bool, str]:
        apiary_id = values.get("关联蜂场")
        extract_id = values.get("关联采收")
        fill_id = values.get("关联灌装")

        if apiary_id is not None:
            try:
                aid = int(apiary_id)
            except (ValueError, TypeError):
                return False, f"关联蜂场 ID 无效：{apiary_id}"
            if not store.exists("apiary_site", aid):
                return False, f"关联蜂场 {aid} 不存在或已被撤回"

        if extract_id is not None:
            try:
                eid = int(extract_id)
            except (ValueError, TypeError):
                return False, f"关联采收 ID 无效：{extract_id}"
            if not store.exists("honey_extract", eid):
                return False, f"关联采收批次 {eid} 不存在或已被撤回"

        if fill_id is not None:
            try:
                fid = int(fill_id)
            except (ValueError, TypeError):
                return False, f"关联灌装 ID 无效：{fill_id}"
            if not store.exists("filling_line", fid):
                return False, f"关联灌装批次 {fid} 不存在或已被撤回"

        return True, ""

    # ---------- 动作 ----------

    def validate_action(self, entry: dict[str, Any], action: str, values: dict[str, Any] | None = None) -> tuple[bool, str]:
        if action == "生成溯源":
            if entry.get("status") == WITHDRAWN:
                return False, "已撤回的溯源记录不能重新生成对外号码"

            apiary_id = entry.get("关联蜂场")
            extract_id = entry.get("关联采收")
            fill_id = entry.get("关联灌装")

            if apiary_id is not None:
                try:
                    aid = int(apiary_id)
                except (ValueError, TypeError):
                    return False, f"关联蜂场 ID 无效：{apiary_id}"
                if not store.exists_confirmed("apiary_site", aid):
                    return False, f"关联蜂场 {aid} 未确认，请先确认蜂场后再生成溯源"

            if extract_id is not None:
                try:
                    eid = int(extract_id)
                except (ValueError, TypeError):
                    return False, f"关联采收 ID 无效：{extract_id}"
                if not store.exists_confirmed("honey_extract", eid):
                    return False, f"关联采收批次 {eid} 未确认，请先确认采收批次"

            if fill_id is not None:
                try:
                    fid = int(fill_id)
                except (ValueError, TypeError):
                    return False, f"关联灌装 ID 无效：{fill_id}"
                if not store.exists_confirmed("filling_line", fid):
                    return False, f"关联灌装批次 {fid} 未确认，请先确认灌装批次"

            key = group_key(entry)
            if key is None:
                return False, "三段批次关联不完整，无法确定唯一号码归属"
            holder = self.holder_for_group(key)
            if holder is None:
                return False, "同组批次没有可用的号码持有人"
            if int(holder.get("id", 0)) != int(entry.get("id", 0)):
                return False, (
                    f"同一组批次只能生成一个对外有效溯源：该组已由溯源记录 "
                    f"{holder.get('id')} 持有唯一可办号码 {holder.get('溯源编号')}，"
                    f"本条为重复登记，不能重复生成"
                )

        return True, ""

    def run_action(
        self,
        entry_id: int,
        action: str,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        entry, message = super().run_action(entry_id, action)
        if entry is not None and action == "生成溯源":
            entry["批次状态"] = GENERATED
            entry["唯一可办"] = "是"
            key = group_key(entry)
            if key is not None:
                self._refresh_group(key)
            message = (
                f"溯源记录已生成，唯一可办号码 {entry.get('溯源编号')}；"
                "同组重复登记不会产生第二个对外有效溯源"
            )
        return entry, message
