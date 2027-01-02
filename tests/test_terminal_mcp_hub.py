from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict

import pytest
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from config import APP_VERSION, AppConfig
from file_queue import FileQueueWatcher, discover_gemini_mounted_folders
from policy import evaluate_command, resolve_and_check_path
from tools_core import MCP_TOOLS, dispatch_headless_tool
from vision_hop import cleanup_staged_images, sanitize_filename, stage_images_for_drive_hop


def _make_cfg(tmp_path: Path, mode: str = "turbo") -> AppConfig:
    return AppConfig(
        permission_level=mode,
        default_cwd=str(tmp_path),
        allowed_roots=[str(tmp_path)],
        file_queue_dir=str(tmp_path / "global_queue"),
        file_queue_auto_discover=True,
        auto_gitignore_queue=True,
    )


def _make_png(path: Path, size: tuple[int, int] = (320, 180), color: tuple[int, int, int] = (40, 90, 180)) -> Path:
    im = Image.new("RGB", size, color)
    im.save(path, format="PNG")
    return path


def _parse_tool_json(res: Dict[str, Any]) -> Any:
    return json.loads(res["content"][0]["text"])


# ---------------------------------------------------------------------------
# 1. Core Tools & Folder-Independence Tests
# ---------------------------------------------------------------------------


def test_mcp_tools_schema_completeness() -> None:
    names = {t["name"] for t in MCP_TOOLS}
    expected = {
        "run_command",
        "cancel_request",
        "list_directory",
        "read_file",
        "write_file",
        "get_environment",
        "get_policy_status",
        "request_permission_change",
        "stage_image_for_drive_hop",
        "cleanup_staged_images",
        "list_external_mcps",
        "list_external_mcp_tools",
        "call_external_mcp_tool",
        "list_external_skills",
        "read_external_skill",
    }
    assert expected.issubset(names)
    assert len(MCP_TOOLS) == 15


def test_missing_default_cwd_falls_back_gracefully(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, mode="turbo")
    cfg.default_cwd = str(tmp_path / "definitely_deleted_folder_xyz")
    # First falls back to existing allowed_roots entry
    assert resolve_and_check_path(None, cfg, must_exist=True, expect_dir=True) == tmp_path.resolve()

    # When allowed_roots also has no existing dirs, falls back to Path.home()
    cfg.allowed_roots = [str(tmp_path / "also_deleted_xyz")]
    resolved = resolve_and_check_path(None, cfg, must_exist=True, expect_dir=True)
    assert resolved == Path.home().resolve()

    res = dispatch_headless_tool("run_command", {"command": "Write-Output 'FALLBACK_CWD_OK'"}, cfg)
    assert not res["isError"]
    payload = _parse_tool_json(res)
    assert "FALLBACK_CWD_OK" in payload["stdout"]
    assert payload["cwd"] == str(Path.home().resolve())


def test_run_command_modes_script_args_base64_session(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, mode="turbo")

    # Multi-line script
    r_script = dispatch_headless_tool(
        "run_command",
        {"script": "$a = 'HELLO'\n$b = 'SCRIPT'\nWrite-Output \"$a-$b\"", "cwd": str(tmp_path)},
        cfg,
    )
    assert not r_script["isError"]
    assert "HELLO-SCRIPT" in _parse_tool_json(r_script)["stdout"]

    # Direct args array
    r_args = dispatch_headless_tool(
        "run_command",
        {"args": [sys.executable, "-c", "print('ARGV_OK_123')"], "cwd": str(tmp_path)},
        cfg,
    )
    assert not r_args["isError"]
    assert "ARGV_OK_123" in _parse_tool_json(r_args)["stdout"]

    # Base64 UTF-8
    b64_utf8 = base64.b64encode("Write-Output 'B64_UTF8_OK'".encode("utf-8")).decode("ascii")
    r_b64_u8 = dispatch_headless_tool(
        "run_command",
        {"command": b64_utf8, "encoding": "base64", "cwd": str(tmp_path)},
        cfg,
    )
    assert not r_b64_u8["isError"]
    assert "B64_UTF8_OK" in _parse_tool_json(r_b64_u8)["stdout"]

    # Base64 UTF-16LE (native PowerShell -EncodedCommand style)
    b64_u16 = base64.b64encode("Write-Output 'B64_UTF16_OK'".encode("utf-16le")).decode("ascii")
    r_b64_u16 = dispatch_headless_tool(
        "run_command",
        {"command": b64_u16, "encoding": "base64", "cwd": str(tmp_path)},
        cfg,
    )
    assert not r_b64_u16["isError"]
    assert "B64_UTF16_OK" in _parse_tool_json(r_b64_u16)["stdout"]

    # Persistent session preserves env var across calls & resets cleanly
    sid = "pytest-sess-01"
    r_s1 = dispatch_headless_tool(
        "run_command",
        {"command": "$env:TMH_TEST_TOKEN = 'PERSIST_99'", "session_id": sid, "cwd": str(tmp_path)},
        cfg,
    )
    assert not r_s1["isError"]
    r_s2 = dispatch_headless_tool(
        "run_command",
        {"command": "Write-Output $env:TMH_TEST_TOKEN", "session_id": sid, "cwd": str(tmp_path)},
        cfg,
    )
    assert not r_s2["isError"]
    assert "PERSIST_99" in _parse_tool_json(r_s2)["stdout"]

    r_reset = dispatch_headless_tool("cancel_request", {"reset_session": sid}, cfg)
    assert not r_reset["isError"]
    assert _parse_tool_json(r_reset)["session_reset"] is True


def test_policy_modes(tmp_path: Path) -> None:
    cfg_rev = _make_cfg(tmp_path, mode="review")
    assert evaluate_command("git status", str(tmp_path), cfg_rev).action == "ALLOW"
    assert evaluate_command("git status; whoami", str(tmp_path), cfg_rev).action == "ASK"

    cfg_auto = _make_cfg(tmp_path, mode="auto")
    assert evaluate_command("git push origin main", str(tmp_path), cfg_auto).action == "ASK"

    cfg_turbo = _make_cfg(tmp_path, mode="turbo")
    assert evaluate_command("git push origin main", str(tmp_path), cfg_turbo).action == "ALLOW"


# ---------------------------------------------------------------------------
# 2. Zero-Extra-Folder File Queue Tests
# ---------------------------------------------------------------------------


def test_file_queue_zero_extra_folder_and_auto_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "my_project"
    ws.mkdir()

    # Mock Gemini Desktop connected_folders.json containing ONLY my_project (no .terminal_hub mounted!)
    fake_local = tmp_path / "fake_localappdata"
    cf_dir = fake_local / "Gemini"
    cf_dir.mkdir(parents=True)
    (cf_dir / "connected_folders.json").write_text(
        json.dumps(
            {
                "version": 2,
                "accounts": {
                    "acc1": {
                        "mounted": [],
                        "byChat": {"c_test": [str(ws)]},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))

    discovered = discover_gemini_mounted_folders()
    assert ws.resolve() in discovered

    cfg = _make_cfg(tmp_path / "other_unrelated_dir", mode="turbo")
    cfg.file_queue_poll_ms = 100
    watcher = FileQueueWatcher(
        cfg=cfg,
        handle_tool_call=lambda name, args, _c: dispatch_headless_tool(name, args, cfg),
    )
    watcher.start()
    try:
        # Simulate Gemini Desktop writing directly into <workspace>/.terminal_hub/requests/req-1.json
        req_dir = ws / ".terminal_hub" / "requests"
        req_dir.mkdir(parents=True)
        (req_dir / "req-1.json").write_text(
            json.dumps(
                {
                    "id": "req-1",
                    "tool": "run_command",
                    "arguments": {"command": "Write-Output (Get-Location).Path"},
                }
            ),
            encoding="utf-8",
        )

        resp_file = ws / ".terminal_hub" / "responses" / "req-1.json"
        deadline = time.monotonic() + 10.0
        while not resp_file.exists() and time.monotonic() < deadline:
            time.sleep(0.1)

        assert resp_file.exists(), "FileQueueWatcher did not auto-discover <workspace>/.terminal_hub/requests/"
        resp = json.loads(resp_file.read_text(encoding="utf-8"))
        assert resp["ok"] is True
        # Verify cwd was automatically inferred as `ws` (NOT other_unrelated_dir!)
        assert resp["result"]["cwd"].lower() == str(ws.resolve()).lower()
        assert str(ws.resolve()).lower() in resp["result"]["stdout"].lower()
        # Verify .terminal_hub/.gitignore was auto-created
        gi = ws / ".terminal_hub" / ".gitignore"
        assert gi.is_file() and gi.read_text(encoding="utf-8").strip() == "*"
    finally:
        watcher.stop()


def test_file_queue_malformed_json_and_cancel(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, mode="turbo")
    cfg.file_queue_poll_ms = 100
    watcher = FileQueueWatcher(
        cfg=cfg,
        handle_tool_call=lambda name, args, _c: dispatch_headless_tool(name, args, cfg),
    )
    watcher.start()
    try:
        qroot = watcher.queue_root()
        # Malformed JSON -> should fail after retries and produce error response
        (qroot / "requests" / "bad-1.json").write_text("{broken json", encoding="utf-8")
        bad_resp = qroot / "responses" / "bad-1.json"
        deadline = time.monotonic() + 6.0
        while not bad_resp.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert bad_resp.exists()
        assert json.loads(bad_resp.read_text(encoding="utf-8"))["ok"] is False

        # Long-running command cancelled via cancel_request
        (qroot / "requests" / "long-1.json").write_text(
            json.dumps({"id": "long-1", "tool": "run_command", "arguments": {"command": "Start-Sleep -Seconds 30", "cwd": str(tmp_path)}}),
            encoding="utf-8",
        )
        time.sleep(0.6)
        (qroot / "requests" / "cancel-1.json").write_text(
            json.dumps({"id": "cancel-1", "tool": "cancel_request", "arguments": {"target_id": "long-1"}}),
            encoding="utf-8",
        )
        long_resp = qroot / "responses" / "long-1.json"
        deadline = time.monotonic() + 8.0
        while not long_resp.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert long_resp.exists()
        long_data = json.loads(long_resp.read_text(encoding="utf-8"))
        assert long_data["result"]["cancelled"] is True
    finally:
        watcher.stop()


# ---------------------------------------------------------------------------
# 3. Drive-Hop Vision Staging Tests
# ---------------------------------------------------------------------------


def test_vision_hop_single_contact_sheet_and_cleanup(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, mode="turbo")
    ext_dir = tmp_path / "external_shots"
    ext_dir.mkdir()
    ws = tmp_path / "connected_ws"
    ws.mkdir()

    img1 = _make_png(ext_dir / "shot1.png", (2400, 1200), (220, 40, 40))
    img2 = _make_png(ext_dir / "shot2.png", (800, 600), (40, 180, 90))

    # Single image staging with downscaling + path traversal sanitization
    res1 = stage_images_for_drive_hop(
        cfg,
        source_path=str(img1),
        output_name="../../escape_attempt.png",
        max_width=1200,
        queue_workspace=str(ws),
    )
    assert res1["ok"] is True
    staged1 = Path(res1["staged_path"])
    assert staged1.is_file()
    assert staged1.parent == (ws / ".terminal_hub" / "vision").resolve()
    assert staged1.name == "escape_attempt.png"
    assert res1["staged_files"][0]["width"] == 1200
    assert res1["staged_files"][0]["resized"] is True
    assert (ws / ".terminal_hub" / ".gitignore").is_file()

    # Contact sheet stitching for multiple images
    res2 = stage_images_for_drive_hop(
        cfg,
        source_paths=[str(img1), str(img2)],
        output_name="sheet_test.png",
        max_width=1000,
        columns=2,
        queue_workspace=str(ws),
    )
    assert res2["ok"] is True
    assert res2["mode"] == "contact_sheet"
    sheet_path = Path(res2["staged_path"])
    assert sheet_path.is_file()
    with Image.open(sheet_path) as im:
        assert im.width > 400 and im.height > 100

    # Cleanup removes staged images cleanly
    clean = cleanup_staged_images(cfg, queue_workspace=str(ws))
    assert clean["ok"] is True
    assert clean["deleted_count"] == 2
    assert not staged1.exists() and not sheet_path.exists()

    # Guardrail: refuse to clean arbitrary non-staging folder
    with pytest.raises(ValueError, match="Refusing to clean"):
        cleanup_staged_images(cfg, dest_dir=str(ext_dir))


def test_vision_hop_error_paths(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, mode="turbo")
    with pytest.raises(ValueError, match="Provide 'source_path'"):
        stage_images_for_drive_hop(cfg)

    with pytest.raises(ValueError, match="Image file not found"):
        stage_images_for_drive_hop(cfg, source_path=str(tmp_path / "missing.png"))

    txt = tmp_path / "not_an_image.txt"
    txt.write_text("hello", encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported image extension"):
        stage_images_for_drive_hop(cfg, source_path=str(txt))

    assert sanitize_filename("../../../weird:name?.exe") == "weird_name_.png"


# ---------------------------------------------------------------------------
# 4. Standalone Stdio MCP & CLI Folder-Independence Tests
# ---------------------------------------------------------------------------


def test_cli_stdio_mcp_end_to_end_from_unrelated_cwd(tmp_path: Path) -> None:
    unrelated_cwd = tmp_path / "isolated_runner"
    unrelated_cwd.mkdir()
    img = _make_png(tmp_path / "stdio_shot.png", (400, 200), (20, 140, 220))
    cfg_file = tmp_path / "test_cfg.json"
    _make_cfg(tmp_path, mode="turbo").save(cfg_file)

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "run_command", "arguments": {"command": "Write-Output 'STDIO_MCP_OK'"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "stage_image_for_drive_hop",
                "arguments": {"source_path": str(img), "dest_dir": str(tmp_path / ".terminal_hub" / "vision")},
            },
        },
        {"jsonrpc": "2.0", "id": 6, "method": "resources/list"},
    ]
    stdin_payload = "\n".join(json.dumps(r) for r in requests) + "\n"

    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "cli.py"), "stdio", "--config", str(cfg_file)],
        cwd=str(unrelated_cwd),
        input=stdin_payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    responses = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
    by_id = {r["id"]: r for r in responses}
    assert by_id[1]["result"]["serverInfo"]["version"] == APP_VERSION
    assert by_id[2]["result"] == {}
    assert len(by_id[3]["result"]["tools"]) == 15
    cmd_out = json.loads(by_id[4]["result"]["content"][0]["text"])
    assert "STDIO_MCP_OK" in cmd_out["stdout"]
    stage_out = json.loads(by_id[5]["result"]["content"][0]["text"])
    assert stage_out["ok"] is True and Path(stage_out["staged_path"]).is_file()
    assert by_id[6]["result"] == {"resources": []}


def test_cli_exec_and_install_mcp_dry_run_from_unrelated_cwd(tmp_path: Path) -> None:
    unrelated_cwd = tmp_path / "anywhere_dir"
    unrelated_cwd.mkdir()

    p_exec = subprocess.run(
        [sys.executable, str(REPO_ROOT / "cli.py"), "exec", "Write-Output 'CLI_EXEC_OK'", "--json"],
        cwd=str(unrelated_cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert p_exec.returncode == 0, p_exec.stderr
    data = json.loads(p_exec.stdout)
    assert "CLI_EXEC_OK" in data["stdout"]
    assert Path(data["cwd"]).resolve() == unrelated_cwd.resolve()

    fake_mcp_cfg = tmp_path / "mcp_config.json"
    p_inst = subprocess.run(
        [sys.executable, str(REPO_ROOT / "cli.py"), "install-mcp", "--target", str(fake_mcp_cfg), "--dry-run"],
        cwd=str(unrelated_cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert p_inst.returncode == 0, p_inst.stderr
    inst_data = json.loads(p_inst.stdout)
    assert inst_data["ok"] is True and inst_data["dry_run"] is True
    assert not fake_mcp_cfg.exists()


# ---------------------------------------------------------------------------
# 5. Streamable HTTP MCP Server Tests
# ---------------------------------------------------------------------------


def test_http_mcp_server_endpoints(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from mcp_server import McpServerRuntime

    cfg = _make_cfg(tmp_path, mode="turbo")
    runtime = McpServerRuntime(cfg=cfg)
    client = TestClient(runtime.app)

    r_health = client.get("/health")
    assert r_health.status_code == 200
    assert r_health.json()["version"] == APP_VERSION

    # Unauthorized without token
    r_unauth = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r_unauth.status_code == 401

    headers = {"Authorization": f"Bearer {cfg.bearer_token}"}
    r_list = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r_list.status_code == 200
    assert len(r_list.json()["result"]["tools"]) == 15

    img = _make_png(tmp_path / "http_shot.png")
    r_stage = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "stage_image_for_drive_hop",
                "arguments": {"source_path": str(img), "dest_dir": str(tmp_path / ".terminal_hub" / "vision")},
            },
        },
    )
    assert r_stage.status_code == 200
    stage_payload = json.loads(r_stage.json()["result"]["content"][0]["text"])
    assert stage_payload["ok"] is True
    assert Path(stage_payload["staged_path"]).is_file()

    # JSON null optional numeric args & invalid params / unknown tool checks
    r_null = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "stage_image_for_drive_hop",
                "arguments": {
                    "source_path": str(img),
                    "dest_dir": str(tmp_path / ".terminal_hub" / "vision"),
                    "max_width": None,
                    "columns": None,
                },
            },
        },
    )
    assert r_null.status_code == 200
    assert r_null.json()["result"]["isError"] is False

    r_bad_params = client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": ["not", "an", "object"]},
    )
    assert r_bad_params.status_code == 200
    assert r_bad_params.json()["error"]["code"] == -32602

    r_unknown = client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "no_such_tool", "arguments": {}}},
    )
    assert r_unknown.status_code == 200
    assert r_unknown.json()["error"]["code"] == -32602
    assert r_unknown.json()["error"]["message"] == "Unknown tool: no_such_tool"


# ---------------------------------------------------------------------------
# 6. Regression Tests (Edge Cases, Pillow-less Fallback, Self-MCP Exclusion)
# ---------------------------------------------------------------------------


def test_mcp_registry_excludes_self_recursively(tmp_path: Path) -> None:
    from mcp_registry import discover_external_mcps

    fake_cfg = tmp_path / "mcp_config.json"
    fake_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "terminal-mcp-hub": {"command": sys.executable, "args": [str(REPO_ROOT / "cli.py"), "stdio"]},
                    "my-custom-alias-to-hub": {"command": sys.executable, "args": [str(REPO_ROOT / "cli.py"), "stdio"]},
                    "my-bridge-alias": {"command": sys.executable, "args": [str(REPO_ROOT / "stdio_bridge.py")]},
                    "legit-external": {"command": "echo", "args": ["ok"]},
                }
            }
        ),
        encoding="utf-8",
    )
    servers = discover_external_mcps(extra_paths=[str(fake_cfg)], include_defaults=False)
    names = [s.name for s in servers]
    assert names == ["legit-external"]


def test_vision_hop_format_integrity_inplace_cleanup_guard_and_no_pillow(tmp_path: Path) -> None:
    from unittest.mock import patch
    from vision_hop import _probe_image_size

    cfg = _make_cfg(tmp_path, mode="turbo")
    vdir = tmp_path / ".terminal_hub" / "vision"
    vdir.mkdir(parents=True)

    # 1. In-place resize (src == dest) succeeds cleanly on Windows
    same = vdir / "same.png"
    _make_png(same, (1600, 800), (10, 20, 30))
    r_same = stage_images_for_drive_hop(
        cfg, source_path=str(same), dest_dir=str(vdir), output_name="same.png", max_width=640
    )
    assert r_same["ok"] is True
    assert r_same["staged_files"][0]["width"] == 640
    assert r_same["staged_files"][0]["resized"] is True

    # 2. Resizing BMP / GIF writes actual BMP / GIF bytes (not PNG)
    bmp_src = tmp_path / "wide.bmp"
    Image.new("RGB", (1400, 700), (120, 80, 40)).save(bmp_src, format="BMP")
    r_bmp = stage_images_for_drive_hop(
        cfg, source_path=str(bmp_src), dest_dir=str(vdir), output_name="resized.bmp", max_width=600
    )
    assert Path(r_bmp["staged_path"]).read_bytes()[:2] == b"BM"

    gif_src = tmp_path / "wide.gif"
    Image.new("RGB", (1400, 700), (40, 120, 80)).save(gif_src, format="GIF")
    r_gif = stage_images_for_drive_hop(
        cfg, source_path=str(gif_src), dest_dir=str(vdir), output_name="resized.gif", max_width=600
    )
    assert Path(r_gif["staged_path"]).read_bytes()[:4] == b"GIF8"

    # 3. cleanup_staged_images does NOT create arbitrary non-staging directories before refusing
    nonexistent_bad = tmp_path / "must_not_be_created"
    with pytest.raises(ValueError, match="Refusing to clean"):
        cleanup_staged_images(cfg, dest_dir=str(nonexistent_bad))
    assert not nonexistent_bad.exists()

    # 4. Duplicate basenames in multi_copy never overwrite each other
    d1, d2 = tmp_path / "d1", tmp_path / "d2"
    d1.mkdir()
    d2.mkdir()
    p1 = _make_png(d1 / "dup.png", (200, 100), (255, 0, 0))
    p2 = _make_png(d2 / "dup.png", (200, 100), (0, 255, 0))
    r_dup = stage_images_for_drive_hop(
        cfg, source_paths=[str(p1), str(p2)], dest_dir=str(vdir), contact_sheet=False
    )
    dup_names = [f["filename"] for f in r_dup["staged_files"]]
    assert len(set(dup_names)) == 2
    assert all(Path(f["staged_path"]).is_file() for f in r_dup["staged_files"])

    # 5. Pillow-less fallback probes JPEG / WEBP / PNG / GIF / BMP dimensions and stages cleanly
    jpg_src = tmp_path / "sample.jpg"
    webp_src = tmp_path / "sample.webp"
    Image.new("RGB", (640, 360), (20, 40, 60)).save(jpg_src, format="JPEG")
    Image.new("RGB", (512, 256), (60, 40, 20)).save(webp_src, format="WEBP")
    with patch.dict(sys.modules, {"PIL": None, "PIL.Image": None}):
        assert _probe_image_size(jpg_src) == (640, 360)
        assert _probe_image_size(webp_src) == (512, 256)
        assert _probe_image_size(p1) == (200, 100)
        assert _probe_image_size(bmp_src) == (1400, 700)
        assert _probe_image_size(gif_src) == (1400, 700)
        r_nopil = stage_images_for_drive_hop(
            cfg, source_paths=[str(jpg_src), str(webp_src)], dest_dir=str(vdir)
        )
        assert r_nopil["mode"] == "multi_copy_no_pillow"
        assert r_nopil["staged_files"][0]["width"] == 640
        assert r_nopil["staged_files"][1]["width"] == 512


def test_null_numeric_args_and_auto_mode_cwd_fallback(tmp_path: Path) -> None:
    valid_root = tmp_path / "valid_root"
    valid_root.mkdir()
    cfg_auto = AppConfig(
        permission_level="auto",
        default_cwd=str(tmp_path / "deleted_dir"),
        allowed_roots=[str(valid_root)],
    )
    assert resolve_and_check_path(None, cfg_auto, must_exist=True, expect_dir=True) == valid_root.resolve()

    cfg = _make_cfg(tmp_path, mode="turbo")
    img = _make_png(tmp_path / "n.png", (300, 200))
    r1 = dispatch_headless_tool(
        "stage_image_for_drive_hop",
        {"source_path": str(img), "dest_dir": str(tmp_path / ".terminal_hub" / "vision"), "max_width": None, "columns": None},
        cfg,
    )
    assert not r1["isError"]
    r2 = dispatch_headless_tool("list_directory", {"path": str(tmp_path), "max_entries": None}, cfg)
    assert not r2["isError"]
    r3 = dispatch_headless_tool(
        "cleanup_staged_images",
        {"dest_dir": str(tmp_path / ".terminal_hub" / "vision"), "older_than_minutes": None},
        cfg,
    )
    assert not r3["isError"]


def test_cli_exec_folder_independence_argv_flags_and_stdio_errors(tmp_path: Path) -> None:
    unrelated = tmp_path / "unrelated_exec_dir"
    unrelated.mkdir()

    # exec in review mode from an arbitrary folder succeeds without depending on config.json's allowed_roots
    p_rev = subprocess.run(
        [sys.executable, str(REPO_ROOT / "cli.py"), "exec", "--mode", "review", "Write-Output 'REV_OK'", "--json"],
        cwd=str(unrelated),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert p_rev.returncode == 0, p_rev.stderr
    assert "REV_OK" in json.loads(p_rev.stdout)["stdout"]

    # exec --argv handles flag tokens like -c without argparse choking
    p_argv = subprocess.run(
        [sys.executable, str(REPO_ROOT / "cli.py"), "exec", "--json", "--argv", sys.executable, "-c", "print('ARGV_FLAG_OK')"],
        cwd=str(unrelated),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert p_argv.returncode == 0, p_argv.stderr
    assert "ARGV_FLAG_OK" in json.loads(p_argv.stdout)["stdout"]

    # exec --script-file missing returns clean JSON error (no traceback)
    p_miss = subprocess.run(
        [sys.executable, str(REPO_ROOT / "cli.py"), "exec", "--script-file", str(tmp_path / "missing.ps1"), "--json"],
        cwd=str(unrelated),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert p_miss.returncode == 1
    assert "Traceback" not in p_miss.stderr
    assert "Script file not found" in json.loads(p_miss.stdout)["error"]

    # stdio JSON-RPC handles invalid params & unknown tool cleanly (-32602)
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": ["bad"]},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "no_such_tool", "arguments": {}}},
    ]
    p_stdio = subprocess.run(
        [sys.executable, str(REPO_ROOT / "cli.py"), "stdio"],
        cwd=str(unrelated),
        input="\n".join(json.dumps(r) for r in reqs) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert p_stdio.returncode == 0
    out = [json.loads(line) for line in p_stdio.stdout.strip().splitlines() if line.strip()]
    assert out[0]["error"]["code"] == -32602
    assert out[1]["error"]["code"] == -32602
    assert out[1]["error"]["message"] == "Unknown tool: no_such_tool"
