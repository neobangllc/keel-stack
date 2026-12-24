# 能力契约草案（Capability contract drafts）

> **草案，只是示例。** 这些文件不被代码或测试读取，不影响任何现有命令。格式和每一项的含义见 [能力框架设计](../capability-framework.md) §4.1 和 §6。契约文件最终放在哪里还没定（[开放问题 5](../capability-framework.md#13-开放问题需要-owner-拍板)）。

| 文件 | 能力 | 完整度 |
|---|---|---|
| [`errors.v1.yml`](errors.v1.yml) | errors（错误追踪） | 完整 |
| [`notify.v1.yml`](notify.v1.yml) | notify（告警通知） | 完整 |
| [`secrets.v1.yml`](secrets.v1.yml) | secrets（密钥中心） | must 项 |
| [`dns.v1.yml`](dns.v1.yml) | dns（域名解析） | must 项 |
| [`database.v1.yml`](database.v1.yml) | database（数据库） | must 项 |
| [`cache.v1.yml`](cache.v1.yml) | cache（缓存） | must 项 |
| [`email.v1.yml`](email.v1.yml) | email（事务邮件） | must 项 |
| [`uptime.v1.yml`](uptime.v1.yml) | uptime（可用性探测） | must 项 |
| [`telemetry.v1.yml`](telemetry.v1.yml) | telemetry（遥测） | must 项 |
| [`llm.v1.yml`](llm.v1.yml) | llm（LLM 观测） | must 项 |
| [`analytics.v1.yml`](analytics.v1.yml) | analytics（产品分析） | must 项 |
| [`payments.v1.yml`](payments.v1.yml) | payments（支付） | must 项 |
| [`deploy.v1.yml`](deploy.v1.yml) | deploy（部署目标） | must 项 |

字段速查：`category` 取 `exists` / `connected` / `data`；`level` 取 `must` / `should`（`data` 类永远不是 must）；`exposure` 取 `secret` / `public-ok`。
