<div align="center">

# Terminal MCP Hub

**デスクトップ GUI・サイレント CLI・Agent Skill・OAuth 2.1・オフラインローカルファイルキューを備えた制御付きターミナル MCP サーバー。**

[English](README.md) · [简体中文](README.zh-CN.md) · [日本語](README.ja.md)

</div>

---

## 主な機能

- **Agent スタイルの 3 段階権限モード**
  - **`review`（レビュー要求）**：許可ディレクトリ内の安全な読み取り専用コマンドは即時実行し、書き込み・連結・不明なコマンドは確認ダイアログを表示します。
  - **`auto`（自動）**：リスクを自動判定し、安全な開発・ビルドコマンドは自動実行、削除・インストール・`git push`・ネットワーク操作などは確認を求めます。
  - **`turbo`（ターボ）**：制限なしで全コマンドを実行します（設定で致命的コマンドのハードブロックを保持可能）。
- **権限モード変更リクエスト**：AI クライアントから `request_permission_change(target_mode, reason)` を呼び出し、GUI の最前面ダイアログでユーザーが承認/拒否できます。ヘッドレス CLI ではサイレント昇格を拒否します。
- **デスクトップ GUI（PySide6）**：権限モード、許可ディレクトリ、ルール編集、ポリシーシミュレータ、承認ダイアログ、監査ログ、トンネル管理を統合。
- **サイレント CLI（`cli.py`）**：GUI 不要。`stdio` と `watch` は Python 標準ライブラリのみで動作します。
- **オフラインローカルファイルキュー**：トンネル不要・通信不安定の影響ゼロ。`<workspace>/.terminal_hub/requests/` に JSON を書き込むだけで GUI と同じ権限・承認・監査ログのもとで実行できます。
- **Streamable HTTP + OAuth 2.1 + PKCE**：RFC 9728 / RFC 8414 自動検出、動的クライアント登録、6 桁ペアリング PIN 認証、Bearer Token / `X-API-Key` に対応。
- **Agent Skill 同梱**：[`skills/terminal-mcp-hub/SKILL.md`](skills/terminal-mcp-hub/SKILL.md)。

## クイックスタート

### 1. デスクトップ GUI

```bash
pip install -r requirements-gui.txt
python main.py
```

Windows では `启动 Terminal MCP Hub.bat` をダブルクリックしても起動できます。

### 2. サイレント CLI（GUI なし）

```bash
# 標準ライブラリのみの stdio MCP サーバー
python cli.py stdio --mode auto --cwd /path/to/workspace

# 起動中の GUI サーバーへ stdio をブリッジ（承認・監査ログを共有）
python cli.py bridge

# ローカルファイルキュー監視のみ実行
python cli.py watch --queue-dir /path/to/workspace/.terminal_hub --quiet

# ヘッドレス Streamable HTTP + OAuth 2.1 + ファイルキュー
pip install -r requirements.txt
python cli.py serve --port 8765 --with-queue --quiet

# 管理コマンド
python cli.py status
python cli.py set-mode review
python cli.py policy-test "git push origin main"
```

### 3. Agent Skill として導入

`skills/terminal-mcp-hub/` をエージェントのスキルディレクトリ（例：`~/.gemini/config/skills/`、`~/.claude/skills/`）へコピーしてください。

## 提供ツール

| ツール | 説明 |
| --- | --- |
| `run_command` | `review` / `auto` / `turbo` ポリシー下でコマンドを実行 |
| `list_directory` | 許可ディレクトリ内の一覧取得 |
| `read_file` | 許可ディレクトリ内の UTF-8 ファイル読み取り |
| `write_file` | 許可ディレクトリ内の UTF-8 ファイル書き込み/追記 |
| `get_environment` | ホスト環境と利用可能ツールの確認 |
| `get_policy_status` | 現在の権限モードと許可ディレクトリを取得（秘密情報は含まない） |
| `request_permission_change` | `review` / `auto` / `turbo` の切り替えをユーザーに依頼 |

## セキュリティ

- `config.json`、`*.log`、`certs/`、`.terminal_hub/` はデフォルトで `.gitignore` 対象です。
- `localhost_no_auth` モードを公開トンネル経由で公開しないでください。
- ヘッドレス CLI モードでは `request_permission_change` による自動昇格は常に拒否されます。

## ライセンス

[MIT](LICENSE)
