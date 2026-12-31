# 告警通知中枢：上手指南

这份指南写给第一次试用的人：在另一台机器、另一个系统里，从零把 keel-stack 的告警通知中枢跑起来。每一步都能直接复制执行。

你会得到这样一套东西：

- 服务商的数值告警和事件告警都按 **P0 / P1 / P2** 分级，送到对应的飞书群（或 Slack / Telegram / Discord）。数值告警包括磁盘、额度、拨测、证书、心跳；事件告警包括 Sentry 新错误、Stripe 扣款失败、服务商通知邮件。
- 同一个问题合并成一张卡片，问题恢复后会发恢复卡片。
- P0 没恢复时每 30 分钟提醒一次。
- P2 每天早上汇总成一条。
- 维护期间可以静默告警，用一条命令就能演练每一级告警是否真的送达。

设计和接口说明见 [notification-hub.md](notification-hub.md)，里面的 [§18 接口一览](notification-hub.md#18-接口一览) 讲怎么新增服务商、渠道和部署目标。

## 目录

1. [前置条件](#1-前置条件)
2. [10 分钟演示（不需要任何服务商账号）](#2-10-分钟演示不需要任何服务商账号)
3. [接入真实服务](#3-接入真实服务)
4. [常用操作](#4-常用操作)
5. [排障：收不到卡片怎么查](#5-排障收不到卡片怎么查)
6. [升级与卸载](#6-升级与卸载)
7. [stack.yml 字段参考](#7-stackyml-字段参考)

---

## 1. 前置条件

keel-stack **只接入已经部署好的服务**：它生成配置并检查接线，不部署任何组件。

| 需要什么 | 说明 |
|---|---|
| 已经部署好的组件 | 二选一：<br>• **A. 自己部署**：Prometheus、Alertmanager、blackbox_exporter、alert-relay，用 Docker、Dokploy、Kubernetes 或其他方式都可以。版本参考：[`prom/prometheus:v2.55.1`](https://hub.docker.com/r/prom/prometheus)、[`prom/alertmanager:v0.27.0`](https://hub.docker.com/r/prom/alertmanager)、[`prom/blackbox-exporter:v0.30.0`](https://hub.docker.com/r/prom/blackbox-exporter)、`ghcr.io/neobangllc/keel-stack-relay:0.11.0`。对接要点见 [对接已部署的组件](notification-hub-run.md)。<br>• **B. Grafana Cloud 免费版**：Prometheus 和 Alertmanager 由 Grafana Cloud 托管，你只需要运行 Grafana Alloy（[`grafana/alloy:v1.5.1`](https://hub.docker.com/r/grafana/alloy)）和 alert-relay |
| relay 镜像 | `ghcr.io/neobangllc/keel-stack-relay` 是公开镜像，直接 `docker pull`，不用登录 |
| Python 3.10 以上，加上 PyYAML | keel-stack CLI 需要 |
| 公网地址或隧道 | 接真实服务商时需要，用 B 方式演示时也需要：服务商和 Grafana Cloud 要能访问到 alert-relay。可以用 `cloudflared tunnel --url http://localhost:9095` 或 `ngrok http 9095` |
| 飞书群机器人的 webhook | 获取方法见下文 |

**拿到飞书机器人 webhook：**

1. 打开飞书群，进入 **设置 → 群机器人 → 添加机器人 → 自定义机器人**。
2. 复制 webhook 地址，形如 `https://open.feishu.cn/open-apis/bot/v2/hook/xxxx`。
3. 可选：在 **安全设置** 里勾选"签名校验"，复制得到的密钥，它就是 `sign_secret`。

建议建三个群，分别给 P0、P1、P2 用。只想快速试一下，三个变量填同一个 webhook 也可以。

**安装 keel-stack：**

```bash
git clone https://github.com/neobangllc/keel-stack.git
cd keel-stack && git checkout v0.11.0
./install.sh                      # 安装到 ~/.local/bin/keel-stack
keel-stack --version              # keel-stack 0.11.0
```

---

## 2. 10 分钟演示（不需要任何服务商账号）

演示里有一个假的 Supabase：它的指标由你 PUT 进 alert-relay。还有用 curl 发送、按服务商方式签名的假 Sentry 和 GitHub 事件。除此之外，链路和正式使用完全一样：Prometheus（或 Grafana Cloud）→ Alertmanager → alert-relay → 飞书。

### 2.1 准备

```bash
mkdir -p ~/hub-demo && cd ~/hub-demo
cp <keel-stack 仓库>/examples/notification-hub/demo/stack.yml <keel-stack 仓库>/examples/notification-hub/demo/.env.example .
cat > .env <<ENV
ALERT_RELAY_INGEST_TOKEN=$(openssl rand -hex 32)
ALERT_RELAY_ADMIN_TOKEN=$(openssl rand -hex 32)
ALERT_WEBHOOK_P0=https://open.feishu.cn/open-apis/bot/v2/hook/你的P0群
ALERT_WEBHOOK_P1=https://open.feishu.cn/open-apis/bot/v2/hook/你的P1群
ALERT_WEBHOOK_P2=https://open.feishu.cn/open-apis/bot/v2/hook/你的P2群
GITHUB_WEBHOOK_SECRET=$(openssl rand -hex 16)
SENTRY_CLIENT_SECRET=$(openssl rand -hex 16)
ENV
keel-stack build                  # 生成 generated/hub/；本次需要的镜像、挂载和密钥见 generated/hub/RUNNING.md
```

两个 token 都是随机生成的，而且必须不同，缺一个 relay 就拒绝启动：
- `ALERT_RELAY_INGEST_TOKEN` 给上报方用：Alertmanager、邮件 Worker、心跳，以及没有签名的映射；
- `ALERT_RELAY_ADMIN_TOKEN` 给运维和 Prometheus 用：`/metrics`、`/digest`、`/digest/flush`、`/-/reload`。

Sentry、GitHub、Stripe 的事件只认签名，所以 `GITHUB_WEBHOOK_SECRET`、`SENTRY_CLIENT_SECRET` 不能留空：留空时 relay 会拒收这些事件（HTTP 503），并在日志里写明是哪个变量。`.env` 不要提交到仓库。

`stack.yml` 里通知只按级别配：

```yaml
notify:
  P0: [{ url: "${ALERT_WEBHOOK_P0}", at: [all] }]   # at：@谁；飞书的 all 表示 @所有人
  P1: ["${ALERT_WEBHOOK_P1}"]
  P2: ["${ALERT_WEBHOOK_P2}"]                        # 每天汇总一次
```

渠道按 URL 自动识别：飞书、Slack、Discord、Telegram，其他地址按通用 JSON webhook 发送。

### 2.2 接到已部署的组件

**A. 自己部署的组件。**

1. 在 `stack.yml` 里写上组件之间互相访问的地址，然后重新 `keel-stack build`：

   ```yaml
   hub:
     endpoints: { alertmanager: "<Alertmanager 地址>:9093", relay: "<relay 地址>:9095", probe: "<blackbox 地址>:9115" }
   ```

2. 按 [对接已部署的组件 §2](notification-hub-run.md#2-每个组件要用哪些生成文件) 把文件交给各组件：
   - Prometheus 用 `prometheus/`；
   - Prometheus 另外要有 `relay_admin_token` 文件（抓取 relay 的 `/metrics`）；
   - Alertmanager 用 `alertmanager/alertmanager.yml`，另外要有 `relay_ingest_token` 文件；
   - blackbox 用 `blackbox/blackbox.yml`；
   - alert-relay 用 `relay/config.json`，并设置 `.env` 里的变量。
3. 按 `generated/hub/RUNNING.md` 的 "Apply a new build" 一节，用 curl 调用三个组件的 `/-/reload`（Prometheus 要开 `--web.enable-lifecycle`），或者直接重启它们。

**B. Grafana Cloud 免费版。**

1. 注册 Grafana Cloud，在 stack 详情页拿到 Prometheus 和 Alertmanager 的地址、User，再建一个 Access Policy token。`.env` 里要填的变量见 [§3.8](#39-grafana-cloud-部署)。
2. 在 `stack.yml` 里设置：
   - `hub.target: grafana-cloud`；
   - `hub.public_url` 写 relay 的公网地址（可以用隧道）；
   - `hub.endpoints.relay` 写 Alloy 访问 relay 的地址。

   然后执行：

   ```bash
   keel-stack build
   # 按 generated/hub/RUNNING.md 的 "Upload to Grafana Cloud" 一节，用 mimirtool 上传规则和 Alertmanager 配置
   ```

3. 运行 Grafana Alloy（挂载 `alloy/config.alloy`）和 alert-relay。relay 额外设置 `ALERTMANAGER_URL`、`ALERTMANAGER_USERNAME`、`ALERTMANAGER_PASSWORD`，见 [对接已部署的组件 §6](notification-hub-run.md#6-grafana-cloud)。

**检查接线：**

```bash
# 按 generated/hub/RUNNING.md 的 "Is everything connected?" 一节检查：规则已加载、路由已合并、relay 配置是最新的
```

下面的命令假设 relay 地址是 `http://localhost:9095`，换成你的 relay 地址即可。

### 2.3 看到每一种卡片

先把 token 和签名密钥设成变量，再定义一个按 Sentry 方式签名发送的小函数，方便后面复制：

```bash
export T=$(grep ALERT_RELAY_INGEST_TOKEN .env | cut -d= -f2)   # 上报方
export M=$(grep ALERT_RELAY_ADMIN_TOKEN .env | cut -d= -f2)    # 运维
export SC=$(grep SENTRY_CLIENT_SECRET .env | cut -d= -f2)
sentry() {   # sentry '<JSON>'：用 client secret 签名（Sentry-Hook-Signature），不需要 token
  SIG=$(printf '%s' "$1" | openssl dgst -sha256 -hmac "$SC" | sed 's/^.* //')
  curl -H "Sentry-Hook-Resource: issue" -H "Sentry-Hook-Signature: $SIG" -H "Content-Type: application/json" \
    --data-binary "$1" http://localhost:9095/ingest/sentry
}
```

**P0：磁盘 97%（拉取的数值告警）。** 大约 1 分钟后，P0 群会收到红色卡片 `[P0] [supabase-demo] SupabaseDiskUsageHigh`，并 @所有人。

```bash
curl -X PUT -H "Authorization: Bearer $M" --data-binary @generated/hub/demo/supabase-demo.P0.prom \
  http://localhost:9095/demo/metrics/supabase-demo
```

**恢复卡片。** 把磁盘改回正常值，大约 1 分钟后会收到绿色的 `[RESOLVED]` 卡片。

```bash
curl -X PUT -H "Authorization: Bearer $M" --data-binary @generated/hub/demo/supabase-demo.normal.prom \
  http://localhost:9095/demo/metrics/supabase-demo
```

**P1：Sentry 新错误（推送的事件告警）。** 10 到 30 秒后，P1 群会收到橙色卡片。卡片的项目显示为 `demo-app`，因为 `demo-backend` 是这个项目的别名。

```bash
sentry '{"action":"created","data":{"issue":{"id":"101","title":"ZeroDivisionError: division by zero","culprit":"app.checkout","level":"error","project":{"slug":"demo-backend"},"web_url":"https://sentry.io/issues/101/"}}}'
```

把同一个 issue 标记为已解决，会收到恢复卡片：

```bash
sentry '{"action":"resolved","data":{"issue":{"id":"101","title":"ZeroDivisionError: division by zero","level":"error","project":{"slug":"demo-backend"}}}}'
```

**P1：主分支 CI 失败（GitHub webhook）。** 演示配置里有 `github-demo`，仓库 `demo-org/demo-app` 登记在 `demo-app` 下。按 GitHub 的方式签名后发送，P1 群会收到 `[P1] [demo-app] CIWorkflowFailed`；把 `failure` 改成 `success` 再发一次，会收到恢复卡片。

```bash
S=$(grep GITHUB_WEBHOOK_SECRET .env | cut -d= -f2)
B='{"action":"completed","repository":{"full_name":"demo-org/demo-app","default_branch":"main"},"workflow_run":{"name":"CI","event":"push","head_branch":"main","conclusion":"failure","run_number":7,"html_url":"https://github.com/demo-org/demo-app/actions/runs/7"}}'
SIG=$(printf '%s' "$B" | openssl dgst -sha256 -hmac "$S" | sed 's/^.* //')
curl -H "X-GitHub-Event: workflow_run" -H "X-Hub-Signature-256: sha256=$SIG" -H "Content-Type: application/json" \
  --data-binary "$B" http://localhost:9095/ingest/github      # 只认签名，不带 token
```

**P2：进入每日汇总。** `level: warning` 会被定为 P2。P2 不会立刻发送，而是先缓冲在 relay 里，每天 09:00（`Asia/Shanghai`）汇总成一条。演示时可以手动触发：

```bash
sentry '{"action":"created","data":{"issue":{"id":"102","title":"Deprecated API used","level":"warning","project":{"slug":"demo-backend"}}}}'
curl -H "Authorization: Bearer $M" http://localhost:9095/digest              # 看缓冲里有什么
curl -XPOST -H "Authorization: Bearer $M" http://localhost:9095/digest/flush  # 立刻发送 P2 汇总卡片
```

**心跳。** 演示项目声明了心跳 `demo-nightly-job`，`max_age` 是 3 分钟。启动 3 分钟后如果一直没人上报，P1 群会收到 `HeartbeatMissed`。上报一次心跳就会恢复：

```bash
curl -H "Authorization: Bearer $T" http://localhost:9095/heartbeat/demo-nightly-job
```

**服务商通知邮件。** 这一步模拟邮件接入：Cloudflare Worker、IMAP 和通用 HTTP 三种接入方式，最后都走这个端点。

```bash
printf 'From: Supabase <noreply@supabase.com>\r\nSubject: Your project abcdefghijklmnopqrst is running out of disk space\r\nDate: Thu, 24 Dec 2026 07:12:00 +0000\r\n\r\nDisk usage reached 86%%.\r\n' > mail.eml
curl -H "Authorization: Bearer $T" -H "Content-Type: message/rfc822" --data-binary @mail.eml http://localhost:9095/ingest/email
```

这封邮件会变成 `SupabaseDiskUsageHigh`（P1），和拉取的磁盘告警用同一个告警名。这时如果磁盘指标正处在 P0，Alertmanager 会用 P0 抑制这条邮件告警，避免重复通知。

**演练每一级出口：** 用 RUNNING.md 的 "Test alerts" 一节，每个级别向 Alertmanager 发一条测试告警：

```bash
for sev in P0 P1 P2; do
  curl -XPOST http://<alertmanager>:9093/api/v2/alerts -H 'Content-Type: application/json' \
    -d "[{\"labels\":{\"alertname\":\"HubDrill\",\"severity\":\"$sev\",\"signal\":\"drill\",\"project\":\"drill\"},\"annotations\":{\"title\":\"drill $sev\"}}]"
done
```

### 2.4 结束演示

演示数据只存在 relay 的 demo 端点里。在 `stack.yml` 里删掉 `supabase-demo` 资源（或者整个 demo 配置），重新 build 并重载即可。用 Grafana Cloud 的话，删除规则命名空间 `keel-stack-hub`。

---

## 3. 接入真实服务

### 3.1 从示例开始

```bash
mkdir -p ~/acme-hub && cd ~/acme-hub
cp <keel-stack 仓库>/examples/notification-hub/stack.yml .
mkdir -p mappings && cp <keel-stack 仓库>/examples/notification-hub/mappings/*.yml mappings/
```

示例按团队写：一份 `stack.yml` 管所有项目，几个项目共用的资源只写一次（`resources` 下的 `used_by`）。先按你的情况改三处：

- `name`；
- `hub.public_url`：relay 的公网地址，必须是 https；
- `notify`（每个级别发到哪些 webhook）和 `projects`。

用不到的资源直接删掉，不用的 webhook（比如 Telegram）也删掉。也可以直接用 `keel-stack init --example team` 生成同样的起步文件。然后执行：

```bash
keel-stack validate                 # 离线格式检查；改了变量就同步更新 .env.example
cp .env.example .env                # 逐项填值，不用的留空
keel-stack build
```

**把 relay 暴露到公网。** 生产环境可以放在 Dokploy 或其他平台的反向代理后面：把 `https://hub.你的域名` 转发到这台机器的 9095 端口。临时试用可以用隧道：

```bash
cloudflared tunnel --url http://localhost:9095     # 把打印出来的 https 地址填到 hub.public_url，然后重新 build
```

**接到已部署的组件。** 按 [对接已部署的组件](notification-hub-run.md) 操作：
- 在 `hub.endpoints` 里写好各组件之间互相访问的地址；
- 把 `generated/hub/` 里的文件交给对应组件；
- 拉取用的密钥（比如 Supabase 的 secret key）做成文件，放在 `hub.secrets_dir` 下，文件名见 `generated/hub/RUNNING.md`；
- relay 需要 `.env` 里的全部变量。

接好之后，`curl https://hub.你的域名/healthz` 应该返回 `{"status": "ok", ...}`，RUNNING.md 最后的检查清单应该全部通过。

**以后每次改了 `stack.yml`：** 执行 `keel-stack build`，然后按 RUNNING.md 的 "Apply a new build" 一节用 curl 调用 Prometheus、Alertmanager 和 relay 的 `/-/reload`。改了 `.env` 的话，要重启 relay。下文写"重新生效"指的就是这一步。

### 3.2 Supabase：指标和通知邮件

**拉取指标**（磁盘 ≥80% 报 P1，≥95% 报 P0）：

1. 打开 Supabase Dashboard → 你的项目 → **Project Settings → API Keys**，复制 **secret key**（以 `sb_secret_` 开头）。旧项目用 `service_role` key。
2. 在 `.env` 里写 `SUPABASE_MAIN_SECRET_KEY=sb_secret_...`，并在 `stack.yml` 里填好 `resources.supabase-main.project_ref`。project ref 是项目 URL 里那 20 位小写字母。
3. 把 secret key 写进 Prometheus 能读到的文件 `<secrets_dir>/supabase_main_secret_key`（文件名见 `RUNNING.md`）。执行 `keel-stack build`，然后重新生效。打开 `http://localhost:9090/targets`，`hub/supabase-main` 应该是 **UP**。

> ⚠️ **风险说明。** Supabase 的 Metrics API 只接受 secret key，而 secret key 拥有项目 API 的完整权限。它只放在你自己的环境里：`.env` 和 Prometheus 读取的密钥文件。keel-stack 不会把它写进任何生成的文件。请限制这台机器的访问权限；key 泄露时，到 Supabase 后台轮换。
>
> 不想给 key 也可以：删掉 `credentials`，keel-stack 会给出警告并关闭拉取，只用下面的邮件推送。
>
> **需核实：** 指标名 `node_filesystem_*{mountpoint="/data"}` 中 `/data` 这个挂载点，要在真实项目上确认一次：
>
> ```bash
> curl -u service_role:$SUPABASE_MAIN_SECRET_KEY https://<ref>.supabase.co/customer/v1/privileged/metrics | grep node_filesystem_size
> ```
>
> 如果挂载点不同，复制 `keel_stack/hub/providers/supabase.yml` 到你的 `providers/` 目录，改掉 `mountpoint`，再在 `stack.yml` 里设 `hub.providers_dir: providers`。

**通知邮件**（Supabase 的平台告警只发邮件）。默认方案是 Cloudflare Email Worker，它的代码由 `keel-stack build` 生成在 `generated/hub/email-worker/`：

1. 你的域名要托管在 Cloudflare。打开 **Email → Email Routing**，启用后按提示添加 MX 记录。
2. 部署 Worker：

   ```bash
   cd generated/hub/email-worker
   npx wrangler deploy
   npx wrangler secret put HUB_TOKEN        # 填 ALERT_RELAY_INGEST_TOKEN 的值
   ```

   `wrangler.toml` 里的 `HUB_URL` 来自 `hub.public_url`。建议同时把 `BACKUP_EMAIL` 设成一个已验证的邮箱：每封邮件都会再转发一份过去，中枢挂了也不会丢。
3. 在 **Email Routing → Routing rules** 里新建一个自定义地址，比如 `alerts@你的域名`，Action 选 **Send to a Worker**，再选中刚部署的 Worker。
4. 让 Supabase 的邮件到达这个地址。Supabase 只发给账号或组织的邮箱，所以要在那个邮箱里加一条自动转发规则：发件人是 `supabase.com` 时，转发到 `alerts@你的域名`。

邮件按发件人和标题关键词匹配（映射文件 `keel_stack/hub/mappings/supabase.email.yml`）。**需核实：** Supabase 实际的发件地址和标题措辞，收到第一封真实邮件后要核对一次。

**不用 Cloudflare 的话：**

- **通用 HTTP。** 任何"邮件转 webhook"服务（Mailgun、Postmark、SendGrid 的 inbound 等）都可以把邮件 POST 到 `https://hub.你的域名/ingest/email`，带上 `Authorization: Bearer <ALERT_RELAY_INGEST_TOKEN>`。请求体有两种形式：
  - JSON：`{"from","subject","text","received_at"}`；
  - 原始邮件：`Content-Type: message/rfc822`。
- **IMAP。** 让中枢直接轮询一个邮箱：

  ```yaml
  hub:
    email_ingest: [imap]
    imap: { host: "${IMAP_HOST}", user: "${IMAP_USER}", password: "${IMAP_PASSWORD}", folder: Alerts, interval_seconds: 60 }
  ```

  relay 每分钟读一次未读邮件；读过的邮件会被标为已读。Gmail 需要使用"应用专用密码"。

### 3.3 Sentry：新错误进中枢

Sentry 没有飞书集成，所以新问题经中枢发送：

1. 打开 Sentry → **Settings → Developer Settings → Custom Integrations → Create New Integration → Internal Integration**。
2. **Webhook URL** 填 `https://hub.你的域名/ingest/sentry`，不带 token：relay 只认用 Client Secret 签名的事件。
3. **Permissions** 里给 Issue & Event 只读权限；**Webhooks** 里勾选 **issue**（created / resolved）。保存。
4. 复制集成页上的 **Client Secret**，在 `.env` 里写 `SENTRY_CLIENT_SECRET=...`，然后重新生效。relay 校验 `Sentry-Hook-Signature`；这个变量为空时，relay 拒收所有 Sentry 事件（HTTP 503）。
5. 把 Sentry 项目的 slug 写进对应项目的 `projects.<名字>.aliases`，告警就会显示成你的项目名。

级别映射：`fatal` → P0，`error` → P1，`warning`、`info`、`debug` → P2。在 Sentry 里点"Resolve"会发出恢复卡片；没人处理时，告警 72 小时后自动结束。

> 旧的 `/webhook/sentry`（Sentry 直连飞书）在 v0.10.0 删除了，改用 `/ingest/sentry`。

### 3.4 Stripe：扣款失败、争议

1. 打开 Stripe Dashboard → **Developers → Webhooks → Add endpoint**（新版界面叫 Workbench → Webhooks）。
2. **Endpoint URL** 填 `https://hub.你的域名/ingest/stripe`，不带 token：relay 只认签名。
3. 选择事件：`invoice.payment_failed`、`invoice.paid`、`charge.dispute.created`、`payout.failed`。
4. 保存后点 **Reveal signing secret**，在 `.env` 里写 `STRIPE_WEBHOOK_SECRET=whsec_...`，然后重新生效。relay 会校验 `Stripe-Signature`，允许 5 分钟的时间误差；这个变量为空时拒收所有 Stripe 事件。

级别：扣款失败是 P1；争议和打款失败是 P0。同一张发票后来付款成功（`invoice.paid`）会自动恢复。告警里只有事件类型和对象 ID，不包含金额和客户信息。

### 3.5 GitHub：主分支 CI 失败通知

keel v3 起不再自己发 CI 通知，改由中枢接收 GitHub 的 `workflow_run` webhook：

- 仓库**默认分支**上的 workflow 失败（`failure`）或超时（`timed_out`）→ P1；项目是 `tier: critical` 时 → P0。
- 同一个 workflow 之后在默认分支上成功 → 恢复卡片。
- PR 触发的运行（`pull_request`、`pull_request_target`）和其他分支上的运行都不通知。
- 没登记的仓库按 P2 进每日汇总，卡片的项目显示为"未登记仓库 owner/repo"，提醒你把它加进 `projects.<名字>.repos`。

`stack.yml`：

```yaml
resources:
  github-acme:
    provider: github
    credentials: { webhook_secret: "${GITHUB_WEBHOOK_SECRET}" }   # 必填
    used_by: [nichepop, shopkit]
projects:
  nichepop:
    tier: critical                       # 失败 → P0
    repos: [acme/nichepop-backend, acme/nichepop-web]
  shopkit:
    repos: [acme/shopkit]                # standard → P1
```

接线（`generated/hub/RUNNING.md` 的接线清单里也有）：

1. 生成一个随机串作为 secret，比如 `openssl rand -hex 32`，写进 `.env`：`GITHUB_WEBHOOK_SECRET=...`，然后让 relay 重新读取环境变量（重启 relay）。
2. 打开 GitHub 仓库（或整个组织）→ **Settings → Webhooks → Add webhook**：
   - **Payload URL**：`https://hub.你的域名/ingest/github`，不带 token：relay 只认用 secret 签名的事件
   - **Content type**：`application/json`
   - **Secret**：第 1 步的值。relay 会校验 `X-Hub-Signature-256`，签名不对返回 401；`GITHUB_WEBHOOK_SECRET` 为空时拒收所有事件（503）。
   - **Which events**：选 **Let me select individual events**，只勾 **Workflow runs**，取消默认的 Pushes。
   - 勾选 **Active**，保存。
3. GitHub 保存后会先发一个签名的 `ping`，relay 返回 202（忽略），在 **Recent Deliveries** 里能看到。
4. 想确认整条链路：在默认分支上故意让一次 CI 失败，P1 群会收到 `[P1] [项目] CIWorkflowFailed`；修好后再跑一次成功，会收到 `[RESOLVED]`。

一个组织 webhook 可以覆盖组织下所有仓库，只需在 `repos` 里登记关心的仓库。没人修的失败 72 小时后自动结束。发布、部署类 workflow 的失败也会走同一条规则（它们也是 `workflow_run`）；不想要的话，在 GitHub 里只对需要的仓库配置 webhook，或者在团队映射文件（`hub.mappings`）里写自己的规则。

### 3.6 Upstash、Resend：额度

| 服务商 | 去哪里拿凭据 | `.env` | 告警 |
|---|---|---|---|
| Upstash Redis | Console → **Account → Management API → Create API key**；`database_id` 在数据库详情页 | `UPSTASH_EMAIL`（账号邮箱）、`UPSTASH_API_KEY` | 存储用量占上限：≥80% 报 P1，≥95% 报 P0 |
| Resend | Dashboard → **API Keys**（任何 key 都能读 `/usage`） | `RESEND_API_KEY` | 月度额度 ≥80% 报 P1、≥95% 报 P0；免费版另有每日额度 |

这两家是通过 json_exporter 读取官方 JSON API 的：

- Upstash 读 `/v2/redis/stats/{id}` 的 `current_storage`，以及 `/v2/redis/database/{id}` 的 `db_disk_threshold`；
- Resend 读 `GET /usage` 的 `emails.monthly.used` 和 `emails.monthly.limit`。

**需核实：** 字段名取自官方 OpenAPI 文档，还没有用真实账号验证过。

### 3.7 拨测和证书

**可配置的拨测**写在顶层 `probes:` 里：HTTP（方法、请求头、请求体，断言状态码、响应体和延迟）、TCP、DNS、TLS 证书、任意脚本，以及插件（包括 LLM 健康）。每个拨测都可以单独设置 `every`、`for`、`level`。写法和部署方式见 [拨测](probes.md)。

最简单的写法是在项目下写 `probes: [URL]`，会自动检查三件事：

- 可用性：`tier: critical` 的项目挂 3 分钟报 P0，其他项目挂 5 分钟报 P1；
- 响应时间：10 分钟平均超过 2 秒报 P2；
- 证书剩余天数：少于 14 天报 P2，少于 7 天报 P1，少于 2 天报 P0。

```yaml
projects:
  nichepop:
    tier: critical
    probes: [https://nichepop.com/healthz]
```

**定时任务心跳：** 在项目下声明 `heartbeats`，任务每次跑完后 curl 一次（token 放在请求头里，不要放进 URL）：

```bash
curl -fsS -H "Authorization: Bearer $ALERT_RELAY_INGEST_TOKEN" https://hub.你的域名/heartbeat/nichepop-nightly-export
```

超过 `max_age` 没有上报就报 P1，一次都没上报过也报 P1。

### 3.8 Better Stack、PagerDuty：P0 呼叫（可选）

默认情况下，P0 不会转给外部值班工具，只是未恢复时每 30 分钟重复提醒一次。需要电话或排班时，在 `notify.P0` 里多写一项。它只收 P0 告警，恢复时会自动关闭：

```yaml
notify:
  P0:
    - "${ALERT_WEBHOOK_P0}"
    - { channel: pagerduty, routing_key: "${PAGERDUTY_ROUTING_KEY}" }        # PagerDuty Events API v2
    # 或者：{ channel: betterstack, url: "${BETTERSTACK_INCOMING_WEBHOOK}" }
```

**Better Stack 的设置**（**需核实**，界面名称以实际为准）：

1. 打开 Uptime → **Integrations → Importing data → Incoming webhook → Add**，复制生成的 URL，填到 `BETTERSTACK_INCOMING_WEBHOOK`。
2. 在这个集成的设置里，把 Alert ID 设为 `incident.id`。
3. 把 "Resolve incident" 设为：`incident.status` 包含 `resolved`。

如果 Better Stack 自己的通知（邮件、Slack 等）已经能送到团队的群，就在 `resources` 里给它写 `delivery: native`。这样中枢只记录"已覆盖"，不会重复转发。

### 3.9 Grafana Cloud 部署

这种部署方式不需要自己跑 Prometheus 和 Alertmanager。只需要改一行配置：

```yaml
hub:
  target: grafana-cloud
  public_url: https://hub.你的域名     # 必填：Grafana Cloud 的 Alertmanager 要能访问到 relay
```

在 `.env` 里填以下变量，值都在 Grafana Cloud Portal 的 stack 详情里：

| 变量 | 值 |
|---|---|
| `GRAFANA_CLOUD_PROM_URL` | Prometheus 卡片 → **Details** 里的 URL 去掉末尾的 `/push`，形如 `https://prometheus-prod-xx.grafana.net/api/prom` |
| `GRAFANA_CLOUD_PROM_USER` | 同一页的 User（数字） |
| `GRAFANA_CLOUD_AM_URL` | Alertmanager 的地址，形如 `https://alertmanager-prod-xx.grafana.net` |
| `GRAFANA_CLOUD_AM_USER` | Alertmanager 的 User（数字） |
| `GRAFANA_CLOUD_API_KEY` | Access Policy token，需要 `metrics:write`、`rules:write`、`alerts:write` 权限 |

```bash
keel-stack build
```

规则和 Alertmanager 配置由你用 mimirtool 上传（`cortextool` 参数相同）。RUNNING.md 的 "Upload to Grafana Cloud" 一节有现成的命令：

```bash
mimirtool rules load --address=$GRAFANA_CLOUD_PROM_URL --id=$GRAFANA_CLOUD_PROM_USER --key=$GRAFANA_CLOUD_API_KEY --namespace=keel-stack-hub generated/hub/prometheus/rules/hub.rules.yml
# 先把 alertmanager.yml 复制一份临时文件，把里面的 __ALERT_RELAY_INGEST_TOKEN__ 换成 ALERT_RELAY_INGEST_TOKEN 的值，用完删掉：
mimirtool alertmanager load --address=$GRAFANA_CLOUD_AM_URL --id=$GRAFANA_CLOUD_AM_USER --key=$GRAFANA_CLOUD_API_KEY /tmp/alertmanager.yml
```

Alloy、exporter 和 relay 要你自己运行，写法见 [怎么运行 §5](notification-hub-run.md#5-grafana-cloud)。

---

## 4. 常用操作

| 想做什么 | 命令或做法 |
|---|---|
| 检查格式 | `keel-stack validate`（`--json` 输出机器可读格式，`--strict` 把警告也当错误，适合放进 CI） |
| 看接线状况 | RUNNING.md 的 "Is everything connected?" 和 "Wiring checklist" 两节：Prometheus `/targets` 和 `/rules`、Alertmanager 的 Status 页、relay `/healthz` 的 `config_sha256` |
| 演练每级出口 | RUNNING.md 的 "Test alerts" 一节：每个级别 `curl POST <alertmanager>/api/v2/alerts` 一条；P2 再带 admin token `curl POST <relay>/digest/flush` |
| 静默 | `amtool --alertmanager.url=<alertmanager> silence add alertname=SupabaseDiskUsageHigh resource=supabase-main --duration=2h --comment="扩容中"`；查看用 `amtool … silence query`；取消用 `amtool … silence expire <id>`。也可以在你的 Alertmanager 界面里操作 |
| 改阈值 | 在 `resources.<名字>.pull` 里写 `disk: { P1: 0.85, P0: 0.97, for: 10m }`；拨测类的阈值写在 `hub.probe_signals`，比如 `slow: { P2: 3 }`。改完执行 `keel-stack build`，然后重新生效（[§3.1](#31-从示例开始)） |
| 关掉某个信号 | `pull: { disk: false }` |
| 加项目 | 在 `projects` 下加一项（`tier`、`probes`、`heartbeats`、`aliases`、`repos`），然后重新 build、重新生效 |
| 几个项目共用一个资源 | 资源在 `resources` 里只写一次，用 `used_by: [a, b, c]` 列出使用它的项目；卡片上会显示"影响项目" |
| 加服务商（事件） | 写一个映射文件（参考 `examples/notification-hub/mappings/acme-billing.webhook.yml`），在 `hub.mappings` 里列出，然后 build。它会出现在 `/ingest/<name>`。不需要写代码 |
| 加服务商（数值） | 有 JSON API 的服务商用 `provider: json`，在资源里写 `url`、`metrics`（JSONPath）和 `alerts`；也可以在 `hub.providers_dir` 里放一个模块文件。详见 [notification-hub.md §18](notification-hub.md#18-接口一览) |
| 换成 Slack、Telegram 或 Discord | 把 webhook 地址换掉就行，渠道按 URL 自动识别，示例见下方 |
| @值班 | 把那一项写成 `{ url: "${VAR}", at: [ou_xxx] }`；ID 用对应渠道的写法：飞书 `ou_xxx`（`all` 表示 @所有人）、Slack `U123` / `S123`、Discord 用户 ID 或 `&角色ID`、Telegram `@name`。只在触发时 @，恢复卡片和 P2 汇总不 @ |
| 改汇总时间 | `hub.digest: { mode: relay, at: "08:30" }`，时区用 `hub.timezone`。如果想完全交给 Alertmanager，设 `mode: alertmanager`：不需要 relay 缓冲，但每天发送的时刻不固定 |
| 改重复提醒间隔 | `hub.repeat: { P0: 15m, P1: 2h }`（默认 P0 30m、P1 4h、P2 24h） |

换渠道的写法：

```yaml
notify:
  P1:
    - "${SLACK_WEBHOOK_P1}"            # https://hooks.slack.com/...（Slack Incoming Webhook）
    - "${DISCORD_WEBHOOK_P1}"          # https://discord.com/api/webhooks/...（频道 → 编辑 → 整合 → Webhook）
  P0:
    - "${TELEGRAM_WEBHOOK_P0}"         # https://api.telegram.org/bot<token>/sendMessage?chat_id=<群 ID>（@BotFather 建 bot，把 bot 拉进群）
    - { url: "${FEISHU_P0}", sign_secret: "${FEISHU_SIGN_SECRET_P0}" }   # 飞书开了签名校验时
    - { url: "${MY_WEBHOOK}", channel: slack }                            # 地址认不出来（比如经过代理）时，写明 channel
```

一个级别可以同时列多个 webhook，每个独立发送、独立重试。只要有一个送达，就算送达。

---

## 5. 排障：收不到卡片怎么查

按告警经过的顺序逐段查：

1. **数据进来了吗？**
   - 数值类：打开 Prometheus `http://localhost:9090/targets`，看对应的 job 是不是 UP。不是的话，`Last Error` 会写原因，比如 401 表示凭据有问题。
   - 事件类：`curl -s -H "Authorization: Bearer $ALERT_RELAY_ADMIN_TOKEN" localhost:9095/metrics | grep keel_hub_ingest_total`，看 `accepted`、`ignored`、`rejected`、`error` 各有多少次。
     - `ignored`：没有映射文件匹配上，检查 header、事件类型、发件人和标题关键词；
     - `rejected` 加 401：签名不对（Sentry、Stripe、GitHub 检查对应的 secret），或者没有签名的映射缺 `Authorization: Bearer <ALERT_RELAY_INGEST_TOKEN>`；
     - `rejected` 加 503：签名密钥变量是空的，relay 日志会写明是哪个变量。
2. **规则触发了吗？** Prometheus 的 `http://localhost:9090/alerts` 会显示 pending 或 firing。告警有 `for` 持续时间，要等这段时间过去才会触发（演示模式是 30 秒）。
3. **Alertmanager 收到了吗？** 打开 `http://localhost:9093`，看告警是否在列表里，是否被静默（Silences），或者被更高级别的同类告警抑制了。被抑制是正常的。
4. **relay 发出去了吗？** 先看日志：

   ```bash
   docker logs -f <relay 容器名>       # 或者看你的平台上 relay 的日志
   ```

   发送失败时日志里有 `delivery failed level=... channel=...: ...`。常见原因：
   - 飞书返回 `code=19021`：签名不对，或者机器时间偏差太大；
   - 飞书返回其他非 0 的 code：看日志里的 `msg`，常见是 webhook 地址错了，或者机器人被移出了群；
   - Telegram 返回 403：bot 不在群里。

   `curl -s -H "Authorization: Bearer $ALERT_RELAY_ADMIN_TOKEN" localhost:9095/metrics | grep channel_deliveries` 可以按渠道查看送达和失败的次数。
5. **P2 一直没收到？** 这是正常的，P2 每天 `digest.at` 才发送。用 `curl <relay>/digest` 查看缓冲，用 `curl -XPOST <relay>/digest/flush` 立刻发送（都要带 `ALERT_RELAY_ADMIN_TOKEN`）。
6. **整体检查：** 按 RUNNING.md 最后的检查清单逐项确认。

---

## 6. 升级与卸载

**升级：**

```bash
cd <keel-stack 仓库> && git fetch && git checkout v0.11.0 && ./install.sh
cd ~/acme-hub && keel-stack build      # 然后按 RUNNING.md 重载
# relay 镜像升级到 generated/hub/RUNNING.md 里写的版本（在你的部署方式里改镜像标签）；状态在持久卷里，不会丢
```

CHANGELOG 里会写明不兼容的改动。生成的文件不要手工修改，每次 build 都会覆盖。CI 里可以用 `keel-stack build --check` 发现没有提交的生成结果漂移。

**卸载：**

```bash
# 在你的 Prometheus / Alertmanager 里移除 hub 的规则、抓取任务、receiver 和路由，停掉 relay，然后：
rm -rf generated/hub
```

另外要在服务商那边删掉指向中枢的 webhook（Sentry 集成、Stripe endpoint），删掉 Cloudflare Email Routing 的规则和 Worker（`npx wrangler delete`）。Grafana Cloud 部署还要删除规则命名空间 `keel-stack-hub`，并清空 Alertmanager 配置。

---

## 7. stack.yml 字段参考

字段分四块：`notify`、`hub`、`resources`、`projects`。所有凭据都必须写成 `${VAR}` 引用，写字面值会被拒绝。机器可读的 schema 见 [`.keel-stack/schema.json`](../.keel-stack/schema.json)。

### `notify`

| 字段 | 说明 |
|---|---|
| `P0` / `P1` / `P2` | 必填，每级一个 webhook 列表。一项可以是：<br>• `"${VAR}"`：渠道按 URL 自动识别（飞书、Slack、Discord、Telegram，其他按通用 JSON webhook）；<br>• `{ url: "${VAR}", channel: <名字>, at: [ID…], <设置>: "${VAR}" }`：`channel` 可省略；`at` 是触发时要 @ 的人；设置项比如飞书的 `sign_secret`；<br>• `{ channel: pagerduty, routing_key: "${VAR}" }` 或 `{ channel: betterstack, url: "${VAR}" }`：外部呼叫工具。<br>P2 不逐条发送，每天汇总一次 |

### `hub`

| 字段 | 默认值 | 说明 |
|---|---|---|
| `target` | `self-hosted` | `self-hosted`（你自己的 Prometheus 和 Alertmanager）或 `grafana-cloud`。旧值 `compose` 仍然可用，但会给出警告，按 `self-hosted` 处理 |
| `endpoints` | 见 [怎么运行](notification-hub-run.md#生成了什么) | 生成的配置访问各组件用的 `host:port`，可设 `alertmanager`、`relay`、`probe`、`json_exporter` |
| `secrets_dir` | `/run/secrets` | Prometheus、json_exporter、Alertmanager 读取密钥文件的目录 |
| `public_url` | — | relay 的公网地址。使用 `grafana-cloud` 时必填；邮件 Worker 的 `HUB_URL` 也取这个值 |
| `timezone` | `UTC` | 卡片上的时间和 P2 汇总用的时区，IANA 格式，比如 `Asia/Shanghai` |
| `digest` | `{mode: relay, at: "09:00"}` | P2 汇总。`relay`：在固定时间汇总，缓冲写在磁盘上，重启不丢；`alertmanager`：用长 `group_interval`，发送时刻不固定 |
| `repeat` | `{P0: 30m, P1: 4h, P2: 24h}` | 未恢复时多久重复提醒一次 |
| `demo` | `false` | 演示模式：所有 `for` 缩短为 30 秒，抓取间隔改为 15 秒 |
| `email_ingest` | `[http]` | 邮件接入方式，可以多选：`cloudflare-worker`（会生成 Worker 代码）、`http`、`imap`、`none` |
| `imap` | — | 使用 `imap` 时必填：`host`、`user`、`password`（都写 `${VAR}`），可选 `port`、`folder`、`interval_seconds` |
| `mappings` | `[]` | 团队自己的事件映射文件，路径相对于 `stack.yml` |
| `providers_dir` | — | 团队自己的服务商模块目录；和内置模块同名时，覆盖内置的 |
| `probe_signals` | — | 覆盖拨测类阈值，比如 `{slow: {P2: 3}, cert_days: {P1: 10}}` |

### `resources.<名字>`

| 字段 | 说明 |
|---|---|
| `provider` | 服务商模块名。内置的有 `supabase`、`upstash`、`resend`、`json`、`sentry`、`stripe`、`betterstack`、`github` |
| `delivery` | `hub`（默认）或 `native`。`native` 表示服务商自己的通知已经能到群，中枢只记录"已覆盖" |
| `credentials` | 凭据，键名由模块规定，值写 `${VAR}`：<br>• supabase：`secret_key`<br>• upstash：`email`、`api_key`<br>• resend：`api_key`<br>• sentry：`client_secret`（必填）<br>• stripe：`webhook_secret`（必填）<br>• github：`webhook_secret`（必填）<br>缺少拉取需要的凭据时，拉取自动关闭 |
| `pull` | 覆盖阈值，比如 `{disk: {P1: 0.8, P0: 0.95, for: 10m}}`；写 `{disk: false}` 关闭这个信号；写 `false` 关闭全部拉取 |
| `push` | 接收哪些推送：`[email]`、`[webhook]`。默认是模块支持的全部 |
| `used_by` | 使用这个资源的项目，会显示在卡片上 |
| `demo` | 演示数据源：指标从 relay 的 `/demo/metrics/<名字>` 读取 |
| 模块要求的 ID 字段 | supabase 写 `project_ref`，upstash 写 `database_id`。邮件里出现这个 ID 时，会被识别为这个资源 |
| `url` / `metrics` / `basic` / `alerts` | 只用于 `provider: json`，自定义 JSON API 的地址、指标、认证和告警规则 |

### `projects.<名字>`

| 字段 | 说明 |
|---|---|
| `tier` | `critical`、`standard`（默认）或 `best-effort`。`critical` 的项目拨测失败报 P0，其余报 P1 |
| `probes` | 拨测的 URL 列表 |
| `heartbeats` | `[{name, max_age}]`，上报地址是 `/heartbeat/<name>` |
| `aliases` | 其他系统里的名字，比如 Sentry 项目的 slug。事件里出现这些名字时，会被识别为这个项目 |
| `repos` | GitHub 仓库，写 `owner/repo`。这些仓库的 CI 失败归到这个项目；一个仓库只能属于一个项目 |
| `runbook` | 处理手册的链接 |
