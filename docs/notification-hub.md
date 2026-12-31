# 告警通知中枢（Notification Hub）

> **状态：v0.5.0 实现，v0.6.0 起 keel-stack 只生成配置、不运行容器。**
>
> - 怎么把生成的配置接到已部署的组件上：[对接已部署的组件（notification-hub-run.md）](notification-hub-run.md)，包括挂载、重载、人工检查清单，以及 Dokploy、Kubernetes、已有 Prometheus 的对接要点。
> - 怎么用：[上手指南（notification-hub-quickstart.md）](notification-hub-quickstart.md)。其中有 10 分钟本地演示、真实服务接入、常用操作、排障，以及 `stack.yml` 字段参考。
> - 示例：[`examples/notification-hub/`](../examples/notification-hub/README.md)。
> - 本文讲设计、已定的决定（[§17](#17-决定可覆盖)，都可以覆盖）和接口约定（[§18](#18-接口一览)）。
> - **v0.8.0 起 CLI 只有 `init`、`validate`、`build` 三个命令**，不连接任何服务商或组件。重载、测试告警、静默、上传、接线都由人操作，`generated/hub/RUNNING.md` 给出现成的命令和清单。
> - **v0.11.0：** 可配置、可脚本化的拨测（顶层 `probes:`）：HTTP / TCP / DNS / TLS 由 blackbox_exporter 执行，脚本和插件（包括 LLM 健康）由 keel-prober 执行，见 [拨测](probes.md)。
> - **v0.10.0：** 通知只按级别配 webhook（顶层 `notify: {P0, P1, P2}`，渠道按 URL 识别）；relay 全链路 fail-closed（两个 token、空签名密钥拒收、卡片转义、不跟随重定向）；`health.yml` 契约和 `health_sources` 删除（keel v3 已不再生成 health.yml）。

## 目录

1. [定位与边界](#1-定位与边界)
2. [什么时候走中枢](#2-什么时候走中枢)
3. [架构：两条路，一个出口](#3-架构两条路一个出口)
4. [统一分级与标签](#4-统一分级与标签)
5. [数值类：exporter → Prometheus 规则](#5-数值类exporter--prometheus-规则)
6. [事件类：接入层与映射文件](#6-事件类接入层与映射文件)
7. [出口：Alertmanager → alert-relay → 渠道](#7-出口alertmanager--alert-relay--渠道)
8. [第一个例子：Supabase 磁盘（拉 + 推）](#8-第一个例子supabase-磁盘拉--推)
9. [团队级 stack.yml](#9-团队级-stackyml)
10. [两种部署，同一套配置](#10-两种部署同一套配置)
11. [命令与生成结果](#11-命令与生成结果)
12. [人工操作：检查、演练、静默、汇总](#12-人工操作检查演练静默汇总)
13. [v0.4.0 现有功能的新角色](#13-v040-现有功能的新角色)
14. [改动频率](#14-改动频率)
15. [不做什么](#15-不做什么)
16. [测试](#16-测试)
17. [决定（可覆盖）](#17-决定可覆盖)
18. [接口一览](#18-接口一览)
19. [需核实](#19-需核实)

---

## 1. 定位与边界

**keel-stack 是小团队的告警通知中枢，优先支持飞书。** 它按 Prometheus 生态的方式拆成几块：

- 采集靠 exporter；
- 判断靠告警规则；
- 分流、去重、恢复、静默靠 Alertmanager；
- 最后一公里由现有的 alert-relay 送到群里。

keel-stack 自己只做两件事：

1. **生成配置。** 读一份团队级 `stack.yml`，生成上面每一块的配置文件。
2. **一个很薄的事件接入层。** 把服务商的 Webhook 和通知邮件按映射文件转换后，交给 Alertmanager。

| 范围 | 内容 |
|---|---|
| 管 | 团队的多个项目和共用资源要通知什么、按什么级别、通知到哪个群；生成采集、规则、路由、接入、转发的配置；演练每一级告警是否真的能送到 |
| 不管 | 帮你建服务商资源、镜像服务商状态、密钥中心、值班排班和电话、自建数据库、复杂看板（详见 [§15](#15-不做什么)） |
| 与 keel 的分工 | keel（v3）只做代码审查（`keel.yml`、CI 门禁、发版打标签），不发通知。主分支 CI 失败由 keel-stack 的 `github` provider 接收（[与 keel 对接](keel-integration.md)） |

**团队级。** 一份 `stack.yml` 管一个团队的多个项目。多个项目共用的资源（比如 10 个项目共用一个 Supabase）只在 `resources` 里写一次，项目按名字引用，告警按资源发一次，不会按项目重复发 10 次。

## 2. 什么时候走中枢

原则：**服务商自带的通知能送到团队的群，就用它自带的；送不到，才走中枢。**

| 服务商的通知能力 | 怎么处理 | `stack.yml` 写法 |
|---|---|---|
| 自带通知，能发到团队用的渠道（例如团队用 Slack，而 Better Stack 支持 Slack），并且能设阈值 | **用服务商自带的。** 中枢只记录"已覆盖"，RUNNING.md 的接线清单里列为服务商自带通知 | `delivery: native` |
| 自带通知，但到不了飞书（Sentry、Better Stack、Supabase 都没有飞书集成） | 服务商的 Webhook 进接入层，转换后进 Alertmanager | `push: [webhook]` |
| 只发邮件 | 邮件进接入层（[§6.4](#64-邮件接入)），按发件人和标题关键词匹配 | `push: [email]` |
| 有数值、没有阈值告警（磁盘、额度、证书剩余天数） | 采集数值，由 Prometheus 规则判断 | `pull: { ... }` |
| 两种都有（Supabase：有指标接口，也会发通知邮件） | 推和拉都接。同一件事两边都报时，由 Alertmanager 的抑制规则和分组去重 | `pull` + `push` |

所以"飞书优先"的意思是：飞书团队的大多数告警都会走中枢，而 Slack 团队有不少告警可以直接用服务商自带的通知。

## 3. 架构：两条路，一个出口

```mermaid
flowchart LR
  subgraph 数值类["① 数值类（拉）"]
    SBM[Supabase 指标接口<br/>直接 scrape]
    JE[json_exporter<br/>任意 JSON API → 指标]
    BB[blackbox_exporter<br/>拨测 / 证书]
    HB[relay /heartbeat<br/>心跳最后时间]
  end
  subgraph 事件类["② 事件类（推）"]
    WH[服务商 Webhook<br/>Sentry / Stripe ...]
    EM[服务商通知邮件<br/>Cloudflare Email Worker]
  end
  P[(Prometheus<br/>告警规则)]
  IN[接入层<br/>映射文件]
  AM[(Alertmanager<br/>分流 / 分组去重 / 恢复 / 静默 / 抑制)]
  R[alert-relay]
  CH[飞书 / Slack / Telegram / Discord]
  ESC[Better Stack / PagerDuty<br/>可选：P0 升级]
  SBM & JE & BB & HB --> P
  WH & EM --> IN
  P -- 告警 --> AM
  IN -- POST /api/v2/alerts --> AM
  AM -- webhook --> R --> CH
  AM -. P0 可选 .-> ESC
```

| 部分 | 用什么 | keel-stack 写代码吗 |
|---|---|---|
| ① 数值采集 | Supabase 自带的 Prometheus 接口、`prometheus-community/json_exporter`、`blackbox_exporter`；只有认证或分页复杂的服务商才写小 exporter | 只生成配置 |
| 告警规则 | Prometheus（或 Grafana Cloud 托管的 Mimir）规则 | 只生成配置 |
| ② 事件接入 | 薄接入层：验签 → 按映射文件取字段 → 定级别 → `POST /api/v2/alerts` | 要写（很薄，见 [§6](#6-事件类接入层与映射文件)） |
| ③ 出口 | Alertmanager → 现有 alert-relay → 各渠道 | Alertmanager 只生成配置；relay 增加渠道 |

**为什么事件也进 Alertmanager，而不是由接入层直接发到群里：** 这样分组去重、恢复、静默、抑制、分级路由都只有一套。值班的人只需要学一个地方怎么静默告警。旧的 `/webhook/sentry → 飞书` 直连路径在 v0.10.0 删除（[§17 决定 10](#17-决定可覆盖)）。


## 4. 统一分级与标签

### 4.1 三个级别

每条告警都必须带 `severity`，值只有 `P0`、`P1`、`P2` 三个。relay 会把 `critical`、`warning` 等写法归一到这三个级别。

| 级别 | 含义 | 出口 | Alertmanager 节奏（生成的默认值） |
|---|---|---|---|
| **P0** | 立刻处理 | `notify.P0` 里的每个 webhook。某一项写了 `at` 就 @ 这些人；也可以列 PagerDuty / Better Stack | `group_wait 10s`，`group_interval 1m`，`repeat_interval 30m`（`hub.repeat.P0`） |
| **P1** | 当天处理 | `notify.P1` | `group_wait 30s`，`group_interval 5m`，`repeat_interval 4h` |
| **P2** | 本周处理 | `notify.P2`，每天汇总一次（[§7.3](#73-p2-每日汇总两种做法都支持)） | relay 模式：`repeat_interval 24h`，用来刷新缓冲；alertmanager 模式：`group_interval 24h` |

### 4.2 标签与注解

规则和映射文件都输出同一套标签。Alertmanager 的分组和抑制依赖这些标签。

| 标签 | 必填 | 含义 |
|---|---|---|
| `alertname` | 是 | 问题的名字。同一问题的不同级别用**同一个** `alertname`，这样 P0 才能抑制 P1。推送的事件和拉取的指标说的是同一件事时，也用同一个名字（[§17 决定 6](#17-决定可覆盖)） |
| `severity` | 是 | `P0` / `P1` / `P2` |
| `provider` | 是 | 来源服务商模块的名字 |
| `resource` | 共用资源时 | `resources` 里的名字 |
| `project` | 属于项目时 | `projects` 里的名字；事件里的别名会通过 `projects.by_alias` 转换成这个名字 |
| `signal` | 是 | `metric`（规则产生）/ `event`（接入层产生）/ `meta`（中枢自身）/ `drill`（演练） |

注解（annotations）是给人看的：`title`（规则同时写 `summary`，relay 把两者当作同一个字段）、`description`、`url`、`runbook_url`、`used_by`（影响的项目）。高基数的值，比如 issue ID、发票号，可以放在**事件类**告警的标签里，因为它们只进 Alertmanager，不进 Prometheus 时序库。

## 5. 数值类：exporter → Prometheus 规则

适用于磁盘、额度、可用率、响应时间、心跳间隔、证书剩余天数这类数值。

| 采集方式（模块的 `pull.kind`） | 用在哪里 | 内置模块 |
|---|---|---|
| `prometheus`：直接抓取服务商自带的 Prometheus 接口 | 服务商有这样的接口 | `supabase`（Metrics API） |
| `json_exporter`：用 prometheus-community/json_exporter，按 JSONPath 把 JSON 接口转成指标 | 服务商只有 JSON API | `upstash`、`resend`；还有通用的 `json`（资源里自己写 `url`、`metrics`、`alerts`） |
| `blackbox`：用 blackbox_exporter 做拨测、测响应时间、查证书 | `projects.*.probes` | `blackbox` |
| relay 的 `/heartbeat/<name>` | 定时任务每次跑完 ping 一下 | 内置，导出 `keel_heartbeat_last_seen_timestamp_seconds` |
| 小 exporter（自己写） | 认证要换票据、需要翻页，json_exporter 做不到的时候 | 目前没有。按 [§18.1](#181-数值来源-provider) 的约定加 |

每个信号都声明各级阈值，比如 `levels: {P1: 0.8, P0: 0.95}`，以及方向（`above` 或 `below`）和每级的 `for`。生成器为每一级各生成一条规则，取值区间互不重叠，例如 `>= 0.8 < 0.95` 和 `>= 0.95`。另外：

- 每个拉取的资源都有一条 `MetricsSourceDown` 规则：连续 15 分钟采集不到就报 P1；
- 永远触发的 `Watchdog` 告警经 relay 去 ping 外部的死信开关（dead man's switch）。只要中间任何一环挂了，外部就会报警。

凭据按需提供：只有要拉数值的服务商才需要 token。生成的配置从 `hub.secrets_dir` 下的密钥文件读取凭据，文件由你的部署方式提供，生成的文件里不会出现任何凭据值。

## 6. 事件类：接入层与映射文件

适用于 Sentry 新错误、Stripe 扣款失败、GitHub 主分支 CI 失败、服务商的通知邮件这类事件。

### 6.1 接入层做什么

接入层是 alert-relay 上的一组端点：`/ingest/<name>` 接 webhook，`/ingest/email` 接邮件。每收到一个请求，依次做五件事：

1. **验证来源（fail-closed）。** 映射文件声明了 `verify` 时只认签名，不需要 token；签名密钥变量为空时拒收全部事件（503，并在日志里写明变量名）。签名方式是通用的 `hmac_sha256`（可带前缀，比如 GitHub 的 `sha256=`）或 `timestamped_hmac_sha256`，不按服务商写代码。没有 `verify` 的映射要在 `Authorization` 头里带 `ALERT_RELAY_INGEST_TOKEN`；只有写了 `accept_query_token: true` 的映射才接受 `?token=`，用于既不能设请求头、也不能签名的发送方（token 会留在对方日志里，validate 会警告）。
2. **选映射。** 找到第一个 `match` 条件命中的映射文件。没有命中、但请求带了有效 token 或有效签名，就返回 202，算作 ignored；否则返回 401。
3. **转换。** 按 JSONPath、模板、正则和查表规则生成标签与注解，再按 `severity_rules` 定级别。
4. **定恢复时间。** 命中 `resolve.when`（恢复事件）就设 `endsAt=now`；否则设 `endsAt = now + resolve.after`，到时自动结束。
5. **交给 Alertmanager。** `POST /api/v2/alerts`。Alertmanager 不可用时返回 502，让发送方重试。

接入层自己不保存状态，去重由 Alertmanager 完成：标签相同就是同一条告警。规则引擎在 `keel_stack/ingest.py`，只用标准库；构建时它作为 `keel_ingest.py` 打进 relay 镜像。

### 6.2 映射文件

内置的映射文件在 `keel_stack/hub/mappings/`：

- [`sentry.webhook.yml`](../keel_stack/hub/mappings/sentry.webhook.yml)
- [`stripe.webhook.yml`](../keel_stack/hub/mappings/stripe.webhook.yml)
- [`github.webhook.yml`](../keel_stack/hub/mappings/github.webhook.yml)：`workflow_run`，默认分支上失败或超时报警（项目 `tier: critical` → P0，其余 → P1，未登记仓库 → P2），同一 workflow 后续成功即恢复；PR 触发的运行和其他分支不通知
- [`supabase.email.yml`](../keel_stack/hub/mappings/supabase.email.yml)

团队自己的映射文件写在 `hub.mappings` 里，例子见 [`examples/notification-hub/mappings/acme-billing.webhook.yml`](../examples/notification-hub/mappings/acme-billing.webhook.yml)；可选的 GitHub 部署失败（`deployment_status`）见 [`github-deployments.webhook.yml`](../examples/notification-hub/mappings/github-deployments.webhook.yml)。字段说明见 [§18.2](#182-事件来源-provider)。

### 6.3 恢复判断

| 情况 | 做法 |
|---|---|
| 服务商会发恢复事件（Sentry 标记已解决、Stripe 后续付款成功、GitHub 同一 workflow 后续成功） | `resolve.when` 命中后，以相同标签发送 `endsAt=now`，Alertmanager 随后发出恢复卡片 |
| 服务商不发恢复事件（大多数通知邮件） | `resolve.after` 到时自动结束。同样的事件再来，会延长 `endsAt` |
| 数值类 | 规则不再满足时，Prometheus 自己会让告警恢复 |

### 6.4 邮件接入

三种来源，都转换成同一个统一请求体 `{from, subject, text, received_at}`（另有可选的 `auth`，即 Authentication-Results）：

| 来源 | 做法 | 取舍 |
|---|---|---|
| **Cloudflare Email Worker**（默认） | `keel-stack build` 生成 `email-worker/worker.js` 和 `wrangler.toml`。Worker 把原始邮件（RFC 822）POST 到 `/ingest/email`，由 relay 用 Python 标准库解析 | 免费，邮件到达后秒级处理，Worker 里不需要解析 MIME。要求域名托管在 Cloudflare。中枢不可用时，没有设 `BACKUP_EMAIL` 就退信，设了就转发一份到备用邮箱 |
| **通用 HTTP** | 任何"邮件转 webhook"服务都可以 POST JSON 请求体，或者 `Content-Type: message/rfc822` 的原始邮件 | 不依赖 Cloudflare，但多一家服务商 |
| **IMAP** | relay 定时轮询邮箱里的未读邮件，按同样的流程处理 | 不用改 DNS，但要保存邮箱密码，有轮询延迟 |

防伪造：映射文件用 `match.from` 限定发件人白名单，可以再加 `require_auth: [dkim=pass]`，要求 DKIM 验证通过。

## 7. 出口：Alertmanager → alert-relay → 渠道

### 7.1 Alertmanager 路由（生成）

- 按 `severity` 分成三条路由。`group_by: [alertname, resource, project]`，所以同一个资源的同一个问题合成一张卡片。
- 抑制规则：
  - 同一个数值信号，P0 抑制 P1 和 P2，P1 抑制 P2（只在拉取的指标之间生效：两个事件即使同名也是不同的事，比如两个 Sentry issue，不会互相抑制）；
  - 拉取的指标抑制同名同资源的推送事件；
  - 拨测失败时，抑制同一地址的"响应慢"告警。
- 静默用 Alertmanager 自带的功能：`amtool silence add` 或 Alertmanager UI。

### 7.2 P0 呼叫工具

默认不转给外部工具：P0 未恢复时，每隔 `hub.repeat.P0`（默认 30 分钟）重复提醒一次。需要确认、排班或电话时，在 `notify.P0` 里多列一项：

- `{channel: pagerduty, routing_key: ${VAR}}`：调用 PagerDuty Events API v2，恢复时会自动 resolve；
- `{channel: betterstack, url: ${VAR}}`：调用 Better Stack 的 Incoming webhook，`incident.id` 和 `incident.status` 用来做去重和恢复。

它就是 `notify.P0` 里的一个渠道，和其他渠道一样发送、一样重试。只写在 P0 下，就只有 P0 告警会呼叫它。

### 7.3 P2 每日汇总：两种做法都支持

| | `digest.mode: relay`（默认） | `digest.mode: alertmanager` |
|---|---|---|
| 做法 | Alertmanager 把 P2 发给 relay，relay 缓冲起来（写进 `state_file`，重启不丢），每天在 `digest.at`（`hub.timezone` 时区）发一张汇总卡片。卡片列出还在触发的告警，以及上次汇总以来已恢复的条数 | 由 Alertmanager 的 P2 路由完成：`group_by [severity]`，`group_interval 24h` |
| 发送时刻 | 固定 | 不固定，取决于第一条 P2 什么时候出现 |
| 手动发送 | `curl -XPOST <relay>/digest/flush`（带 `ALERT_RELAY_ADMIN_TOKEN`） | 不支持 |
| 状态 | relay 的状态文件，放在数据卷里 | 只在 Alertmanager 里 |

### 7.4 relay 端点与渠道

| 端点 | 鉴权 | 用途 |
|---|---|---|
| `POST /webhook/alertmanager`、`/webhook/grafana` | ingest token | 出口：Alertmanager 把告警组交给 relay |
| `POST /ingest/<name>`、`POST /ingest/email` | 签名，或 ingest token（[§6.1](#61-接入层做什么)） | 事件接入（[§6](#6-事件类接入层与映射文件)） |
| `GET\|POST /heartbeat/<name>` | ingest token（只认请求头） | 心跳上报（只接受已声明的心跳名） |
| `POST /webhook/watchdog` | ingest token | Watchdog 告警到达后，去 ping 外部死信开关（`DEADMAN_HEARTBEAT_URL`），最多每分钟一次。这是唯一会 ping 死信开关的地方：Prometheus、Alertmanager、relay 任何一环停了，ping 就停，外部开关报警 |
| `GET /digest`、`POST /digest/flush` | admin token | 查看 P2 缓冲；立即发送汇总 |
| `POST /-/reload` | admin token | 重新读取配置，整体替换（请求看到的要么是旧配置要么是新配置），汇总和 IMAP 后台任务按新配置重启 |
| `GET /metrics` | admin token | 按级别和渠道统计的送达次数、接入次数、心跳时间、缓冲条数；Prometheus 用 `secrets_dir/relay_admin_token` 抓取 |
| `GET\|PUT /demo/metrics/<name>` | admin token | 演示用的指标源，只在 demo 配置下开启 |
| `GET /healthz`、`/readyz` | 公开 | 存活检查，返回 `config_sha256` |

两个 token 都放在 `Authorization: Bearer` 头里，管理端点不接受 `?token=`。没有设置 `ALERT_RELAY_INGEST_TOKEN` 和 `ALERT_RELAY_ADMIN_TOKEN`，或两者相同时，relay 拒绝启动。

渠道：飞书、Slack、Telegram、Discord、通用 webhook，以及 PagerDuty、Better Stack。它们都实现同一个渠道接口（[§18.5](#185-通知渠道-provider)）。`notify` 里没写 `channel` 的项，relay 发送时按 URL 识别渠道（每个渠道的 `url_pattern`），认不出来的按通用 webhook 发送。

- 一个级别可以同时发给多个 webhook，各自独立重试，只要有一个送达就算成功。
- @ 只出现在触发卡片上，不出现在恢复卡片和 P2 汇总上。
- 卡片里来自外部的文字（标签、注解）由各渠道自己转义，不会变成 @所有人或链接；按钮只接受 https 地址；出站请求不跟随重定向。

| | 飞书 | Slack | Telegram | Discord |
|---|---|---|---|---|
| 接入方式 | 自定义机器人 webhook，可选签名 | Incoming Webhook | Bot API `sendMessage` | 频道 webhook |
| 格式 | 交互卡片和按钮 | Block Kit | HTML `parse_mode`（会转义） | Embed |
| @ 写法 | `<at id=…>` | `<@U…>` / `<!subteam^…>` | `@username` | `<@id>`、`<@&role>` |
| 怎么判断送达 | 返回 `code == 0` | HTTP 200，响应体不是 `ok:false` | 返回 `ok: true` | HTTP 204 |
| 长度上限 | 8000 字 | 3000 字 | 4096 字 | 4096 字 |

所有渠道遇到 429 和 5xx 都按指数退避重试，重试失败后走 fallback 地址。

## 8. 第一个例子：Supabase 磁盘（拉 + 推）

- **拉：**
  - 抓取 `https://<project_ref>.supabase.co/customer/v1/privileged/metrics`，用 HTTP Basic 认证，用户名 `service_role`，密码是 secret key。这个 API 还是 Beta。
  - 信号公式：`1 - node_filesystem_avail_bytes / node_filesystem_size_bytes`，筛选条件 `mountpoint="/data"`（挂载点需核实）。
  - 阈值：≥80% 持续 15 分钟报 P1，≥95% 持续 5 分钟报 P0。
- **推：** Supabase 通知邮件 → Cloudflare Email Worker（或 IMAP、HTTP）→ `/ingest/email` → `supabase.email` 映射。
  - 发件人白名单：`*@supabase.com`、`*@supabase.io`。
  - 标题含 `disk` 的邮件定为 `SupabaseDiskUsageHigh`（P1）；标题含 `read-only`、`exhausted`、`paused` 的定为 `SupabaseNotice`（P0）。
  - 标题或正文里那串 20 位的 project ref，会通过 `resources.by_id` 转换成资源名。
- **合并：** 推和拉用同一个 `alertname`，又是同一个 `resource`，所以 Alertmanager 把它们分在同一组，拉取的 P0 会抑制邮件的 P1。
- **没有 secret key 时：** 拉取自动关闭（会给出警告），只用邮件推送。

整个流程可以在上手指南的 [§2 本地演示](notification-hub-quickstart.md#2-10-分钟本地演示不需要任何服务商账号) 里跑一遍，不需要任何账号。

## 9. 团队级 stack.yml

一份 `stack.yml` 管一个团队，分四块：

- `notify`：每个级别发到哪些 webhook；
- `hub`：部署目标、时区、汇总时间、重复间隔、邮件接入；
- `resources`：共用资源只写一次，用 `used_by` 列出使用它的项目；
- `projects`：拨测、心跳、别名、tier。

项目只在 `projects` 里声明（[§17 决定 14](#17-决定可覆盖)）。完整示例见 [`examples/notification-hub/stack.yml`](../examples/notification-hub/stack.yml)，字段表见 [上手指南 §7](notification-hub-quickstart.md#7-stackyml-字段参考)，schema 见 [`.keel-stack/schema.json`](../.keel-stack/schema.json)。

## 10. 两种部署，同一套配置

keel-stack 只生成配置（v0.6.0 起），用什么方式运行见 [怎么运行](notification-hub-run.md)。

| | `hub.target: self-hosted`（一等支持） | `hub.target: grafana-cloud` |
|---|---|---|
| 你要运行什么 | Prometheus、Alertmanager、blackbox、json_exporter、alert-relay（也可以合并进已有的 Prometheus 和 Alertmanager） | Alloy（抓取后用 remote_write 写入）、blackbox、json_exporter、alert-relay |
| 规则和路由 | 生成的 `rules/*.yml` 和 `alertmanager.yml`，由你挂载或合并 | **相同的文件**，由你用 `mimirtool rules load` / `mimirtool alertmanager load` 上传（命令在 RUNNING.md） |
| relay 的可达性 | 接入端点要能从公网访问 | 必须能从公网访问：Grafana Cloud 的 Alertmanager 要调用 `hub.public_url` |
| relay token | Alertmanager 从 `secrets_dir/relay_ingest_token` 读取，Prometheus 从 `secrets_dir/relay_admin_token` 读取 | ingest token 只在上传时写进 Alertmanager 配置，生成的文件里只有占位符 |
| 上传 / 重载 | 人工：curl `/-/reload` | 人工：mimirtool |

两种部署的差别只在部署目标层（`keel_stack/hub/targets/`），规则、路由、映射文件和 relay 配置都相同，测试会检查这一点。

alert-relay 以公开镜像发布：`ghcr.io/neobangllc/keel-stack-relay:<版本>`（amd64 和 arm64），不用登录就能拉取。release 流程由 CI 构建并推送；基础镜像按 digest 钉住，Actions 按完整 commit SHA 钉住，由 Dependabot 提更新。

## 11. 命令与生成结果

```bash
keel-stack init [--example minimal|team]   # 起步用的 stack.yml（带注释）和 .env.example；已存在的文件不覆盖
keel-stack validate [--json] [--strict]    # 离线格式检查
keel-stack build [--check]                 # 先 validate，再写 generated/hub/（确定性；--check 在 CI 里发现漂移）
```

`generated/hub/` 的内容（gitignore 掉，不要手改），只有各组件的原生配置：

| 文件 | 内容 |
|---|---|
| `prometheus/prometheus.yml` | 抓取配置（只有 self-hosted 部署有） |
| `alloy/config.alloy` | 抓取配置（只有 grafana-cloud 部署有） |
| `prometheus/rules/hub.rules.yml` | 各资源的信号、`MetricsSourceDown`、拨测、证书、心跳、Watchdog |
| `alertmanager/alertmanager.yml` | 路由、抑制规则、receiver |
| `blackbox/blackbox.yml`、`json_exporter/config.yml` | exporter 配置（用到时才生成） |
| `relay/config.json` | relay 配置（路由、渠道、汇总、映射、查找表、心跳） |
| `email-worker/` | Cloudflare Email Worker（`email_ingest` 包含 `cloudflare-worker` 时才生成） |
| `demo/*.prom` | 演示用的指标样本（有 demo 资源时才生成） |
| `.env.example` | relay 需要的所有环境变量名 |
| `RUNNING.md` | 本次 build 要用的镜像版本、挂载、地址（`hub.endpoints`）和密钥文件清单 |

v0.6.0 起不再生成 `docker-compose.yml` 和 `alert-relay-src/`。v0.7.0 起，keel-stack 也不再提供参考 Compose。v0.8.0 起，CLI 不连接任何组件：重载和检查都由人按 RUNNING.md 操作（[对接已部署的组件 §3–§4](notification-hub-run.md#3-让配置生效重载)）。

## 12. 人工操作：检查、演练、静默、汇总

v0.8.0 起这些都不是 keel-stack 命令。每次 build 生成的 `RUNNING.md` 都给出现成的做法：

- **检查有没有接好**：Prometheus 的 `/targets` 和 `/rules`，Alertmanager 的 Status 页，relay `/healthz` 返回的 `config_sha256` 和 `sha256sum relay/config.json` 比对，再加上每个资源和项目的接线清单（清单内容来自服务商模块的 `checklist` 字段）。
- **演练**：每个级别 `curl POST <alertmanager>/api/v2/alerts` 一条测试告警。
- **静默**：`amtool silence add|query|expire`，或者用 Alertmanager UI。
- **P2 汇总**：带 admin token，`curl <relay>/digest` 查看缓冲，`curl -XPOST <relay>/digest/flush` 立即发送。这两个是 relay 服务自己的端点，一直保留。
- 只有需要拉数值的服务商才需要只读凭据（[§5](#5-数值类exporter--prometheus-规则)），而且凭据只放在你的环境里。

## 13. v0.4.0 现有功能的新角色

| 现有功能 | 新定位下的角色 | 兼容性 |
|---|---|---|
| `health.yml`、`stack.yml` 的 `providers:`、`services:`、`health_sources` | **v0.10.0 删除**：keel v3 不再生成 `health.yml`。服务写在 `projects:` 里 | `validate` 报错并说明改用 `projects:` |
| `plan` / `apply`（Sentry、Better Stack） | **v0.8.0 删除**：改为按 RUNNING.md 的接线清单在服务商界面里操作 | 命令打印一行提示，退出码 2 |
| `doctor`、`verify`、`silence`、`digest`、`deploy`、`notify-test` | **v0.8.0 删除**：改为 [§12](#12-人工操作检查演练静默汇总) 的人工做法 | 命令打印一行提示，退出码 2 |
| alert-relay `/webhook/alertmanager`、`/webhook/grafana` | 就是中枢的出口 | 不变 |
| alert-relay `/webhook/sentry`、`/verify/sentry` | **v0.10.0 删除**，改用 `/ingest/sentry` | 返回 404 |
| `sync` / `up` 和自建可观测栈（presets、6 个槽位） | **v0.7.0 删除**：keel-stack 只接入已部署的组件 | 旧命令给出迁移提示后退出（退出码 2） |
| Contracts A / B / C（与 keel 的约定） | 不受影响 | 不变 |

## 14. 改动频率

| 部分 | 多久改一次 | 改的时候做什么 |
|---|---|---|
| 核心组件（Prometheus、Alertmanager、exporter、relay 框架、接入引擎、生成器） | 几乎不改 | 升级镜像版本时，同步更新 `tests/install_upstream_tools.sh` |
| 渠道 | 很少改 | 实现渠道接口，然后注册（[§18.5](#185-通知渠道-provider)） |
| 服务商模块和映射文件 | 加服务商时 | **加文件就行**，不改代码 |
| 分级规则 | 业务变化时 | 改 `stack.yml` 里的阈值，或映射文件里的 `severity_rules` |
| 项目和资源 | 经常改 | 改 `stack.yml`，执行 `build`，然后让运行中的组件重新加载配置 |

## 15. 不做什么

- **值班排班和电话：** 交给 Better Stack 或 PagerDuty，它们是 P0 的升级出口。
- **自建数据库，以及替你创建或托管服务商资源：** 不做。PR #27 早先的"能力框架"、密钥中心、Dokploy 同步、服务商支持矩阵都已放弃。
- **复杂看板：** 以后可以用 Grafana 读同一份指标，列为后续工作。
- **MCP：** 所有功能都走 HTTP。MCP 只作为以后的一个可选方向：用 AI 诊断，把诊断结果附在告警卡片上。
- **分析错误内容或业务数据：** 映射文件只取 ID、标题、级别和链接。

## 16. 测试

| 测试 | 覆盖内容 |
|---|---|
| `tests/test_core.py` | 三个命令（init 的两个模板都能通过 validate 和 build、不覆盖已有文件；validate 能发现各类格式错误；被删命令的退出码和提示）；所有示例都能 validate 和 build；relay 的基础端点 |
| `tests/test_channels.py` | 每个注册的渠道都要过：配置检查、触发和恢复两种卡片、超长截断、请求体里没有凭据、回执判断、429 重试 |
| `tests/test_relay_hub.py` | 接入引擎；每个内置映射文件的 `examples`；relay 的接入鉴权（签名、ingest token、空密钥拒收）、一个级别多个 webhook、卡片转义、P2 缓冲（含重启后恢复、手动发送、定时、时区、不 @ 人）、心跳、Watchdog 才 ping 死信开关、并发热重载、后台任务随重载重启 |
| `tests/test_hub.py` | build 的确定性、生成文件里没有凭据、只生成原生配置；镜像版本一致；配置校验；数值来源、事件来源、邮件来源（HTTP、RFC 822、IMAP、用 node 跑生成的 Worker）、告警引擎 API（接入告警的格式）、部署目标（共用文件相同、RUNNING.md 给出人工步骤）的一致性测试；核心代码里不出现服务商、渠道、部署目标名字的分支 |
| `tests/upstream_validate.py` | 用两种部署目标构建示例，再用 promtool、amtool、blackbox_exporter 校验生成结果；为每个服务商模块生成 promtool 单元测试，验证 P0/P1/P2 阈值按声明触发 |

## 17. 决定（可覆盖）

以下是 owner 拍板的默认做法。每一条都可以在 `stack.yml` 里覆盖，覆盖方式写在最后一列。

| # | 问题 | 决定 | 怎么覆盖 |
|---|---|---|---|
| 1 | 接入层放在哪里 | 作为 alert-relay 的端点，不拆成单独的服务 | — |
| 2 | P2 怎么汇总 | relay 每天定时汇总，默认 09:00，时区可配；缓冲写在本地文件里，重启不丢。Alertmanager 长间隔方式也保留为选项 | `hub.digest: {mode: alertmanager}`；`at`；`hub.timezone` |
| 3 | P0 要不要呼叫外部工具 | 默认不转，未恢复时每 30 分钟重复提醒。Better Stack、PagerDuty 可以列在 `notify.P0` 里 | `hub.repeat.P0`；`notify.P0` |
| 4 | 邮件怎么接入 | 默认用 Cloudflare Email Worker（代码由 keel-stack 生成和维护），同时提供通用 HTTP 端点。v0.5.0 也实现了 IMAP | `hub.email_ingest` |
| 5 | Supabase 的凭据 | 接受用 secret key，只放在中枢的环境变量里，文档写清风险。没有 key 时只用邮件推送 | 删掉 `credentials` 即可关闭拉取 |
| 6 | 推和拉重叠 | 用同一个 `alertname`，由 Alertmanager 抑制、去重 | 改映射文件里的 `alertname` |
| 7 | 时序库 | Prometheus（兼容范围见 [§18.4](#184-告警引擎)） | — |
| 8 | 默认阈值 | 磁盘 80/95%；拨测失败：critical 项目 3 分钟报 P0，其他 5 分钟报 P1；响应慢：超过 2 秒报 P2；证书剩余 14/7/2 天分别报 P2/P1/P0；心跳超过 `max_age` 报 P1 | `resources.*.pull`、`hub.probe_signals` |
| 9 | "#112" 是什么 | 是 bot 内部的事项编号，需求是 relay 支持 Slack、Telegram、Discord（加上已有的飞书） | — |
| 10 | Sentry 走哪条路 | 走 `/ingest/sentry`，经过 Alertmanager，只认签名。旧的 `/webhook/sentry` 在 v0.10.0 删除 | — |
| 11 | `plan` / `apply` 等连接外部的命令 | v0.8.0 删除：CLI 只做格式校验和生成配置（owner 决定），其余由人操作 | — |
| 12 | 部署方式 | 自建是一等支持。Grafana Cloud 也已实现并支持自动上传，但上传接口还需要在真实 stack 上核实。**keel-stack 只接入已部署的组件**：不生成 Compose，不启动任何容器（v0.6.0），也不提供参考部署文件（v0.7.0）；relay 以公开镜像 `ghcr.io/neobangllc/keel-stack-relay` 发布 | `hub.target`；对接方式见 [对接已部署的组件](notification-hub-run.md) |
| 13 | Email Worker 代码 | 由 keel-stack 生成和维护 | — |
| 14 | 项目以哪里为准 | 只在团队 `stack.yml` 的 `projects` 里声明（v0.10.0 删除了 `health_sources` 自动发现） | — |
| 15 | 通知怎么配 | 只按级别配 webhook（`notify: {P0, P1, P2}`），渠道按 URL 识别；不按项目分群，没有静音时段（owner 决定，v0.10.0） | `{ url, channel, at }` 写明渠道或 @ 人 |

## 18. 接口一览

所有外部组件都通过 provider 隔开。核心代码（`keel_stack/ingest.py`、`keel_stack/hub/model.py`、`render.py`、`build.py`、`cli_hub.py`）里没有按服务商、渠道或部署目标名字分支的代码，这些名字只出现在注册表和数据文件里。`tests/test_hub.py` 会检查这一点。

### 18.1 数值来源 provider

- **约定：**
  - 数据源输出 Prometheus 文本格式（exposition format）。可以是服务商自带的接口、json_exporter，也可以是自己写的 exporter。
  - 每个服务商一个模块文件 `providers/<name>.yml`，写明：
    - `provider`、`id_field`（资源里的 ID 字段，比如 Supabase 的 `project_ref`）、`native_notifications`；
    - `credentials`：每项写明 `required_for: pull|verify`；
    - `pull.kind`：`prometheus`（写 `address`、`metrics_path`、`scheme`、`basic_auth`）、`json_exporter`（写 `targets[]` 的 `url` 和 `metrics[]` 的 JSONPath，以及 `basic_auth` 或 `bearer`）或 `blackbox`；
    - `pull.signals.<信号>`：`alertname`、`expr`（用 `%(sel)s` 作为选择器占位符）、`direction`、`levels: {P0|P1|P2: 阈值}`、`for`、`summary`、`runbook_url`；
    - `demo_samples` 或 `test_samples`：每一级的示例指标。
- **内置：** `supabase`、`upstash`、`resend`、`json`（通用）、`blackbox`。
- **怎么新增：** 能用 JSON API 或现成接口的，**加一个文件**就行，放进 `hub.providers_dir`，或者提交到 `keel_stack/hub/providers/`。需要自己写 exporter 的，exporter 要输出 Prometheus 格式；模块里用 `kind: prometheus` 指向它，并在你的运行环境里把这个 exporter 跑起来。
- **要过的测试：**
  - `tests/test_hub.py` 第 3 部分：信号格式正确，样本覆盖了表达式里用到的所有指标；
  - `tests/upstream_validate.py`：根据样本生成 promtool 单元测试，每一级的样本必须触发声明了这一级的所有信号，正常样本什么都不触发。

### 18.2 事件来源 provider

- **约定：** 一个映射文件，把事件转换成**统一事件模型**：
  - 标签：`provider`、`project`、`resource`、`severity`（即"级别"，取 P0/P1/P2）、`alertname`，加上映射文件自定义的标签；
  - 注解：`title`、`url`（可选 `description`）；
  - 状态：`firing`，或者 `resolved`（命中 `resolve.when` 时 `endsAt=now`）。

  映射文件的字段：

  | 字段 | 说明 |
  |---|---|
  | `provider`、`kind`、`name` | 服务商；`webhook` 或 `email`；`name` 决定接入地址 `/ingest/<name>` |
  | `verify` | `hmac_sha256`（可选 `prefix`，比如 `sha256=`）或 `timestamped_hmac_sha256`，写 `header` 和 `secret_env` |
  | `match` | 条件可以是 `jsonpath`、`jsonpath_not`（这些值不命中）、`same`（两个字段相等且非空，比如分支等于默认分支）、`header`、`from`、`subject_any`、`text_any`、`require_auth` |
  | `alert` | `alertname`、`severity`、`severity_rules`、`labels`、`annotations`。每个值可以写成 `value`、`jsonpath`、`template`、`from` 加 `regex`，再加 `lookup`（查 `resources.by_id`、`projects.by_alias`、`projects.tier`；写列表时依次查）、`lookup_miss`（第一张表查不到时用的模板）、`map`、`map_default`（没有映射到时的值）、`default`、`max_chars`。先查表，再 `map`。`severity` 也可以写成这样的取值规则（结果必须是 P0/P1/P2） |
  | `resolve` | `when`、`after` |
  | `examples` | 测试用例 |
- **内置：** `sentry.webhook`、`stripe.webhook`、`github.webhook`、`supabase.email`。
- **怎么新增：** **加一个文件**，列在 `hub.mappings` 里（或者在服务商模块的 `push` 里引用）。不需要写代码。
- **要过的测试：** 文件里的 `examples` 必须全部通过：命中或不命中、标签符合预期、状态正确，并且符合统一事件模型。内置映射文件由 `tests/test_relay_hub.py` 检查，`examples/` 下的由 `tests/test_hub.py` 检查。

### 18.3 邮件接入 provider

- **约定：** 统一的请求 `POST /ingest/email`，在 `Authorization` 头里带 `ALERT_RELAY_INGEST_TOKEN`。请求体有两种：
  - JSON `{from, subject, text, received_at, auth?}`；
  - `Content-Type: message/rfc822` 的原始邮件，relay 会把它解析成同样的字段。
- **内置：**
  - Cloudflare Email Worker（生成在 `email-worker/`）；
  - 通用 HTTP；
  - IMAP：relay 内部轮询，按同样的流程处理。
- **怎么新增：** 新的邮件来源只要按上面的约定 POST 就行，不需要改 relay。如果要在 relay 内部实现（像 IMAP 那样），就调用同一个 `process_ingest`。
- **要过的测试：** `tests/test_hub.py` 第 5 部分：原始邮件的解析（包括 multipart 邮件优先取纯文本部分）、JSON 请求体的规范化、IMAP（用模拟服务器）、用 node 运行生成的 Worker（检查 token、Content-Type、备用邮箱和退信行为）。

### 18.4 告警引擎

- **约定：**
  - 送入：Alertmanager API v2 `POST /api/v2/alerts`，请求体是 postableAlert（`labels`、`annotations`、`startsAt`、`endsAt`）；
  - 送出：Alertmanager webhook（payload version 4）发到 relay 的 `/webhook/alertmanager`；
  - 静默：API v2 的 `/api/v2/silences`。
- **兼容范围：** 规则是标准 Prometheus 规则，Alertmanager 配置是标准格式，所以：
  - **VictoriaMetrics + vmalert** 可以直接读同一份规则；vmalert 把告警发给 Alertmanager。
  - **Grafana Mimir**（包括 Grafana Cloud）支持规则 API 和 Alertmanager API v2；这就是 `grafana-cloud` 部署目标的做法。
  - Alertmanager 必须是 v0.25 以上，因为配置里用了 `matchers` 语法。
  - Grafana-managed alerting 不在兼容范围内，它用的是另一套规则格式。
- **要过的测试：** `tests/test_hub.py` 第 6 部分：接入生成的告警符合 postableAlert 格式；演练和静默在模拟的 API v2 上能跑通；生成的配置能通过 promtool 和 amtool。

### 18.5 通知渠道 provider

- **约定：** 继承 `keel_stack.notify.Channel`，实现四个方法：
  - `config_errors(entry, env) -> [问题]`：检查 `notify` 条目是否写齐了这个渠道需要的设置，`validate` 用它；
  - `target(entry, env) -> Target`：返回目标 URL，以及 chat_id、签名密钥、routing key；
  - `render(card, target) -> payload`：把一个告警组（`Card`：标题、正文、级别、状态、颜色、链接、@ 列表）渲染成这个渠道的 JSON；
  - `receipt(status, body) -> (ok, retryable, detail)`：判断是否送达、是否可以重试。

  另外声明这些属性：`required_env`、`max_chars`、`sample_ok`；`escape(text)` 和 `unsafe_output`：外部文字（relay 用 `notify.untrusted()` 标出）怎么转义，以及转义失败时会出现的 @ 或链接写法；`url_pattern` 和 `sample_url`：哪些 webhook 地址属于这个渠道（用于自动识别）。HTTP 发送、重试和 fallback 由共用的 `send_reliable` 负责，出站请求不跟随重定向。
- **内置：** `feishu`、`slack`、`telegram`、`discord`、`webhook`（通用），以及 `pagerduty`、`betterstack`。
- **怎么新增：** 写一个子类，调用 `register_channel()`。**不用改 relay，也不用改其他渠道。**
- **要过的测试：** `tests/test_channels.py` 会遍历注册表，对每个渠道检查：配置检查、触发和恢复卡片、超长截断、请求体里没有凭据、回执判断（429 和 5xx 可以重试，4xx 不可以）、经 `send_reliable` 发送时 429 之后能重试成功、3xx 不跟随、恶意外部文字（`<at id=all>`、`<!channel>`、`@everyone`、Markdown 链接等）渲染后不会生效、`sample_url` 能被识别为这个渠道。

### 18.6 部署目标

- **约定：** 继承 `keel_stack.hub.targets.base.Target`，实现：
  - `config_errors(hub)`；
  - `relay_endpoint(hub)`：Alertmanager 怎么访问 relay；
  - `ingest_alertmanager_url(hub)`：relay 把接入的告警发到哪里；
  - `manual_steps(hub)`：RUNNING.md 里怎么把配置应用到这个目标（self-hosted 用 curl 重载，Grafana Cloud 用 mimirtool 上传）；
  - `components(hub)`：要运行的抓取或评估组件（写进 `RUNNING.md`）；
  - `render(hub, common)`：只生成这个目标特有的文件（抓取配置）；
  - 目标只生成配置，不部署、不上传、不连接任何东西。

  规则、Alertmanager 配置、relay 配置和映射文件由共用层生成，部署目标不能改。
- **内置：** `self-hosted`、`grafana-cloud`。
- **怎么新增：** 写一个子类，在 `keel_stack/hub/targets/__init__.py` 里调用 `register_target()`。
- **要过的测试：** `tests/test_hub.py` 第 7 部分：每个部署目标都能构建，且只生成原生配置（没有 Compose，没有 relay 源码）；所有目标的规则、relay 配置、Alertmanager 路由和抑制规则都相同；RUNNING.md 给出这个目标的人工步骤。

## 19. 需核实

下面这些只按官方文档实现，还没有用真实账号验证：

| 项目 | 现在的假设 | 怎么核实 |
|---|---|---|
| Supabase 磁盘指标的挂载点 | `node_filesystem_*{mountpoint="/data"}` | 用 `curl -u service_role:$KEY https://<ref>.supabase.co/customer/v1/privileged/metrics` 看一次 |
| Supabase 通知邮件 | 发件人是 `*@supabase.com` / `*@supabase.io`；标题包含 disk、read-only 等关键词 | 用第一封真实邮件核对 |
| Supabase 自动扩容的触发比例 | 没有用到；默认阈值 95% → P0 | 看 Supabase 的定价和文档 |
| Upstash 字段 | stats 的 `current_storage`、database 的 `db_disk_threshold`（取自官方 OpenAPI） | 用真实账号 curl 一次 |
| Resend 字段 | `GET /usage` 的 `emails.monthly.used` 和 `emails.monthly.limit` | 同上 |
| Grafana Cloud | mimirtool 上传规则和 Alertmanager 配置；relay 接入用 `{am}/alertmanager/api/v2/alerts` | 用一个免费 stack 跑一次 RUNNING.md 里的 mimirtool 命令 |
| Better Stack Incoming webhook | 用 `incident.id` 作为 Alert ID，`incident.status` 包含 `resolved` 时恢复 | 在 Better Stack 界面里配置并测试 |
| Sentry issue webhook 的字段 | `data.issue.{id,title,level,culprit,web_url,project.slug}`；签名头 `Sentry-Hook-Signature` | 在 Sentry 的 internal integration 上看一次真实 payload |
| json-exporter 镜像标签 | `prometheuscommunity/json-exporter:v0.7.0` | 拉取镜像试一次 |
