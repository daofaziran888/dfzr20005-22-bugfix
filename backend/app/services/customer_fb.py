"""客诉反馈领域服务：客诉记录关联溯源批次，实现问题追踪闭环。

办理口径：
- 客诉受理必须以「唯一可办溯源号码」关联，避免同号对象挂错投诉；
- 班长核定归属之前，值班客服仍可给买家一份实际可接续的收件结果
  （待确认回执 + 补件通知），但不会提前立案，也不会改绑已收材料；
- 归属确认后重提原办理，沿用同一办理凭据转成正式客诉号；
- 同一份照片只进入一个办理凭据：登记与客服办理交错时按办理凭据锁串行。
"""
from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.services import trace_honey as trace_module
from app.store import store

RECEIVED = "收件待确认"
FILED = "已立案"
CLOSED = "已关闭"
WITHDRAWN = "已撤回"

# 收件待确认阶段客服可实际接续的动作；补件通知不依赖归属确认。
PRE_FILING_ACTIONS = {"催补充件", "补件通知"}


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _fingerprint(values: dict[str, Any]) -> str:
    """买家照片的稳定指纹：同一份照片无论从哪个入口提交都得到同一指纹。"""
    raw = str(values.get("照片") or values.get("照片指纹") or "").strip()
    if not raw:
        return ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


class CustomerFbService(BaseModuleService):
    MODULE = "customer_fb"
    ENTITY = "客诉记录"
    OPERATION_TERM = "关闭客诉"
    LIST_FIELDS = [
        "客诉内容", "涉及批次", "处理进展", "答复结果", "关联溯源",
        "办理状态", "办理凭据", "补件通知次数", "已收照片", "归属确认",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["客诉内容", "涉及批次", "处理进展", "关联溯源"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "关闭客诉": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        "收件登记": "待确认",
        "补件通知": "待确认",
        "催补充件": "待确认",
        "确认归属": "待确认",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ---------- 号码 / 归属 ----------

    def _trace_service(self) -> trace_module.TraceHoneyService:
        from app.services import service_for
        svc = service_for("trace_honey")
        assert isinstance(svc, trace_module.TraceHoneyService)
        return svc

    def _resolve_reference(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """按登记时引用的溯源记录解析唯一可办号码，不修改任何已存记录。"""
        tid = _as_int(values.get("关联溯源"))
        if tid is None:
            return None, "关联溯源 ID 无效"
        trace = store.find("trace_honey", tid)
        if trace is None or trace.get("status") == WITHDRAWN:
            return None, f"关联溯源记录 {tid} 不存在或已被撤回"
        resolved = self._trace_service().resolve_number(trace.get("溯源编号"))
        if resolved is None:
            return None, f"溯源号码 {trace.get('溯源编号')} 没有可办理记录"
        return resolved, ""

    def _trace_for_entry(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        tid = _as_int(entry.get("关联溯源"))
        if tid is None:
            return None
        return store.find("trace_honey", tid)

    def _unique_trace(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """把客诉引用解析为唯一可办溯源；同号记录不能串到别的对象。"""
        trace = self._trace_for_entry(entry)
        if trace is None:
            return None, "关联溯源记录不存在"

        number = trace.get("溯源编号")
        svc = self._trace_service()
        resolved = svc.resolve_number(number)
        if resolved is None:
            return None, f"溯源号码 {number} 没有可办理记录"

        # 如果客诉提交时引用的就是重复登记行，号码仍归一到同号的唯一持有人。
        if int(resolved.get("id", 0)) != int(trace.get("id", 0)):
            entry["关联溯源"] = int(resolved["id"])
            entry["归属校正"] = (
                f"原引用记录 {trace.get('id')} 为同号重复登记，已归一到唯一可办记录 {resolved.get('id')}"
            )
        return resolved, ""

    # ---------- 登记 ----------

    def validate_create(self, values: dict[str, Any]) -> tuple[bool, str]:
        if values.get("关联溯源") is not None:
            resolved, msg = self._resolve_reference(values)
            if resolved is None:
                return False, msg
            # 号码尚未生成时仍可收件（先给买家待确认回执），正式立案前会再校验。

        # 涉及批次字段如果填了号码，必须与关联溯源一致，防止挂错到另一个同号对象。
        batch = str(values.get("涉及批次") or "").strip()
        if batch and values.get("关联溯源") is not None:
            resolved, msg = self._resolve_reference(values)
            if resolved is None:
                return False, msg
            if batch != str(resolved.get("溯源编号")):
                return False, (
                    f"涉及批次「{batch}」与关联溯源号码 {resolved.get('溯源编号')} 不一致，"
                    "请按唯一可办号码受理"
                )
        return True, ""

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        with store.lock:
            entry, missing = super().create_entry(values)
            if entry is None:
                return None, missing

            # 客诉以唯一可办溯源号码受理；同号重复登记行归一到号码持有人。
            resolved, msg = self._resolve_reference(entry)
            if resolved is None:
                # 把刚插入的行撤回，保持登记失败时不留下半条记录。
                entry["status"] = WITHDRAWN
                entry["pending"] = False
                return None, [msg]

            original_id = int(entry.get("关联溯源") or 0)
            original = store.find("trace_honey", original_id)
            entry["关联溯源"] = int(resolved["id"])
            entry["涉及批次"] = resolved.get("溯源编号")
            entry["办理状态"] = "已受理"
            entry["办理凭据"] = self._make_credential(entry)
            entry["补件通知次数"] = 0
            entry["已收照片"] = ""
            entry["照片指纹"] = ""
            # 归属需由班长按对应批次/蜂场确认；确认前只能收件和补件，不能正式立案。
            entry["归属确认"] = "未确认"
            entry["唯一可办号码"] = resolved.get("溯源编号")
            # 留痕提交时引用的批次与灌装归属，后续号码归一或重复确认都不能覆盖。
            entry["原引用溯源"] = original_id
            entry["原引用灌装"] = (original or resolved).get("关联灌装")
            if original_id and original_id != int(resolved["id"]):
                entry["归属校正"] = (
                    f"原引用记录 {original_id} 为同号重复登记，已归一到唯一可办记录 {resolved['id']}"
                )
            return entry, []

    def _make_credential(self, entry: dict[str, Any]) -> str:
        raw = f"{entry.get('id')}-{entry.get('登记编号')}-{entry.get('客诉内容')}"
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8].upper()
        return f"FB-{entry.get('id'):04d}-{digest}"

    # ---------- 动作 ----------

    def validate_action(
        self,
        entry: dict[str, Any],
        action: str,
        values: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        values = values or {}
        if action != "撤回记录" and entry.get("status") == WITHDRAWN:
            return False, "已撤回的客诉记录不能再办理"

        if action in ("提交确认", "关闭客诉"):
            trace, msg = self._unique_trace(entry)
            if trace is None:
                return False, msg
            if trace.get("status") != "已确认":
                return False, f"溯源记录 {trace.get('id')} 未确认，请先确认溯源记录后再关闭客诉"
            if str(entry.get("归属确认") or "未确认") != "已确认":
                return False, (
                    "现场调查归属尚未由班长确认，不能正式转办或立案；"
                    "可先给买家收件结果并发出补件通知"
                )

        if action == "确认归属":
            trace, msg = self._unique_trace(entry)
            if trace is None:
                return False, msg
            if trace.get("status") != "已确认":
                return False, "溯源记录尚未生成对外有效号码，无法确认归属"
            # 归属确认只能落在这条客诉引用的唯一号码上；不能借机改绑已收材料。
            if str(values.get("确认号码") or "").strip() not in ("", str(trace.get("溯源编号"))):
                return False, "归属确认号码与本案唯一可办号码不一致，不能改绑已收材料"

        if action in ("补件通知", "催补充件"):
            # 售后值班人有权在归属确认之前发出第一轮补件通知。
            if str(entry.get("办理状态") or "") not in ("已受理", RECEIVED, FILED):
                return False, "客诉尚未受理，不能发补件通知"
            trace, msg = self._unique_trace(entry)
            if trace is None:
                return False, msg

        if action == "收件登记":
            if not str(values.get("照片") or values.get("照片指纹") or "").strip():
                return False, "收件登记需要买家照片"
            if not str(values.get("订单号") or "").strip() and not str(values.get("包装号") or "").strip():
                return False, "收件登记需要订单号或包装号至少一项"

        return True, ""

    def run_action(
        self,
        entry_id: int,
        action: str,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        values = values or {}
        with store.lock:
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            if action not in self.ACTION_RULES:
                return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

            ok, msg = self.validate_action(entry, action, values)
            if not ok:
                return None, msg

            if action == "收件登记":
                return self._receive(entry, values)
            if action in ("补件通知", "催补充件"):
                return self._notify(entry, values)
            if action == "确认归属":
                return self._confirm_ownership(entry, values)
            if action in ("提交确认", "关闭客诉"):
                return self._file(entry, action)
            if action == "撤回记录":
                entry["status"] = WITHDRAWN
                entry["pending"] = False
                entry["abnormal"] = True
                entry["办理状态"] = "已撤回"
                return entry, f"{self.ENTITY}已撤回"

            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

    def _receive(self, entry: dict[str, Any], values: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """收件登记：买家的同一份照片只进入一个办理凭据。"""
        photo = str(values.get("照片") or values.get("照片指纹") or "").strip()
        fingerprint = _fingerprint(values)
        credential = str(entry.get("办理凭据") or "") or self._make_credential(entry)

        # 同一指纹如果已经落到别的客诉凭据，直接复用那一份，不再复制。
        for other in store.rows(self.MODULE):
            if int(other.get("id", 0)) == int(entry.get("id", 0)):
                continue
            if other.get("status") == WITHDRAWN:
                continue
            if fingerprint and other.get("照片指纹") == fingerprint:
                entry["办理状态"] = RECEIVED
                entry["收件结果"] = f"照片已并入办理凭据 {other.get('办理凭据')}，本次不重复收件"
                entry["关联凭据"] = other.get("办理凭据")
                return entry, "同一份照片已存在办理凭据，本次收件登记未重复建凭据"

        if not entry.get("办理凭据"):
            entry["办理凭据"] = credential
        entry["照片指纹"] = fingerprint
        entry["已收照片"] = photo
        entry["订单号"] = str(values.get("订单号") or entry.get("订单号") or "")
        entry["包装号"] = str(values.get("包装号") or entry.get("包装号") or "")
        entry["办理状态"] = RECEIVED
        entry["收件结果"] = (
            f"已收件，凭据 {entry['办理凭据']} 待班长确认归属后可继续办理"
        )
        entry["待确认回执"] = entry["办理凭据"]
        return entry, (
            f"已收件并生成待确认回执 {entry['办理凭据']}；归属确认前可凭回执补件，"
            "正式立案号需等归属确认后重提原办理"
        )

    def _notify(self, entry: dict[str, Any], values: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """补件通知：归属确认前售后值班人也能发出第一轮，重复发只累计次数。"""
        trace, msg = self._unique_trace(entry)
        if trace is None:
            return entry, msg
        count = int(entry.get("补件通知次数") or 0) + 1
        entry["补件通知次数"] = count
        entry["最近通知时间"] = _now()
        entry["通知方式"] = str(values.get("通知方式") or "短信+电话")
        entry["办理状态"] = RECEIVED if entry.get("收件结果") else entry.get("办理状态") or RECEIVED
        entry["通知结果"] = (
            f"第 {count} 轮补件通知已发出，凭 {entry.get('办理凭据')} 可继续补材料"
        )
        return entry, f"已发出第 {count} 轮补件通知，买家可凭办理凭据 {entry.get('办理凭据')} 补材料"

    def _confirm_ownership(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[dict[str, Any], str]:
        """班长确认归属后，重提原办理才转为正式客诉号；已收材料不改绑。"""
        trace, msg = self._unique_trace(entry)
        assert trace is not None
        if entry.get("归属确认") == "已确认":
            # 重复确认：不改号码、不改材料，只提示已确认。
            return entry, (
                f"归属已确认（{entry.get('归属确认人')}），唯一可办号码 "
                f"{entry.get('唯一可办号码')}，已收材料保持原绑定"
            )
        # 班长确认时把同组溯源归一到唯一号码持有人，不触碰客诉已收材料。
        holder = self._trace_service().holder_for_group(
            (
                int(trace.get("关联蜂场")),
                int(trace.get("关联采收")),
                int(trace.get("关联灌装")),
            )
        )
        if holder is not None:
            entry["关联溯源"] = int(holder["id"])
            entry["涉及批次"] = holder.get("溯源编号")
            entry["唯一可办号码"] = holder.get("溯源编号")
        entry["归属确认"] = "已确认"
        entry["归属确认人"] = str(values.get("确认人") or "班长")
        entry["归属确认时间"] = _now()
        entry["办理状态"] = RECEIVED if entry.get("收件结果") else entry.get("办理状态")
        return entry, (
            f"归属已由{entry['归属确认人']}确认，唯一可办号码 {entry.get('唯一可办号码')}；"
            "请重提原办理转为正式客诉号，已收材料保持原绑定"
        )

    def _file(self, entry: dict[str, Any], action: str) -> tuple[dict[str, Any], str]:
        """正式立案：沿用同一办理凭据，生成正式客诉号。"""
        entry["status"] = "待确认" if action == "提交确认" else "已确认"
        entry["pending"] = action != "关闭客诉"
        entry["abnormal"] = False
        entry["办理状态"] = FILED if action == "提交确认" else CLOSED
        if action == "关闭客诉":
            entry["答复结果"] = entry.get("答复结果") or "已按唯一溯源号码办结"
        credential = entry.get("办理凭据") or self._make_credential(entry)
        entry["办理凭据"] = credential
        entry["正式客诉号"] = credential
        entry["立案结果"] = (
            f"已立案，正式客诉号 {credential}，唯一可办号码 {entry.get('唯一可办号码') or entry.get('涉及批次')}"
        )
        if action == "提交确认":
            return entry, (
                f"{self.ENTITY}已提交确认，正式客诉号 {credential}"
            )
        return entry, f"{self.ENTITY}已关闭客诉，正式客诉号 {credential}"

    # ---------- 买家查询 ----------

    def lookup_credential(self, credential: str) -> dict[str, Any] | None:
        text = str(credential or "").strip()
        for row in store.rows(self.MODULE):
            if text in (
                str(row.get("办理凭据") or ""),
                str(row.get("正式客诉号") or ""),
                str(row.get("待确认回执") or ""),
            ):
                return self._credential_view(row)
        # 也允许直接拿唯一溯源号查最近的受理进度。
        trace_svc = self._trace_service()
        resolved = trace_svc.resolve_number(text)
        if resolved is not None:
            related = [
                row for row in store.rows(self.MODULE)
                if str(row.get("唯一可办号码") or row.get("涉及批次") or "") == str(resolved.get("溯源编号"))
            ]
            if related:
                latest = max(related, key=lambda row: int(row.get("id", 0)))
                return self._credential_view(latest)
        return None

    def _credential_view(self, row: dict[str, Any]) -> dict[str, Any]:
        state = str(row.get("办理状态") or "")
        if state == FILED:
            stage = "已立案"
            guidance = f"已立案，可用正式客诉号 {row.get('正式客诉号')} 进入案件办理"
        elif state == CLOSED:
            stage = "已结案"
            guidance = f"案件已办结，正式客诉号 {row.get('正式客诉号')}"
        else:
            stage = "收件待确认"
            guidance = (
                f"收件待确认，可凭回执 {row.get('办理凭据')} 补材料；"
                "正式客诉号需等归属确认后重提原办理"
            )
        return {
            "凭据": row.get("办理凭据"),
            "正式客诉号": row.get("正式客诉号"),
            "待确认回执": row.get("待确认回执") or row.get("办理凭据"),
            "本轮阶段": stage,
            "唯一可办号码": row.get("唯一可办号码") or row.get("涉及批次"),
            "归属确认": row.get("归属确认"),
            "补件通知次数": int(row.get("补件通知次数") or 0),
            "已收照片": row.get("已收照片") or "",
            "办理提示": guidance,
        }
