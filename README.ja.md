<div align="center">

# Terminal MCP Hub

**ローカルファーストの制御付きターミナル MCP ハブ：デスクトップ GUI + サイレント CLI + オフラインファイルキュー + Agent Skill。**

[English](README.md) · [简体中文](README.zh-CN.md) · [日本語](README.ja.md)

</div>

---

## ローカルファースト設計

公開 HTTPS トンネルはレート制限や遅延が発生しやすいため、**Terminal MCP Hub** は**安定したローカル実行**を中心に設計されています：

- **オフラインローカルファイルキュー（追加フォルダ不要）** — 接続中の任意のプロジェクトフォルダ内 `<current_connected_folder>/.terminal_hub/requests/` に JSON を書き込み、`responses/` から結果を取得（トンネル不要・約 100〜350ms）。Gemini Desktop の接続フォルダを自動検出し、`.terminal_hub/.gitignore`（`*`）と既定 `cwd` を自動補完します。
- **Google Drive-Hop マルチモーダル視覚ステージング** — `stage_image_for_drive_hop` と `cleanup_staged_images` により、ホスト上の任意の画像（`%TEMP%` や `sandbox-mcp` など）の縮小コピーや複数画像のコンタクトシート結合を `<connected_folder>/.terminal_hub/vision/` へ落盤し、`client:upload_to_drive` → `drive:download_file_content` → サンドボックス `view_file` でシームレスに視覚検査できます。
- **フォルダ非依存のサイレント CLI（`cli.py`）** — 任意の作業ディレクトリから全 15 ツール同等で動作（`stdio` / `watch` / `exec` / `stage-image` / `install-mcp` / `doctor`）。PySide6 不要。
- **Agent スタイルの 3 段階権限モード**
  - **`review`（レビュー要求）**：読み取り専用コマンドは即時実行し、変更・連結・不明なコマンドは確認を求めます。
  - **`auto`（自動）**：安全な開発・ビルドコマンドは自動実行、高リスク操作は確認を求めます。
  - **`turbo`（ターボ）**：制限なしで全コマンドを実行（設定で致命的コマンドのブロックを保持可能）。
- **権限モード変更リクエスト**：`request_permission_change(target_mode, reason)` で GUI 確認ダイアログを表示できます（CLI ではサイレント昇格を拒否）。
- **管理者ターミナル（UAC）**：`run_command` の `run_as_admin: true` は Windows 上で**必ず** GUI 承認ダイアログを経由してから UAC を実行します。
- **Agent Skill 同梱**：[`skills/terminal-mcp-hub/SKILL.md`](skills/terminal-mcp-hub/SKILL.md)。

## クイックスタート

```bash
pip install -r requirements-gui.txt
python main.py
```

```bash
python cli.py stdio --mode turbo
python cli.py watch --quiet
python cli.py exec "git status"
python cli.py stage-image shot1.png shot2.png
python cli.py install-mcp --target antigravity
python cli.py doctor
python cli.py bridge
python cli.py status
python cli.py set-mode review
python cli.py policy-test "git push origin main"
```

<details>
<summary>オプション：リモート Streamable HTTP + OAuth 2.1 モード</summary>

`python cli.py serve --port 8765 --with-queue` も利用可能ですが、日常利用ではローカルファイルキューまたは `stdio` を推奨します。

</details>

## 外部 MCP ＆ Skill ハブ (v2.1)

- **MCP 自動検出**: Antigravity（`~/.gemini/config/mcp_config.json`）、Gemini CLI（`~/.gemini/settings.json`）、Claude Desktop、Cursor、およびユーザー指定の JSON ファイル/フォルダからインストール済み MCP サーバーを自動検出します。`env` 内のシークレットは常にマスクされます。
- **MCP ツールと安全制御**: `list_external_mcps`、`list_external_mcp_tools(server)`、`call_external_mcp_tool(server, tool, arguments)` を公開します。サーバー単位のオプトイン制で、`review` / `auto` / `turbo` モードと GUI 承認ポップアップによって制御されます。
- **Skill 自動検出**: `~/.gemini/config/skills/`、`~/.gemini/skills/`、`~/.claude/skills/`、`~/.agents/skills/` およびカスタムフォルダから `SKILL.md` を自動検出します。
- **Skill ツール**: `list_external_skills` および `read_external_skill(name)` を公開します。

```bash
# 外部 MCP サーバーの管理
python cli.py mcps list|enable|disable|tools|call

# 外部 Skill の一覧表示と読み込み
python cli.py skills list|read
```

## オプション Skill

- [`skills/drive-hop-image-viewer/SKILL.md`](skills/drive-hop-image-viewer/SKILL.md) — **オプション**スキル：ローカル画像の直接読み取りが生バイナリになる環境で、Google Drive を一時中継としてクラウドサンドボックスへ転送し、マルチモーダル視覚でローカルスクリーンショット（PNG/JPG/WebP）を自動検査するためのスキルです。Google Drive の一時利用を許可する場合のみ導入してください。

## ライセンス

[MIT](LICENSE)
