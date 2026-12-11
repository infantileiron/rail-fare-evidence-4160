# 雁行城际·车票例外受理引证

雁行城际的联程客服每天处理停运改签、提前到站和有约一程票。旧表只按票种抄规定，跨段车票容易借用另一段的免手续费条款，过期通知仍被引用。

交接结果为按行程区段出具适用改签方式和当前签发页码。

## 本地运行

使用 Python 3.11.2。应用只依赖标准库，SQLite 以 WAL 模式保存状态。
在新数据文件上运行演示。命令接受 JSON 文件，也可使用 `-` 从标准输入读取。

```sh
export CATALOG_DB=data/example.sqlite3
python3 -m app seed
python3 -m app demo
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m app --actor demo-viewer --role viewer search examples/after-query.json
python3 -m app deltas --limit 4
python3 -m unittest
```

正常样例首条结果为 `RF-11`。异常样例命令报告结构化输入错误。
可在已配置 pytest 的测试环境中运行 `pytest -q`。

## 换班交班统计（两版改签条款拒办）

领班交班时需要两版改签条款的拒办回执与占比升降。`app/handover.py` 提供修复后的
交班统计：占比用 `Fraction` 精确比较（`1/2000` 与 `1/2001` 的差约
`2.4988e-7` 不再被六位舍入抹成“持平”，变化值绝对误差远小于 `1e-9`）；
占比分子按受理去重，一次受理两段车程都被拒办也只算一笔；回执按 `receipt_id`
幂等，且每张回执归属于具体区段，`sections` 明细中各区段只认自己的回执。

```sh
export CATALOG_DB=data/handover.sqlite3
python3 -m app handover-seed          # 写入 2001/2000 标准场景（幂等）
python3 -m app handover               # 交班答复（默认短暂等待在途回执）
python3 -m app handover --no-settle   # 只要查询发出时刻的即时快照
python3 -m app handover-receipt examples/handover-receipt.json
python3 -m app handover-acceptance examples/handover-acceptance.json
python3 -m app handover-demo          # 复现 15ms 晚到回执 + 四窗口并发与 p95 自检
python3 -m pytest tests/test_handover.py -q
```

`handover-demo` 在独立临时库中复现题目时序：旧版双区段受理产生两张回执（占比
仍只计一笔），另有一张归旧版的回执在查询发出约 15ms 后确认；四个售票口并发
查询的 p95 必须 ≤ 80ms，且每份答复的回执数与升降来自同一快照并计入晚到回执
（基线为细微上升 `up`，晚到回执确认后旧版拒办升至 2/2001，变化转为 `down`，
复核人手调回售票口）。同一回执重试不重复计数，新版受理可照常登记。HTTP 接口
见 [HTTP 字段](docs/http.md) 的 `/v1/handover*`。

## 业务流程

- 07:55 导入联程票目和当天值班通知。
- 08:10 查 K12 停运后的双区段手续费。
- 08:20 缺少票种或日期时补齐查询。
- 09:00 检查同一有效期是否有相互冲突的细则。
- 09:15 签发区段替代通知并确认取代旧公报。
- 09:20 重新回查旧页码并将当前页码交给售票员。

## HTTP 服务

通过环境变量传入三枚不同、长度至少 24 位的 ASCII 令牌。
`viewer` 可查询和反馈，`editor` 可导入和预演，`publisher` 可发布、回滚和审计。
`CATALOG_DB` 指定本地 SQLite 文件。`CATALOG_PORT` 可覆盖 Compose 的宿主机端口。

```sh
export CATALOG_VIEWER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_EDITOR_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_PUBLISHER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
docker compose up --build -d
```

默认 Compose 端口为 19840，健康检查为 `/healthz`。本地可运行 `python3 -m app serve --seed`。
可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。

## 目录结构

```text
app/                  Python 应用入口、命令和 HTTP 服务
  access.py           三角色授权与请求身份
  cli*.py             JSON 子命令、输入解析和错误退出
  http_api.py         ThreadingHTTPServer 与请求并发上限
  protocol.py         版本化 HTTP 路由及 JSON 请求边界
  db.py / schema.py   SQLite WAL 初始化、事务和表约束
  inventory.py        有序输入、软撤回与草稿快照
  postings.py         版本化倒排词项及增量更新
  releases.py         发布代次、校验与回滚
  release_checks.py   样例预演及校验签名
  search.py           请求读取固定代次并分发给领域引擎
  mutations.py        在同一事务内执行领域操作和重新发布
  feedback.py        曝光与反馈登记
  journal.py         幂等回执和审计事件
  handover.py        换班交班统计：两版拒办回执、区段归属、精确占比变化与在途结算
  handover_stats.py  handover 实现的备用导入名（同一份实现）
  domain/            本业务查询、写入规则与演示数据
    contracts.py    项目约定、演示数据和可用操作
    engine.py       在线检索、推荐或答案选择
    workflow.py     业务变更校验及生成记录变更
    notices.py       查询和写入共用的业务规则
tests/               unittest 业务规则、并发、发布与端到端测试
examples/            正常查询、异常查询和上线操作 JSON
docs/                HTTP 合约和发布运行说明
Dockerfile           固定到 Python 3.11.2 的基础镜像
compose.yaml         API 服务和 SQLite 命名卷
requirements.txt     空依赖清单
pyproject.toml       工程元数据和可选 pytest 发现配置
```
