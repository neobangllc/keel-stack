# 能力框架设计（Capability Framework）

> **状态：设计草案（draft）。** 本文只描述设计，不对应任何已实现的代码。现有命令（`sync`、`plan`、`apply`、`doctor`、`verify`、`setup`）的行为不受本文影响。文中的 YAML 字段、契约文件和插件接口都是提案，需要 owner 确认后才会实现。末尾的[开放问题](#13-开放问题需要-owner-拍板)列出了还没决定的事项。
>
> 附带的草案文件（只是示例，不接入代码，也不被测试读取）：
> - 能力契约草案：[`docs/capabilities/`](capabilities/README.md)
> - 完整组合示例：[`examples/saas-starter/stack.yml`](../examples/saas-starter/stack.yml)

## 目录

1. [目标与边界](#1-目标与边界)
2. [术语](#2-术语)
3. [YAML 结构](#3-yaml-结构)
4. [四层设计](#4-四层设计)
5. [检查三类](#5-检查三类存在--接通--有数据进来)
6. [每个能力的契约草案](#6-每个能力的契约草案)
7. [自动化分档与支持矩阵](#7-自动化分档与支持矩阵)
8. [密钥流转](#8-密钥流转)
9. [与现有 health.yml / providers 的兼容与迁移](#9-与现有-healthyml--providers-的兼容与迁移)
10. [与 keel 的边界](#10-与-keel-的边界)
11. [实施顺序](#11-实施顺序)
12. [不做什么](#12-不做什么)
13. [开放问题（需要 owner 拍板）](#13-开放问题需要-owner-拍板)

---

## 1. 目标与边界

### 1.1 目标

keel-stack 现在只管**服务健康**：错误追踪（Sentry）、可用性探测（Better Stack）和告警通知（飞书）。这次扩展后，它要帮一个 SaaS 项目**用一份 YAML 和一个 CLI，把整套托管服务配好**：密钥中心、DNS、数据库、缓存、邮件、错误追踪、可用性、遥测、LLM 观测、产品分析、支付和告警通知。

一句话：**keel 管仓库侧，keel-stack 管服务商账号侧。**

| | keel | keel-stack |
|---|---|---|
| 管什么 | 代码仓库：`keel.yml`、`keel sync`、CI 门禁、发版流程、SDK 初始化代码 | 服务商账号：项目、密钥、DNS 记录、告警规则、监控、Webhook，以及它们之间的接线 |
| 配置文件 | `keel.yml`（每个服务仓库一份） | `stack.yml`（运维仓库一份）+ 各服务的 `health.yml`（由 keel 生成） |
| 典型命令 | `keel sync` | `keel-stack plan` / `apply` / `doctor` / `verify` |

### 1.2 沿用现有引擎，不推倒重来

现有 `plan` / `apply` 引擎（[health contract §10](health-contract.md#10-make-providers-match-the-yaml-keel-stack-plan--keel-stack-apply)）的原则全部保留：

- **无状态文件（no state file）。** 每次运行都通过 API 重新读取各服务商的当前状态，YAML 加上服务商自己的数据就是全部事实。
- **managed-by 标记。** keel-stack 创建的资源带标记（名称前缀 `keel-stack: `、标签、注释或描述，看服务商支持什么）。只有带标记的资源会被修改或删除。手工建的资源只读取、只计数，从不碰。
- **删除必须显式 `--prune`。** 项目、数据库、DNS 区域这类"根资源"即使带了 `--prune` 也不删（同现在的 Sentry 项目）。
- **凭据只以 `${VAR}` 引用。** `stack.yml` 里不出现任何密钥值，只写环境变量名；值从环境变量或 `stack.yml` 旁边的 `.env` 读，不写文件，也不打印。
- **改动服务商的操作默认是 dry-run。** `apply` 需要确认或 `--yes`，`verify` 需要 `--yes`。

### 1.3 关键原则：只做"配置检查"

keel-stack **只检查是否配置好、是否接好**，不分析错误内容，也不分析业务数据。Sentry、Better Stack、Grafana 这些服务自带告警出口，keel-stack 负责把出口接到通知渠道，然后就不管了。

检查分三类（详见 [§5](#5-检查三类存在--接通--有数据进来)）：

1. **存在（exists）**：资源建了没有，比如项目、监控、域名、数据库。
2. **接通（connected）**：服务之间接好没有。例如：
   - DSN、key 已经写进 Infisical，并同步到了 Dokploy；
   - 告警规则指向了通知渠道；
   - Resend 要求的 DNS 记录在 Cloudflare 里，而且 Resend 已验证通过；
   - 备份目标存在。
3. **有数据进来（data，可选，只读）**：最近 N 天是否收到过**任意**事件。它只用来证明 SDK 真的装上了，不看事件内容。

> **边界说明。** keel 现有的"发版后数新 Sentry 问题"（`post-deploy-verify`，`verify_sentry_max_new_issues`）保留在 keel 里，作为 keel 的可选功能，**不属于 keel-stack 的契约**。它看的是错误数量的变化，属于发版质量判断。keel-stack 的"有数据进来"只回答"SDK 有没有上报过任何东西"，两者不重叠。见 [§10](#10-与-keel-的边界)。

---

## 2. 术语

| 中文 | 英文 | 含义 |
|---|---|---|
| 能力 | capability | 项目需要的一类托管服务，比如 `errors`、`email`、`dns`。与厂商无关。 |
| 服务商 / 厂商 | provider / vendor | 提供某个能力的具体服务，比如 `sentry`、`resend`、`cloudflare`。 |
| 能力契约 | capability contract | 一个能力"配好了"的标准：一组带等级（must / should）和类别（exists / connected / data）的检查项。有版本号，比如 `errors.v1`。 |
| 检查项 | check item | 契约里的一条，有稳定 ID，比如 `errors.dsn.in_secrets`。 |
| 插件 | provider plugin | 某个厂商对某个能力契约的实现，比如 `sentry` 插件实现 `errors.v1`。 |
| 接线 | connect / wiring | 跨能力的配置：把 A 产生的密钥写进密钥中心，把 B 的告警出口接到通知渠道，等等。 |
| 输出 | output | 一个能力交给应用的值，比如 `SENTRY_DSN`、`DATABASE_URL`。由插件产生，写进密钥中心。 |
| 密钥中心 | secrets hub | `secrets` 能力（第一套组合里是 Infisical）。所有输出都先写到这里。 |
| 部署目标 | deploy target | 应用运行的地方（第一套组合里是 Dokploy）。密钥最后从密钥中心同步到这里。 |
| 组合模板 | profile | 一组预设：默认用哪些能力、哪个厂商、契约版本、默认选项。比如 `saas-starter`。 |
| 管理凭据 | management credential | keel-stack 自己调用厂商 API 用的 token（如 `SENTRY_AUTH_TOKEN`）。只给 keel-stack 用，**不**同步给应用。 |
| 运行时密钥 | runtime secret | 应用运行时需要的值（如 `SENTRY_DSN`、`DATABASE_URL`）。由 keel-stack 写进密钥中心，再同步到部署目标。 |

---

## 3. YAML 结构

### 3.1 完整示例

owner 确认的第一套组合（暂不包含 auth）：

```yaml
version: 1
name: nichepop
profile: saas-starter
capabilities:
  secrets:   infisical      # 中心：其他服务生成的 key 都写进这里
  dns:       cloudflare
  database:  { provider: supabase, backups: r2 }
  cache:     upstash        # Redis
  email:     resend
  errors:    sentry
  uptime:    betterstack
  telemetry: grafana-cloud  # OTel
  llm:       langfuse
  analytics: posthog
  payments:  stripe
  notify:    { provider: feishu }
deploy:
  target: dokploy           # 最后把密钥从 Infisical 同步到这里
health_sources: [../*/ops/health.yml]
```

带上可选字段的完整写法见 [`examples/saas-starter/stack.yml`](../examples/saas-starter/stack.yml)。

### 3.2 顶层字段

| 字段 | 必填 | 含义 |
|---|---|---|
| `version` | 是 | `stack.yml` 主版本，仍是 `1`。新增的字段都是可选的，属于 minor 扩展。 |
| `name` | 是 | 项目名。用作各服务商资源的默认名称（Infisical 项目、Supabase 项目、Upstash 数据库……），也作为 `service.namespace` 的默认值。 |
| `profile` | 否 | 组合模板名，见 [§3.4](#34-profile-与默认值合并规则)。不写就没有模板默认值。 |
| `environments` | 否 | 部署环境列表，默认 `[production]`。每个环境对应 Infisical 里的一个 environment 和 Dokploy 里的一组应用。值就是 OTel 的 `deployment.environment`。 |
| `domain` | 否 | 项目主域名（如 `nichepop.com`）。`dns`、`email`、`analytics`、`payments` 的默认值从它推出（如发信域名 `mail.<domain>`）。 |
| `capabilities` | 否 | 每个能力用哪个厂商，见 [§3.3](#33-capabilities-的写法)。 |
| `deploy` | 否 | 部署目标，见 [§3.5](#35-deploy)。 |
| `credentials` | 否 | 已有字段，扩展到新厂商。只允许 `${VAR}` / `${VAR:-default}`。 |
| `health_sources` / `services` / `providers` | 否 | 已有字段，含义不变，见 [§9](#9-与现有-healthyml--providers-的兼容与迁移)。 |

### 3.3 `capabilities` 的写法

每个能力有两种写法，读取时先统一展开成长写法：

```yaml
capabilities:
  errors: sentry                       # 短写法
  errors: { provider: sentry }         # 等价的长写法
  errors:                              # 完整长写法
    provider: sentry
    contract: v1                       # 可选：锁定契约主版本，默认取 profile 或最新
    data_check: 7d                     # 可选："有数据进来"检查的时间窗口；false 关闭
    require: [errors.release.exists]   # 可选：把某些 should 项提升为本项目的 must
    ignore:  [errors.key.rate_limited] # 可选：本项目不关心的 should 项（must 项不能 ignore）
    options:                           # 厂商特有配置，只有这个厂商的插件读
      org: nichepop
      team: backend
      project: nichepop-backend
      tag_key: server_name
```

规则：

- **通用字段**（`provider`、`contract`、`data_check`、`require`、`ignore`）由引擎读，所有能力都一样。
- **能力字段**写在能力这一层，由契约定义，与厂商无关。例如 `database.backups: r2`、`email.domain: mail.nichepop.com`、`notify.routes`。
- **厂商字段**一律放进 `options:`，由插件声明 schema 并校验。换厂商时 `options` 整块失效（见下面的合并规则）。
- `<能力>: none` 表示这个项目明确不用这个能力。doctor 显示 `➖ 不适用`，不算缺失。
- `capabilities` 里出现契约未定义的能力名，属于 schema 错误。

### 3.4 `profile` 与默认值合并规则

profile 是随 keel-stack 发布的一个 YAML 文件（比如 `keel_stack/profiles/saas-starter.yml`），内容和 `stack.yml` 的 `capabilities` / `deploy` 写法一样，再加上每个能力的默认契约版本：

```yaml
# keel_stack/profiles/saas-starter.yml（草案）
profile: saas-starter
version: 1
environments: [production]
capabilities:
  secrets:   { provider: infisical, contract: v1 }
  dns:       { provider: cloudflare, contract: v1 }
  database:  { provider: supabase, contract: v1, backups: provider }
  cache:     { provider: upstash, contract: v1 }
  email:     { provider: resend, contract: v1 }
  errors:    { provider: sentry, contract: v1, data_check: 7d }
  uptime:    { provider: betterstack, contract: v1 }
  telemetry: { provider: grafana-cloud, contract: v1, data_check: 7d }
  llm:       { provider: langfuse, contract: v1, data_check: 7d }
  analytics: { provider: posthog, contract: v1, data_check: 7d }
  payments:  { provider: stripe, contract: v1 }
  notify:    { provider: feishu, contract: v1 }
deploy:
  target: dokploy
```

**合并顺序**（后者覆盖前者）：

1. 契约自身的默认值（契约文件里的 `defaults:`）；
2. profile；
3. `stack.yml` 的 `capabilities` / `deploy`；
4. 对**服务级**能力（`errors`、`uptime`、`notify`、`heartbeat`、`deploy_markers`），每个服务的 `health.yml` `service.providers` 再覆盖一次，规则与现在 [health contract §3 的解析顺序](health-contract.md#3-capabilities-and-providers) 相同。

**合并规则：**

| 情况 | 规则 |
|---|---|
| 短写法 | 先展开成 `{ provider: <值> }` 再合并 |
| 映射（map） | 逐键深合并 |
| 列表（list） | 整体替换，不拼接（`require`、`ignore`、`environments` 都一样） |
| 标量 | 覆盖 |
| `provider` 与上一层不同 | 上一层的 `options` **整块丢弃**（厂商特有配置不能跨厂商继承），能力字段照常合并 |
| `<能力>: none` | 丢弃上一层该能力的所有配置 |
| profile 里有、`stack.yml` 没写的能力 | 按 profile 启用。`plan` 会标明"来自 profile saas-starter"，避免用户不知道自己启用了什么 |
| `stack.yml` 里有、profile 没有的能力 | 照常启用 |

`keel-stack plan --show-config` 打印合并后的结果，每个值都标明来源（契约默认 / profile / stack.yml / health.yml）。现有 `doctor` 和 `plan` 已经这样标注 health.yml 的来源（"来源：keel 生成"），这里沿用同一做法。

### 3.5 `deploy`

```yaml
deploy:
  target: dokploy
  options:
    url: ${DOKPLOY_URL}          # 只允许 ${VAR}
    project: nichepop
  apps:                          # 可选：service.name -> Dokploy 应用；不写则按同名匹配
    nichepop-web:     { application: web }
    nichepop-backend: { application: backend }
  redeploy: false                # 写入环境变量后是否触发重新部署；true 时仍需 apply --yes
```

`deploy` 不放进 `capabilities`，因为它不产生输出，只消费输出：它是密钥流转的终点。它也有自己的契约 `deploy.v1`，见 [§6.13](#613-deploy部署目标)。GitHub Secrets 作为第二种同步目标，写法见 [§8](#8-密钥流转)。

---

## 4. 四层设计

```
┌───────────────────────────────────────────────────────────────┐
│ 1. 能力契约  capabilities/<能力>.v<N>.yml                        │
│    must / should 检查项、类别、输出；doctor 等级按契约算            │
├───────────────────────────────────────────────────────────────┤
│ 2. 统一命名  OTel 语义约定 + 环境变量命名规范 + Sentry 协议          │
├───────────────────────────────────────────────────────────────┤
│ 3. 插件接口  describe / plan / apply / connect / check / verify │
│    厂商特有配置放 options:，做不到的项自动降级                       │
├───────────────────────────────────────────────────────────────┤
│ 4. 一致性测试  每个能力一套共用测试；先过模拟服务，可选真实账号          │
└───────────────────────────────────────────────────────────────┘
```

### 4.1 第一层：能力契约（capability contract）

每个能力一个契约文件，例如 `capabilities/errors.v1.yml`。它规定"这个能力配好了"是什么意思，与厂商无关。

**文件结构（草案）：**

```yaml
capability: errors
version: 1                    # 主版本，体现在文件名 errors.v1.yml
revision: 0                   # 次版本：只加 should 项、改说明时递增
title: 错误追踪
scope: service                # service：每个服务一份；project：整个项目一份
protocol: sentry              # 默认协议（见 §4.2）
defaults:                     # 能力字段的默认值（合并规则第 1 层）
  data_check: 7d
outputs:                      # 交给应用的值（写进密钥中心）
  - { env: SENTRY_DSN, exposure: public-ok }
inputs:                       # 依赖其他能力的什么
  - { capability: secrets, required: true }
  - { capability: notify, required: true }
checks:
  - id: errors.project.exists
    category: exists          # exists | connected | data
    level: must               # must | should
    title: 每个服务都有对应的 Sentry 项目（或共享项目 + tag）
verify:
  - id: errors.verify.test_event
    title: 通过 DSN 发送测试错误，确认入库并送达通知渠道
```

**doctor 等级按契约算，不按厂商算。** 同一个能力换厂商（Sentry 换 GlitchTip），评判标准不变，只是检查由另一个插件执行。每个能力的状态：

| 状态 | 条件 |
|---|---|
| ✅ `ok` | 所有 must 项通过。没满足的 should 项作为建议列出，不影响状态 |
| 🟡 `partial` | 部分 must 项通过 |
| ❌ `missing` | 根资源不存在（exists 类 must 项全部失败），或能力未声明但 profile 要求 |
| ⚪ `unverified` | 缺管理凭据，无法读取。列出需要的环境变量（沿用现状） |
| 👀 `manual` | 所有能自动检查的 must 项都通过了，但还有 must 项插件做不到（降级为人工确认，见 [§4.3.3](#433-降级degradation)） |
| ➖ `n/a` | 写了 `<能力>: none`，或契约的 `applies_when` 条件不满足 |

`data` 类检查项**永远不是 must**，失败时只是提示，不会让能力从 ✅ 变成别的状态。`stack.yml` 的 `require:` 也不能提升 data 类检查项，因为它不属于"配置检查"。

**项目总评。** doctor 在现有的"每个服务 L0–L3"报告之外，新增一段"项目能力"报告，按能力列出状态，并给出一个汇总：`12 个能力：9 ✅ 2 🟡 1 👀`。`doctor --fail-on missing` 的含义扩展为：任一启用的能力有未通过的 must 项（不含 `manual`）就退出 1。

**版本规则**，与 [health contract §12](health-contract.md#12-versions-and-compatibility) 同一思路：

| 改动 | 版本 |
|---|---|
| 新增 should 项；改说明；新增可选能力字段；新增输出（可选） | revision +1（不破坏） |
| 新增 must 项；should 提升为 must；删除或改名检查项；改变检查项含义；新增必需输出 | 主版本 +1（新文件 `errors.v2.yml`） |

新主版本发布后，旧主版本至少再支持一个 minor 版本的 keel-stack，并写进 CHANGELOG。`stack.yml` 可以用 `contract: v1` 锁定，升级前先用 `plan --contract errors=v2` 预览。检查项 ID 在一个主版本内保持稳定，`require` / `ignore` 和 `--json` 输出都靠它。

### 4.2 第二层：统一命名

**1）服务身份沿用 OpenTelemetry 语义约定。**

| 属性 | 来源 | 应用怎么拿到 | 各厂商里对应什么 |
|---|---|---|---|
| `service.name` | `health.yml` 的 `service.name`（keel 从 `keel.yml` 生成） | `OTEL_SERVICE_NAME` | Sentry `server_name` tag（或项目名）、Grafana `service_name` 标签、Langfuse / PostHog 的 `service` 属性、Better Stack 监控名、Dokploy 应用名 |
| `service.namespace` | `stack.yml` 的 `name` | `OTEL_RESOURCE_ATTRIBUTES` | Sentry org/项目前缀、Infisical 项目名 |
| `service.version` | 发版时由 keel 注入 | `OTEL_RESOURCE_ATTRIBUTES` / `SENTRY_RELEASE` | Sentry release（`<service>@<version>`，与 v0.4.0 约定一致）、Langfuse `release` |
| `deployment.environment` | `stack.yml` 的 `environments` | `OTEL_RESOURCE_ATTRIBUTES` / `SENTRY_ENVIRONMENT` | Sentry environment、Infisical environment slug、Langfuse environment、PostHog / Stripe 的测试与正式模式 |

注：较新的 OTel 语义约定把 `deployment.environment` 改名为 `deployment.environment.name`。keel-stack 写入资源属性时**两个都写**，读取时两个都认，等 OTel 稳定版本确定后再收敛。

`deploy` 插件写进部署目标的 `OTEL_SERVICE_NAME`、`OTEL_RESOURCE_ATTRIBUTES`、`SENTRY_ENVIRONMENT` 都从这张表算出来，保证所有厂商看到的服务名和环境名一致。

**2）环境变量命名规范。**

1. 厂商 SDK 已经有约定俗成的变量名，就用它，不另起名：`SENTRY_DSN`、`OTEL_EXPORTER_OTLP_ENDPOINT`、`OTEL_EXPORTER_OTLP_HEADERS`、`DATABASE_URL`、`REDIS_URL`、`RESEND_API_KEY`、`LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` / `LANGFUSE_HOST`、`STRIPE_SECRET_KEY`、`STRIPE_WEBHOOK_SECRET`。
2. 没有约定的，用 `<厂商>_<用途>`，全大写下划线：`POSTHOG_PROJECT_API_KEY`、`POSTHOG_HOST`、`UPSTASH_REDIS_REST_URL`、`UPSTASH_REDIS_REST_TOKEN`。
3. **管理凭据和运行时密钥分开。** 管理凭据（`SENTRY_AUTH_TOKEN`、`CLOUDFLARE_API_TOKEN`、`SUPABASE_ACCESS_TOKEN`……）只给 keel-stack 用，不写进应用环境，契约里不会出现在 `outputs`。
4. **能否进浏览器要标明。** 每个输出带 `exposure`：
   - `secret`：只能在服务端用；
   - `public-ok`：可以出现在前端代码里，例如 Sentry DSN、PostHog project key、Stripe publishable key。

   前端框架要的前缀（`NEXT_PUBLIC_`、`VITE_`）不由契约规定，在 `deploy.options.public_prefix` 里配置，由 deploy 插件额外写一份带前缀的副本。
5. 变量名可以在能力层改名（`outputs: { SENTRY_DSN: APP_SENTRY_DSN }`），但不推荐。改名后，"接通"检查按新名字查。

**3）errors 默认使用 Sentry SDK / 协议。** `errors` 契约规定的是 Sentry 协议，即应用用 Sentry SDK、通过 `SENTRY_DSN` 上报。GlitchTip、自建 Sentry 这类兼容实现只换 DSN，应用代码不用改。这样 `errors: glitchtip` 或 `errors: keel-stack`（自建 GlitchTip）只是换了插件，契约和应用侧都不变。同理，`telemetry` 规定的是 OTLP 协议，换后端只换 endpoint 和 header。

### 4.3 第三层：插件接口

每个厂商插件实现一个或多个能力契约。接口如下（Python 示意，仅说明设计，不是要提交的代码）：

```python
class CapabilityPlugin:
    name = "sentry"                 # 厂商名，对应 capabilities.<cap>.provider
    implements = {"errors": 1, "deploy_markers": 1}   # 能力 -> 契约主版本

    def describe(self) -> Description:
        """声明支持契约的哪些项、每项的自动化档位，以及 options 的 schema。
        纯静态，不调 API；plan 的"降级说明"和一致性测试都依赖它。"""

    def plan(self, ctx) -> list[Change]:
        """读当前状态并与声明比较（= 现有的 read() + diff()），不写任何东西。"""

    def apply(self, change: Change) -> None:
        """执行一条 Change（沿用现有实现）。"""

    def connect(self, ctx, hub: SecretsHub, notify: NotifyTarget) -> list[Change]:
        """跨能力接线：把输出写进密钥中心、把告警出口接到 notify、
        把需要的 DNS 记录交给 dns 能力。返回的也是 Change，由 apply 统一执行。"""

    def check(self, ctx) -> list[CheckResult]:
        """只读配置检查：对每个契约检查项给出 pass / fail / unsupported / unverified，
        附可以打印的证据（资源 ID、名称、时间），绝不含密钥值。"""

    def verify(self, ctx, yes: bool) -> list[VerifyResult]:
        """发测试事件证明链路通。没有 --yes 只打印计划（沿用现有 verify）。"""
```

#### 4.3.1 与现有 provider 接口的对应

| 新接口 | 现有实现（`keel_stack/providers/base.py`） | 变化 |
|---|---|---|
| `describe()` | 无 | 新增，静态声明 |
| `plan()` | `read()` + `diff()` + `preview()` | 不变，只是起了个统一的名字 |
| `apply()` | `apply()` | 不变 |
| `connect()` | 部分逻辑在 Sentry 插件里（WebHooks 插件指向 relay） | 拆出来；新增写密钥中心 |
| `check()` | `keel_stack/doctor.py` 里按厂商写的检查 | 挪进插件，按契约检查项 ID 返回 |
| `verify()` | `keel_stack/verify.py` | 挪进插件 |

现有的 `sentry`、`betterstack`、`feishu` 插件可以分步迁移：先补 `describe()`，再把 doctor / verify 的逻辑挪进 `check()` / `verify()`，最后加 `connect()`。

#### 4.3.2 执行顺序：按依赖排序

`plan` / `apply` 按能力之间的依赖拓扑排序执行：

```
secrets ──► 产生输出的能力（dns 除外）──► dns（汇总其他能力要的记录）──► deploy
  ▲                    │
  └──── notify ◄───────┘（告警出口接到 notify）
```

1. 先 `secrets`：确认 Infisical 项目、环境、keel-stack 的写权限都就绪。
2. 再跑产生输出的能力（database、cache、email、errors、uptime、telemetry、llm、analytics、payments）：各自建资源，`connect()` 把输出写进密钥中心，把告警接到 notify。
3. 然后 `dns`：收集其他能力在 `connect()` 里提出的 DNS 记录需求（Resend 的 SPF/DKIM、应用域名指向 Dokploy），统一写进 Cloudflare。写完后，email 的"域名已验证"要等 DNS 生效，这类依赖在 plan 里显示为"下一次 apply 再确认"，不阻塞其他项。
4. 最后 `deploy`：把密钥中心里每个环境的值同步到 Dokploy（和/或 GitHub Secrets）。

同一次 `apply` 里，后一步可以用前一步刚产生的值，比如刚建好的 Upstash 数据库的 `REDIS_URL`。这些值只存在内存里，不落盘。

#### 4.3.3 降级（degradation）

不同厂商、不同套餐的 API 能力不一样。`describe()` 为每个检查项和动作声明一个档位：

| 档位 | 含义 | plan 里显示 |
|---|---|---|
| `auto` | 全自动：能读也能改 | `+ 新建` / `~ 修改` / `✓ 已就绪` |
| `assist` | 半自动：keel-stack 改不了，但给出具体步骤，做完后能自动检查 | `👀 需人工` + 步骤 + "完成后再跑 plan 会自动确认" |
| `check` | 只检查：只能读状态，不能改，也给不出可靠步骤（比如要走 KYC） | `👀 需人工`（只报告状态） |
| `unsupported` | 这个插件读不到 | `👀 需人工确认`，等级计入 `manual` |

**做不到的项自动降级，并在 plan 中说明原因**，例如：

```
langfuse  llm.project.exists       👀 需人工  Langfuse Cloud 只有组织级 key 才能用 API 建项目（企业版功能）。
                                              请在 Langfuse 里建项目 nichepop 并创建 API key，
                                              把 key 填到环境变量 LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY，
                                              下次 apply 会写进 Infisical。
```

降级可以由**套餐或凭据权限**触发，不只由厂商决定。例如 token 缺某个 scope，插件在 `plan` 时发现，把相关动作从 `auto` 降到 `assist`，并说明缺哪个 scope。

#### 4.3.4 写入密钥中心的约定

`connect()` 通过统一的 `SecretsHub` 接口写密钥，不直接调 Infisical：

- `hub.put(env, key, value, source="sentry:project/nichepop-backend")`
  - 值相同：不产生 Change；
  - 值不同：产生 `~ 修改`；
  - 已有同名、但没有 keel-stack 标记的手工密钥：**不覆盖**，报 `👀 需人工`（"Infisical 里已有手工设置的 SENTRY_DSN，与 Sentry 当前 key 不一致"）。
- 每个写入的密钥都带 managed-by 标记（Infisical 的 secret comment 写 `managed-by: keel-stack; source: <插件:资源>`，如果支持 tag 再加 tag `keel-stack`）。
- plan 里只显示密钥名和"值已变化 / 未变化"，**从不显示值或其片段**。比较在内存里进行，或比较哈希。
- 换了 `secrets` 厂商（比如以后支持 Doppler），只需要换 `SecretsHub` 的实现。

### 4.4 第四层：一致性测试（conformance tests）

每个能力一套**共用测试**，放在 `tests/conformance/<能力>/`。每个实现该能力的插件都要跑同一套。

**测试怎么跑：**

1. **模拟服务（默认，CI 必跑）。** 在 `tests/mock_vendors.py` 里为每个厂商加一个按其官方 REST API 行为编写的模拟服务。插件指向模拟服务跑全套用例。与现在一样，测试不访问任何外部服务。
2. **真实账号（可选，从不在默认 CI 里跑）。** 设置 `KEEL_STACK_CONFORMANCE_LIVE=1` 和对应的管理凭据后，对一个专门的测试账号跑同一套用例。用例结束时清理自己建的、带标记的资源。项目级根资源用随机后缀命名，方便人工清理。

**每个能力的共用用例（至少）：**

| 用例 | 断言 |
|---|---|
| 空账号 plan | 列出所有 `auto` 项的 `+ 新建`，不写任何东西（模拟服务收到的写请求数 = 0） |
| apply 后再 plan | 没有漂移（幂等） |
| 手工资源 | 手工建的同类资源只计数、不修改、不删除，`--prune` 也不删 |
| `--prune` | 只删带标记且不再声明的资源；根资源不删 |
| 凭据不泄漏 | 标准输出、`--json` 输出、生成的文件里都找不到任何凭据或密钥值（沿用现有断言） |
| describe 与行为一致 | `describe()` 声明为 `auto` 的项真能建；声明为 `check` / `unsupported` 的项在 plan 里显示为 `👀` 且附原因 |
| 缺凭据 | 所有项变成 `⛔ 无法确认` 并列出缺的变量；plan 仍然退出 0 |
| check 三类 | exists / connected / data 各至少一个通过用例和一个失败用例；data 检查只发读请求，且请求里不取事件内容（模拟服务据此断言） |
| connect | 输出被写进 SecretsHub 的模拟实现，带标记；手工同名密钥不被覆盖 |
| verify | 没有 `--yes` 时不发任何写请求 |

插件要通过它在 `describe()` 里声明支持的所有项，才算"实现了 errors.v1"。README 和支持矩阵里的"支持"都以一致性测试为准。

---

## 5. 检查三类：存在 / 接通 / 有数据进来

| 类别 | 回答什么问题 | 读什么 | 可否为 must | 典型例子 |
|---|---|---|---|---|
| **存在（exists）** | 资源建了没有 | 厂商的管理 API | 可以 | Sentry 项目、Better Stack 监控、Cloudflare 区域、Supabase 项目、Upstash 数据库、Resend 域名 |
| **接通（connected）** | 服务之间接好没有 | 两个（或更多）厂商的管理 API，交叉比对 | 可以 | DSN 已写进 Infisical 且同步到 Dokploy；Sentry 告警规则指向 relay；Resend 的 DNS 记录在 Cloudflare 里且 Resend 显示已验证；R2 备份桶存在且凭据在密钥中心 |
| **有数据进来（data）** | SDK 真的装上了吗 | 厂商 API 里的**计数或最近时间**，不取内容 | **不可以**（永远可选） | 最近 7 天 Sentry 收到过任意事件；Grafana Cloud 有该 `service.name` 的 `target_info` 序列；Langfuse 有任意 trace；PostHog 有任意事件；R2 备份桶里最新对象的时间 |

**"有数据进来"的具体约束：**

- 窗口由 `data_check: <N>d` 指定，profile 里默认 7 天；`data_check: false` 关闭。
- 只请求"有没有"或"有多少"，能用 `limit=1` 或计数接口就不用列表接口，不读取事件正文、错误堆栈、邮件内容、用户属性、支付金额。
- 结果只有三种：`有（最近一次：<时间>）`、`没有`、`读不到`。不做趋势、不做阈值、不做告警。
- 它不改变能力状态，只在报告里提示，比如"SDK 可能还没装上，或者最近没有流量"。
- 需要比管理 token 更大权限才能读的（比如读事件需要额外 scope），插件在 `describe()` 里声明为可选，缺权限就显示 `读不到（缺 scope：…）`，不报错。

**和 `verify` 的区别：** `check` 的三类检查都是只读的，`doctor` 和 `plan` 随时可以跑。`verify` 会主动发测试事件（测试错误、测试卡片、测试事故），要 `--yes`，证明的是"出了问题能不能通知到人"。

---

## 6. 每个能力的契约草案

下面 errors 和 notify 写完整，其余能力列出 must 项和主要 should / data 项。每个能力的契约文件草案在 [`docs/capabilities/`](capabilities/README.md)。

ID 规则：`<能力>.<对象>.<断言>`。下表里"类别"一列，E = exists，C = connected，D = data。

### 6.1 errors（错误追踪）— 完整

- **契约：** `errors.v1`，`scope: service`，`protocol: sentry`
- **输出：** `SENTRY_DSN`（`public-ok`）；`SENTRY_ENVIRONMENT`、`SENTRY_RELEASE` 由 deploy 插件按 [§4.2](#42-第二层统一命名) 算出，不是厂商输出
- **依赖：** `secrets`（必需）、`notify`（必需）、`deploy`（有则检查同步）
- **能力字段：** `data_check`、`alert_on`（默认 `[new_issue]`，可加 `regression`）
- **厂商字段（sentry 的 `options`）：** `org`、`team`、`project`、`tag_key`、`tag_value`、`url`（自建）

| ID | 类别 | 等级 | 检查内容 |
|---|---|---|---|
| `errors.project.exists` | E | must | 每个服务都有对应的项目；或者共享项目，并配置了 `tag_key` 区分服务（现有逻辑） |
| `errors.key.active` | E | must | 项目有至少一个启用的 Client Key（DSN） |
| `errors.dsn.in_secrets` | C | must | 每个环境的密钥中心里都有 `SENTRY_DSN`，而且等于该项目某个启用 key 的 DSN（内存比对，不打印） |
| `errors.dsn.in_deploy` | C | must | 部署目标里每个使用该项目的应用都有 `SENTRY_DSN`，而且与密钥中心一致（声明了 `deploy` 时适用） |
| `errors.alert.routes_to_notify` | C | must | 至少一条"新问题"告警规则把通知发到 notify 能力：可以是 Webhook 指向 `<relay_url>/webhook/sentry`，也可以是厂商原生集成指向同一渠道（现有逻辑）。共享项目时，每个服务有一条按 tag 过滤的规则 |
| `errors.environment.in_deploy` | C | should | 部署目标里的 `SENTRY_ENVIRONMENT` 等于该应用的 `deployment.environment` |
| `errors.alert.regression` | E | should | 有一条"问题复发（regression）"告警规则也指向 notify |
| `errors.release.exists` | E | should | 项目至少有一个 release。release 由 keel 的发版任务创建；这一项对应现有的 `deploy_markers` 能力 |
| `errors.key.rate_limited` | E | should | DSN 的 key 设置了速率限制，防止突发流量耗尽额度 |
| `errors.relay.token` | C | should | relay 是公网可达的时候，Webhook URL 带 `?token=`（`ALERT_RELAY_WEBHOOK_TOKEN` 已设置） |
| `errors.events.recent` | D | 可选 | 最近 N 天该项目（共享项目时按 `tag_key=tag_value` 过滤）收到过任意事件（现有逻辑：只取计数） |

| verify | 做什么 |
|---|---|
| `errors.verify.test_event` | 用 DSN 发送一个唯一的测试错误；通过 API 确认已入库；通过 relay `GET /verify/sentry/<event_id>` 确认告警已送达 notify（现有逻辑） |

**降级说明（sentry 插件）：** `errors.key.rate_limited` 的设置是 `auto`；其余与现有实现一致。GlitchTip 插件预计不支持 `errors.alert.regression`（降级为 `unsupported`），其余项通过 Sentry 兼容 API 实现，需要核实。

### 6.2 notify（告警通知）— 完整

- **契约：** `notify.v1`，`scope: project`（路由按服务的 tier 选，见 [health contract §4](health-contract.md#4-tier-defaults)）
- **输出：** 无（通知渠道是"接收方"，不给应用输出值）。路由 Webhook 本身是密钥，存放在密钥中心，供 alert-relay 读取
- **依赖：** `secrets`（推荐，用来存 Webhook）
- **能力字段：** `relay_url`、`routes`（路由名 → 变量名，默认 `p0_prod` → `ALERT_WEBHOOK_P0_PROD`、`p1_ops` → `ALERT_WEBHOOK_P1_OPS`）、`tier_routes`、`fallback`（默认 `ALERT_WEBHOOK_URL`）
- **厂商字段（feishu 的 `options`）：** `sign_secret`（`${VAR}`）

| ID | 类别 | 等级 | 检查内容 |
|---|---|---|---|
| `notify.route.configured` | E | must | 每个被用到的路由（按服务 tier 解析出来）都能解析到一个渠道：变量已设置，或者密钥中心里有，或者有 fallback |
| `notify.route.wellformed` | E | must | 每个路由的值格式正确（飞书：`https://open.feishu.cn/open-apis/bot/v2/hook/...` 或 larksuite 域名）。只检查格式，不发请求 |
| `notify.relay.reachable` | C | must | 有任何能力通过 alert-relay 转发时（例如 Sentry → 飞书），`relay_url/healthz` 从公网可达 |
| `notify.relay.has_routes` | C | must | alert-relay 的部署目标里能读到每个路由的 Webhook（与密钥中心一致；声明了 `deploy` 且 relay 在其中时适用） |
| `notify.producers.wired` | C | must | 汇总项：每个启用了"告警出口"的能力（errors、uptime、telemetry、payments……）各自的 `*.alert.routes_to_notify` 都已通过。这一项本身不读 API，只汇总，方便一眼看到哪个告警源没接上 |
| `notify.route.fallback` | E | should | 配置了 fallback 路由（`ALERT_WEBHOOK_URL`） |
| `notify.route.signed` | E | should | 配置了签名密钥（飞书 `FEISHU_SIGN_SECRET`） |
| `notify.route.critical_separate` | E | should | 有 `critical` 服务时，`p0_prod` 与 `p1_ops` 不是同一个渠道 |
| `notify.relay.token` | C | should | relay 公网可达时设置了 `ALERT_RELAY_WEBHOOK_TOKEN` |
| （无 data 项） | D | — | 通知渠道没有"收到了多少事件"可以只读查询；链路是否通由 verify 证明 |

| verify | 做什么 |
|---|---|
| `notify.verify.test_card` | 通过共享通知模块（`keel_stack/notify.py`）向每个路由发送一张测试卡片，确认飞书返回 `code == 0`（现有逻辑）。"群里真的看到了卡片"仍由人确认 |

**降级说明（feishu 插件）：** 飞书自定义机器人只能在客户端创建，所以 `notify.route.configured` 的"创建"动作是 `assist`（给出步骤），检查是 `auto`。slack / pagerduty / webhook 插件暂时只实现 `notify.route.configured` 和 `notify.route.wellformed`。

### 6.3 secrets（密钥中心）

`scope: project`，厂商 `infisical`。

| ID | 类别 | 等级 | 检查内容 |
|---|---|---|---|
| `secrets.project.exists` | E | must | 存在名为 `name` 的项目（或 `options.project` 指定的项目） |
| `secrets.environments.exist` | E | must | `environments` 里的每个环境都存在 |
| `secrets.writer.can_write` | C | must | keel-stack 用的身份（machine identity）对这些环境有写权限 |
| `secrets.outputs.present` | C | must | 其他能力声明的每个输出，在每个环境里都存在（汇总项，按能力列出缺失） |
| `secrets.sync.to_deploy` | C | must | 每个环境都有到部署目标的同步路径：Infisical 原生同步，或者 keel-stack 的 deploy 插件（见 [§8](#8-密钥流转)） |
| `secrets.outputs.managed` | E | should | keel-stack 写入的密钥都带 managed-by 标记；没有同名的手工密钥与之冲突 |
| `secrets.identity.least_privilege` | E | should | 应用读取用的身份只有读权限，只能访问自己的环境 |

### 6.4 dns（域名解析）

`scope: project`，厂商 `cloudflare`。

| ID | 类别 | 等级 | 检查内容 |
|---|---|---|---|
| `dns.zone.exists` | E | must | `domain` 对应的区域存在 |
| `dns.zone.active` | C | must | 区域状态为 active（注册商的 NS 已指向 Cloudflare） |
| `dns.records.present` | C | must | 其他能力在 `connect()` 里要求的记录都存在，而且值一致（应用域名 → 部署目标；email 的验证记录；……） |
| `dns.records.managed` | E | should | keel-stack 写的记录在 comment 里带 managed-by 标记 |
| `dns.ssl.strict` | E | should | SSL 模式为 Full (strict) |
| `dns.dnssec.enabled` | E | should | 开启 DNSSEC |
| `dns.caa.present` | E | should | 有 CAA 记录 |

### 6.5 database（数据库）

`scope: project`，厂商 `supabase`，能力字段 `backups: provider | r2 | none`。

| ID | 类别 | 等级 | 检查内容 |
|---|---|---|---|
| `database.instance.exists` | E | must | 项目存在，状态健康 |
| `database.url.in_secrets` | C | must | `DATABASE_URL`（连接池地址）在每个环境的密钥中心里，并且指向这个项目 |
| `database.url.in_deploy` | C | must | 部署目标里的 `DATABASE_URL` 与密钥中心一致 |
| `database.backups.enabled` | E | must | `backups: provider` 时，厂商自带的每日备份存在（Management API 列出的备份非空） |
| `database.backups.target_exists` | C | must | `backups: r2` 时，R2 桶存在，写入凭据在密钥中心，备份任务的位置已声明（见下方说明） |
| `database.ssl.enforced` | E | should | 强制 SSL |
| `database.network.restricted` | E | should | 配置了网络访问限制 |
| `database.pitr.enabled` | E | should | 开启时间点恢复（PITR，付费附加项） |
| `database.backups.recent` | D | 可选 | `backups: r2` 时，桶里最新对象的时间在 `max_age`（默认 26h）内。只读对象元数据 |

**关于 `backups: r2`：** Supabase 托管备份不能指定外部存储目标。所以 `backups: r2` 的含义是：

- keel-stack 负责建 R2 桶、生成凭据并写进密钥中心，然后检查桶里有没有新备份；
- 真正执行 `pg_dump` 的定时任务是仓库侧的东西（GitHub Actions workflow，或 Dokploy 定时任务），由 keel 生成或手工添加。

这条边界需要 owner 确认，见[开放问题](#13-开放问题需要-owner-拍板)。

### 6.6 cache（缓存 / Redis）

`scope: project`，厂商 `upstash`。

| ID | 类别 | 等级 | 检查内容 |
|---|---|---|---|
| `cache.instance.exists` | E | must | 数据库存在 |
| `cache.tls.enabled` | E | must | 开启 TLS |
| `cache.url.in_secrets` | C | must | `REDIS_URL`（以及按 `options.rest: true` 写的 `UPSTASH_REDIS_REST_URL` / `UPSTASH_REDIS_REST_TOKEN`）在密钥中心里 |
| `cache.url.in_deploy` | C | must | 部署目标里的值与密钥中心一致 |
| `cache.region.near_deploy` | E | should | 区域与部署目标在同一地区（由 `options.region` 声明） |
| `cache.eviction.configured` | E | should | 开启了淘汰策略（作缓存用时） |

### 6.7 email（事务邮件）

`scope: project`，厂商 `resend`，能力字段 `domain`（默认 `mail.<domain>`）。

| ID | 类别 | 等级 | 检查内容 |
|---|---|---|---|
| `email.domain.exists` | E | must | 发信域名已加入 |
| `email.dns.present` | C | must | 厂商要求的每条记录（SPF、DKIM、Return-Path MX）都在 dns 能力里，而且值一致 |
| `email.domain.verified` | C | must | 厂商显示域名已验证 |
| `email.key.in_secrets` | C | must | `RESEND_API_KEY` 在密钥中心里；key 仅有发送权限，限定在该域名 |
| `email.key.in_deploy` | C | must | 部署目标里的值与密钥中心一致 |
| `email.dmarc.present` | C | should | 有 DMARC 记录 |
| `email.webhook.configured` | C | should | 退信 / 投诉 Webhook 指向应用的接收地址 |
| `email.sent.recent` | D | 可选 | 最近 N 天发出过任意邮件（只看有无，不读内容；需核实 Resend 是否有可用的列表或计数接口） |

### 6.8 uptime（可用性探测）

`scope: service`，厂商 `betterstack`。这些检查已经实现（见 [health contract §8](health-contract.md#8-checkup-keel-stack-doctor)），这里只是映射到契约 ID。

| ID | 类别 | 等级 | 检查内容 |
|---|---|---|---|
| `uptime.probe.covered` | E | must | 每个探测 URL 都被一个未暂停的监控覆盖 |
| `uptime.heartbeat.exists` | E | must | 每个声明的心跳都存在且未暂停 |
| `uptime.heartbeat_url.in_secrets` | C | must | 每个心跳的 ping URL 在密钥中心里（新：现在是人工复制） |
| `uptime.alert.routes_to_notify` | C | must | 告警升级策略指向 notify（现在是 `assist`：Better Stack 的升级策略接飞书要手工配） |
| `uptime.frequency.by_tier` | E | should | 检查频率符合 tier 默认值 |
| （data） | D | — | 不需要：监控本身就在主动产生数据；当前状态由 verify 检查 |

### 6.9 telemetry（遥测 / OTel）

`scope: project` + 服务级接线，厂商 `grafana-cloud`。

| ID | 类别 | 等级 | 检查内容 |
|---|---|---|---|
| `telemetry.stack.exists` | E | must | Grafana Cloud stack 存在 |
| `telemetry.token.write_only` | E | must | 有一个带 managed-by 标记的 access policy，只有 `metrics:write`、`logs:write`、`traces:write` 权限，并且有 token |
| `telemetry.otlp.in_secrets` | C | must | `OTEL_EXPORTER_OTLP_ENDPOINT`、`OTEL_EXPORTER_OTLP_HEADERS` 在密钥中心里 |
| `telemetry.otlp.in_deploy` | C | must | 部署目标里有上面两项，每个应用还有 `OTEL_SERVICE_NAME` 和 `OTEL_RESOURCE_ATTRIBUTES`（按 [§4.2](#42-第二层统一命名)） |
| `telemetry.alert.routes_to_notify` | C | should | Grafana 告警的 contact point 指向 notify（通过 relay 或 Webhook） |
| `telemetry.signals.recent` | D | 可选 | 最近 N 天有该 `service.name` 的 `target_info` 序列（只查是否存在） |

### 6.10 llm（LLM 观测）

`scope: project`，厂商 `langfuse`。

| ID | 类别 | 等级 | 检查内容 |
|---|---|---|---|
| `llm.project.exists` | E | must | 项目存在 |
| `llm.keys.valid` | E | must | 项目 key 能通过 API 鉴权，并且属于这个项目 |
| `llm.keys.in_secrets` | C | must | `LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY`、`LANGFUSE_HOST` 在密钥中心里 |
| `llm.keys.in_deploy` | C | must | 部署目标里的值与密钥中心一致 |
| `llm.traces.recent` | D | 可选 | 最近 N 天有任意 trace（`limit=1`） |

### 6.11 analytics（产品分析）

`scope: project`，厂商 `posthog`。

| ID | 类别 | 等级 | 检查内容 |
|---|---|---|---|
| `analytics.project.exists` | E | must | 项目存在 |
| `analytics.key.in_secrets` | C | must | `POSTHOG_PROJECT_API_KEY`（`public-ok`）和 `POSTHOG_HOST` 在密钥中心里 |
| `analytics.key.in_deploy` | C | must | 部署目标里的值与密钥中心一致 |
| `analytics.domains.allowed` | C | should | 项目的授权域名包含应用域名 |
| `analytics.events.recent` | D | 可选 | 最近 N 天有任意事件（只取计数） |

### 6.12 payments（支付）

`scope: project`，厂商 `stripe`。

| ID | 类别 | 等级 | 检查内容 |
|---|---|---|---|
| `payments.account.active` | E | must | 账号存在且可以收款（`charges_enabled`）。只能检查：开户和 KYC 必须人工完成 |
| `payments.key.in_secrets` | C | must | `STRIPE_SECRET_KEY`（推荐用 restricted key）和 `STRIPE_PUBLISHABLE_KEY` 在密钥中心里，并且正式环境用 live key、其他环境用 test key |
| `payments.webhook.exists` | E | must | 有一个带标记的 Webhook endpoint 指向应用地址，订阅了声明的事件，状态为启用 |
| `payments.webhook_secret.in_secrets` | C | must | `STRIPE_WEBHOOK_SECRET` 在密钥中心里，与该 endpoint 对应 |
| `payments.keys.in_deploy` | C | must | 部署目标里的值与密钥中心一致 |
| `payments.key.restricted` | E | should | 服务端用的是 restricted key，不是完整 secret key |
| `payments.events.recent` | D | 可选 | 最近 N 天有任意事件（`limit=1`，不读金额和客户） |

### 6.13 deploy（部署目标）

`deploy.v1`，厂商 `dokploy`。

| ID | 类别 | 等级 | 检查内容 |
|---|---|---|---|
| `deploy.app.exists` | E | must | 每个服务都能匹配到一个应用（同名或按 `deploy.apps` 映射） |
| `deploy.env.synced` | C | must | 每个应用的环境变量里包含它需要的所有输出，而且与密钥中心对应环境的值一致（内存比对或比哈希） |
| `deploy.env.identity` | C | must | `OTEL_SERVICE_NAME` / `OTEL_RESOURCE_ATTRIBUTES` / `SENTRY_ENVIRONMENT` 与 [§4.2](#42-第二层统一命名) 算出的一致 |
| `deploy.env.managed_block` | E | should | keel-stack 写入的变量在受管区块内（见 [§8.3](#83-写入-dokploy-的方式)），区块外的手工变量没有被改动 |
| `deploy.domain.matches_dns` | C | should | 应用绑定的域名与 dns 能力里的记录一致 |
| `deploy.redeployed_after_change` | C | should | 最近一次环境变量变更之后有过部署（否则新值还没生效） |

---

## 7. 自动化分档与支持矩阵

### 7.1 档位

| 档位 | 含义 |
|---|---|
| **全自动（auto）** | 官方 REST API 能建、能改、能读 |
| **半自动（assist）** | API 做不到或不该做（要付款、KYC、在客户端点按钮），keel-stack 给出具体步骤，做完后能自动检查 |
| **只检查（check）** | 只能读状态 |

### 7.2 实现方式：官方 REST API，不依赖 MCP

所有插件都直接调用各厂商的**官方 REST API**（与现有 `keel_stack/vendors/` 一样，用标准库的 HTTP 客户端），原因：

- keel-stack 要在 CI 里**确定性运行**：同样的输入得到同样的 plan，可以 `--fail-on drift`。MCP 是给 AI 助手用的交互接口，工具集和返回格式随服务端版本变化，不适合做 CI 门禁。
- 测试要能**完全模拟**（`tests/mock_vendors.py`）。REST API 有公开、稳定的契约，便于写模拟服务。
- 不引入 Node 运行时或远程 MCP 网关，保持 keel-stack 依赖最少（目前只有 PyYAML，校验时用 jsonschema）。

下表的"官方 MCP"一列**只供参考**：开发者在编辑器里调试或人工排查时可以用，keel-stack 不调用。

### 7.3 支持矩阵

调研时间：2026-12。以各厂商官方文档为准，标"需核实"的在实现前要用真实账号确认。

| 服务 | 能力 | 建根资源 | 取得 / 写入运行时密钥 | 跨服务接线 | 只读检查 | 有数据进来 | verify | 管理凭据 | 官方 MCP（仅参考） |
|---|---|---|---|---|---|---|---|---|---|
| **Infisical** | secrets | 全自动（建项目、环境、machine identity） | 全自动（secrets API 读写） | 全自动：GitHub Secrets 用 Infisical 原生 Secret Sync（API 可建） | 全自动 | — | — | `INFISICAL_CLIENT_ID` / `INFISICAL_CLIENT_SECRET`（Universal Auth），`INFISICAL_URL`（US/EU/自建） | 有（`@infisical/mcp`） |
| **Cloudflare** | dns（+ R2） | 半自动：区域可用 API 添加，但**域名购买**和到注册商改 NS 要人工；用 Cloudflare Registrar 买的域名 NS 自动生效 | — | 全自动：DNS 记录增删改，record comment 作标记；R2 桶和 R2 凭据可用 API 建（需核实 token 权限） | 全自动（区域状态、记录、SSL 模式、DNSSEC） | 可选：R2 对象元数据（备份新鲜度） | — | `CLOUDFLARE_API_TOKEN`、`CLOUDFLARE_ACCOUNT_ID` | 有（Cloudflare 官方 MCP servers） |
| **Supabase** | database | 全自动：Management API 可建项目（会产生费用，plan 中提示） | 全自动：API key、连接池地址；数据库密码在建项目时由 keel-stack 生成并直接写进 Infisical | 半自动：`backups: r2` 的 `pg_dump` 任务在仓库侧 | 全自动（项目状态、备份列表、SSL、网络限制） | — | — | `SUPABASE_ACCESS_TOKEN`（个人或细粒度 token） | 有（Supabase MCP） |
| **Upstash** | cache | 全自动：Developer API 建 Redis | 全自动：endpoint、密码、REST token | 全自动（写进密钥中心） | 全自动 | — | — | `UPSTASH_EMAIL` + `UPSTASH_API_KEY` | 有（远程 `mcp.upstash.com`；旧的本地包已停止维护） |
| **Resend** | email | 全自动：Domains API 加域名，返回所需 DNS 记录；可触发验证 | 全自动：API Keys API 建限定域名的发送 key（只返回一次，直接写进 Infisical） | 全自动：记录交给 dns 能力写进 Cloudflare；Webhook API 建退信 Webhook | 全自动（域名状态、记录状态） | 可选（需核实列表接口） | 可选：向 `delivered@resend.dev` 发测试邮件（需 `--yes`） | `RESEND_ADMIN_API_KEY`（full access，仅 keel-stack 用，与应用的 `RESEND_API_KEY` 分开） | 有（`mcp-send-email`） |
| **Sentry** | errors / deploy_markers | 全自动（已实现） | 全自动：DSN 写进 Infisical（新） | 全自动：WebHooks 插件 + 告警规则 → relay（已实现） | 全自动（已实现） | 全自动（已实现，只取计数） | 已实现 | `SENTRY_AUTH_TOKEN`、`SENTRY_ORG` | 有（Sentry 远程 MCP） |
| **Better Stack** | uptime / heartbeat | 全自动（已实现） | 全自动：心跳 ping URL 写进 Infisical（新） | 半自动：升级策略接飞书（需核实 policies API 能否全自动） | 全自动（已实现） | — | 已实现 | `BETTERSTACK_API_TOKEN` | 有（`mcp.betterstack.com`） |
| **Grafana Cloud** | telemetry | 半自动：Cloud API 可建 stack，但免费版每个组织只有一个，建议人工建后由 keel-stack 发现 | 全自动：Cloud API 建 access policy（只写 scope）和 token | 全自动：Grafana 告警 provisioning API 建 contact point → relay（需核实） | 全自动 | 可选：用只读 token 查 `target_info` | 可选：发一条测试 OTLP 指标 | Cloud Access Policy token（`stacks:read`、`accesspolicies:write`） | 有（`mcp-grafana`） |
| **Langfuse** | llm | 半自动：用 API 建项目要组织级 key（官方文档标为企业版功能）；否则人工建项目和 key | 全自动：key 从环境变量取得后写进 Infisical；组织级 key 可用时 API 直接建项目 key | 全自动（写进密钥中心） | 全自动（用项目 key 读项目信息） | 可选：traces `limit=1` | 可选：发一条测试 trace | 项目 key，或组织级 key | 有（产品内置 MCP） |
| **PostHog** | analytics | 全自动：personal API key（`project:write`）可建项目 | 全自动：读项目 token（公开 key） | 全自动（写进密钥中心；授权域名可用 API 设置，需核实） | 全自动 | 可选：Query API 计数 | 可选：capture 一条测试事件 | `POSTHOG_PERSONAL_API_KEY`、`POSTHOG_HOST` | 有（PostHog MCP） |
| **Stripe** | payments | 只检查：开户、KYC、启用收款必须人工 | 半自动：restricted key 只能在 Dashboard 创建（需核实），人工建好放进环境变量后由 keel-stack 写进 Infisical | 全自动：Webhook endpoint API 建（signing secret 只返回一次，直接写进 Infisical） | 全自动（账号状态、Webhook 状态） | 可选：events `limit=1` | 可选：test mode 下触发测试事件 | `STRIPE_ADMIN_KEY`（仅 keel-stack 用，与应用 key 分开） | 有（Stripe 官方 MCP） |
| **飞书** | notify | 半自动：自定义机器人只能在客户端建（已实现为人工项） | 全自动：Webhook 写进 Infisical（新） | — | 全自动（格式检查） | — | 已实现（测试卡片） | 无（Webhook 本身即密钥） | 有（larksuite 官方 OpenAPI MCP），但自定义机器人 Webhook 不经过开放平台 |
| **Dokploy** | deploy | 只检查：应用由团队在 Dokploy 里创建（或由 keel 管理），keel-stack 只匹配 | 全自动：API（`x-api-key`）写应用环境变量（整块字符串，见 [§8.3](#83-写入-dokploy-的方式)） | — | 全自动（应用、环境变量、域名、最近部署） | — | — | `DOKPLOY_URL`、`DOKPLOY_API_KEY` | 有（`@dokploy/mcp`） |
| **GitHub Secrets** | deploy（第二目标） | — | 推荐通过 Infisical Secret Sync（不需要 keel-stack 自己加密）；直接调 GitHub API 需要 libsodium 加密，会引入依赖 | — | 全自动（只能读到密钥名和更新时间，读不到值） | — | — | 由 Infisical 的 GitHub 连接持有 | — |

**汇总：** 全自动为主的有 Infisical、Upstash、Resend、Sentry、PostHog、Cloudflare（DNS）。半自动为主的有 Supabase 外部备份、Grafana Cloud 建 stack、Langfuse 建项目、Better Stack 升级策略、飞书机器人。只检查的有 Stripe 开户、域名购买、Dokploy 建应用。

---

## 8. 密钥流转

### 8.1 总图

```mermaid
flowchart LR
  subgraph 服务商
    SB[Supabase<br/>DATABASE_URL]
    UP[Upstash<br/>REDIS_URL]
    RS[Resend<br/>RESEND_API_KEY]
    SE[Sentry<br/>SENTRY_DSN]
    BS[Better Stack<br/>心跳 ping URL]
    GC[Grafana Cloud<br/>OTLP endpoint + token]
    LF[Langfuse<br/>LANGFUSE_*]
    PH[PostHog<br/>POSTHOG_*]
    ST[Stripe<br/>STRIPE_*]
    FS[飞书<br/>ALERT_WEBHOOK_*]
  end
  KS{{keel-stack apply<br/>connect()}}
  INF[(Infisical<br/>项目 nichepop<br/>环境 production / staging)]
  DK[Dokploy<br/>每个应用的环境变量]
  GH[GitHub Secrets<br/>CI 用]
  SB & UP & RS & SE & BS & GC & LF & PH & ST --> KS
  FS -. 人工创建机器人后填入环境变量 .-> KS
  KS -- 写入，带 managed-by 标记 --> INF
  INF -- keel-stack deploy 插件<br/>受管区块写入 --> DK
  INF -- Infisical 原生 Secret Sync --> GH
```

文字版（不支持 mermaid 的地方）：

```
服务商 API ──(keel-stack connect, 内存中传递)──► Infisical ──┬─(keel-stack deploy 插件)──► Dokploy 应用环境变量
                                                            └─(Infisical Secret Sync)───► GitHub Secrets
人工产生的值（飞书 Webhook、Stripe restricted key）──► 操作者环境变量 / .env ──► keel-stack ──► Infisical
```

### 8.2 规则

1. **单向流动：服务商 → Infisical → 部署目标。** 部署目标里的值不会回写到 Infisical。`deploy.env.synced` 发现不一致时，以 Infisical 为准，plan 中显示 `~ 修改`。
2. **keel-stack 进程里不落盘。** 值只在内存里从服务商 API 传到 Infisical API，不写 `generated/`，不写 `.env`，不打印。plan 只显示密钥名和"新建 / 值已变化 / 未变化"。
3. **只返回一次的密钥**（Resend API key、Stripe Webhook signing secret、Grafana token、Supabase 数据库密码）在创建的同一次 `apply` 里直接写进 Infisical。如果写入失败，plan 下次会发现"服务商有带标记的资源，但 Infisical 里没有对应密钥"。由于原值取不回来，处理方式是轮换：删掉带标记的旧 key 并重建，plan 中显示为 `~ 修改（轮换）`。
4. **管理凭据不进应用环境。** keel-stack 自己的 token 放在运维者本地的 `.env` 或运维仓库 CI 的 secrets 里，也可以放在 Infisical 一个单独的环境里（例如 `keel-stack-admin`），通过 `infisical run -- keel-stack apply` 注入。是否支持后一种，见[开放问题](#13-开放问题需要-owner-拍板)。
5. **按环境隔离。** 每个 `environments` 里的环境对应 Infisical 的一个 environment。按环境区分的资源（Stripe live/test key、各环境的数据库）写进对应环境，不跨环境复制。
6. **手工密钥不覆盖。** Infisical 或 Dokploy 里已有同名、但不带标记的值时，keel-stack 只报告不一致，不覆盖（见 [§4.3.4](#434-写入密钥中心的约定)）。

### 8.3 写入 Dokploy 的方式

Dokploy 的应用环境变量是一整段 `KEY=VALUE` 文本，API 只能整段替换。为了不碰手工变量，deploy 插件维护一个**受管区块**：

```
# 用户自己的变量（keel-stack 不碰）
FEATURE_FLAG_X=1

# >>> managed-by: keel-stack (do not edit inside this block) >>>
SENTRY_DSN=...
DATABASE_URL=...
OTEL_SERVICE_NAME=nichepop-backend
# <<< managed-by: keel-stack <<<
```

- `apply` 只替换区块内的内容，区块外原样保留。
- 区块外已有同名变量时，不写进区块，报 `👀 需人工`（"Dokploy 应用 backend 里手工设置了 DATABASE_URL"）。
- 每个应用只写它需要的输出：按服务声明的能力算出，比如没用 `llm` 的服务不写 Langfuse key。
- 写入后是否触发重新部署由 `deploy.redeploy` 决定，默认不触发，只在 plan 中提示 `deploy.redeployed_after_change` 未满足。

另一种方案是让应用在 Dokploy 里用 Infisical CLI 或 agent 在启动时拉取密钥，keel-stack 只检查。两种方案的取舍见[开放问题](#13-开放问题需要-owner-拍板)。

### 8.4 示例：一个应用拿到的变量

| 变量 | 来自 | exposure |
|---|---|---|
| `DATABASE_URL` | Supabase（连接池地址） | secret |
| `REDIS_URL` | Upstash | secret |
| `RESEND_API_KEY` | Resend（限定域名的发送 key） | secret |
| `SENTRY_DSN` | Sentry | public-ok |
| `OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_EXPORTER_OTLP_HEADERS` | Grafana Cloud | secret（header 里有 token） |
| `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` / `LANGFUSE_HOST` | Langfuse | secret |
| `POSTHOG_PROJECT_API_KEY` / `POSTHOG_HOST` | PostHog | public-ok |
| `STRIPE_SECRET_KEY` / `STRIPE_WEBHOOK_SECRET` | Stripe | secret |
| `STRIPE_PUBLISHABLE_KEY` | Stripe | public-ok |
| `OTEL_SERVICE_NAME` / `OTEL_RESOURCE_ATTRIBUTES` / `SENTRY_ENVIRONMENT` | keel-stack 按统一命名算出 | public-ok |

---

## 9. 与现有 health.yml / providers 的兼容与迁移

### 9.1 什么不变

- **`health.yml`（schema 1.1）不变。** 它描述的是**服务**：探测、心跳、SLO、tier，以及服务级能力用哪个厂商（`service.providers`）。keel 继续从 `keel.yml` 生成它。本设计不要求 keel 改动。
- **`stack.yml` 的 `providers:`、`services:`、`health_sources` 含义不变**，所有现有示例照常工作。
- **doctor 的 L0–L3 服务等级不变。** 新增的"项目能力"报告是额外的一段。
- **`plan` / `apply` / `verify` / `setup sentry-feishu` 的现有行为不变。** 没有写 `capabilities` 也没有写 `profile` 的 `stack.yml`，行为与 v0.4.0 完全相同。
- **自建可选项不变**：`presets` 和 6 个槽位（metrics / traces / logs / errors / probes / notify）照旧渲染。

### 9.2 `providers:` 与 `capabilities:` 的关系

| | `providers:`（现有） | `capabilities:`（新增） |
|---|---|---|
| 作用范围 | 服务级能力的**全栈默认值**，可被每个 `health.yml` 覆盖 | 项目级的**账号配置**，加上服务级能力的默认厂商 |
| 涉及能力 | `errors`、`uptime`、`notify`、`heartbeat`、`deploy_markers` | 全部 12 个能力 |
| 谁来读 | 健康引擎（L0–L3） | 能力框架（契约检查）+ 健康引擎 |

**两者同时出现时：**

1. 服务级能力的解析顺序扩展为：`health.yml` 的 `service.providers` → `stack.yml` 的 `providers:` → `stack.yml` 的 `capabilities:` → profile → 自建栈推断 → 未声明。
2. 同一个能力在 `providers:` 和 `capabilities:` 里写了**不同厂商**，属于配置错误，`check` 报错并指出两处位置。写了相同厂商则合并：`capabilities.<cap>.options` 与 `providers.<cap>` 的同名字段，以 `providers` 为准，因为它离服务更近。
3. 现有 `providers.errors` 里的厂商字段（`project`、`tag_key`、`team`）在 `capabilities` 写法里放进 `options:`，两种写法都接受。

**迁移是可选的，可以分步做。** 推荐路径：

```yaml
# v0.4.0 写法（继续有效）
providers:
  errors: { provider: sentry, project: nichepop-backend, tag_key: server_name }
  uptime: betterstack
  notify: { provider: feishu, relay_url: https://relay.nichepop.com }

# 迁移后的写法
capabilities:
  errors: { provider: sentry, options: { project: nichepop-backend, tag_key: server_name } }
  uptime: betterstack
  notify: { provider: feishu, relay_url: https://relay.nichepop.com }
```

将来会提供 `keel-stack migrate --to capabilities`，打印改写后的 YAML，不直接改文件。`providers:` 至少保留到下一个主版本，`check` 不对它报弃用警告，直到 owner 决定弃用时间表。

### 9.3 schema 变化

- `.keel-stack/schema.json`（`stack.yml`）新增可选的 `profile`、`environments`、`domain`、`capabilities`、`deploy`，属于 minor 变化，旧文件全部有效。`keel_stack/config.py` 同步修改（AGENTS.md 要求两者保持一致）。
- `credentials:` 增加新厂商的默认变量（`DEFAULT_REFS` 扩展），规则不变：只接受 `${VAR}`。
- 新增 `.keel-stack/capability.schema.json`，用来校验契约文件本身。
- `health.schema.json` 不变。

### 9.4 现有插件的迁移

| 插件 | 现有 | 需要补 |
|---|---|---|
| `sentry` | plan / apply、doctor 检查、verify | `describe()`；`check()` 返回契约 ID；`connect()` 把 DSN 写进密钥中心；`errors.key.rate_limited` |
| `betterstack` | plan / apply、doctor 检查、verify | `describe()`；`check()`；`connect()` 把心跳 ping URL 写进密钥中心（解决现在"人工复制心跳 URL"的问题） |
| `feishu` | 路由解析、verify | `describe()`；`check()`；路由 Webhook 可以从密钥中心读 |

---

## 10. 与 keel 的边界

| 事项 | 归属 | 说明 |
|---|---|---|
| `keel.yml`、生成 `health.yml` | keel | 不变 |
| SDK 初始化代码（Sentry、OTel、PostHog、Langfuse） | keel（或团队自己） | keel-stack 只保证环境变量齐全、命名统一 |
| CI workflow（含发版、Sentry release、`pg_dump` 备份任务） | keel | keel-stack 检查结果（release 存在、备份桶有新对象），不写仓库文件 |
| 发版后检查（健康接口 + **数新 Sentry 问题**） | keel，可选功能 | **不属于 keel-stack 契约。** keel-stack 不判断"错误变多了没有" |
| 服务商账号：项目、key、DNS、Webhook、告警规则、监控 | keel-stack | 本设计 |
| 密钥写进 Infisical、同步到 Dokploy / GitHub Secrets | keel-stack | 本设计 |
| "有数据进来"检查（任意事件，只看有无） | keel-stack，可选 | 只证明 SDK 装上了 |

以后 keel 可能需要读取 `stack.yml` 的 `capabilities`，以便知道该生成哪些 SDK 初始化代码，比如启用了 `llm` 就加 Langfuse。这是 keel 的功能，本设计只保证 `capabilities` 的格式稳定、有 schema。

---

## 11. 实施顺序

每一阶段都是独立的 PR 系列，各自带一致性测试和模拟服务，不改变前一阶段的行为。

### 阶段 0：框架骨架（不接新厂商）

- 契约文件格式与 `.keel-stack/capability.schema.json`；随包发布 `errors.v1`、`notify.v1`、`uptime.v1`、`deploy_markers.v1`。
- `stack.yml` 解析 `profile` / `capabilities` / `deploy`，实现合并规则和 `plan --show-config`。
- 插件接口加 `describe()`；现有三个插件补 `describe()` 和 `check()`（契约 ID）。
- doctor 新增"项目能力"报告。
- `tests/conformance/` 框架，现有三个插件先跑通。

### 阶段 1：密钥中心，加上现有 Sentry / Better Stack 接入

- `infisical` 插件（`secrets.v1`）和 `SecretsHub` 接口。
- `sentry.connect()`：DSN 写进 Infisical。`betterstack.connect()`：心跳 URL 写进 Infisical。`feishu`：Webhook 从 Infisical 读。
- `dokploy` 插件（`deploy.v1`）：受管区块写入、一致性检查。
- GitHub Secrets：通过 Infisical Secret Sync。
- 这一阶段完成后，现有用户就能得到"Sentry DSN 自动出现在 Dokploy 里"的效果。

### 阶段 2：观测类

- `grafana-cloud`（`telemetry.v1`）、`langfuse`（`llm.v1`）、`posthog`（`analytics.v1`）。
- deploy 插件写统一身份变量（`OTEL_SERVICE_NAME`、`OTEL_RESOURCE_ATTRIBUTES`）。
- 各自的"有数据进来"检查。

### 阶段 3：基础设施类

- `cloudflare`（`dns.v1`），以及由其他能力提出 DNS 记录需求的机制。
- `resend`（`email.v1`），依赖 dns。
- `supabase`（`database.v1`），加上 R2 桶和凭据（`backups: r2`）。
- `upstash`（`cache.v1`）。

### 阶段 4：支付

- `stripe`（`payments.v1`）：账号状态只检查，Webhook 全自动，key 半自动。
- 放在最后，因为它涉及真实资金和 live / test 模式隔离，需要最谨慎的一致性测试。

### 每个阶段的发布要求

- `bash tests/run.sh` 全部通过（含 linkcheck）。
- 新厂商有模拟服务，所有用例不访问外部服务。
- 支持矩阵中"需核实"的项，在该阶段用真实测试账号确认，并更新本文。
- `docs/health-contract.md`、`docs/configuration.md`、README 同步更新。

---

## 12. 不做什么

- 不分析错误内容、日志内容、trace 内容、用户行为或支付数据。
- 不对"有数据进来"设阈值或告警；不做趋势分析。
- 不替代 Sentry / Grafana / Better Stack 自己的告警，只负责把它们接到 notify。
- 不管理应用代码、CI workflow 和 SDK 初始化（keel 的范围）。
- 不调用 MCP；不在 CI 之外维护任何状态文件。
- 不删除根资源（项目、数据库、区域），即使带 `--prune`。
- 不替人完成需要付款、KYC 或在客户端手工操作的步骤，只给出步骤并在之后检查。
- 暂不做 `auth` 能力（owner 已确认第一套组合先不做）。

---

## 13. 开放问题（需要 owner 拍板）

以下事项本文给出了倾向或选项，但**没有决定**：

1. **Dokploy 密钥同步方式。** 有两个方案：
   - A：keel-stack 用 API 把值写进 Dokploy 的受管区块（本文的默认写法）；
   - B：应用启动时用 Infisical CLI 或 agent 拉取，keel-stack 只检查。

   A 简单，但 Dokploy 里会有一份值的副本；B 只有一份值，但应用启动流程要改，属于 keel 的范围。
2. **写入后是否自动重新部署。** `deploy.redeploy` 默认 `false`。是否允许 `apply --yes` 触发 Dokploy 重新部署？
3. **管理凭据放在哪里。** keel-stack 自己的十几个管理 token 是否也存进 Infisical（例如单独的 `keel-stack-admin` 环境，通过 `infisical run` 注入），还是只放在运维 CI 的 secrets 里？
4. **`backups: r2` 的边界。** Supabase 不能直接备份到 R2。`pg_dump` 定时任务由 keel 生成（GitHub Actions），还是由 Dokploy 定时任务承担？keel-stack 是否只负责桶、凭据和新鲜度检查？
5. **契约文件放在哪里。** 随包放在 `keel_stack/capabilities/`（随版本发布），还是放在 `.keel-stack/capabilities/`（与 schema 并列）？是否允许项目放自己的契约覆盖？
6. **`manual` 状态是否算"配好"。** 插件做不到的 must 项（比如 Better Stack 升级策略接飞书）目前给 👀 `manual`。是否提供 `acknowledge:` 字段，让人工确认后记作 ✅？
7. **"有数据进来"的默认窗口和默认开关。** profile 里默认 7 天开启，还是默认关闭、按需开启？
8. **环境模型。** `environments` 默认只有 `production`。staging 是否进入第一套组合？Supabase / Upstash 是每个环境各建一个实例，还是共用？
9. **会产生费用的创建。** Supabase 项目、Upstash 付费实例、Grafana Cloud stack 建出来可能收费。`apply` 是否需要额外的 `--allow-billable` 确认？
10. **Langfuse 建项目。** 组织级 key 是企业版功能。是否接受"人工建项目 + keel-stack 检查和写密钥"作为默认（半自动），还是考虑自建 Langfuse（有 headless 初始化）？
11. **Stripe key。** 服务端 key 是否强制要求 restricted key（`payments.key.restricted` 从 should 提升为 must）？
12. **`providers:` 的弃用时间表。** 是否在某个版本开始对 `providers:` 给出弃用提示，还是长期两种写法并存？
13. **profile 是否允许项目自定义。** 只用随包的 profile，还是允许 `profile: ./profiles/my.yml`？
14. **GitHub Secrets 是否也走受管同步。** 本文建议用 Infisical 原生 Secret Sync，避免引入 libsodium 依赖。如果团队不用 Infisical，GitHub Secrets 是否需要 keel-stack 自己写？
15. **项目名与资源命名。** 各服务商的根资源默认用 `name`（如 `nichepop`），还是 `name-<environment>`？已有手工资源名不同时，是要求在 `options` 里写明，还是按标签或描述自动发现？
