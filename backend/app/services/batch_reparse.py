"""批量重解析领域服务。

解决重解析任务页只能提交连续范围的问题：一次申请可携带多个互相离散的
重解析段，服务端逐段核定目标模板版本、抽取表达式与受影响批次，生成可
续做的批量重解析单。

关键约束：
- 段逐段保存，两个区间之间未受影响的批次保留原送达，禁止擦除间隔合并成一段；
- 同一批次同一目标模板版本只认一次确认，确认台账按 (批次, 版本) 幂等；
- 已送达的原批次只保留历史值，重解析结果另写送达历史，绝不覆盖原投递；
- 同一位置被另一模板版本新影响时，保存两份触发原因与两份实际采用的表达式；
- 执行中断后可恢复未完段，确认失败的批次回到待续做，可从未完区间恢复；
- 模板差异追加申请与原单并排留存，实际处理版本/批次与完成结论同步到差异台账。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from app.store import store

# ---------------------------------------------------------------------------
# 状态枚举
# ---------------------------------------------------------------------------
SEG_PENDING = "未受理"      # 建段后尚未有人领办
SEG_RUNNING = "待续做"      # 已领办，仍有批次未确认，中断恢复后也回到该状态
SEG_CONFIRMED = "已确认"    # 段内批次全部按本单目标版本确认发布
SEG_BLOCKED = "受另一版影响"  # 段内存在被更新模板版本差异接管的批次
SEG_PAUSED = "已暂停"       # 段内存在出件暂停、等待确认的批次

ORDER_OPEN = "进行中"
ORDER_INTERRUPTED = "已中断"
ORDER_DONE = "已完成"

# 批次明细级状态
DETAIL_CONFIRMED = "已确认"
DETAIL_PAUSED = "已暂停"
DETAIL_BLOCKED = "受另一版影响"
DETAIL_RUNNING = "待续做"
DETAIL_PENDING = "未受理"
DETAIL_FAILED = "确认失败待续做"

# 目标模板版本 → 核定模板版本号 / 实际采用的抽取表达式。
# 表达式以序号 seq 为输入，服务端用同一公式核定每段产物值，页面与台账都留痕。
VERSION_PLAN: dict[str, dict[str, Any]] = {
    "v2": {
        "模板版本号": "v2.1.0",
        "表达式": "value = 100 + (seq - 2) * 2",
        "fn": lambda seq: 100 + (seq - 2) * 2,
    },
    "v3": {
        "模板版本号": "v3.0.0",
        "表达式": "value = 100 + (seq - 1) * 5",
        "fn": lambda seq: 100 + (seq - 1) * 5,
    },
}

CATALOG_MIN = 1
CATALOG_MAX = 20
CATALOG_BASE_VALUE = 100

T_CATALOG = "reparse_batch_catalog"
T_ORDER = "batch_reparse_order"
T_SEGMENT = "batch_reparse_segment"
T_CONFIRM = "reparse_confirmation"
T_DELIVERY = "reparse_delivery"
T_TRIGGER = "batch_reparse_trigger"
T_LEDGER = "tmpl_diff_ledger"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _next_id(table: str) -> int:
    return max((int(r.get("id", 0)) for r in store.rows(table)), default=0) + 1


def _batch_no(seq: int) -> str:
    return f"FI-BR-{seq:03d}"


class BatchReparseService:
    """批量重解析单编排服务：离散段申请、逐批次续做、差异追加与台账核对。"""

    # ------------------------------------------------------------------
    # 批次目录：重解析只针对目录内批次，原送达值在这里固化为历史值
    # ------------------------------------------------------------------
    def ensure_catalog(self) -> None:
        """懒初始化批次目录；reload_seed 后目录为空时自动重建。"""
        rows = store.rows(T_CATALOG)
        if rows:
            return
        for seq in range(CATALOG_MIN, CATALOG_MAX + 1):
            rows.append({
                "id": _next_id(T_CATALOG),
                "status": "原送达保留", "pending": False, "abnormal": False,
                "序号": str(seq),
                "批次编号": _batch_no(seq),
                "原送达值": str(CATALOG_BASE_VALUE),
                "原送达状态": "已送达",
                "最新重解析值": "",
                "最新发布版本": "",
            })

    def list_catalog(self) -> list[dict[str, Any]]:
        self.ensure_catalog()
        return [dict(r) for r in store.rows(T_CATALOG)]

    # ------------------------------------------------------------------
    # 版本与表达式核定
    # ------------------------------------------------------------------
    def _normalize_version(self, target_version: str) -> tuple[str, str, str, Callable[[int], int]] | None:
        text = str(target_version or "").strip()
        plan = VERSION_PLAN.get(text)
        if plan is not None:
            return text, plan["模板版本号"], plan["表达式"], plan["fn"]
        for label, item in VERSION_PLAN.items():
            if text == item["模板版本号"]:
                return label, item["模板版本号"], item["表达式"], item["fn"]
        return None

    def _eval(self, target_version: str, seq: int) -> tuple[str, int]:
        normalized = self._normalize_version(target_version)
        if normalized is None:
            raise ValueError(f"目标模板版本 {target_version} 未登记表达式方案")
        _label, _version_no, expr_text, fn = normalized
        return expr_text, int(fn(seq))

    # ------------------------------------------------------------------
    # 段校验与核定
    # ------------------------------------------------------------------
    @staticmethod
    def _normalize_segments(raw_segments: list[dict[str, Any]]) -> list[dict[str, int]]:
        segments: list[dict[str, int]] = []
        for raw in raw_segments or []:
            start = int(raw.get("start", raw.get("起始序号", 0)))
            end = int(raw.get("end", raw.get("截止序号", 0)))
            segments.append({"start": start, "end": end})
        segments.sort(key=lambda item: (item["start"], item["end"]))
        return segments

    def _validate_segments(self, segments: list[dict[str, int]]) -> tuple[bool, str]:
        if not segments:
            return False, "至少需要一个重解析段，空申请不得建单"
        for item in segments:
            start, end = item["start"], item["end"]
            if start <= 0 or end <= 0:
                return False, f"段 [{start}, {end}] 序号必须为正整数"
            if start > end:
                return False, f"段 [{start}, {end}] 起始序号晚于截止序号，无法建段"
            if not (CATALOG_MIN <= start <= CATALOG_MAX and CATALOG_MIN <= end <= CATALOG_MAX):
                return False, (
                    f"段 [{start}, {end}] 超出批次目录范围 "
                    f"[{CATALOG_MIN}, {CATALOG_MAX}]"
                )
        # 同一次申请的段不得重叠；相邻也保持独立，绝不擦除间隔合并
        for earlier, later in zip(segments, segments[1:]):
            if later["start"] <= earlier["end"]:
                return False, (
                    f"段 [{earlier['start']}, {earlier['end']}] 与 "
                    f"[{later['start']}, {later['end']}] 重叠，重叠区间不得重复申请"
                )
        return True, ""

    def _segment_batches(self, start: int, end: int) -> list[dict[str, Any]]:
        self.ensure_catalog()
        catalog = {int(r["序号"]): r for r in store.rows(T_CATALOG)}
        return [dict(catalog[seq]) for seq in range(start, end + 1)]

    def _gap_batches(self, segments: list[dict[str, int]]) -> list[dict[str, Any]]:
        """找出被段区间夹住但未被任何段覆盖的中间批次（间隔批次）。"""
        if not segments:
            return []
        covered: set[int] = set()
        for item in segments:
            covered.update(range(item["start"], item["end"] + 1))
        lowest = min(item["start"] for item in segments)
        highest = max(item["end"] for item in segments)
        self.ensure_catalog()
        catalog = {int(r["序号"]): r for r in store.rows(T_CATALOG)}
        gaps = [
            dict(catalog[seq]) for seq in range(lowest, highest + 1)
            if seq not in covered and seq in catalog
        ]
        return gaps

    def preview_application(
        self, *, reason: str, target_version: str, coverage_strategy: str,
        segments: list[dict[str, Any]], source: str = "手工申请", diff_no: str = "",
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """核定每段影响的模板版本、表达式、批次清单与间隔批次，不落库。"""
        normalized = self._normalize_version(target_version)
        if normalized is None:
            return False, (
                f"目标模板版本 {target_version} 未登记，可选 "
                f"{sorted(VERSION_PLAN)}"
            ), None
        label, version_no, expr_text, fn = normalized
        if coverage_strategy not in ("旧投递保留", "被新记录替代"):
            return False, f"覆盖策略 {coverage_strategy} 不在允许范围", None

        norm_segments = self._normalize_segments(segments)
        ok, message = self._validate_segments(norm_segments)
        if not ok:
            return False, message, None

        segment_views: list[dict[str, Any]] = []
        covered_total = 0
        for index, item in enumerate(norm_segments, start=1):
            batches = self._segment_batches(item["start"], item["end"])
            covered_total += len(batches)
            segment_views.append({
                "段序号": index,
                "起始序号": item["start"],
                "截止序号": item["end"],
                "目标模板版本": label,
                "核定模板版本号": version_no,
                "采用表达式": expr_text,
                "核定批次": [
                    {
                        "序号": int(b["序号"]),
                        "批次编号": b["批次编号"],
                        "原送达值": b["原送达值"],
                        "预计产物值": str(fn(int(b["序号"]))),
                    }
                    for b in batches
                ],
            })
        gaps = self._gap_batches(norm_segments)
        return True, (
            f"核定 {len(norm_segments)} 个离散段、覆盖 {covered_total} 个批次；"
            f"中间 {len(gaps)} 个间隔批次不受影响，保留原送达不并入重解析"
        ), {
            "申请来源": source,
            "差异编号": diff_no,
            "重解析原因": reason,
            "目标模板版本": label,
            "核定模板版本号": version_no,
            "覆盖策略": coverage_strategy,
            "采用表达式": expr_text,
            "段": segment_views,
            "间隔批次": [
                {"序号": int(g["序号"]), "批次编号": g["批次编号"], "原送达值": g["原送达值"]}
                for g in gaps
            ],
            "覆盖批次数": covered_total,
        }

    # ------------------------------------------------------------------
    # 建单：逐段落库，段与段之间的间隔原样保留
    # ------------------------------------------------------------------
    def submit_application(
        self, *, reason: str, target_version: str, coverage_strategy: str,
        segments: list[dict[str, Any]], source: str = "手工申请",
        diff_no: str = "", order_no: str = "",
    ) -> tuple[bool, str, dict[str, Any] | None]:
        ok, message, preview = self.preview_application(
            reason=reason, target_version=target_version,
            coverage_strategy=coverage_strategy, segments=segments,
            source=source, diff_no=diff_no)
        if not ok or preview is None:
            return False, message, None

        order_rows = store.rows(T_ORDER)
        if not order_no:
            order_no = f"BRO-{datetime.now().strftime('%Y%m%d')}-{len(order_rows) + 1:03d}"
        if any(r.get("批量单号") == order_no for r in order_rows):
            return False, f"批量重解析单 {order_no} 已存在，不得重复建单", None

        total_batches = preview["覆盖批次数"]
        order = {
            "id": _next_id(T_ORDER),
            "status": ORDER_OPEN, "pending": True, "abnormal": False,
            "批量单号": order_no,
            "申请来源": source,
            "差异编号": diff_no,
            "重解析原因": reason,
            "目标模板版本": preview["目标模板版本"],
            "核定模板版本号": preview["核定模板版本号"],
            "覆盖策略": coverage_strategy,
            "段数": str(len(preview["段"])),
            "批次总数": str(total_batches),
            "间隔批次": ",".join(g["批次编号"] for g in preview["间隔批次"]),
            "创建时间": _now(),
            "单结论": "",
        }
        order_rows.append(order)

        segment_rows = store.rows(T_SEGMENT)
        for index, view in enumerate(preview["段"], start=1):
            segment_rows.append({
                "id": _next_id(T_SEGMENT),
                "status": SEG_PENDING, "pending": True, "abnormal": False,
                "段编号": f"{order_no}-S{index}",
                "批量单号": order_no,
                "段内序号": index,
                "起始序号": str(view["起始序号"]),
                "截止序号": str(view["截止序号"]),
                "目标模板版本": view["目标模板版本"],
                "核定模板版本号": view["核定模板版本号"],
                "采用表达式": view["采用表达式"],
                "核定批次": ",".join(b["批次编号"] for b in view["核定批次"]),
                "受理状态": SEG_PENDING,
                "暂停序号": "",
                "受另一版影响序号": "",
                "影响来源差异": "",
                "段结论": "",
            })
            # 每个受影响批次登记一条触发原因；同一批次后续被另一版本影响时
            # 会再追加一条，因此这里允许同序号存在多条触发记录。
            for batch in view["核定批次"]:
                self._append_trigger(
                    seq=batch["序号"], source=source, order_no=order_no,
                    diff_no=diff_no, target_version=view["目标模板版本"],
                    reason=reason)
        return True, (
            f"批量重解析单 {order_no} 已建单：{len(preview['段'])} 个离散段、"
            f"{total_batches} 个批次，间隔批次 {preview['间隔批次']} 保留原送达"
        ), self.get_order(order_no)

    def _append_trigger(self, *, seq: int, source: str, order_no: str,
                        diff_no: str, target_version: str, reason: str) -> None:
        store.rows(T_TRIGGER).append({
            "id": _next_id(T_TRIGGER),
            "status": "已登记", "pending": False, "abnormal": False,
            "序号": str(seq),
            "批次编号": _batch_no(seq),
            "触发原因": reason or f"{source}触发{target_version}重解析",
            "申请来源": source,
            "来源单号": order_no,
            "来源差异编号": diff_no,
            "模板版本": target_version,
            "登记时间": _now(),
        })

    # ------------------------------------------------------------------
    # 查询：单、段、批次明细
    # ------------------------------------------------------------------
    def list_orders(self) -> list[dict[str, Any]]:
        return [self.get_order(r["批量单号"]) for r in store.rows(T_ORDER)]

    def _find_order(self, order_no: str) -> dict[str, Any] | None:
        return next(
            (r for r in store.rows(T_ORDER) if r.get("批量单号") == order_no), None)

    def _find_segment(self, segment_id: str) -> dict[str, Any] | None:
        return next(
            (r for r in store.rows(T_SEGMENT) if r.get("段编号") == segment_id), None)

    def _segments_of_order(self, order_no: str) -> list[dict[str, Any]]:
        return [
            r for r in store.rows(T_SEGMENT)
            if r.get("批量单号") == order_no
        ]

    @staticmethod
    def _csv_ints(value: Any) -> list[int]:
        return [int(part) for part in str(value or "").split(",") if str(part).strip().isdigit()]

    def _successful_confirmation(self, seq: int, target_version: str) -> dict[str, Any] | None:
        label = self._normalize_version(target_version)[0]
        for row in store.rows(T_CONFIRM):
            if (int(row.get("序号", 0)) == seq
                    and row.get("目标模板版本") == label
                    and row.get("确认结论") == "已确认发布"):
                return dict(row)
        return None

    def _segment_details(self, segment: dict[str, Any]) -> list[dict[str, Any]]:
        """逐批次生成明细：状态、表达式、产物值、确认情况、触发原因。"""
        start = int(segment["起始序号"])
        end = int(segment["截止序号"])
        version = str(segment["目标模板版本"])
        paused = set(self._csv_ints(segment.get("暂停序号")))
        blocked = set(self._csv_ints(segment.get("受另一版影响序号")))
        details: list[dict[str, Any]] = []
        for seq in range(start, end + 1):
            expr_text, product_value = self._eval(version, seq)
            confirmation = self._successful_confirmation(seq, version)
            triggers = [
                dict(r) for r in store.rows(T_TRIGGER)
                if int(r.get("序号", 0)) == seq
            ]
            if confirmation is not None and seq not in blocked:
                detail_status = DETAIL_CONFIRMED
            elif seq in blocked:
                detail_status = DETAIL_BLOCKED
            elif seq in paused:
                detail_status = DETAIL_PAUSED
            elif segment.get("受理状态") == "已领办":
                detail_status = DETAIL_RUNNING
            else:
                detail_status = DETAIL_PENDING
            # 确认失败但尚未成功的批次优先暴露为可恢复
            failed = [
                r for r in store.rows(T_CONFIRM)
                if int(r.get("序号", 0)) == seq
                and r.get("目标模板版本") == version
                and r.get("确认结论", "").startswith("失败")
            ]
            if failed and detail_status == DETAIL_RUNNING:
                detail_status = DETAIL_FAILED
            details.append({
                "序号": seq,
                "批次编号": _batch_no(seq),
                "目标模板版本": version,
                "核定模板版本号": segment.get("核定模板版本号"),
                "采用表达式": expr_text,
                "计算产物值": str(product_value),
                "明细状态": detail_status,
                "已发布值": confirmation.get("发布值", "") if confirmation else "",
                "确认时间": confirmation.get("确认时间", "") if confirmation else "",
                "触发原因": [t["触发原因"] for t in triggers],
                "触发记录数": len(triggers),
            })
        return details

    def _refresh_segment_status(self, segment: dict[str, Any]) -> str:
        details = self._segment_details(segment)
        paused = set(self._csv_ints(segment.get("暂停序号")))
        blocked = set(self._csv_ints(segment.get("受另一版影响序号")))
        confirmed = [d for d in details if d["明细状态"] == DETAIL_CONFIRMED]
        if len(confirmed) == len(details):
            status = SEG_CONFIRMED
        elif blocked:
            status = SEG_BLOCKED
        elif paused:
            status = SEG_PAUSED
        elif segment.get("受理状态") == "已领办":
            status = SEG_RUNNING
        else:
            status = SEG_PENDING
        segment["status"] = status
        segment["pending"] = status != SEG_CONFIRMED
        segment["abnormal"] = status in (SEG_BLOCKED, SEG_PAUSED)
        return status

    def _refresh_order_status(self, order_no: str) -> None:
        order = self._find_order(order_no)
        if order is None:
            return
        segments = self._segments_of_order(order_no)
        for segment in segments:
            self._refresh_segment_status(segment)
        # 中断态是显式现场保护：只有 resume_order 解除后才允许重算单状态，
        # 避免段刷新把中断单提前打开。
        if order.get("status") == ORDER_INTERRUPTED:
            return
        terminal = {SEG_CONFIRMED, SEG_BLOCKED}
        if segments and all(s["status"] in terminal for s in segments):
            order["status"] = ORDER_DONE
            order["pending"] = False
            order["单结论"] = "全部段已确认或被另一版本差异接管，批量单收口"
        else:
            order["status"] = ORDER_OPEN
            order["pending"] = True

    def get_order(self, order_no: str) -> dict[str, Any] | None:
        order = self._find_order(order_no)
        if order is None:
            return None
        segments: list[dict[str, Any]] = []
        for segment in self._segments_of_order(order_no):
            status = self._refresh_segment_status(segment)
            details = self._segment_details(segment)
            view = dict(segment)
            view["status"] = status
            view["批次明细"] = details
            view["已确认批次数"] = sum(
                1 for d in details if d["明细状态"] == DETAIL_CONFIRMED)
            view["待续做批次数"] = sum(
                1 for d in details if d["明细状态"] in
                (DETAIL_RUNNING, DETAIL_PENDING, DETAIL_FAILED, DETAIL_PAUSED))
            segments.append(view)
        self._refresh_order_status(order_no)
        result = dict(order)
        result["段明细"] = segments
        result["间隔批次列表"] = [
            part.strip() for part in str(order.get("间隔批次") or "").split(",")
            if part.strip()
        ]
        return result

    # ------------------------------------------------------------------
    # 段流转：领办、暂停/恢复出件、逐批次确认
    # ------------------------------------------------------------------
    def claim_segment(self, segment_id: str) -> tuple[bool, str, dict[str, Any] | None]:
        """领办未受理段；中断恢复后未完段仍可继续领办续做。"""
        segment = self._find_segment(segment_id)
        if segment is None:
            return False, f"重解析段 {segment_id} 不存在", None
        order = self._find_order(str(segment["批量单号"]))
        if order and order.get("status") == ORDER_INTERRUPTED:
            return False, (
                f"批量单 {order['批量单号']} 已中断，需先恢复批量单才能领办段"
            ), None
        if segment.get("受理状态") == "已领办":
            return False, f"段 {segment_id} 已被领办，仍在续做中", None
        segment["受理状态"] = "已领办"
        self._refresh_segment_status(segment)
        return True, f"段 {segment_id} 已领办，可逐批次续做", self.get_order(
            str(segment["批量单号"]))

    def pause_output(self, segment_id: str, seq: int) -> tuple[bool, str, dict[str, Any] | None]:
        """暂停指定批次的 v2 出件，产物保留但不得确认发布。"""
        segment = self._find_segment(segment_id)
        if segment is None:
            return False, f"重解析段 {segment_id} 不存在", None
        start, end = int(segment["起始序号"]), int(segment["截止序号"])
        if not (start <= seq <= end):
            return False, f"批次序号 {seq} 不在段 [{start}, {end}] 内", None
        if self._successful_confirmation(seq, str(segment["目标模板版本"])) is not None:
            return False, (
                f"批次 {_batch_no(seq)} 已确认发布，同批同版本只认一次确认，不能再暂停"
            ), None
        if seq in set(self._csv_ints(segment.get("受另一版影响序号"))):
            return False, (
                f"批次 {_batch_no(seq)} 已受另一模板版本差异接管，本版本段不能暂停"
            ), None
        paused = set(self._csv_ints(segment.get("暂停序号")))
        if seq in paused:
            return False, f"批次 {_batch_no(seq)} 已处于暂停状态，无需重复暂停", None
        paused.add(seq)
        segment["暂停序号"] = ",".join(str(i) for i in sorted(paused))
        self._refresh_segment_status(segment)
        return True, (
            f"段 {segment_id} 批次 {_batch_no(seq)} 已暂停出件，"
            f"产物等待确认，期间不得发布"
        ), self.get_order(str(segment["批量单号"]))

    def resume_output(self, segment_id: str, seq: int) -> tuple[bool, str, dict[str, Any] | None]:
        """恢复暂停批次的出件，恢复后可继续确认。"""
        segment = self._find_segment(segment_id)
        if segment is None:
            return False, f"重解析段 {segment_id} 不存在", None
        paused = set(self._csv_ints(segment.get("暂停序号")))
        if seq not in paused:
            return False, f"批次序号 {seq} 当前未暂停，无需恢复", None
        paused.discard(seq)
        segment["暂停序号"] = ",".join(str(i) for i in sorted(paused))
        self._refresh_segment_status(segment)
        return True, f"批次 {_batch_no(seq)} 已恢复出件，可继续确认", self.get_order(
            str(segment["批量单号"]))

    def confirm_segment(
        self, segment_id: str, seq: int, *, deliver_ok: bool = True, note: str = "",
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """逐批次确认。

        - 同批同目标版本只认一次成功确认，重复请求幂等返回既有台账；
        - 暂停出件、批量单中断时拒绝确认；
        - deliver_ok=False 时登记失败结论，批次回到待续做，可随后恢复续做；
        - 成功确认另写重解析送达历史，原批次送达值保持历史值不被覆盖。
        """
        segment = self._find_segment(segment_id)
        if segment is None:
            return False, f"重解析段 {segment_id} 不存在", None
        order_no = str(segment["批量单号"])
        order = self._find_order(order_no)
        start, end = int(segment["起始序号"]), int(segment["截止序号"])
        if not (start <= seq <= end):
            return False, f"批次序号 {seq} 不在段 [{start}, {end}] 内", None
        if order and order.get("status") == ORDER_INTERRUPTED:
            return False, f"批量单 {order_no} 处于中断状态，需先恢复才能确认", None
        if seq in set(self._csv_ints(segment.get("暂停序号"))):
            return False, (
                f"批次 {_batch_no(seq)} 已暂停出件，需先恢复出件才能确认"
            ), None
        if seq in set(self._csv_ints(segment.get("受另一版影响序号"))):
            return False, (
                f"批次 {_batch_no(seq)} 已受另一模板版本差异影响，"
                f"本版本段不得再确认，请到追加差异单续做"
            ), None

        version = str(segment["目标模板版本"])
        expr_text, product_value = self._eval(version, seq)
        existing = self._successful_confirmation(seq, version)
        if existing is not None:
            # 同批同目标版本只认一次确认：幂等返回，不重复写送达与台账
            return True, (
                f"批次 {_batch_no(seq)} 的 {version} 确认已存在（{existing['确认时间']}），"
                f"同批同目标版本只认一次确认"
            ), self.get_order(order_no)

        if segment.get("受理状态") != "已领办":
            segment["受理状态"] = "已领办"

        if not deliver_ok:
            failure = {
                "id": _next_id(T_CONFIRM),
                "status": "确认失败", "pending": True, "abnormal": True,
                "序号": str(seq), "批次编号": _batch_no(seq),
                "目标模板版本": version,
                "核定模板版本号": segment.get("核定模板版本号"),
                "批量单号": order_no, "段编号": segment_id,
                "采用表达式": expr_text, "产物值": str(product_value),
                "发布值": "", "确认时间": _now(),
                "确认结论": f"失败待续做：{note or '出件失败，保留未完区间'}",
            }
            store.rows(T_CONFIRM).append(failure)
            segment["段结论"] = f"批次 {_batch_no(seq)} 确认失败，可从未完区间恢复"
            self._refresh_segment_status(segment)
            self._sync_diff_ledger(order_no, seq, success=False, note=note)
            return False, failure["确认结论"], self.get_order(order_no)

        confirmation = {
            "id": _next_id(T_CONFIRM),
            "status": "已确认", "pending": False, "abnormal": False,
            "序号": str(seq), "批次编号": _batch_no(seq),
            "目标模板版本": version,
            "核定模板版本号": segment.get("核定模板版本号"),
            "批量单号": order_no, "段编号": segment_id,
            "采用表达式": expr_text, "产物值": str(product_value),
            "发布值": str(product_value), "确认时间": _now(),
            "确认结论": "已确认发布",
            "备注": note,
        }
        store.rows(T_CONFIRM).append(confirmation)
        store.rows(T_DELIVERY).append({
            "id": _next_id(T_DELIVERY),
            "status": "已发布", "pending": False, "abnormal": False,
            "序号": str(seq), "批次编号": _batch_no(seq),
            "来源单号": order_no, "来源段": segment_id,
            "模板版本": version, "采用表达式": expr_text,
            "发布值": str(product_value), "送达时间": confirmation["确认时间"],
            "是否当前发布": "是",
        })
        # 原送达值不动，只在目录上登记最新重解析发布；历史值仍保留在原送达值列
        catalog = next(
            (r for r in store.rows(T_CATALOG) if int(r.get("序号", 0)) == seq), None)
        if catalog is not None:
            catalog["最新重解析值"] = str(product_value)
            catalog["最新发布版本"] = version
            catalog["status"] = "重解析已发布"
        segment["段结论"] = f"批次 {_batch_no(seq)} 已按 {version} 确认发布 {product_value}"
        self._refresh_segment_status(segment)
        self._refresh_order_status(order_no)
        self._sync_diff_ledger(order_no, seq, success=True, note=note)
        return True, (
            f"批次 {_batch_no(seq)} 已按 {version} 确认发布，产物值 {product_value}，"
            f"原送达值 {CATALOG_BASE_VALUE} 保留为历史值"
        ), self.get_order(order_no)

    # ------------------------------------------------------------------
    # 批量单中断 / 恢复：未完段保留现场，恢复后继续逐批次续做
    # ------------------------------------------------------------------
    def interrupt_order(self, order_no: str, reason: str) -> tuple[bool, str, dict[str, Any] | None]:
        order = self._find_order(order_no)
        if order is None:
            return False, f"批量重解析单 {order_no} 不存在", None
        if order.get("status") == ORDER_DONE:
            return False, f"批量单 {order_no} 已收口，不能中断", None
        if order.get("status") == ORDER_INTERRUPTED:
            return False, f"批量单 {order_no} 已处于中断状态", None
        order["status"] = ORDER_INTERRUPTED
        order["pending"] = True
        order["abnormal"] = True
        order["单结论"] = f"执行中断：{reason}；未完段保留现场，可恢复续做"
        return True, order["单结论"], self.get_order(order_no)

    def resume_order(self, order_no: str) -> tuple[bool, str, dict[str, Any] | None]:
        order = self._find_order(order_no)
        if order is None:
            return False, f"批量重解析单 {order_no} 不存在", None
        if order.get("status") != ORDER_INTERRUPTED:
            return False, f"批量单 {order_no} 未中断，无需恢复", None
        order["status"] = ORDER_OPEN
        order["abnormal"] = False
        order["单结论"] = "中断已恢复，未完段可继续领办续做"
        # 先解除中断态再重算，刷新函数对中断单会保持现场，不能带中断态调用
        self._refresh_order_status(order_no)
        unfinished = [
            s["段编号"] for s in self._segments_of_order(order_no)
            if s["status"] not in (SEG_CONFIRMED, SEG_BLOCKED)
        ]
        return True, (
            f"批量单 {order_no} 已恢复，未完段 {unfinished} 可继续执行"
        ), self.get_order(order_no)

    # ------------------------------------------------------------------
    # 模板差异追加申请：离散影响序号逐段建单，原单重叠段标记受另一版影响
    # ------------------------------------------------------------------
    def apply_template_diff(
        self, *, diff_no: str, old_version: str, new_version: str,
        affected_seqs: list[int], reason: str = "", coverage_strategy: str = "旧投递保留",
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """应用一份迟到的模板差异。

        影响序号逐个建为独立离散段（如 12 与 20），绝不把中间批次擦除间隔
        合并成大跨度；原单中同序号的未完段标记为“受另一版影响”。
        """
        normalized = self._normalize_version(new_version)
        if normalized is None:
            return False, f"差异目标版本 {new_version} 未登记表达式方案", None
        label, version_no, expr_text, _fn = normalized
        if not affected_seqs:
            return False, "差异未声明受影响批次序号，无法追加申请", None

        seqs = sorted(set(int(s) for s in affected_seqs))
        if any(not (CATALOG_MIN <= s <= CATALOG_MAX) for s in seqs):
            return False, f"影响序号超出目录范围 [{CATALOG_MIN}, {CATALOG_MAX}]", None

        # 1. 原单中落在影响序号上的未完批次：标记受另一版影响，保留两份触发原因
        for segment in store.rows(T_SEGMENT):
            start, end = int(segment["起始序号"]), int(segment["截止序号"])
            hit = [s for s in seqs if start <= s <= end]
            if not hit:
                continue
            blocked = set(self._csv_ints(segment.get("受另一版影响序号")))
            blocked.update(hit)
            segment["受另一版影响序号"] = ",".join(str(i) for i in sorted(blocked))
            segment["影响来源差异"] = diff_no
            # 受影响批次若还在暂停等待，解除暂停并注明改由新版本接管
            paused = set(self._csv_ints(segment.get("暂停序号"))) - blocked
            segment["暂停序号"] = ",".join(str(i) for i in sorted(paused))
            segment["段结论"] = (
                f"批次 {[ _batch_no(s) for s in hit ]} 受差异 {diff_no} "
                f"（{old_version}→{label}）影响，本版本段停止确认，转追加单续做"
            )
            self._refresh_segment_status(segment)

        # 2. 追加单：每个影响序号一个独立段，间隔批次不并入
        segments = [{"start": s, "end": s} for s in seqs]
        full_reason = reason or (
            f"模板差异 {diff_no}：{old_version}→{version_no}，"
            f"影响批次 {[ _batch_no(s) for s in seqs ]}"
        )
        ok, message, order = self.submit_application(
            reason=full_reason, target_version=label,
            coverage_strategy=coverage_strategy, segments=segments,
            source=f"模板差异:{diff_no}", diff_no=diff_no)
        if not ok or order is None:
            return False, message, None

        # 3. 差异台账：登记实际处理版本与受影响批次，结论随确认持续同步
        store.rows(T_LEDGER).append({
            "id": _next_id(T_LEDGER),
            "status": "待执行", "pending": True, "abnormal": False,
            "差异编号": diff_no,
            "旧模板版本": old_version,
            "新模板版本": label,
            "核定模板版本号": version_no,
            "采用表达式": expr_text,
            "影响序号": ",".join(str(s) for s in seqs),
            "实际受影响批次": ",".join(_batch_no(s) for s in seqs),
            "来源批量单号": order["批量单号"],
            "完成结论": "追加申请已建单，等待逐批次确认",
            "同步时间": _now(),
        })
        for seq in seqs:
            self._refresh_order_status_of_seq(seq)
        return True, (
            f"差异 {diff_no} 已追加申请：批量单 {order['批量单号']} 含 {len(segments)} 个"
            f"离散段 {[ _batch_no(s) for s in seqs ]}，中间未受影响批次保留原送达；"
            f"原单重叠段已标记受另一版影响"
        ), order

    def _refresh_order_status_of_seq(self, seq: int) -> None:
        touched = {
            s["批量单号"] for s in store.rows(T_SEGMENT)
            if int(s["起始序号"]) <= seq <= int(s["截止序号"])
        }
        for order_no in touched:
            self._refresh_order_status(order_no)

    def _sync_diff_ledger(self, order_no: str, seq: int, *, success: bool,
                          note: str) -> None:
        """把批量单实际完成结论同步回差异台账。"""
        order = self._find_order(order_no)
        if order is None or not order.get("差异编号"):
            return
        diff_no = str(order["差异编号"])
        ledger = next(
            (r for r in store.rows(T_LEDGER) if r.get("差异编号") == diff_no), None)
        if ledger is None:
            return
        affected = self._csv_ints(ledger.get("影响序号"))
        confirmed = [
            int(r["序号"]) for r in store.rows(T_CONFIRM)
            if r.get("确认结论") == "已确认发布"
            and r.get("目标模板版本") == order.get("目标模板版本")
            and int(r.get("序号", 0)) in affected
        ]
        finished = sorted(set(confirmed))
        if len(finished) == len(affected):
            ledger["status"] = "已同步完成"
            ledger["pending"] = False
            ledger["abnormal"] = False
        elif success:
            ledger["status"] = "部分完成"
            ledger["pending"] = True
        else:
            ledger["status"] = "失败待续做"
            ledger["pending"] = True
            ledger["abnormal"] = True
        ledger["实际处理版本"] = order.get("核定模板版本号")
        ledger["已确认批次"] = ",".join(_batch_no(s) for s in finished)
        ledger["完成结论"] = (
            f"已确认 {len(finished)}/{len(affected)} 个批次"
            if success else f"批次 {_batch_no(seq)} 失败：{note}，可从未完区间恢复"
        )
        ledger["同步时间"] = _now()

    def list_diff_ledger(self) -> list[dict[str, Any]]:
        return [dict(r) for r in store.rows(T_LEDGER)]

    def list_triggers(self, seq: int | None = None) -> list[dict[str, Any]]:
        rows = store.rows(T_TRIGGER)
        if seq is not None:
            rows = [r for r in rows if int(r.get("序号", 0)) == seq]
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # 并排对照：原单与差异追加单逐批次核对实际发布版本与值
    # ------------------------------------------------------------------
    def compare_orders(self, order_nos: list[str]) -> tuple[bool, str, dict[str, Any] | None]:
        orders = [self.get_order(no) for no in order_nos]
        if any(o is None for o in orders):
            missing = [no for no, o in zip(order_nos, orders) if o is None]
            return False, f"批量单 {missing} 不存在，无法对照", None
        # 收集所有单覆盖到的序号
        seq_set: set[int] = set()
        for order in orders:
            for segment in order["段明细"]:
                seq_set.update(range(int(segment["起始序号"]),
                                     int(segment["截止序号"]) + 1))
        version_views: dict[int, dict[str, Any]] = {}
        for order in orders:
            for segment in order["段明细"]:
                version = str(segment["目标模板版本"])
                for detail in segment["批次明细"]:
                    seq = detail["序号"]
                    view = version_views.setdefault(seq, {})
                    view[version] = {
                        "批量单号": order["批量单号"],
                        "段编号": segment["段编号"],
                        "表达式": detail["采用表达式"],
                        "计算产物值": detail["计算产物值"],
                        "明细状态": detail["明细状态"],
                        "已发布值": detail["已发布值"],
                        "确认时间": detail["确认时间"],
                    }
        self.ensure_catalog()
        catalog = {int(r["序号"]): r for r in store.rows(T_CATALOG)}
        batch_compare: list[dict[str, Any]] = []
        for seq in sorted(seq_set):
            cat = catalog.get(seq, {})
            per_version = version_views.get(seq, {})
            published = [
                (version, view) for version, view in per_version.items()
                if view["明细状态"] == DETAIL_CONFIRMED and view["已发布值"]
            ]
            published.sort(key=lambda item: item[1]["确认时间"])
            current = published[-1] if published else None
            batch_compare.append({
                "序号": seq,
                "批次编号": _batch_no(seq),
                "原送达值": cat.get("原送达值", str(CATALOG_BASE_VALUE)),
                "各版本情况": per_version,
                "实际发布版本": current[0] if current else "",
                "实际发布值": current[1]["已发布值"] if current else "",
                "是否保留原送达": "是" if current is None else "否（历史值仍留存）",
            })
        # 间隔批次：所有单据都未覆盖、但落在对照跨度内的批次
        lowest = min(seq_set)
        highest = max(seq_set)
        gap_rows = [
            {
                "序号": seq, "批次编号": _batch_no(seq),
                "原送达值": catalog[seq]["原送达值"],
                "说明": "未受任何重解析段影响，仍使用原送达",
            }
            for seq in range(lowest, highest + 1)
            if seq not in seq_set
        ]
        triggers = {
            seq: [dict(r) for r in store.rows(T_TRIGGER) if int(r.get("序号", 0)) == seq]
            for seq in sorted(seq_set)
        }
        return True, f"已并排对照 {len(orders)} 份单据、{len(seq_set)} 个批次", {
            "单据": [
                {
                    "批量单号": o["批量单号"],
                    "申请来源": o["申请来源"],
                    "目标模板版本": o["目标模板版本"],
                    "核定模板版本号": o["核定模板版本号"],
                    "status": o["status"],
                    "段数": o["段数"],
                    "间隔批次列表": o["间隔批次列表"],
                }
                for o in orders
            ],
            "批次对照": batch_compare,
            "间隔批次": gap_rows,
            "触发原因对照": triggers,
        }

    def delivery_history(self, seq: int) -> list[dict[str, Any]]:
        """输出某批次全部重解析送达历史，证明原批历史值与多次触发都留存。"""
        return [
            dict(r) for r in store.rows(T_DELIVERY)
            if int(r.get("序号", 0)) == seq
        ]


# 单例，路由层直接引用
batch_reparse_service = BatchReparseService()
