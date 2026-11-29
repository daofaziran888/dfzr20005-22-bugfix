"""溯源发号、客诉归属与收件办理的综合回归测试。

场景：同一组三段批次（蜂场1 / 采收1 / 灌装1）被重复登记，第一条还没点生成溯源，
买家已经拿着包装号和订单来找客服。验证唯一发号、归属确认前后的办理口径与材料绑定。
"""

from __future__ import annotations

import threading

import pytest

from app.services import service_for
from app.services import trace_honey as trace_module
from app.store import store


@pytest.fixture(autouse=True)
def clean_store():
    store.reset()
    yield
    store.reset()


def _trace_svc() -> trace_module.TraceHoneyService:
    svc = service_for("trace_honey")
    assert isinstance(svc, trace_module.TraceHoneyService)
    return svc


def _fb_svc():
    return service_for("customer_fb")


def _duplicate_group_rows() -> list[dict]:
    return [
        row for row in store.rows("trace_honey")
        if (row.get("关联蜂场"), row.get("关联采收"), row.get("关联灌装")) == (1, 1, 1)
        and row.get("status") != "已撤回"
    ]


# ---------------------------------------------------------------- 溯源发号


class TestTraceUniqueNumber:
    def test_same_group_has_single_external_number(self):
        """同一组批次的多条登记记录只对应一个对外有效号码。"""
        rows = _duplicate_group_rows()
        assert len(rows) == 3  # 一条已生成 + 两条待生成
        numbers = {row["溯源编号"] for row in rows}
        assert numbers == {"TRAC-1-1-1"}

        holder = _trace_svc().resolve_number("TRAC-1-1-1")
        assert holder is not None and holder["id"] == 1

    def test_duplicate_submission_returns_existing_number_without_new_row(self):
        """重复提交同一有效批次只返回一个可受理号码，不会多生成对外有效溯源。"""
        before = len(store.rows("trace_honey"))
        svc = _trace_svc()
        entry, missing = svc.create_entry({"关联蜂场": 1, "关联采收": 1, "关联灌装": 1})
        assert entry is not None, missing
        assert entry["溯源编号"] == "TRAC-1-1-1"
        assert entry.get("重复提交") is True
        assert entry.get("可受理号码") == "TRAC-1-1-1"
        assert len(store.rows("trace_honey")) == before

    def test_new_group_gets_canonical_number_ignoring_client_value(self):
        """新批次组按三段批次推导号码，前端自带号码不会造成重复发号。"""
        svc = _trace_svc()
        entry, missing = svc.create_entry({
            "关联蜂场": 1, "关联采收": 1, "关联灌装": 2, "溯源编号": "TRAC-1-1-1",
        })
        assert entry is not None, missing
        assert entry["溯源编号"] == "TRAC-1-1-2"
        assert entry["批次状态"] == trace_module.PENDING

    def test_non_holder_cannot_generate_duplicate_effective_trace(self):
        """重复登记行不能点生成，同组只有持有人能生成对外有效溯源。"""
        svc = _trace_svc()
        entry, msg = svc.run_action(3, "生成溯源")
        assert entry is None
        assert "重复登记" in msg

        holder, msg = svc.run_action(3, "提交确认")
        assert holder is not None, msg
        generated, msg = svc.run_action(3, "生成溯源")
        assert generated is None

    def test_generate_twice_is_idempotent_on_number(self):
        svc = _trace_svc()
        entry, msg = svc.run_action(1, "生成溯源")
        assert entry is not None, msg
        again, msg = svc.run_action(1, "生成溯源")
        assert again is not None
        assert again["溯源编号"] == "TRAC-1-1-1"
        external = [row for row in store.rows("trace_honey") if row.get("批次状态") == trace_module.GENERATED]
        assert len({row["溯源编号"] for row in external}) == len(external)

    def test_withdrawn_history_keeps_number_and_materials(self):
        """历史撤回记录保留号码和原材料，不会被重新发号或抹掉。"""
        withdrawn = store.find("trace_honey", 5)
        assert withdrawn is not None
        assert withdrawn["status"] == "已撤回"
        assert withdrawn["溯源编号"] == "TRAC-1-1-1"
        assert withdrawn["关联灌装"] == 2

        svc = _trace_svc()
        entry, _ = svc.create_entry({"关联蜂场": 1, "关联采收": 1, "关联灌装": 2})
        assert entry is not None
        assert entry["id"] != 5
        # 原历史记录仍在，没有丢材料。
        assert store.find("trace_honey", 5)["关联灌装"] == 2


# ---------------------------------------------------------------- 客诉归属


class TestCustomerFbOwnership:
    def _open_case(self, trace_id: int = 3) -> dict:
        """买家拿包装号和订单前来客服，受理时引用同号重复登记行。"""
        svc = _fb_svc()
        entry, missing = svc.create_entry({
            "客诉内容": "瓶口渗漏", "涉及批次": "TRAC-1-1-1",
            "处理进展": "买家已提供包装号和订单", "关联溯源": trace_id,
        })
        assert entry is not None, missing
        return entry

    def test_case_resolves_to_unique_holder_not_duplicate_row(self):
        entry = self._open_case(trace_id=4)
        assert entry["关联溯源"] == 1
        assert entry["涉及批次"] == "TRAC-1-1-1"
        assert entry["唯一可办号码"] == "TRAC-1-1-1"
        assert entry["归属确认"] == "未确认"

    def test_cannot_attach_wrong_number(self):
        svc = _fb_svc()
        entry, missing = svc.create_entry({
            "客诉内容": "挂错", "涉及批次": "TRAC-2-2-2",
            "处理进展": "测试", "关联溯源": 1,
        })
        assert entry is None
        assert "不一致" in missing[0]

    def test_cannot_file_before_ownership_confirmed(self):
        entry = self._open_case()
        svc = _fb_svc()
        filed, msg = svc.run_action(entry["id"], "提交确认")
        assert filed is None
        assert "归属" in msg

    def test_receiver_can_issue_first_notice_before_confirmation(self):
        """归属确认前值班客服能收件、发第一轮补件通知，并拿到接续凭据。"""
        entry = self._open_case()
        svc = _fb_svc()

        received, msg = svc.run_action(entry["id"], "收件登记", {
            "订单号": "ORD-20261129-01", "包装号": "PKG-7788", "照片": "buyer-leak-01.jpg",
        })
        assert received is not None, msg
        assert received["办理状态"] == "收件待确认"
        assert received["办理凭据"].startswith("FB-", 0)
        assert "待确认" in received["待确认回执"] or received["待确认回执"]

        notified, msg = svc.run_action(entry["id"], "补件通知", {"通知方式": "短信+电话"})
        assert notified is not None, msg
        assert notified["补件通知次数"] == 1

        view = svc.lookup_credential(received["办理凭据"])
        assert view is not None
        assert view["本轮阶段"] == "收件待确认"
        assert view["补件通知次数"] == 1
        assert view["唯一可办号码"] == "TRAC-1-1-1"

    def test_buyer_can_only_use_receipt_before_filing(self):
        entry = self._open_case()
        svc = _fb_svc()
        received, _ = svc.run_action(entry["id"], "收件登记", {
            "订单号": "ORD-1", "包装号": "PKG-1", "照片": "p.jpg",
        })
        receipt = received["办理凭据"]

        # 归属未确认：正式客诉号还不存在，只有待确认回执。
        assert not received.get("正式客诉号")
        assert svc.lookup_credential(receipt)["本轮阶段"] == "收件待确认"

        # 归属确认后重提原办理，才出现正式客诉号。
        confirmed, msg = svc.run_action(entry["id"], "确认归属", {"确认人": "班长-周"})
        assert confirmed is not None, msg

        # 确认后、重提前仍是待确认回执。
        assert svc.lookup_credential(receipt)["本轮阶段"] == "收件待确认"

        filed, msg = svc.run_action(entry["id"], "提交确认")
        assert filed is not None, msg
        assert filed["正式客诉号"] == receipt  # 沿用同一办理凭据

        view = svc.lookup_credential(receipt)
        assert view["本轮阶段"] == "已立案"
        assert "正式客诉号" in view["办理提示"]

    def test_repeat_confirmation_cannot_rebind_received_material(self):
        entry = self._open_case()
        svc = _fb_svc()
        received, _ = svc.run_action(entry["id"], "收件登记", {
            "订单号": "ORD-1", "包装号": "PKG-1", "照片": "p.jpg",
        })
        photo = received["已收照片"]
        trace_before = received["关联溯源"]

        first, _ = svc.run_action(entry["id"], "确认归属", {"确认人": "班长-周"})
        assert first is not None

        # 想借重复确认换号：直接拒绝，已收材料留在原归属。
        rejected, msg = svc.run_action(entry["id"], "确认归属", {
            "确认人": "班长-吴", "确认号码": "TRAC-2-2-2",
        })
        assert rejected is None
        assert "不一致" in msg

        # 正常重复确认：成功但号码、材料都不变。
        second, msg = svc.run_action(entry["id"], "确认归属", {"确认人": "班长-吴"})
        assert second is not None, msg
        assert second["关联溯源"] == trace_before
        assert second["已收照片"] == photo
        assert second["唯一可办号码"] == "TRAC-1-1-1"

    def test_confirm_with_wrong_number_rejected(self):
        entry = self._open_case()
        svc = _fb_svc()
        result, msg = svc.run_action(entry["id"], "确认归属", {"确认号码": "TRAC-2-2-2"})
        assert result is None
        assert "不一致" in msg

    def test_same_photo_only_enters_one_credential_concurrently(self):
        """登记与客服办理交错时，同一份照片只进入一个办理凭据。"""
        svc = _fb_svc()
        first, _ = svc.create_entry({
            "客诉内容": "渗漏-甲", "涉及批次": "TRAC-1-1-1", "处理进展": "收件", "关联溯源": 1,
        })
        second, _ = svc.create_entry({
            "客诉内容": "渗漏-乙", "涉及批次": "TRAC-1-1-1", "处理进展": "收件", "关联溯源": 1,
        })
        results: list[tuple[str, str]] = []

        def receive(entry_id: int) -> None:
            row, msg = svc.run_action(entry_id, "收件登记", {
                "订单号": "ORD-9", "包装号": "PKG-9", "照片": "same-photo.jpg",
            })
            results.append((str(row.get("办理凭据") if row else ""), msg))

        threads = [threading.Thread(target=receive, args=(first["id"],)),
                   threading.Thread(target=receive, args=(second["id"],))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        credentials = {cred for cred, _ in results if cred}
        assert len(credentials) == 2  # 两条客诉各自的凭据
        # 但只有一份凭据真正持有照片，另一份提示已并入。
        holders = [
            row for row in store.rows("customer_fb")
            if row.get("照片指纹") and row.get("照片指纹") == _fp("same-photo.jpg")
        ]
        assert len(holders) == 1

    def test_accepted_case_keeps_original_filling_ownership(self):
        """历史原材料和已受理客诉不丢，仍按提交时的灌装归属办理。"""
        original = store.find("customer_fb", 1)
        assert original is not None
        assert original["关联溯源"] == 1
        assert original["涉及批次"] == "TRAC-1-1-1"

        svc = _fb_svc()
        view = svc.lookup_credential(original["办理凭据"])
        assert view is not None
        assert view["唯一可办号码"] == "TRAC-1-1-1"
        assert view["本轮阶段"] == "已结案"

    def test_full_handover_flow_counts(self):
        """TRAC-1-1-1：收件 → 通知 → 确认归属 → 重提，核对号码、次数、照片。"""
        svc = _fb_svc()
        entry, missing = svc.create_entry({
            "客诉内容": "包装破损", "涉及批次": "TRAC-1-1-1",
            "处理进展": "买家持订单与包装号", "关联溯源": 4,
        })
        assert entry is not None, missing

        svc.run_action(entry["id"], "收件登记", {
            "订单号": "ORD-20261129-77", "包装号": "PKG-9931", "照片": "photo-a.jpg",
        })
        svc.run_action(entry["id"], "补件通知")
        svc.run_action(entry["id"], "确认归属", {"确认人": "班长-周"})
        filed, msg = svc.run_action(entry["id"], "提交确认")
        assert filed is not None, msg

        view = svc.lookup_credential(filed["办理凭据"])
        assert view["本轮阶段"] == "已立案"
        assert view["唯一可办号码"] == "TRAC-1-1-1"
        assert view["补件通知次数"] == 1
        assert view["已收照片"] == "photo-a.jpg"
        assert view["正式客诉号"] == view["凭据"]


def _fp(photo: str) -> str:
    import hashlib
    return hashlib.sha256(photo.encode("utf-8")).hexdigest()[:16]
