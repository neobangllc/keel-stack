# 对接已部署的组件

keel-stack 只负责**格式校验和生成配置**。它不提供、不生成、也不运行任何部署文件（Docker Compose、Kubernetes 清单等），也不连接任何组件或服务商（v0.8.0 起）。这份文档说明：已经跑起来的 Prometheus、Alertmanager、exporter 和 alert-relay，怎样用 keel-stack 生成的配置接起来，怎样让配置生效，以及怎样检查它们是否接好。

## 0. 前提

你已经用任意方式部署好下面这些组件：Docker、Dokploy、Kubernetes、systemd、云服务都可以。

| 组件 | 需要吗 | 参考镜像和版本（生成的配置用这些版本校验过，见 `keel_stack/hub/images.py`） |
|---|---|---|
| Prometheus（或兼容的 VictoriaMetrics / vmalert、Grafana Mimir） | `self-hosted` 目标必需 | [`prom/prometheus:v2.55.1`](https://hub.docker.com/r/prom/prometheus) |
| Alertmanager | `self-hosted` 目标必需 | [`prom/alertmanager:v0.27.0`](https://hub.docker.com/r/prom/alertmanager) |
| blackbox_exporter | 有 `projects.*.probes`，或者 http、tcp、dns、tls 拨测时需要 | [`prom/blackbox-exporter:v0.30.0`](https://hub.docker.com/r/prom/blackbox-exporter) |
| json_exporter | 有 Upstash、Resend 或 `provider: json` 资源时需要 | [`prometheuscommunity/json-exporter:v0.7.0`](https://hub.docker.com/r/prometheuscommunity/json-exporter) |
| Grafana Alloy | 只有 `grafana-cloud` 目标需要 | [`grafana/alloy:v1.5.1`](https://hub.docker.com/r/grafana/alloy) |
| keel-prober | 有 `script` 拨测或插件拨测时需要（[拨测](probes.md#部署-keel-prober)） | `ghcr.io/neobangllc/keel-stack-prober:0.11.0`（公开镜像） |
| alert-relay | 必需 | `ghcr.io/neobangllc/keel-stack-relay:0.11.0`（amd64 和 arm64；公开镜像，不用登录） |

`grafana-cloud` 目标下，Prometheus 和 Alertmanager 由 Grafana Cloud 托管（见 [§6](#6-grafana-cloud)）。

## 1. 在 stack.yml 里写清组件地址

生成的配置里，组件之间互相访问要用地址，这些地址来自 `hub.endpoints`：

```yaml
hub:
  endpoints:                     # 组件之间互相访问的地址（写进生成的配置里）
    alertmanager: alertmanager:9093
    relay: alert-relay:9095
    probe: blackbox:9115
    json_exporter: json-exporter:7979
  secrets_dir: /run/secrets      # Prometheus、json_exporter、Alertmanager 读取密钥文件的目录
```

`endpoints` 的默认值是 `alertmanager:9093`、`alert-relay:9095`、`blackbox:9115`、`json-exporter:7979`。改完执行 `keel-stack build`。

## 2. 每个组件要用哪些生成文件

`keel-stack build` 会把文件写到 `generated/hub/`。每次 build 都会生成一份 `RUNNING.md`，列出这一次的具体镜像、挂载、地址和密钥文件。

| 组件 | 挂载或合并 | 需要的环境变量和密钥 |
|---|---|---|
| Prometheus | 二选一：<br>• 用 `prometheus/prometheus.yml` 作为主配置，把整个 `prometheus/` 目录挂到 `/etc/prometheus`；<br>• 合并进已有配置：`rule_files` 加上 `rules/hub.rules.yml`，再把 `scrape_configs` 里所有 `job_name` 以 `hub/` 开头的任务复制过去 | `secrets_dir/relay_admin_token`（内容等于 `ALERT_RELAY_ADMIN_TOKEN`，用来抓取 relay 的 `/metrics`），以及拉取数值的密钥文件，文件名见 `RUNNING.md`（例如 `supabase_main_secret_key`）。需要 keel-stack 帮你 reload 的话，启动参数要加 `--web.enable-lifecycle` |
| Alertmanager | 二选一：<br>• 直接用 `alertmanager/alertmanager.yml`；<br>• 合并进已有配置：加上 4 个 receiver（`relay-p0/p1/p2/watchdog`）、`inhibit_rules`，以及 `route.routes` 下的子路由（可以放在一层 `matchers: [signal=~"metric\|event\|meta\|drill"]` 的父路由下面） | `secrets_dir/relay_ingest_token`，内容等于 `ALERT_RELAY_INGEST_TOKEN` |
| blackbox_exporter | `blackbox/blackbox.yml` → `/etc/blackbox/blackbox.yml` | 拨测请求头用到的密钥文件（`probe_*`，见 `RUNNING.md`） |
| keel-prober | `prober/config.json` → `/etc/keel-prober/config.json`；`stack.yml` 所在目录 → `/etc/keel-prober/stack`（只读） | `KEEL_PROBER_TOKEN`（必填）和拨测里写到的变量；Prometheus 从 `secrets_dir/prober_token` 读取同一个 token |
| json_exporter | `json_exporter/config.yml` → `/etc/json_exporter/config.yml` | `upstash_*`、`resend_*` 这类密钥文件 |
| alert-relay | `relay/config.json` → `/etc/alert-relay/config.json`；再挂一个持久卷到 `/var/lib/alert-relay`（P2 汇总缓冲和心跳状态存在这里） | `.env.example` 里列出的全部变量。`ALERT_RELAY_INGEST_TOKEN` 和 `ALERT_RELAY_ADMIN_TOKEN` 必须设置且不同，否则拒绝启动；映射文件声明了签名的密钥（比如 `GITHUB_WEBHOOK_SECRET`）为空时，对应事件全部拒收。对外暴露 9095 端口，最好经过 HTTPS 反向代理，这个地址就是 `hub.public_url` |

**兼容范围：**
- 规则是标准的 Prometheus 规则格式，VictoriaMetrics 的 vmalert 和 Grafana Mimir 都能直接使用；
- Alertmanager 需要 v0.25 以上，因为配置里用了 `matchers` 语法；
- Grafana-managed alerting 不兼容，它的规则格式不同。

## 3. 让配置生效（重载）

改了 `stack.yml` 之后，先执行 `keel-stack build`。如果组件挂载的就是 `generated/hub/` 里的文件，再执行重载：

| 组件 | 重载方式 |
|---|---|
| Prometheus | `POST /-/reload`，需要启动参数 `--web.enable-lifecycle`；也可以给进程发 SIGHUP |
| Alertmanager | `POST /-/reload`，或者发 SIGHUP |
| alert-relay | `POST /-/reload`（需要 `ALERT_RELAY_ADMIN_TOKEN`）会重新读取 `config.json`，整体替换，已有的状态保留，汇总和 IMAP 后台任务按新配置重启；直接重启容器也可以 |
| blackbox / json_exporter | 重启容器（配置很少变化） |

重载由人来做（keel-stack 不连接组件）。`generated/hub/RUNNING.md` 的 "Apply a new build" 一节给出了现成的 curl 命令：

```bash
curl -XPOST <prometheus>/-/reload
curl -XPOST <alertmanager>/-/reload
curl -XPOST -H "Authorization: Bearer $ALERT_RELAY_ADMIN_TOKEN" <relay>/-/reload
```

注意：重载只会让组件重新读取它已经能看到的文件。生成的文件怎么送到组件那里，取决于你的部署方式：同机挂载、CI 同步、ConfigMap 等都可以。

## 4. 检查有没有接好（人工）

`generated/hub/RUNNING.md` 的最后几节就是检查清单：

| 检查 | 怎么做 |
|---|---|
| 规则已加载 | Prometheus `/rules` 页面，或 `curl <prometheus>/api/v1/rules`，应该能看到 `hub-*` 规则组 |
| 抓取正常 | Prometheus `/targets`，所有 `hub/*` 任务都是 UP |
| Alertmanager 路由已合并 | Alertmanager UI 的 Status 页，或 `curl <alertmanager>/api/v2/status`，应该有 `relay-p0/p1/p2/watchdog` 这几个 receiver 和按级别的子路由 |
| relay 用的是这次 build 的配置 | `curl <relay>/healthz` 返回的 `config_sha256`，等于 `sha256sum generated/hub/relay/config.json` 的结果 |
| 每一级都能送达 | 按 RUNNING.md 的 "Test alerts" 一节，每个级别 `curl POST <alertmanager>/api/v2/alerts` 一条，看群里收到卡片；P2 再 `curl POST <relay>/digest/flush` |
| 静默 | `amtool --alertmanager.url=<alertmanager> silence add …`，或者用 Alertmanager UI |
| 服务商那边接好了 | RUNNING.md 的 "Wiring checklist"：每个资源和项目在服务商那边要做的事 |

## 5. 不同环境的对接要点

**Dokploy**
- Prometheus、Alertmanager、exporter 和 relay 可以作为 Dokploy 里的应用或 Compose 服务运行。具体怎么部署由你决定，keel-stack 不提供部署文件。
- 生成的文件要放到这些服务能读到的地方：可以把 `generated/hub/` 提交到运维仓库，作为挂载来源；也可以用 Dokploy 的 File Mounts。
- `.env.example` 里的变量写进 relay 服务的 Environment。拉取需要的密钥写成文件，挂到 `secrets_dir`。
- 在 **Domains** 里给 relay 的 9095 端口绑定域名，这个地址就是 `hub.public_url`。
- `hub.endpoints` 改成 Dokploy 网络里的服务名。

**已有的 Prometheus / Alertmanager**
- 按 [§2](#2-每个组件要用哪些生成文件) 的"合并"方式处理：规则文件加进 `rule_files`，复制 `hub/*` 抓取任务，合并 Alertmanager 的 receiver、子路由和抑制规则。
- 把 `hub.endpoints.alertmanager` 指向你的 Alertmanager，然后重新 build。relay 接收到的事件会发到这个地址。
- 用 [§4](#4-检查有没有接好人工) 的清单确认合并完整。

**Kubernetes**
- 生成的文件做成 ConfigMap，比如 `kubectl create configmap hub-relay --from-file=generated/hub/relay/config.json --dry-run=client -o yaml`；密钥文件和 `.env` 做成 Secret。
- alert-relay 用 `replicas: 1`，配一个 PVC 挂在 `/var/lib/alert-relay`，再用 Service 和 Ingress 暴露出来。镜像是公开的，不需要 `imagePullSecrets`。relay 的状态存在本地文件里，只能跑一个副本。
- 用 prometheus-operator 时，把 `hub.rules.yml` 的 `groups` 包进一个 `PrometheusRule` 资源，把路由写成 `AlertmanagerConfig`。注意 operator 会自动给 AlertmanagerConfig 的路由加上命名空间匹配条件。
- ConfigMap 更新后，等 kubelet 把新文件同步到 Pod 里，再按 §3 用 curl 重载，或者用你自己的重载机制。
- `hub.endpoints` 写集群内的 DNS 名称，比如 `alertmanager-operated.monitoring:9093`。

## 6. Grafana Cloud

使用 `hub.target: grafana-cloud` 时：
- Prometheus 和 Alertmanager 由 Grafana Cloud 托管。规则和 Alertmanager 配置由你用 `mimirtool`（或 `cortextool`）上传，命令见 RUNNING.md 的 "Upload to Grafana Cloud" 一节。`alertmanager.yml` 里 relay token 的位置是占位符 `__ALERT_RELAY_INGEST_TOKEN__`：在临时副本里替换成 `ALERT_RELAY_INGEST_TOKEN` 的值再上传，不要改 `generated/` 里的文件。
- 你需要自己运行三样东西：
  - Grafana Alloy：挂载 `alloy/config.alloy`，并设置环境变量 `GRAFANA_CLOUD_PROM_URL`、`GRAFANA_CLOUD_PROM_USER`、`GRAFANA_CLOUD_API_KEY`；
  - 需要的 exporter；
  - alert-relay：除了 `.env` 里的变量，还要设置 `ALERTMANAGER_URL=<GRAFANA_CLOUD_AM_URL>/alertmanager`、`ALERTMANAGER_USERNAME`、`ALERTMANAGER_PASSWORD`，这样它才能把接收到的事件发给 Grafana Cloud 的 Alertmanager。
- relay 必须能从公网访问，地址写在 `hub.public_url`。
- 检查方式同 §4，在 Grafana Cloud 的界面里查看规则和 Alertmanager 配置。
