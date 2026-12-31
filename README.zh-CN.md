<div align="center">

# Terminal MCP Hub

**本地优先的受控终端 MCP 中心：桌面端 GUI + 静默无 GUI CLI + 离线本地文件队列 + Agent Skill。**

[English](README.md) · [简体中文](README.zh-CN.md) · [日本語](README.ja.md)

</div>

---

## 为什么专注本地？

公网 HTTPS 隧道普遍限流且不稳定；**Terminal MCP Hub** 将核心能力聚焦在**稳定、零网络依赖的本地执行**：

- **离线本地文件队列（主力推荐）** — 向 `<workspace>/.terminal_hub/requests/` 写入 JSON 请求，从 `responses/` 读取原子响应（零公网、零隧道、不受任何网络波动影响），直接适配 Gemini 桌面端「已连接文件夹」。
- **静默无 GUI CLI（`cli.py`）** — 无需 PySide6，`stdio` 与 `watch` 仅依赖 Python 标准库。
- **Agent 式三档权限模型**
  - **`review`（请求审查）**：只读安全命令直接运行；写入、拼接、未知或敏感操作弹窗询问。
  - **`auto`（自动）**：自动评估风险，常见开发/构建命令自动放行，敏感操作弹窗审查。
  - **`turbo`（极速）**：无限制运行所有命令（可在设置中保留灾难命令硬拦截）。
- **AI 主动请求切换权限模式**：支持 `request_permission_change(target_mode, reason)`，桌面端置顶弹窗由用户决定是否切换；无 GUI 模式禁止静默提权。
- **受控管理员终端（UAC）**：`run_command` 支持 `run_as_admin: true`，在 Windows 上**始终**先弹 GUI 审批窗口，用户同意后才触发系统 UAC 提权执行。
- **内置 Agent Skill**：见 [`skills/terminal-mcp-hub/SKILL.md`](skills/terminal-mcp-hub/SKILL.md)。

## 快速开始

### 1. 桌面端 GUI

```bash
pip install -r requirements-gui.txt
python main.py
```

Windows 下直接双击 `启动 Terminal MCP Hub.bat`。

### 2. 静默无 GUI CLI

```bash
python cli.py stdio --mode auto --cwd /path/to/workspace          # 纯标准库 stdio MCP
python cli.py watch --queue-dir /path/to/workspace/.terminal_hub  # 纯本地文件队列监听
python cli.py bridge                                              # 桥接至运行中的 GUI
python cli.py status                                              # 查看状态（不含密钥）
python cli.py set-mode review                                     # 持久化切换权限模式
python cli.py policy-test "git push origin main"                  # 模拟策略判定
```

### 3. 安装为 Skill

将 `skills/terminal-mcp-hub/` 复制到 Agent 技能目录，或将其指令填入 **Gemini 桌面端自定义 Skill**。

#### 可选 Skill

- [`skills/drive-hop-image-viewer/SKILL.md`](skills/drive-hop-image-viewer/SKILL.md) — **可选**技能：当 Gemini 桌面端直接读取本地图片返回原始二进制文本时，经由 Google Drive 临时中转到云端沙盒，以真实多模态视觉自动检视本地截图（PNG/JPG/WebP/拼图预览），适合自动化 GUI 视觉测试循环。仅在你授权使用 Google Drive 作为临时中转时按需安装。

## 工具清单

| 工具 | 说明 |
| --- | --- |
| `run_command` | 执行终端命令（`review` / `auto` / `turbo`，支持 `run_as_admin: true` 申请管理员权限） |
| `list_directory` | 列出允许目录内的文件 |
| `read_file` | 读取允许目录内的 UTF-8 文件 |
| `write_file` | 写入或追加 UTF-8 文件 |
| `get_environment` | 查看宿主机路径、权限模式与可用工具 |
| `get_policy_status` | 查看当前权限模式与目录范围（不泄露密钥） |
| `request_permission_change` | 向用户申请切换 `review` / `auto` / `turbo` 模式 |
| `list_external_mcps` | 列出已发现的外部 MCP 服务器（自动脱敏 `env`） |
| `list_external_mcp_tools` | 获取已启用外部 MCP 的工具列表 |
| `call_external_mcp_tool` | 调用已启用外部 MCP 的指定工具 |
| `list_external_skills` | 列出已发现的外部 Skill（`SKILL.md`） |
| `read_external_skill` | 读取外部 Skill 完整指令与辅助文件列表 |

## 外部 MCP 与 Skill 中心 (v2.1)

- **MCP 自动发现**：自动扫描 Antigravity（`~/.gemini/config/mcp_config.json`）、Gemini CLI（`~/.gemini/settings.json`）、Claude Desktop、Cursor 以及用户自定义 JSON 文件/目录中已安装的 MCP 服务器，`env` 中的敏感密钥始终自动脱敏。
- **MCP 代理工具与安全控制**：提供 `list_external_mcps`、`list_external_mcp_tools(server)` 和 `call_external_mcp_tool(server, tool, arguments)`；按服务器单独启用（opt-in），受 `review` / `auto` / `turbo` 模式及 GUI 审批弹窗管控。
- **Skill 自动发现**：自动加载 `~/.gemini/config/skills/`、`~/.gemini/skills/`、`~/.claude/skills/`、`~/.agents/skills/` 及自定义目录中的 `SKILL.md` 技能。
- **Skill 工具**：提供 `list_external_skills` 和 `read_external_skill(name)`。

```bash
# 管理外部 MCP 服务器
python cli.py mcps list|enable|disable|tools|call

# 查看与读取外部 Skill
python cli.py skills list|read
```

<details>
<summary>可选：远程 Streamable HTTP + OAuth 2.1 模式</summary>

`python cli.py serve --port 8765 --with-queue` 也内置了 Streamable HTTP (`/mcp`) 与 OAuth 2.1 + PKCE 接口（可选配 `localhost.run`、`Pinggy`、`Cloudflare Named Tunnel`），但日常使用优先推荐离线本地文件队列或 `stdio`。

</details>

## 安全说明

- `.gitignore` 默认排除 `config.json`、`*.log`、`certs/`、`.terminal_hub/`。
- `run_as_admin: true` 在 GUI 下强制人工审批并走 Windows UAC，无 GUI CLI 下拒绝静默提权。
- 无 GUI CLI 模式下始终拒绝通过 `request_permission_change` 静默提权。

## 许可证

[MIT](LICENSE)
