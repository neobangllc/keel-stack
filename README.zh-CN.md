# keel-stack

**把团队已经在用的服务接起来，并证明告警真的能到达。** keel-stack 不部署任何东西。Prometheus、Alertmanager、exporter 和 alert-relay 由你自己运行（也可以用 Grafana Cloud），Sentry、Better Stack 这类托管服务由你购买。keel-stack 负责三件事：生成这些组件的配置、接好托管服务商、端到端检查整条告警链路。

[English](README.md) | [简体中文](README.zh-CN.md)

## 两部分

**1. 告警通知中枢**（面向小团队，飞书优先）。数值类和事件类告警都按 P0/P1/P2 分级，送到飞书、Slack、Telegram 或 Discord：
- 数值类：磁盘、额度、拨测、证书、心跳；
- 事件类：Sentry、Stripe、服务商通知邮件。

```bash
keel-stack build [--reload]   # stack.yml（hub:）-> generated/hub/：给你的 Prometheus、Alertmanager、exporter、alert-relay 用的原生配置
keel-stack doctor             # 组件能不能访问？规则加载了没有？路由合并了没有？relay 配置是不是最新？每一级告警有没有出口？
keel-stack verify --yes       # 每级发一条演练告警，走 Alertmanager -> relay -> 你的渠道
```

文档：
- [上手指南（含 Grafana Cloud 免费版演示）](docs/notification-hub-quickstart.md)
- [对接已部署的组件](docs/notification-hub-run.md)
- [设计、决定、接口](docs/notification-hub.md)
- [示例](examples/notification-hub/README.md)

relay 以镜像发布：`ghcr.io/brizenchi/keel-stack-relay:<版本>`，支持 amd64 和 arm64。镜像和仓库一样是私有的，拉取前先 `docker login ghcr.io`。

**2. 托管服务商与服务健康契约。** `stack.yml` 写每项能力用哪家服务、告警发到哪里；每个服务的 `health.yml` 写这个服务需要什么，由 [`keel`](https://github.com/brizenchi/keel) 根据 `keel.yml` 生成。

```bash
keel-stack plan               # 类似 Terraform 但没有状态文件：列出缺什么、会新建什么、会改什么（只读）
keel-stack apply              # Sentry 项目 + webhook + 告警规则，Better Stack 监控 + 心跳（执行前要确认，CI 里加 --yes）
keel-stack doctor --health    # 每个服务达到 L0-L3 哪一级，附下一步
keel-stack verify --health --yes
```

`stack.yml` 里没有 `hub:` 块时，`doctor` 和 `verify` 直接做健康体检。凭据一律写成 `${VAR}` 引用，真实值来自环境变量或 `.env`，不会写进任何文件。

从这里开始：[初创团队 10 分钟接入指南](docs/startup-quickstart.md) · [服务健康契约、plan / apply](docs/health-contract.md) · [与 keel 对接](docs/keel-integration.md)

## 安装

```bash
git clone https://github.com/brizenchi/keel-stack.git && cd keel-stack && git checkout v0.7.0
./install.sh                  # 链接到 ~/.local/bin/keel-stack（需要 Python 3.10+ 和 PyYAML，或者 uv）
keel-stack --version
```

## 从 v0.7.0 起不再属于 keel-stack 的部分

keel-stack 不再运行 Docker Compose，也不做任何部署。自带的自建栈已经删除，包括：
- 命令：`sync`、`up`、`down`、`init`、`status`；
- 预设，以及 OTel Collector、VictoriaMetrics、Loki、Tempo、Grafana；
- 看板和各语言的 starter。

被删除的命令会打印迁移提示。迁移说明见 [CHANGELOG](CHANGELOG.md)。

## 文档
- [配置与命令参考](docs/configuration.md)
- [告警通知中枢：上手指南](docs/notification-hub-quickstart.md) · [对接已部署的组件](docs/notification-hub-run.md) · [设计](docs/notification-hub.md)
- [初创团队 10 分钟接入指南（托管服务商）](docs/startup-quickstart.md)
- [服务健康契约（`health.yml`）](docs/health-contract.md)
- [与 `keel` 对接](docs/keel-integration.md)
- [示例](examples/notification-hub/README.md) · [变更记录](CHANGELOG.md) · [License](LICENSE)
