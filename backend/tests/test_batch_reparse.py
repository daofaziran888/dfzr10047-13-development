"""批量重解析端到端测试：离散段申请、差异追加、逐批次确认与并排核对。

覆盖题面完整剧本：
选择 10-12 与 17-18 两段提交 → 10 按 v2 完成、12 的 v2 产物暂停等确认 →
迟到 v3 差异（影响 12、20）立即应用 → 两份单据并排核对 12 实际发布 120 还是
155、13 仍用原送达、未受理段继续领办。

与仓库其余测试一致直接驱动领域服务，不依赖 HTTP 客户端。
"""
from __future__ import annotations

import pytest

from app.services.batch_reparse import (
    CATALOG_BASE_VALUE,
    SEG_BLOCKED,
    SEG_CONFIRMED,
    SEG_PAUSED,
    SEG_PENDING,
    SEG_RUNNING,
    batch_reparse_service as svc,
    _batch_no,
)
from app.store import store


@pytest.fixture(autouse=True)
def reset_store():
    store.reload_seed()
    # 批量重解析各表是懒初始化的，reload 后目录为空，确保从干净目录开始
    svc.ensure_catalog()
    yield
    store.reload_seed()


def _seg(order: dict, index: int) -> dict:
    return order["段明细"][index]


def _detail(segment: dict, seq: int) -> dict:
    return next(d for d in segment["批次明细"] if d["序号"] == seq)


TWO_SEGMENTS = [{"start": 10, "end": 12}, {"start": 17, "end": 18}]


def _submit(order_no: str = "BRO-T-001", *, target_version: str = "v2",
            segments=None, reason: str = "v2 模板差异重解析",
            source: str = "手工申请", diff_no: str = ""):
    return svc.submit_application(
        reason=reason, target_version=target_version,
        coverage_strategy="旧投递保留",
        segments=segments if segments is not None else TWO_SEGMENTS,
        source=source, diff_no=diff_no, order_no=order_no)


class TestDiscreteSegmentApplication:
    def test_preview_keeps_gap_batches_and_refuses_merge(self):
        ok, message, data = svc.preview_application(
            reason="v2 模板差异重解析", target_version="v2",
            coverage_strategy="旧投递保留", segments=TWO_SEGMENTS)
        assert ok is True
        assert len(data["段"]) == 2
        assert data["覆盖批次数"] == 5
        gap_seqs = [g["序号"] for g in data["间隔批次"]]
        assert gap_seqs == [13, 14, 15, 16]
        # v2 表达式 value = 100 + (seq-2)*2：12 → 120
        seg12 = next(d for d in data["段"][0]["核定批次"] if d["序号"] == 12)
        assert seg12["预计产物值"] == "120"
        assert data["采用表达式"].startswith("value =")
        assert "保留原送达" in message

    def test_submit_creates_two_segments_without_erasing_gap(self):
        ok, _message, order = _submit()
        assert ok is True
        assert order["批量单号"] == "BRO-T-001"
        assert len(order["段明细"]) == 2
        assert (_seg(order, 0)["起始序号"], _seg(order, 0)["截止序号"]) == ("10", "12")
        assert (_seg(order, 1)["起始序号"], _seg(order, 1)["截止序号"]) == ("17", "18")
        # 间隔批次 13-16 原样保留，不并入任何段
        assert order["间隔批次列表"] == [_batch_no(s) for s in range(13, 17)]
        assert all(s["status"] == SEG_PENDING for s in order["段明细"])

    def test_overlapping_segments_rejected(self):
        ok, message, _order = svc.submit_application(
            reason="r", target_version="v2", coverage_strategy="旧投递保留",
            segments=[{"start": 10, "end": 12}, {"start": 12, "end": 14}],
            order_no="BRO-T-BAD1")
        assert ok is False
        assert "重叠" in message

    def test_span_merging_not_auto_performed_and_gap_still_protected(self):
        # 用户若直接提交大跨度段，系统只按该段保存，绝不把两个离散申请偷偷合并；
        # 而标准离散申请里中间批次必须能保留原送达，由间隔批次断言兜底。
        ok, _message, order = svc.submit_application(
            reason="r", target_version="v2", coverage_strategy="旧投递保留",
            segments=[{"start": 10, "end": 18}], order_no="BRO-T-BAD2")
        assert ok is True
        assert len(order["段明细"]) == 1
        ok, _message, preview = svc.preview_application(
            reason="r", target_version="v2", coverage_strategy="旧投递保留",
            segments=TWO_SEGMENTS)
        assert [g["序号"] for g in preview["间隔批次"]] == [13, 14, 15, 16]

    def test_unknown_version_and_empty_segments_rejected(self):
        ok, _message, _order = svc.submit_application(
            reason="r", target_version="v9", coverage_strategy="旧投递保留",
            segments=[{"start": 10, "end": 10}], order_no="BRO-T-BAD3")
        assert ok is False
        ok, message, _order = svc.submit_application(
            reason="r", target_version="v2", coverage_strategy="旧投递保留",
            segments=[], order_no="BRO-T-BAD4")
        assert ok is False
        assert "至少需要一个重解析段" in message


class TestSegmentLifecycleAndConfirmation:
    def test_claim_then_segment_running(self):
        _submit()
        seg_id = _seg(svc.get_order("BRO-T-001"), 0)["段编号"]
        ok, _message, order = svc.claim_segment(seg_id)
        assert ok is True
        assert _seg(order, 0)["status"] == SEG_RUNNING

    def test_batch_10_confirmed_and_original_delivery_kept(self):
        _submit()
        seg_id = _seg(svc.get_order("BRO-T-001"), 0)["段编号"]
        svc.claim_segment(seg_id)
        ok, message, order = svc.confirm_segment(seg_id, 10)
        assert ok is True
        detail = _detail(_seg(order, 0), 10)
        assert detail["明细状态"] == "已确认"
        assert detail["已发布值"] == "116"  # 100 + (10-2)*2
        assert "原送达值" in message
        # 原送达值仍是历史值，未被覆盖
        catalog = next(r for r in svc.list_catalog() if r["序号"] == "10")
        assert catalog["原送达值"] == str(CATALOG_BASE_VALUE)
        assert catalog["最新重解析值"] == "116"

    def test_same_batch_same_version_confirmation_is_idempotent(self):
        _submit()
        seg_id = _seg(svc.get_order("BRO-T-001"), 0)["段编号"]
        svc.claim_segment(seg_id)
        ok1, _m1, _o1 = svc.confirm_segment(seg_id, 10)
        ok2, message, _o2 = svc.confirm_segment(seg_id, 10)
        assert ok1 is True and ok2 is True
        assert "只认一次确认" in message
        # 幂等确认不重复写送达历史
        assert len(svc.delivery_history(10)) == 1

    def test_pause_blocks_confirmation_until_resumed(self):
        _submit()
        seg_id = _seg(svc.get_order("BRO-T-001"), 0)["段编号"]
        svc.claim_segment(seg_id)
        ok, _message, order = svc.pause_output(seg_id, 12)
        assert ok is True
        assert _seg(order, 0)["status"] == SEG_PAUSED
        refused, message, _o = svc.confirm_segment(seg_id, 12)
        assert refused is False
        assert "暂停出件" in message
        # 暂停期间 v2 产物已经算出来（120），只是等待确认
        detail = _detail(_seg(svc.get_order("BRO-T-001"), 0), 12)
        assert detail["计算产物值"] == "120"
        assert detail["明细状态"] == "已暂停"
        ok, _m, _o = svc.resume_output(seg_id, 12)
        assert ok is True
        confirmed, _m, order = svc.confirm_segment(seg_id, 12)
        assert confirmed is True
        assert _detail(_seg(order, 0), 12)["已发布值"] == "120"

    def test_failed_confirmation_recovers_from_unfinished_range(self):
        _submit("BRO-L-002")
        seg_id = _seg(svc.get_order("BRO-L-002"), 0)["段编号"]
        svc.claim_segment(seg_id)
        failed, _message, order = svc.confirm_segment(
            seg_id, 11, deliver_ok=False, note="出件通道抖动")
        assert failed is False
        assert _detail(_seg(order, 0), 11)["明细状态"] == "确认失败待续做"
        # 失败可从未完区间恢复，重新确认成功
        recovered, _message, order = svc.confirm_segment(seg_id, 11)
        assert recovered is True
        assert _detail(_seg(order, 0), 11)["已发布值"] == "118"

    def test_pause_refused_for_confirmed_or_blocked_batch(self):
        _submit("BRO-L-004")
        seg_id = _seg(svc.get_order("BRO-L-004"), 0)["段编号"]
        svc.claim_segment(seg_id)
        svc.confirm_segment(seg_id, 10)
        # 已确认批次不能再暂停
        ok, message, _o = svc.pause_output(seg_id, 10)
        assert ok is False
        assert "不能再暂停" in message
        # 重复暂停也拒绝
        svc.pause_output(seg_id, 12)
        ok, _m, _o = svc.pause_output(seg_id, 12)
        assert ok is False
        # 被另一版差异接管后，本版本段不能暂停该批次
        svc.apply_template_diff(
            diff_no="TD-PAUSE", old_version="v2", new_version="v3",
            affected_seqs=[12])
        ok, message, _o = svc.pause_output(seg_id, 12)
        assert ok is False
        assert "另一模板版本" in message

    def test_interrupt_then_resume_keeps_unfinished_segments(self):
        _submit("BRO-L-003")
        order = svc.get_order("BRO-L-003")
        seg1, seg2 = _seg(order, 0)["段编号"], _seg(order, 1)["段编号"]
        svc.claim_segment(seg1)
        svc.confirm_segment(seg1, 10)
        ok, _m, _o = svc.interrupt_order("BRO-L-003", "执行节点重启")
        assert ok is True
        # 中断期间段不允许确认，未受理段也不能领办
        refused, _m, _o = svc.confirm_segment(seg1, 11)
        assert refused is False
        claim_refused, _m, _o = svc.claim_segment(seg2)
        assert claim_refused is False
        resumed, _m, _o = svc.resume_order("BRO-L-003")
        assert resumed is True
        # 恢复后未完段继续续做，已确认的 10 现场保留
        ok, _m, refreshed = svc.confirm_segment(seg1, 11)
        assert ok is True
        detail_order = svc.get_order("BRO-L-003")
        assert _detail(_seg(detail_order, 0), 10)["明细状态"] == "已确认"
        assert _detail(_seg(detail_order, 0), 11)["明细状态"] == "已确认"


class TestTemplateDiffApplicationAndCompare:
    def _base_order(self):
        ok, _message, order = _submit("BRO-D-001")
        assert ok is True
        seg1 = _seg(order, 0)["段编号"]
        svc.claim_segment(seg1)
        # 10、11 按 v2 完成，12 的 v2 产物暂停等确认
        svc.confirm_segment(seg1, 10)
        svc.confirm_segment(seg1, 11)
        svc.pause_output(seg1, 12)
        return svc.get_order("BRO-D-001")

    def test_late_v3_diff_creates_discrete_append_order(self):
        self._base_order()
        ok, message, append_order = svc.apply_template_diff(
            diff_no="TD-V3-LATE", old_version="v2", new_version="v3",
            affected_seqs=[12, 20], reason="确有变化的 v3 差异迟到，影响 12 与 20")
        assert ok is True
        assert "离散段" in message
        segs = append_order["段明细"]
        # 12 与 20 各成独立离散段，不能擦除 13-19 的间隔并成一段
        assert len(segs) == 2
        assert (segs[0]["起始序号"], segs[0]["截止序号"]) == ("12", "12")
        assert (segs[1]["起始序号"], segs[1]["截止序号"]) == ("20", "20")
        assert append_order["差异编号"] == "TD-V3-LATE"
        assert append_order["申请来源"].startswith("模板差异")
        # v3 表达式 value = 100 + (seq-1)*5：12 → 155、20 → 195
        assert _detail(segs[0], 12)["计算产物值"] == "155"
        assert _detail(segs[1], 20)["计算产物值"] == "195"

    def test_original_order_segment_12_marked_blocked_by_other_version(self):
        self._base_order()
        svc.apply_template_diff(
            diff_no="TD-V3-LATE", old_version="v2", new_version="v3",
            affected_seqs=[12, 20])
        original = svc.get_order("BRO-D-001")
        first = _seg(original, 0)
        assert first["status"] == SEG_BLOCKED
        assert "12" in first["受另一版影响序号"]
        assert first["影响来源差异"] == "TD-V3-LATE"
        # 已确认的 10、11 仍是已确认，未受影响
        assert _detail(first, 10)["明细状态"] == "已确认"
        assert _detail(first, 11)["明细状态"] == "已确认"
        # 原 v2 段的 12 不得再确认，转追加单续做
        refused, message, _o = svc.confirm_segment(first["段编号"], 12)
        assert refused is False
        assert "另一模板版本" in message

    def test_two_trigger_reasons_and_expressions_saved_for_seq12(self):
        self._base_order()
        ok, _m, append_order = svc.apply_template_diff(
            diff_no="TD-V3-LATE", old_version="v2", new_version="v3",
            affected_seqs=[12, 20])
        assert ok is True
        triggers = svc.list_triggers(12)
        versions = {t["模板版本"] for t in triggers}
        assert versions == {"v2", "v3"}
        # 两份触发原因各自带来源单号
        sources = {t["来源单号"] for t in triggers}
        assert sources == {"BRO-D-001", append_order["批量单号"]}
        # 实际采用的表达式按版本分别留痕
        ok, _m, compare = svc.compare_orders(
            ["BRO-D-001", append_order["批量单号"]])
        row12 = next(r for r in compare["批次对照"] if r["序号"] == 12)
        assert row12["各版本情况"]["v2"]["表达式"] != row12["各版本情况"]["v3"]["表达式"]
        assert row12["各版本情况"]["v2"]["计算产物值"] == "120"
        assert row12["各版本情况"]["v3"]["计算产物值"] == "155"

    def test_compare_orders_and_gap_batch_13_keeps_original_delivery(self):
        self._base_order()
        ok, _m, append_order = svc.apply_template_diff(
            diff_no="TD-V3-LATE", old_version="v2", new_version="v3",
            affected_seqs=[12, 20])
        append_no = append_order["批量单号"]

        # 追加单两个段都还未受理，可以继续领办
        append_view = svc.get_order(append_no)
        assert all(s["status"] == SEG_PENDING for s in append_view["段明细"])
        claim_ok, _m, _o = svc.claim_segment(_seg(append_view, 0)["段编号"])
        assert claim_ok is True

        # 确认 v3 的 12 → 实际发布 155
        svc.confirm_segment(_seg(append_view, 0)["段编号"], 12)
        ok, _m, compare = svc.compare_orders(["BRO-D-001", append_no])
        row12 = next(r for r in compare["批次对照"] if r["序号"] == 12)
        # 题面核对点：12 实际发布的是 155（v3）而不是 120（v2 未发布产物）
        assert row12["实际发布版本"] == "v3"
        assert row12["实际发布值"] == "155"
        assert row12["各版本情况"]["v2"]["已发布值"] == ""
        assert row12["各版本情况"]["v2"]["计算产物值"] == "120"

        # 13 是中间未受影响批次：仍用原送达，不在任何单据段内
        gap13 = next(g for g in compare["间隔批次"] if g["序号"] == 13)
        assert gap13["原送达值"] == str(CATALOG_BASE_VALUE)
        for order_no in ("BRO-D-001", append_no):
            for s in svc.get_order(order_no)["段明细"]:
                assert not (int(s["起始序号"]) <= 13 <= int(s["截止序号"]))
        catalog13 = next(r for r in svc.list_catalog() if r["序号"] == "13")
        assert catalog13["最新重解析值"] == ""
        assert catalog13["原送达值"] == str(CATALOG_BASE_VALUE)

    def test_diff_ledger_syncs_actual_versions_and_completion(self):
        self._base_order()
        ok, _m, append_order = svc.apply_template_diff(
            diff_no="TD-V3-LATE", old_version="v2", new_version="v3",
            affected_seqs=[12, 20])
        append_no = append_order["批量单号"]
        seg_12, seg_20 = _seg(append_order, 0)["段编号"], _seg(append_order, 1)["段编号"]
        svc.claim_segment(seg_12)
        svc.confirm_segment(seg_12, 12)
        ledger = next(
            r for r in svc.list_diff_ledger() if r["差异编号"] == "TD-V3-LATE")
        assert ledger["status"] == "部分完成"
        assert ledger["实际处理版本"] == "v3.0.0"
        assert ledger["已确认批次"] == _batch_no(12)
        # 失败结论也同步，且可从未完区间恢复
        svc.claim_segment(seg_20)
        svc.confirm_segment(seg_20, 20, deliver_ok=False, note="投递超时")
        ledger = next(
            r for r in svc.list_diff_ledger() if r["差异编号"] == "TD-V3-LATE")
        assert ledger["status"] == "失败待续做"
        svc.confirm_segment(seg_20, 20)
        ledger = next(
            r for r in svc.list_diff_ledger() if r["差异编号"] == "TD-V3-LATE")
        assert ledger["status"] == "已同步完成"
        assert set(ledger["实际受影响批次"].split(",")) == {
            _batch_no(12), _batch_no(20)}

    def test_unclaimed_segment_remains_claimable_after_diff(self):
        """没受理的段可以继续领办（题面末句）。"""
        self._base_order()
        svc.apply_template_diff(
            diff_no="TD-V3-LATE", old_version="v2", new_version="v3",
            affected_seqs=[12, 20])
        original = svc.get_order("BRO-D-001")
        # 第二段 17-18 从未受理，差异只影响 12、20，因此它仍是未受理可领办
        second = _seg(original, 1)
        assert second["status"] == SEG_PENDING
        claim_ok, _m, _o = svc.claim_segment(second["段编号"])
        assert claim_ok is True
        confirmed, _m, order = svc.confirm_segment(second["段编号"], 17)
        assert confirmed is True
        assert _detail(_seg(order, 1), 17)["已发布值"] == "130"

    def test_order_completes_when_all_segments_terminal(self):
        ok, _m, order = svc.submit_application(
            reason="r", target_version="v2", coverage_strategy="旧投递保留",
            segments=[{"start": 10, "end": 10}], order_no="BRO-D-002")
        assert ok is True
        seg_id = _seg(order, 0)["段编号"]
        svc.claim_segment(seg_id)
        _ok, _m, done = svc.confirm_segment(seg_id, 10)
        assert done["status"] == "已完成"
        assert _seg(done, 0)["status"] == SEG_CONFIRMED
