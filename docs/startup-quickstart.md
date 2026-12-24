# 初创团队 10 分钟接入指南

目标：让服务达到 **L1**，然后用一条命令证明整条链路真的通。L1 包括：
- 能知道服务挂了：API 有拨测，后台程序有心跳；
- 告警能进飞书群；
- 错误能被 Sentry 捕获，并告警到飞书。

托管服务用的是：
- **Sentry**：错误上报；
- **Better Stack**：拨测和心跳；
- **飞书群机器人**：收告警。

整个过程只用命令行和 YAML，用法类似 Terraform，但不需要状态文件：
- 写好 YAML；
- `keel-stack plan` 列出缺什么、会新建什么、会改什么；
- `keel-stack apply` 照着执行。

唯一需要自己跑的是一个很小的 `alert-relay`，它把 Sentry 告警转成飞书卡片。

> 字段的完整说明见 [服务健康契约（health.yml）与 plan / apply](health-contract.md)。
>
> **已经在用 keel？** 不用手写 `health.yml`：服务团队在 `keel.yml` 里写服务信息，keel 生成 `health.yml`，运维的 `stack.yml` 用 `health_sources` 一次读入所有服务仓库的文件。完整示例和从零到 `verify` 的步骤见 [`examples/keel-e2e/`](../examples/keel-e2e/README.md)，原理见 [keel 对接说明](keel-integration.md)。

## 0. 准备账号（一次性，约 3 分钟）

| 要准备的 | 在哪里拿 | 放到哪个环境变量 |
|---|---|---|
| Sentry 组织 slug | Sentry → Settings → Organization | `SENTRY_ORG`（也可以写在 stack.yml 的 `providers.errors.organization`） |
| Sentry Auth Token（权限 `project:read`、`project:write`、`org:read`，要自动建项目再加 `team:read`） | Sentry → Settings → Auth Tokens | `SENTRY_AUTH_TOKEN` |
| Sentry 团队 slug（用来自动建项目） | Sentry → Settings → Teams | `SENTRY_TEAM`（或 `providers.errors.team`） |
| 自建 Sentry 的地址（用 SaaS 就不用填） | | `SENTRY_URL` |
| Better Stack API Token | Better Stack → Settings → API tokens | `BETTERSTACK_API_TOKEN` |
| 飞书群机器人 webhook（建议开启签名校验）。critical 服务的告警走 `p0_prod`，其余走 `p1_ops`；只建一个群时填 `ALERT_WEBHOOK_URL` 即可 | 飞书群 → 设置 → 群机器人 → 自定义机器人 | `ALERT_WEBHOOK_P0_PROD`、`ALERT_WEBHOOK_P1_OPS`（或 `ALERT_WEBHOOK_URL`）；签名密钥放 `FEISHU_SIGN_SECRET` |
| 一个随机字符串，保护对公网开放的 alert-relay | `openssl rand -hex 16` | `ALERT_RELAY_WEBHOOK_TOKEN` |

**凭据只放在环境变量、`stack.yml` 旁边的 `.env`，或 CI 的 secrets 里**，不要写进 `health.yml` 或 `stack.yml`。

如果变量名和上表不同，在 `stack.yml` 里用 `${VAR}` 引用即可。`stack.yml` 只接受 `${VAR}` 这种引用，直接写真实值会报错：

```yaml
credentials:
  sentry: { token: "${SENTRY_TOKEN_PROD}" }
```

keel-stack 不会把凭据写进文件，也不会打印出来。

## 1. 写声明（约 3 分钟）

`stack.yml` 写用哪家服务、告警发到哪里。

```yaml
version: 1
name: acme
providers:
  errors:
    provider: sentry
    project: acme-backend      # 几个服务共用一个项目时写上
    tag_key: server_name       # 共用项目时，用哪个 tag 区分服务（值默认是服务名）
  uptime: betterstack
  heartbeat: betterstack
  deploy_markers: sentry
  notify:
    provider: feishu
    relay_url: https://relay.example.com   # alert-relay 的公网地址，Sentry 要能访问到
    # tier_routes: { standard: p0_prod }   # 可选：改某个 tier 的默认路由
services:
  - name: billing-api
    health_file: ../billing-api/health.yml
  - name: billing-worker
    health_file: ../billing-api/worker.health.yml
```

每个服务一个 `health.yml`，放在服务仓库里。用 keel 的话由 keel 根据 `keel.yml` 生成（见 [`examples/keel-e2e/`](../examples/keel-e2e/README.md)），不用 keel 就照下面手写：

```yaml
version: 1
service:
  name: billing-api            # 必须和应用里 OpenTelemetry / Sentry 用的服务名一致
  kind: api                    # 对外提供 HTTP：靠拨测判断是否活着
  tier: critical               # 告警走 p0_prod
  level: L1
  probes:
    readiness: https://billing.example.com/readyz
```

```yaml
version: 1
service:
  name: billing-worker
  kind: worker                 # 没有 HTTP 端口：靠心跳判断是否活着（至少声明一个）
  tier: standard               # 告警走 p1_ops
  level: L1
  heartbeats:
    - { name: billing-worker-loop, max_age: 15m }
```

## 2. 看计划（1 分钟）

```bash
keel-stack plan
```

它直接读 Sentry、Better Stack 的实际状态，和 YAML 对比，只读、不改任何东西：

```
━━ sentry · Sentry（错误上报、发版标记）
  + 新建      Sentry 项目 acme/acme-backend：在 team backend 里新建  [billing-api, billing-worker]
  ~ 修改      WebHooks 插件 → alert-relay：启用并指向 https://relay.example.com/webhook/sentry?…
  + 新建      告警规则「keel-stack: new issue -> notify [server_name=billing-api]」：出现带 server_name=billing-api 的新 issue 时调用 webhook
  + 新建      告警规则「keel-stack: new issue -> notify [server_name=billing-worker]」：…
  👀 需人工   应用接入 Sentry SDK：项目建好后，在应用里设置 SENTRY_DSN
━━ betterstack · Better Stack（拨测、心跳）
  + 新建      拨测 https://billing.example.com/readyz：新建监控「keel-stack: billing-api readiness」，每 180 秒检查一次
  + 新建      心跳 billing-worker-loop：新建心跳「keel-stack: billing-worker-loop」（超过 15m 没收到就告警）
  👀 需人工   心跳 billing-worker-loop 的上报：建好后在 Better Stack → Heartbeats 复制 URL，放进应用的环境变量
  👀 需人工   Better Stack 告警发到飞书：在 Better Stack 的 escalation policy 里接上飞书
━━ feishu · 飞书（告警通知）
  ✓ 已就绪    路由 p0_prod 的飞书机器人：ALERT_WEBHOOK_URL 已设置
```

- `+ 新建` / `~ 修改` / `- 删除`：`apply` 会做的事。
- `👀 需人工`：keel-stack 做不了的事，例如在应用里设置 `SENTRY_DSN`、建飞书机器人。这些不算漂移。
- `⛔ 无法确认` / `❔ 待核实`：缺凭据，只能列出要核实的项；变量名会写在里面。
- `🗑 不再声明`：keel-stack 以前建的资源，现在 YAML 里已经没有了。只有加 `--prune` 才会删除。

## 3. 执行（1 分钟）

```bash
keel-stack apply          # 先显示计划，输入 yes 才执行
keel-stack apply --yes    # CI / 脚本里用
```

重复执行不会重复创建。keel-stack 只改自己建的资源，这些资源的名字以 `keel-stack: ` 开头；手动建的规则、监控和心跳只会被读取和计数，不会被改动。删除默认不做，需要显式加 `--prune`。

然后在应用里完成计划里标 👀 的几项：
- 设置 `SENTRY_DSN`，让事件带上 `server_name`；
- 在任务每次成功后请求心跳 URL；
- 在 Better Stack 的 escalation policy 里接上飞书。

## 4. 跑起 alert-relay（约 2 分钟）

Sentry 没有飞书集成，需要 alert-relay 做转换。它必须能被 Sentry 从公网访问到，比如挂在已有的反向代理后面，地址形如 `https://relay.example.com`。

alert-relay 以镜像发布，用你自己的平台运行即可：Docker、Dokploy、Kubernetes 都可以。keel-stack 不负责部署。下面是用 Docker 的例子：

```bash
docker login ghcr.io                     # 私有镜像，需要一个有 read:packages 权限的 token
docker run -d --name alert-relay --restart unless-stopped -p 9095:9095 \
  -e ALERT_RELAY_WEBHOOK_TOKEN=... -e ALERT_WEBHOOK_P0_PROD=... -e ALERT_WEBHOOK_P1_OPS=... \
  -v alert-relay-state:/var/lib/alert-relay ghcr.io/brizenchi/keel-stack-relay:0.7.0
```

`apply` 会把 `ALERT_RELAY_WEBHOOK_TOKEN` 自动带进 Sentry 的 webhook 地址。这条 `/webhook/sentry` 直连路径按 Sentry 的级别送卡片：fatal 发到 `p0_prod`，其他发到 `p1_ops`。如果想按服务 tier 分级、合并重复告警、静默告警，请改用告警通知中枢（`/ingest/sentry`），见 [notification-hub-quickstart.md](notification-hub-quickstart.md)。

## 5. 体检和端到端验证（1 分钟）

```bash
keel-stack doctor                 # 每个服务达到哪一级（L0–L3），附下一步
keel-stack verify                 # 先看会发什么
keel-stack verify --yes           # 真的发
```

`verify --yes` 会验证三条链路：
- **通知**：发一张测试卡片，飞书接口确认收到。
- **错误**：发一条测试错误到 Sentry，带上服务的 tag。然后自动确认 Sentry 收到了，再确认 alert-relay 收到告警并成功投递到飞书。
- **拨测**：确认监控是 up 状态，开一个测试事件，60 秒后自动解决。

标为 👀 的步骤需要人工确认：去飞书群看一眼卡片到了没有，并在 Sentry 里把测试 issue 标记为已解决。

## 6. 放进 CI（可选）

```yaml
- run: keel-stack plan --fail-on drift
  env:
    SENTRY_AUTH_TOKEN: ${{ secrets.SENTRY_AUTH_TOKEN }}
    SENTRY_ORG: acme
    BETTERSTACK_API_TOKEN: ${{ secrets.BETTERSTACK_API_TOKEN }}
    ALERT_WEBHOOK_URL: ${{ secrets.FEISHU_WEBHOOK }}
```

遇到下面两种情况，CI 会失败：
- 有服务商的实际状态和 YAML 不一致；
- 缺凭据，没法确认。

想按等级卡，就用 `keel-stack doctor --fail-on missing`。

## 下一步

- 要达到 **L3**：在发布流程里创建 Sentry release。用 keel 的话，keel 的发布流程会自动登记（见 [keel 对接说明](keel-integration.md#4-keel-registers-a-sentry-release)）；否则用 `sentry-cli releases new/finalize` 或 `getsentry/action-release`。
- 服务多了：在 `stack.yml` 里用 `health_sources` 一次读入多个服务仓库的 `health.yml`（见 [health_sources](health-contract.md#1-where-a-declaration-lives)）。
- 还不能做的：扫描仓库自动生成 YAML（`init`），以及自动部署 alert-relay。见 [后续计划](health-contract.md#11-not-yet--roadmap)。
