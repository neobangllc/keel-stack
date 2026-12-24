# 怎么运行告警通知中枢

从 v0.6.0 起，**keel-stack 只生成配置，不负责运行任何容器**。

`keel-stack build` 把每个组件的原生配置写到 `generated/hub/`。用什么方式把这些组件跑起来由你决定：Docker Compose、Dokploy、已有的 Prometheus/Alertmanager，或者 Kubernetes。下面四节分别给出参考写法。

先说明三件事：

- **每种方式都要用的生成文件和镜像**，见下面"生成了什么"一节；`generated/hub/RUNNING.md` 也会列出本次 build 的具体内容。
- **关于"只生成配置"：** keel-stack 不会生成 docker-compose 文件。本文的 Compose 只是参考，需要你复制过去自己维护。
- **Grafana Cloud** 的规则和 Alertmanager 配置仍然由 `keel-stack deploy --yes` 上传（这是同步配置），但 Alloy、exporter 和 relay 也要你自己运行，见 [§5](#5-grafana-cloud)。

## 生成了什么

| 文件 | 给谁用 |
|---|---|
| `prometheus/prometheus.yml`、`prometheus/rules/hub.rules.yml` | Prometheus（`self-hosted` 目标） |
| `alloy/config.alloy` | Grafana Alloy（`grafana-cloud` 目标） |
| `alertmanager/alertmanager.yml` | Alertmanager（`grafana-cloud` 目标下由 `deploy --yes` 上传） |
| `blackbox/blackbox.yml` | blackbox_exporter（有 `projects.*.probes` 时才生成） |
| `json_exporter/config.yml` | json_exporter（有 Upstash、Resend 或 `provider: json` 资源时才生成） |
| `relay/config.json` | alert-relay |
| `.env.example` | alert-relay 需要的环境变量名 |
| `RUNNING.md` | 本次 build 的镜像、挂载、地址和密钥文件清单 |
| `email-worker/` | Cloudflare Email Worker（`email_ingest` 包含 `cloudflare-worker` 时才生成） |

**固定的镜像版本。** 生成的配置就是用这些版本校验的，来源是 `keel_stack/hub/images.py`：

| 组件 | 镜像 |
|---|---|
| Prometheus | `prom/prometheus:v2.55.1` |
| Alertmanager | `prom/alertmanager:v0.27.0` |
| blackbox_exporter | `prom/blackbox-exporter:v0.25.0` |
| json_exporter | `prometheuscommunity/json-exporter:v0.7.0` |
| Grafana Alloy | `grafana/alloy:v1.5.1` |
| alert-relay | `ghcr.io/brizenchi/keel-stack-relay:0.6.0`（同时支持 amd64 和 arm64） |

**relay 镜像是私有的。** 它的可见性和 keel-stack 仓库一致。拉取之前要先登录 GitHub Container Registry：

```bash
echo "$GITHUB_TOKEN" | docker login ghcr.io -u <你的 GitHub 用户名> --password-stdin   # token 需要 read:packages 权限
```

服务器上建议用一个只有 `read:packages` 权限的 token。Dokploy 和 Kubernetes 的配置方式见对应小节。

**生成的配置里用到的地址。** 由 `hub.endpoints` 决定，默认值和下面 Compose 里的服务名一致：

| 用途 | 默认值 |
|---|---|
| `alertmanager` | `alertmanager:9093` |
| `relay` | `alert-relay:9095` |
| `probe` | `blackbox:9115` |
| `json_exporter` | `json-exporter:7979` |

服务名不一样时，在 `stack.yml` 里覆盖，然后重新 build：

```yaml
hub:
  endpoints: { alertmanager: "alertmanager.monitoring:9093", relay: "hub-relay.internal:9095" }
  secrets_dir: /run/secrets      # Prometheus / json_exporter / Alertmanager 读密钥文件的目录（默认值）
```

**密钥文件。** 生成的配置不含任何凭据。Prometheus、json_exporter 和 Alertmanager 从 `secrets_dir` 下的文件读取：

- 文件名和对应的环境变量见 `RUNNING.md`；
- 总有一个文件 `relay_token`，内容等于 `ALERT_RELAY_WEBHOOK_TOKEN`；
- alert-relay 自己直接读环境变量（`.env.example` 里列出的全部变量）。

---

## 1. Docker Compose（参考文件）

参考文件是 [`docs/run/docker-compose.yml`](run/docker-compose.yml)。复制到 `stack.yml` 旁边就能用。它满足仓库的几条底线：每个服务都设了 `restart`、`mem_limit`、日志轮转和 `healthcheck`，Prometheus 有数据保留上限。

```bash
cd <放 stack.yml 的目录>
cp <keel-stack 仓库>/docs/run/docker-compose.yml .
keel-stack build                                  # 生成 generated/hub/
cp generated/hub/.env.example .env                # 填值
docker login ghcr.io
docker compose --env-file .env up -d              # 用 Upstash、Resend 或 json 资源时加 --profile json
docker compose --env-file .env ps
```

| 服务 | 挂载 | 环境变量和密钥 |
|---|---|---|
| prometheus | `./generated/hub/prometheus` → `/etc/prometheus` | 拉取数值需要的密钥（比如 `supabase_main_secret_key`），用 Compose secret 提供 |
| alertmanager | `./generated/hub/alertmanager` → `/etc/alertmanager` | secret `relay_token`（取自 `ALERT_RELAY_WEBHOOK_TOKEN`） |
| blackbox | `./generated/hub/blackbox` → `/etc/blackbox` | 不需要 |
| json-exporter（profile `json`） | `./generated/hub/json_exporter` → `/etc/json_exporter` | `upstash_*`、`resend_*` 这类密钥 |
| alert-relay | `./generated/hub/relay/config.json` → `/etc/alert-relay/config.json`；数据卷挂在 `/var/lib/alert-relay` | `env_file: .env` |

**要用拉取密钥时**，按 `RUNNING.md` 里"Secret files"的清单，在文件末尾的 `secrets:` 下每个密钥加一条 `environment:`，再把它列到读取它的服务下面。文件里已经留了注释好的例子。

**修改配置后：**

- 重新执行 `keel-stack build`；
- Prometheus 用 `curl -X POST localhost:9090/-/reload` 重新加载；
- Alertmanager 和 relay 用 `docker compose restart alertmanager alert-relay` 重启。

## 2. Dokploy

Dokploy 可以直接用上面的 Compose 文件（Dokploy → Project → **Create Service → Compose**）：

1. **生成的配置放进仓库。** 在运维仓库里执行 `keel-stack build`，把 `generated/hub/` 和 `docker-compose.yml` 一起提交。注意 `generated/` 默认在 `.gitignore` 里，要强制加入，或者 build 时用 `--out hub-config/` 指定一个不被忽略的目录，并相应修改 Compose 里的路径。之后在 Dokploy 里，Compose 服务的来源选这个仓库。
2. **环境变量。** 在服务的 **Environment** 里填 `.env.example` 列出的变量，以及 `ALERT_RELAY_WEBHOOK_TOKEN` 和拉取用的密钥。Dokploy 会把它们写成 `.env` 交给 Compose，`env_file` 和 `secrets: environment:` 都能读到。
3. **私有镜像。** 在 Dokploy 的 **Settings → Registry** 里添加 `ghcr.io`，用户名填 GitHub 用户名，密码填一个有 `read:packages` 权限的 token。
4. **域名和 TLS。** 在 Dokploy 的 **Domains** 里给 `alert-relay` 的 9095 端口绑定域名（比如 `hub.example.com`），这个地址就是 `hub.public_url`。用 Dokploy 的 Traefik 时，可以删掉 Compose 里 relay 的 `ports:`。
5. **更新。** 改 `stack.yml`、执行 build、提交，然后在 Dokploy 里 Redeploy。

## 3. 已有的 Prometheus / Alertmanager（只合并规则和路由）

团队已经有 Prometheus 和 Alertmanager 时，不需要另起一套，只要合并四样东西，再单独运行 relay 和需要的 exporter：

1. **规则。** 把 `prometheus/rules/hub.rules.yml` 放进你的 `rule_files`，比如 `rule_files: [/etc/prometheus/rules/*.yml]`。规则里的标签都以 `severity`、`provider`、`resource`、`project` 为准，不依赖你的 job 名，但依赖下一步加入的抓取任务。
2. **抓取任务。** 把 `prometheus/prometheus.yml` 里 `scrape_configs` 中所有 `job_name` 以 `hub/` 开头的任务复制到你的配置里。其中 `relabel_configs` 写的 exporter 地址来自 `hub.endpoints`。`global`、`alerting`、`rule_files` 这几段不用复制。
3. **Alertmanager 路由。** 把 `alertmanager/alertmanager.yml` 里的东西合并进你的配置：
   - 4 个 receiver：`relay-p0`、`relay-p1`、`relay-p2`、`relay-watchdog`；
   - `inhibit_rules`；
   - `route.routes` 下的子路由（Watchdog、P0、P1、P2）。

   如果你的根路由已经有别的子路由，可以加一层父路由 `matchers: [signal=~"metric|event|meta|drill"]`，把这几条放进去，避免和已有告警混在一起。receiver 用 `credentials_file` 读 `relay_token`，你的 Alertmanager 也需要能读到这个文件。
4. **relay 接入。** relay 要能访问到你的 Alertmanager：在 `stack.yml` 里设 `hub.endpoints.alertmanager`，然后重新 build。

alert-relay 仍然用镜像 `ghcr.io/brizenchi/keel-stack-relay:0.6.0` 运行：挂载 `relay/config.json`，挂一个数据卷到 `/var/lib/alert-relay`，再给它 `.env` 里的变量。blackbox_exporter 和 json_exporter 已经在跑的话可以复用，在 `hub.endpoints` 里指向它们即可。

## 4. Kubernetes（简述）

- **ConfigMap：**
  - `hub-prometheus`：`prometheus.yml`、`hub.rules.yml`；
  - `hub-alertmanager`：`alertmanager.yml`；
  - `hub-relay`：`config.json`；
  - 需要的话再加 `hub-blackbox`、`hub-json-exporter`。

  可以用 `kubectl create configmap hub-relay --from-file=generated/hub/relay/config.json --dry-run=client -o yaml` 生成，再交给 Kustomize 或 Helm 管理。
- **Secret：**
  - `hub-secrets`：放 `relay_token` 和 `RUNNING.md` 里列出的密钥文件，挂载到 `secrets_dir`（默认 `/run/secrets`）；
  - `hub-relay-env`：放 `.env` 里的变量，relay 用 `envFrom` 读取。
- **alert-relay：** 一个 Deployment，`replicas: 1`，因为 P2 汇总缓冲和心跳保存在本地状态文件里。配一个 PVC 挂在 `/var/lib/alert-relay`，一个 Service 暴露 9095 端口，一个 Ingress 提供 `hub.public_url`。拉私有镜像要配 `imagePullSecrets`，用 `kubectl create secret docker-registry ghcr --docker-server=ghcr.io --docker-username=... --docker-password=<read:packages token>` 创建。
- **Prometheus 和 Alertmanager：**
  - 用 prometheus-operator 时，把 `hub.rules.yml` 的 `groups` 包进一个 `PrometheusRule` 资源，把路由写成 `AlertmanagerConfig`。注意 operator 会给 AlertmanagerConfig 的路由自动加上命名空间匹配条件。
  - 不用 operator 时，像 §3 那样合并即可。
- **`hub.endpoints`** 改成集群内的服务地址，比如 `alertmanager-operated.monitoring:9093`、`hub-relay.hub:9095`。

## 5. Grafana Cloud

`hub.target: grafana-cloud` 时：

- `keel-stack deploy --yes` 只做一件事：把规则组和 Alertmanager 配置上传到 Grafana Cloud（Mimir API；relay token 只在上传时写入）。
- Alloy、exporter 和 relay 要你自己运行。可以在参考 Compose 的基础上修改：
  - 删掉 `prometheus` 和 `alertmanager` 两个服务；
  - 加一个 Alloy 服务：

    ```yaml
      alloy:
        restart: unless-stopped
        logging: { driver: json-file, options: { max-size: 20m, max-file: "3" } }
        image: grafana/alloy:v1.5.1
        command: ["run", "--server.http.listen-addr=0.0.0.0:12345", "--storage.path=/var/lib/alloy/data", "/etc/alloy/config.alloy"]
        environment:
          GRAFANA_CLOUD_PROM_URL: ${GRAFANA_CLOUD_PROM_URL}
          GRAFANA_CLOUD_PROM_USER: ${GRAFANA_CLOUD_PROM_USER}
          GRAFANA_CLOUD_API_KEY: ${GRAFANA_CLOUD_API_KEY}
        volumes: ["./generated/hub/alloy:/etc/alloy:ro", "alloy-data:/var/lib/alloy/data"]
        secrets: []        # 拉取密钥，同 §1
        mem_limit: 256m
        healthcheck: { test: ["CMD", "/bin/sh", "-c", "wget -q --spider http://127.0.0.1:12345/-/ready || exit 1"], interval: 30s, timeout: 5s, retries: 3 }
    ```

  - relay 额外需要三个环境变量（写进 `.env` 即可，relay 用它们把接入的事件发给 Grafana Cloud 的 Alertmanager）：
    - `ALERTMANAGER_URL=<GRAFANA_CLOUD_AM_URL>/alertmanager`
    - `ALERTMANAGER_USERNAME=<GRAFANA_CLOUD_AM_USER>`
    - `ALERTMANAGER_PASSWORD=<GRAFANA_CLOUD_API_KEY>`
- relay 必须能从公网访问，地址填在 `hub.public_url`，因为 Grafana Cloud 的 Alertmanager 要调用它。
