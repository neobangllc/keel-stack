# 对接已部署的组件

keel-stack 只负责**接入你已经部署好的服务**，不提供、不生成也不运行任何部署文件（Docker Compose、Kubernetes 清单等）。这份文档说明：已经跑起来的 Prometheus、Alertmanager、exporter 和 alert-relay，怎样用 keel-stack 生成的配置接起来，怎样让配置生效，以及怎样检查它们是否接好。

## 0. 前提

你已经用任意方式部署好下面这些组件：Docker、Dokploy、Kubernetes、systemd、云服务都可以。

| 组件 | 需要吗 | 参考镜像和版本（生成的配置用这些版本校验过，见 `keel_stack/hub/images.py`） |
|---|---|---|
| Prometheus（或兼容的 VictoriaMetrics / vmalert、Grafana Mimir） | `self-hosted` 目标必需 | [`prom/prometheus:v2.55.1`](https://hub.docker.com/r/prom/prometheus) |
| Alertmanager | `self-hosted` 目标必需 | [`prom/alertmanager:v0.27.0`](https://hub.docker.com/r/prom/alertmanager) |
| blackbox_exporter | 有 `projects.*.probes` 时需要 | [`prom/blackbox-exporter:v0.25.0`](https://hub.docker.com/r/prom/blackbox-exporter) |
| json_exporter | 有 Upstash、Resend 或 `provider: json` 资源时需要 | [`prometheuscommunity/json-exporter:v0.7.0`](https://hub.docker.com/r/prometheuscommunity/json-exporter) |
| Grafana Alloy | 只有 `grafana-cloud` 目标需要 | [`grafana/alloy:v1.5.1`](https://hub.docker.com/r/grafana/alloy) |
| alert-relay | 必需 | `ghcr.io/brizenchi/keel-stack-relay:0.7.0`（amd64 和 arm64；私有镜像，先用有 `read:packages` 权限的 token 执行 `docker login ghcr.io`） |

`grafana-cloud` 目标下，Prometheus 和 Alertmanager 由 Grafana Cloud 托管（见 [§6](#6-grafana-cloud)）。

## 1. 在 stack.yml 里写清组件地址

生成的配置里，组件之间互相访问要用地址，这些地址来自 `hub.endpoints`；keel-stack 自己在执行 doctor、verify、silence 和 reload 时，要用 `hub.admin` 里的地址：

```yaml
hub:
  endpoints:                     # 组件之间互相访问的地址（写进生成的配置里）
    alertmanager: alertmanager:9093
    relay: alert-relay:9095
    probe: blackbox:9115
    json_exporter: json-exporter:7979
  secrets_dir: /run/secrets      # Prometheus、json_exporter、Alertmanager 读取密钥文件的目录
  admin:                         # keel-stack 访问这些组件用的地址（从运行 keel-stack 的机器出发）
    prometheus_url: http://127.0.0.1:9090
    alertmanager_url: http://127.0.0.1:9093
    relay_url: http://127.0.0.1:9095
    reload: false                # true = 每次 build 后自动调用 /-/reload（等同于 build --reload）
```

`endpoints` 的默认值是 `alertmanager:9093`、`alert-relay:9095`、`blackbox:9115`、`json-exporter:7979`。改完执行 `keel-stack build`。

## 2. 每个组件要用哪些生成文件

`keel-stack build` 会把文件写到 `generated/hub/`。每次 build 都会生成一份 `RUNNING.md`，列出这一次的具体镜像、挂载、地址和密钥文件。

| 组件 | 挂载或合并 | 需要的环境变量和密钥 |
|---|---|---|
| Prometheus | 二选一：<br>• 用 `prometheus/prometheus.yml` 作为主配置，把整个 `prometheus/` 目录挂到 `/etc/prometheus`；<br>• 合并进已有配置：`rule_files` 加上 `rules/hub.rules.yml`，再把 `scrape_configs` 里所有 `job_name` 以 `hub/` 开头的任务复制过去 | 拉取数值的密钥文件，放在 `secrets_dir` 下，文件名见 `RUNNING.md`（例如 `supabase_main_secret_key`）。需要 keel-stack 帮你 reload 的话，启动参数要加 `--web.enable-lifecycle` |
| Alertmanager | 二选一：<br>• 直接用 `alertmanager/alertmanager.yml`；<br>• 合并进已有配置：加上 4 个 receiver（`relay-p0/p1/p2/watchdog`）、`inhibit_rules`，以及 `route.routes` 下的子路由（可以放在一层 `matchers: [signal=~"metric\|event\|meta\|drill"]` 的父路由下面） | `secrets_dir/relay_token`，内容等于 `ALERT_RELAY_WEBHOOK_TOKEN` |
| blackbox_exporter | `blackbox/blackbox.yml` → `/etc/blackbox/blackbox.yml` | 不需要 |
| json_exporter | `json_exporter/config.yml` → `/etc/json_exporter/config.yml` | `upstash_*`、`resend_*` 这类密钥文件 |
| alert-relay | `relay/config.json` → `/etc/alert-relay/config.json`；再挂一个持久卷到 `/var/lib/alert-relay`（P2 汇总缓冲和心跳状态存在这里） | `.env.example` 里列出的全部变量；对外暴露 9095 端口，最好经过 HTTPS 反向代理，这个地址就是 `hub.public_url` |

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
| alert-relay | `POST /-/reload`（需要 relay token）会重新读取 `config.json`，已有的状态保留；直接重启容器也可以 |
| blackbox / json_exporter | 重启容器（配置很少变化） |

需要 keel-stack 代你重载时，必须显式开启：执行 `keel-stack build --reload`，或者设置 `hub.admin.reload: true`。它会依次对 `hub.admin` 里的三个地址调用 `/-/reload`，并打印每一个的结果。默认不调用。

注意：重载只会让组件重新读取它已经能看到的文件。生成的文件怎么送到组件那里，取决于你的部署方式：同机挂载、CI 同步、ConfigMap 等都可以。

## 4. 检查有没有接好：`keel-stack doctor`

`doctor` 用 `hub.admin` 里的地址访问运行中的组件，检查以下几项：

- **可达**：Prometheus `/api/v1/targets`、Alertmanager `/-/ready`、relay `/healthz`。
- **规则已加载**：Prometheus `/api/v1/rules` 里有全部 hub 规则，并且表达式和 `generated/hub` 里的一致。比较前会把双方的表达式规范化，忽略空白和标签匹配器的顺序。
- **抓取任务存在**：Prometheus `/api/v1/status/config` 里有全部 `hub/*` 抓取任务。
- **Alertmanager 路由已合并**：`/api/v2/status` 返回的配置里，hub 的 receiver、子路由和抑制规则都在。比较时会规范化 Alertmanager 自己的写法，比如 `24h` 写成 `1d`、matcher 被重新排序。
- **relay 配置是最新的**：relay `/healthz` 返回的 `config_sha256`，要等于 `generated/hub/relay/config.json` 的 sha256。
- **出口**：每一级告警的渠道都配好了，相应的环境变量也都已设置。

```bash
keel-stack doctor                     # 输出可读的报告
keel-stack doctor --fail-on missing   # 有问题就退出 1，适合放在 CI 或部署之后
keel-stack verify --yes               # 每一级发一条演练告警，确认真的送到了
```

## 5. 不同环境的对接要点

**Dokploy**
- Prometheus、Alertmanager、exporter 和 relay 可以作为 Dokploy 里的应用或 Compose 服务运行。具体怎么部署由你决定，keel-stack 不提供部署文件。
- 生成的文件要放到这些服务能读到的地方：可以把 `generated/hub/` 提交到运维仓库，作为挂载来源；也可以用 Dokploy 的 File Mounts。
- `.env.example` 里的变量写进 relay 服务的 Environment。拉取需要的密钥写成文件，挂到 `secrets_dir`。
- 私有镜像：在 **Settings → Registry** 里添加 `ghcr.io`，用 GitHub 用户名和一个有 `read:packages` 权限的 token。
- 在 **Domains** 里给 relay 的 9095 端口绑定域名，这个地址就是 `hub.public_url`。
- `hub.endpoints` 改成 Dokploy 网络里的服务名。

**已有的 Prometheus / Alertmanager**
- 按 [§2](#2-每个组件要用哪些生成文件) 的"合并"方式处理：规则文件加进 `rule_files`，复制 `hub/*` 抓取任务，合并 Alertmanager 的 receiver、子路由和抑制规则。
- 把 `hub.endpoints.alertmanager` 指向你的 Alertmanager，然后重新 build。relay 接收到的事件会发到这个地址。
- 用 `keel-stack doctor` 确认合并完整。这些检查本身就是按"合并进已有配置"的情况设计的。

**Kubernetes**
- 生成的文件做成 ConfigMap，比如 `kubectl create configmap hub-relay --from-file=generated/hub/relay/config.json --dry-run=client -o yaml`；密钥文件和 `.env` 做成 Secret。
- alert-relay 用 `replicas: 1`，配一个 PVC 挂在 `/var/lib/alert-relay`，再用 Service 和 Ingress 暴露出来。拉私有镜像要配 `imagePullSecrets`，指向 `ghcr.io`。
- 用 prometheus-operator 时，把 `hub.rules.yml` 的 `groups` 包进一个 `PrometheusRule` 资源，把路由写成 `AlertmanagerConfig`。注意 operator 会自动给 AlertmanagerConfig 的路由加上命名空间匹配条件。
- ConfigMap 更新后，等 kubelet 把新文件同步到 Pod 里，再执行 `keel-stack build --reload`，或者用你自己的重载机制。
- `hub.endpoints` 写集群内的 DNS 名称，比如 `alertmanager-operated.monitoring:9093`。

## 6. Grafana Cloud

使用 `hub.target: grafana-cloud` 时：
- Prometheus 和 Alertmanager 由 Grafana Cloud 托管。规则和 Alertmanager 配置用 `keel-stack deploy --yes` 上传（Mimir API；relay token 只在上传时写入）。这一步只同步配置，不启动任何东西。
- 你需要自己运行三样东西：
  - Grafana Alloy：挂载 `alloy/config.alloy`，并设置环境变量 `GRAFANA_CLOUD_PROM_URL`、`GRAFANA_CLOUD_PROM_USER`、`GRAFANA_CLOUD_API_KEY`；
  - 需要的 exporter；
  - alert-relay：除了 `.env` 里的变量，还要设置 `ALERTMANAGER_URL=<GRAFANA_CLOUD_AM_URL>/alertmanager`、`ALERTMANAGER_USERNAME`、`ALERTMANAGER_PASSWORD`，这样它才能把接收到的事件发给 Grafana Cloud 的 Alertmanager。
- relay 必须能从公网访问，地址写在 `hub.public_url`。
- `doctor` 会检查 Grafana Cloud 的 Alertmanager 路由，但这个目标下没有 Prometheus targets 和 rules 接口可查，所以不检查规则；`build --reload` 也不适用。
