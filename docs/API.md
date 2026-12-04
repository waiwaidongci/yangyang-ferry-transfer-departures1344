# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 分时换表动作

| 动作 | 入参要点 | 响应要点 |
| --- | --- | --- |
| `register-handoff` | `port`、`old_release`、`new_release`、`cutover`，可选 `continuations`（`old_boat`→`new_boat`） | 交接 `version`（重复登记递增）与续开条数 |
| `handoff-report` | 可选 `port`；省略时返回全部码头 | 单个 `arrangement` 或 `arrangements` 列表，含续开映射 |
| `find-journeys` | 原联程查询参数 | 每段 `legs` 增加 `release`、`notice_boat`、`notice_sequence`，顶层 `handoffs` 列出本次参考的交接安排 |
| `departures` / `explain-connection` | 原参数 | 同样经交接安排定位船次所属版本，续开船号沿用原电报 |

交接安排按码头的原定开船时刻选择版本；晚点跨过 `cutover` 的旧航次仍由旧表推荐。续开换号的新船号沿用 `old_boat` 的电报，同号另开的新船没有续开映射，仍按自身电报处理。
