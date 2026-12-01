# 两线加权良率对比演示（Flask + SQLite + Docker Compose）

两条封装产线产品组合不同，本系统用**指定基准月两线各型号合计检验数作为同一组型号权重**，
逐月对比两线加权良率，并保留每次发布的不可变结果版本。

## 业务规则

1. **基准权重**：型号 `m` 的权重 = 基准月 A、B 两线该型号检验数之和
   `w_m = inspected_A,m + inspected_B,m`。
2. **入选条件（比较月份 t）**：型号同时满足
   - 基准权重 `w_m > 0`；
   - 当月两条产线都有该型号的检验（报送存在且检验数 > 0）。
3. **同一组归一化权重**：对入选型号 `p_m = w_m / Σ w_j`，两线完全共用；
   线加权良率 `= Σ p_m × (合格数 / 检验数)`。
4. **覆盖率**：入选型号基准权重之和 / 全部基准权重之和；
   入选型号为空（零覆盖）时明确标记「无法比较」，两线良率为空。
5. **批量更正 + 发布原子化**：一次发布在单个 SQLite 事务内完成
   报数 upsert（按 产线+月份+型号 覆盖）→ 全量重算 → 版本指针切换；
   任一步失败整体回滚，沿用原数据与原结果。
6. **基准月换报传播**：基准月报数更正后重新发布，所有月份均按新权重重算。
7. **查询读已发布结果**：查询接口只读结果表，不做即时计算；重算事务提交前，
   读者始终读到上一版结果（WAL + 原子指针切换）。
8. **检验批次底账接管**：先填汇总、后补底账的报数可被“接管”。
   - 选定一条 产线+月份+型号 的报数，粘贴含 `batch_no`（批号）、`inspected`
     （检验数）、`qualified`（合格数）的 JSON 明细，批号在该报数内唯一。
   - **首次接管**：明细两项合计必须与生效中该报数的两项计数完全相等，
     否则接管整批退回，原数据不变。
   - 接管在单个事务内登记底账、发布新版本；核对底账期间，**其他报数仍可
     正常更正发布**。
9. **接管后只能按批号更正**：对已接管报数按批号 upsert（补录新批号 / 更正
   已有批号），未提交的批次照常计入；报数汇总自动重算为全部批次合计，
   底账、报数与良率结果在同一事务内一起生效，失败整体回滚沿用原数据。
10. **已接管报数拒绝普通更正**：网页表单、JSON API、CLI 的普通批量发布
    只要涉及任一已接管报数，即整批退回（事务回滚），不影响其他报数。

## 目录结构

```
app/
  __init__.py        Flask 工厂、页面与 JSON API
  db.py              SQLite 连接、WAL 配置、schema、写事务封装
  services.py        校验、加权良率计算、原子发布、底账接管/批次更正、查询
  cli.py             init-db / seed-demo / publish / take-over /
                     correct-batches / ledger 命令与演示数据
  templates/         结果总览、月度明细、报数/发布页面、底账接管页面
  static/style.css
tests/test_service.py   21 个端到端测试（良率与发布语义）
tests/test_takeover.py  16 个端到端测试（接管、批次更正、整批退回）
Dockerfile, docker-compose.yml, entrypoint.sh
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- 首次启动自动建表并写入演示数据（基准月 2026-01，含零覆盖月份 2026-04）。
- SQLite 文件位于命名卷 `yield-data`（容器内 `/data/yields.db`），重建容器数据不丢。
- 重复启动不会重复播种（检测到已有版本即跳过）。

## 本地运行（无 Docker 时）

```bash
python3 -m venv --without-pip .venv        # 若 ensurepip 可用可省略 --without-pip
.venv/bin/pip install -r requirements.txt
export YIELD_DB_PATH=./data/yields.db
.venv/bin/python -m app.cli init-db
.venv/bin/python -m app.cli seed-demo
.venv/bin/flask --app app run --port 8000
# 生产方式：.venv/bin/gunicorn --bind 0.0.0.0:8000 'app:create_app()'
```

## 网页操作

- `/`：各月两线加权良率、覆盖率、可比较/无法比较标记、版本历史。
- `/months/<YYYY-MM>`：型号级明细，含基准权重、归一化权重、各线检验/合格数与排除原因。
- `/reports`：原始报数浏览（含接管状态徽标）+ JSON 批量更正表单（可同时变更基准月）。
- `/takeovers`：**底账接管入口**。选择 产线/月份/型号 后：
  - 未接管报数显示生效中两项计数与接管表单，粘贴批次 JSON 发起接管
    （合计不一致会闪现错误并整批退回）；
  - 已接管报数显示全部批次底账（含合计行）与按批号补录/更正表单。

### 接管/批次 JSON 明细格式

```json
[
  {"batch_no": "B1", "inspected": 60, "qualified": 52},
  {"batch_no": "B2", "inspected": 40, "qualified": 36}
]
```

批号在同一报数内唯一；检验数、合格数为非负整数且合格数不大于检验数。

## JSON API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查 |
| GET | `/api/baseline` | 当前基准月与生效版本 |
| GET | `/api/results?version_id=` | 当前/指定版本的各月已发布结果 |
| GET | `/api/results/<month>?version_id=` | 单月明细（含型号排除原因） |
| GET | `/api/versions` | 版本历史 |
| GET | `/api/reports?month=` | 原始报数（含 `taken_over` 标记） |
| POST | `/api/publish` | 批量更正并发布（事务；触及已接管报数则 400 整批退回） |
| GET | `/api/takeovers` | 已接管报数列表（批次数、底账合计） |
| POST | `/api/takeovers` | 首次接管（合计校验 + 原子发布新版本） |
| GET | `/api/batches?line_code=&month=&model=` | 某已接管报数的批次底账与合计 |
| POST | `/api/batches` | 按批号补录/更正（upsert）并重算发布 |

发布请求体：

```json
{
  "baseline_month": "2026-01",
  "note": "更正说明（可选）",
  "records": [
    {"line_code": "A", "month": "2026-03", "model": "M3",
     "inspected": 100, "qualified": 95}
  ]
}
```

接管 / 批次更正请求体：

```json
{
  "line_code": "A", "month": "2026-03", "model": "M3",
  "note": "可选说明",
  "batches": [
    {"batch_no": "B1", "inspected": 60, "qualified": 52}
  ]
}
```

校验失败统一返回 `400` 与 `{"rolled_back": true, "current_version_id": N}`，
原底账、原报数与结果均不变。

## 命令行

```bash
# 普通批量更正发布（触及已接管报数会非零退出并回滚）
python -m app.cli publish records.json [--baseline-month 2026-01] [--note ...]

# 首次接管：batches.json 为批次明细数组（也支持 {"batches": [...]} 包裹）
python -m app.cli take-over A 2026-03 M3 batches.json [--note ...]

# 接管后按批号补录/更正
python -m app.cli correct-batches A 2026-03 M3 batches.json [--note ...]

# 查看接管列表 / 某条报数的批次底账
python -m app.cli ledger
python -m app.cli ledger --line A --month 2026-03 --model M3
```

## 测试

```bash
.venv/bin/pytest -q
```

覆盖：权重定义、归一化权重两线一致、手算加权良率、部分/零覆盖、零检验数与零权重排除、
upsert 批量更正、失败整体回滚、基准月换报向全部月份传播、版本切换与重算期间读旧版、
API/表单/404；以及底账接管首次合计校验（成功/不一致/批号唯一/字段非法）、
按批号补录更正且未改批次照常计入、底账驱动报数汇总与良率结果、
网页/API/CLI 普通发布触及已接管报数整批退回、核对底账期间其他报数照常更正发布、
接管失败与批次更正失败的整体回滚。
