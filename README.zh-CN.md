# keel-stack

**服务健康的"装配说明书 + 体检表"。服务买托管的就好，keel-stack 负责确认每一项真的接上了，并且证明告警真的能收到。**

[English](README.md) | [简体中文](README.zh-CN.md)

> **v0.5.0 新增：告警通知中枢。** 面向小团队，飞书优先。数值类（磁盘、额度、拨测、证书、心跳）和事件类（Sentry、Stripe、服务商通知邮件）都按 P0/P1/P2 分级，送到飞书、Slack、Telegram 或 Discord。
> - 最短路径：[10 分钟本地演示](docs/notification-hub-quickstart.md#2-10-分钟本地演示不需要任何服务商账号)，不需要任何服务商账号。
> - 文档：[上手指南与 stack.yml 字段参考](docs/notification-hub-quickstart.md) · [怎么运行（Compose、Dokploy、已有 Prometheus、Kubernetes）](docs/notification-hub-run.md) · [设计、决定、接口](docs/notification-hub.md) · [示例](examples/notification-hub/README.md)。
>
> ```bash
> keel-stack build                                   # native configs only -> generated/hub/
> docker compose --env-file .env up -d               # with docs/run/docker-compose.yml (or Dokploy / your Prometheus / Kubernetes)
> keel-stack verify --yes
> ```


初创团队一般不自建监控：错误用 Sentry，拨测用托管服务，告警进飞书群。真正容易出问题的是"接线"：新服务没人加拨测，Sentry 项目没配告警规则，告警渠道从来没测过。keel-stack 专门补这一块：

1. **声明**：在 YAML 里写清楚。`stack.yml` 写每项能力用哪家服务、告警发到哪里；每个服务的 `health.yml` 写这个服务该有什么（以后由 [`keel`](https://github.com/brizenchi/keel) 生成）。凭据只写成 `${VAR}` 引用，真实值来自环境变量或 `.env`；
2. **计划**：用法类似 Terraform，但不需要状态文件（`keel-stack plan`）。它直接读各服务商的实际状态，列出缺什么、会新建什么、会改什么。`--fail-on drift` 可以作为 CI 门槛；
3. **执行**：照计划执行（`keel-stack apply`）。执行前要求确认，CI 里用 `--yes`；重复执行不会重复创建。只改自己建的资源（名字以 `keel-stack: ` 开头），删除要显式加 `--prune`；
4. **体检和验证**：看每个服务实际达到 L0–L3 哪一级（`keel-stack doctor`），并端到端证明告警真的能到（`keel-stack verify`）。

自建的 OpenTelemetry + VictoriaMetrics + Grafana 那套仍然保留，作为**可选的免费方案**，不再是核心。

---

## 怎么用

```yaml
# stack.yml：用哪家服务、告警发到哪里（不写 presets = 只用托管服务，sync 只生成 alert-relay）
version: 1
providers:
  errors: { provider: sentry, project: billing, tag_key: server_name }
  uptime: betterstack
  heartbeat: betterstack
  deploy_markers: sentry
  notify: { provider: feishu, relay_url: https://relay.example.com }   # critical 走 p0_prod，其余走 p1_ops
services:
  - { name: billing-api, health_file: ../billing-api/health.yml }
  - { name: billing-worker, health_file: ../billing-api/worker.health.yml }
```

```yaml
# 服务仓库里的 health.yml
version: 1
service:
  name: billing-api                # 即 OpenTelemetry 的 service.name
  kind: api                        # api 靠拨测判断存活 · worker / cron 靠心跳
  tier: critical
  level: L1                        # L0 存活+通知 · L1 +错误上报 · L2 +心跳 · L3 +部署标记
  probes:
    readiness: https://billing.example.com/readyz
```

```bash
keel-stack plan                  # 列出缺什么、会新建什么、会改什么（只读）
keel-stack apply                 # 执行：Sentry 项目 + webhook + 告警规则，Better Stack 监控 + 心跳
keel-stack doctor                # 体检：每个服务达到哪一级，附下一步
keel-stack verify --yes          # 发测试错误 / 测试卡片 / 测试事件，确认真的能收到
```

| 能力 | 插件（plan / apply） | 另外支持 |
|---|---|---|
| 拨测 | Better Stack：自动建监控 | 自建 Blackbox |
| 心跳 | Better Stack：自动建心跳 | 自建心跳指标 |
| 错误上报 | Sentry：项目、指向 alert-relay 的 webhook、新 issue 告警规则（有 `tag_key` 时每个服务一条） | 自建 GlitchTip |
| 告警通知 | 飞书：检查每条路由的 webhook；真实送达由 `verify` 证明 | Slack / PagerDuty / Webhook（只看声明） |
| 部署标记 | Sentry releases（只检查） | Grafana 注解 |

还不能做的：扫描仓库自动生成 YAML（`init`），以及自动部署 alert-relay。见[后续计划](docs/health-contract.md#11-not-yet--roadmap)。

从这里开始：**[初创团队 10 分钟接入指南](docs/startup-quickstart.md)** · [服务健康契约、plan / apply（`health.yml`）](docs/health-contract.md)

---

## 可选：自建免费方案

以下内容都是可选的自建方案，适合想自己运行监控的团队。

### 根目录唯一声明式配置（`stack.yml`）

```yaml
# yaml-language-server: $schema=.keel-stack/schema.json
version: 1
name: my-saas-obs

presets:
  - full-oss        # 全开源本地栈：OTel + VictoriaMetrics + vmalert + Loki + Tempo + GlitchTip + Grafana + Blackbox + 飞书 Relay
  - saas-pg-redis   # 追加 postgres_exporter、redis_exporter 与 Cron/Worker 心跳告警
  - secure-ingress  # 启用 Caddy 自动 HTTPS + OTLP / PromQL Bearer Token 鉴权

ingress:
  domain: obs.example.com

services:
  - name: billing-api
    health_url: https://billing.example.com/healthz
    ready_url: https://billing.example.com/readyz
    alert_route: p0_prod
    keel_alert_rules: ../billing-api/ops/keel-alert-rules.yml # 对接 keel Contract A
```

### 6 个极简核心命令

```bash
# 1. 安装（Linux / macOS，仅需 Python 3 + PyYAML 或 uv，以及 Docker Compose v2+）
./install.sh

# 2. 初始化 stack.yml 与 .env.example，并自动渲染 generated/
keel-stack init --preset full-oss,saas-pg-redis,secure-ingress

# 3. 校验 stack.yml 并确定性渲染 generated/（--check 用于 CI 漂移校验）
keel-stack sync [--check]

# 4. 静态护栏 + docker compose config 校验（可选 --live 运行态烟雾自检）
keel-stack check [--strict] [--live]

# 5. 一键启停（启动前自动检测未 sync 漂移）
keel-stack up
keel-stack down

# 6. 验证告警通道 & 查看接入端点与运行状态
keel-stack notify-test --route p0_prod
keel-stack status [--json]
```

---

### 总线 + 6 大可插拔槽位架构

业务代码**永远只需 `OTEL_EXPORTER_OTLP_ENDPOINT` + `SENTRY_DSN`**，修改 `stack.yml` 一行即可切换任意后端：

```
SaaS 业务 ──OTLP──► [Caddy TLS+鉴权] ──► OTel Collector（memory_limiter + 高基数防爆 + PII脱敏 + 智能尾部采样）
                                            ├── metrics: VictoriaMetrics | Prometheus | AWS AMP | Grafana Cloud | Datadog | OTLP
                                            ├── traces:  Tempo | Jaeger | Honeycomb | Grafana Cloud | Datadog | OTLP | none
                                            └── logs:    Loki | ClickHouse | 阿里云 SLS | Datadog | OTLP | none
                    errors:  GlitchTip（100% 兼容 Sentry SDK，轻量稳跑）| Sentry SaaS | External | none
                    probes:  Blackbox（HTTP/TLS 14天预警/TCP）| Uptime Kuma | none
                    notify:  alert-relay（飞书 HMAC加签+code==0严校+重试+Fallback | Slack | PagerDuty | Webhook）+ 双向死手开关
                    展示总线: Grafana（100% GitOps 预置数据源、Tempo⇄Loki 一键跳、Exemplar、4 套预置看板 + 上线竖线叠层）
```

### 默认内置的 5 条生产底线
1. **OTel 管道加固**：首位必挂 `memory_limiter`；Metrics 管道自动剥离 `tenant_id` / `user_id` / `request_id` / `trace_id` / `session_id` / `email` / `raw_url`（Traces/Logs 完整保留）；Traces/Logs 自动脱敏敏感凭据；尾部采样 100% 保留错误与慢请求（默认 `>= 1000ms`），正常流量按 10% 采样。
2. **内存与磁盘硬上限**：每个容器强制配置 `restart: unless-stopped`、`mem_limit`、`json-file` 日志轮转（`20m × 3`）和真实 `healthcheck`；所有本地存储强制写入保留期（默认指标 `30d` / 日志 `14d` + Compactor / 链路 `7d`）。
3. **100% GitOps 零手工点 UI**：数据源、4 套看板、告警规则、抑制策略与 Caddy 配置全部由代码生成，换机 5 分钟满血重建。
4. **告警治理防疲劳**：`P0`/`P1`/`P2` 分级路由 + 服务根因抑制（服务容器 OOM/崩溃循环时抑制该服务的 HTTP 告警；探针失败时抑制其延迟告警）；飞书交互卡片直达 **5 分钟现场窗口 Grafana / Loki / Tempo 链接 + Runbook 链接**。
5. **安全与双向死手开关**：内部端口默认绑定 `127.0.0.1`，`keel-stack check` 拦截无鉴权公网裸奔；`alert-relay` 暴露 `/healthz` 供外部 `keel probes` 探测并支持定时外发心跳。

### 15 分钟接入任意 SaaS 服务
1. **启动底座**：`keel-stack init --preset full-oss && cp .env.example .env && keel-stack check && keel-stack up`
2. **业务 Compose 追加 5 行环境变量**：参考 [`starters/docker-compose.app-snippet.yml`](starters/docker-compose.app-snippet.yml)
3. **拷贝极薄语言 Starter**：[`starters/go/`](starters/go/README.md) · [`starters/node-ts/`](starters/node-ts/README.md) · [`starters/python/`](starters/python/README.md)
4. **与 `keel` 对接（可选）**：`keel.yml` 是唯一的服务配置；keel 为每个服务生成 `health.yml`，keel-stack 据此接好各家服务（`health_sources` 一次读入多个仓库），keel 发版时登记 Sentry release（达到 L3），并在发版后检查健康接口和 Sentry 新错误数。原来的 PromQL 方案（Contract A / C）保留为自建可选项。详见 [`docs/keel-integration.md`](docs/keel-integration.md) 和 [`examples/keel-e2e/`](examples/keel-e2e/README.md)。

## 文档导航
- [初创团队 10 分钟接入指南](docs/startup-quickstart.md)
- [架构与 5 条生产底线](docs/architecture.md)
- [配置参考（`stack.yml` 与 CLI 命令）](docs/configuration.md)
- [6 大可插拔槽位与云后端切换](docs/providers.md)
- [15 分钟 SaaS 接入指南](docs/saas-onboarding.md)
- [与 `keel` 对接（keel.yml → health.yml → plan / apply / verify）](docs/keel-integration.md)
- [运维手册、备份恢复与常见 Runbook](docs/operations.md)
- [服务健康契约（`health.yml`）](docs/health-contract.md)
- [告警通知中枢：上手指南](docs/notification-hub-quickstart.md)
- [告警通知中枢：怎么运行](docs/notification-hub-run.md)
- [告警通知中枢：设计、决定、接口](docs/notification-hub.md)
- [配置示例](examples/full-oss.stack.yml) · [更新日志](CHANGELOG.md) · [开源协议](LICENSE)
