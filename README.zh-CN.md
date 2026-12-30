<div align="center">

# Terminal MCP Hub

**受控本地终端 MCP 服务：桌面端 GUI + 静默无 GUI CLI + Agent Skill + OAuth 2.1 + 纯本地离线文件队列。**

[English](README.md) · [简体中文](README.zh-CN.md) · [日本語](README.ja.md)

</div>

---

## 核心特性

- **Agent 式三档权限模型**
  - **`review`（请求审查）**：工作区内只读安全命令直接放行；写入、命令拼接、未知或敏感操作弹窗询问。
  - **`auto`（自动）**：自动评估风险——安全查询与常见开发/构建命令自动运行，删除、安装、`git push`、网络请求等敏感操作弹窗审查。
  - **`turbo`（极速）**：无限制运行所有命令（可在设置中开关灾难命令硬拦截）。
- **AI 主动请求切换权限模式**：暴露 `request_permission_change(target_mode, reason)` 工具。桌面端会置顶弹窗显示「当前模式 → 目标模式」与申请理由，由用户点击 **同意切换** 或 **拒绝**；无 GUI CLI 模式下禁止静默提权。
- **桌面端 GUI（PySide6）**：暗色主题控制台，一站式管理权限模式、目录白名单、自动信任/风险/硬拦截规则、策略测试器、人工审批弹窗、实时审计日志与隧道。
- **静默无 GUI CLI（`cli.py`）**：不依赖 PySide6，`stdio` 与 `watch` 子命令仅用 Python 标准库即可运行。
- **纯本地离线文件队列**：零公网、零隧道、不受限速影响。已挂载工作区文件夹的桌面端 AI（如 Gemini 桌面端）只需向 `<workspace>/.terminal_hub/requests/` 写入 JSON 并读取 `responses/`，全程同样受 GUI 权限模式、审批弹窗与 `audit.log` 管控。
- **Streamable HTTP + OAuth 2.1 + PKCE**：内置 RFC 9728 / RFC 8414 自动发现、动态客户端注册（`/oauth/register`）、6 位配对码网页授权、静态 Bearer Token 与 `X-API-Key`。
- **多后端 HTTPS 隧道**：支持 `localhost.run`（SSH）、`Pinggy`（SSH）、`Cloudflare Quick Tunnel`、`Cloudflare Named Tunnel (Token)`。
- **内置 Agent Skill**：位于 [`skills/terminal-mcp-hub/SKILL.md`](skills/terminal-mcp-hub/SKILL.md)。

## 快速开始

### 1. 启动桌面端 GUI

```bash
pip install -r requirements-gui.txt
python main.py
```

Windows 下也可直接双击 `启动 Terminal MCP Hub.bat`（已兼容 `pythonw.exe` 无控制台模式）。

### 2. 使用静默无 GUI CLI

```bash
# 纯标准库 stdio MCP 服务（无需 Qt / 无需联网）
python cli.py stdio --mode auto --cwd /path/to/workspace

# 将本地 CLI / IDE 的 stdio 桥接到运行中的 GUI 服务（共享审批弹窗与审计）
python cli.py bridge

# 仅运行纯本地文件队列监听（静默无 GUI）
python cli.py watch --queue-dir /path/to/workspace/.terminal_hub --quiet

# 无 GUI 启动 Streamable HTTP + OAuth 2.1 + 文件队列
pip install -r requirements.txt
python cli.py serve --port 8765 --with-queue --quiet

# 常用管理命令
python cli.py status
python cli.py set-mode review
python cli.py policy-test "git push origin main"
```

### 3. 安装为 Skill

将 `skills/terminal-mcp-hub/` 复制到你的 Agent 技能目录（如 `~/.gemini/config/skills/` 或 `~/.claude/skills/`）。

## 工具清单

| 工具 | 说明 |
| --- | --- |
| `run_command` | 在 `review` / `auto` / `turbo` 策略下执行终端命令 |
| `list_directory` | 列出允许目录内的文件 |
| `read_file` | 读取允许目录内的 UTF-8 文本文件 |
| `write_file` | 写入或追加 UTF-8 文件（受权限模式控制） |
| `get_environment` | 查看宿主机路径、权限模式与可用 CLI 工具 |
| `get_policy_status` | 查看当前权限模式与目录范围（不泄露密钥） |
| `request_permission_change` | 向用户申请切换权限模式（`review` / `auto` / `turbo`） |

## 安全说明

- `.gitignore` 默认排除 `config.json`、`*.log`、`certs/`、`.terminal_hub/`，切勿将令牌或日志提交到公开仓库。
- 请勿在 `localhost_no_auth` 免认证模式下通过公网隧道暴露服务。
- 静默 CLI 模式下拒绝通过 `request_permission_change` 自动提权，必须由用户显式执行 `set-mode`。

## 许可证

[MIT](LICENSE)
