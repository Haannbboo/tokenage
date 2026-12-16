<div align="center">

<p><img src="docs/assets/favicon.svg" height="70" alt=""></p>
<p><img src="docs/assets/wordmark.svg" height="56" alt="tokenage"></p>

### Every token your coding agents spend, in one dashboard.

Real-time, privacy-first usage and cost tracking for your coding agents.

[![server](https://img.shields.io/github/v/tag/Haannbboo/tokenage?filter=v*&label=server&color=1456f0)](https://github.com/Haannbboo/tokenage/tags)
[![client](https://img.shields.io/github/v/tag/Haannbboo/tokenage?filter=client-v*&label=client&color=3daeff)](https://github.com/Haannbboo/tokenage/tags)
[![CI](https://github.com/Haannbboo/tokenage/actions/workflows/ci.yml/badge.svg)](https://github.com/Haannbboo/tokenage/actions/workflows/ci.yml)

[English](README.md) | [简体中文](docs/README_CN.md)

<a href="https://tokenage.dev/demo/" target="_blank">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/overview-dark.jpg">
    <img src="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/overview-light.jpg" alt="tokenage dashboard: cost, tokens, requests, cache hit rate and speed. Click to open the live demo.">
  </picture>
</a>

<sub>Click to open the live demo, no sign-in.</sub>


**Works with**

<img src="frontend/public/models/claude-ai-icon.svg" height="20" align="absmiddle" alt=""> Claude Code &nbsp;&nbsp;
<img src="frontend/public/models/codex-color.svg" height="20" align="absmiddle" alt=""> Codex &nbsp;&nbsp;
<picture><source media="(prefers-color-scheme: dark)" srcset="frontend/public/models/opencode-dark.png"><img src="frontend/public/models/opencode.svg" height="20" align="absmiddle" alt=""></picture> OpenCode &nbsp;&nbsp;
<picture><source media="(prefers-color-scheme: dark)" srcset="frontend/public/models/kilocode-dark.png"><img src="frontend/public/models/kilocode.png" height="20" align="absmiddle" alt=""></picture> Kilo &nbsp;&nbsp;
<img src="frontend/public/models/google-antigravity.png" height="20" align="absmiddle" alt=""> Antigravity &nbsp;&nbsp;
<img src="frontend/public/models/minimax-color.svg" height="20" align="absmiddle" alt=""> MiniMax Code

</div>


## Quick start

```sh
curl -fsSL https://app.tokenage.dev/install.sh | sh
```

Dashboard: https://app.tokenage.dev/

## What you get

<a href="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/sessions-light.jpg" target="_blank">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/sessions-dark.jpg">
    <img src="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/sessions-light.jpg" alt="Sessions page">
  </picture>
</a>

**Sessions.** Every agent session with its cost, tools and live status, plus how many ran in parallel.

<table>
  <tr>
    <td width="50%" valign="top">
      <a href="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/logs-light.jpg" target="_blank">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/logs-dark.jpg">
          <img src="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/logs-light.jpg" alt="Request logs">
        </picture>
      </a>
      <br><b>Request logs.</b> Each request with model, tokens, cache, latency and reasoning effort.
    </td>
    <td width="50%" valign="top">
      <a href="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/projects-light.jpg" target="_blank">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/projects-dark.jpg">
          <img src="https://cdn.jsdelivr.net/gh/Haannbboo/tokenage@main/docs/assets/screenshots/projects-light.jpg" alt="Projects">
        </picture>
      </a>
      <br><b>Projects.</b> Spend per repository, across every agent and device.
    </td>
  </tr>
</table>

## Supported agents and what's tracked

| | Claude Code | Codex and Trae CLI | OpenCode | Kilo | Antigravity | MiniMax Code |
|---|:---:|:---:|:---:|:---:|:---:|:---:|
| Input, output tokens and cost | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Cache reads | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Cache writes | ✅ | ➖ | ✅ | ✅ | Not reported | ✅ |
| Reasoning tokens | ➖ | ✅ | ✅ | ✅ | ➖ | ✅ |
| Reasoning effort | ✅ | ✅ | ✅ | ✅ | ✅ (model suffix) | ➖ |
| Latency and time to first token | ✅ | ✅ | ✅ | ✅ | Hook-measured latency for tool-calling steps; TTFT not reported | ➖ |
| Sessions and projects | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Tool calls and duration | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Failed requests | ➖ | ➖ | ✅ | ✅ | ➖ | ➖ |
| Real-time updates | ✅ | ✅ | ✅ | ✅ | After each turn | During the turn (best-effort), rest after each turn |
| **🔒 Prompts, responses, transcripts, code** | | | **Never leave your machine** | | | |

<sub>➖ The agent doesn't report it. Captured through each agent's built-in OpenTelemetry export (Claude Code, Codex, Trae CLI) or the tokenage plugin (OpenCode, Kilo, Antigravity, MiniMax Code); `tokenage login` sets it up.</sub>

<sub>🔒 Holds as long as the agents' own content logging stays off, which is their default and what `tokenage login` expects. If you've turned any of it on yourself (in Claude Code, for example, `OTEL_LOG_USER_PROMPTS`, `OTEL_LOG_TOOL_DETAILS`, `OTEL_LOG_RAW_API_BODIES` or response logging; in Codex and Trae CLI, `log_user_prompt`), the agent also sends that content: prompts, responses, tool arguments or request bodies. tokenage keeps only usage fields and drops the rest on arrival, but turn those settings off to keep that content on your machine.</sub>

<sub>🌐 Each request also carries its provider and, when you point an agent at a public custom API endpoint and host reporting is on, that endpoint's host (for example `openrouter.ai`), so the dashboard can tell gateways apart. Never its path, keys or credentials, and never an IP address or a local or private name as a host, nor an IP address or private-suffix name as a declared provider name — those show as `local`. `report_base_url: false` in `~/.tokenage/client.yaml` sends no host at all; it controls only the host, never a provider name you declared in OpenCode, Codex or Trae CLI. The change reaches every agent's new sessions; a Claude Code, Codex, Trae CLI, OpenCode or Kilo session that is already running keeps its setting until it is restarted.</sub>

## How it works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/how-it-works-dark.svg">
  <img src="docs/assets/how-it-works-light.svg" alt="Your agents send usage numbers only (tokens, cost, timing, tools) to tokenage, on your server or app.tokenage.dev, and your dashboard updates within seconds. Prompts, responses, transcripts and code stay on your machine.">
</picture>

1. **Your agents report usage.** `tokenage login` turns on each agent's usage reporting. Content logging stays off.
2. **Only numbers travel.** Tokens, cost, timing and tool names go to your tokenage server. Prompts, responses and code don't.
3. **The dashboard updates live.** Each request shows up within seconds, by session, project, model and device.

## Self-host

| Setup | Command |
|---|---|
| One machine (server + client) | `curl -fsSL https://raw.githubusercontent.com/Haannbboo/tokenage/main/install.sh \| sh`, then pick **Both** |
| Docker, SQLite | `docker compose up -d` |
| Docker, bundled Postgres | Set `db.url` as shown in [docker/README.md](docker/README.md), then `docker compose --profile postgres up -d` |

The Docker setups run from a checkout with a config file:

```sh
git clone https://github.com/Haannbboo/tokenage && cd tokenage/docker
cp ../src/config/config.example.yaml config.yaml
```

Config, TLS and scaling out: [docker/README.md](docker/README.md).

## Usage

```sh
# See what's tracked on this machine and whether the server is reachable
tokenage status

# Sign in again, or change which agents are tracked
tokenage login

# Update the client to the latest release
tokenage update

# Switch to a specific client release (older ones too), or pick from a list
tokenage update --version 0.1.28
tokenage update --list

# Everything else
tokenage --help
```

## Development
<details>
<summary><b>Development setup</b></summary>

```sh
git clone https://github.com/Haannbboo/tokenage && cd tokenage
uv venv --python 3.13
uv pip install -r src/pyproject.toml --extra dev
npm ci --prefix frontend

# Run an isolated server with auto-reload on free ports
src/scripts/dev/dev-start.sh

# Tests
uv run python -m pytest -q
cd frontend && npm test
```

</details>
