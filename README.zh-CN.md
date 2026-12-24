# keel-stack

**团队告警配置的格式校验与生成。**
- 一份 `stack.yml`：定分级规则（P0/P1/P2）和通知方式。
- 一份 `.env`：放各组件和服务的连接 key。
- keel-stack 负责校验格式、生成各组件的原生配置。
- 其余全部由人操作：运行 Prometheus、Alertmanager、exporter 和 alert-relay，在服务商那边接线，重载，测试告警，静默。

CLI 不连接任何外部服务。

[English](README.md) | [简体中文](README.zh-CN.md)

## 三个命令

```bash
keel-stack init [--example minimal|team]   # 生成带注释的 stack.yml 骨架和 .env.example；已存在的文件不覆盖（除非 --force）
keel-stack validate [--json] [--strict]    # 离线检查：schema、provider 是否已注册、used_by、routes/渠道、P0/P1/P2 阈值、
                                           # 映射文件、凭据只能写 ${VAR}、.env.example 是否列全所有变量
keel-stack build [--check]                 # 先 validate，再把原生配置写到 generated/hub/，并生成 RUNNING.md
```

`generated/hub/` 是给你已部署的组件用的配置：
- Prometheus（或 VictoriaMetrics / Mimir）的抓取任务和规则；
- Alertmanager 的路由和抑制规则；
- blackbox / json_exporter；
- alert-relay；
- Grafana Cloud 目标下的 Alloy。

`RUNNING.md` 写清人工操作：
- 挂载哪些文件、准备哪些密钥文件；
- 重载：`curl -XPOST …/-/reload`；
- 每个级别一条测试告警：`curl POST <alertmanager>/api/v2/alerts`；
- 静默：`amtool`；
- 立即发送 P2 汇总：`curl POST <relay>/digest/flush`；
- 上传到 Grafana Cloud：`mimirtool`；
- 每个资源在服务商那边要做什么的接线清单。

告警覆盖两类：
- 数值类：磁盘、额度、拨测、证书、心跳；
- 事件类：Sentry、Stripe、GitHub 主分支 CI 失败、服务商通知邮件。

都按 P0/P1/P2 分级，送到飞书、Slack、Telegram 或 Discord。

relay 以镜像发布：`ghcr.io/brizenchi/keel-stack-relay:<版本>`（amd64 和 arm64）。它和仓库一样是私有的，先 `docker login ghcr.io`。

## 文档
- [上手指南](docs/notification-hub-quickstart.md)：init → validate → build → 对接，含 Grafana Cloud 免费版演示
- [对接已部署的组件](docs/notification-hub-run.md)：挂载、重载、人工检查，以及 Dokploy / Kubernetes / 已有 Prometheus 的对接要点
- [设计、决定、接口](docs/notification-hub.md)
- [配置与命令参考](docs/configuration.md)
- [服务健康契约（`health.yml`）](docs/health-contract.md) · [与 `keel` 对接](docs/keel-integration.md)
- [示例](examples/notification-hub/README.md) · [变更记录](CHANGELOG.md) · [License](LICENSE)

## 安装

```bash
git clone https://github.com/brizenchi/keel-stack.git && cd keel-stack && git checkout v0.9.0
./install.sh                  # 链接到 ~/.local/bin/keel-stack（需要 Python 3.10+ 和 PyYAML，或者 uv）
keel-stack --version
```

## 已删除的命令

- **v0.8.0**：所有会连接外部的命令，包括 `doctor`、`verify`、`silence`、`digest`、`deploy`、`plan`、`apply`、`setup`、`notify-test`，以及 `build --reload` 和 `hub.admin`。`check` 改名为 `validate`。
- **v0.7.0**：自建栈，包括 `sync`、`up`、`down`、`status`、预设和 Compose。

运行被删除的命令会打印一行提示，指向对应的人工做法，退出码 2。迁移说明见 [CHANGELOG](CHANGELOG.md)。
