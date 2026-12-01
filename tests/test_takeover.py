"""End-to-end tests for inspection-batch ledger take-over.

覆盖：
* 首次接管合计校验（相等成功、不等整批回滚、批号唯一/字段校验）
* 接管后按批号补录/更正，未改批次照常计入，报数汇总由底账派生
* 网页表单 / JSON API / CLI 普通发布触及已接管报数即整批退回
* 接管期间其他报数仍可更正发布；底账操作与良率结果同事务原子生效
* 失败回滚沿用原版本、原报数、原底账
"""

from __future__ import annotations

import json

import pytest

from app import create_app, services
from app.db import connect, init_db
from app.services import ValidationError


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "test.db"
    init_db(path)
    return path


@pytest.fixture()
def conn(db_path):
    c = connect(db_path)
    yield c
    c.close()


BASELINE = "2026-01"
TARGET = {"line_code": "A", "month": "2026-03", "model": "M3"}

BASE_RECORDS = [
    {"line_code": "A", "month": BASELINE, "model": "M1", "inspected": 200, "qualified": 190},
    {"line_code": "A", "month": BASELINE, "model": "M2", "inspected": 120, "qualified": 114},
    {"line_code": "A", "month": BASELINE, "model": "M3", "inspected": 150, "qualified": 138},
    {"line_code": "B", "month": BASELINE, "model": "M2", "inspected": 80, "qualified": 72},
    {"line_code": "B", "month": BASELINE, "model": "M3", "inspected": 180, "qualified": 171},
    {"line_code": "B", "month": BASELINE, "model": "M4", "inspected": 100, "qualified": 95},
    {"line_code": "B", "month": BASELINE, "model": "M5", "inspected": 90, "qualified": 81},
    # 待接管报数：A 线 2026-03 M3，检验 100 / 合格 88
    {"line_code": "A", "month": "2026-03", "model": "M3", "inspected": 100, "qualified": 88},
    {"line_code": "B", "month": "2026-03", "model": "M3", "inspected": 140, "qualified": 133},
]

# 与生效报数 100/88 合计一致的首批底账
INITIAL_BATCHES = [
    {"batch_no": "B1", "inspected": 60, "qualified": 52},
    {"batch_no": "B2", "inspected": 40, "qualified": 36},
]


def seed(conn):
    return services.publish(conn, BASE_RECORDS, baseline_month=BASELINE, note="seed")


def take_over(conn, batches=INITIAL_BATCHES, **kw):
    return services.take_over_report(
        conn, TARGET["line_code"], TARGET["month"], TARGET["model"],
        batches, note=kw.get("note", "takeover"),
    )


# --------------------------------------------------------------------------
# 1. 首次接管：合计相等才生效
# --------------------------------------------------------------------------

def test_takeover_succeeds_when_totals_match(conn):
    v1 = seed(conn)
    v2 = take_over(conn)
    assert v2 == v1 + 1
    assert services.is_taken_over(conn, **TARGET)
    rows = services.list_batches(conn, **TARGET)
    assert [r["batch_no"] for r in rows] == ["B1", "B2"]
    # 报数汇总保持不变（合计本来就相等）
    report = conn.execute(
        "SELECT inspected, qualified FROM reports"
        " WHERE line_code='A' AND month='2026-03' AND model='M3'"
    ).fetchone()
    assert report["inspected"] == 100 and report["qualified"] == 88
    # 当前版本指针已切到接管版本
    assert services.current_version_id(conn) == v2
    takeovers = services.list_takeovers(conn)
    assert len(takeovers) == 1 and takeovers[0]["batch_count"] == 2


def test_takeover_rejects_totals_mismatch_and_rolls_back(conn):
    v1 = seed(conn)
    bad_batches = [
        {"batch_no": "B1", "inspected": 60, "qualified": 52},
        {"batch_no": "B2", "inspected": 40, "qualified": 35},  # 合格合计 87 != 88
    ]
    with pytest.raises(ValidationError) as ei:
        take_over(conn, bad_batches)
    assert "合计" in str(ei.value)

    # 整批退回：无接管登记、无批次、版本指针不动
    assert not services.is_taken_over(conn, **TARGET)
    assert services.list_batches(conn, **TARGET) == []
    assert services.list_takeovers(conn) == []
    assert services.current_version_id(conn) == v1
    assert conn.execute("SELECT COUNT(*) c FROM result_versions").fetchone()["c"] == 1


def test_takeover_rejects_inspected_total_mismatch(conn):
    seed(conn)
    bad = [{"batch_no": "B1", "inspected": 99, "qualified": 88}]
    with pytest.raises(ValidationError):
        take_over(conn, bad)
    assert not services.is_taken_over(conn, **TARGET)


def test_takeover_requires_existing_report(conn):
    seed(conn)
    with pytest.raises(ValidationError) as ei:
        services.take_over_report(conn, "A", "2026-09", "M3",
                                  [{"batch_no": "X", "inspected": 1, "qualified": 1}])
    assert "报数不存在" in str(ei.value)


def test_takeover_cannot_be_repeated(conn):
    seed(conn)
    take_over(conn)
    with pytest.raises(ValidationError) as ei:
        take_over(conn)
    assert "已被接管" in str(ei.value)


def test_takeover_batch_validation_rules(conn):
    seed(conn)
    bad_payloads = [
        [{"inspected": 60, "qualified": 52}],                       # 缺批号
        [{"batch_no": " ", "inspected": 60, "qualified": 52}],      # 空批号
        [{"batch_no": "B1", "inspected": -1, "qualified": 0}],      # 负数
        [{"batch_no": "B1", "inspected": 10, "qualified": 11}],     # 合格 > 检验
    ]
    for payload in bad_payloads:
        with pytest.raises(ValidationError):
            take_over(conn, payload)
    # 批号在该报数内唯一
    dup = [
        {"batch_no": "B1", "inspected": 50, "qualified": 44},
        {"batch_no": "B1", "inspected": 50, "qualified": 44},
    ]
    with pytest.raises(ValidationError) as ei:
        take_over(conn, dup)
    assert "重复" in str(ei.value)
    assert not services.is_taken_over(conn, **TARGET)


# --------------------------------------------------------------------------
# 2. 接管后按批号补录/更正，未改批次照常计入
# --------------------------------------------------------------------------

def test_correct_batches_upserts_and_recomputes_report_totals(conn):
    seed(conn)
    take_over(conn)

    # 更正 B2（40/36 -> 40/30）并补录 B3（20/18）；B1 未提交但照常计入
    v3 = services.correct_batches(conn, **TARGET, batches=[
        {"batch_no": "B2", "inspected": 40, "qualified": 30},
        {"batch_no": "B3", "inspected": 20, "qualified": 18},
    ])
    rows = {r["batch_no"]: r for r in services.list_batches(conn, **TARGET)}
    assert set(rows) == {"B1", "B2", "B3"}
    assert rows["B1"]["inspected"] == 60 and rows["B1"]["qualified"] == 52  # 未改批次
    assert rows["B2"]["qualified"] == 30
    assert rows["B3"]["inspected"] == 20
    # 报数汇总 = 全部批次合计：检验 60+40+20=120，合格 52+30+18=100
    report = conn.execute(
        "SELECT inspected, qualified FROM reports"
        " WHERE line_code='A' AND month='2026-03' AND model='M3'"
    ).fetchone()
    assert report["inspected"] == 120 and report["qualified"] == 100
    assert services.current_version_id(conn) == v3


def test_correct_batches_requires_takeover_first(conn):
    seed(conn)
    with pytest.raises(ValidationError) as ei:
        services.correct_batches(conn, **TARGET, batches=INITIAL_BATCHES)
    assert "尚未接管" in str(ei.value)


def test_failed_batch_correction_rolls_back_everything(conn):
    seed(conn)
    take_over(conn)
    versions_before = conn.execute(
        "SELECT COUNT(*) c FROM result_versions"
    ).fetchone()["c"]

    # B9 合格数 > 检验数 -> 校验失败
    with pytest.raises(ValidationError):
        services.correct_batches(conn, **TARGET, batches=[
            {"batch_no": "B9", "inspected": 10, "qualified": 12},
        ])

    # B9 不得留下，报数汇总不变，无新版本
    assert services.list_batches(conn, **TARGET, ) and all(
        r["batch_no"] in {"B1", "B2"} for r in services.list_batches(conn, **TARGET)
    )
    report = conn.execute(
        "SELECT inspected, qualified FROM reports"
        " WHERE line_code='A' AND month='2026-03' AND model='M3'"
    ).fetchone()
    assert report["inspected"] == 100 and report["qualified"] == 88
    assert conn.execute("SELECT COUNT(*) c FROM result_versions").fetchone()["c"] == versions_before


def test_ledger_drives_published_yield_results(conn):
    seed(conn)
    take_over(conn)
    before = services.get_published_month(conn, "2026-03")
    yield_a_before = next(r for r in before["lines"] if r["line_code"] == "A")["weighted_yield"]

    # B2 合格 36 -> 40：A 线 M3 良率变化，加权良率应随之变化，且在同版本生效
    services.correct_batches(conn, **TARGET, batches=[
        {"batch_no": "B2", "inspected": 40, "qualified": 40},
    ])
    after = services.get_published_month(conn, "2026-03")
    detail_a = next(
        d for d in after["details"]
        if d["model"] == "M3" and d["line_code"] == "A"
    )
    # 报数汇总已变为 100/92（52+40）
    assert detail_a["inspected"] == 100 and detail_a["qualified"] == 92
    yield_a_after = next(r for r in after["lines"] if r["line_code"] == "A")["weighted_yield"]
    assert yield_a_after != yield_a_before


# --------------------------------------------------------------------------
# 3. 普通发布（网页/API/CLI 同走 services.publish）触及已接管报数整批退回
# --------------------------------------------------------------------------

def test_publish_rejected_when_it_touches_taken_over_report(conn):
    seed(conn)
    v2 = take_over(conn)
    before_count = conn.execute("SELECT COUNT(*) c FROM reports").fetchone()["c"]

    # 同批次里还夹了一条“其他报数”的更正，也必须一起退回
    payload = [
        {"line_code": "A", "month": "2026-03", "model": "M3",
         "inspected": 100, "qualified": 99},                      # 已接管
        {"line_code": "A", "month": "2026-02", "model": "M1",
         "inspected": 10, "qualified": 9},                        # 未接管的其他报数
    ]
    with pytest.raises(ValidationError) as ei:
        services.publish(conn, payload, note="must reject")
    assert "已被检验批次底账接管" in str(ei.value)

    # 整批退回：其他报数也没写入，无新版本，指针不变
    assert conn.execute("SELECT COUNT(*) c FROM reports").fetchone()["c"] == before_count
    assert conn.execute(
        "SELECT COUNT(*) c FROM reports WHERE month='2026-02'"
    ).fetchone()["c"] == 0
    assert services.current_version_id(conn) == v2


def test_other_reports_still_correctable_during_reconciliation(conn):
    """核对底账期间，不涉及已接管报数的更正发布照常成功。"""
    seed(conn)
    take_over(conn)
    vid = services.publish(conn, [
        {"line_code": "A", "month": "2026-02", "model": "M1",
         "inspected": 110, "qualified": 100},
        {"line_code": "B", "month": "2026-02", "model": "M4",
         "inspected": 70, "qualified": 60},
    ], note="other report correction")
    assert services.current_version_id(conn) == vid
    row = conn.execute(
        "SELECT qualified FROM reports WHERE line_code='A' AND month='2026-02' AND model='M1'"
    ).fetchone()
    assert row["qualified"] == 100
    # 已接管报数的底账与汇总不受影响
    assert services.is_taken_over(conn, **TARGET)
    report = conn.execute(
        "SELECT inspected, qualified FROM reports"
        " WHERE line_code='A' AND month='2026-03' AND model='M3'"
    ).fetchone()
    assert report["inspected"] == 100 and report["qualified"] == 88


def test_takeover_of_baseline_report_blocks_general_publish_for_it(conn):
    seed(conn)
    # 接管基准月报数 A 2026-01 M3（150/138）
    t = {"line_code": "A", "month": BASELINE, "model": "M3"}
    services.take_over_report(conn, **t, batches=[
        {"batch_no": "K1", "inspected": 150, "qualified": 138},
    ])
    with pytest.raises(ValidationError):
        services.publish(conn, [
            {"line_code": "A", "month": BASELINE, "model": "M3",
             "inspected": 150, "qualified": 130},
        ])
    # 但仍可经底账更正，且基准权重随底账传播
    services.correct_batches(conn, **t, batches=[
        {"batch_no": "K1", "inspected": 150, "qualified": 130},
    ])
    report = conn.execute(
        "SELECT qualified FROM reports WHERE line_code='A'"
        " AND month=? AND model='M3'", (BASELINE,),
    ).fetchone()
    assert report["qualified"] == 130


# --------------------------------------------------------------------------
# 4. Flask API / 表单
# --------------------------------------------------------------------------

@pytest.fixture()
def client(db_path, monkeypatch):
    monkeypatch.setenv("YIELD_DB_PATH", str(db_path))
    app = create_app()
    app.config.update(TESTING=True)
    return app.test_client()


def _seed_client(client):
    resp = client.post("/api/publish", json={
        "baseline_month": BASELINE, "note": "seed", "records": BASE_RECORDS,
    })
    assert resp.status_code == 201


def test_api_takeover_and_batch_correction_flow(client):
    _seed_client(client)

    # 合计不匹配 -> 400 回滚
    bad = client.post("/api/takeovers", json={
        **TARGET, "batches": [{"batch_no": "B1", "inspected": 100, "qualified": 87}],
    })
    assert bad.status_code == 400
    assert bad.get_json()["rolled_back"] is True
    assert client.get("/api/takeovers").get_json()["takeovers"] == []

    # 合计匹配 -> 201 接管生效
    ok = client.post("/api/takeovers", json={**TARGET, "batches": INITIAL_BATCHES})
    assert ok.status_code == 201
    assert ok.get_json()["batch_count"] == 2

    ledger = client.get("/api/batches?line_code=A&month=2026-03&model=M3").get_json()
    assert ledger["batch_count"] == 2
    assert ledger["total_inspected"] == 100 and ledger["total_qualified"] == 88

    # 普通 API 发布触及已接管报数 -> 400 整批退回
    blocked = client.post("/api/publish", json={"records": [
        {"line_code": "A", "month": "2026-03", "model": "M3",
         "inspected": 100, "qualified": 99},
    ]})
    assert blocked.status_code == 400
    assert "接管" in blocked.get_json()["error"]

    # 按批号更正 -> 201，汇总重算
    corr = client.post("/api/batches", json={**TARGET, "batches": [
        {"batch_no": "B2", "inspected": 40, "qualified": 30},
        {"batch_no": "B3", "inspected": 20, "qualified": 18},
    ]})
    assert corr.status_code == 201
    ledger2 = client.get("/api/batches?line_code=A&month=2026-03&model=M3").get_json()
    assert ledger2["batch_count"] == 3
    assert ledger2["total_inspected"] == 120 and ledger2["total_qualified"] == 100

    # 未接管报数查询底账 -> 404
    assert client.get("/api/batches?line_code=A&month=2026-02&model=M1").status_code == 404


def test_takeover_web_pages_and_forms(client):
    _seed_client(client)

    # 接管入口页可打开
    page = client.get("/takeovers")
    assert page.status_code == 200 and "底账接管".encode() in page.data

    # 表单接管：合计不一致 -> 错误闪现
    resp = client.post("/takeovers", data={
        **TARGET,
        "batches": json.dumps([{"batch_no": "B1", "inspected": 100, "qualified": 87}]),
    }, follow_redirects=True)
    assert "接管失败，已回滚".encode() in resp.data

    # 合法接管
    resp = client.post("/takeovers", data={
        **TARGET, "batches": json.dumps(INITIAL_BATCHES),
    }, follow_redirects=True)
    assert "接管成功".encode() in resp.data
    assert "B1".encode() in resp.data  # 底账列表展示批号

    # 普通表单发布触及已接管报数 -> 整批退回
    resp = client.post("/publish", data={
        "records": json.dumps([
            {"line_code": "A", "month": "2026-03", "model": "M3",
             "inspected": 100, "qualified": 99},
        ]),
    }, follow_redirects=True)
    assert "已被检验批次底账接管".encode() in resp.data

    # 表单批次更正
    resp = client.post("/batches", data={
        **TARGET,
        "batches": json.dumps([{"batch_no": "B2", "inspected": 40, "qualified": 30}]),
    }, follow_redirects=True)
    assert "批次更正成功".encode() in resp.data

    # 报数页显示已接管徽标
    reports = client.get("/reports?month=2026-03").get_data(as_text=True)
    assert "已接管" in reports


def test_illegal_json_in_takeover_forms_flashes(client):
    _seed_client(client)
    resp = client.post("/takeovers", data={
        **TARGET, "batches": "{not json",
    }, follow_redirects=True)
    assert "不是合法 JSON".encode() in resp.data
    resp = client.post("/batches", data={
        **TARGET, "batches": "{not json",
    }, follow_redirects=True)
    assert "不是合法 JSON".encode() in resp.data
