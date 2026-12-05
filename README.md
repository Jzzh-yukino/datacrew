# DataCrew

[![CI](https://github.com/Jzzh-yukino/datacrew/actions/workflows/ci.yml/badge.svg)](https://github.com/Jzzh-yukino/datacrew/actions/workflows/ci.yml)

DataCrew 是面向电商运营的自然语言问数系统。用户可以查询业务指标、澄清有歧义的口径、审批高风险查询，并将结果导出为 HTML 报告。

- **问数**通过 LangGraph 组织指标口径和表结构检索、SQL 生成、安全执行与结果解读。SQL 报错后可自动修正，部分查询由确定性规则生成。
- **会话**通过 FastAPI SSE 推送进度，并将待确认事项保存到 PostgreSQL。同一身份可以重进会话恢复或放弃。
- **权限**通过 JWT 或服务账号 API Key 识别调用者。PostgreSQL 行级安全策略隔离业务数据，SQL 执行使用只读角色。
- **报告**由 Celery Worker 读取已保存的分析快照生成。Redis 恢复后自动补投，失败报告可以用原快照重试。

## 本地运行

需要 Python 3.11+、Node.js 22 和 Docker Compose。以下是 Windows PowerShell 示例。

~~~powershell
.\scripts\dev.ps1 install
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
docker compose up -d --wait postgres redis

# 仅在空库或一次性开发库生成测试数据，此脚本会清空已有业务数据。
& .\.venv\Scripts\python.exe scripts\generate_mock_data.py --scale 0.1

$env:LLM_MODE = 'mock'
$env:DEV_DEMO_API_KEY_ENABLED = 'true'  # 仅用于 APP_ENV=dev 的本地演示
& .\.venv\Scripts\python.exe -m app.main
~~~

另开终端启动 Vue，访问 [localhost:5173](http://localhost:5173)，试问“上个月各渠道的实付销售额是多少”。后端健康检查在 [localhost:8000/health](http://localhost:8000/health)。

~~~powershell
cd frontend
npm ci
npm run dev
~~~

使用真实模型时，在本机 `.env` 设置 `LLM_MODE=real`、模型 API Key、地址和模型名称。配置项见 [.env.example](.env.example)。

## 成员登录和报告导出

在项目根目录激活 `.venv` 后执行本节的 Python 命令。

- 成员登录需要至少 32 字节的随机 `AUTH_JWT_SECRET`。运行 `python -m scripts.create_company_admin --email admin@example.test` 创建管理员。公司管理员可以发出一次性邀请。
- 服务账号用 `python -m scripts.manage_service_keys bind --reader-role datacrew_ro --account reporting-script` 绑定 API Key。轮换时先为同一账号绑定新 Key，再撤销旧 Key。
- 本地 API 可配合下方 Worker 运行。API 和 Worker 需要访问同一 PostgreSQL、Redis 和报告存储。

~~~powershell
python -m celery -A app.infra.report_worker:celery_app worker --pool=solo --loglevel=INFO
~~~

全容器运行时，使用 `docker compose --profile reports up -d --build --wait app report-worker`。

**已有数据库升级**时，按 [初始化脚本目录](deploy/postgres/init/) 的编号应用尚未执行的迁移。升级已有报告库时，先停旧 API，等待旧 Worker 完成当前任务后退出，再按顺序应用 `09_report_dispatch.sql` 和 `10_report_generation.sql` 并启动新版服务。挂起的旧报告会用原快照重新入队。

## API

| 接口 | 用途 |
|---|---|
| `POST /ask` | 提交 `question` 和 `session_id`，通过 SSE 接收进度、待确认事项或结果 |
| `GET /ask/pending` | 按 `session_id` 取回当前待确认卡片 |
| `POST /ask/resume` | 提交 `session_id`、`card_id` 和 `value`，恢复澄清、口径确认或审批 |
| `POST /ask/discard` | 提交 `session_id` 和 `card_id`，放弃挂起的问数 |
| `POST /reports` | 提交 `session_id` 和 `analysis_id`，导出本次分析 |
| `GET /reports` | 查看当前成员的报告，每页 50 份，将 `X-Next-Cursor` 用作下一页的 `before` 参数 |

问数接口支持成员 JWT 或 `X-API-Key`，报告接口需要成员 JWT。过期卡片返回 409，若响应已进入 SSE，则发送 `stale_card` 错误事件。

## 评测和开发

真实 DeepSeek 在 [200 题电商业务基准 v3](eval/BUSINESS_BENCHMARK.md) 中通过 **145/200**。其中 **120/160（75%）** 的 SQL 在两套模拟数据上均与金标一致。行为题和 SQL 执行题分别计分。详见 [评测报告](reports/business_v3_20261205_080302Z.md)。

~~~powershell
$env:LLM_MODE = 'mock'
python eval/build_eval_set.py
python -m pytest tests/ -q
python -m ruff check app eval scripts tests
~~~

后端集成测试需要已初始化的一次性 PostgreSQL、Redis 和 mock 数据。前端在 `frontend/` 运行 `npm test` 和 `npm run build`。

- [贡献指南](AGENTS.md)
- [术语与业务定义](CONTEXT.md)
- [SQL 准确率与复用设计](docs/design/sql-accuracy-and-reuse.md)
- [历史压测报告](reports/load_test_analysis.md)

