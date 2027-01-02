from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QFont, QIcon
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from config import (
    APP_DIR,
    AUDIT_LOG_PATH,
    DEFAULT_ALLOWLIST_PREFIXES,
    DEFAULT_DENYLIST_PATTERNS,
    DEFAULT_READONLY_PREFIXES,
    DEFAULT_RISKY_PATTERNS,
    PERMISSION_DESCRIPTIONS,
    PERMISSION_LABELS,
    PERMISSION_LEVELS,
    AppConfig,
)
from file_queue import FileQueueWatcher
from mcp_registry import ExternalMcpClient, discover_external_mcps
from mcp_server import ApprovalRequest, AuditEvent, McpServerRuntime, PermissionChangeRequest
from policy import evaluate_command
from skill_registry import discover_external_skills, read_skill_content
from tunnel import BACKEND_LABELS, TUNNEL_LOG_PATH, TunnelManager, find_cloudflared, find_ssh

DARK_QSS = """
QMainWindow, QDialog {
    background-color: #0f172a;
    color: #e2e8f0;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 13px;
}
QWidget {
    color: #e2e8f0;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 13px;
}
QLabel, QRadioButton, QCheckBox {
    background-color: transparent;
}
QGroupBox {
    background-color: #1e293b;
    border: 1px solid #334155;
    border-radius: 10px;
    margin-top: 10px;
    padding: 12px;
    font-weight: 600;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 6px;
    color: #93c5fd;
}
QTabWidget::pane {
    border: 1px solid #334155;
    border-radius: 10px;
    background-color: #0f172a;
    padding: 8px;
}
QTabBar::tab {
    background: #1e293b;
    color: #94a3b8;
    padding: 9px 18px;
    margin-right: 4px;
    border-top-left-radius: 8px;
    border-top-right-radius: 8px;
    font-weight: 600;
}
QTabBar::tab:selected {
    background: #2563eb;
    color: #ffffff;
}
QLineEdit, QPlainTextEdit, QListWidget, QComboBox, QSpinBox, QTableWidget {
    background-color: #0b1220;
    border: 1px solid #334155;
    border-radius: 6px;
    color: #e2e8f0;
    padding: 6px;
}
QLineEdit:focus, QPlainTextEdit:focus, QListWidget:focus {
    border-color: #3b82f6;
}
QPushButton {
    background-color: #334155;
    border: 1px solid #475569;
    border-radius: 7px;
    color: #f8fafc;
    padding: 7px 14px;
    font-weight: 600;
}
QPushButton:hover {
    background-color: #475569;
}
QPushButton#primary {
    background-color: #2563eb;
    border-color: #3b82f6;
}
QPushButton#primary:hover {
    background-color: #1d4ed8;
}
QPushButton#danger {
    background-color: #b91c1c;
    border-color: #dc2626;
}
QPushButton#danger:hover {
    background-color: #991b1b;
}
QPushButton#success {
    background-color: #059669;
    border-color: #10b981;
}
QPushButton#success:hover {
    background-color: #047857;
}
QHeaderView::section {
    background-color: #1e293b;
    color: #cbd5e1;
    border: 0;
    border-bottom: 1px solid #334155;
    padding: 6px;
    font-weight: 600;
}
QRadioButton, QCheckBox {
    spacing: 8px;
}
QRadioButton::indicator {
    width: 15px;
    height: 15px;
    border-radius: 8px;
    border: 2px solid #64748b;
    background-color: #0b1220;
}
QRadioButton::indicator:checked {
    border: 2px solid #3b82f6;
    background-color: #3b82f6;
}
QCheckBox::indicator {
    width: 15px;
    height: 15px;
    border-radius: 4px;
    border: 2px solid #64748b;
    background-color: #0b1220;
}
QCheckBox::indicator:checked {
    border: 2px solid #3b82f6;
    background-color: #3b82f6;
}
"""

LEVEL_COLORS = {
    "review": "#38bdf8",
    "auto": "#34d399",
    "turbo": "#f87171",
}

DECISION_COLORS = {
    "ALLOW": "#34d399",
    "ASK_ALLOW": "#60a5fa",
    "ASK_DENY": "#fbbf24",
    "DENY": "#f87171",
}


class UiBridge(QObject):
    audit_received = Signal(object)
    approval_requested = Signal(object)
    perm_change_requested = Signal(object)
    perm_mode_changed = Signal(str)
    whitelist_added = Signal(str)
    server_status = Signal(bool, str)
    tunnel_url_ready = Signal(str)
    tunnel_log = Signal(str)
    tunnel_exited = Signal(int, str)
    fq_status = Signal(bool, str)
    fq_processed = Signal(str, bool)


class ApprovalDialog(QDialog):
    def __init__(self, req: ApprovalRequest, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.req = req
        self.remaining = req.timeout_seconds
        self.setWindowTitle("Terminal MCP Hub — 人工审批确认")
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)
        self.setMinimumWidth(560)

        layout = QVBoxLayout(self)
        title = QLabel("外部 AI 请求执行受控操作，请确认：")
        title.setStyleSheet("font-size:15px;font-weight:700;color:#fbbf24;")
        layout.addWidget(title)

        info = QLabel(
            f"<b>客户端：</b>{req.client}<br>"
            f"<b>工具：</b>{req.tool}<br>"
            f"<b>工作目录：</b>{req.cwd}<br>"
            f"<b>原因：</b>{req.reason}"
        )
        info.setWordWrap(True)
        info.setStyleSheet("background:#1e293b;border:1px solid #334155;border-radius:8px;padding:10px;")
        layout.addWidget(info)

        cmd_box = QPlainTextEdit()
        cmd_box.setReadOnly(True)
        cmd_box.setPlainText(req.command_or_target)
        cmd_box.setMaximumHeight(140)
        cmd_box.setFont(QFont("Consolas", 11))
        layout.addWidget(cmd_box)

        self.timer_label = QLabel()
        self.timer_label.setStyleSheet("color:#94a3b8;font-size:12px;")
        layout.addWidget(self.timer_label)

        btn_row = QHBoxLayout()
        btn_deny = QPushButton("拒绝 (Esc)")
        btn_deny.setObjectName("danger")
        btn_deny.clicked.connect(lambda: self._finish("deny"))

        btn_once = QPushButton("允许一次")
        btn_once.setObjectName("primary")
        btn_once.clicked.connect(lambda: self._finish("allow_once"))

        btn_row.addWidget(btn_deny)
        btn_row.addStretch()

        if req.suggested_prefix:
            btn_wl = QPushButton(f"允许并加入白名单 ({req.suggested_prefix})")
            btn_wl.setObjectName("success")
            btn_wl.clicked.connect(lambda: self._finish("allow_and_whitelist"))
            btn_row.addWidget(btn_wl)

        btn_row.addWidget(btn_once)
        layout.addLayout(btn_row)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._tick()
        self._timer.start(1000)

    def _tick(self) -> None:
        self.timer_label.setText(f"剩余审批时间：{self.remaining} 秒（超时自动拒绝）")
        if self.remaining <= 0:
            self._finish("deny")
            return
        self.remaining -= 1

    def _finish(self, result: str) -> None:
        if self._timer.isActive():
            self._timer.stop()
        self.req.result = result
        self.req.event.set()
        self.accept()

    def reject(self) -> None:
        self._finish("deny")


class PermissionChangeDialog(QDialog):
    def __init__(self, req: PermissionChangeRequest, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.req = req
        self.remaining = req.timeout_seconds
        self.setWindowTitle("Terminal MCP Hub — 权限模式切换请求")
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)
        self.setMinimumWidth(500)

        layout = QVBoxLayout(self)
        cur_label = PERMISSION_LABELS.get(req.current_mode, req.current_mode)
        tgt_label = PERMISSION_LABELS.get(req.target_mode, req.target_mode)
        tgt_color = LEVEL_COLORS.get(req.target_mode, "#fbbf24")

        title = QLabel("AI 客户端请求更改当前权限模式：")
        title.setStyleSheet("font-size:15px;font-weight:700;color:#fbbf24;")
        layout.addWidget(title)

        badge = QLabel(f"{cur_label}  →  <span style='color:{tgt_color};font-weight:800;'>{tgt_label}</span>")
        badge.setStyleSheet("background:#1e293b;border:1px solid #334155;border-radius:8px;padding:12px;font-size:14px;")
        layout.addWidget(badge)

        desc = QLabel(
            f"<b>客户端：</b>{req.client}<br>"
            f"<b>目标模式说明：</b>{PERMISSION_DESCRIPTIONS.get(req.target_mode, '')}<br>"
            f"<b>申请理由：</b>{req.reason}"
        )
        desc.setWordWrap(True)
        desc.setStyleSheet("background:#0b1220;border:1px solid #334155;border-radius:8px;padding:10px;")
        layout.addWidget(desc)

        if req.target_mode == "turbo":
            warn = QLabel("⚠ 警告：「极速 (Turbo)」模式将允许无限制运行命令（除非在安全设置中保留灾难命令拦截）。请仅在你信任当前任务时批准。")
            warn.setWordWrap(True)
            warn.setStyleSheet("color:#fca5a5;background:#450a0a;border:1px solid #dc2626;border-radius:8px;padding:8px;font-size:12px;")
            layout.addWidget(warn)

        self.timer_label = QLabel()
        self.timer_label.setStyleSheet("color:#94a3b8;font-size:12px;")
        layout.addWidget(self.timer_label)

        row = QHBoxLayout()
        btn_deny = QPushButton("拒绝 (Esc)")
        btn_deny.setObjectName("danger")
        btn_deny.clicked.connect(lambda: self._finish(False))
        btn_ok = QPushButton(f"同意切换为 {tgt_label}")
        btn_ok.setObjectName("primary")
        btn_ok.clicked.connect(lambda: self._finish(True))
        row.addWidget(btn_deny)
        row.addStretch()
        row.addWidget(btn_ok)
        layout.addLayout(row)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._tick()
        self._timer.start(1000)

    def _tick(self) -> None:
        self.timer_label.setText(f"剩余确认时间：{self.remaining} 秒（超时自动拒绝）")
        if self.remaining <= 0:
            self._finish(False)
            return
        self.remaining -= 1

    def _finish(self, approved: bool) -> None:
        if self._timer.isActive():
            self._timer.stop()
        self.req.approved = approved
        self.req.event.set()
        self.accept()

    def reject(self) -> None:
        self._finish(False)


class MainWindow(QMainWindow):
    def __init__(self, cfg: AppConfig) -> None:
        super().__init__()
        self.cfg = cfg
        self.audit_events: List[AuditEvent] = []
        self.counts = {"total": 0, "ALLOW": 0, "ASK": 0, "DENY": 0}
        self._current_tunnel_url = ""

        self.setWindowTitle("Terminal MCP Hub — 受控终端 MCP 控制台")
        self.resize(1040, 740)

        self.bridge = UiBridge()
        self.bridge.audit_received.connect(self._on_audit_ui)
        self.bridge.approval_requested.connect(self._on_approval_ui)
        self.bridge.perm_change_requested.connect(self._on_perm_change_ui)
        self.bridge.perm_mode_changed.connect(self._on_perm_mode_changed_ui)
        self.bridge.whitelist_added.connect(self._on_whitelist_add_ui)
        self.bridge.server_status.connect(self._on_server_status_ui)
        self.bridge.tunnel_url_ready.connect(self._on_tunnel_url_ui)
        self.bridge.tunnel_log.connect(self._on_tunnel_log_ui)
        self.bridge.tunnel_exited.connect(self._on_tunnel_exit_ui)
        self.bridge.fq_status.connect(self._on_fq_status_ui)
        self.bridge.fq_processed.connect(self._on_fq_processed_ui)

        self.server = McpServerRuntime(
            cfg=self.cfg,
            on_audit=self.bridge.audit_received.emit,
            on_approval_request=self.bridge.approval_requested.emit,
            on_permission_change_request=self.bridge.perm_change_requested.emit,
            on_permission_changed=self.bridge.perm_mode_changed.emit,
            on_whitelist_add=self.bridge.whitelist_added.emit,
            on_status_change=lambda running, err: self.bridge.server_status.emit(running, err),
        )
        self.tunnel = TunnelManager(
            on_url=self.bridge.tunnel_url_ready.emit,
            on_log=self.bridge.tunnel_log.emit,
            on_exit=self.bridge.tunnel_exited.emit,
        )
        self.file_queue = FileQueueWatcher(
            cfg=self.cfg,
            handle_tool_call=self.server._handle_tool_call,
            on_status=lambda running, info: self.bridge.fq_status.emit(running, info),
            on_processed=lambda desc, ok: self.bridge.fq_processed.emit(desc, ok),
        )

        self._build_ui()
        self._refresh_all_views()

        if self.cfg.auto_start_server:
            QTimer.singleShot(150, self.server.start)
        if self.cfg.file_queue_enabled:
            QTimer.singleShot(250, self.file_queue.start)

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        # Header
        header = QHBoxLayout()
        title_box = QVBoxLayout()
        h_title = QLabel("Terminal MCP Hub")
        h_title.setStyleSheet("font-size:20px;font-weight:800;color:#f8fafc;")
        h_sub = QLabel("Streamable HTTP + OAuth 2.1 + stdio 桥接 | 支持目录/命令白名单、人工审批与审计")
        h_sub.setStyleSheet("font-size:12px;color:#94a3b8;")
        title_box.addWidget(h_title)
        title_box.addWidget(h_sub)
        header.addLayout(title_box)
        header.addStretch()

        self.lbl_level_pill = QLabel()
        self.lbl_level_pill.setAlignment(Qt.AlignCenter)
        header.addWidget(self.lbl_level_pill)

        self.lbl_status_pill = QLabel("● 已停止")
        self.lbl_status_pill.setStyleSheet(
            "background:#1e293b;color:#94a3b8;border:1px solid #334155;border-radius:12px;padding:6px 12px;font-weight:700;"
        )
        header.addWidget(self.lbl_status_pill)

        self.btn_toggle_server = QPushButton("启动服务")
        self.btn_toggle_server.setObjectName("primary")
        self.btn_toggle_server.clicked.connect(self._toggle_server)
        header.addWidget(self.btn_toggle_server)

        root.addLayout(header)

        # Tabs
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_overview_tab(), "总览与接入")
        self.tabs.addTab(self._build_file_queue_tab(), "本地文件队列")
        self.tabs.addTab(self._build_external_hub_tab(), "外部 MCP 与 Skill")
        self.tabs.addTab(self._build_dirs_tab(), "目录白名单")
        self.tabs.addTab(self._build_rules_tab(), "命令白名单与拦截")
        self.tabs.addTab(self._build_audit_tab(), "实时审计日志")
        self.tabs.addTab(self._build_security_tab(), "安全与高级")
        root.addWidget(self.tabs, 1)

    def _build_overview_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)

        # Permission level selector
        g_level = QGroupBox("权限档位（实时生效）")
        gl = QVBoxLayout(g_level)
        self.level_group = QButtonGroup(self)
        self.level_radios = {}
        for level in PERMISSION_LEVELS:
            rb = QRadioButton(f"{PERMISSION_LABELS[level]}  —  {PERMISSION_DESCRIPTIONS[level]}")
            rb.setChecked(self.cfg.permission_level == level)
            self.level_group.addButton(rb)
            self.level_radios[level] = rb
            rb.toggled.connect(lambda checked, lv=level: self._on_level_changed(lv, checked))
            gl.addWidget(rb)
        layout.addWidget(g_level)

        # Stats
        stats_row = QHBoxLayout()
        self.stat_total = self._make_stat_card("总调用", "0", "#e2e8f0")
        self.stat_allow = self._make_stat_card("已放行", "0", "#34d399")
        self.stat_ask = self._make_stat_card("人工审批", "0", "#fbbf24")
        self.stat_deny = self._make_stat_card("已拦截", "0", "#f87171")
        for card in (self.stat_total, self.stat_allow, self.stat_ask, self.stat_deny):
            stats_row.addWidget(card)
        layout.addLayout(stats_row)

        # Gemini HTTPS connection card
        g_gemini = QGroupBox("接入 Gemini 桌面端 / 网页端（HTTPS Streamable HTTP + OAuth 2.1）")
        gg = QFormLayout(g_gemini)

        local_row = QHBoxLayout()
        self.txt_local_url = QLineEdit()
        self.txt_local_url.setReadOnly(True)
        btn_copy_local = QPushButton("复制本地 URL")
        btn_copy_local.clicked.connect(lambda: self._copy_text(self.txt_local_url.text()))
        local_row.addWidget(self.txt_local_url, 1)
        local_row.addWidget(btn_copy_local)
        gg.addRow("本地 MCP URL：", local_row)

        pub_row = QHBoxLayout()
        self.txt_public_url = QLineEdit()
        self.txt_public_url.setReadOnly(True)
        self.txt_public_url.setPlaceholderText("启动隧道后自动生成公网 https://.../mcp")
        self.cmb_tunnel_backend = QComboBox()
        for key, label in BACKEND_LABELS.items():
            self.cmb_tunnel_backend.addItem(label, key)
        idx_tb = self.cmb_tunnel_backend.findData(self.cfg.tunnel_backend)
        if idx_tb >= 0:
            self.cmb_tunnel_backend.setCurrentIndex(idx_tb)
        self.cmb_tunnel_backend.currentIndexChanged.connect(self._on_tunnel_backend_changed)
        btn_copy_pub = QPushButton("复制 HTTPS URL")
        btn_copy_pub.setObjectName("primary")
        btn_copy_pub.clicked.connect(lambda: self._copy_text(self.txt_public_url.text()))
        self.btn_tunnel = QPushButton("启动 Tunnel")
        self.btn_tunnel.clicked.connect(self._toggle_tunnel)
        pub_row.addWidget(self.txt_public_url, 1)
        pub_row.addWidget(self.cmb_tunnel_backend)
        pub_row.addWidget(btn_copy_pub)
        pub_row.addWidget(self.btn_tunnel)
        gg.addRow("公网 HTTPS URL：", pub_row)

        pin_row = QHBoxLayout()
        self.txt_pin = QLineEdit()
        self.txt_pin.setReadOnly(True)
        self.txt_pin.setMaximumWidth(140)
        self.txt_pin.setFont(QFont("Consolas", 13, QFont.Bold))
        self.txt_pin.setAlignment(Qt.AlignCenter)
        btn_copy_pin = QPushButton("复制配对码")
        btn_copy_pin.clicked.connect(lambda: self._copy_text(self.txt_pin.text()))
        btn_rot_pin = QPushButton("刷新配对码")
        btn_rot_pin.clicked.connect(self._rotate_pin)
        pin_hint = QLabel("Gemini 首次 OAuth 授权时在浏览器输入此 6 位配对码。")
        pin_hint.setStyleSheet("color:#94a3b8;font-size:12px;")
        pin_row.addWidget(self.txt_pin)
        pin_row.addWidget(btn_copy_pin)
        pin_row.addWidget(btn_rot_pin)
        pin_row.addWidget(pin_hint, 1)
        gg.addRow("OAuth 配对码：", pin_row)

        self.txt_tunnel_status = QLabel()
        self.txt_tunnel_status.setWordWrap(True)
        self.txt_tunnel_status.setStyleSheet("color:#94a3b8;font-size:12px;")
        gg.addRow("Tunnel 状态：", self.txt_tunnel_status)

        layout.addWidget(g_gemini)

        # Local stdio bridge card
        g_stdio = QGroupBox("接入本地 CLI / IDE（Gemini CLI / Antigravity / Claude Desktop 共享同一策略）")
        gs = QVBoxLayout(g_stdio)
        self.txt_stdio_json = QPlainTextEdit()
        self.txt_stdio_json.setReadOnly(True)
        self.txt_stdio_json.setMinimumHeight(140)
        self.txt_stdio_json.setMaximumHeight(165)
        self.txt_stdio_json.setFont(QFont("Consolas", 10))
        btn_copy_stdio = QPushButton("复制 stdio_bridge JSON 配置")
        btn_copy_stdio.clicked.connect(lambda: self._copy_text(self.txt_stdio_json.toPlainText()))
        gs.addWidget(self.txt_stdio_json)
        row_b = QHBoxLayout()
        row_b.addStretch()
        row_b.addWidget(btn_copy_stdio)
        gs.addLayout(row_b)
        layout.addWidget(g_stdio)

        layout.addStretch()
        return w

    def _make_stat_card(self, label: str, value: str, color: str) -> QGroupBox:
        box = QGroupBox()
        box.setStyleSheet("QGroupBox{margin-top:0px;padding:10px;background:#1e293b;border:1px solid #334155;border-radius:10px;}")
        v = QVBoxLayout(box)
        v.setSpacing(2)
        lbl_v = QLabel(value)
        lbl_v.setObjectName("stat_value")
        lbl_v.setStyleSheet(f"font-size:24px;font-weight:800;color:{color};")
        lbl_t = QLabel(label)
        lbl_t.setStyleSheet("font-size:12px;color:#94a3b8;")
        v.addWidget(lbl_v)
        v.addWidget(lbl_t)
        return box

    def _build_file_queue_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)

        g_ctrl = QGroupBox("纯本地文件队列（专为 Gemini 桌面端「已连接文件夹」设计，零隧道、零公网、不受网络波动影响）")
        vc = QVBoxLayout(g_ctrl)

        dir_row = QHBoxLayout()
        self.txt_fq_dir = QLineEdit(self.cfg.file_queue_dir)
        btn_pick_fq = QPushButton("浏览...")
        btn_pick_fq.clicked.connect(self._pick_fq_dir)
        btn_open_fq = QPushButton("打开队列目录")
        btn_open_fq.clicked.connect(self._open_fq_dir)
        self.btn_toggle_fq = QPushButton("启动队列监听")
        self.btn_toggle_fq.setObjectName("primary")
        self.btn_toggle_fq.clicked.connect(self._toggle_fq)
        dir_row.addWidget(QLabel("队列目录："))
        dir_row.addWidget(self.txt_fq_dir, 1)
        dir_row.addWidget(btn_pick_fq)
        dir_row.addWidget(btn_open_fq)
        dir_row.addWidget(self.btn_toggle_fq)
        vc.addLayout(dir_row)

        opt_row = QHBoxLayout()
        self.chk_fq_auto = QCheckBox("启动时自动开启")
        self.chk_fq_auto.setChecked(self.cfg.file_queue_enabled)
        self.chk_fq_auto.toggled.connect(self._on_fq_auto_toggled)
        self.chk_fq_discover = QCheckBox("自动同时监听全部 Gemini 已连接文件夹（免手动切换目录）")
        self.chk_fq_discover.setChecked(self.cfg.file_queue_auto_discover)
        self.chk_fq_discover.toggled.connect(self._on_fq_discover_toggled)
        self.lbl_fq_status = QLabel("● 未启动")
        self.lbl_fq_status.setStyleSheet("color:#94a3b8;font-weight:700;")
        self.lbl_fq_stats = QLabel("已处理：0")
        self.lbl_fq_stats.setStyleSheet("color:#cbd5e1;")
        btn_fq_test = QPushButton("发送测试请求 (get_environment)")
        btn_fq_test.clicked.connect(self._send_fq_test)
        opt_row.addWidget(self.chk_fq_auto)
        opt_row.addWidget(self.chk_fq_discover)
        opt_row.addStretch()
        opt_row.addWidget(self.lbl_fq_stats)
        opt_row.addWidget(self.lbl_fq_status)
        opt_row.addWidget(btn_fq_test)
        vc.addLayout(opt_row)

        self.lbl_fq_roots = QLabel()
        self.lbl_fq_roots.setWordWrap(True)
        self.lbl_fq_roots.setStyleSheet("color:#94a3b8;font-size:12px;")
        vc.addWidget(self.lbl_fq_roots)
        layout.addWidget(g_ctrl)

        g_prompt = QGroupBox("Gemini 桌面端 Skill（符合 Skill 规范：名称 / 说明 / 指令，支持一键导出 SKILL.md 上传）")
        vp = QVBoxLayout(g_prompt)
        form = QFormLayout()

        name_row = QHBoxLayout()
        self.txt_sk_name = QLineEdit("terminal-mcp-hub")
        self.txt_sk_name.setReadOnly(True)
        btn_cp_name = QPushButton("复制名称")
        btn_cp_name.clicked.connect(lambda: self._copy_text(self.txt_sk_name.text()))
        name_row.addWidget(self.txt_sk_name, 1)
        name_row.addWidget(btn_cp_name)
        form.addRow("名称：", name_row)

        desc_row = QHBoxLayout()
        self.txt_sk_desc = QLineEdit()
        self.txt_sk_desc.setReadOnly(True)
        btn_cp_desc = QPushButton("复制说明")
        btn_cp_desc.clicked.connect(lambda: self._copy_text(self.txt_sk_desc.text()))
        desc_row.addWidget(self.txt_sk_desc, 1)
        desc_row.addWidget(btn_cp_desc)
        form.addRow("说明：", desc_row)
        vp.addLayout(form)

        lbl_inst = QLabel("指令（粘贴到 Gemini「创建 Skill → 指令」；已包含终端、提权、切换权限模式及外部 MCP/Skill 调用）：")
        lbl_inst.setStyleSheet("color:#94a3b8;font-size:12px;")
        vp.addWidget(lbl_inst)

        self.txt_fq_prompt = QPlainTextEdit()
        self.txt_fq_prompt.setReadOnly(True)
        self.txt_fq_prompt.setFont(QFont("Consolas", 10))
        vp.addWidget(self.txt_fq_prompt, 1)

        pr_row = QHBoxLayout()
        btn_export_sk = QPushButton("导出 SKILL.md 文件...")
        btn_export_sk.clicked.connect(self._export_gemini_skill_md)
        btn_copy_md = QPushButton("复制完整 SKILL.md")
        btn_copy_md.clicked.connect(lambda: self._copy_text(self._build_gemini_skill_md()))
        btn_copy_prompt = QPushButton("复制指令")
        btn_copy_prompt.setObjectName("primary")
        btn_copy_prompt.clicked.connect(lambda: self._copy_text(self.txt_fq_prompt.toPlainText()))
        pr_row.addWidget(btn_export_sk)
        pr_row.addWidget(btn_copy_md)
        pr_row.addStretch()
        pr_row.addWidget(btn_copy_prompt)
        vp.addLayout(pr_row)
        layout.addWidget(g_prompt, 1)
        return w

    def _build_gemini_skill_fields(self) -> tuple[str, str, str]:
        qdir = str(self.cfg.effective_queue_dir()).rstrip("\\")
        name = "terminal-mcp-hub"
        desc = (
            "Run host Windows PowerShell commands, scripts, builds, git/network tools, Administrator (UAC) tasks, "
            "external MCP servers/skills, and Google Drive-Hop image staging via Terminal MCP Hub directly inside "
            "the current connected folder — no extra .terminal_hub folder needed."
        )
        instructions = (
            f"Use **Terminal MCP Hub** via its local offline file queue (zero tunnel, zero network, governed by host).\n\n"
            f"## Queue Directory (Zero Extra Folder Needed!)\n"
            f"- **Primary (Preferred)**: Use `<current_connected_folder>\\.terminal_hub` directly inside whatever project folder is already connected to this chat. Do **NOT** ask the user to connect a separate `.terminal_hub` folder!\n"
            f"  - Terminal MCP Hub auto-discovers every Gemini Desktop connected folder, drops `.terminal_hub/.gitignore` (`*`) automatically, and defaults `cwd` to `<current_connected_folder>` when omitted.\n"
            f"- **Fallback**: Only use `{qdir}` if it is already connected and no project folder is connected.\n\n"
            f"## Protocol\n"
            f"1. Write a unique UTF-8 JSON file to `<queue_dir>\\requests\\<unique_id>.json` using `write_to_file`:\n"
            f"   {{\"id\": \"req-<unique_id>\", \"tool\": \"<tool_name>\", \"arguments\": {{...}}}}\n"
            f"2. In the next tool call, read `<queue_dir>\\responses\\<unique_id>.json` (`ok`, `result` or `error`) directly via `view_file` — do NOT run remote/sandbox `sleep` commands (fast commands finish in ~100-350ms and remote `sleep` triggers an unnecessary network approval prompt). For long builds, check `<queue_dir>\\status\\<unique_id>.json`.\n"
            f"3. Always use a new unique `id` per request. Processed requests move to `archive/` automatically.\n\n"
            f"## Available Tools\n"
            f"- `run_command`: Supports `command` (single-line), `script` (multi-line `.ps1`, zero quoting pain), `args` (argv list), `encoding: \"base64\"`, `env_profile` (`msvc_x64`/`cargo`), `session_id` (persistent shell), `cwd` (optional; defaults to current workspace, unrestricted in turbo mode), `timeout_seconds`, and `run_as_admin: true` (Windows UAC).\n"
            f"- `cancel_request`: `{{\"target_id\": \"<req_id>\", \"reset_session\": \"<sid>\"}}` to abort a running command.\n"
            f"- `stage_image_for_drive_hop`: Stage any host image(s) (e.g. from `%TEMP%` or `sandbox-mcp`) onto disk in `<current_connected_folder>\\.terminal_hub\\vision\\` (auto-builds a contact sheet when multiple images are passed) so `client:upload_to_drive` -> `drive:download_file_content` -> sandbox `view_file` can inspect them with real multimodal vision.\n"
            f"- `cleanup_staged_images`: Delete temporary staged images under `.terminal_hub\\vision\\`.\n"
            f"- `list_directory` / `read_file` / `write_file` / `get_environment` / `get_policy_status`\n"
            f"- `request_permission_change`: `{{\"target_mode\": \"review|auto|turbo\", \"reason\": \"<why>\"}}`.\n"
            f"- `list_external_mcps` / `list_external_mcp_tools` / `call_external_mcp_tool` (e.g. `sandbox-mcp`, `gemini-web-mcp`).\n"
            f"- `list_external_skills` / `read_external_skill`.\n\n"
            f"## Guardrails\n"
            f"- If a response returns `blocked: true` or user denies, do not bypass; report the reason and ask the user.\n"
            f"- If responses do not appear after ~3s, ask the user to confirm Terminal MCP Hub (`main.py` or `cli.py watch`) is running."
        )
        return name, desc, instructions

    def _build_gemini_skill_md(self) -> str:
        name, desc, inst = self._build_gemini_skill_fields()
        return f"---\nname: {name}\ndescription: {desc}\n---\n\n{inst}\n"

    def _export_gemini_skill_md(self) -> None:
        default_path = str(self.cfg.effective_queue_dir() / "SKILL.md")
        path, _ = QFileDialog.getSaveFileName(self, "导出 SKILL.md", default_path, "Markdown (*.md);;All Files (*)")
        if not path:
            return
        Path(path).write_text(self._build_gemini_skill_md(), encoding="utf-8")
        self.statusBar().showMessage(f"已导出 SKILL.md：{path}", 3000)

    def _refresh_fq_prompt(self) -> None:
        name, desc, inst = self._build_gemini_skill_fields()
        if hasattr(self, "txt_sk_name"):
            self.txt_sk_name.setText(name)
        if hasattr(self, "txt_sk_desc"):
            self.txt_sk_desc.setText(desc)
        self.txt_fq_prompt.setPlainText(inst)
        self._refresh_fq_roots_label()

    def _pick_fq_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择本地文件队列目录", self.txt_fq_dir.text() or self.cfg.default_cwd)
        if d:
            self.txt_fq_dir.setText(d)
            self.cfg.file_queue_dir = d
            self.cfg.save()
            self._refresh_fq_prompt()
            if self.file_queue.running:
                self.file_queue.stop()
                self.file_queue.start()

    def _open_fq_dir(self) -> None:
        root = self.file_queue.ensure_dirs()
        os.startfile(str(root))

    def _toggle_fq(self) -> None:
        if self.file_queue.running:
            self.file_queue.stop()
        else:
            d = self.txt_fq_dir.text().strip()
            if d:
                self.cfg.file_queue_dir = d
                self.cfg.save()
            self._refresh_fq_prompt()
            self.file_queue.start()

    def _on_fq_auto_toggled(self, checked: bool) -> None:
        self.cfg.file_queue_enabled = checked
        self.cfg.save()

    def _on_fq_discover_toggled(self, checked: bool) -> None:
        self.cfg.file_queue_auto_discover = checked
        self.cfg.save()
        self._refresh_fq_roots_label()

    def _refresh_fq_roots_label(self) -> None:
        if not hasattr(self, "lbl_fq_roots"):
            return
        roots = [str(p) for p in self.file_queue.active_queue_roots()]
        self.lbl_fq_roots.setText(f"当前同时监听的队列目录 ({len(roots)})：" + "  |  ".join(roots))

    def _on_fq_status_ui(self, running: bool, info: str) -> None:
        if running:
            self.lbl_fq_status.setText("● 监听中")
            self.lbl_fq_status.setStyleSheet("color:#34d399;font-weight:700;")
            self.btn_toggle_fq.setText("停止队列监听")
            self.btn_toggle_fq.setObjectName("danger")
        else:
            self.lbl_fq_status.setText("● 已停止" if not info else f"● 错误: {info}")
            self.lbl_fq_status.setStyleSheet("color:#94a3b8;font-weight:700;")
            self.btn_toggle_fq.setText("启动队列监听")
            self.btn_toggle_fq.setObjectName("primary")
        self.btn_toggle_fq.style().unpolish(self.btn_toggle_fq)
        self.btn_toggle_fq.style().polish(self.btn_toggle_fq)
        self._refresh_fq_roots_label()

    def _on_fq_processed_ui(self, desc: str, ok: bool) -> None:
        tag = "成功" if ok else "拦截/失败"
        self.lbl_fq_stats.setText(f"已处理：{self.file_queue.processed_count}（最近：{desc} [{tag}]）")

    def _send_fq_test(self) -> None:
        if not self.file_queue.running:
            self._toggle_fq()
        root = self.file_queue.ensure_dirs()
        import time as _t
        req_id = f"selftest-{int(_t.time() * 1000)}"
        req_path = root / "requests" / f"{req_id}.json"
        req_path.write_text(json.dumps({"id": req_id, "tool": "get_environment", "arguments": {}}, ensure_ascii=False), encoding="utf-8")
        self.statusBar().showMessage(f"已投递测试请求 {req_id}，请查看审计日志或 responses/ 目录", 3500)

    def _build_external_hub_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        splitter = QSplitter(Qt.Vertical)

        # Top: External MCP servers
        g_mcp = QGroupBox("外部 MCP 服务器（自动发现 Antigravity / Gemini CLI / Claude / Cursor 或自定义 JSON/文件夹）")
        vm = QVBoxLayout(g_mcp)
        top_row = QHBoxLayout()
        self.chk_mcp_auto = QCheckBox("自动扫描常见 Agent MCP 配置")
        self.chk_mcp_auto.setChecked(self.cfg.external_mcp_auto_discover)
        self.chk_mcp_auto.toggled.connect(self._on_ext_auto_toggled)
        btn_add_mcp_file = QPushButton("添加 MCP JSON...")
        btn_add_mcp_file.clicked.connect(self._add_ext_mcp_file)
        btn_add_mcp_dir = QPushButton("添加 MCP 文件夹...")
        btn_add_mcp_dir.clicked.connect(self._add_ext_mcp_dir)
        btn_scan_mcp = QPushButton("重新扫描")
        btn_scan_mcp.setObjectName("primary")
        btn_scan_mcp.clicked.connect(self._refresh_external_hub)
        btn_probe_mcp = QPushButton("探测选中 MCP 工具")
        btn_probe_mcp.clicked.connect(self._probe_selected_mcp)
        top_row.addWidget(self.chk_mcp_auto)
        top_row.addStretch()
        top_row.addWidget(btn_add_mcp_file)
        top_row.addWidget(btn_add_mcp_dir)
        top_row.addWidget(btn_scan_mcp)
        top_row.addWidget(btn_probe_mcp)
        vm.addLayout(top_row)

        self.tbl_ext_mcps = QTableWidget(0, 5)
        self.tbl_ext_mcps.setHorizontalHeaderLabels(["启用", "名称", "来源", "传输", "命令/URL（密钥已隐藏）"])
        self.tbl_ext_mcps.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
        self.tbl_ext_mcps.setSelectionBehavior(QTableWidget.SelectRows)
        self.tbl_ext_mcps.setEditTriggers(QTableWidget.NoEditTriggers)
        self.tbl_ext_mcps.itemChanged.connect(self._on_ext_mcp_item_changed)
        vm.addWidget(self.tbl_ext_mcps, 1)
        splitter.addWidget(g_mcp)

        # Bottom: External Skills
        g_sk = QGroupBox("外部 Agent Skill 文件夹（自动发现 SKILL.md，供 Gemini 桌面端按需读取）")
        vs = QVBoxLayout(g_sk)
        sk_row = QHBoxLayout()
        self.chk_sk_auto = QCheckBox("自动扫描常见 Agent Skill 目录")
        self.chk_sk_auto.setChecked(self.cfg.external_skill_auto_discover)
        self.chk_sk_auto.toggled.connect(self._on_ext_auto_toggled)
        btn_add_sk_dir = QPushButton("添加 Skill 文件夹...")
        btn_add_sk_dir.clicked.connect(self._add_ext_skill_dir)
        btn_scan_sk = QPushButton("重新扫描")
        btn_scan_sk.setObjectName("primary")
        btn_scan_sk.clicked.connect(self._refresh_external_hub)
        btn_view_sk = QPushButton("查看选中 SKILL.md")
        btn_view_sk.clicked.connect(self._view_selected_skill)
        sk_row.addWidget(self.chk_sk_auto)
        sk_row.addStretch()
        sk_row.addWidget(btn_add_sk_dir)
        sk_row.addWidget(btn_scan_sk)
        sk_row.addWidget(btn_view_sk)
        vs.addLayout(sk_row)

        self.tbl_ext_skills = QTableWidget(0, 4)
        self.tbl_ext_skills.setHorizontalHeaderLabels(["启用", "Skill 名称", "来源", "说明"])
        self.tbl_ext_skills.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.tbl_ext_skills.setSelectionBehavior(QTableWidget.SelectRows)
        self.tbl_ext_skills.setEditTriggers(QTableWidget.NoEditTriggers)
        self.tbl_ext_skills.itemChanged.connect(self._on_ext_skill_item_changed)
        vs.addWidget(self.tbl_ext_skills, 1)
        splitter.addWidget(g_sk)
        layout.addWidget(splitter, 1)
        return w

    def _on_ext_auto_toggled(self) -> None:
        if hasattr(self, "chk_mcp_auto"):
            self.cfg.external_mcp_auto_discover = self.chk_mcp_auto.isChecked()
        if hasattr(self, "chk_sk_auto"):
            self.cfg.external_skill_auto_discover = self.chk_sk_auto.isChecked()
        self.cfg.save()
        self._refresh_external_hub()

    def _add_ext_mcp_file(self) -> None:
        p, _ = QFileDialog.getOpenFileName(self, "选择 MCP 配置文件", "", "JSON (*.json);;All Files (*)")
        if p and p not in self.cfg.external_mcp_paths:
            self.cfg.external_mcp_paths.append(p)
            self.cfg.save()
            self._refresh_external_hub()

    def _add_ext_mcp_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择包含 MCP JSON 的文件夹", self.cfg.default_cwd)
        if d and d not in self.cfg.external_mcp_paths:
            self.cfg.external_mcp_paths.append(d)
            self.cfg.save()
            self._refresh_external_hub()

    def _add_ext_skill_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择包含 SKILL.md 的文件夹", self.cfg.default_cwd)
        if d and d not in self.cfg.external_skill_dirs:
            self.cfg.external_skill_dirs.append(d)
            self.cfg.save()
            self._refresh_external_hub()

    def _refresh_external_hub(self) -> None:
        if not hasattr(self, "tbl_ext_mcps"):
            return
        self._ext_mcps_cache = discover_external_mcps(self.cfg.external_mcp_paths, self.cfg.external_mcp_auto_discover)
        disabled_mcps = set(self.cfg.disabled_external_mcps)
        self.tbl_ext_mcps.blockSignals(True)
        self.tbl_ext_mcps.setRowCount(0)
        for srv in self._ext_mcps_cache:
            row = self.tbl_ext_mcps.rowCount()
            self.tbl_ext_mcps.insertRow(row)
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            chk.setCheckState(Qt.Unchecked if srv.name in disabled_mcps else Qt.Checked)
            chk.setData(Qt.UserRole, srv.name)
            detail = srv.url if srv.transport == "http" else srv.command
            self.tbl_ext_mcps.setItem(row, 0, chk)
            self.tbl_ext_mcps.setItem(row, 1, QTableWidgetItem(srv.name))
            self.tbl_ext_mcps.setItem(row, 2, QTableWidgetItem(srv.source))
            self.tbl_ext_mcps.setItem(row, 3, QTableWidgetItem(srv.transport))
            self.tbl_ext_mcps.setItem(row, 4, QTableWidgetItem(detail))
        self.tbl_ext_mcps.blockSignals(False)

        self._ext_skills_cache = discover_external_skills(self.cfg.external_skill_dirs, self.cfg.external_skill_auto_discover)
        disabled_set = set(self.cfg.disabled_external_skills)
        self.tbl_ext_skills.blockSignals(True)
        self.tbl_ext_skills.setRowCount(0)
        for sk in self._ext_skills_cache:
            row = self.tbl_ext_skills.rowCount()
            self.tbl_ext_skills.insertRow(row)
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            chk.setCheckState(Qt.Unchecked if sk.name in disabled_set else Qt.Checked)
            chk.setData(Qt.UserRole, sk.name)
            self.tbl_ext_skills.setItem(row, 0, chk)
            self.tbl_ext_skills.setItem(row, 1, QTableWidgetItem(sk.name))
            self.tbl_ext_skills.setItem(row, 2, QTableWidgetItem(sk.source))
            self.tbl_ext_skills.setItem(row, 3, QTableWidgetItem(sk.description[:160]))
        self.tbl_ext_skills.blockSignals(False)

    def _on_ext_mcp_item_changed(self, item: QTableWidgetItem) -> None:
        if item.column() != 0:
            return
        name = item.data(Qt.UserRole)
        if not name:
            return
        if item.checkState() == Qt.Checked:
            self.cfg.disabled_external_mcps = [x for x in self.cfg.disabled_external_mcps if x != name]
        else:
            if name not in self.cfg.disabled_external_mcps:
                self.cfg.disabled_external_mcps.append(name)
        self.cfg.save()

    def _on_ext_skill_item_changed(self, item: QTableWidgetItem) -> None:
        if item.column() != 0:
            return
        name = item.data(Qt.UserRole)
        if not name:
            return
        if item.checkState() == Qt.Checked:
            self.cfg.disabled_external_skills = [x for x in self.cfg.disabled_external_skills if x != name]
        else:
            if name not in self.cfg.disabled_external_skills:
                self.cfg.disabled_external_skills.append(name)
        self.cfg.save()

    def _probe_selected_mcp(self) -> None:
        row = self.tbl_ext_mcps.currentRow()
        if row < 0 or row >= len(getattr(self, "_ext_mcps_cache", [])):
            return
        srv = self._ext_mcps_cache[row]
        try:
            tools = ExternalMcpClient.list_tools(srv, timeout=20.0)
            names = "\n".join(f"- {t.get('name', '?')}: {str(t.get('description', ''))[:90]}" for t in tools[:40]) or "(空)"
            QMessageBox.information(self, f"{srv.name} 工具列表 ({len(tools)})", names)
        except Exception as exc:
            QMessageBox.warning(self, f"探测失败: {srv.name}", str(exc))

    def _view_selected_skill(self) -> None:
        row = self.tbl_ext_skills.currentRow()
        if row < 0 or row >= len(getattr(self, "_ext_skills_cache", [])):
            return
        sk = self._ext_skills_cache[row]
        info = read_skill_content(sk, max_chars=24000)
        dlg = QDialog(self)
        dlg.setWindowTitle(f"SKILL.md — {sk.name}")
        dlg.resize(760, 540)
        v = QVBoxLayout(dlg)
        txt = QPlainTextEdit()
        txt.setReadOnly(True)
        txt.setFont(QFont("Consolas", 10))
        txt.setPlainText(str(info["content"]))
        v.addWidget(txt)
        dlg.exec()

    def _build_dirs_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)

        g_def = QGroupBox("默认工作目录 (CWD)")
        hd = QHBoxLayout(g_def)
        self.txt_default_cwd = QLineEdit()
        btn_pick_def = QPushButton("浏览...")
        btn_pick_def.clicked.connect(self._pick_default_cwd)
        btn_save_def = QPushButton("保存默认目录")
        btn_save_def.setObjectName("primary")
        btn_save_def.clicked.connect(self._save_default_cwd)
        hd.addWidget(self.txt_default_cwd, 1)
        hd.addWidget(btn_pick_def)
        hd.addWidget(btn_save_def)
        layout.addWidget(g_def)

        g_roots = QGroupBox("目录白名单（仅 review / auto 模式生效；极速 Turbo 模式下完全忽略此列表）")
        vr = QVBoxLayout(g_roots)
        self.lst_roots = QListWidget()
        vr.addWidget(self.lst_roots, 1)

        add_row = QHBoxLayout()
        self.txt_new_root = QLineEdit()
        self.txt_new_root.setPlaceholderText("输入目录路径，例如 G:\\OSU")
        btn_browse_root = QPushButton("选择文件夹...")
        btn_browse_root.clicked.connect(self._browse_add_root)
        btn_add_root = QPushButton("添加")
        btn_add_root.setObjectName("primary")
        btn_add_root.clicked.connect(self._add_root)
        btn_del_root = QPushButton("移除选中")
        btn_del_root.setObjectName("danger")
        btn_del_root.clicked.connect(self._remove_root)
        btn_set_def = QPushButton("设为默认 CWD")
        btn_set_def.clicked.connect(self._set_selected_as_default_cwd)
        add_row.addWidget(self.txt_new_root, 1)
        add_row.addWidget(btn_browse_root)
        add_row.addWidget(btn_add_root)
        add_row.addWidget(btn_set_def)
        add_row.addWidget(btn_del_root)
        vr.addLayout(add_row)
        layout.addWidget(g_roots, 1)
        return w

    def _build_rules_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)

        sub = QTabWidget()
        self.lst_ro, ro_tab = self._build_list_editor(
            "只读命令前缀（在「只读」模式下放行，在其他模式也会自动放行）",
            "例如：git status",
            self._on_ro_changed,
            lambda: self._reset_list(self.cfg.readonly_prefixes, DEFAULT_READONLY_PREFIXES, self.lst_ro),
        )
        self.lst_wl, wl_tab = self._build_list_editor(
            "可信开发命令前缀（在「自动 (Auto)」模式下直接放行）",
            "例如：dotnet build",
            self._on_wl_changed,
            lambda: self._reset_list(self.cfg.allowlist_prefixes, DEFAULT_ALLOWLIST_PREFIXES, self.lst_wl),
        )
        self.lst_risky, risky_tab = self._build_list_editor(
            "敏感风险正则（在「自动 (Auto)」模式下会弹窗请求审查）",
            r"例如：\bgit\s+push\b",
            self._on_risky_changed,
            lambda: self._reset_list(self.cfg.risky_patterns, DEFAULT_RISKY_PATTERNS, self.lst_risky),
        )
        self.lst_deny, deny_tab = self._build_list_editor(
            "灾难命令硬拦截正则（审查/自动模式始终拦截；极速模式可选）",
            r"例如：\bformat-volume\b",
            self._on_deny_changed,
            lambda: self._reset_list(self.cfg.denylist_patterns, DEFAULT_DENYLIST_PATTERNS, self.lst_deny),
        )
        sub.addTab(ro_tab, "只读安全命令")
        sub.addTab(wl_tab, "自动信任命令")
        sub.addTab(risky_tab, "敏感审批规则 (正则)")
        sub.addTab(deny_tab, "灾难硬拦截 (正则)")
        layout.addWidget(sub, 1)

        # Rule tester
        g_test = QGroupBox("策略实时测试器（输入任意命令验证当前权限档位会放行、审批还是拦截）")
        ht = QHBoxLayout(g_test)
        self.txt_test_cmd = QLineEdit()
        self.txt_test_cmd.setPlaceholderText("例如：dotnet build renderer\\OsuReplayRenderer\\OsuReplayRenderer.csproj")
        self.txt_test_cwd = QLineEdit()
        self.txt_test_cwd.setMaximumWidth(200)
        self.txt_test_cwd.setPlaceholderText("CWD（留空用默认）")
        btn_test = QPushButton("测试")
        btn_test.setObjectName("primary")
        btn_test.clicked.connect(self._test_policy)
        ht.addWidget(self.txt_test_cmd, 1)
        ht.addWidget(self.txt_test_cwd)
        ht.addWidget(btn_test)
        vt = QVBoxLayout()
        vt.addLayout(ht)
        self.lbl_test_result = QLabel("输入命令并点击「测试」查看判定结果。")
        self.lbl_test_result.setWordWrap(True)
        self.lbl_test_result.setStyleSheet("color:#94a3b8;padding:4px 2px;")
        vt.addWidget(self.lbl_test_result)
        g_test.setLayout(vt)
        layout.addWidget(g_test)
        return w

    def _build_list_editor(self, hint: str, placeholder: str, on_change, on_reset):
        tab = QWidget()
        v = QVBoxLayout(tab)
        lbl = QLabel(hint)
        lbl.setStyleSheet("color:#94a3b8;font-size:12px;")
        v.addWidget(lbl)
        lst = QListWidget()
        lst.setFont(QFont("Consolas", 10))
        v.addWidget(lst, 1)
        row = QHBoxLayout()
        inp = QLineEdit()
        inp.setPlaceholderText(placeholder)
        btn_add = QPushButton("添加")
        btn_add.setObjectName("primary")

        def _do_add():
            val = inp.text().strip()
            if not val:
                return
            lst.addItem(val)
            inp.clear()
            on_change()

        def _do_del():
            for item in lst.selectedItems():
                lst.takeItem(lst.row(item))
            on_change()

        btn_add.clicked.connect(_do_add)
        inp.returnPressed.connect(_do_add)
        btn_del = QPushButton("删除选中")
        btn_del.setObjectName("danger")
        btn_del.clicked.connect(_do_del)
        btn_rst = QPushButton("恢复默认")
        btn_rst.clicked.connect(on_reset)
        row.addWidget(inp, 1)
        row.addWidget(btn_add)
        row.addWidget(btn_del)
        row.addWidget(btn_rst)
        v.addLayout(row)
        return lst, tab

    def _build_audit_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)

        top = QHBoxLayout()
        top.addWidget(QLabel("筛选决策："))
        self.cmb_filter = QComboBox()
        self.cmb_filter.addItems(["全部", "ALLOW", "ASK_ALLOW", "ASK_DENY", "DENY"])
        self.cmb_filter.currentTextChanged.connect(self._rebuild_audit_table)
        top.addWidget(self.cmb_filter)
        top.addStretch()
        btn_open_log = QPushButton("打开 audit.log")
        btn_open_log.clicked.connect(self._open_audit_log)
        btn_clear = QPushButton("清空界面列表")
        btn_clear.clicked.connect(self._clear_audit_view)
        top.addWidget(btn_open_log)
        top.addWidget(btn_clear)
        layout.addLayout(top)

        splitter = QSplitter(Qt.Vertical)
        self.tbl_audit = QTableWidget(0, 7)
        self.tbl_audit.setHorizontalHeaderLabels(["时间", "客户端", "工具", "决策", "退出码", "耗时(ms)", "命令/目标"])
        self.tbl_audit.horizontalHeader().setSectionResizeMode(6, QHeaderView.Stretch)
        self.tbl_audit.setSelectionBehavior(QTableWidget.SelectRows)
        self.tbl_audit.setEditTriggers(QTableWidget.NoEditTriggers)
        self.tbl_audit.itemSelectionChanged.connect(self._on_audit_selected)
        splitter.addWidget(self.tbl_audit)

        self.txt_audit_detail = QPlainTextEdit()
        self.txt_audit_detail.setReadOnly(True)
        self.txt_audit_detail.setFont(QFont("Consolas", 10))
        self.txt_audit_detail.setPlaceholderText("点击上方任意审计记录查看完整命令、原因与输出...")
        splitter.addWidget(self.txt_audit_detail)
        splitter.setSizes([340, 180])
        layout.addWidget(splitter, 1)
        return w

    def _build_security_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)

        g_net = QGroupBox("监听与认证设置（修改后点击「保存并重启服务」）")
        fn = QFormLayout(g_net)

        self.txt_host = QLineEdit(self.cfg.host)
        fn.addRow("监听地址：", self.txt_host)

        self.spn_port = QSpinBox()
        self.spn_port.setRange(1024, 65535)
        self.spn_port.setValue(self.cfg.port)
        fn.addRow("监听端口：", self.spn_port)

        self.cmb_auth = QComboBox()
        self.cmb_auth.addItem("OAuth 2.1 + Bearer Token（推荐，适配 Gemini 自定义应用）", "oauth_and_token")
        self.cmb_auth.addItem("仅静态 Bearer Token / X-API-Key", "token_only")
        self.cmb_auth.addItem("仅本地 127.0.0.1 免认证（禁止经 Tunnel 暴露）", "localhost_no_auth")
        idx = self.cmb_auth.findData(self.cfg.auth_mode)
        if idx >= 0:
            self.cmb_auth.setCurrentIndex(idx)
        fn.addRow("认证模式：", self.cmb_auth)

        tok_row = QHBoxLayout()
        self.txt_token = QLineEdit(self.cfg.bearer_token)
        self.txt_token.setReadOnly(True)
        self.txt_token.setEchoMode(QLineEdit.PasswordEchoOnEdit)
        btn_show_tok = QPushButton("显隐")
        btn_show_tok.setCheckable(True)
        btn_show_tok.toggled.connect(
            lambda on: self.txt_token.setEchoMode(QLineEdit.Normal if on else QLineEdit.Password)
        )
        self.txt_token.setEchoMode(QLineEdit.Password)
        btn_copy_tok = QPushButton("复制")
        btn_copy_tok.clicked.connect(lambda: self._copy_text(self.cfg.bearer_token))
        btn_rot_tok = QPushButton("重置 Token")
        btn_rot_tok.clicked.connect(self._rotate_token)
        btn_revoke = QPushButton("吊销全部 OAuth 会话")
        btn_revoke.setObjectName("danger")
        btn_revoke.clicked.connect(self._revoke_oauth)
        tok_row.addWidget(self.txt_token, 1)
        tok_row.addWidget(btn_show_tok)
        tok_row.addWidget(btn_copy_tok)
        tok_row.addWidget(btn_rot_tok)
        tok_row.addWidget(btn_revoke)
        fn.addRow("Bearer Token：", tok_row)

        self.chk_local_tls = QCheckBox("启用本地自签名 HTTPS（本地测试用；Cloudflare Tunnel 模式下通常不需要）")
        self.chk_local_tls.setChecked(self.cfg.use_local_tls)
        fn.addRow("", self.chk_local_tls)

        self.chk_secret_path = QCheckBox("允许通过 /mcp/<BearerToken> 秘密路径认证（仅当客户端无法填 Header 且不支持 OAuth 时开启）")
        self.chk_secret_path.setChecked(self.cfg.allow_secret_path)
        fn.addRow("", self.chk_secret_path)

        self.chk_autostart = QCheckBox("启动 GUI 时自动启动 MCP 服务")
        self.chk_autostart.setChecked(self.cfg.auto_start_server)
        fn.addRow("", self.chk_autostart)

        self.txt_cf_path = QLineEdit(self.cfg.cloudflared_path)
        self.txt_cf_path.setPlaceholderText("留空则自动从 PATH 或默认目录查找 cloudflared.exe")
        btn_cf = QPushButton("浏览...")
        btn_cf.clicked.connect(self._pick_cloudflared)
        cf_row = QHBoxLayout()
        cf_row.addWidget(self.txt_cf_path, 1)
        cf_row.addWidget(btn_cf)
        fn.addRow("cloudflared 路径：", cf_row)

        self.txt_cf_token = QLineEdit(self.cfg.cloudflare_tunnel_token)
        self.txt_cf_token.setEchoMode(QLineEdit.Password)
        self.txt_cf_token.setPlaceholderText("仅在「Cloudflare Named Tunnel」模式需要")
        fn.addRow("CF Tunnel Token：", self.txt_cf_token)

        self.txt_manual_url = QLineEdit(self.cfg.manual_public_url)
        self.txt_manual_url.setPlaceholderText("例如 https://mcp.yourdomain.com（Named Tunnel 固定域名）")
        fn.addRow("固定公网域名：", self.txt_manual_url)
        layout.addWidget(g_net)

        g_pol = QGroupBox("细粒度权限选项与限制")
        fp = QFormLayout(g_pol)
        self.chk_allow_perm_req = QCheckBox("允许 AI 客户端通过 request_permission_change 弹窗请求切换权限模式")
        self.chk_allow_perm_req.setChecked(self.cfg.allow_permission_change_requests)
        fp.addRow("", self.chk_allow_perm_req)

        self.chk_chaining = QCheckBox("在「自动 (Auto)」模式下允许管道/分号/子表达式（;, |, &&, $()）")
        self.chk_chaining.setChecked(self.cfg.allow_shell_chaining_in_auto)
        fp.addRow("", self.chk_chaining)

        self.chk_turbo_deny = QCheckBox("在「极速 (Turbo)」模式下仍保留灾难命令硬拦截（默认关闭，真正无限制）")
        self.chk_turbo_deny.setChecked(self.cfg.turbo_enforce_denylist)
        fp.addRow("", self.chk_turbo_deny)

        self.chk_turbo_dirs = QCheckBox("极速 (Turbo) 模式下已永久关闭目录白名单限制（任意路径直接可用）")
        self.chk_turbo_dirs.setChecked(False)
        self.chk_turbo_dirs.setEnabled(False)
        fp.addRow("", self.chk_turbo_dirs)

        self.spn_cmd_timeout = QSpinBox()
        self.spn_cmd_timeout.setRange(5, 600)
        self.spn_cmd_timeout.setValue(self.cfg.command_timeout_seconds)
        fp.addRow("命令超时 (秒)：", self.spn_cmd_timeout)

        self.spn_ask_timeout = QSpinBox()
        self.spn_ask_timeout.setRange(10, 300)
        self.spn_ask_timeout.setValue(self.cfg.approval_timeout_seconds)
        fp.addRow("审批超时 (秒)：", self.spn_ask_timeout)

        self.spn_max_out = QSpinBox()
        self.spn_max_out.setRange(2000, 200000)
        self.spn_max_out.setSingleStep(2000)
        self.spn_max_out.setValue(self.cfg.max_output_chars)
        fp.addRow("单次输出上限 (字符)：", self.spn_max_out)
        layout.addWidget(g_pol)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        btn_save = QPushButton("保存并重启服务")
        btn_save.setObjectName("primary")
        btn_save.clicked.connect(self._save_security_and_restart)
        btn_row.addWidget(btn_save)
        layout.addLayout(btn_row)
        layout.addStretch()
        return w

    # --- Actions & View Updates ---

    def _refresh_all_views(self) -> None:
        self._update_level_pill()
        self.txt_local_url.setText(f"{self.server.local_base_url()}/mcp")
        self.txt_pin.setText(self.cfg.pairing_pin)
        self.txt_default_cwd.setText(self.cfg.default_cwd)

        self.lst_roots.clear()
        self.lst_roots.addItems(self.cfg.allowed_roots)

        self.lst_ro.clear()
        self.lst_ro.addItems(self.cfg.readonly_prefixes)

        self.lst_wl.clear()
        self.lst_wl.addItems(self.cfg.allowlist_prefixes)

        self.lst_risky.clear()
        self.lst_risky.addItems(self.cfg.risky_patterns)

        self.lst_deny.clear()
        self.lst_deny.addItems(self.cfg.denylist_patterns)

        backend = self.cfg.tunnel_backend
        if self.tunnel.running and self._current_tunnel_url:
            self.txt_tunnel_status.setText(f"已连接：{self._current_tunnel_url}")
        elif backend in ("localhost_run", "pinggy"):
            ssh_exe = find_ssh()
            if ssh_exe:
                self.txt_tunnel_status.setText(f"已检测到系统 SSH：{ssh_exe}（点击「启动 Tunnel」生成公网 HTTPS URL）")
            else:
                self.txt_tunnel_status.setText("未检测到 ssh.exe，请启用 Windows OpenSSH Client 或切换到 Cloudflare。")
        else:
            cf = find_cloudflared(self.cfg.cloudflared_path)
            if cf:
                self.txt_tunnel_status.setText(f"已检测到 cloudflared：{cf}（若遇 HTTP 429 限流可改选 localhost.run SSH）")
            else:
                self.txt_tunnel_status.setText(
                    "未检测到 cloudflared。可直接改选 localhost.run (SSH)，或运行 winget install --id Cloudflare.cloudflared -e"
                )

        py_exe = sys.executable.replace("pythonw.exe", "python.exe")
        bridge_path = str(APP_DIR / "stdio_bridge.py")
        stdio_cfg = {
            "mcpServers": {
                "terminal-mcp-hub": {
                    "command": py_exe,
                    "args": [bridge_path],
                }
            }
        }
        self.txt_stdio_json.setPlainText(json.dumps(stdio_cfg, ensure_ascii=False, indent=2))
        if hasattr(self, "txt_fq_prompt"):
            self._refresh_fq_prompt()
        self._refresh_external_hub()

    def _update_level_pill(self) -> None:
        lv = self.cfg.permission_level
        col = LEVEL_COLORS.get(lv, "#94a3b8")
        self.lbl_level_pill.setText(f"权限：{PERMISSION_LABELS.get(lv, lv)}")
        self.lbl_level_pill.setStyleSheet(
            f"background:#1e293b;color:{col};border:1px solid {col};border-radius:12px;padding:6px 12px;font-weight:700;"
        )

    def _on_level_changed(self, level: str, checked: bool) -> None:
        if not checked:
            return
        self.cfg.permission_level = level
        self.cfg.save()
        self._update_level_pill()

    def _toggle_server(self) -> None:
        if self.server.running:
            self.server.stop()
        else:
            self.server.start()

    def _on_server_status_ui(self, running: bool, err: str) -> None:
        if running:
            self.lbl_status_pill.setText(f"● 运行中 ({self.cfg.port})")
            self.lbl_status_pill.setStyleSheet(
                "background:#064e3b;color:#34d399;border:1px solid #10b981;border-radius:12px;padding:6px 12px;font-weight:700;"
            )
            self.btn_toggle_server.setText("停止服务")
            self.btn_toggle_server.setObjectName("danger")
            self.btn_toggle_server.style().unpolish(self.btn_toggle_server)
            self.btn_toggle_server.style().polish(self.btn_toggle_server)
        else:
            label = f"● 已停止" if not err else f"● 错误"
            self.lbl_status_pill.setText(label)
            self.lbl_status_pill.setStyleSheet(
                "background:#1e293b;color:#94a3b8;border:1px solid #334155;border-radius:12px;padding:6px 12px;font-weight:700;"
            )
            self.btn_toggle_server.setText("启动服务")
            self.btn_toggle_server.setObjectName("primary")
            self.btn_toggle_server.style().unpolish(self.btn_toggle_server)
            self.btn_toggle_server.style().polish(self.btn_toggle_server)
            if err:
                QMessageBox.warning(self, "服务异常", f"MCP 服务启动或运行出错：\n{err}")
        self.txt_local_url.setText(f"{self.server.local_base_url()}/mcp")

    def _on_tunnel_backend_changed(self) -> None:
        key = str(self.cmb_tunnel_backend.currentData())
        self.cfg.tunnel_backend = key
        self.cfg.save()
        if not self.tunnel.running:
            self._refresh_all_views()

    def _toggle_tunnel(self) -> None:
        if self.tunnel.running:
            self.tunnel.stop()
            self.server.public_base_url = ""
            self._current_tunnel_url = ""
            self.txt_public_url.clear()
            self.btn_tunnel.setText("启动 Tunnel")
            self._refresh_all_views()
            return
        if not self.server.running:
            self.server.start()
        backend = str(self.cmb_tunnel_backend.currentData())
        try:
            self.tunnel.start(
                self.server.local_base_url(),
                backend=backend,
                custom_cloudflared_path=self.cfg.cloudflared_path,
                cloudflare_token=self.cfg.cloudflare_tunnel_token,
                manual_public_url=self.cfg.manual_public_url,
            )
            self.btn_tunnel.setText("停止 Tunnel")
            self.txt_tunnel_status.setText(f"正在通过 {BACKEND_LABELS.get(backend, backend)} 创建公网 HTTPS 隧道，请稍候几秒...")
        except Exception as exc:
            QMessageBox.warning(self, "无法启动 Tunnel", str(exc))

    def _on_tunnel_url_ui(self, url: str) -> None:
        self._current_tunnel_url = url
        self.server.public_base_url = url
        full = f"{url.rstrip('/')}/mcp"
        self.txt_public_url.setText(full)
        self.txt_tunnel_status.setText(f"已就绪！请将上方 HTTPS URL 填入 Gemini「连接到 MCP 服务器」。")

    def _on_tunnel_log_ui(self, line: str) -> None:
        if not self._current_tunnel_url and any(k in line.lower() for k in ("err", "failed", "429")):
            self.txt_tunnel_status.setText(line[:200])

    def _on_tunnel_exit_ui(self, code: int, err_msg: str) -> None:
        self.server.public_base_url = ""
        self._current_tunnel_url = ""
        self.btn_tunnel.setText("启动 Tunnel")
        if err_msg:
            self.txt_tunnel_status.setText(f"Tunnel 已退出 (code {code})：{err_msg}（详见 tunnel.log）")
        else:
            self.txt_tunnel_status.setText(f"Tunnel 已退出 (exit code {code})。")

    def _copy_text(self, text: str) -> None:
        if not text:
            return
        QApplication.clipboard().setText(text)
        self.statusBar().showMessage("已复制到剪贴板", 2000)

    def _rotate_pin(self) -> None:
        pin = self.cfg.rotate_pairing_pin()
        self.txt_pin.setText(pin)
        self.statusBar().showMessage("已生成新的 6 位配对码", 2500)

    def _rotate_token(self) -> None:
        tok = self.cfg.rotate_bearer_token()
        self.txt_token.setText(tok)
        self.statusBar().showMessage("已重置 Bearer Token，请同步更新客户端配置", 3000)

    def _revoke_oauth(self) -> None:
        n = self.server.oauth_store.revoke_all()
        QMessageBox.information(self, "已吊销", f"已吊销 {n} 个活跃的 OAuth 会话。")

    # Directory tab actions
    def _pick_default_cwd(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择默认工作目录", self.txt_default_cwd.text())
        if d:
            self.txt_default_cwd.setText(d)

    def _save_default_cwd(self) -> None:
        d = self.txt_default_cwd.text().strip()
        if not d:
            return
        self.cfg.default_cwd = d
        self.cfg.save()
        self.statusBar().showMessage(f"默认 CWD 已更新：{d}", 2500)

    def _browse_add_root(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择要加入白名单的目录", self.cfg.default_cwd)
        if d:
            self.txt_new_root.setText(d)

    def _add_root(self) -> None:
        d = self.txt_new_root.text().strip()
        if not d:
            return
        if d not in self.cfg.allowed_roots:
            self.cfg.allowed_roots.append(d)
            self.cfg.save()
            self.lst_roots.addItem(d)
        self.txt_new_root.clear()

    def _remove_root(self) -> None:
        for item in self.lst_roots.selectedItems():
            val = item.text()
            if val in self.cfg.allowed_roots:
                self.cfg.allowed_roots.remove(val)
            self.lst_roots.takeItem(self.lst_roots.row(item))
        self.cfg.save()

    def _set_selected_as_default_cwd(self) -> None:
        items = self.lst_roots.selectedItems()
        if not items:
            return
        val = items[0].text()
        self.cfg.default_cwd = val
        self.cfg.save()
        self.txt_default_cwd.setText(val)

    # Rules tab actions
    def _list_values(self, lst: QListWidget) -> List[str]:
        return [lst.item(i).text().strip() for i in range(lst.count()) if lst.item(i).text().strip()]

    def _on_ro_changed(self) -> None:
        self.cfg.readonly_prefixes = self._list_values(self.lst_ro)
        self.cfg.save()

    def _on_wl_changed(self) -> None:
        self.cfg.allowlist_prefixes = self._list_values(self.lst_wl)
        self.cfg.save()

    def _on_risky_changed(self) -> None:
        self.cfg.risky_patterns = self._list_values(self.lst_risky)
        self.cfg.save()

    def _on_deny_changed(self) -> None:
        self.cfg.denylist_patterns = self._list_values(self.lst_deny)
        self.cfg.save()

    def _reset_list(self, target_attr_list: List[str], defaults: List[str], lst: QListWidget) -> None:
        target_attr_list[:] = list(defaults)
        lst.clear()
        lst.addItems(defaults)
        self.cfg.save()

    def _on_whitelist_add_ui(self, prefix: str) -> None:
        if prefix and prefix not in self.cfg.allowlist_prefixes:
            self.cfg.allowlist_prefixes.append(prefix)
            self.cfg.save()
            self.lst_wl.addItem(prefix)
            self.statusBar().showMessage(f"已将 '{prefix}' 加入允许白名单", 3000)

    def _test_policy(self) -> None:
        cmd = self.txt_test_cmd.text().strip()
        cwd = self.txt_test_cwd.text().strip() or str(self.cfg.effective_default_cwd())
        dec = evaluate_command(cmd, cwd, self.cfg)
        col = DECISION_COLORS.get(dec.action, "#fbbf24")
        extra = f" | 匹配规则：{dec.matched_rule}" if dec.matched_rule else ""
        self.lbl_test_result.setText(f"[{dec.action}] {dec.reason}{extra}")
        self.lbl_test_result.setStyleSheet(f"color:{col};font-weight:700;padding:4px 2px;")

    # Audit tab actions
    def _on_audit_ui(self, ev: AuditEvent) -> None:
        self.audit_events.append(ev)
        self.counts["total"] += 1
        if ev.decision == "ALLOW":
            self.counts["ALLOW"] += 1
        elif ev.decision.startswith("ASK_"):
            self.counts["ASK"] += 1
        else:
            self.counts["DENY"] += 1
        self.stat_total.findChild(QLabel, "stat_value").setText(str(self.counts["total"]))
        self.stat_allow.findChild(QLabel, "stat_value").setText(str(self.counts["ALLOW"]))
        self.stat_ask.findChild(QLabel, "stat_value").setText(str(self.counts["ASK"]))
        self.stat_deny.findChild(QLabel, "stat_value").setText(str(self.counts["DENY"]))

        flt = self.cmb_filter.currentText()
        if flt == "全部" or flt == ev.decision:
            self._append_audit_row(ev)

    def _append_audit_row(self, ev: AuditEvent) -> None:
        row = self.tbl_audit.rowCount()
        self.tbl_audit.insertRow(row)
        vals = [
            ev.timestamp,
            ev.client,
            ev.tool,
            ev.decision,
            "" if ev.exit_code is None else str(ev.exit_code),
            str(ev.elapsed_ms),
            ev.command_or_target.replace("\n", " "),
        ]
        for col, text in enumerate(vals):
            item = QTableWidgetItem(text)
            item.setData(Qt.UserRole, ev)
            if col == 3:
                item.setForeground(QColor(DECISION_COLORS.get(ev.decision, "#e2e8f0")))
            self.tbl_audit.setItem(row, col, item)
        self.tbl_audit.scrollToBottom()

    def _rebuild_audit_table(self) -> None:
        self.tbl_audit.setRowCount(0)
        flt = self.cmb_filter.currentText()
        for ev in self.audit_events:
            if flt == "全部" or flt == ev.decision:
                self._append_audit_row(ev)

    def _on_audit_selected(self) -> None:
        items = self.tbl_audit.selectedItems()
        if not items:
            return
        ev: AuditEvent = items[0].data(Qt.UserRole)
        detail = (
            f"时间：{ev.timestamp}\n"
            f"客户端：{ev.client}\n"
            f"工具：{ev.tool}  |  决策：{ev.decision}  |  退出码：{ev.exit_code}  |  耗时：{ev.elapsed_ms} ms\n"
            f"工作目录：{ev.cwd}\n"
            f"原因：{ev.reason}\n"
            f"--- 命令 / 目标 ---\n{ev.command_or_target}\n"
        )
        if ev.stdout:
            detail += f"\n--- STDOUT ---\n{ev.stdout}\n"
        if ev.stderr:
            detail += f"\n--- STDERR ---\n{ev.stderr}\n"
        self.txt_audit_detail.setPlainText(detail)

    def _clear_audit_view(self) -> None:
        self.audit_events.clear()
        self.tbl_audit.setRowCount(0)
        self.txt_audit_detail.clear()

    def _open_audit_log(self) -> None:
        if not AUDIT_LOG_PATH.exists():
            AUDIT_LOG_PATH.write_text("", encoding="utf-8")
        os.startfile(str(AUDIT_LOG_PATH))

    # Approval popups
    def _on_approval_ui(self, req: ApprovalRequest) -> None:
        dlg = ApprovalDialog(req, parent=self)
        dlg.exec()

    def _on_perm_change_ui(self, req: PermissionChangeRequest) -> None:
        dlg = PermissionChangeDialog(req, parent=self)
        dlg.exec()

    def _on_perm_mode_changed_ui(self, new_mode: str) -> None:
        rb = self.level_radios.get(new_mode)
        if rb and not rb.isChecked():
            rb.setChecked(True)
        self._update_level_pill()
        self.statusBar().showMessage(f"权限模式已切换为：{PERMISSION_LABELS.get(new_mode, new_mode)}", 3500)

    # Security tab actions
    def _pick_cloudflared(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "选择 cloudflared.exe", "", "Executable (*.exe);;All Files (*)")
        if path:
            self.txt_cf_path.setText(path)

    def _save_security_and_restart(self) -> None:
        self.cfg.host = self.txt_host.text().strip() or "127.0.0.1"
        self.cfg.port = int(self.spn_port.value())
        self.cfg.auth_mode = str(self.cmb_auth.currentData())
        self.cfg.use_local_tls = self.chk_local_tls.isChecked()
        self.cfg.allow_secret_path = self.chk_secret_path.isChecked()
        self.cfg.auto_start_server = self.chk_autostart.isChecked()
        self.cfg.cloudflared_path = self.txt_cf_path.text().strip()
        self.cfg.cloudflare_tunnel_token = self.txt_cf_token.text().strip()
        self.cfg.manual_public_url = self.txt_manual_url.text().strip()
        self.cfg.allow_permission_change_requests = self.chk_allow_perm_req.isChecked()
        self.cfg.allow_shell_chaining_in_auto = self.chk_chaining.isChecked()
        self.cfg.turbo_enforce_denylist = self.chk_turbo_deny.isChecked()
        self.cfg.turbo_restrict_dirs = False
        self.cfg.command_timeout_seconds = int(self.spn_cmd_timeout.value())
        self.cfg.approval_timeout_seconds = int(self.spn_ask_timeout.value())
        self.cfg.max_output_chars = int(self.spn_max_out.value())
        self.cfg.save()

        self.server.stop()
        self.server.start()
        self._refresh_all_views()
        self.statusBar().showMessage("配置已保存并重启 MCP 服务", 3000)

    def closeEvent(self, event) -> None:
        self.file_queue.stop()
        self.tunnel.stop()
        self.server.stop()
        super().closeEvent(event)


def run_gui() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("Terminal MCP Hub")
    app.setStyleSheet(DARK_QSS)
    cfg = AppConfig.load()
    win = MainWindow(cfg)
    win.show()
    return app.exec()
