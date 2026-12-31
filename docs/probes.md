# 拨测（可配置、可脚本化）

keel-stack 做两件事：检测和通知。检测覆盖服务健康、各类组件健康和 LLM 健康。拨测在 `stack.yml` 的顶层 `probes:` 里配置，每一项都可以单独设置频率、判定条件和级别。keel-stack 仍然只生成配置：执行拨测的组件由你部署（和 blackbox_exporter 一样）。

| 类型 | 检查什么 | 谁来执行 |
|---|---|---|
| `http` | 任意方法、请求头、请求体；断言状态码、响应体包含或匹配、延迟；可选证书剩余天数 | blackbox_exporter（按配置为每个拨测生成一个 module） |
| `tcp` | 端口能否连上 | blackbox_exporter |
| `dns` | 域名能否解析，可断言解析结果 | blackbox_exporter |
| `tls` | TLS 握手和证书剩余天数 | blackbox_exporter |
| `script` | 任意脚本：退出码 + 可选的一行 JSON | keel-prober（`ghcr.io/neobangllc/keel-stack-prober`） |
| `use: <插件>` | 插件：内置 `llm-anthropic`、`llm-openai-compatible`；也可以放自己的插件 | keel-prober |

检测结果都会变成 Prometheus 指标。生成的规则按每个拨测的 `level` 和 `for` 判定，告警走已有的 Alertmanager → alert-relay → `notify` webhook。执行组件自身挂了也会报（`ProbeRunnerDown`）；某个脚本卡住、或者 keel-prober 没加载新配置，也会报（`ProbeStale`）。

`projects.<名字>.probes: [URL]` 这个简写仍然可用：对每个 URL 做 2xx 检查，并按项目 `tier` 定级。

## 写法

```yaml
probes:
  api-health:                       # 名字：a-z、0-9、- 和 _
    type: http
    url: https://api.example.com/healthz
    every: 1m                       # 多久检查一次（默认 1m，最少 10s）
    for: 3m                         # 持续失败多久才报（默认等于 every，即连续两次失败）
    level: P0                       # P0 / P1 / P2（默认 P1）
    project: nichepop               # 可选，必须是 projects 里已声明的项目；卡片上显示这个项目
  api-login:
    type: http
    method: POST
    url: https://api.example.com/v1/auth/check
    headers: { Authorization: "Bearer ${PROBE_TOKEN}", Content-Type: application/json }
    body: '{"ping":true}'
    expect: { status: [200], body_contains: '"ok":true', max_latency: 2s }
    level: P1
  db-port:  { type: tcp, target: "db.internal:5432", level: P0 }
  dns:      { type: dns, target: api.example.com, level: P1 }
  cert:     { type: tls, target: "api.example.com:443", expire_days: { P1: 14, P0: 3 } }
  claude:
    use: llm-anthropic
    with: { model: claude-haiku-5-5, api_key: "${ANTHROPIC_API_KEY}" }
    every: 5m
    expect: { max_latency: 15s }
    level: P1
  queue-depth:
    type: script
    run: ./checks/queue-depth.sh    # 相对于 stack.yml 所在目录，不能指到目录外面
    env: { QUEUE_TOKEN: "${QUEUE_TOKEN}" }
    every: 5m
    timeout: 30s
    level: P1
```

### 通用字段

| 字段 | 默认 | 说明 |
|---|---|---|
| `type` / `use` | — | 二选一：`http`、`tcp`、`dns`、`tls`、`script`，或者一个插件名 |
| `every` | `1m`（插件可以自带默认值，LLM 插件是 `5m`） | 检查间隔，最少 10s |
| `timeout` | blackbox 类 10s，脚本和插件 30s（都不超过 `every`） | 单次检查的超时，必须小于 `every`。脚本超时会杀掉整个进程组 |
| `for` | 等于 `every` | 持续失败多久才告警。演示模式（`hub.demo`）下最多 30s |
| `level` | `P1` | 告警级别，决定发到 `notify` 的哪一级 |
| `project` | — | 关联的项目，卡片上显示这个项目，按项目分组 |
| `summary` | `<名字>: <类型> <目标> failed` | 卡片标题行 |
| `runbook_url` | — | 处理手册，卡片上显示为按钮（只接受 https） |
| `labels` | — | 额外的告警标签（不能用 `severity`、`alertname`、`probe`、`project`、`signal`） |

### 各类型的字段

| 类型 | 字段 |
|---|---|
| `http` | `url`（必填，http 或 https）；`method`（默认 GET）；`headers`；`body`（原样发送，不能含 `${VAR}`）；`insecure: true` 跳过证书校验；`expire_days`（https 时可选，比如 `{P1: 14, P0: 3}`）<br>`expect`：`status`（列表，默认任意 2xx）、`body_contains`、`body_not_contains`、`body_regex`、`max_latency`、`follow_redirects`（默认 true） |
| `tcp` | `target: host:port`；`expect.max_latency` |
| `tls` | `target: host:port`；`server_name`（默认取 target 的主机名）；`expire_days`（默认 `{P1: 14, P0: 3}`）；`expect.max_latency` |
| `dns` | `target`：要解析的域名；`server`：用哪个 DNS 服务器（默认 `1.1.1.1:53`）；`record`（默认 A）；`expect.answer`（解析结果要匹配的正则，默认要求结果非空）、`expect.rcode`（默认 NOERROR）、`expect.max_latency` |
| `script` | `run`（必填，脚本路径）；`args`（普通字符串列表）；`env`（`名字: 值`，值写 `${VAR}` 时从 keel-prober 的环境变量里取）；`expect.max_latency` |
| `use: <插件>` | `with`：插件参数；`expect.max_latency` |

### 凭据

凭据只能写 `${VAR}`，值放在 `.env` 里。生成的文件里不会出现任何凭据值。

- **http 请求头：** 写 `Authorization: "<方案> ${VAR}"`（比如 `Bearer ${TOKEN}`），或者整个值就是 `${VAR}`（比如 `X-Api-Key: "${KEY}"`）。blackbox 从 `secrets_dir` 下的密钥文件读取，文件名见 `RUNNING.md`，要挂进 blackbox 容器。
- **脚本 `env`、插件参数：** 由 keel-prober 从自己的环境变量里读取。脚本只看得到配置里写明的变量（另外还有 `PATH`、`HOME`、`LANG`、`KEEL_PROBE_NAME`、`KEEL_PROBE_TIMEOUT_SECONDS`），看不到 keel-prober 的 token。
- **插件里标了 `secret: true` 的参数**（比如 `api_key`）只能写 `${VAR}`，写字面值会被 `validate` 拒绝。

## 脚本约定

- 退出码 0 表示正常，非 0 表示失败。
- 可选：最后一行 stdout 输出一行 JSON：

  ```json
  {"ok": false, "message": "queue depth 5000 > 1000", "latency_ms": 120, "metrics": {"queue_depth": 5000}}
  ```

  - `ok: false` 时，即使退出码是 0 也算失败；
  - `message` 显示在告警卡片上（最多 200 字），失败时没有 message 就用 stderr 的最后一行；
  - `latency_ms` 会替代实测耗时，参与 `expect.max_latency` 判定；
  - `metrics` 导出为 `keel_probe_metric{probe, name}`。
- 脚本要有 shebang（`#!/bin/sh`）和可执行权限。keel-prober 镜像里有 `sh`、`bash`、`curl`、`jq`、`python3`。
- 示例：[`examples/notification-hub/checks/queue-depth.sh`](../examples/notification-hub/checks/queue-depth.sh)。

## 插件

一个插件就是一个目录，里面有 `plugin.yml`，以及插件要运行的脚本：

```yaml
# plugins/redis-ping/plugin.yml
name: redis-ping
description: Redis 能否 PING 通
command: [sh, check.sh]              # 插件目录里的文件会换成容器里的路径
defaults: { every: 1m, timeout: 10s, level: P1 }
params:
  url: { required: true, secret: true, help: "redis://..." }
  key: { default: health }
```

- 参数以环境变量 `KEEL_PARAM_<大写名字>` 传给脚本，比如 `KEEL_PARAM_URL`。设置了 `expect.max_latency` 时，还会传 `KEEL_PARAM_MAX_LATENCY_SECONDS`。
- 输出约定和脚本一样。
- 内置插件在 [`keel_stack/hub/plugins/`](../keel_stack/hub/plugins/)，已经打进 keel-prober 镜像。团队自己的插件放在 `stack.yml` 旁边的 `plugins/`（可以用 `hub.plugins_dir` 改目录）。同名时，团队的插件覆盖内置的。加插件不用改 keel-stack 的代码。

### 内置：LLM 健康

| 插件 | 请求 | 参数 |
|---|---|---|
| `llm-anthropic` | `POST {base_url}/v1/messages`，`max_tokens` 默认 16 | `model`（必填）、`api_key`（必填，secret）、`base_url`（默认 `https://api.anthropic.com`）、`prompt`、`max_tokens` |
| `llm-openai-compatible` | `POST {base_url}/chat/completions`，适用于 OpenAI、DeepSeek、Moonshot、vLLM、Ollama、LiteLLM 等 | `model`（必填）、`api_key`（secret，可省略）、`base_url`（默认 `https://api.openai.com/v1`）、`prompt`、`max_tokens` |

以下情况算失败，卡片上会写明原因：状态码不是 200、返回内容为空、网络错误或超时、超过 `expect.max_latency`。出错信息里不会出现 key。插件不跟随重定向。

## 生成了什么

`keel-stack build` 会生成：
- `blackbox/blackbox.yml`：每个 http、tcp、dns、tls 拨测一个 module `probe_<名字>`；
- `prometheus/prometheus.yml`：每个 blackbox 拨测一个抓取任务 `probe/<名字>`，间隔等于 `every`；keel-prober 一个任务 `hub/prober`，用 `secrets_dir/prober_token` 认证；
- `prometheus/rules/hub.rules.yml`：每个拨测一组规则，见下表；
- `prober/config.json`：keel-prober 要运行的脚本和插件。

| 告警 | 条件 | 级别 |
|---|---|---|
| `ProbeFailed` | 检查失败持续 `for` | 拨测的 `level` |
| `ProbeSlow` | 耗时超过 `expect.max_latency` 持续 `for` | 拨测的 `level`；`ProbeFailed` 期间被抑制 |
| `CertificateExpiring` | 证书剩余天数低于 `expire_days` 里的阈值 | 按 `expire_days` 分档 |
| `ProbeStale` | keel-prober 超过 3 个 `every` 加 `timeout` 没有交出结果，或者从来没交过 | P1 |
| `ProbeRunnerDown` | Prometheus 抓不到 blackbox 或 keel-prober，持续 5 分钟 | P1 |

## 部署 keel-prober

只有用到 `script` 或插件时才需要部署。`generated/hub/RUNNING.md` 会写出本次 build 的具体内容。

| 项目 | 值 |
|---|---|
| 镜像 | `ghcr.io/neobangllc/keel-stack-prober:<版本>`（公开，amd64 和 arm64） |
| 挂载 | `generated/hub/prober/config.json` → `/etc/keel-prober/config.json`；`stack.yml` 所在目录 → `/etc/keel-prober/stack`（只读，脚本和 `plugins/` 从这里读） |
| 环境变量 | `KEEL_PROBER_TOKEN`（必填，否则拒绝启动），以及拨测里写到的变量 |
| 端口 | 9116：`GET /metrics`（要带 token）、`GET /healthz`（公开）、`POST /-/reload`（要带 token，重新读取配置） |
| Prometheus | 抓取任务 `hub/prober` 从 `secrets_dir/prober_token` 读取同一个 token；地址用 `hub.endpoints.prober`（默认 `keel-prober:9116`） |

keel-prober 按每个拨测自己的 `every` 执行，同时最多运行 8 个，结果缓存起来供 `/metrics` 读取；Prometheus 抓取不会触发任何检查。它只运行配置文件里写的命令，没有任何接口能让外部触发执行。

blackbox 类拨测要求 blackbox_exporter v0.30 及以上（`http_headers` 从文件读取）。keel-stack 钉的版本就是 v0.30.0。
