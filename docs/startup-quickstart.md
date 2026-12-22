# 初创团队 10 分钟接入指南

目标：让一个服务达到 **L1**：有拨测、告警能进飞书群、错误能被 Sentry 捕获并告警到飞书，然后用一条命令证明整条链路真的通。

托管服务用的是：**Sentry**（错误）、**Better Stack**（拨测和心跳）、**飞书群机器人**（收告警）。keel-stack 只负责声明、体检、自动接入和验证；唯一需要自己跑的是一个很小的 `alert-relay`，它把 Sentry 告警转成飞书卡片。

> 字段的完整说明见 [服务健康契约（health.yml）](health-contract.md)。

## 0. 准备账号（一次性，约 3 分钟）

| 要准备的 | 在哪里拿 | 放到哪个环境变量 |
|---|---|---|
| Sentry 组织 slug | Sentry → Settings → Organization | `SENTRY_ORG` |
| Sentry Auth Token（权限 `project:read`、`project:write`、`org:read`、`team:read`） | Sentry → Settings → Auth Tokens | `SENTRY_AUTH_TOKEN` |
| Sentry 团队 slug（用来自动建项目） | Sentry → Settings → Teams | `SENTRY_TEAM` |
| 自建 Sentry 的地址（用 SaaS 就不用填） | | `SENTRY_URL` |
| Better Stack API Token | Better Stack → Settings → API tokens | `BETTERSTACK_API_TOKEN` |
| 飞书群机器人 webhook（建议开启签名校验） | 飞书群 → 设置 → 群机器人 → 自定义机器人 | `ALERT_WEBHOOK_P0_PROD`（签名密钥放 `FEISHU_SIGN_SECRET`） |
| （可选）一个随机字符串，保护对公网开放的 alert-relay | `openssl rand -hex 16` | `ALERT_RELAY_WEBHOOK_TOKEN` |

**凭据只放在环境变量或 CI 的 secrets 里**，不要写进 `health.yml` 或 `stack.yml`。keel-stack 不会把它们写进文件，也不会打印出来。

## 1. 跑起 alert-relay（约 2 分钟）

Sentry 没有飞书集成，需要 alert-relay 做转换。它必须能被 Sentry 从公网访问到（例如挂在已有的反向代理后面，`https://relay.example.com`）。

```bash
./install.sh
keel-stack init --preset minimal        # 生成 stack.yml 与 generated/
cp .env.example .env                    # 填好第 0 步的飞书 webhook
docker compose -f generated/docker-compose.yml --env-file .env up -d alert-relay   # 只启动 alert-relay
# 想连自建免费方案一起跑：keel-stack up
```

> **关于 `ALERT_RELAY_WEBHOOK_TOKEN`（可选）**：设置后，`/webhook/*` 都必须带上这个 token。`keel-stack setup` 会自动把它加到 Sentry 的 webhook 地址里。但目前生成的 Compose 不会把它传给 alert-relay 容器，自建方案里的 Alertmanager / Grafana 也还不会带它。所以：
> - 只用托管方案时：通过 `extensions.extra_compose_files` 给 alert-relay 加上这个环境变量即可；
> - 同时跑自建告警时：先不要设置，否则自建告警会被拒绝。

## 2. 写声明（约 2 分钟）

`stack.yml` 里写全局默认（所有服务共用）：

```yaml
providers:
  errors: sentry
  uptime: betterstack
  heartbeat: betterstack
  notify:
    provider: feishu
    relay_url: https://relay.example.com
services:
  - name: billing-api
    health_file: ../billing-api/health.yml
```

服务仓库里的 `health.yml`（以后由 keel 生成）：

```yaml
version: 1
service:
  name: billing-api            # 必须和应用里 OpenTelemetry / Sentry 用的服务名一致
  tier: critical
  level: L1
  probes:
    readiness: https://billing.example.com/healthz
```

## 3. 体检（1 分钟）

```bash
keel-stack doctor
```

每个服务、每项能力会给出一个状态：✅ 已接好 / 🟡 部分接好 / ❌ 没接 / ⚪ 未核实（缺凭据，只看了声明），并附具体下一步，例如：

```
━━ billing-api  [critical]  目标 L1 · 当前 未达到 L0
  ❌ 没接     拨测 uptime     betterstack  0/1 个探针已被 Better Stack 监控覆盖
       → 在 Better Stack 新建 HTTP 监控：https://billing.example.com/healthz
  ✅ 已接好    告警通知 notify   feishu       路由 p0_prod 已配置飞书 webhook（ALERT_WEBHOOK_P0_PROD）
  ❌ 没接     错误上报 errors   sentry       Sentry 项目 acme/billing-api 不存在
       → keel-stack setup sentry-feishu --service billing-api（先 dry-run 看计划，再加 --apply）
```

## 4. 自动接入 Sentry → 飞书（1 分钟）

```bash
keel-stack setup sentry-feishu --service billing-api           # 先看计划，不会改动任何东西
keel-stack setup sentry-feishu --service billing-api --apply   # 真正执行
```

它会：找到或创建 Sentry 项目 → 启用 WebHooks 并指向 alert-relay → 创建"出现新 issue 就告警"的规则。重复执行不会重复创建。

然后在应用里设置 `SENTRY_DSN`（Sentry 项目 → Settings → Client Keys；`starters/` 里的模板已内置 Sentry SDK）。

拨测这一项第一版还不能自动创建：按 doctor 的提示，在 Better Stack 里给 `/healthz` 加一个 HTTP 监控，并在 Better Stack 的 escalation policy 里接上飞书。

## 5. 端到端验证（1 分钟）

```bash
keel-stack verify --service billing-api          # 先看会发什么
keel-stack verify --service billing-api --yes    # 真的发
```

- **通知**：发一张测试卡片，飞书接口确认收到。
- **错误**：发一条测试错误到 Sentry，自动确认 Sentry 收到了，再确认 alert-relay 收到告警并成功投递到飞书。
- **拨测**：确认监控是 up 状态，开一个测试事件并在 60 秒后自动解决。

标为 👀 的步骤需要人工确认：去飞书群看一眼卡片到了没有，并在 Sentry 里把测试 issue 标记为已解决。

## 6. 放进 CI（可选）

```yaml
- run: keel-stack doctor --fail-on missing --json > doctor.json
  env:
    SENTRY_AUTH_TOKEN: ${{ secrets.SENTRY_AUTH_TOKEN }}
    SENTRY_ORG: acme
    BETTERSTACK_API_TOKEN: ${{ secrets.BETTERSTACK_API_TOKEN }}
    ALERT_WEBHOOK_P0_PROD: ${{ secrets.FEISHU_WEBHOOK }}
```

只要有服务在目标等级要求的能力上"没接"，CI 就会失败。

## 下一步

- 要达到 **L2**：在 `health.yml` 里声明 `heartbeats`，并在 Better Stack 建同名心跳。
- 要达到 **L3**：发布时创建 Sentry release（`sentry-cli releases new/finalize`）。
