# HTTP 字段

启动前设置 CATALOG_VIEWER_TOKEN、CATALOG_EDITOR_TOKEN 和 CATALOG_PUBLISHER_TOKEN，三个值须各不相同且至少 24 字符。
通过 Authorization: Bearer … 传递凭据。服务监听回环地址时，可直接从同机调用。各角色可用 CATALOG_<ROLE>_ACTOR 绑定稳定业务账号。

| 方法 | 路径 | 输入或作用 |
|---|---|---|
| GET | /healthz | 运行时版本、SQLite 日志模式和当前发布 |
| GET | /v1/profile | 项目场景、查询样例和操作名称 |
| POST | /v1/search | query 对象和可选 observe 布尔值，记录曝光后返回 impression_id |
| POST | /v1/feedback | impression_id、item_id、event |
| GET | /v1/deltas | after、ceiling、limit，游标页只含变更元数据 |
| GET | /v1/releases | 版本、策略摘要和草稿状态 |
| POST | /v1/preview | revision、可选 examples 数组 |
| POST | /v1/ingest | 一个或多个具备 id 和单调 sequence 的 events |
| POST | /v1/stage | policy 对象 |
| POST | /v1/publish | revision、expected_generation、可选校验字段 |
| POST | /v1/rollback | expected_generation、target_generation |
| POST | /v1/operate | command、payload、expected_generation |
| GET | /v1/audit | after |
| GET | /v1/measurements | generation |
| GET | /v1/handover | 两版改签条款的交班统计（回执数、区段归属、占比变化与升降结论）；可选 `settle=0` 取即时快照，`budget_ms`/`min_ms`/`quiet_ms` 调在途回执等待 |
| GET | /v1/shift-handover | 与 `/v1/handover` 相同的别名路径 |
| POST | /v1/handover/seed | 幂等写入标准场景（旧版 2001、新版 2000 笔引证受理，基线各拒办一笔） |
| POST | /v1/handover/acceptances | 登记受理：`acceptance_id`、`version`（`old`/`new` 或 `旧版`/`新版`）、`sections` 区段列表、可选 `cited` |
| POST | /v1/handover/receipts | 登记拒办回执：`receipt_id`、`acceptance_id`、`section`、可选 `version`；同一 `receipt_id` 重试只计数一次 |
| POST | /v1/handover/demo | 在独立临时库复现 15ms 晚到回执 + 四售票口并发查询，返回逐项验收与 p95 |

交班答复中 `delta` 为新版相对旧版的拒办占比变化值（比值差，浮点读数，另附 `delta_decimal` 高精度串与 `delta_exact` 分数）；`direction` 为 `up`/`flat`/`down`，`verdict.keep_reviewer` 为真表示上升、留一人复核新版，否则把人手调回售票口。占比分子按受理去重：一次受理两段都被拒办只算一笔；`versions.<版>.receipts` 是回执条数，等于 `sections` 中各区段回执之和。默认查询会做有界静默等待以计入约 15ms 后确认的在途回执（典型耗时约 30–45ms，p95 上限 80ms），答复内全部读数来自同一 SQLite 快照。

变更请求需指定 Idempotency-Key。同账号使用相同键重放内容会读回原结果。换内容须换键。
输入错误、未授权、版本冲突分别返回 400、401/403、409。错误响应带 error 和 message。
