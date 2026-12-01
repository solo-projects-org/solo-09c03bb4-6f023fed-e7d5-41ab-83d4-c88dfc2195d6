"""Domain logic: validation, weighted-yield calculation and atomic publishing.

业务规则
========
1. 基准月权重：型号 m 的权重 = 基准月两条产线该型号检验数之和
   ``w_m = inspected_A(m) + inspected_B(m)``。
2. 比较某月 t 时，仅保留满足以下条件的型号：
   a. 基准权重 ``w_m > 0``；
   b. 当月两条产线都有该型号的检验（报送存在且检验数 > 0）。
3. 两线对入选型号使用同一组归一化权重：
   ``p_m = w_m / Σ_included w_j``，
   加权良率 ``yield_line = Σ p_m × qualified_line,m / inspected_line,m``。
4. 覆盖率 = 入选型号基准权重之和 / 全部基准权重之和；零覆盖 => 无法比较。
5. 每次“发布”在一个事务内完成：批量更正报数（upsert）+ 全量重算 +
   版本指针切换，任一步失败则整体回滚，沿用原数据与原结果。
6. 基准月报数更正后重新发布，所有已发布月份都会按新权重重算；
   重算提交前，查询仍读到上一版结果。
7. 底账接管：一条报数（产线 x 月份 x 型号）可被检验批次底账接管。
   首次接管时，粘贴的批次明细两项合计必须与生效中该报数的检验/合格
   计数完全相等，否则接管失败、原数据不变。接管在同一事务内登记并
   发布新版本。
8. 接管后该报数的汇总只能由底账驱动：按批号 upsert 补录/更正批次，
   未改动的批次照常计入；报数汇总取全部批次合计，底账、报数与良率
   结果在同一事务内一起生效，失败整体回滚。
9. 已接管报数拒绝普通更正：网页表单、JSON API、CLI 的普通批量发布
   只要涉及任一已接管报数，整批退回（事务回滚），不影响其他报数的
   正常更正发布。
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any, Iterable

from .db import write_transaction

MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
LINE_CODES = ("A", "B")


class ValidationError(ValueError):
    """输入数据不合法；调用方映射为 HTTP 400。"""


# ---------------------------------------------------------------------------
# 输入校验
# ---------------------------------------------------------------------------

def _as_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        # 允许数字字符串（表单场景）
        if isinstance(value, str) and re.fullmatch(r"\d+", value.strip()):
            return int(value.strip())
        raise ValidationError(f"字段 {field} 必须是非负整数，收到: {value!r}")
    return value


def validate_records(records: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """校验一批报送记录，返回规范化后的列表。"""
    clean: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for idx, raw in enumerate(records):
        prefix = f"第 {idx + 1} 条记录"
        missing = [k for k in ("line_code", "month", "model", "inspected", "qualified") if k not in raw]
        if missing:
            raise ValidationError(f"{prefix} 缺少字段: {', '.join(missing)}")

        line_code = str(raw["line_code"]).strip()
        if line_code not in LINE_CODES:
            raise ValidationError(f"{prefix} 产线编号非法: {line_code!r}（仅支持 A / B）")

        month = str(raw["month"]).strip()
        if not MONTH_RE.fullmatch(month):
            raise ValidationError(f"{prefix} 月份格式应为 YYYY-MM: {month!r}")

        model = str(raw["model"]).strip()
        if not model:
            raise ValidationError(f"{prefix} 型号不能为空")

        inspected = _as_int(raw["inspected"], "inspected")
        qualified = _as_int(raw["qualified"], "qualified")
        if inspected < 0 or qualified < 0:
            raise ValidationError(f"{prefix} 检验数/合格数不能为负")
        if qualified > inspected:
            raise ValidationError(
                f"{prefix} 合格数({qualified})不能大于检验数({inspected})："
                f"{line_code} {month} {model}"
            )

        key = (line_code, month, model)
        if key in seen:
            raise ValidationError(f"{prefix} 与批次内另一条记录重复: {key}")
        seen.add(key)
        clean.append(
            {"line_code": line_code, "month": month, "model": model,
             "inspected": inspected, "qualified": qualified}
        )
    return clean


# ---------------------------------------------------------------------------
# 检验批次底账校验
# ---------------------------------------------------------------------------

def validate_batches(batches: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """校验同一报数下的检验批次明细，批号在该报数内必须唯一。"""
    if not isinstance(batches, list):
        raise ValidationError("批次明细必须是 JSON 数组")
    clean: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, raw in enumerate(batches):
        prefix = f"第 {idx + 1} 个批次"
        if not isinstance(raw, dict):
            raise ValidationError(f"{prefix} 必须是 JSON 对象")
        missing = [k for k in ("batch_no", "inspected", "qualified") if k not in raw]
        if missing:
            raise ValidationError(f"{prefix} 缺少字段: {', '.join(missing)}")

        batch_no = str(raw["batch_no"]).strip()
        if not batch_no:
            raise ValidationError(f"{prefix} 批号不能为空")
        if batch_no in seen:
            raise ValidationError(f"批号 {batch_no!r} 在该报数明细中重复，批号必须唯一")
        seen.add(batch_no)

        inspected = _as_int(raw["inspected"], "inspected")
        qualified = _as_int(raw["qualified"], "qualified")
        if inspected < 0 or qualified < 0:
            raise ValidationError(f"{prefix}（批号 {batch_no}）检验数/合格数不能为负")
        if qualified > inspected:
            raise ValidationError(
                f"{prefix}（批号 {batch_no}）合格数({qualified})不能大于检验数({inspected})"
            )
        clean.append(
            {"batch_no": batch_no, "inspected": inspected, "qualified": qualified}
        )
    return clean


# ---------------------------------------------------------------------------
# 报数写入（仅在发布事务内调用）
# ---------------------------------------------------------------------------

def upsert_reports(conn: sqlite3.Connection, records: list[dict[str, Any]]) -> int:
    for rec in records:
        conn.execute("INSERT OR IGNORE INTO models(model) VALUES (?)", (rec["model"],))
        conn.execute(
            """
            INSERT INTO reports(line_code, month, model, inspected, qualified, updated_at)
            VALUES (:line_code, :month, :model, :inspected, :qualified, datetime('now'))
            ON CONFLICT(line_code, month, model) DO UPDATE SET
                inspected  = excluded.inspected,
                qualified  = excluded.qualified,
                updated_at = datetime('now')
            """,
            rec,
        )
    return len(records)


# ---------------------------------------------------------------------------
# 基准月
# ---------------------------------------------------------------------------

def get_baseline_month(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT month FROM baseline WHERE id = 1").fetchone()
    return row["month"] if row else None


def _set_baseline_month(conn: sqlite3.Connection, month: str) -> None:
    if not MONTH_RE.fullmatch(month):
        raise ValidationError(f"基准月份格式应为 YYYY-MM: {month!r}")
    conn.execute(
        "INSERT INTO baseline(id, month) VALUES (1, ?) "
        "ON CONFLICT(id) DO UPDATE SET month = excluded.month",
        (month,),
    )


# ---------------------------------------------------------------------------
# 加权良率计算（纯读操作，在发布事务内执行）
# ---------------------------------------------------------------------------

def _baseline_weights(conn: sqlite3.Connection, baseline_month: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT model, SUM(inspected) AS w FROM reports WHERE month = ? GROUP BY model",
        (baseline_month,),
    ).fetchall()
    return {r["model"]: r["w"] for r in rows}


def _month_rows(conn: sqlite3.Connection, month: str) -> dict[tuple[str, str], sqlite3.Row]:
    rows = conn.execute(
        "SELECT line_code, model, inspected, qualified FROM reports WHERE month = ?",
        (month,),
    ).fetchall()
    return {(r["line_code"], r["model"]): r for r in rows}


def compute_all(conn: sqlite3.Connection, baseline_month: str) -> dict[str, dict[str, Any]]:
    """对报数中出现的每个月份（含基准月）计算一版完整结果。"""
    weights = _baseline_weights(conn, baseline_month)
    baseline_total = sum(weights.values())

    months = [r["month"] for r in conn.execute(
        "SELECT DISTINCT month FROM reports ORDER BY month"
    ).fetchall()]

    results: dict[str, dict[str, Any]] = {}
    for month in months:
        month_data = _month_rows(conn, month)
        month_models = {m for (_line, m) in month_data.keys()}
        all_models = sorted(set(weights) | month_models)

        included: list[str] = []
        details: list[dict[str, Any]] = []

        for model in all_models:
            w = weights.get(model, 0)
            row_a = month_data.get(("A", model))
            row_b = month_data.get(("B", model))
            reason = ""
            if w <= 0:
                reason = "基准月两线合计检验数为零（权重为 0），按规则排除"
            elif row_a is None or row_b is None:
                missing = [c for c, r in (("A", row_a), ("B", row_b)) if r is None]
                reason = f"当月产线 {'/'.join(missing)} 无该型号报送，两线未同时有检验"
            elif row_a["inspected"] <= 0 or row_b["inspected"] <= 0:
                reason = "当月某条产线该型号检验数为 0，无法计算良率"
            if not reason:
                included.append(model)

            for line_code, row in (("A", row_a), ("B", row_b)):
                inspected = row["inspected"] if row is not None else None
                qualified = row["qualified"] if row is not None else None
                model_yield = (qualified / inspected) if inspected else None
                details.append({
                    "month": month, "model": model, "line_code": line_code,
                    "baseline_weight": w, "included": 0 if reason else 1,
                    "exclude_reason": reason, "norm_weight": 0.0,
                    "inspected": inspected, "qualified": qualified,
                    "model_yield": model_yield,
                })

        covered_weight = sum(weights[m] for m in included)
        comparable = baseline_total > 0 and bool(included)
        coverage = (covered_weight / baseline_total) if baseline_total > 0 else 0.0

        line_yields: dict[str, float | None] = {}
        if comparable:
            for line_code in LINE_CODES:
                acc = 0.0
                for model in included:
                    row = month_data[(line_code, model)]
                    p = weights[model] / covered_weight
                    acc += p * (row["qualified"] / row["inspected"])
                    # 归一化权重记录到明细（两线相同）
                line_yields[line_code] = acc
            for d in details:
                if d["included"]:
                    d["norm_weight"] = weights[d["model"]] / covered_weight
        else:
            for line_code in LINE_CODES:
                line_yields[line_code] = None

        results[month] = {
            "month": month,
            "baseline_total": baseline_total,
            "covered_weight": covered_weight,
            "coverage": coverage,
            "comparable": comparable,
            "line_yields": line_yields,
            "included_models": included,
            "details": details,
        }
    return results


# ---------------------------------------------------------------------------
# 原子发布：更正 + 重算 + 版本切换
# ---------------------------------------------------------------------------

def _assert_reports_not_taken_over(
    conn: sqlite3.Connection, records: list[dict[str, Any]]
) -> None:
    """普通批量更正不得触及已被底账接管的报数；命中即整批退回。"""
    for rec in records:
        row = conn.execute(
            "SELECT 1 FROM report_takeovers"
            " WHERE line_code = ? AND month = ? AND model = ?",
            (rec["line_code"], rec["month"], rec["model"]),
        ).fetchone()
        if row is not None:
            raise ValidationError(
                f"报数 {rec['line_code']} 线 {rec['month']} {rec['model']} "
                "已被检验批次底账接管，不能直接更正；请通过底账按批号补录/更正，"
                "本次发布整批退回"
            )


def _store_version(
    conn: sqlite3.Connection,
    baseline_month: str,
    results: dict[str, dict[str, Any]],
    note: str,
) -> int:
    """把重算结果写入不可变版本表并原子切换当前版本指针，返回新版本号。"""
    cur = conn.execute(
        "INSERT INTO result_versions(baseline_month, note) VALUES (?, ?)",
        (baseline_month, note),
    )
    version_id = cur.lastrowid

    for month, r in results.items():
        conn.execute(
            "INSERT INTO monthly_results(version_id, month, coverage, baseline_total,"
            " covered_weight, comparable) VALUES (?, ?, ?, ?, ?, ?)",
            (version_id, month, r["coverage"], r["baseline_total"],
             r["covered_weight"], 1 if r["comparable"] else 0),
        )
        for line_code in LINE_CODES:
            conn.execute(
                "INSERT INTO line_results(version_id, month, line_code, weighted_yield)"
                " VALUES (?, ?, ?, ?)",
                (version_id, month, line_code, r["line_yields"][line_code]),
            )
        for d in r["details"]:
            conn.execute(
                "INSERT INTO result_model_details(version_id, month, model, line_code,"
                " baseline_weight, included, exclude_reason, norm_weight, inspected,"
                " qualified, model_yield) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (version_id, d["month"], d["model"], d["line_code"],
                 d["baseline_weight"], d["included"], d["exclude_reason"],
                 d["norm_weight"], d["inspected"], d["qualified"], d["model_yield"]),
            )

    # 旧版本下线、指针切换到新版本（同一事务，对外原子可见）
    conn.execute(
        "UPDATE result_versions SET is_current = 0 WHERE version_id <> ?",
        (version_id,),
    )
    conn.execute(
        "UPDATE result_versions SET is_current = 1 WHERE version_id = ?",
        (version_id,),
    )
    conn.execute(
        "INSERT INTO current_version(id, version_id) VALUES (1, ?) "
        "ON CONFLICT(id) DO UPDATE SET version_id = excluded.version_id",
        (version_id,),
    )
    return version_id


def publish(
    conn: sqlite3.Connection,
    records: Iterable[dict[str, Any]] | None = None,
    *,
    baseline_month: str | None = None,
    note: str = "",
) -> int:
    """在单个事务内完成报数更正、重算、版本发布，返回新版本号。

    任何校验/写入/计算错误都会抛异常并回滚，旧数据与旧结果保持不变。
    已被底账接管的报数不允许通过本入口更正，命中即整批退回。
    """
    clean = validate_records(records or [])
    if baseline_month is not None and not MONTH_RE.fullmatch(baseline_month):
        raise ValidationError(f"基准月份格式应为 YYYY-MM: {baseline_month!r}")

    with write_transaction(conn):
        if baseline_month is not None:
            _set_baseline_month(conn, baseline_month)
        current_baseline = get_baseline_month(conn)
        if current_baseline is None:
            raise ValidationError("尚未设置基准月，请先指定基准月再发布")

        # 接管拦截必须在事务内判断：写操作被进程锁串行化，
        # 检查与写入之间不会有其他写事务插入接管登记。
        _assert_reports_not_taken_over(conn, clean)

        upsert_reports(conn, clean)
        results = compute_all(conn, current_baseline)
        return _store_version(conn, current_baseline, results, note)


# ---------------------------------------------------------------------------
# 底账接管与按批号更正
# ---------------------------------------------------------------------------

def _validate_report_target(line_code: str, month: str, model: str) -> tuple[str, str, str]:
    line_code = str(line_code).strip()
    if line_code not in LINE_CODES:
        raise ValidationError(f"产线编号非法: {line_code!r}（仅支持 A / B）")
    month = str(month).strip()
    if not MONTH_RE.fullmatch(month):
        raise ValidationError(f"月份格式应为 YYYY-MM: {month!r}")
    model = str(model).strip()
    if not model:
        raise ValidationError("型号不能为空")
    return line_code, month, model


def is_taken_over(conn: sqlite3.Connection, line_code: str, month: str, model: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM report_takeovers WHERE line_code = ? AND month = ? AND model = ?",
        (line_code, month, model),
    ).fetchone() is not None


def take_over_report(
    conn: sqlite3.Connection,
    line_code: str,
    month: str,
    model: str,
    batches: Iterable[dict[str, Any]],
    note: str = "",
) -> int:
    """首次接管一条报数：登记底账并发布新版本，返回新版本号。

    明细的检验数、合格数合计必须与生效中该报数的两项计数完全相等，
    且批号在该报数内唯一；任何不满足都抛 ValidationError，事务回滚，
    原底账（不存在）、原报数与原结果保持不变。
    """
    line_code, month, model = _validate_report_target(line_code, month, model)
    clean_batches = validate_batches(batches)

    with write_transaction(conn):
        current_baseline = get_baseline_month(conn)
        if current_baseline is None:
            raise ValidationError("尚未设置基准月，请先发布并设置基准月后再接管")

        report = conn.execute(
            "SELECT inspected, qualified FROM reports"
            " WHERE line_code = ? AND month = ? AND model = ?",
            (line_code, month, model),
        ).fetchone()
        if report is None:
            raise ValidationError(
                f"报数不存在，无法接管：{line_code} 线 {month} {model}（请先发布该报数）"
            )
        if is_taken_over(conn, line_code, month, model):
            raise ValidationError(
                f"报数 {line_code} 线 {month} {model} 已被接管，不能重复接管；"
                "请直接按批号补录/更正"
            )

        sum_inspected = sum(b["inspected"] for b in clean_batches)
        sum_qualified = sum(b["qualified"] for b in clean_batches)
        if sum_inspected != report["inspected"] or sum_qualified != report["qualified"]:
            raise ValidationError(
                "首次接管失败：明细合计与生效中报数不一致，"
                f"明细合计 检验={sum_inspected}/合格={sum_qualified}，"
                f"生效报数 检验={report['inspected']}/合格={report['qualified']}；"
                "本次接管整批退回，沿用原数据"
            )

        conn.execute(
            "INSERT INTO report_takeovers(line_code, month, model, takeover_note)"
            " VALUES (?, ?, ?, ?)",
            (line_code, month, model, note),
        )
        for b in clean_batches:
            conn.execute(
                "INSERT INTO inspection_batches"
                "(line_code, month, model, batch_no, inspected, qualified, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, datetime('now'))",
                (line_code, month, model, b["batch_no"], b["inspected"], b["qualified"]),
            )

        results = compute_all(conn, current_baseline)
        return _store_version(
            conn, current_baseline, results,
            note or f"底账接管：{line_code} 线 {month} {model}（{len(clean_batches)} 个批次）",
        )


def correct_batches(
    conn: sqlite3.Connection,
    line_code: str,
    month: str,
    model: str,
    batches: Iterable[dict[str, Any]],
    note: str = "",
) -> int:
    """对已接管报数按批号补录/更正批次并发布新版本，返回新版本号。

    提交的批号做 upsert（存在则更正、不存在则补录），未提交的批次
    照常计入；报数汇总重算为全部批次合计，底账、报数与良率结果在
    同一事务内一起生效，失败整体回滚沿用原数据。
    """
    line_code, month, model = _validate_report_target(line_code, month, model)
    clean_batches = validate_batches(batches)

    with write_transaction(conn):
        current_baseline = get_baseline_month(conn)
        if current_baseline is None:
            raise ValidationError("尚未设置基准月，请先发布并设置基准月")
        if not is_taken_over(conn, line_code, month, model):
            raise ValidationError(
                f"报数 {line_code} 线 {month} {model} 尚未接管，"
                "不能按批号更正；请先在报数页发起接管"
            )

        for b in clean_batches:
            conn.execute(
                """
                INSERT INTO inspection_batches
                    (line_code, month, model, batch_no, inspected, qualified, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT(line_code, month, model, batch_no) DO UPDATE SET
                    inspected  = excluded.inspected,
                    qualified  = excluded.qualified,
                    updated_at = datetime('now')
                """,
                (line_code, month, model, b["batch_no"], b["inspected"], b["qualified"]),
            )

        total = conn.execute(
            "SELECT COALESCE(SUM(inspected), 0) AS inspected,"
            " COALESCE(SUM(qualified), 0) AS qualified"
            " FROM inspection_batches WHERE line_code = ? AND month = ? AND model = ?",
            (line_code, month, model),
        ).fetchone()
        # 汇总由底账派生：reports 行与底账始终一致
        conn.execute(
            "UPDATE reports SET inspected = ?, qualified = ?, updated_at = datetime('now')"
            " WHERE line_code = ? AND month = ? AND model = ?",
            (total["inspected"], total["qualified"], line_code, month, model),
        )

        results = compute_all(conn, current_baseline)
        changed = ", ".join(b["batch_no"] for b in clean_batches)
        return _store_version(
            conn, current_baseline, results,
            note or f"底账批次更正：{line_code} 线 {month} {model}（批号 {changed}）",
        )


# ---------------------------------------------------------------------------
# 已发布结果查询（只读，直接取已发布表，不做即时计算）
# ---------------------------------------------------------------------------

def current_version_id(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT version_id FROM current_version WHERE id = 1").fetchone()
    return row["version_id"] if row else None


def list_published_months(conn: sqlite3.Connection, version_id: int | None = None) -> list[sqlite3.Row]:
    vid = version_id or current_version_id(conn)
    if vid is None:
        return []
    return conn.execute(
        """
        SELECT mr.month, mr.coverage, mr.baseline_total, mr.covered_weight,
               mr.comparable,
               la.weighted_yield AS yield_a,
               lb.weighted_yield AS yield_b,
               rv.version_id, rv.baseline_month, rv.created_at, rv.note
        FROM monthly_results mr
        JOIN result_versions rv ON rv.version_id = mr.version_id
        JOIN line_results la ON la.version_id = mr.version_id
            AND la.month = mr.month AND la.line_code = 'A'
        JOIN line_results lb ON lb.version_id = mr.version_id
            AND lb.month = mr.month AND lb.line_code = 'B'
        WHERE mr.version_id = ?
        ORDER BY mr.month
        """,
        (vid,),
    ).fetchall()


def get_published_month(
    conn: sqlite3.Connection, month: str, version_id: int | None = None
) -> dict[str, Any] | None:
    vid = version_id or current_version_id(conn)
    if vid is None:
        return None
    header = conn.execute(
        """
        SELECT rv.version_id, rv.baseline_month, rv.created_at, rv.note,
               mr.month, mr.coverage, mr.baseline_total, mr.covered_weight,
               mr.comparable
        FROM monthly_results mr
        JOIN result_versions rv ON rv.version_id = mr.version_id
        WHERE mr.version_id = ? AND mr.month = ?
        """,
        (vid, month),
    ).fetchone()
    if header is None:
        return None

    lines = conn.execute(
        "SELECT line_code, weighted_yield FROM line_results"
        " WHERE version_id = ? AND month = ? ORDER BY line_code",
        (vid, month),
    ).fetchall()
    details = conn.execute(
        "SELECT model, line_code, baseline_weight, included, exclude_reason,"
        " norm_weight, inspected, qualified, model_yield"
        " FROM result_model_details WHERE version_id = ? AND month = ?"
        " ORDER BY model, line_code",
        (vid, month),
    ).fetchall()
    return {"header": header, "lines": lines, "details": details}


def list_versions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT version_id, baseline_month, created_at, note, is_current"
        " FROM result_versions ORDER BY version_id DESC"
    ).fetchall()


def list_raw_reports(conn: sqlite3.Connection, month: str | None = None) -> list[sqlite3.Row]:
    if month is None:
        return conn.execute(
            """
            SELECT r.line_code, r.month, r.model, r.inspected, r.qualified, r.updated_at,
                   CASE WHEN t.line_code IS NULL THEN 0 ELSE 1 END AS taken_over
            FROM reports r
            LEFT JOIN report_takeovers t
                ON t.line_code = r.line_code AND t.month = r.month AND t.model = r.model
            ORDER BY r.month, r.line_code, r.model
            """
        ).fetchall()
    return conn.execute(
        """
        SELECT r.line_code, r.month, r.model, r.inspected, r.qualified, r.updated_at,
               CASE WHEN t.line_code IS NULL THEN 0 ELSE 1 END AS taken_over
        FROM reports r
        LEFT JOIN report_takeovers t
            ON t.line_code = r.line_code AND t.month = r.month AND t.model = r.model
        WHERE r.month = ?
        ORDER BY r.line_code, r.model
        """,
        (month,),
    ).fetchall()


def list_takeovers(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT t.line_code, t.month, t.model, t.taken_over_at, t.takeover_note,
               r.inspected, r.qualified,
               (SELECT COUNT(*) FROM inspection_batches b
                 WHERE b.line_code = t.line_code AND b.month = t.month
                   AND b.model = t.model) AS batch_count
        FROM report_takeovers t
        JOIN reports r
            ON r.line_code = t.line_code AND r.month = t.month AND r.model = t.model
        ORDER BY t.month, t.line_code, t.model
        """
    ).fetchall()


def list_batches(
    conn: sqlite3.Connection, line_code: str, month: str, model: str
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT batch_no, inspected, qualified, updated_at"
        " FROM inspection_batches"
        " WHERE line_code = ? AND month = ? AND model = ?"
        " ORDER BY batch_no",
        (line_code, month, model),
    ).fetchall()


def get_takeover(
    conn: sqlite3.Connection, line_code: str, month: str, model: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT line_code, month, model, taken_over_at, takeover_note"
        " FROM report_takeovers WHERE line_code = ? AND month = ? AND model = ?",
        (line_code, month, model),
    ).fetchone()


def distinct_months(conn: sqlite3.Connection) -> list[str]:
    return [r["month"] for r in conn.execute(
        "SELECT DISTINCT month FROM reports ORDER BY month"
    ).fetchall()]
