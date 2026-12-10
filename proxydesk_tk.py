"""ProxyDesk v1.5 —— 单文件 Tkinter 版代理池管理工具

外观规范：
- 窗口居中，底色 #F7F8FA；内容放在白色圆角卡片里（8px 圆角、1px #E5E7EB 描边）；
- 顶部标题栏 56px：左标题 16px 半粗，右侧主按钮（#2563EB 底、白字、6px 圆角、32px 高）；
- 左侧导航 200px（项高 40px，选中 #EEF2FF 底 + 左侧 3px #2563EB 竖条）；
- 内容区 24px 内边距；底部状态栏 28px（12px 灰字）；
- 字体 Microsoft YaHei UI / PingFang SC；标题 16px、正文 13px、辅助 12px #6B7280；
- 悬停 #F3F4F6，按钮 cursor="hand2"，缩放用 grid weight 自适应，间距取 8/16/24/32 倍数。

代码约定：单文件、面向对象；ttk.Style(theme_use("clam")) 统一配置；颜色尺寸为顶部常量；
关键逻辑写中文注释。仅使用标准库，直接 `python proxydesk_tk.py` 即可运行。
"""

from __future__ import annotations

import argparse
import math
import queue
import re
import socket
import sqlite3
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from tkinter import ttk
from typing import Callable, Optional
from urllib import request as urlrequest

# ============================ 设计常量 ============================

COLOR_BG = "#F7F8FA"
COLOR_CARD = "#FFFFFF"
COLOR_BORDER = "#E5E7EB"
COLOR_PRIMARY = "#2563EB"
COLOR_PRIMARY_HOVER = "#1D4ED8"
COLOR_TEXT = "#111827"
COLOR_MUTED = "#6B7280"
COLOR_HOVER = "#F3F4F6"
COLOR_SELECTED = "#EEF2FF"
COLOR_OK = "#059669"
COLOR_WARN = "#D97706"
COLOR_BAD = "#DC2626"
COLOR_TABLE_HEAD = "#F9FAFB"

TOPBAR_HEIGHT = 56
NAV_WIDTH = 200
NAV_ITEM_HEIGHT = 40
STATUS_HEIGHT = 28
CARD_RADIUS = 8
BUTTON_RADIUS = 6
BUTTON_HEIGHT = 32
BUTTON_WIDTH = 96
SPACE_XS = 8
SPACE_S = 16
SPACE_M = 24
SPACE_L = 32
WINDOW_MIN_WIDTH = 1080
WINDOW_MIN_HEIGHT = 640
WINDOW_WIDTH = 1280
WINDOW_HEIGHT = 760

FONT_CANDIDATES = ("Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC",
                   "Noto Sans CJK SC", "Segoe UI")
SIZE_TITLE = -16
SIZE_BODY = -13
SIZE_SMALL = -12

DEFAULT_VALIDATION_URL = "http://httpbin.org/ip"
DEFAULT_TIMEOUT = 8.0
DEFAULT_CONCURRENCY = 16
APP_TITLE = "ProxyDesk 代理池"
APP_VERSION = "v1.5"
DB_FILENAME = "proxydesk_v15.db"

IP_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
LINE_RE = re.compile(
    r"^(?:(?P<proto>https?|socks4|socks5)://)?"
    r"(?:[^/@]+@)?"
    r"(?P<host>[A-Za-z0-9.\-]+)"
    r":(?P<port>\d{1,5})$"
)


# ============================ 数据与存储 ============================

@dataclass
class ProxyRow:
    host: str
    port: int
    protocol: str
    enabled: bool = True
    state: str = "待检测"
    response_ms: Optional[int] = None
    country: str = "-"
    fail_count: int = 0
    last_error: str = ""
    checked_at: Optional[float] = None

    @property
    def key(self) -> str:
        return f"{self.host}:{self.port}"

    @property
    def full_key(self) -> str:
        return f"{self.host}:{self.port}:{self.protocol}"


class ProxyStore:
    """SQLite 存储（参数化 SQL）：代理表 + 设置表。"""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS proxies (
                    host TEXT NOT NULL, port INTEGER NOT NULL,
                    protocol TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                    state TEXT NOT NULL DEFAULT '待检测',
                    response_ms INTEGER, country TEXT,
                    fail_count INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT, checked_at REAL,
                    PRIMARY KEY (host, port, protocol));
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY, value TEXT);
                """
            )
            self._conn.commit()

    def upsert(self, host: str, port: int, protocol: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO proxies(host, port, protocol) VALUES (?,?,?) "
                "ON CONFLICT(host, port, protocol) DO NOTHING",
                (host, port, protocol))
            self._conn.commit()
            return cur.rowcount > 0

    def list_rows(self) -> list[ProxyRow]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM proxies ORDER BY enabled DESC, state, host"
            ).fetchall()
        return [self._to_row(r) for r in rows]

    def get(self, full_key: str) -> Optional[ProxyRow]:
        host, port, protocol = full_key.rsplit(":", 2)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM proxies WHERE host=? AND port=? AND protocol=?",
                (host, int(port), protocol)).fetchone()
        return self._to_row(row) if row else None

    def update_status(self, full_key: str, ok: bool, ms: Optional[int],
                      country: str, error: str) -> None:
        host, port, protocol = full_key.rsplit(":", 2)
        # 连续失败 3 次进入冷却，避免一直拿坏代理去发请求
        state_sql = ("CASE WHEN ? THEN '可用' "
                     "WHEN fail_count + 1 >= 3 THEN '冷却' "
                     "ELSE '不可用' END")
        with self._lock:
            self._conn.execute(
                f"""UPDATE proxies SET state={state_sql}, response_ms=?,
                         country=?, last_error=?, checked_at=?,
                         fail_count=CASE WHEN ? THEN 0 ELSE fail_count+1 END
                     WHERE host=? AND port=? AND protocol=?""",
                (1 if ok else 0, ms, country, error, time.time(),
                 1 if ok else 0, host, int(port), protocol))
            self._conn.commit()

    def set_enabled(self, keys: list[str], enabled: bool) -> int:
        rows = []
        for key in keys:
            host, port, protocol = key.rsplit(":", 2)
            rows.append((int(enabled), host, int(port), protocol))
        if not rows:
            return 0
        with self._lock:
            cur = self._conn.executemany(
                "UPDATE proxies SET enabled=? "
                "WHERE host=? AND port=? AND protocol=?", rows)
            self._conn.commit()
            return cur.rowcount

    def set_all_enabled(self, enabled: bool) -> int:
        with self._lock:
            cur = self._conn.execute("UPDATE proxies SET enabled=?",
                                     (int(enabled),))
            self._conn.commit()
            return cur.rowcount

    def delete(self, keys: list[str]) -> int:
        rows = [tuple(k.rsplit(":", 2)) for k in keys]
        if not rows:
            return 0
        with self._lock:
            cur = self._conn.executemany(
                "DELETE FROM proxies WHERE host=? AND port=? AND protocol=?",
                [(h, int(p), pr) for h, p, pr in rows])
            self._conn.commit()
            return cur.rowcount

    def stats(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT state, enabled, COUNT(*) n FROM proxies "
                "GROUP BY state, enabled").fetchall()
        total = sum(r["n"] for r in rows)
        available = sum(r["n"] for r in rows
                        if r["state"] == "可用" and r["enabled"])
        cooling = sum(r["n"] for r in rows if r["state"] == "冷却")
        return {"total": total, "available": available, "cooling": cooling}

    def get_setting(self, key: str, default: str) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO settings(key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value))
            self._conn.commit()

    @staticmethod
    def _to_row(row: sqlite3.Row) -> ProxyRow:
        return ProxyRow(
            host=row["host"], port=int(row["port"]),
            protocol=row["protocol"], enabled=bool(row["enabled"]),
            state=row["state"], response_ms=row["response_ms"],
            country=row["country"] or "-", fail_count=int(row["fail_count"]),
            last_error=row["last_error"] or "", checked_at=row["checked_at"])


# ============================ 可用性检测 ============================

class ProxyChecker:
    """真正经过代理访问回显地址：HTTP 上游用 urllib，SOCKS 上游手写握手。"""

    def __init__(self, target_url: str, timeout: float) -> None:
        self.target_url = target_url
        self.timeout = timeout

    def check(self, host: str, port: int,
              protocol: str) -> tuple[bool, Optional[int], str, str]:
        """返回 (是否可用, 耗时毫秒, 出口IP, 失败原因)。"""
        start = time.perf_counter()
        try:
            if protocol in ("HTTP", "HTTPS"):
                body = self._via_http(host, port)
            else:
                body = self._via_socks(host, port, protocol)
            ms = int((time.perf_counter() - start) * 1000)
            match = IP_RE.search(body)
            return True, ms, match.group(0) if match else "", ""
        except Exception as exc:  # noqa: BLE001 - 单条失败收敛为结果
            ms = int((time.perf_counter() - start) * 1000)
            return False, ms, "", f"{type(exc).__name__}: {exc}"

    def _via_http(self, host: str, port: int) -> str:
        proxy = f"http://{host}:{port}"
        opener = urlrequest.build_opener(
            urlrequest.ProxyHandler({"http": proxy, "https": proxy}))
        with opener.open(self.target_url, timeout=self.timeout) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"HTTP {resp.status}")
            return resp.read(4096).decode("utf-8", "replace")

    def _via_socks(self, host: str, port: int, protocol: str) -> str:
        target_host, path = self._split_target()
        sock = socket.create_connection((host, port), timeout=self.timeout)
        sock.settimeout(self.timeout)
        try:
            if protocol == "SOCKS5":
                self._socks5(sock, target_host)
            else:
                self._socks4a(sock, target_host)
            return self._http_over_socket(sock, target_host, path)
        finally:
            sock.close()

    def _split_target(self) -> tuple[str, str]:
        rest = self.target_url.split("://", 1)[-1]
        host_part, _, path = rest.partition("/")
        return host_part.split(":", 1)[0], "/" + path

    def _target_port(self) -> int:
        rest = self.target_url.split("://", 1)[-1]
        host_part = rest.split("/", 1)[0]
        if ":" in host_part:
            return int(host_part.rsplit(":", 1)[1])
        return 443 if self.target_url.startswith("https") else 80

    @staticmethod
    def _recv_exact(sock: socket.socket, size: int) -> bytes:
        data = b""
        while len(data) < size:
            chunk = sock.recv(size - len(data))
            if not chunk:
                raise ConnectionError("连接被对端关闭")
            data += chunk
        return data

    def _socks5(self, sock: socket.socket, target_host: str) -> None:
        sock.sendall(b"\x05\x01\x00")
        if self._recv_exact(sock, 2) != b"\x05\x00":
            raise ConnectionError("SOCKS5 方法协商失败")
        host_bytes = target_host.encode("idna")
        port_bytes = self._target_port().to_bytes(2, "big")
        sock.sendall(b"\x05\x01\x00\x03" + bytes([len(host_bytes)])
                     + host_bytes + port_bytes)
        head = self._recv_exact(sock, 4)
        if head[1] != 0x00:
            raise ConnectionError(f"SOCKS5 拒绝连接（REP={head[1]:#02x}）")
        atyp = head[3]
        if atyp == 0x01:
            self._recv_exact(sock, 4)
        elif atyp == 0x04:
            self._recv_exact(sock, 16)
        elif atyp == 0x03:
            length = self._recv_exact(sock, 1)[0]
            self._recv_exact(sock, length)
        self._recv_exact(sock, 2)

    def _socks4a(self, sock: socket.socket, target_host: str) -> None:
        request = (b"\x04\x01" + self._target_port().to_bytes(2, "big")
                   + b"\x00\x00\x00\x01" + b"user\x00"
                   + target_host.encode("idna") + b"\x00")
        sock.sendall(request)
        reply = self._recv_exact(sock, 8)
        if reply[1] != 0x5A:
            raise ConnectionError(f"SOCKS4 拒绝连接（CD={reply[1]:#02x}）")

    def _http_over_socket(self, sock: socket.socket, host: str,
                          path: str) -> str:
        request = (f"GET {path} HTTP/1.1\r\nHost: {host}\r\n"
                   "User-Agent: ProxyDesk/1.5\r\nAccept: */*\r\n"
                   "Connection: close\r\n\r\n")
        sock.sendall(request.encode("latin-1"))
        chunks, total = [], 0
        while total < 8192:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
            total += len(data)
        raw = b"".join(chunks)
        head, _, body = raw.partition(b"\r\n\r\n")
        status_line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        if " 200" not in status_line:
            raise RuntimeError(status_line.strip())
        return body.decode("utf-8", "replace")


# ============================ 基础控件 ============================

class RoundedCard(tk.Canvas):
    """白色圆角卡片：Canvas 画圆角，内容放在内部 Frame。

    绘制顺序：圆角填充 → 内容窗格 → 四角遮罩 → 圆角描边。
    遮罩用窗口底色填掉直角区域，从而在 Tk 里模拟出 8px 圆角。
    """

    def __init__(self, master, *, radius: int = CARD_RADIUS,
                 fill: str = COLOR_CARD, border: str = COLOR_BORDER,
                 outer: str = COLOR_BG, **kwargs) -> None:
        super().__init__(master, bg=outer, highlightthickness=0, bd=0, **kwargs)
        self._radius = radius
        self._fill = fill
        self._border = border
        self._outer = outer
        self.body = tk.Frame(self, bg=fill)
        self.bind("<Configure>", self._redraw)

    def _redraw(self, _event=None) -> None:
        width = max(self.winfo_width(), 2)
        height = max(self.winfo_height(), 2)
        radius = self._radius
        self.delete("all")
        self._draw_fill(width, height, radius)
        self.create_window(0, 0, anchor="nw", window=self.body,
                           width=width, height=height)
        for corner in ("nw", "ne", "sw", "se"):
            self._draw_mask(width, height, radius, corner)
        self._draw_border(width, height, radius)

    @staticmethod
    def _arc(cx: float, cy: float, r: float, start: float, end: float,
             steps: int = 8) -> list[tuple[float, float]]:
        points = []
        for i in range(steps + 1):
            angle = math.radians(start + (end - start) * i / steps)
            points.append((cx + r * math.cos(angle), cy + r * math.sin(angle)))
        return points

    def _draw_fill(self, width: int, height: int, radius: int) -> None:
        points = [(radius, 0)]
        points += self._arc(width - radius, radius, radius, 270, 360)
        points += self._arc(width - radius, height - radius, radius, 0, 90)
        points += self._arc(radius, height - radius, radius, 90, 180)
        points += self._arc(radius, radius, radius, 180, 270)
        self.create_polygon(points, fill=self._fill, outline="")

    def _draw_mask(self, width: int, height: int, radius: int,
                   corner: str) -> None:
        if corner == "nw":
            points = [(0, 0)] + self._arc(radius, radius, radius, 270, 180)
        elif corner == "ne":
            points = [(width, 0)] + self._arc(width - radius, radius,
                                              radius, 270, 360)
        elif corner == "sw":
            points = [(0, height)] + self._arc(radius, height - radius,
                                               radius, 90, 180)
        else:
            points = [(width, height)] + self._arc(width - radius,
                                                   height - radius, radius, 0, 90)
        self.create_polygon(points, fill=self._outer, outline="")

    def _draw_border(self, width: int, height: int, radius: int) -> None:
        self.create_line(radius, 0, width - radius, 0, fill=self._border)
        self.create_line(radius, height - 1, width - radius, height - 1,
                         fill=self._border)
        self.create_line(0, radius, 0, height - radius, fill=self._border)
        self.create_line(width - 1, radius, width - 1, height - radius,
                         fill=self._border)
        diameter = radius * 2
        for x, y, start in ((0, 0, 90), (width - diameter, 0, 0),
                            (width - diameter, height - diameter, 270),
                            (0, height - diameter, 180)):
            self.create_arc(x, y, x + diameter, y + diameter, start=start,
                            extent=90, style="arc", outline=self._border)


class PrimaryButton(tk.Canvas):
    """圆角主按钮：蓝底白字，悬停加深，鼠标手型。"""

    def __init__(self, master, text: str, command: Callable[[], None], *,
                 width: int = BUTTON_WIDTH, height: int = BUTTON_HEIGHT,
                 radius: int = BUTTON_RADIUS,
                 bg: str = COLOR_PRIMARY, fg: str = "#FFFFFF") -> None:
        super().__init__(master, width=width, height=height, bg=master["bg"],
                         highlightthickness=0, bd=0, cursor="hand2")
        self._command = command
        self._normal_bg = bg
        # 先画底，再画文字，保证文字在上层
        self._shape = self._round_rect(0, 0, width, height, radius, fill=bg)
        self.create_text(width / 2, height / 2, text=text, fill=fg,
                         font=("", SIZE_SMALL))
        self.bind("<Enter>", lambda _e: self.itemconfigure(
            self._shape, fill=COLOR_PRIMARY_HOVER))
        self.bind("<Leave>", lambda _e: self.itemconfigure(
            self._shape, fill=bg))
        self.bind("<Button-1>", lambda _e: self._command())

    def _round_rect(self, x1: float, y1: float, x2: float, y2: float,
                    radius: int, **kwargs) -> int:
        points = []
        for cx, cy, start in ((x1 + radius, y1 + radius, 180),
                              (x2 - radius, y1 + radius, 270),
                              (x2 - radius, y2 - radius, 0),
                              (x1 + radius, y2 - radius, 90)):
            for i in range(7):
                angle = math.radians(start + 90 * i / 6)
                points.append((cx + radius * math.cos(angle),
                               cy + radius * math.sin(angle)))
        return self.create_polygon(points, smooth=True, **kwargs)


class NavItem(tk.Frame):
    """左侧导航项：40px 高，选中态浅蓝底 + 左侧 3px 蓝色竖条。"""

    def __init__(self, master, text: str, command: Callable[[str], None]) -> None:
        super().__init__(master, bg=COLOR_CARD, height=NAV_ITEM_HEIGHT)
        self.pack_propagate(False)
        self._command = command
        self._text = text
        self._selected = False
        self._indicator = tk.Frame(self, width=3, bg=COLOR_CARD)
        self._indicator.pack(side="left", fill="y")
        self._label = tk.Label(self, text=text, bg=COLOR_CARD, fg=COLOR_TEXT,
                               font=("", SIZE_BODY), anchor="w")
        self._label.pack(side="left", fill="both", expand=True,
                         padx=(SPACE_S, 0))
        for widget in (self, self._label):
            widget.bind("<Enter>", self._on_enter)
            widget.bind("<Leave>", self._on_leave)
            widget.bind("<Button-1>", self._on_click)

    def set_selected(self, selected: bool) -> None:
        self._selected = selected
        bg = COLOR_SELECTED if selected else COLOR_CARD
        self.configure(bg=bg)
        self._label.configure(bg=bg, fg=COLOR_PRIMARY if selected else COLOR_TEXT)
        self._indicator.configure(bg=COLOR_PRIMARY if selected else bg)

    def _on_enter(self, _event) -> None:
        if not self._selected:
            self._paint(COLOR_HOVER)

    def _on_leave(self, _event) -> None:
        if not self._selected:
            self._paint(COLOR_CARD)

    def _paint(self, color: str) -> None:
        self.configure(bg=color)
        self._label.configure(bg=color)
        self._indicator.configure(bg=color)

    def _on_click(self, _event) -> None:
        self._command(self._text)


# ============================ 页面 ============================

class Page(tk.Frame):
    """页面基类：统一 24px 内边距、白底与标题样式。"""

    def __init__(self, master, app: "ProxyDeskApp") -> None:
        super().__init__(master, bg=COLOR_CARD)
        self.app = app
        self.body = tk.Frame(self, bg=COLOR_CARD)
        self.body.pack(fill="both", expand=True, padx=SPACE_M, pady=SPACE_M)

    def refresh(self) -> None:
        """切换到本页时刷新数据；子类按需重写。"""

    def title(self, text: str) -> tk.Label:
        return tk.Label(self.body, text=text, bg=COLOR_CARD, fg=COLOR_TEXT,
                        font=("", SIZE_TITLE, "bold"), anchor="w")

    def hint(self, text: str) -> tk.Label:
        return tk.Label(self.body, text=text, bg=COLOR_CARD, fg=COLOR_MUTED,
                        font=("", SIZE_SMALL), anchor="w")


class OverviewPage(Page):
    """概览：三个统计卡片 + 最近动态。"""

    def __init__(self, master, app: "ProxyDeskApp") -> None:
        super().__init__(master, app)
        self.title("概览").pack(anchor="w")
        self.hint("这里显示代理池整体状态，右上角按钮可一键检测全部代理").pack(
            anchor="w", pady=(0, SPACE_S))

        stats_row = tk.Frame(self.body, bg=COLOR_CARD)
        stats_row.pack(fill="x")
        self._values: dict[str, tk.Label] = {}
        cards = (("available", "可用代理", COLOR_OK),
                 ("cooling", "冷却中", COLOR_WARN),
                 ("total", "代理总数", COLOR_TEXT))
        for index, (key, label, color) in enumerate(cards):
            card = tk.Frame(stats_row, bg=COLOR_CARD, highlightthickness=1,
                            highlightbackground=COLOR_BORDER)
            card.grid(row=0, column=index, sticky="nsew",
                      padx=(0 if index == 0 else SPACE_S, 0))
            stats_row.columnconfigure(index, weight=1)
            tk.Label(card, text=label, bg=COLOR_CARD, fg=COLOR_MUTED,
                     font=("", SIZE_SMALL), anchor="w").pack(
                anchor="w", padx=SPACE_S, pady=(SPACE_S, 0))
            value = tk.Label(card, text="0", bg=COLOR_CARD, fg=color,
                             font=("", -24, "bold"), anchor="w")
            value.pack(anchor="w", padx=SPACE_S, pady=(0, SPACE_S))
            self._values[key] = value

        tk.Label(self.body, text="最近动态", bg=COLOR_CARD, fg=COLOR_TEXT,
                 font=("", SIZE_BODY, "bold"), anchor="w").pack(
            anchor="w", pady=(SPACE_M, SPACE_XS))
        self.log_box = tk.Text(self.body, height=10, bd=0, relief="flat",
                               bg=COLOR_CARD, fg=COLOR_MUTED,
                               font=("", SIZE_SMALL), state="disabled")
        self.log_box.pack(fill="both", expand=True)

    def refresh(self) -> None:
        stats = self.app.store.stats()
        for key in ("available", "cooling", "total"):
            self._values[key].configure(text=str(stats[key]))
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.insert("end", "\n".join(self.app.recent_logs(12)))
        self.log_box.configure(state="disabled")


class ProxyListPage(Page):
    """代理列表：搜索 + 表格 + 选中操作。"""

    COLUMNS = (
        ("enabled", "启用", 56), ("address", "地址", 180),
        ("protocol", "协议", 76), ("response", "响应(ms)", 86),
        ("country", "归属地", 110), ("state", "状态", 96),
        ("fail", "失败", 56), ("error", "最近错误", 260),
    )

    def __init__(self, master, app: "ProxyDeskApp") -> None:
        super().__init__(master, app)
        self.title("代理列表").pack(anchor="w", pady=(0, SPACE_S))

        toolbar = tk.Frame(self.body, bg=COLOR_CARD)
        toolbar.pack(fill="x", pady=(0, SPACE_S))
        self.search_var = tk.StringVar()
        ttk.Entry(toolbar, textvariable=self.search_var, width=26).pack(
            side="left")
        self.search_var.trace_add("write", lambda *_: self.refresh())
        for text, command in (("检测选中", self._check_selected),
                              ("启用", lambda: self._set_enabled(True)),
                              ("停用", lambda: self._set_enabled(False)),
                              ("删除", self._delete_selected)):
            ttk.Button(toolbar, text=text, command=command).pack(
                side="left", padx=(SPACE_XS, 0))

        wrap = tk.Frame(self.body, bg=COLOR_CARD)
        wrap.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(wrap, columns=[c[0] for c in self.COLUMNS],
                                 show="headings", selectmode="extended")
        for key, title, width in self.COLUMNS:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor="w",
                             stretch=(key == "error"))
        scroll = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.tree.tag_configure("ok", foreground=COLOR_OK)
        self.tree.tag_configure("bad", foreground=COLOR_BAD)
        self.tree.tag_configure("warn", foreground=COLOR_WARN)

    def refresh(self) -> None:
        keyword = self.search_var.get().strip().lower()
        self.tree.delete(*self.tree.get_children())
        for row in self.app.store.list_rows():
            haystack = f"{row.full_key} {row.state} {row.country}".lower()
            if keyword and keyword not in haystack:
                continue
            values = ("✓" if row.enabled else "✗", row.key, row.protocol,
                      "-" if row.response_ms is None else row.response_ms,
                      row.country, row.state, row.fail_count,
                      row.last_error[:60])
            tag = {"可用": "ok", "不可用": "bad", "冷却": "warn"}.get(row.state, "")
            self.tree.insert("", "end", iid=row.full_key, values=values,
                             tags=(tag,))

    def _selected(self) -> list[str]:
        return list(self.tree.selection())

    def _check_selected(self) -> None:
        self.app.check_keys(self._selected())

    def _set_enabled(self, enabled: bool) -> None:
        self.app.set_enabled(self._selected(), enabled)

    def _delete_selected(self) -> None:
        self.app.delete_keys(self._selected())


class AddPage(Page):
    """添加代理：单条 + 批量粘贴。"""

    def __init__(self, master, app: "ProxyDeskApp") -> None:
        super().__init__(master, app)
        self.title("添加代理").pack(anchor="w", pady=(0, SPACE_S))

        single = tk.Frame(self.body, bg=COLOR_CARD)
        single.pack(fill="x", pady=(0, SPACE_M))
        tk.Label(single, text="地址", bg=COLOR_CARD, fg=COLOR_TEXT,
                 font=("", SIZE_BODY)).pack(side="left")
        self.host_var = tk.StringVar()
        ttk.Entry(single, textvariable=self.host_var, width=22).pack(
            side="left", padx=(SPACE_XS, SPACE_S))
        tk.Label(single, text="端口", bg=COLOR_CARD, fg=COLOR_TEXT,
                 font=("", SIZE_BODY)).pack(side="left")
        self.port_var = tk.StringVar(value="8080")
        ttk.Entry(single, textvariable=self.port_var, width=8).pack(
            side="left", padx=(SPACE_XS, SPACE_S))
        self.proto_var = tk.StringVar(value="HTTP")
        ttk.Combobox(single, textvariable=self.proto_var, width=8,
                     state="readonly",
                     values=("HTTP", "HTTPS", "SOCKS4", "SOCKS5")).pack(side="left")
        ttk.Button(single, text="添加并检测",
                   command=self._add_single).pack(side="left", padx=(SPACE_S, 0))

        tk.Label(self.body, text="批量粘贴（每行一条，支持 socks5://1.2.3.4:1080）",
                 bg=COLOR_CARD, fg=COLOR_MUTED, font=("", SIZE_SMALL),
                 anchor="w").pack(anchor="w")
        self.batch = tk.Text(self.body, height=10, bd=1, relief="solid",
                             highlightthickness=0, font=("", SIZE_BODY))
        self.batch.pack(fill="both", expand=True, pady=(SPACE_XS, SPACE_S))

        bottom = tk.Frame(self.body, bg=COLOR_CARD)
        bottom.pack(fill="x")
        tk.Label(bottom, text="默认协议", bg=COLOR_CARD, fg=COLOR_TEXT,
                 font=("", SIZE_BODY)).pack(side="left")
        self.batch_proto = tk.StringVar(value="HTTP")
        ttk.Combobox(bottom, textvariable=self.batch_proto, width=8,
                     state="readonly",
                     values=("HTTP", "HTTPS", "SOCKS4", "SOCKS5")).pack(
            side="left", padx=(SPACE_XS, SPACE_S))
        ttk.Button(bottom, text="批量添加并检测",
                   command=self._add_batch).pack(side="left")
        self.result = tk.Label(bottom, text="", bg=COLOR_CARD, fg=COLOR_MUTED,
                               font=("", SIZE_SMALL))
        self.result.pack(side="left", padx=(SPACE_S, 0))

    def _add_single(self) -> None:
        host = self.host_var.get().strip()
        port_text = self.port_var.get().strip()
        if not host or not port_text.isdigit():
            self._feedback("请填写正确的地址和端口", ok=False)
            return
        port = int(port_text)
        if not 1 <= port <= 65535:
            self._feedback("端口必须在 1~65535 之间", ok=False)
            return
        protocol = self.proto_var.get()
        added = self.app.store.upsert(host, port, protocol)
        self.app.log(f"添加 {host}:{port} {'成功' if added else '已存在'}")
        self._feedback("已添加，正在检测" if added else "该代理已存在", ok=added)
        if added:
            self.app.check_keys([f"{host}:{port}:{protocol}"])
        self.host_var.set("")

    def _add_batch(self) -> None:
        items = parse_proxy_lines(self.batch.get("1.0", "end"),
                                  self.batch_proto.get())
        if not items:
            self._feedback("没有解析出代理，请检查格式", ok=False)
            return
        added = sum(1 for h, p, pr in items if self.app.store.upsert(h, p, pr))
        self.app.log(f"批量导入 {len(items)} 条，新增 {added} 条")
        self._feedback(f"解析 {len(items)} 条，新增 {added} 条", ok=True)
        self.batch.delete("1.0", "end")
        self.app.check_keys([f"{h}:{p}:{pr}" for h, p, pr in items])

    def _feedback(self, text: str, *, ok: bool) -> None:
        self.result.configure(text=text, fg=COLOR_OK if ok else COLOR_BAD)


class SettingsPage(Page):
    """设置与日志：校验地址、超时、并发，以及运行日志。"""

    def __init__(self, master, app: "ProxyDeskApp") -> None:
        super().__init__(master, app)
        self.title("设置与日志").pack(anchor="w", pady=(0, SPACE_S))

        form = tk.Frame(self.body, bg=COLOR_CARD)
        form.pack(fill="x")
        self.url_var = tk.StringVar(value=app.store.get_setting(
            "validation_url", DEFAULT_VALIDATION_URL))
        self.timeout_var = tk.StringVar(value=app.store.get_setting(
            "timeout", str(DEFAULT_TIMEOUT)))
        self.concurrency_var = tk.StringVar(value=app.store.get_setting(
            "concurrency", str(DEFAULT_CONCURRENCY)))
        for index, (label, var, width) in enumerate((
                ("校验地址", self.url_var, 38),
                ("超时（秒）", self.timeout_var, 10),
                ("并发数", self.concurrency_var, 10))):
            tk.Label(form, text=label, bg=COLOR_CARD, fg=COLOR_TEXT,
                     font=("", SIZE_BODY), anchor="w", width=10).grid(
                row=index, column=0, sticky="w", pady=(0, SPACE_XS))
            ttk.Entry(form, textvariable=var, width=width).grid(
                row=index, column=1, sticky="w", pady=(0, SPACE_XS))
        ttk.Button(form, text="保存设置", command=self._save).grid(
            row=3, column=1, sticky="w", pady=(SPACE_XS, 0))

        tk.Label(self.body, text="运行日志", bg=COLOR_CARD, fg=COLOR_TEXT,
                 font=("", SIZE_BODY, "bold"), anchor="w").pack(
            anchor="w", pady=(SPACE_M, SPACE_XS))
        self.log_box = tk.Text(self.body, height=14, bd=0, relief="flat",
                               bg=COLOR_CARD, fg=COLOR_MUTED,
                               font=("", SIZE_SMALL))
        self.log_box.pack(fill="both", expand=True)

    def refresh(self) -> None:
        self.log_box.delete("1.0", "end")
        self.log_box.insert("end", "\n".join(self.app.recent_logs(200)))

    def _save(self) -> None:
        url = self.url_var.get().strip() or DEFAULT_VALIDATION_URL
        try:
            timeout = max(1.0, float(self.timeout_var.get()))
            concurrency = max(1, min(64, int(self.concurrency_var.get())))
        except ValueError:
            self.app.log("设置保存失败：超时/并发需要填写数字")
            return
        self.app.store.set_setting("validation_url", url)
        self.app.store.set_setting("timeout", str(timeout))
        self.app.store.set_setting("concurrency", str(concurrency))
        self.app.reload_settings()
        self.app.log("设置已保存")


# ============================ 主应用 ============================

class ProxyDeskApp(tk.Tk):
    """主窗口：布局、导航切换、后台检测与结果回填。"""

    def __init__(self) -> None:
        super().__init__()
        self.title(APP_TITLE)
        self.configure(bg=COLOR_BG)
        self.minsize(WINDOW_MIN_WIDTH, WINDOW_MIN_HEIGHT)
        self._center(WINDOW_WIDTH, WINDOW_HEIGHT)

        self._setup_fonts()
        self._setup_style()

        self.store = ProxyStore(Path(__file__).resolve().parent / DB_FILENAME)
        self._logs: list[str] = []
        self._queue: queue.Queue = queue.Queue()
        self._executor: Optional[ThreadPoolExecutor] = None
        self._checker = ProxyChecker(DEFAULT_VALIDATION_URL, DEFAULT_TIMEOUT)

        self._build_layout()
        self.reload_settings()
        self._poll_results()
        self.show_page("概览")
        self.log(f"ProxyDesk {APP_VERSION} 启动")

    # ---- 初始化 ----

    def _center(self, width: int, height: int) -> None:
        x = max(0, (self.winfo_screenwidth() - width) // 2)
        y = max(0, (self.winfo_screenheight() - height) // 3)
        self.geometry(f"{width}x{height}+{x}+{y}")

    def _setup_fonts(self) -> None:
        families = set(tkfont.families(self))
        self.ui_family = next((f for f in FONT_CANDIDATES if f in families),
                              "TkDefaultFont")

    def _setup_style(self) -> None:
        """ttk 统一主题：clam，并配置表格/输入框/滚动条样式。"""
        style = ttk.Style(self)
        style.theme_use("clam")
        body = (self.ui_family, SIZE_BODY)
        small = (self.ui_family, SIZE_SMALL)
        style.configure(".", font=body, background=COLOR_CARD,
                        foreground=COLOR_TEXT)
        style.configure("TLabel", background=COLOR_CARD, foreground=COLOR_TEXT)
        style.configure("TButton", font=body, padding=(SPACE_S, 6),
                        background=COLOR_CARD, bordercolor=COLOR_BORDER,
                        relief="flat")
        style.map("TButton", background=[("active", COLOR_HOVER)])
        style.configure("TEntry", fieldbackground=COLOR_CARD, padding=6,
                        bordercolor=COLOR_BORDER)
        style.configure("TCombobox", fieldbackground=COLOR_CARD, padding=6,
                        bordercolor=COLOR_BORDER)
        style.configure("Treeview", background=COLOR_CARD,
                        fieldbackground=COLOR_CARD, foreground=COLOR_TEXT,
                        rowheight=30, borderwidth=0, font=body)
        style.configure("Treeview.Heading", background=COLOR_TABLE_HEAD,
                        foreground=COLOR_MUTED, font=(self.ui_family,
                                                      SIZE_SMALL, "bold"),
                        relief="flat", padding=(SPACE_XS, 6))
        style.map("Treeview", background=[("selected", COLOR_SELECTED)],
                  foreground=[("selected", COLOR_PRIMARY)])
        style.configure("TScrollbar", background=COLOR_CARD,
                        troughcolor=COLOR_BG, bordercolor=COLOR_CARD)

    def _build_layout(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.card = RoundedCard(self)
        self.card.grid(row=0, column=0, sticky="nsew",
                       padx=SPACE_M, pady=SPACE_M)
        body = self.card.body
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)
        self._build_topbar(body)
        self._build_main(body)
        self._build_statusbar(body)

    def _build_topbar(self, parent: tk.Frame) -> None:
        bar = tk.Frame(parent, bg=COLOR_CARD, height=TOPBAR_HEIGHT)
        bar.grid(row=0, column=0, sticky="ew")
        bar.grid_propagate(False)
        bar.columnconfigure(1, weight=1)
        bar.rowconfigure(0, weight=1)      # 让标题与按钮在 56px 内垂直居中
        tk.Label(bar, text=APP_TITLE, bg=COLOR_CARD, fg=COLOR_TEXT,
                 font=(self.ui_family, SIZE_TITLE, "bold")).grid(
            row=0, column=0, sticky="w", padx=(SPACE_M, 0))
        self.top_button = PrimaryButton(bar, "一键检测", self.check_all)
        self.top_button.grid(row=0, column=2, sticky="e", padx=(0, SPACE_M))
        tk.Frame(parent, bg=COLOR_BORDER, height=1).grid(
            row=0, column=0, sticky="sew")

    def _build_main(self, parent: tk.Frame) -> None:
        main = tk.Frame(parent, bg=COLOR_CARD)
        main.grid(row=1, column=0, sticky="nsew")
        main.columnconfigure(0, minsize=NAV_WIDTH)   # 左栏固定 200px
        main.columnconfigure(1, weight=1)            # 内容区自适应
        main.rowconfigure(0, weight=1)

        nav = tk.Frame(main, bg=COLOR_CARD, width=NAV_WIDTH)
        nav.grid(row=0, column=0, sticky="nsew")
        self._nav: dict[str, NavItem] = {}
        for name in ("概览", "代理列表", "添加代理", "设置与日志"):
            item = NavItem(nav, name, self.show_page)
            item.pack(fill="x")
            self._nav[name] = item

        content = tk.Frame(main, bg=COLOR_CARD)
        content.grid(row=0, column=1, sticky="nsew")
        content.columnconfigure(0, weight=1)
        content.rowconfigure(0, weight=1)
        self._pages: dict[str, Page] = {
            "概览": OverviewPage(content, self),
            "代理列表": ProxyListPage(content, self),
            "添加代理": AddPage(content, self),
            "设置与日志": SettingsPage(content, self),
        }
        for page in self._pages.values():
            page.grid(row=0, column=0, sticky="nsew")

    def _build_statusbar(self, parent: tk.Frame) -> None:
        self.status_var = tk.StringVar(value="就绪")
        tk.Label(parent, textvariable=self.status_var, bg=COLOR_CARD,
                 fg=COLOR_MUTED, font=(self.ui_family, SIZE_SMALL),
                 anchor="w").grid(row=2, column=0, sticky="ew", padx=SPACE_M)
        tk.Frame(parent, bg=COLOR_BORDER, height=1).grid(
            row=2, column=0, sticky="new")

    # ---- 导航 / 状态 / 日志 ----

    def show_page(self, name: str) -> None:
        for title, item in self._nav.items():
            item.set_selected(title == name)
        self._pages[name].tkraise()
        self._pages[name].refresh()
        self.status(f"当前页面：{name}")

    def status(self, text: str) -> None:
        stats = self.store.stats()
        self.status_var.set(
            f"{text}   |   可用 {stats['available']} · 冷却 {stats['cooling']}"
            f" · 总 {stats['total']}")

    def log(self, message: str) -> None:
        self._logs.append(f"[{time.strftime('%H:%M:%S')}] {message}")
        del self._logs[:-300]
        if hasattr(self, "_pages"):
            self._pages["概览"].refresh()
            self._pages["设置与日志"].refresh()

    def recent_logs(self, count: int) -> list[str]:
        return self._logs[-count:]

    # ---- 设置 ----

    def reload_settings(self) -> None:
        timeout = float(self.store.get_setting("timeout", DEFAULT_TIMEOUT))
        concurrency = int(self.store.get_setting("concurrency",
                                                 DEFAULT_CONCURRENCY))
        url = self.store.get_setting("validation_url", DEFAULT_VALIDATION_URL)
        self._checker = ProxyChecker(url, timeout)
        self._executor = ThreadPoolExecutor(max_workers=concurrency)

    # ---- 检测 ----

    def check_all(self) -> None:
        self.check_keys([row.full_key for row in self.store.list_rows()])

    def check_keys(self, keys: list[str]) -> None:
        if not keys:
            self.status("没有可检测的代理")
            return
        if self._executor is None:
            self.reload_settings()
        for key in keys:
            self._executor.submit(self._check_worker, key)
        self.status(f"正在检测 {len(keys)} 条代理…")
        self.log(f"开始检测 {len(keys)} 条代理")

    def _check_worker(self, key: str) -> None:
        """后台线程执行检测，结果放进队列由主线程消费（Tk 只能在主线程改控件）。"""
        row = self.store.get(key)
        if row is None:
            return
        result = self._checker.check(row.host, row.port, row.protocol)
        self._queue.put((key, result))

    def _poll_results(self) -> None:
        try:
            while True:
                key, (ok, ms, exit_ip, error) = self._queue.get_nowait()
                self.store.update_status(key, ok, ms, "-", error)
                if ok:
                    self.log(f"{key} 可用，{ms}ms，出口 {exit_ip or '-'}")
                else:
                    self.log(f"{key} 不可用：{error}")
                self._pages["代理列表"].refresh()
                self._pages["概览"].refresh()
                self.status("检测完成")
        except queue.Empty:
            pass
        self.after(120, self._poll_results)

    # ---- 启停 / 删除 ----

    def set_enabled(self, keys: list[str], enabled: bool) -> None:
        if not keys:
            self.status("请先选择代理")
            return
        count = self.store.set_enabled(keys, enabled)
        self.log(f"{'启用' if enabled else '停用'} {count} 条代理")
        self._pages["代理列表"].refresh()
        self.status("操作完成")

    def delete_keys(self, keys: list[str]) -> None:
        if not keys:
            self.status("请先选择代理")
            return
        count = self.store.delete(keys)
        self.log(f"删除 {count} 条代理")
        self._pages["代理列表"].refresh()
        self._pages["概览"].refresh()
        self.status("已删除")

    def _on_close(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
        self.destroy()


# ============================ 工具与入口 ============================

def parse_proxy_lines(text: str, default_protocol: str = "HTTP"
                      ) -> list[tuple[str, int, str]]:
    """解析批量文本，返回 [(host, port, protocol)]，非法行跳过并去重。"""
    items: list[tuple[str, int, str]] = []
    seen: set[str] = set()
    for raw in text.replace(",", " ").replace("，", " ").split():
        line = raw.strip().strip('"\'“”『』「」`·，；、\u3000\u00a0')
        match = LINE_RE.match(line)
        if not match:
            continue
        port = int(match.group("port"))
        if not 1 <= port <= 65535:
            continue
        protocol = (match.group("proto") or default_protocol).upper()
        key = f"{match.group('host')}:{port}:{protocol}"
        if key in seen:
            continue
        seen.add(key)
        items.append((match.group("host"), port, protocol))
    return items


def run_smoke() -> int:
    """冒烟自检：构建界面、切页、打印尺寸后退出。"""
    app = ProxyDeskApp()
    app.update_idletasks()
    app.update()
    app.show_page("代理列表")
    app.update()
    print(f"window={app.winfo_width()}x{app.winfo_height()}")
    print(f"card={app.card.winfo_width()}x{app.card.winfo_height()}")
    print(f"nav={app._nav['概览'].winfo_width()}x{app._nav['概览'].winfo_height()}")
    print(f"pages={list(app._pages)}")
    print(f"status={app.status_var.get()}")
    app.destroy()
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="ProxyDesk v1.5 (Tkinter)")
    parser.add_argument("--smoke", action="store_true",
                        help="构建界面后立即退出（自检）")
    args = parser.parse_args(argv)
    if args.smoke:
        return run_smoke()
    app = ProxyDeskApp()
    app.protocol("WM_DELETE_WINDOW", app._on_close)
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
