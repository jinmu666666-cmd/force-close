"""可拖动的 Windows 浮窗：关闭下方窗口、结束进程、管理常规自启动。"""
import ctypes
from ctypes import wintypes
import json
import os
import shutil
import sys
import time
import tkinter as tk
from tkinter import font as tkfont
from tkinter import messagebox
import uuid
import winreg
from pathlib import Path

import psutil
import pywintypes
import win32api
import win32com.client
import win32con
import win32gui
import win32process


# Preserve the old data folder so previously disabled startup entries remain restorable.
APP_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "窗口速关"
BACKUP_FILE = APP_DIR / "disabled-startup.json"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_KEYS = [(winreg.HKEY_CURRENT_USER, "HKCU", RUN_KEY),
            (winreg.HKEY_LOCAL_MACHINE, "HKLM", RUN_KEY),
            (winreg.HKEY_LOCAL_MACHINE, "HKLM", r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run")]
IGNORED_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
GA_ROOT = 2
WM_CLOSE = 0x0010
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
LWA_ALPHA = 2
BASE_SIZE = 64
BASE_HIT_SIZE = 48
BASE_CARD_WIDTH, BASE_CARD_HEIGHT = 264, 56


def enable_dpi_awareness():
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 (-4)
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass


def get_dpi_scale(hwnd=0):
    try:
        if hwnd:
            dpi = ctypes.windll.user32.GetDpiForWindow(hwnd)
            if dpi:
                return dpi / 96.0
        dpi = ctypes.windll.user32.GetDpiForSystem()
        if dpi:
            return dpi / 96.0
    except (AttributeError, OSError):
        pass
    return 1.0


def card_position(center_x, center_y, work, card_w, card_h, scale=1.0):
    left, top, right, bottom = work
    pad = round(4 * scale)
    offset_x = round(32 * scale)
    offset_y = round(38 * scale)
    x = min(max(center_x - offset_x, left + pad), right - card_w - pad)
    below, above = center_y + offset_y, center_y - offset_y - card_h
    y = below if below + card_h <= bottom - pad else above
    return x, min(max(y, top + pad), bottom - card_h - pad)


def is_admin():
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def elevated_launch():
    if is_admin() or "--no-elevate" in sys.argv:
        return False
    flags = "" if getattr(sys, "frozen", False) else f'"{Path(__file__).resolve()}"'
    result = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, flags, None, 1)
    return result > 32


def top_level(hwnd):
    return ctypes.windll.user32.GetAncestor(hwnd, GA_ROOT)


def cloaked(hwnd):
    value = ctypes.c_int(0)
    try:
        result = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            hwnd, DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value))
        return result == 0 and value.value != 0
    except (AttributeError, OSError):
        return False


def window_rect(hwnd):
    rect = wintypes.RECT()
    try:
        result = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect))
        if result == 0:
            return rect.left, rect.top, rect.right, rect.bottom
    except (AttributeError, OSError):
        pass
    return win32gui.GetWindowRect(hwnd)


def is_transparent_layered(hwnd, ex_style):
    if not (ex_style & win32con.WS_EX_LAYERED):
        return False
    key = ctypes.c_ulong(0)
    alpha = ctypes.c_ubyte(255)
    flags = ctypes.c_ulong(0)
    try:
        ok = ctypes.windll.user32.GetLayeredWindowAttributes(
            hwnd, ctypes.byref(key), ctypes.byref(alpha), ctypes.byref(flags))
        return bool(ok and (flags.value & LWA_ALPHA) and alpha.value == 0)
    except (AttributeError, OSError):
        return False


def resolve_uwp_child(hwnd, host_pid):
    try:
        if win32gui.GetClassName(hwnd) != "ApplicationFrameWindow":
            return host_pid, ""
    except pywintypes.error:
        return host_pid, ""
    found = []

    def child_cb(child_hwnd, _):
        try:
            _, child_pid = win32process.GetWindowThreadProcessId(child_hwnd)
            if child_pid and child_pid != host_pid:
                found.append((child_pid, win32gui.GetWindowText(child_hwnd)))
                return False
        except pywintypes.error:
            pass
        return True

    try:
        win32gui.EnumChildWindows(hwnd, child_cb, None)
    except pywintypes.error:
        pass
    return found[0] if found else (host_pid, "")


def find_underlay(x, y):
    hits = []
    self_pid = os.getpid()

    def enum_cb(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd) or cloaked(hwnd):
                return True
            ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
            if (ex_style & win32con.WS_EX_TRANSPARENT) or is_transparent_layered(hwnd, ex_style):
                return True
            left, top, right, bottom = window_rect(hwnd)
            if right <= left or bottom <= top or not (left <= x < right and top <= y < bottom):
                return True
            if win32gui.GetClassName(hwnd) in IGNORED_CLASSES:
                return True
            _, host_pid = win32process.GetWindowThreadProcessId(hwnd)
            if not host_pid or host_pid == self_pid:
                return True
            pid, child_title = resolve_uwp_child(hwnd, host_pid)
            if pid == self_pid:
                return True
            title = win32gui.GetWindowText(hwnd) or child_title
            try:
                process = psutil.Process(pid)
            except psutil.NoSuchProcess:
                return True
            try:
                name = process.name()
            except psutil.Error:
                name = f"PID {pid}"
            try:
                created = process.create_time()
            except psutil.Error:
                created = None
            try:
                path = process.exe()
            except psutil.Error:
                path = ""
            hits.append({"hwnd": hwnd, "pid": pid, "created": created,
                         "name": name, "path": path, "title": title})
            return False
        except (pywintypes.error, psutil.Error, OSError):
            return True

    try:
        win32gui.EnumWindows(enum_cb, None)
    except pywintypes.error:
        pass
    return hits[0] if hits else None


def still_same(target):
    hwnd, pid = target["hwnd"], target["pid"]
    if not win32gui.IsWindow(hwnd):
        return False
    try:
        _, host_pid = win32process.GetWindowThreadProcessId(hwnd)
    except pywintypes.error:
        return False
    current_pid, _ = resolve_uwp_child(hwnd, host_pid)
    if current_pid != pid:
        return False
    if target["created"] is not None:
        try:
            return psutil.Process(pid).create_time() == target["created"]
        except psutil.Error:
            return False
    return True


def startup_folders():
    return [Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup",
            Path(os.environ["PROGRAMDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup"]


def matches_exe(command, exe):
    # shortcut: only direct executable-path matches; launcher wrappers need manual startup management.
    return bool(exe and exe.casefold() in os.path.expandvars(str(command)).casefold())


def startup_entries(exe):
    if not exe:
        return []
    entries = []
    for hive, hive_name, subkey in RUN_KEYS:
        try:
            with winreg.OpenKey(hive, subkey, 0, winreg.KEY_READ) as key:
                for index in range(winreg.QueryInfoKey(key)[1]):
                    name, value, kind = winreg.EnumValue(key, index)
                    if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and matches_exe(value, exe):
                        entries.append({"kind": "registry", "hive": hive_name, "subkey": subkey,
                                        "name": name, "value": value, "value_type": kind,
                                        "label": f"{hive_name} Run · {name}"})
        except OSError:
            pass
    shell = win32com.client.Dispatch("WScript.Shell")
    for folder in startup_folders():
        if not folder.is_dir():
            continue
        for item in folder.iterdir():
            try:
                target = shell.CreateShortcut(str(item)).TargetPath if item.suffix.lower() == ".lnk" else str(item)
                if matches_exe(target, exe):
                    entries.append({"kind": "file", "path": str(item),
                                    "label": f"启动文件夹 · {item.name}"})
            except Exception:
                pass
    return entries


def read_backups():
    if not BACKUP_FILE.exists():
        return []
    return json.loads(BACKUP_FILE.read_text(encoding="utf-8"))


def write_backups(records):
    APP_DIR.mkdir(parents=True, exist_ok=True)
    temp = BACKUP_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(BACKUP_FILE)


def disable_startup(entry):
    records = read_backups()
    record = dict(entry, id=uuid.uuid4().hex, disabled_at=time.strftime("%Y-%m-%d %H:%M:%S"))
    if entry["kind"] == "file":
        destination = APP_DIR / "disabled-shortcuts" / f'{record["id"]}_{Path(entry["path"]).name}'
        destination.parent.mkdir(parents=True, exist_ok=True)
        record["stored_path"] = str(destination)
    write_backups(records + [record])
    try:
        if entry["kind"] == "registry":
            hive = winreg.HKEY_CURRENT_USER if entry["hive"] == "HKCU" else winreg.HKEY_LOCAL_MACHINE
            with winreg.OpenKey(hive, entry["subkey"], 0, winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as key:
                current, kind = winreg.QueryValueEx(key, entry["name"])
                if current != entry["value"] or kind != entry["value_type"]:
                    raise RuntimeError("启动项已变化，请重新打开菜单。")
                winreg.DeleteValue(key, entry["name"])
        else:
            shutil.move(entry["path"], record["stored_path"])
    except Exception:
        write_backups(records)
        raise


def restore_startup(record):
    records = read_backups()
    if record["kind"] == "registry":
        hive = winreg.HKEY_CURRENT_USER if record["hive"] == "HKCU" else winreg.HKEY_LOCAL_MACHINE
        with winreg.OpenKey(hive, record["subkey"], 0, winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as key:
            try:
                winreg.QueryValueEx(key, record["name"])
                raise RuntimeError("原启动项名称已被占用。")
            except FileNotFoundError:
                pass
            winreg.SetValueEx(key, record["name"], 0, record["value_type"], record["value"])
    else:
        destination = Path(record["path"])
        if destination.exists():
            raise RuntimeError("原位置已有同名文件。")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(record["stored_path"], destination)
    write_backups([item for item in records if item["id"] != record["id"]])


class WindowCloser:
    KEY = "#010203"

    def __init__(self, root):
        self.root = root
        self.root.title("强制关闭")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=self.KEY)
        self.root.attributes("-transparentcolor", self.KEY)
        self.scale = get_dpi_scale()
        self.size = round(BASE_SIZE * self.scale)
        self.probe = self.size // 2
        self.hit_size = round(BASE_HIT_SIZE * self.scale)
        self.hit_inset = (self.size - self.hit_size) // 2
        self.card_width = round(BASE_CARD_WIDTH * self.scale)
        self.card_height = round(BASE_CARD_HEIGHT * self.scale)
        work = win32api.GetMonitorInfo(win32api.MonitorFromPoint(
            (0, 0), win32con.MONITOR_DEFAULTTOPRIMARY))["Work"]
        start_x, start_y = (work[0] + work[2] - self.size) // 2, (work[1] + work[3] - self.size) // 2
        self.root.geometry(f"{self.size}x{self.size}+{start_x}+{start_y}")
        icon_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
        icon = icon_dir / "强制关闭-准星.ico"
        if icon.exists():
            self.root.iconbitmap(str(icon))
        self.target = None
        self.drag_start = None
        self.notice_until = 0
        self.notice = ""
        self.menu_open = False
        self.hover = False
        self.flash_until = 0
        self.top_job = None
        self.refresh_job = None
        self.show_details = tk.BooleanVar(value=False)
        self.font_title = tkfont.Font(family="Microsoft YaHei UI", size=9, weight="bold")
        self.font_sub = tkfont.Font(family="Microsoft YaHei UI", size=8)
        self.canvas = tk.Canvas(root, bg=self.KEY, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<ButtonPress-1>", self.press)
        self.canvas.bind("<B1-Motion>", self.move)
        self.canvas.bind("<ButtonRelease-1>", self.release)
        self.canvas.bind("<Button-3>", self.menu)
        self.canvas.bind("<Enter>", self.enter)
        self.canvas.bind("<Leave>", self.leave)
        self.card = tk.Toplevel(root)
        self.card.overrideredirect(True)
        self.card.attributes("-topmost", True)
        self.card_canvas = tk.Canvas(self.card, width=self.card_width, height=self.card_height,
                                     bg="#17243c", highlightthickness=0, bd=0)
        self.card_canvas.pack()
        self.card_canvas.bind("<Button-3>", self.menu)
        self.card.withdraw()
        # shortcut: this invisible hit area also catches nearby clicks; shrink it if it blocks adjacent controls.
        self.hitbox = tk.Toplevel(root)
        self.hitbox.overrideredirect(True)
        self.hitbox.configure(bg=self.KEY)
        self.hitbox.attributes("-alpha", 0.01)
        self.hitbox.attributes("-topmost", True)
        self.hitbox.geometry(
            f"{self.hit_size}x{self.hit_size}+{start_x + self.hit_inset}+{start_y + self.hit_inset}")
        for event_name, handler in (("<ButtonPress-1>", self.press), ("<B1-Motion>", self.move),
                                    ("<ButtonRelease-1>", self.release), ("<Double-Button-1>", self.double_click),
                                    ("<Button-3>", self.menu), ("<Enter>", self.enter), ("<Leave>", self.leave)):
            self.hitbox.bind(event_name, handler)
        self.canvas.bind("<Double-Button-1>", self.double_click)
        self.root.update_idletasks()
        self.hwnd = top_level(root.winfo_id())
        self.hitbox_hwnd = top_level(self.hitbox.winfo_id())
        self.card_hwnd = top_level(self.card.winfo_id())
        self.resize()
        self.keep_on_top()
        self.refresh()

    def resize(self):
        if self.show_details.get():
            self.card.deiconify()
            self.position_card()
        else:
            self.card.withdraw()
        self.draw()
        self.raise_top()

    def position_hitbox(self):
        self.hitbox.geometry(
            f"{self.hit_size}x{self.hit_size}+{self.root.winfo_x() + self.hit_inset}+{self.root.winfo_y() + self.hit_inset}")

    def position_card(self, x=None, y=None):
        x = self.root.winfo_x() if x is None else x
        y = self.root.winfo_y() if y is None else y
        work = win32api.GetMonitorInfo(win32api.MonitorFromPoint((x + self.probe, y + self.probe),
                                      win32con.MONITOR_DEFAULTTONEAREST))["Work"]
        card_x, card_y = card_position(
            x + self.probe, y + self.probe, work, self.card_width, self.card_height, self.scale)
        win32gui.SetWindowPos(self.card_hwnd, 0, card_x, card_y, self.card_width, self.card_height,
                              win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)

    def raise_top(self):
        if not self.menu_open:
            try:
                win32gui.SetWindowPos(self.hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0,
                                      win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE)
                win32gui.SetWindowPos(self.hitbox_hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0,
                                      win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE)
                if self.show_details.get():
                    win32gui.SetWindowPos(self.card_hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0,
                                          win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE)
            except (OSError, pywintypes.error):
                pass

    def keep_on_top(self):
        self.raise_top()
        self.top_job = self.root.after(500, self.keep_on_top)

    def enter(self, _event):
        self.hover = True
        self.draw()

    def leave(self, _event):
        self.hover = False
        self.draw()

    def fit_text(self, text, font):
        max_w = self.card_width - round(22 * self.scale)
        if font.measure(text) <= max_w:
            return text
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if font.measure(text[:mid] + "…") <= max_w:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo] + "…"

    def draw(self):
        c = self.canvas
        c.delete("all")
        accent = ("#ef4444" if time.time() < self.flash_until else
                  "#22c55e" if self.drag_start and self.drag_start[4] else
                  "#facc15" if self.hover else "#3b82f6")
        x, y = self.probe, self.probe
        outer = round(14 * self.scale)
        inner = round(5 * self.scale)
        dot = max(2, round(2 * self.scale))
        stroke = max(2, round(2 * self.scale))
        c.create_line(x - outer, y, x - inner, y, fill=accent, width=stroke)
        c.create_line(x + inner, y, x + outer, y, fill=accent, width=stroke)
        c.create_line(x, y - outer, x, y - inner, fill=accent, width=stroke)
        c.create_line(x, y + inner, x, y + outer, fill=accent, width=stroke)
        c.create_oval(x - dot, y - dot, x + dot, y + dot, fill=accent, outline=accent)
        if self.show_details.get():
            c = self.card_canvas
            c.delete("all")
            c.create_rectangle(1, 1, self.card_width - 1, self.card_height - 1,
                               fill="#17243c", outline="#354766", width=1)
            if time.time() < self.notice_until:
                line1, line2 = self.notice, "拖动定位 · 双击关闭 · 右键更多"
            elif self.target:
                line1 = f'{self.target["name"]}  ·  PID {self.target["pid"]}'
                line2 = self.target["title"] or "无标题窗口"
            else:
                line1, line2 = "下方没有可操作窗口", "把准心对准需要处理的窗口"
            pad_x = round(11 * self.scale)
            c.create_text(pad_x, round(17 * self.scale), text=self.fit_text(line1, self.font_title),
                          fill="#e8ecff", anchor="w", font=self.font_title)
            c.create_text(pad_x, round(40 * self.scale), text=self.fit_text(line2, self.font_sub),
                          fill="#aab2ca", anchor="w", font=self.font_sub)

    def target_below(self):
        try:
            left, top, right, bottom = win32gui.GetWindowRect(self.hwnd)
            x, y = (left + right) // 2, (top + bottom) // 2
        except pywintypes.error:
            x = self.root.winfo_rootx() + self.probe
            y = self.root.winfo_rooty() + self.probe
        return find_underlay(x, y)

    def refresh(self):
        self.target = self.target_below()
        self.draw()
        self.refresh_job = self.root.after(220, self.refresh)

    def tell(self, text):
        self.notice, self.notice_until = text, time.time() + 3
        self.draw()

    def press(self, event):
        self.drag_start = (event.x_root, event.y_root, self.root.winfo_x(), self.root.winfo_y(), False)
        self.hover = True
        self.draw()

    def move(self, event):
        if self.drag_start:
            x, y, left, top, _ = self.drag_start
            if abs(event.x_root - x) + abs(event.y_root - y) > 5:
                self.drag_start = (x, y, left, top, True)
            next_x, next_y = left + event.x_root - x, top + event.y_root - y
            flags = win32con.SWP_NOSIZE | win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE
            win32gui.SetWindowPos(self.hwnd, 0, next_x, next_y, 0, 0, flags)
            win32gui.SetWindowPos(self.hitbox_hwnd, 0, next_x + self.hit_inset, next_y + self.hit_inset, 0, 0, flags)
            if self.show_details.get():
                self.position_card(next_x, next_y)
            self.draw()

    def release(self, _event):
        if not self.drag_start:
            return
        self.drag_start = None
        self.draw()

    def double_click(self, _event):
        self.drag_start = None
        self.flash_until = time.time() + 0.7
        self.draw()
        self.close_window(self.target_below())

    def close_window(self, target):
        if not target or not still_same(target):
            self.tell("窗口已变化，请重新定位")
            return
        try:
            win32gui.PostMessage(target["hwnd"], WM_CLOSE, 0, 0)
            self.tell(f'已请求关闭 {target["name"]}')
        except (OSError, pywintypes.error):
            self.tell("关闭请求未送达，可尝试管理员权限")

    def kill_process(self, target):
        if not target or not still_same(target):
            self.tell("进程已变化，请重新定位")
            return
        if target["pid"] in (0, 4, os.getpid()):
            self.tell("不允许结束该系统进程")
            return
        try:
            psutil.Process(target["pid"]).kill()
            self.tell(f'已结束 {target["name"]} · PID {target["pid"]}')
        except (psutil.Error, OSError) as error:
            messagebox.showerror("结束进程失败", str(error), parent=self.root)

    def kill_related(self, target):
        if not target or not still_same(target):
            self.tell("进程已变化，请重新定位")
            return
        try:
            parent = psutil.Process(target["pid"])
            processes = parent.children(recursive=True) + [parent]
            if any(item.pid in (0, 4, os.getpid()) for item in processes):
                self.tell("目标进程树包含本工具或系统进程，已取消")
                return
            if not messagebox.askyesno("关闭所有相关进程",
                                       f'将结束 {target["name"]} 及其 {len(processes) - 1} 个子进程。\n'
                                       "这些进程未保存的内容会丢失。确定继续？", parent=self.root):
                return
            if not still_same(target):
                self.tell("进程已变化，请重新定位")
                return
            failed = []
            for process in processes:
                try:
                    process.kill()
                except psutil.NoSuchProcess:
                    pass
                except (psutil.AccessDenied, OSError) as error:
                    failed.append(f"{process.pid}: {error}")
            if failed:
                messagebox.showerror("部分进程未结束", "\n".join(failed[:8]), parent=self.root)
            else:
                self.tell(f"已结束 {len(processes)} 个相关进程")
        except (psutil.Error, OSError) as error:
            messagebox.showerror("结束相关进程失败", str(error), parent=self.root)

    def disable(self, entry):
        try:
            disable_startup(entry)
            self.tell(f'已关闭自启动：{entry["name"] if "name" in entry else Path(entry["path"]).name}')
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("关闭自启动失败", str(error), parent=self.root)

    def restore(self, record):
        try:
            restore_startup(record)
            self.tell("已恢复自启动")
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("恢复失败", str(error), parent=self.root)

    def style_menus(self):
        if not self.menu_open:
            return

        def style(hwnd, _):
            try:
                if win32gui.GetClassName(hwnd) == "#32768" and win32process.GetWindowThreadProcessId(hwnd)[1] == os.getpid():
                    current = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
                    if not (current & win32con.WS_EX_LAYERED):
                        win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, current | win32con.WS_EX_LAYERED)
                        ctypes.windll.user32.SetLayeredWindowAttributes(hwnd, 0, 224, LWA_ALPHA)
            except pywintypes.error:
                pass

        try:
            win32gui.EnumWindows(style, None)
        except pywintypes.error:
            pass
        self.root.after(80, self.style_menus)

    def menu(self, event):
        target = self.target_below()
        colors = {"background": "#173b78", "foreground": "#eaf2ff",
                  "activebackground": "#2563eb", "activeforeground": "#ffffff"}
        menu = tk.Menu(self.root, tearoff=False, **colors)
        if target:
            menu.add_command(label=f'{target["name"]}  ·  PID {target["pid"]}', state="disabled")
            menu.add_command(label=(target["title"] or "无标题窗口")[:50], state="disabled")
            menu.add_separator()
            menu.add_command(label="关闭准心下的窗口", command=lambda t=target: self.close_window(t))
            menu.add_command(label="强制结束进程（未保存内容会丢失）", command=lambda t=target: self.kill_process(t))
            menu.add_command(label="关闭所有相关进程（当前进程及子进程）",
                             command=lambda t=target: self.kill_related(t))
            startup = tk.Menu(menu, tearoff=False, **colors)
            try:
                entries = startup_entries(target["path"])
                for entry in entries:
                    startup.add_command(label=entry["label"], command=lambda e=entry: self.disable(e))
                if not entries:
                    startup.add_command(label="未找到常规启动项", state="disabled")
            except Exception as error:
                startup.add_command(label=f"读取失败：{error}", state="disabled")
            menu.add_cascade(label="关闭该进程的自启动", menu=startup)
        else:
            menu.add_command(label="下方没有可操作窗口", state="disabled")
        try:
            records = read_backups()
            if records:
                restore_menu = tk.Menu(menu, tearoff=False, **colors)
                for record in records[-20:]:
                    restore_menu.add_command(label=record["label"], command=lambda r=record: self.restore(r))
                menu.add_cascade(label="恢复已禁用的自启动", menu=restore_menu)
        except (OSError, ValueError):
            pass
        menu.add_separator()
        menu.add_checkbutton(label="显示详情卡片", variable=self.show_details, command=self.resize)
        menu.add_command(label="管理员权限" if is_admin() else "普通权限（重启后提权）",
                         state="disabled" if is_admin() else "normal", command=self.restart_admin)
        menu.add_command(label="退出工具", command=self.close)
        self.menu_open = True
        try:
            self.root.after(20, self.style_menus)
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
            self.menu_open = False
            self.raise_top()

    def restart_admin(self):
        if elevated_launch():
            self.close()
        else:
            self.tell("未获得管理员权限")

    def close(self):
        for job in (self.top_job, self.refresh_job):
            if job:
                self.root.after_cancel(job)
        self.root.destroy()


if __name__ == "__main__":
    if not elevated_launch():
        enable_dpi_awareness()
        window = tk.Tk()
        WindowCloser(window)
        window.mainloop()
