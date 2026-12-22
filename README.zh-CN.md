# keel-stack

**可插拔、强稳定、脱离云厂商绑定的 Docker 运行健康与全链路可观测框架 —— 15 分钟随时套用到任意 SaaS 服务。**

[English](README.md) | [简体中文](README.zh-CN.md)

`keel-stack` 与 [`keel`](https://github.com/brizenchi/keel)（GitHub 层代码质量、CI 门禁与发布治理）双仓协同：纯 Docker Compose 即可在任意 Linux 主机一键拉起全套可观测底座，同时支持零业务改造成本平滑切换到主流开源或商业/云后端。

---

## 根目录唯一声明式配置（`stack.yml`）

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

## 6 个极简核心命令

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

## 总线 + 6 大可插拔槽位架构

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

## 默认内置的 5 条生产底线
1. **OTel 管道加固**：首位必挂 `memory_limiter`；Metrics 管道自动剥离 `tenant_id` / `user_id` / `request_id` / `trace_id` / `session_id` / `email` / `raw_url`（Traces/Logs 完整保留）；Traces/Logs 自动脱敏敏感凭据；尾部采样 100% 保留错误与慢请求（默认 `>= 1000ms`），正常流量按 10% 采样。
2. **内存与磁盘硬上限**：每个容器强制配置 `restart: unless-stopped`、`mem_limit`、`json-file` 日志轮转（`20m × 3`）和真实 `healthcheck`；所有本地存储强制写入保留期（默认指标 `30d` / 日志 `14d` + Compactor / 链路 `7d`）。
3. **100% GitOps 零手工点 UI**：数据源、4 套看板、告警规则、抑制策略与 Caddy 配置全部由代码生成，换机 5 分钟满血重建。
4. **告警治理防疲劳**：`P0`/`P1`/`P2` 分级路由 + 服务根因抑制（服务容器 OOM/崩溃循环时抑制该服务的 HTTP 告警；探针失败时抑制其延迟告警）；飞书交互卡片直达 **5 分钟现场窗口 Grafana / Loki / Tempo 链接 + Runbook 链接**。
5. **安全与双向死手开关**：内部端口默认绑定 `127.0.0.1`，`keel-stack check` 拦截无鉴权公网裸奔；`alert-relay` 暴露 `/healthz` 供外部 `keel probes` 探测并支持定时外发心跳。

## 15 分钟接入任意 SaaS 服务
1. **启动底座**：`keel-stack init --preset full-oss && cp .env.example .env && keel-stack check && keel-stack up`
2. **业务 Compose 追加 5 行环境变量**：参考 [`starters/docker-compose.app-snippet.yml`](starters/docker-compose.app-snippet.yml)
3. **拷贝极薄语言 Starter**：[`starters/go/`](starters/go/README.md) · [`starters/node-ts/`](starters/node-ts/README.md) · [`starters/python/`](starters/python/README.md)
4. **与 `keel` 无缝握手（可选）**：一键打通 Contract A（吞入 `ops/keel-alert-rules.yml`）、Contract B（上线竖线标注 + GlitchTip Release）、Contract C（发布后 PromQL SLO 门禁自动回滚），详见 [`docs/keel-integration.md`](docs/keel-integration.md)。

## 文档导航
- [架构与 5 条生产底线](docs/architecture.md)
- [配置参考（`stack.yml` 与 CLI 命令）](docs/configuration.md)
- [6 大可插拔槽位与云后端切换](docs/providers.md)
- [15 分钟 SaaS 接入指南](docs/saas-onboarding.md)
- [与 `keel` 双仓集成（Contracts A / B / C）](docs/keel-integration.md)
- [运维手册、备份恢复与常见 Runbook](docs/operations.md)
- [服务健康契约（`health.yml`）](docs/health-contract.md)
- [配置示例](examples/full-oss.stack.yml) · [更新日志](CHANGELOG.md) · [开源协议](LICENSE)
