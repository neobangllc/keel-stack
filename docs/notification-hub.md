# 告警通知中枢设计（Notification Hub）

> **状态：设计草案（draft）。** 本文只描述设计，不对应已实现的代码。现有命令（`sync`、`plan`、`apply`、`doctor`、`verify`、`setup`）和 v0.4.0 的 `health.yml` 行为都不变。[开放问题](#17-开放问题需要-owner-拍板)列出了还没决定的事项。
>
> 本文替代了 PR #27 早先的"能力框架"草案。能力契约、`apply` 建资源、Infisical 密钥中心、Dokploy 同步、服务商支持矩阵都已删除，压缩成 [§15 不做什么](#15-不做什么)。
>
> 示例（只是示例，不接入代码）：[`examples/notification-hub/`](../examples/notification-hub/README.md)。其中 `rendered/` 下的 Prometheus 规则、Prometheus 配置、`alertmanager.yml` 和 blackbox 配置，会在 CI 里用 `promtool` / `amtool` / `blackbox_exporter` 校验，磁盘规则还带 `promtool test rules` 单元测试。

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
11. [keel-stack 的交付物：配置生成](#11-keel-stack-的交付物配置生成)
12. [doctor 与演练（次要）](#12-doctor-与演练次要)
13. [v0.4.0 现有功能的新角色](#13-v040-现有功能的新角色)
14. [改动频率](#14-改动频率)
15. [不做什么](#15-不做什么)
16. [实施顺序](#16-实施顺序)
17. [开放问题（需要 owner 拍板）](#17-开放问题需要-owner-拍板)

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
| 与 keel 的分工 | keel 管仓库侧（`keel.yml`、CI、发版、生成 `health.yml`）。keel-stack 读 `health.yml` 里的探测地址和心跳，转成中枢的采集项（[§13](#13-v040-现有功能的新角色)） |

**团队级。** 一份 `stack.yml` 管一个团队的多个项目。多个项目共用的资源（比如 10 个项目共用一个 Supabase）只在 `resources` 里写一次，项目按名字引用，告警按资源发一次，不会按项目重复发 10 次。

## 2. 什么时候走中枢

原则：**服务商自带的通知能送到团队的群，就用它自带的；送不到，才走中枢。**

| 服务商的通知能力 | 怎么处理 | `stack.yml` 写法 |
|---|---|---|
| 自带通知，能发到团队用的渠道（例如团队用 Slack，而 Better Stack 支持 Slack），并且能设阈值 | **用服务商自带的。** 中枢只记录"已覆盖"，doctor 里显示为已接入 | `delivery: native` |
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

**为什么事件也进 Alertmanager，而不是由接入层直接发到群里：** 这样分组去重、恢复、静默、抑制、分级路由都只有一套。值班的人只需要学一个地方怎么静默告警。现有的 `/webhook/sentry → 飞书` 直连路径保留用于兼容（[§13](#13-v040-现有功能的新角色)），新配置默认走 Alertmanager。

## 4. 统一分级与标签

### 4.1 三个级别

每条告警必须带 `severity`，值只有三个：

| 级别 | 含义 | 出口 | Alertmanager 节奏（示例默认值） |
|---|---|---|---|
| **P0** | 立刻处理 | p0 群，卡片里 @ 值班的人。可选升级：同时转给 Better Stack 或 PagerDuty，由它们负责确认、排班和电话；未确认时的升级也由它们处理（[§7.2](#72-p0-升级)） | `group_wait 10s`，`group_interval 1m`，`repeat_interval 30m` |
| **P1** | 当天处理 | p1 群 | `group_wait 30s`，`group_interval 5m`，`repeat_interval 4h` |
| **P2** | 本周处理 | 每日汇总（两种做法的取舍见 [§7.3](#73-p2-每日汇总两种做法)） | `group_interval 24h`，`repeat_interval 24h` |

relay 已经认识 `P0` / `P1` / `P2`，并把 `critical`、`warning` 等写法归一到这三个级别（见 `services/alert-relay/app.py` 里的 `normalize_severity`）。新设计只需要把 P2 的默认路由从 `p1_ops` 改到新的 `p2_digest`。

### 4.2 标签规范

规则和映射文件都按同一套标签输出，Alertmanager 的分组和抑制依赖它：

| 标签 | 必填 | 含义 |
|---|---|---|
| `alertname` | 是 | 问题的名字。同一问题的不同级别用**同一个** `alertname`，比如磁盘 80% 和 95% 都叫 `SupabaseDiskUsageHigh`，这样抑制规则才能让 P0 盖住 P1 |
| `severity` | 是 | `P0` / `P1` / `P2` |
| `provider` | 是 | `supabase`、`sentry`、`blackbox` …… |
| `resource` | 共用资源必填 | `stack.yml` 里 `resources` 的名字，比如 `supabase-main` |
| `project` | 属于单个项目时必填 | `stack.yml` 里 `projects` 的名字 |
| `signal` | 是 | `metric`（规则产生）/ `event`（接入层产生）/ `meta`（中枢自己的健康） |
| `route` | 否 | 显式指定 relay 路由，覆盖按级别选路由（现有行为） |

注解（annotations）里放给人看的内容：`summary`、`description`、`runbook_url`、`url`。高基数的值（issue ID、发票号）可以放在**事件类**告警的标签里，因为它们只进 Alertmanager，不进 Prometheus 时序库；数值类规则则不能这样做。

## 5. 数值类：exporter → Prometheus 规则

适用于：磁盘、额度、可用率、响应时间、心跳年龄、证书剩余天数。

### 5.1 先用现成的

| 来源 | 什么时候用 | 例子 |
|---|---|---|
| **服务商自带的 Prometheus 接口**，直接 scrape | 服务商提供了 | Supabase Metrics API（[§8.1](#81-拉scrape-supabase-指标接口)） |
| **`prometheus-community/json_exporter`** | 服务商只有 JSON API。每个服务商写一个 module 配置，用 JSONPath 取字段 | Upstash 用量（示例 `rendered/json_exporter/config.yml`，字段名需核实） |
| **`blackbox_exporter`** | 拨测、响应时间、TLS 证书剩余天数 | 每个项目的 `/healthz` |
| **relay 的心跳端点** | 定时任务每次跑完 ping 一下，relay 把最后一次时间暴露成指标 | `keel_heartbeat_last_seen_timestamp_seconds{heartbeat=...}` |
| **小 exporter**（自己写） | 认证要换票据、要翻页汇总、要组合多个接口，json_exporter 做不到时 | 按需，每个一个小服务 |

### 5.2 服务商模块文件

keel-stack 为每个服务商提供一个模块文件（示例：[`examples/notification-hub/providers/supabase.yml`](../examples/notification-hub/providers/supabase.yml)），里面写：

- `pull`：怎么采集（直接 scrape、json_exporter module 或 blackbox）、要哪些凭据、默认的记录规则（recording rule）和阈值；
- `push`：这个服务商对应的映射文件；
- `native_notifications`：这个服务商自己能把通知发到哪些渠道（用于 [§2](#2-什么时候走中枢) 的判断）。

团队在 `stack.yml` 里只需要写"哪个资源、用哪些信号、阈值是否改"。加一个新服务商等于加一个模块文件和一个映射文件，核心组件不用改（[§14](#14-改动频率)）。

### 5.3 凭据按需

只有需要拉数值的服务商才需要 token，而且优先用只读的。只走推送或用服务商自带通知的资源，中枢不需要它的任何凭据。凭据只以 `${VAR}` 写在 `stack.yml` 里，运行时作为 Compose secrets 挂进容器（`/run/secrets/...`），生成的配置文件里不出现密钥值。这与现有规则一致。

## 6. 事件类：接入层与映射文件

适用于：Sentry 新错误、Stripe 扣款失败、服务商的通知邮件。

### 6.1 接入层做什么

接入层很薄，对每个请求依次做五件事：

1. **验证来源。** Webhook 验签（Sentry 的 `Sentry-Hook-Signature`、Stripe 的 `Stripe-Signature`）或检查 token；邮件检查发件人白名单和 DKIM 结果。
2. **匹配映射文件。** 按路径或发件人选映射文件，按条件过滤。不匹配的直接丢弃，并计数。
3. **转换。** 按映射文件用 JSONPath 取字段，生成标签、注解和级别。
4. **决定恢复。** 这是恢复事件，就以相同标签发送 `endsAt=now`；否则设 `endsAt = now + after`，让告警到时自动结束。
5. **投递。** `POST` 到 Alertmanager 的 `/api/v2/alerts`。

接入层不保存状态。去重靠 Alertmanager：标签相同就是同一条告警，重复的事件只会刷新 `endsAt`。

**放在哪里：** 建议作为 alert-relay 的新端点（`/ingest/<provider>`、`/ingest/email`、`/heartbeat/<name>`），和 relay 共用镜像、端口和鉴权，小团队可以少运维一个服务。代价是 relay 的职责从"只负责送达"扩大到"接入 + 送达"。是否拆成独立服务列为开放问题。按 AGENTS.md 的规定，发送逻辑仍然只放在 `keel_stack/notify.py`，接入层不发消息，只调用 Alertmanager。

### 6.2 映射文件格式

每个服务商、每种输入一个 YAML 文件。示例：

- [`mappings/supabase.email.yml`](../examples/notification-hub/mappings/supabase.email.yml)
- [`mappings/sentry.webhook.yml`](../examples/notification-hub/mappings/sentry.webhook.yml)
- [`mappings/stripe.webhook.yml`](../examples/notification-hub/mappings/stripe.webhook.yml)

| 字段 | 含义 |
|---|---|
| `provider`、`kind` | 服务商；`webhook` 或 `email` |
| `path` | Webhook 的接入路径，比如 `/ingest/sentry` |
| `verify` | 验签方式和密钥（`${VAR}`） |
| `match` | 过滤条件。Webhook 用 JSONPath 或请求头；邮件用 `from`（glob）、`subject_any`（关键词）、`require_auth`（如 `dkim=pass`） |
| `alert.alertname` | 固定值，或从 JSONPath 映射 |
| `alert.severity` / `severity_rules` | 默认级别，以及按条件覆盖的规则（第一条命中的生效） |
| `alert.labels` / `annotations` | 每个值可以是 `value`（固定值）、`jsonpath`、`from`（邮件的 subject / text）+ `regex`、`lookup`（查 `stack.yml`，比如 Supabase project ref → 资源名）、`template` |
| `resolve.when` | 什么事件表示恢复（例如 Sentry 的 `action: resolved`、Stripe 的 `invoice.paid`、邮件标题含 `resolved`） |
| `resolve.after` | 没有恢复事件时，多久后自动结束 |
| `dedup.key` | 哪些标签决定"是同一条告警" |

**约束：** 映射文件只能从事件里取 ID、标题、级别、链接这类字段，放进注解的正文要截断（`max_chars`）。不取金额、卡号、用户数据。这与原有原则一致：中枢只负责通知，不分析业务数据。

### 6.3 恢复判断

| 情况 | 做法 |
|---|---|
| 服务商会发恢复事件（Sentry 问题已解决、Stripe 后续付款成功） | `resolve.when` 命中后，以相同标签发送 `endsAt=now`，Alertmanager 随后发出恢复通知 |
| 服务商不发恢复事件（大多数通知邮件） | `resolve.after` 到时自动结束。期间同样的事件再来，就延长 `endsAt` |
| 数值类 | 不需要处理，规则不再满足时，Prometheus 自己会让告警恢复 |

### 6.4 邮件接入

很多服务商的平台告警只发邮件，而且只发到账号邮箱。可选方案如下：

| 方案 | 怎么做 | 优点 | 缺点 |
|---|---|---|---|
| **A. Cloudflare Email Routing + Email Worker（建议）** | 在团队域名上建一个地址，比如 `alerts@hub.acme.dev`；在账号邮箱里设置"按发件人自动转发"到这个地址；Email Worker 用 postal-mime 解析，只取发件人、标题、正文前若干字和 `Authentication-Results`，带 token `POST` 到 `/ingest/email` | 免费；不需要自己收邮件；邮件到达后几秒内就能处理 | 需要团队域名托管在 Cloudflare；有一小段 Worker 代码要维护（keel-stack 可以生成）；Worker 投递失败时，这封邮件会被退回，所以 Worker 要同时转发一份到备用邮箱 |
| B. IMAP 轮询 | 接入层用 IMAP（或 IDLE）读一个专用邮箱 | 不用改 DNS，任何邮箱都能用 | 要保存邮箱密码或应用专用密码；有轮询延迟；接入层就变成有状态的了（要记住读到了哪一封） |
| C. 第三方入站邮件解析（Postmark、Mailgun、SendGrid Inbound） | 由第三方把邮件转成 Webhook | 不用写代码 | 多一家付费服务商，也多一个凭据 |
| D. 不接邮件 | 只靠数值类覆盖 | 最简单 | 服务商的公告、账单、额度通知收不到 |

**安全：** 映射文件的 `match.from` 白名单加上 `require_auth: [dkim=pass]`，防止伪造的邮件触发告警。`/ingest/email` 用独立的 token（`HUB_EMAIL_INGEST_TOKEN`）。

## 7. 出口：Alertmanager → alert-relay → 渠道

### 7.1 Alertmanager 路由

完整示例：[`rendered/alertmanager/alertmanager.yml`](../examples/notification-hub/rendered/alertmanager/alertmanager.yml)（已用 `amtool check-config` 校验）。

- **按 `severity` 分三条路由**，每条的 `group_wait`、`group_interval`、`repeat_interval` 不同（见 [§4.1](#41-三个级别)）。三条路由的 receiver 都指向 relay，relay 再按级别选渠道。
- **`group_by: [alertname, resource, project]`**：同一个资源的同一个问题合成一条消息。
- **抑制（inhibit）**：
  - 同一问题，P0 盖住 P1 和 P2，P1 盖住 P2（`equal: [alertname, resource, instance]`）；
  - 拨测失败时，盖住同一地址的"响应慢"告警。
- **静默（silence）**：用 Alertmanager 自带的界面或 `amtool silence add`。中枢不另做一套。
- **Watchdog**：一条永远在触发的告警，发到 relay 的 `/webhook/watchdog`，relay 收到后去 ping 一个外部的死信开关（dead man's switch，比如 Better Stack 心跳）。如果 Prometheus、Alertmanager 或 relay 任一环节挂了，外部开关就会报警。relay 现有的 deadman 线程可以复用。

### 7.2 P0 升级

Alertmanager 没有"确认"（acknowledge）的概念，所以"未确认就升级"不由中枢实现，交给专门的值班工具：

| 做法 | 说明 |
|---|---|
| **P0 同时发给 Better Stack 或 PagerDuty（建议）** | 在 P0 路由的 receiver 里再加一个出口（Alertmanager 原生支持 `pagerduty_configs`；Better Stack 有 Alertmanager / Webhook 接入）。确认、排班、电话、未确认升级都由它们处理；飞书群照常收到卡片 |
| 只发飞书，靠 `repeat_interval 30m` 重复提醒 | 零成本，但不能真正升级，也没有电话 |
| relay 自己实现确认和升级 | 不建议：relay 会变成有状态的系统，等于重新做一个值班系统 |

### 7.3 P2 每日汇总：两种做法

| | A. Alertmanager 长间隔（示例默认） | B. relay 定时汇总 |
|---|---|---|
| 做法 | P2 路由 `group_by: [severity]`、`group_wait: 10m`、`group_interval: 24h`、`repeat_interval: 24h` | relay 每天在固定时间（比如 09:30）调用 Alertmanager 的 `GET /api/v2/alerts?filter=severity="P2"&active=true`，把当前还在触发的 P2 告警汇成一条消息；P2 路由的 receiver 设为空，不直接发送 |
| 要写代码吗 | 不用 | relay 加一个定时任务和一个汇总卡片模板 |
| 什么时候发 | 第一条 P2 出现大约 10 分钟后发一次，之后每 24 小时最多一次。时间不固定，取决于第一条告警是什么时候出现的 | 每天固定时间发 |
| 新的 P2 | 要等到这一组的下一个 24 小时周期，最长等 24 小时 | 第二天的汇总里出现 |
| 已经恢复的 P2 | 不显示（`send_resolved: false`） | 不显示：只读取当前还在触发的告警 |
| 状态 | Alertmanager 自己保存通知日志 | relay 仍然无状态（每次都从 Alertmanager 读取） |
| 风险 | 汇总卡片太长时会被截断（飞书卡片有长度限制） | relay 挂掉时，当天的汇总就丢了（Watchdog 能发现 relay 挂了） |

建议先用 A：零代码，配置也能通过 amtool 校验。团队要求"每天早上固定时间看到汇总"时再切到 B。用哪一种由 `hub.tiers.P2.digest.mode` 控制。

### 7.4 relay 的新端点和新渠道

**新端点**（都复用现有的 `ALERT_RELAY_WEBHOOK_TOKEN` 鉴权，与现有 `/webhook/*` 的做法相同）：

| 端点 | 用途 |
|---|---|
| `POST /ingest/<provider>` | Webhook 接入（[§6](#6-事件类接入层与映射文件)） |
| `POST /ingest/email` | 邮件接入（Cloudflare Worker 调用） |
| `GET/POST /heartbeat/<name>` | 定时任务 ping；relay 在 `/metrics` 暴露 `keel_heartbeat_last_seen_timestamp_seconds` |
| `POST /webhook/watchdog` | 收到 Watchdog 告警后 ping 外部死信开关 |

**新渠道：Slack（已有，补齐）、Telegram、Discord。** 发送逻辑都写在 `keel_stack/notify.py`，relay 只调用它。原 #112 的需求就在这一部分。我在 brizenchi 名下能访问的仓库里没有找到 #112，下表是按本次任务描述整理的，需要 owner 对照原文补充（见开放问题）。

| 需求 | 飞书（已有） | Slack | Telegram | Discord |
|---|---|---|---|---|
| 接入方式 | 自定义机器人 Webhook，可选签名 | Incoming Webhook | Bot API `sendMessage`（bot token + chat_id） | 频道 Webhook |
| 凭据（`${VAR}`） | `ALERT_WEBHOOK_*`、`FEISHU_SIGN_SECRET*` | `SLACK_WEBHOOK_*` | `TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_*` | `DISCORD_WEBHOOK_*` |
| 格式 | 交互卡片 | Block Kit | HTML `parse_mode`（需要转义） | Embed |
| @ 值班 | `<at user_id>` | `<@U…>` / `<!subteam^…>` | `@username` | `<@id>` |
| 回执判断 | `code == 0`（已有） | HTTP 200 且响应体为 `ok`（已有） | `ok: true` | HTTP 204 |
| 限流 | 按群限流 | 每个 Webhook 约 1 条/秒 | 每个群约 20 条/分钟 | 每个 Webhook 约 30 条/分钟；遵守 `Retry-After` |
| 长度限制 | 卡片大小有限制 | 每个 Block 3000 字符 | 4096 字符 | 描述 4096 字符、内容 2000 字符 |

**共同要求：**

- 一个路由可以同时发到多个渠道（比如 P0 同时发飞书和 Telegram）；
- 每个渠道独立重试，并有 fallback；
- 投递计数按渠道暴露在 `/metrics`；
- 发出的内容不含凭据；
- 原有的 `routes`（路由名 → 环境变量）写法继续有效，视为渠道 `feishu`。

## 8. 第一个例子：Supabase 磁盘（拉 + 推）

完整文件在 [`examples/notification-hub/`](../examples/notification-hub/README.md)。

### 8.1 拉：scrape Supabase 指标接口

| 项 | 值 | 来源 / 状态 |
|---|---|---|
| 接口 | `https://<project_ref>.supabase.co/customer/v1/privileged/metrics` | Supabase 官方 Metrics API 文档；**Beta**，指标名可能变化 |
| 认证 | HTTP Basic：用户名 `service_role`，密码为项目的 secret key（`sb_secret_…`，旧版为 service_role JWT） | 官方文档 |
| 频率 | 每分钟一次 | 官方建议 |
| 指标 | node_exporter 风格的 `node_filesystem_size_bytes`、`node_filesystem_avail_bytes`（Datadog 集成映射为 `supabase.node.filesystem.*`） | **需核实**：数据库所在卷的 `mountpoint` 标签（示例假设是 `/data`）；用 `curl -u service_role:$KEY <接口>` 实际看一次 |
| 凭据风险 | secret key 拥有项目 API 的完整权限，不是只读 | **需核实**是否有只读的指标凭据；列为开放问题 |

规则（[`rendered/prometheus/rules/hub.rules.yml`](../examples/notification-hub/rendered/prometheus/rules/hub.rules.yml)）：

```yaml
- record: supabase:disk_used:ratio
  expr: 1 - (node_filesystem_avail_bytes{job="supabase", mountpoint="/data"}
             / node_filesystem_size_bytes{job="supabase", mountpoint="/data"})
- alert: SupabaseDiskUsageHigh            # 同一个 alertname，P0 抑制 P1
  expr: supabase:disk_used:ratio >= 0.95
  for: 5m
  labels: { severity: P0, signal: metric }
- alert: SupabaseDiskUsageHigh
  expr: supabase:disk_used:ratio >= 0.80 and supabase:disk_used:ratio < 0.95
  for: 15m
  labels: { severity: P1, signal: metric }
- alert: SupabaseMetricsMissing           # 采不到也要报：key 被轮换、项目被暂停
  expr: up{job="supabase"} == 0 or absent(up{job="supabase"})
  for: 15m
  labels: { severity: P1 }
```

`hub.rules.test.yml` 用 `promtool test rules` 覆盖了三种情况：85% 只报 P1，97% 只报 P0，50% 不报。

注：Supabase 付费计划有磁盘自动扩容（具体触发比例和冷却时间需核实）。超过 95% 往往意味着自动扩容没有发生或正在冷却期，所以定为 P0 是合理的。阈值可以在每个资源上覆盖。

### 8.2 推：Supabase 通知邮件

```
Supabase 通知邮件 ──► 账号邮箱（自动转发规则：发件人是 supabase）──► alerts@hub.acme.dev
  ──► Cloudflare Email Routing ──► Email Worker（解析、带 token）──► relay /ingest/email
  ──► mappings/supabase.email.yml（发件人白名单 + DKIM + 标题关键词 → 级别、resource）
  ──► Alertmanager /api/v2/alerts ──► 与拉取到的告警一起分组、抑制 ──► relay ──► 飞书
```

- 匹配：发件人 `*@supabase.com` / `*@supabase.io`，标题含 `disk`、`Disk IO`、`running out` 等（**需核实**，以真实邮件为准）。
- 级别：默认 P1；标题含 `read-only`、`exhausted`、`paused` 时为 P0。
- `resource`：从标题或正文里找 20 位的 project ref，在 `stack.yml` 中查到对应的资源名。
- 恢复：24 小时后自动结束，或者收到标题含 `resolved` 的邮件时结束。
- **与拉取到的告警重叠时**：两边的 `alertname` 不同（`SupabaseDiskUsageHigh` 和 `SupabaseNotice`），所以会各发一条消息。要合并的话，可以让映射文件在关键词命中时输出 `alertname: SupabaseDiskUsageHigh`，由抑制和分组合并。默认是否合并列为开放问题。

## 9. 团队级 stack.yml

完整示例：[`examples/notification-hub/stack.yml`](../examples/notification-hub/stack.yml)。新增三个顶层块，与 v0.4.0 的字段并存：

```yaml
version: 1
name: acme                       # 团队名，作为 Prometheus external label team="acme"
hub:                             # 中枢：部署方式、级别 → 路由、路由 → 渠道、邮件接入
  deploy: self-hosted            # self-hosted | grafana-cloud
  tiers:
    P0: { route: p0_prod, mention: [oncall], escalate: betterstack }
    P1: { route: p1_ops }
    P2: { route: p2_digest, digest: { mode: alertmanager, every: 24h } }
  routes:
    p0_prod: [{ channel: feishu, webhook: "${ALERT_WEBHOOK_P0_PROD}" }]
    p1_ops:  [{ channel: feishu, webhook: "${ALERT_WEBHOOK_P1_OPS}" }]
    p2_digest: [{ channel: feishu, webhook: "${ALERT_WEBHOOK_P2_DIGEST}" }]
  email_ingest: cloudflare-worker
resources:                       # 共用资源只写一次
  supabase-main:
    provider: supabase
    project_ref: abcdefghijklmnopqrst
    credentials: { secret_key: "${SUPABASE_MAIN_SECRET_KEY}" }   # 只有 pull 才需要
    pull: { disk: { warn: 0.80, critical: 0.95 } }
    push: [email]
    used_by: [nichepop, shopkit, ledger]
  betterstack-acme: { provider: betterstack, delivery: native }
projects:
  nichepop:
    tier: critical               # 拨测失败：critical → P0，其他 → P1
    probes: [https://nichepop.com/healthz]
    heartbeats: [{ name: nichepop-nightly-export, max_age: 26h }]
    health_sources: [../nichepop/ops/health.yml]   # 也可以从 keel 生成的 health.yml 读
```

规则：

- `resources.<名字>.provider` 必须有对应的服务商模块文件；`pull` 的信号名和默认阈值由模块文件定义，团队只覆盖需要改的值。
- 告警按**资源**发，注解里列出 `used_by` 的项目，所以共用资源出问题只发一次。
- `delivery: native` 的资源不生成采集和接入配置，只在 doctor 里显示为"服务商自带通知"。
- 凭据只允许 `${VAR}`，沿用现有的 `credentials` 校验。

## 10. 两种部署，同一套配置

| | 自建（`hub.deploy: self-hosted`） | Grafana Cloud 免费版（`hub.deploy: grafana-cloud`） |
|---|---|---|
| 跑在哪里 | Dokploy（或任意 Docker 主机）上：Prometheus、Alertmanager、blackbox、json_exporter、alert-relay | 本地只跑 Alloy（采集）、json_exporter、alert-relay；Prometheus（Mimir）和 Alertmanager 由 Grafana Cloud 托管 |
| 规则和路由 | 生成的 `rules/*.yml`、`alertmanager.yml` 挂进容器 | **同样的文件**，用 `mimirtool rules sync` / `mimirtool alertmanager load` 上传（免费版是否支持需核实） |
| 采集配置 | `prometheus.yml` | `config.alloy`（`prometheus.scrape` + `prometheus.exporter.blackbox` + `remote_write`） |
| relay | 内网可达即可（接入端点要公网可达） | 必须公网可达：Grafana Cloud 的 Alertmanager 要能访问它 |
| 成本和限制 | 一台小机器（示例的内存上限合计约 1 GB） | 免费额度（指标序列数、保留时间，以官网为准） |
| 看板 | 以后可以加 Grafana，读同一份指标 | 自带 Grafana |

两种部署的 `stack.yml` 只差 `hub.deploy` 一行。示例：[`rendered/docker-compose.yml`](../examples/notification-hub/rendered/docker-compose.yml)、[`rendered/alloy/config.alloy`](../examples/notification-hub/rendered/alloy/config.alloy)。

## 11. keel-stack 的交付物：配置生成

`keel-stack sync` 读 `stack.yml`（以及 `health_sources`），生成以下文件。和现在一样，它们输出到 gitignore 的 `generated/` 目录，可以确定性地重新生成；示例里改放在 `rendered/` 目录，只是为了能提交进仓库。

| 生成文件 | 内容 |
|---|---|
| `prometheus/prometheus.yml`（或 `alloy/config.alloy`） | scrape 配置：服务商接口、json_exporter targets、blackbox targets、relay 心跳 |
| `prometheus/rules/*.yml` | 告警规则：服务商模块的默认规则加上 `stack.yml` 的阈值覆盖；项目的拨测、证书、心跳规则；Watchdog |
| `json_exporter/config.yml` | 每个用到的服务商一个 module |
| `blackbox/blackbox.yml` | 拨测模块 |
| `alertmanager/alertmanager.yml` | 按级别的路由、抑制、receiver（relay，以及可选的升级出口） |
| `relay/config.json` | 路由 → 渠道、级别 → 路由、@ 映射、心跳列表、接入层设置 |
| `relay/mappings/*.yml` | 用到的映射文件（随包的加上团队自己的） |
| `email-worker/`（`email_ingest: cloudflare-worker` 时） | Email Worker 脚本和 `wrangler.toml` 模板 |
| `docker-compose.yml` | 自建部署；五条底线（restart、mem_limit、日志轮转、healthcheck、保留时间限制）照旧满足 |

`keel-stack check` 会用 `promtool` / `amtool` 校验生成的文件（CI 已有这些工具）。

## 12. doctor 与演练（次要）

doctor 降为次要功能，只回答两个问题：

1. **哪些项目或服务商的通知还没接进来？** 按项目 × 资源列出：
   - 拉：有没有采集，最近一次采集是否成功（读 Prometheus 的 `up`）；
   - 推：有没有收到过事件（读 relay 的接入计数）；
   - 或者标为"服务商自带通知"。
2. **每一级告警有没有出口？** P0 / P1 / P2 各自的路由是否配置了渠道、渠道凭据是否设置、relay 是否可达、Alertmanager 是否加载了对应的 receiver。

**演练（`keel-stack verify`）：** 加 `--yes` 后，向 Alertmanager 发送 P0、P1、P2 各一条测试告警（`alertname=KeelStackDrill`），通过 relay 的投递计数确认每一级都送到了渠道，然后发送恢复。没有 `--yes` 时只打印计划，和现在一样。

doctor 不再读取服务商的状态（Sentry 项目、Better Stack 监控），除非 `plan` / `apply` 那部分仍在使用（[§13](#13-v040-现有功能的新角色)）。

## 13. v0.4.0 现有功能的新角色

| 现有功能 | 新定位下的角色 | 兼容性 |
|---|---|---|
| `health.yml`（schema 1.1，keel 生成） | **探测和心跳的来源。** `probes.*` 变成 blackbox targets，`heartbeats[]` 变成心跳规则，`tier` 决定拨测失败是 P0 还是 P1，`service.name` 变成 `project` / `service` 标签 | 不变。schema 不改，keel 不用改 |
| `stack.yml` 的 `providers:` / `services:` / `health_sources` | 继续有效；`projects.<名字>.health_sources` 是新写法 | 不变 |
| `plan` / `apply`（Sentry、Better Stack） | **可选的接线助手**：帮你把 Sentry 的 Webhook 指向中枢、在 Better Stack 建拨测。不是中枢的核心；没有凭据时中枢照样工作 | 不变。默认的 Webhook 目标以后可以从 `/webhook/sentry` 改为 `/ingest/sentry`（开放问题） |
| `doctor` 的 L0–L3 等级 | 保留；新增"通知覆盖"报告（[§12](#12-doctor-与演练次要)） | 不变 |
| `verify` | 新增"各级出口演练" | 现有的 Sentry / 飞书 / Better Stack 演练保留 |
| alert-relay `/webhook/alertmanager`、`/webhook/grafana`、`/webhook/sentry` | 前两个就是中枢的出口；`/webhook/sentry` 直连路径保留用于兼容 | 不变 |
| 自建可观测栈（presets、6 个槽位、OTel Collector） | 仍然是可选项；中枢的 Prometheus、Alertmanager、blackbox 尽量复用现有的渲染器 | 不变 |
| Contracts A / B / C（与 keel） | 不受影响 | 不变 |

## 14. 改动频率

| 部分 | 多久改一次 | 改的时候做什么 |
|---|---|---|
| 核心组件（Prometheus、Alertmanager、blackbox、json_exporter、relay 的发送逻辑、接入层框架） | 几乎不改 | 升级镜像版本，同步 `tests/install_upstream_tools.sh` |
| 渠道（飞书、Slack、Telegram、Discord） | 很少改 | 在 `keel_stack/notify.py` 里加一个渠道 |
| 服务商模块和映射文件 | 加服务商时 | **加一个模块文件和/或一个映射文件**，不改代码 |
| 分级规则（阈值、哪个算 P0） | 业务变化时 | 改 `stack.yml` 里的阈值或映射文件里的 `severity_rules` |
| 项目和资源 | 经常改 | 改 `stack.yml` 的 `projects` / `resources`，然后 `keel-stack sync` |

## 15. 不做什么

- **不做"能力框架"**（PR #27 早先的草案）：不定义能力契约，不用 `apply` 建服务商资源，不镜像服务商的状态，不做"存在 / 接通 / 有数据"三类检查，不维护服务商支持矩阵。
- **不做密钥中心和部署同步**：不接 Infisical，不往 Dokploy 或 GitHub Secrets 同步密钥。凭据还是 `${VAR}` 加环境变量或 `.env`。
- **不做值班排班和电话**：交给 Better Stack 或 PagerDuty（[§7.2](#72-p0-升级)）。
- **不自建数据库**，也不替你托管服务商资源。
- **不做复杂看板**：以后可以用 Grafana 读同一份指标，列为后续工作。
- **不分析错误内容或业务数据**：映射文件只取 ID、标题、级别和链接。
- **不调用 MCP**：实现都走 HTTP（Prometheus 抓取、Alertmanager API、服务商 Webhook）。MCP 只作为以后的可选方向：用 AI 诊断，把诊断结果附在告警卡片上。
- keel 的"发版后数新 Sentry 问题"仍然属于 keel，不属于中枢。

## 16. 实施顺序

| 阶段 | 内容 | 完成后的效果 |
|---|---|---|
| 1 | `stack.yml` 新增 `hub` / `resources` / `projects` 的 schema；`sync` 生成 Prometheus、规则、blackbox、Alertmanager、relay 配置和 compose（复用现有渲染器）；P2 路由改到 `p2_digest`；CI 用 promtool / amtool 校验生成结果 | 拨测、证书、心跳按 P0/P1/P2 进飞书 |
| 2 | Supabase 模块（直接 scrape）+ 磁盘规则；json_exporter 和第一个 module | Supabase 磁盘拉取告警（第一个例子的"拉"） |
| 3 | relay 接入层：`/ingest/<provider>`、映射文件引擎、Sentry 和 Stripe 映射、`/heartbeat`、`/webhook/watchdog` | 事件类进 Alertmanager |
| 4 | 邮件接入：Cloudflare Email Worker 模板、`/ingest/email`、Supabase 邮件映射 | 第一个例子的"推" |
| 5 | 渠道：Telegram、Discord，补齐 Slack；一个路由发多个渠道；@ 映射 | 非飞书团队也能用 |
| 6 | doctor 的通知覆盖报告；`verify` 的各级出口演练；Grafana Cloud 部署（Alloy + mimirtool） | 次要功能 |

每个阶段都要求 `bash tests/run.sh` 全部通过，新服务商都有模拟服务，测试不访问外部服务。

## 17. 开放问题（需要 owner 拍板）

1. **接入层放在哪里：** 作为 alert-relay 的新端点（本文的建议，少一个服务），还是拆成独立的 `hub-ingest` 服务（职责更清楚）？
2. **P2 汇总默认用哪种：** A（Alertmanager 长间隔，零代码，时间不固定）还是 B（relay 每天定时汇总，时间固定，要写代码）？
3. **P0 升级的默认出口：** Better Stack、PagerDuty，还是默认不升级、只重复提醒？
4. **邮件接入的默认方案：** Cloudflare Email Worker（要求域名托管在 Cloudflare），还是 IMAP？是否两种都支持？
5. **Supabase 凭据：** Metrics API 要用 secret key（完整权限）。是否接受？还是先确认有没有只读凭据，没有就默认只用邮件推送？
6. **推和拉重叠时是否合并：** Supabase 的磁盘通知邮件和拉取到的磁盘告警，是默认合并成同一个 `alertname` 由抑制处理，还是各发一条？
7. **时序库：** 中枢用 Prometheus（本文示例），还是复用现有自建栈默认的 VictoriaMetrics + vmalert（规则格式兼容）？
8. **默认阈值：** Supabase 磁盘是否就用 80% → P1、95% → P0？拨测失败对 critical 项目为 P0（3 分钟）、其他为 P1（5 分钟），证书剩余 14 / 7 / 2 天对应 P2 / P1 / P0，这些默认值是否接受？
9. **原 #112 的需求：** 我没有找到这个编号（不在 keel-stack 和 keel 的 issue 里）。请给出链接，或者确认 [§7.4](#74-relay-的新端点和新渠道) 的渠道需求表是否完整。
10. **`/webhook/sentry` 直连路径：** 新配置是否默认改为经 Alertmanager（`/ingest/sentry`），以及旧路径保留多久？
11. **`plan` / `apply` 的去留：** 作为"可选接线助手"长期保留，还是冻结、不再增加服务商？
12. **Grafana Cloud 免费版：** 是否作为一等支持的部署方式（需要确认免费版能否用 mimirtool 上传规则和 Alertmanager 配置），还是先只支持自建？
13. **生成的 Email Worker 代码：** 是否由 keel-stack 生成并维护（会多一小段 JavaScript），还是只在文档里给出参考写法？
14. **团队级文件与 keel 的关系：** 项目列表是继续从各仓库 keel 生成的 `health.yml` 自动发现（`health_sources`），还是以团队 `stack.yml` 的 `projects` 为准？

---

参考：

- [Supabase Metrics API](https://supabase.com/docs/guides/telemetry/metrics)
- [Supabase Metrics API + Grafana Cloud](https://supabase.com/docs/guides/telemetry/metrics/grafana-cloud)
- [Datadog Supabase 集成（指标名映射）](https://docs.datadoghq.com/integrations/supabase/)
- [Cloudflare Email Workers](https://developers.cloudflare.com/email-routing/email-workers/)
- [prometheus-community/json_exporter](https://github.com/prometheus-community/json_exporter)
- [Alertmanager API v2](https://github.com/prometheus/alertmanager/blob/main/api/v2/openapi.yaml)
