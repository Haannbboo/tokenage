<div align="center">

<p><img src="assets/favicon.svg" height="70" alt=""></p>
<p><img src="assets/wordmark.svg" height="56" alt="tokenage"></p>

### 你的 coding agent 花掉的每一个 token，都在一个 dashboard 里。

为你的 coding agent 提供实时、隐私优先的使用量与费用追踪。

[![client](https://img.shields.io/github/v/tag/Haannbboo/tokenage?filter=client-v*&label=client&color=3daeff)](https://github.com/Haannbboo/tokenage/tags)
[![CI](https://github.com/Haannbboo/tokenage/actions/workflows/ci.yml/badge.svg)](https://github.com/Haannbboo/tokenage/actions/workflows/ci.yml)

[English](../README.md) | [简体中文](README_CN.md)

<a href="https://tokenage.dev/demo/" target="_blank">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/overview-dark.jpg">
    <img src="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/overview-light.jpg" alt="tokenage dashboard：费用、token、请求数、缓存命中率和速度。点击打开在线 demo。">
  </picture>
</a>

<sub>点击打开在线 demo，无需登录。</sub>


**支持以下 Agent**

<img src="../frontend/public/models/claude-ai-icon.svg" height="20" align="absmiddle" alt=""> Claude Code &nbsp;&nbsp;
<img src="../frontend/public/models/codex-color.svg" height="20" align="absmiddle" alt=""> Codex &nbsp;&nbsp;
<picture><source media="(prefers-color-scheme: dark)" srcset="../frontend/public/models/opencode-dark.png"><img src="../frontend/public/models/opencode.svg" height="20" align="absmiddle" alt=""></picture> OpenCode &nbsp;&nbsp;
<picture><source media="(prefers-color-scheme: dark)" srcset="../frontend/public/models/kilocode-dark.png"><img src="../frontend/public/models/kilocode.png" height="20" align="absmiddle" alt=""></picture> Kilo &nbsp;&nbsp;
<img src="../frontend/public/models/deepseek.svg" height="20" align="absmiddle" alt=""> DeepSeek Harness &nbsp;&nbsp;
<img src="../frontend/public/models/google-antigravity.png" height="20" align="absmiddle" alt=""> Antigravity &nbsp;&nbsp;
<img src="../frontend/public/models/minimax-color.svg" height="20" align="absmiddle" alt=""> MiniMax Code

</div>


## 快速开始

```sh
curl -fsSL https://app.tokenage.dev/install.sh | sh
```

Dashboard：https://app.tokenage.dev/

## 你能得到什么

<a href="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/sessions-light.jpg" target="_blank">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/sessions-dark.jpg">
    <img src="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/sessions-light.jpg" alt="Sessions 页面">
  </picture>
</a>

**Sessions。** 每一个 agent session 的费用、工具和实时状态，以及同时并行跑了多少个。

<table>
  <tr>
    <td width="50%" valign="top">
      <a href="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/logs-light.jpg" target="_blank">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/logs-dark.jpg">
          <img src="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/logs-light.jpg" alt="Request logs">
        </picture>
      </a>
      <br><b>Request logs。</b> 每条请求的模型、token、缓存、延迟和 reasoning effort。
    </td>
    <td width="50%" valign="top">
      <a href="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/projects-light.jpg" target="_blank">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/projects-dark.jpg">
          <img src="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/projects-light.jpg" alt="Projects">
        </picture>
      </a>
      <br><b>Projects。</b> 按仓库统计花费，覆盖所有 agent 和设备。
    </td>
  </tr>
</table>

## 支持的 Agent 与追踪内容

| | Claude Code | Codex | OpenCode | Kilo | Antigravity | MiniMax Code | DeepSeek Harness |
|---|:---:|:---:|:---:|:---:|:---:|:---:|:---:|
| Input、output token 和费用 | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 缓存读取 | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 缓存写入 | ✅ | ➖ | ✅ | ✅ | 未上报 | ✅ | 上报时记录 |
| Reasoning token | ➖ | ✅ | ✅ | ✅ | ➖ | ✅ | ➖ |
| Reasoning effort | ✅ | ✅ | ✅ | ✅ | ✅（模型后缀） | ➖ | ✅ |
| 延迟和 time to first token | ✅ | ✅ | ✅ | ✅ | 调用工具的步骤由 Hook 测量延迟；未上报 TTFT | ➖ | ✅ |
| Session 和 project | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 工具调用及耗时 | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 失败的请求 | ➖ | ➖ | ✅ | ✅ | ➖ | ➖ | 仅 HTTP 4xx/5xx（不含中止或无状态码的请求） |
| 实时更新 | ✅ | ✅ | ✅ | ✅ | 每轮结束后 | 轮次进行中尽量上报，其余在每轮结束后 | 每步结束后 |
| **🔒 Prompts、responses、transcripts、代码** | | | **永不离开你的机器** | | | | |

<sub>➖ 该 agent 不上报这项数据。数据通过各 agent 内置的 OpenTelemetry export（Claude Code、Codex）或 tokenage plugin（OpenCode、Kilo、Antigravity、MiniMax Code、DeepSeek Harness）采集；`tokenage login` 会完成配置。</sub>

<sub>DeepSeek Harness（`dsh`）通过 `$DSH_HOME/cordis.patch.yml`（默认路径为 `~/.dsh/cordis.patch.yml`）加载插件。推理 token 已计入输出，标题生成等辅助调用不计入统计。插件只将用量元数据写入本地队列，不会更改 dsh 自身向 DeepSeek 上传会话日志的设置。</sub>

<sub>🔒 只要各 agent 自身的内容日志保持关闭（这是它们的默认设置，也是 `tokenage login` 所假定的状态）就成立。如果你自己打开了其中任何一项（例如在 Claude Code 里开启 `OTEL_LOG_USER_PROMPTS`、`OTEL_LOG_TOOL_DETAILS`、`OTEL_LOG_RAW_API_BODIES` 或 response logging；在 Codex 里开启 `log_user_prompt`），agent 也会把那些内容一起发出来：prompts、responses、工具参数或请求体。tokenage 只保留使用量字段，其余在到达时丢弃，但请关闭这些设置，让这些内容留在你的机器上。</sub>

<sub>🌐 每条请求还会带上它的 provider；当你把某个 agent 指向公共的自定义 API endpoint 且 host 上报开启时，还会带上该 endpoint 的 host（例如 `openrouter.ai`），以便 dashboard 区分不同的 gateway。DeepSeek Harness（`dsh`）不上报 endpoint 的 host。绝不上报路径、key 或凭证，也绝不把 IP 地址或本地/内网名称作为 host 上报；声明的 provider 名称是 IP 地址或私有后缀域名时同样不上报——这些都显示为 `local`。在 `~/.tokenage/client.yaml` 里设置 `report_base_url: false` 可以完全不上报 host；它只控制 host，不影响你在 OpenCode 或 Codex 中声明的 provider 名称。该改动对所有 agent 新开的 session 生效；已经在运行的 Claude Code、Codex、OpenCode 或 Kilo session 会保持原设置，直到重启。</sub>

## 工作原理

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/how-it-works-dark.svg">
  <img src="assets/how-it-works-light.svg" alt="你的 agent 只把使用量数字（token、费用、耗时、工具）发给 tokenage——你自己的 server 或 app.tokenage.dev——dashboard 在几秒内更新。Prompts、responses、transcripts 和代码留在你的机器上。">
</picture>

1. **你的 agent 上报使用量。** `tokenage login` 打开每个 agent 的使用量上报。内容日志保持关闭。
2. **只有数字在传输。** Token、费用、耗时和工具名称发往你的 tokenage server。Prompts、responses 和代码不会。
3. **Dashboard 实时更新。** 每条请求在几秒内出现，按 session、project、模型和设备归类。

## 自托管

| 部署方式 | 命令 |
|---|---|
| 单机（server + client） | `curl -fsSL https://raw.githubusercontent.com/Haannbboo/tokenage/main/install.sh \| sh`，然后选择 **Both** |
| Docker + SQLite | `docker compose up -d` |
| Docker + 内置 Postgres | 按 [docker/README.md](../docker/README.md) 设置 `db.url`，然后 `docker compose --profile postgres up -d` |

Docker 部署需要在仓库目录里准备好配置文件：

```sh
git clone https://github.com/Haannbboo/tokenage && cd tokenage/docker
cp ../src/config/config.example.yaml config.yaml
```

配置、TLS 和横向扩展：[docker/README.md](../docker/README.md)。

## 使用

```sh
# 查看这台机器上追踪了什么，以及 server 是否可达
tokenage status

# 重新登录，或修改要追踪哪些 agent
tokenage login

# 把 client 更新到最新版本
tokenage update

# 切换到最近 20 个 client 版本中的任意一个，或从列表中选择
tokenage update --version 0.2.5
tokenage update --list

# 其他所有命令
tokenage --help
```

### 客户端自动更新

客户端约每分钟检查一次服务器推荐的版本。由 systemd 或 launchd 托管的已安装客户端
会随机等待最多 30 分钟，再自动升级到同一主版本下的更高版本并重启。安装脚本来自
当前快照记录的 GitHub 仓库中对应版本标签指向的提交。
只有支持自动更新的版本才能通过这种方式安装。

客户端不会自动降级。跨主版本、从源码运行或未托管时，客户端只会提示
用户执行 `tokenage update --version X.Y.Z`。低于最低版本时，即使已安排自动升级，
客户端也会显示提示。如只想接收提示，请在
`~/.tokenage/client.yaml` 顶层设置 `auto_update: false`。运行 `tokenage status`
可查看推荐版本、待执行的更新和上次失败情况。

在任一服务器节点运行 `tokenage server client-version` 可查看当前设置。
使用 `tokenage server client-version set X.Y.Z [--min A.B.C]` 推荐已发布的版本，
或使用 `tokenage server client-version clear` 清除两项设置。
每个节点最多缓存这些设置一分钟，缓存到期后在下次收到客户端上报时刷新。
客户端通常在约两分钟内看到更改，无需重启。若节点连续五分钟无法读取数据库，
就会停止向客户端推荐版本。

若手动回退到不支持自动更新的旧版本，之后必须再次手动升级。

## 开发
<details>
<summary><b>开发环境</b></summary>

```sh
git clone https://github.com/Haannbboo/tokenage && cd tokenage
uv venv --python 3.13
uv pip install -r src/pyproject.toml --extra dev
npm ci --prefix frontend

# 在空闲端口上运行一个带自动重载的隔离 server
src/scripts/dev/dev-start.sh

# 测试
uv run python -m pytest -q
cd frontend && npm test
```

</details>
