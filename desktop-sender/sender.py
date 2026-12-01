import os
import sys
import time
import json
import struct
import socket
import ssl
import platform
import threading
import subprocess
import re
import base64
import shutil
from typing import Optional

ARCH_TAG = "ARM64" if "arm" in platform.machine().lower() or "aarch64" in platform.machine().lower() else "x64"

if getattr(sys, "frozen", False):
    APP_ROOT = os.path.dirname(sys.executable)
    BUNDLE_DIR = getattr(sys, "_MEIPASS", APP_ROOT)
else:
    APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    BUNDLE_DIR = os.path.dirname(__file__)

LOG_FILE_PATH = os.path.join(APP_ROOT, "airbeam_sender.log")
LAST_HOME_WIFI_FILE = os.path.join(APP_ROOT, "last_home_wifi.txt")
TEMP_STAGED_ZIPS_DIR = os.path.join(APP_ROOT, "temp_staged_zips")

class SafeLogStream:
    def __init__(self, filepath):
        self.filepath = filepath
    def write(self, data):
        if not data:
            return
        try:
            with open(self.filepath, "a", encoding="utf-8", errors="replace") as f:
                f.write(data)
        except Exception:
            pass
    def flush(self):
        pass

import traceback

def log_error_to_file(prefix, err_str):
    try:
        with open(LOG_FILE_PATH, "a", encoding="utf-8") as f:
            f.write(f"\n[{prefix} {time.strftime('%Y-%m-%d %H:%M:%S')}] {err_str}\n")
    except Exception:
        pass

def global_excepthook(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    err = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback))
    log_error_to_file("GLOBAL EXCEPTION", err)

sys.excepthook = global_excepthook

if hasattr(threading, "excepthook"):
    def thread_excepthook(args):
        err = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
        log_error_to_file(f"THREAD EXCEPTION ({args.thread.name})", err)
    threading.excepthook = thread_excepthook

# Fix pythonw.exe crash: always provide SafeLogStream
sys.stdout = SafeLogStream(LOG_FILE_PATH)
sys.stderr = SafeLogStream(LOG_FILE_PATH)

# Suppress flashing CMD/console windows from subprocess calls on Windows
if sys.platform == "win32":
    _orig_run = subprocess.run
    _orig_popen = subprocess.Popen

    def _silent_run(*args, **kwargs):
        if "startupinfo" not in kwargs:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0  # SW_HIDE
            kwargs["startupinfo"] = si
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return _orig_run(*args, **kwargs)

    def _silent_popen(*args, **kwargs):
        if "startupinfo" not in kwargs:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0  # SW_HIDE
            kwargs["startupinfo"] = si
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return _orig_popen(*args, **kwargs)

    subprocess.run = _silent_run
    subprocess.Popen = _silent_popen

import urllib.request
import urllib.parse
import tempfile
import webbrowser
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from http.server import HTTPServer, SimpleHTTPRequestHandler, BaseHTTPRequestHandler, ThreadingHTTPServer
import mimetypes, plistlib
import atexit
import io
import uuid
import zipfile
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from PIL import Image, ImageTk, ImageOps
import qrcode
import ctypes
from ctypes import wintypes
from typing import Optional, Dict, List, Set, Any
try:
    import winreg
except Exception:
    winreg = None
try:
    import winsound
except Exception:
    winsound = None

# ==============================================================================
# NATIVE OLE DRAG-AND-DROP ENGINE (TKINTERDND2 & WIN32 WNDPROC FALLBACK)
# ==============================================================================
try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    TKDND_AVAILABLE = True
except Exception:
    TKDND_AVAILABLE = False

if TKDND_AVAILABLE:
    class BaseTkApp(TkinterDnD.Tk):
        pass
else:
    class BaseTkApp(tk.Tk):
        pass

CF_HDROP = 15
WM_DROPFILES = 0x0233
GWLP_WNDPROC = -4
NATIVE_DND_SUPPORTED = (os.name == 'nt')
if NATIVE_DND_SUPPORTED:
    WNDPROC_PROTO = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t,
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM
    )
else:
    WNDPROC_PROTO = None

AIRBEAM_CONFIG_FILE = os.path.join(APP_ROOT, "airbeam_config.json")
AIRBEAM_IPC_PORT = 7779
AIRBEAM_IPC_MAGIC = "ABM_IPC_V1"
_AIRBEAM_APP_MUTEX = None


def try_forward_to_running_instance(file_paths: List[str]) -> bool:
    """
    Attempts to connect to an existing running instance of AirBeam on 127.0.0.1:AIRBEAM_IPC_PORT.
    If an instance is already running (or another instance is actively starting up), retries briefly,
    sends the files or focus command, waits for acknowledgment, and returns True so the caller exits immediately.
    If no instance is running, claims the primary instance mutex and returns False to launch normally.
    """
    global _AIRBEAM_APP_MUTEX
    is_secondary = False

    if os.name == "nt":
        try:
            kernel32 = getattr(ctypes, "windll", None) and getattr(ctypes.windll, "kernel32", None)
            if kernel32:
                mutex_handle = kernel32.CreateMutexW(None, False, "Local\\AirBeam_SingleInstance_App_Mutex")
                last_err = kernel32.GetLastError()
                if last_err == 183:  # ERROR_ALREADY_EXISTS
                    is_secondary = True
                    if mutex_handle:
                        kernel32.CloseHandle(mutex_handle)
                else:
                    # We are the primary instance! Hold mutex handle for lifetime of process
                    _AIRBEAM_APP_MUTEX = mutex_handle
                    return False
        except Exception as e:
            print(f"Single-instance mutex check: {e}")

    # If secondary instance or non-Windows, attempt to forward to running instance
    # Allow a few retries in case primary instance is currently in the middle of launching
    max_retries = 18 if is_secondary else 1
    for attempt in range(max_retries):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(0.5)
            if sock.connect_ex(("127.0.0.1", AIRBEAM_IPC_PORT)) != 0:
                sock.close()
                if is_secondary and attempt < max_retries - 1:
                    time.sleep(0.1)
                    continue
                return False

            payload = {
                "magic": AIRBEAM_IPC_MAGIC,
                "action": "ADD_FILES" if file_paths else "FOCUS",
                "files": file_paths
            }
            data = json.dumps(payload).encode("utf-8")
            msg = struct.pack("!I", len(data)) + data
            sock.sendall(msg)

            sock.settimeout(2.5)
            ack = sock.recv(16)
            sock.close()
            return ack == b"ACK_OK"
        except Exception as e:
            if attempt < max_retries - 1:
                time.sleep(0.1)
                continue
            print(f"IPC forward check: {e}")
            return False

    return False


class SingleInstanceIPCServer:
    """
    Local loopback TCP server listening on 127.0.0.1:AIRBEAM_IPC_PORT.
    When a second instance is launched (e.g. from right-clicking a file in Explorer or clicking shortcut),
    receives the file list, queues them into the running application, and restores window focus.
    """
    def __init__(self, app_instance, port=AIRBEAM_IPC_PORT):
        self.app = app_instance
        self.port = port
        self.running = True
        self.sock = None
        self.thread = None

    def start(self):
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE") and os.name == "nt":
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            elif hasattr(socket, "SO_REUSEADDR") and os.name != "nt":
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.bind(("127.0.0.1", self.port))
            self.sock.listen(5)
            self.thread = threading.Thread(target=self._listen_loop, daemon=True, name="AirBeam-IPC-Listener")
            self.thread.start()
        except Exception as e:
            print(f"Could not bind IPC server on 127.0.0.1:{self.port}: {e}")

    def _listen_loop(self):
        while self.running:
            try:
                client, _ = self.sock.accept()
            except Exception:
                break
            try:
                client.settimeout(2.0)
                len_bytes = bytearray(4)
                view = memoryview(len_bytes)
                pos = 0
                while pos < 4:
                    r = client.recv_into(view[pos:])
                    if not r:
                        break
                    pos += r
                if pos == 4:
                    length = struct.unpack("!I", len_bytes)[0]
                    if 0 < length <= 1024 * 1024:  # Up to 1MB JSON
                        data = bytearray(length)
                        d_view = memoryview(data)
                        d_pos = 0
                        while d_pos < length:
                            r = client.recv_into(d_view[d_pos:])
                            if not r:
                                break
                            d_pos += r
                        if d_pos == length:
                            payload = json.loads(data.decode("utf-8", errors="replace"))
                            if payload.get("magic") == AIRBEAM_IPC_MAGIC:
                                client.sendall(b"ACK_OK")
                                files = payload.get("files", [])
                                if hasattr(self.app, "on_ipc_received") and getattr(self.app, "_is_alive", True):
                                    self.app.after(0, lambda f=files: self.app.on_ipc_received(f))
            except Exception as e:
                print(f"IPC client error: {e}")
            finally:
                try:
                    client.close()
                except Exception:
                    pass

    def stop(self):
        self.running = False
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass



def get_windows_clipboard_files() -> List[str]:
    """Extracts file and folder paths from the Windows clipboard if CF_HDROP is present."""
    files = []
    if not NATIVE_DND_SUPPORTED:
        return files
    try:
        user32 = getattr(ctypes.windll, "user32", None)
        shell32 = getattr(ctypes.windll, "shell32", None)
        if not user32 or not shell32:
            return files
        if not user32.OpenClipboard(None):
            return files
        try:
            if user32.IsClipboardFormatAvailable(CF_HDROP):
                h_drop = user32.GetClipboardData(CF_HDROP)
                if h_drop:
                    count = shell32.DragQueryFileW(h_drop, 0xFFFFFFFF, None, 0)
                    for i in range(count):
                        buf_len = shell32.DragQueryFileW(h_drop, i, None, 0)
                        buf = ctypes.create_unicode_buffer(buf_len + 1)
                        shell32.DragQueryFileW(h_drop, i, buf, buf_len + 1)
                        if buf.value:
                            files.append(buf.value)
        finally:
            user32.CloseClipboard()
    except Exception as e:
        print(f"Error reading clipboard files: {e}")
    return files


def is_explorer_context_menu_registered() -> bool:
    """Checks whether 'Send with AirBeam' is currently registered in HKCU Explorer context menus."""
    if not winreg:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\*\shell\AirBeam"):
            return True
    except Exception:
        return False


def package_folder_to_zip(folder_path: str, status_cb=None) -> Optional[str]:
    """
    Packages a directory into a fast, uncompressed (.zip) archive using ZIP_STORED.
    Preserves the full folder hierarchy and relative subdirectories without compression bottleneck.
    Saves archives to the isolated TEMP_STAGED_ZIPS_DIR folder.
    """
    if not folder_path or not os.path.isdir(folder_path):
        return None
    try:
        folder_path = os.path.abspath(folder_path)
        folder_name = os.path.basename(folder_path.rstrip("\\/"))
        if not folder_name:
            folder_name = "archive"
        staging_dir = TEMP_STAGED_ZIPS_DIR
        os.makedirs(staging_dir, exist_ok=True)
        zip_path = os.path.join(staging_dir, f"{folder_name}.zip")
        counter = 1
        while os.path.exists(zip_path):
            zip_path = os.path.join(staging_dir, f"{folder_name} ({counter}).zip")
            counter += 1

        if status_cb:
            try:
                status_cb(f"📦 Packaging folder '{folder_name}' into fast archive...")
            except Exception:
                pass

        base_dir = os.path.dirname(folder_path)
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
            for root, _, filenames in os.walk(folder_path):
                for fn in filenames:
                    file_full = os.path.join(root, fn)
                    if os.path.isfile(file_full):
                        arcname = os.path.relpath(file_full, base_dir).replace("\\", "/")
                        zf.write(file_full, arcname)
        return zip_path
    except Exception as e:
        print(f"Error packaging folder '{folder_path}' to zip: {e}")
        return None


def register_explorer_context_menu() -> bool:
    """Registers 'Send with AirBeam' into HKCU Explorer context menus (zero Admin rights required)."""
    if not winreg:
        return False
    try:
        resolved_exe = None
        if getattr(sys, "frozen", False):
            resolved_exe = sys.executable
        else:
            # Check installed/frozen mode in dist or root repo mode
            dist_exe = os.path.join(APP_ROOT, "dist", "AirBeam", "AirBeam.exe")
            root_exe = os.path.join(APP_ROOT, "AirBeam.exe")
            if os.path.exists(dist_exe) and "dist" in os.path.abspath(__file__):
                resolved_exe = dist_exe
            elif os.path.exists(root_exe):
                resolved_exe = root_exe
            elif os.path.exists(dist_exe):
                resolved_exe = dist_exe

        if resolved_exe and os.path.exists(resolved_exe):
            cmd = f'"{resolved_exe}" "%1"'
            icon = resolved_exe
        else:
            py_dir = os.path.dirname(sys.executable)
            pythonw = os.path.join(py_dir, "pythonw.exe")
            py_exe = pythonw if os.path.exists(pythonw) else sys.executable
            sender_script = os.path.abspath(__file__)
            cmd = f'"{py_exe}" "{sender_script}" "%1"'
            icon_candidate = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "airbeam.ico")
            icon = icon_candidate if os.path.exists(icon_candidate) else sys.executable

        for key_path in (r"Software\Classes\*\shell\AirBeam", r"Software\Classes\Directory\shell\AirBeam"):
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as k:
                winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "Send with AirBeam")
                winreg.SetValueEx(k, "Icon", 0, winreg.REG_SZ, icon)
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, f"{key_path}\\command") as k_cmd:
                winreg.SetValueEx(k_cmd, "", 0, winreg.REG_SZ, cmd)
        return True
    except Exception as e:
        print(f"Error registering Explorer context menu: {e}")
        return False


def unregister_explorer_context_menu() -> bool:
    """Removes 'Send with AirBeam' from HKCU Explorer context menus."""
    if not winreg:
        return False
    try:
        for parent_path in (r"Software\Classes\*\shell\AirBeam", r"Software\Classes\Directory\shell\AirBeam"):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, f"{parent_path}\\command")
            except FileNotFoundError:
                pass
            except Exception:
                pass
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, parent_path)
            except FileNotFoundError:
                pass
            except Exception:
                pass
        return True
    except Exception as e:
        print(f"Error unregistering Explorer context menu: {e}")
        return False


class NativeWindowsDropTarget:
    """
    Subclasses top-level and child Win32 HWNDs with explicit 64-bit ctypes prototypes
    to intercept WM_DROPFILES across the ENTIRE application window.
    Guards against duplicate subclassing and preserves callback lifetime to prevent
    infinite recursion (0xC00000FD) and memory crashes (0xC0000005).
    """
    def __init__(self, root, callback):
        self.root = root
        self.callback = callback
        self._hooked_hwnds: Dict[int, int] = {}  # hwnd -> original_wndproc
        self._last_drop_time = 0.0
        self.user32 = getattr(ctypes.windll, "user32", None) if NATIVE_DND_SUPPORTED else None
        self.shell32 = getattr(ctypes.windll, "shell32", None) if NATIVE_DND_SUPPORTED else None

        if not self.user32 or not self.shell32 or not WNDPROC_PROTO:
            return

        if hasattr(self.user32, "SetWindowLongPtrW"):
            self._set_wndproc = self.user32.SetWindowLongPtrW
            self._set_wndproc.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
            self._set_wndproc.restype = ctypes.c_ssize_t

            self._get_wndproc = self.user32.GetWindowLongPtrW
            self._get_wndproc.argtypes = [wintypes.HWND, ctypes.c_int]
            self._get_wndproc.restype = ctypes.c_ssize_t
        else:
            self._set_wndproc = self.user32.SetWindowLongW
            self._set_wndproc.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
            self._set_wndproc.restype = ctypes.c_long

            self._get_wndproc = self.user32.GetWindowLongW
            self._get_wndproc.argtypes = [wintypes.HWND, ctypes.c_int]
            self._get_wndproc.restype = ctypes.c_long

        self._call_wndproc = self.user32.CallWindowProcW
        self._call_wndproc.argtypes = [
            ctypes.c_ssize_t,
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM
        ]
        self._call_wndproc.restype = ctypes.c_ssize_t

        self._drag_accept_files = self.shell32.DragAcceptFiles
        self._drag_accept_files.argtypes = [wintypes.HWND, wintypes.BOOL]
        self._drag_accept_files.restype = None

        self._drag_query_file = self.shell32.DragQueryFileW
        self._drag_query_file.argtypes = [
            wintypes.WPARAM,
            wintypes.UINT,
            wintypes.LPWSTR,
            wintypes.UINT
        ]
        self._drag_query_file.restype = wintypes.UINT

        self._drag_finish = self.shell32.DragFinish
        self._drag_finish.argtypes = [wintypes.WPARAM]
        self._drag_finish.restype = None

        # Strong instance reference so the ctypes callback is never collected by Python's GC
        self._wndproc_cb = WNDPROC_PROTO(self._wnd_proc)
        self._wndproc_ptr = ctypes.cast(self._wndproc_cb, ctypes.c_void_p).value

    def _wnd_proc(self, hwnd, msg, wparam, lparam):
        if msg == WM_DROPFILES:
            h_drop = wparam
            file_paths = []
            try:
                count = self._drag_query_file(h_drop, 0xFFFFFFFF, None, 0)
                for i in range(count):
                    buf_len = self._drag_query_file(h_drop, i, None, 0)
                    buf = ctypes.create_unicode_buffer(buf_len + 1)
                    self._drag_query_file(h_drop, i, buf, buf_len + 1)
                    if buf.value:
                        file_paths.append(buf.value)
            except Exception as e:
                print(f"Error querying dropped files: {e}")
            finally:
                try:
                    self._drag_finish(h_drop)
                except Exception:
                    pass

            now = time.time()
            if file_paths and (now - self._last_drop_time) > 0.15:
                self._last_drop_time = now
                if self.callback:
                    self.root.after(0, lambda f=file_paths: self.callback(f))
            return 0

        orig_proc = self._hooked_hwnds.get(hwnd)
        if orig_proc:
            return self._call_wndproc(orig_proc, hwnd, msg, wparam, lparam)
        return self.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def hook_hwnd(self, hwnd):
        if not hwnd or not self.user32:
            return
        # Guard against duplicate subclassing on tab switch or re-hook
        if hwnd in self._hooked_hwnds:
            return
        try:
            curr_proc = self._get_wndproc(hwnd, GWLP_WNDPROC)
            if not curr_proc or curr_proc == self._wndproc_ptr:
                return
            self._hooked_hwnds[hwnd] = curr_proc
            self._drag_accept_files(hwnd, True)
            self._set_wndproc(hwnd, GWLP_WNDPROC, self._wndproc_ptr)
        except Exception:
            pass

    def hook_all(self):
        if not self.user32:
            return
        try:
            self.root.update_idletasks()
            client_hwnd = self.root.winfo_id()
            parent_hwnd = self.user32.GetParent(client_hwnd) or client_hwnd
            self.hook_hwnd(parent_hwnd)
            self.hook_hwnd(client_hwnd)

            enum_cb = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)(
                lambda h, l: (self.hook_hwnd(h), True)[1]
            )
            self.user32.EnumChildWindows(parent_hwnd, enum_cb, 0)
        except Exception:
            pass

    def unhook_all(self):
        if not self.user32:
            return
        for hwnd, orig_proc in list(self._hooked_hwnds.items()):
            try:
                self._drag_accept_files(hwnd, False)
                self._set_wndproc(hwnd, GWLP_WNDPROC, orig_proc)
            except Exception:
                pass
        self._hooked_hwnds.clear()



SESSION_NODE_ID = uuid.uuid4().hex[:8]

def sanitize_ntfs_filename(name: str) -> str:
    """Strips directory traversal and replaces illegal Windows NTFS characters (<>:"/\\|?* and control chars) with '_'."""
    if not name:
        return f"file_{int(time.time())}"
    clean = os.path.basename(name.replace("\\", "/").strip())
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', clean)
    clean = clean.rstrip(". ")
    if not clean:
        clean = f"file_{int(time.time())}"
    return clean

def get_all_local_ips() -> set:
    ips = {"127.0.0.1", "0.0.0.0", "192.168.137.1"}
    try:
        host = socket.gethostname()
        for ip in socket.gethostbyname_ex(host)[2]:
            if ip:
                ips.add(ip)
    except Exception:
        pass
    try:
        for item in socket.getaddrinfo(socket.gethostname(), None):
            if item[0] == socket.AF_INET and item[4][0]:
                ips.add(item[4][0])
    except Exception:
        pass
    try:
        GetIpAddrTable = ctypes.windll.iphlpapi.GetIpAddrTable
        buf = ctypes.create_string_buffer(65536)
        size = wintypes.ULONG(65536)
        if GetIpAddrTable(buf, ctypes.byref(size), 0) == 0:
            num = struct.unpack_from('I', buf.raw, 0)[0]
            for i in range(num):
                offset = 4 + i * 24
                ip = socket.inet_ntoa(buf.raw[offset:offset+4])
                if ip:
                    ips.add(ip)
    except Exception:
        pass
    try:
        local = get_local_ip()
        if local:
            ips.add(local)
    except Exception:
        pass
    return ips

class SocketStreamAdapter(io.RawIOBase):
    """Zero-copy raw socket stream adapter for streaming uncompressed zip data over HTTP sockets."""
    def __init__(self, wfile, record_cb=None):
        self.wfile = wfile
        self.record_cb = record_cb
        self._pos = 0

    def write(self, b):
        if not b:
            return 0
        self.wfile.write(b)
        n = len(b)
        self._pos += n
        if self.record_cb:
            self.record_cb(n)
        return n

    def seekable(self):
        return False

    def tell(self):
        return self._pos

mimetypes.add_type("application/vnd.android.package-archive", ".apk")

UDP_PORT = 7778
NIO_PORT = 7777
HTTP_PORT = 8080
APK_SERVER_PORT = 8888
IPHONE_PORTAL_PORT = 8080
IPHONE_PORTAL_PORTS = (8080, 8090)
AIRBEAM_ICLOUD_SHORTCUT_URL = "https://www.icloud.com/shortcuts/64fb6a4308124708937953f6fd8f9f62"
AIRBEAM_LOCAL_HOST = "airbeam.local" 
IPHONE_RECEIVED_DIR = os.path.join(APP_ROOT, "Received_From_iPhone")
IPHONE_CONFIG_FILE = os.path.join(APP_ROOT, "iphone_hotspot_config.json")
PC_RECEIVED_DIR = os.path.join(APP_ROOT, "Received_From_PC")
ANDROID_RECEIVED_DIR = os.path.join(APP_ROOT, "Received_From_Android")
os.makedirs(IPHONE_RECEIVED_DIR, exist_ok=True)
os.makedirs(PC_RECEIVED_DIR, exist_ok=True)
os.makedirs(ANDROID_RECEIVED_DIR, exist_ok=True)
DEFAULT_STRIPE_SIZE = 16 * 1024 * 1024  # 16 MB stripes
CHUNK_SLICE_BYTES = 4 * 1024 * 1024     # 4 MB smooth streaming slices
SOCKET_SNDBUF_SIZE = 16 * 1024 * 1024   # 16 MB TCP send buffer
SOCKET_RCVBUF_SIZE = 16 * 1024 * 1024   # 16 MB TCP receive buffer
PARALLEL_STREAMS = 8                    # Adaptive (8 for >= 512MB, 6 for >= 64MB, 4 for smaller)
HEADER_STRUCT = struct.Struct("!4sQIIQQ")  # 36 bytes: magic, transfer_id, chunk_index, total_chunks, chunk_offset, chunk_length

def get_local_ip():
    # 1. Try socket connection to public DNS (fastest when internet connected)
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127.") and not ip.startswith("169.254.") and not ip.startswith("192.168.100."):
            return ip
    except Exception:
        pass

    # 2. Try socket getaddrinfo for local hostname (works completely offline / hotspot!)
    try:
        hostname = socket.gethostname()
        for item in socket.getaddrinfo(hostname, None):
            if item[0] == socket.AF_INET:
                ip = item[4][0]
                if ip and not ip.startswith("127.") and not ip.startswith("169.254.") and not ip.startswith("192.168.100."):
                    return ip
    except Exception:
        pass

    # 3. Try PowerShell Get-NetIPAddress on active Wi-Fi interface (filtering dummy loopback)
    try:
        cmd = ["powershell", "-NoProfile", "-Command",
               "Get-NetIPAddress -AddressFamily IPv4 -InterfaceAlias 'Wi-Fi*' -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -notlike '169.254.*' -and $_.IPAddress -notlike '192.168.100.*' } | Select-Object -ExpandProperty IPAddress"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
        for line in res.stdout.splitlines():
            ip = line.strip()
            if ip and not ip.startswith("127.") and not ip.startswith("169.254.") and not ip.startswith("192.168.100."):
                return ip
    except Exception:
        pass

    # 4. Check if Windows Hotspot is running on virtual adapter (192.168.137.1)
    try:
        cmd = ["powershell", "-NoProfile", "-Command",
               "Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -like '192.168.137.*' } | Select-Object -ExpandProperty IPAddress -First 1"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=2)
        for line in res.stdout.splitlines():
            ip = line.strip()
            if ip and ip.startswith("192.168.137."):
                return ip
    except Exception:
        pass

    # 5. Check any active non-loopback IPv4 address
    try:
        cmd = ["powershell", "-NoProfile", "-Command",
               "Get-NetIPAddress -AddressFamily IPv4 -InterfaceAlias '*' -ErrorAction SilentlyContinue | Where-Object { $_.InterfaceAlias -notlike '*Loopback*' -and $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' -and $_.IPAddress -notlike '192.168.100.*' } | Select-Object -ExpandProperty IPAddress -First 1"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=2)
        for line in res.stdout.splitlines():
            ip = line.strip()
            if ip and not ip.startswith("127.") and not ip.startswith("169.254.") and not ip.startswith("192.168.100."):
                return ip
    except Exception:
        pass

    return "127.0.0.1"

def format_bytes(size):
    if size < 1024:
        return f"{int(size)} B"
    for unit in ['KB', 'MB', 'GB', 'TB']:
        size /= 1024.0
        if size < 1024.0:
            return f"{size:.1f} {unit}"
    return f"{size:.1f} PB"

def format_speed(bps):
    if bps < 1.0:
        return "0 B/s"
    elif bps < 1024.0:
        return f"{int(bps)} B/s"
    elif bps < 1024.0 * 1024.0:
        return f"{bps / 1024.0:.1f} KB/s"
    elif bps < 1024.0 * 1024.0 * 1024.0:
        return f"{bps / (1024.0 * 1024.0):.1f} MB/s"
    else:
        return f"{bps / (1024.0 * 1024.0 * 1024.0):.2f} GB/s"

def format_speed_with_mbps(bps):
    if bps < 1.0:
        return "0.0 MB/s (0 Mbps)"
    mb_s = bps / (1024.0 * 1024.0)
    mbps = (bps * 8.0) / 1_000_000.0
    return f"{mb_s:.1f} MB/s ({int(mbps)} Mbps)"

def get_file_type_icon(filepath):
    """Returns a modern categorical emoji icon for a filepath."""
    if os.path.isdir(filepath) or filepath.endswith(".zip_temp"):
        return "📁"
    ext = os.path.splitext(filepath)[1].lower()
    if ext in (".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".iso", ".dmg", ".tgz"):
        return "📦"
    elif ext in (".mp4", ".mkv", ".avi", ".mov", ".wmv", ".webm", ".flv", ".m4v", ".ts", ".3gp", ".m4s"):
        return "🎬"
    elif ext in (".mp3", ".wav", ".flac", ".aac", ".m4a", ".ogg", ".wma", ".opus", ".alac", ".aiff"):
        return "🎵"
    elif ext in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg", ".tiff", ".heic", ".heif", ".raw", ".dng"):
        return "🖼️"
    elif ext in (".pdf", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt", ".txt", ".rtf", ".odt", ".csv", ".md"):
        return "📄"
    elif ext in (".exe", ".msi", ".apk", ".bat", ".cmd", ".sh", ".ps1", ".vbs"):
        return "⚡"
    elif ext in (".py", ".java", ".cpp", ".c", ".h", ".cs", ".rs", ".go", ".html", ".css", ".js", ".ts", ".json", ".xml", ".yaml", ".yml", ".sql"):
        return "💻"
    return "📎"

def format_file_list_entry(filepath, size=None):
    """Formats a file list entry with rich icon, clean padding, and humanized size."""
    icon = get_file_type_icon(filepath)
    name = os.path.basename(filepath)
    if size is not None:
        return f"  {icon}  {name}    •   {format_bytes(size)}"
    return f"  {icon}  {name}"

def bind_button_hover(btn, normal_bg=None, hover_bg=None, normal_fg=None, hover_fg=None):
    """Adds smooth hover highlight to any tk.Button with dynamic active state support."""
    if not isinstance(btn, tk.Button):
        return
    btn._normal_bg = normal_bg or btn.cget("bg")
    btn._normal_fg = normal_fg or btn.cget("fg")
    btn._hover_bg = hover_bg or "#475569"
    btn._hover_fg = hover_fg or "#ffffff"
    btn._cur_bg = btn._normal_bg
    btn._cur_fg = btn._normal_fg

    def on_enter(e):
        try:
            if btn.cget("state") != "disabled":
                cur_bg = getattr(btn, "_cur_bg", btn._normal_bg)
                if cur_bg == "#0284c7":
                    btn.config(bg="#0369a1", fg="#ffffff")
                elif cur_bg == "#10b981":
                    btn.config(bg="#059669", fg="#ffffff")
                elif cur_bg == "#1e293b":
                    btn.config(bg="#334155", fg="#38bdf8")
                elif cur_bg == "#065f46":
                    btn.config(bg="#047857", fg="#6ee7b7")
                elif cur_bg == "#7f1d1d":
                    btn.config(bg="#991b1b", fg="#ffffff")
                else:
                    btn.config(bg=btn._hover_bg, fg=btn._hover_fg)
        except Exception:
            pass

    def on_leave(e):
        try:
            cur_bg = getattr(btn, "_cur_bg", btn._normal_bg)
            cur_fg = getattr(btn, "_cur_fg", btn._normal_fg)
            btn.config(bg=cur_bg, fg=cur_fg)
        except Exception:
            pass

    btn.bind("<Enter>", on_enter, add="+")
    btn.bind("<Leave>", on_leave, add="+")


def format_eta(seconds):
    if seconds <= 0:
        return "00:00"
    if seconds >= 3600:
        h = seconds // 3600
        m = (seconds % 3600) // 60
        s = seconds % 60
        return f"{h:02d}:{m:02d}:{s:02d}"
    m = seconds // 60
    s = seconds % 60
    return f"{m:02d}:{s:02d}"

def parse_wifi_telemetry():
    """
    Parses 'netsh wlan show interfaces' for active Wi-Fi link parameters:
    SSID, Band, Channel, Link Rate (Mbps), Signal (%).
    """
    try:
        res = subprocess.run(["netsh", "wlan", "show", "interfaces"], capture_output=True, text=True, timeout=2)
        data = {}
        for line in res.stdout.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                data[k.strip().lower()] = v.strip()

        state = data.get("state", "").lower()
        if state != "connected":
            cur_prof = get_current_wifi_profile()
            if cur_prof:
                link_speed = "Auto"
                try:
                    c_cmd = ["powershell", "-NoProfile", "-Command",
                             "(Get-NetAdapter -Name 'Wi-Fi*' -ErrorAction SilentlyContinue | Select-Object -First 1).LinkSpeed"]
                    c_res = subprocess.run(c_cmd, capture_output=True, text=True, timeout=2)
                    if c_res.stdout.strip():
                        link_speed = c_res.stdout.strip()
                except Exception:
                    pass
                return {
                    "connected": True,
                    "ssid": cur_prof,
                    "band": "Wi-Fi",
                    "channel": "",
                    "rate": link_speed,
                    "signal": "Good",
                    "is_airbeam": (cur_prof.lower() == "airbeam")
                }
            return {"connected": False, "state": state or "disconnected"}

        ssid = data.get("ssid", "Unknown")
        radio = data.get("radio type", "")
        band = data.get("band", "")
        channel = data.get("channel", "")
        rx_rate = data.get("receive rate (mbps)", "")
        tx_rate = data.get("transmit rate (mbps)", "")
        signal = data.get("signal", "")

        # Infer band if not explicit
        if not band:
            if radio in ("802.11ax", "802.11ac", "802.11a"):
                band = "5 GHz"
            elif channel and channel.isdigit() and int(channel) > 14:
                band = "5 GHz"
            else:
                band = "2.4 GHz"

        rate_val = rx_rate or tx_rate or "0"
        return {
            "connected": True,
            "ssid": ssid,
            "band": band,
            "channel": channel,
            "rate": rate_val,
            "signal": signal,
            "is_airbeam": (ssid.lower() == "airbeam")
        }
    except Exception:
        return {"connected": False, "state": "unknown"}

class HotspotToggleSwitch(tk.Canvas):
    """
    Animated Custom Toggle Switch Widget with sliding pill track.
    #475569 Slate Gray when OFF, #10B981 Emerald Green when ON.
    """
    def __init__(self, parent, command=None, width=52, height=26, bg="#162032"):
        super().__init__(parent, width=width, height=height, bg=bg, highlightthickness=0, cursor="hand2")
        self.width = width
        self.height = height
        self.command = command
        self.is_on = False
        self.anim_pos = 0.0  # 0.0 = OFF (left), 1.0 = ON (right)
        self._animating = False

        self.bind("<Button-1>", self._on_click)
        self._draw()

    @property
    def state(self):
        return self.is_on

    def _draw(self):
        self.delete("all")
        r = self.height / 2
        # Interpolate color: OFF: #475569 (71, 85, 105), ON: #10B981 (16, 185, 129)
        r_c = int(71 + (16 - 71) * self.anim_pos)
        g_c = int(85 + (185 - 85) * self.anim_pos)
        b_c = int(105 + (129 - 105) * self.anim_pos)
        track_color = f"#{r_c:02x}{g_c:02x}{b_c:02x}"

        # Draw rounded pill track
        self.create_oval(1, 1, self.height - 1, self.height - 1, fill=track_color, outline=track_color)
        self.create_oval(self.width - self.height + 1, 1, self.width - 1, self.height - 1, fill=track_color, outline=track_color)
        self.create_rectangle(r, 1, self.width - r, self.height - 1, fill=track_color, outline=track_color)

        # Sliding white thumb circle
        thumb_padding = 3
        thumb_radius = r - thumb_padding
        travel = self.width - 2 * r
        center_x = r + travel * self.anim_pos
        center_y = r
        self.create_oval(
            center_x - thumb_radius, center_y - thumb_radius,
            center_x + thumb_radius, center_y + thumb_radius,
            fill="#FFFFFF", outline="#FFFFFF"
        )

    def _on_click(self, event=None):
        new_state = not self.is_on
        self.set_state(new_state, trigger_callback=True)

    def set_state(self, state, trigger_callback=False, animated=True):
        if self.is_on == state and not self._animating:
            return
        self.is_on = bool(state)
        target = 1.0 if self.is_on else 0.0
        if animated:
            self._animate_to(target)
        else:
            self.anim_pos = target
            self._draw()
        if trigger_callback and self.command:
            self.after(10, lambda: self.command(self.is_on))

    def _animate_to(self, target):
        step = 0.25 if target > self.anim_pos else -0.25
        new_pos = self.anim_pos + step
        if (step > 0 and new_pos >= target) or (step < 0 and new_pos <= target):
            self.anim_pos = target
            self._animating = False
            self._draw()
        else:
            self.anim_pos = new_pos
            self._animating = True
            self._draw()
            self.after(16, lambda: self._animate_to(target))

def get_connected_hotspot_client_ips():
    ips = []
    try:
        proc = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=1)
        in_hotspot_section = False
        for line in proc.stdout.splitlines():
            line = line.strip()
            if "192.168.137.1" in line:
                in_hotspot_section = True
                continue
            elif line.startswith("Interface:"):
                in_hotspot_section = False
                continue
            if in_hotspot_section:
                parts = line.split()
                if len(parts) >= 2:
                    ip = parts[0]
                    if ip.startswith("192.168.137.") and not ip.endswith(".1") and not ip.endswith(".255"):
                        ips.append(ip)
    except Exception:
        pass
    return ips

def find_hotspot_device_ip():
    """Finds the Android device's IP on dynamic Wi-Fi gateway, 192.168.43.1, 192.168.137.x, or LAN mDNS (strictly excluding this PC's own IPs)."""
    local_ips = get_all_local_ips()
    probe_candidates = []
    gw = get_wifi_gateway_ip()
    if gw and gw not in local_ips and gw not in probe_candidates and not gw.startswith(('127.', '169.254.', '0.', '192.168.100.')):
        probe_candidates.append(gw)

    for ip in ("192.168.43.1", "10.150.131.50"):
        if ip not in local_ips and ip not in probe_candidates:
            probe_candidates.append(ip)

    for mdns_host in ("airbeam-android.local", "airbeam-tablet.local", "airbeam.local"):
        try:
            mdns = socket.gethostbyname(mdns_host)
            # Strictly reject this PC's own IPs and loopback/link-local/carrier IPs
            if mdns and mdns not in local_ips and mdns not in probe_candidates and not mdns.startswith(('127.', '169.254.', '0.', '192.168.100.')):
                if mdns.startswith(('192.168.', '172.20.10.')) or mdns == "10.150.131.50":
                    probe_candidates.append(mdns)
        except Exception:
            pass

    # Probe NIO_PORT (7777) only so home Wi-Fi routers (often open on 8080) are never mistaken for Android
    for tip in probe_candidates:
        if tip in local_ips:
            continue
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(0.25)
            if s.connect_ex((tip, NIO_PORT)) == 0:
                s.close()
                return tip
            s.close()
        except Exception:
            pass

    # Only scan 192.168.137.x when Windows Mobile Hotspot adapter is actually active
    has_win_hotspot = False
    try:
        GetIpAddrTable = ctypes.windll.iphlpapi.GetIpAddrTable
        buf = ctypes.create_string_buffer(65536)
        size = wintypes.ULONG(65536)
        if GetIpAddrTable(buf, ctypes.byref(size), 0) == 0:
            num = struct.unpack_from('I', buf.raw, 0)[0]
            for i in range(num):
                ip = socket.inet_ntoa(buf.raw[4 + i * 24 : 8 + i * 24])
                if ip == "192.168.137.1":
                    has_win_hotspot = True
                    break
    except Exception:
        has_win_hotspot = True

    if not has_win_hotspot:
        return None

    # 1. First probe any IPs in Windows ARP table for 192.168.137.x
    clients = get_connected_hotspot_client_ips()
    for ip in clients:
        if ip in local_ips:
            continue
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(0.20)
            if s.connect_ex((ip, NIO_PORT)) == 0:
                s.close()
                return ip
            s.close()
        except Exception:
            pass

    # 2. Fast multi-threaded TCP sweep on 192.168.137.2 - 254 (Port 7777)
    def probe(ip):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.20)
        try:
            if s.connect_ex((ip, NIO_PORT)) == 0:
                return ip
        except Exception:
            pass
        finally:
            s.close()
        return None

    test_ips = [f"192.168.137.{i}" for i in range(2, 255)]
    with ThreadPoolExecutor(max_workers=60) as pool:
        for res in pool.map(probe, test_ips):
            if res and res not in local_ips:
                return res
    return None

PREVIOUS_WIFI_SSID = None

def ensure_windows_airbeam_profile(ssid="airbeam", password="airbeam123"):
    """Installs or updates the Windows Wi-Fi profile for given SSID & password inside the app folder."""
    profile_xml = f"""<?xml version="1.0"?>
<WLANProfile xmlns="http://www.microsoft.com/networking/WLAN/profile/v1">
    <name>{ssid}</name>
    <SSIDConfig>
        <SSID>
            <name>{ssid}</name>
        </SSID>
    </SSIDConfig>
    <connectionType>ESS</connectionType>
    <connectionMode>manual</connectionMode>
    <MSM>
        <security>
            <authEncryption>
                <authentication>WPA2PSK</authentication>
                <encryption>AES</encryption>
                <useOneX>false</useOneX>
            </authEncryption>
            <sharedKey>
                <keyType>passPhrase</keyType>
                <protected>false</protected>
                <keyMaterial>{password}</keyMaterial>
            </sharedKey>
        </security>
    </MSM>
</WLANProfile>"""
    tmp_path = os.path.join(APP_ROOT, f"{ssid}_wifi_profile.xml")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(profile_xml)
        subprocess.run(["netsh", "wlan", "add", "profile", f"filename={tmp_path}", "user=current"], capture_output=True, timeout=3)
    except Exception as e:
        print(f"Error ensuring Wi-Fi profile: {e}")
    finally:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass

def save_last_home_wifi(profile_name: str):
    """Persists the detected home Wi-Fi profile name to disk."""
    if not profile_name or profile_name.strip().lower() == "airbeam":
        return
    try:
        with open(LAST_HOME_WIFI_FILE, "w", encoding="utf-8") as f:
            f.write(profile_name.strip())
    except Exception as e:
        print(f"Error saving last home wifi: {e}")

def is_hotspot_profile_name(name: str) -> bool:
    if not name:
        return False
    nl = name.strip().lower()
    return any(k in nl for k in ("airbeam", "iphone", "hotspot", "galaxy", "redmi", "realme", "android"))

def native_wlan_connect(profile_name: str) -> Tuple[bool, int]:
    """Connects Windows Wi-Fi to a specified profile using native wlanapi.dll.
    Bypasses netsh elevation and Windows 11 location privacy restrictions.
    """
    import ctypes
    from ctypes import wintypes

    wlan = ctypes.windll.wlanapi
    handle = wintypes.HANDLE()
    negotiated = wintypes.DWORD()
    ret = wlan.WlanOpenHandle(2, None, ctypes.byref(negotiated), ctypes.byref(handle))
    if ret != 0:
        return False, ret

    try:
        class GUID(ctypes.Structure):
            _fields_ = [
                ('Data1', wintypes.DWORD),
                ('Data2', wintypes.WORD),
                ('Data3', wintypes.WORD),
                ('Data4', ctypes.c_byte * 8)
            ]

        class WLAN_INTERFACE_INFO(ctypes.Structure):
            _fields_ = [
                ('InterfaceGuid', GUID),
                ('strInterfaceDescription', wintypes.WCHAR * 256),
                ('isState', wintypes.DWORD)
            ]

        class WLAN_INTERFACE_INFO_LIST(ctypes.Structure):
            _fields_ = [
                ('dwNumberOfItems', wintypes.DWORD),
                ('dwIndex', wintypes.DWORD),
                ('InterfaceInfo', WLAN_INTERFACE_INFO * 1)
            ]

        info_list_ptr = ctypes.POINTER(WLAN_INTERFACE_INFO_LIST)()
        ret = wlan.WlanEnumInterfaces(handle, None, ctypes.byref(info_list_ptr))
        if ret != 0 or info_list_ptr.contents.dwNumberOfItems == 0:
            return False, ret

        guid = info_list_ptr.contents.InterfaceInfo[0].InterfaceGuid

        class WLAN_CONNECTION_PARAMETERS(ctypes.Structure):
            _fields_ = [
                ('wlanConnectionMode', ctypes.c_uint32),
                ('padding', ctypes.c_uint32),
                ('strProfile', wintypes.LPCWSTR),
                ('pDot11Ssid', ctypes.c_void_p),
                ('pDesiredBssidList', ctypes.c_void_p),
                ('dot11BssType', ctypes.c_uint32),
                ('dwFlags', ctypes.c_uint32)
            ]

        conn_params = WLAN_CONNECTION_PARAMETERS()
        conn_params.wlanConnectionMode = 0 # wlan_connection_mode_profile
        conn_params.padding = 0
        conn_params.strProfile = profile_name
        conn_params.pDot11Ssid = None
        conn_params.pDesiredBssidList = None
        conn_params.dot11BssType = 1 # dot11_BSS_type_infrastructure
        conn_params.dwFlags = 0

        ret = wlan.WlanConnect(handle, ctypes.byref(guid), ctypes.byref(conn_params), None)
        return ret == 0, ret
    except Exception as e:
        print(f"native_wlan_connect error: {e}")
        return False, -1
    finally:
        wlan.WlanCloseHandle(handle, None)

def native_wlan_disconnect() -> bool:
    """Disconnects Windows Wi-Fi using native wlanapi.dll."""
    import ctypes
    from ctypes import wintypes

    wlan = ctypes.windll.wlanapi
    handle = wintypes.HANDLE()
    negotiated = wintypes.DWORD()
    ret = wlan.WlanOpenHandle(2, None, ctypes.byref(negotiated), ctypes.byref(handle))
    if ret != 0:
        return False

    try:
        class GUID(ctypes.Structure):
            _fields_ = [('Data1', wintypes.DWORD), ('Data2', wintypes.WORD), ('Data3', wintypes.WORD), ('Data4', ctypes.c_byte * 8)]
        class WLAN_INTERFACE_INFO(ctypes.Structure):
            _fields_ = [('InterfaceGuid', GUID), ('strInterfaceDescription', wintypes.WCHAR * 256), ('isState', wintypes.DWORD)]
        class WLAN_INTERFACE_INFO_LIST(ctypes.Structure):
            _fields_ = [('dwNumberOfItems', wintypes.DWORD), ('dwIndex', wintypes.DWORD), ('InterfaceInfo', WLAN_INTERFACE_INFO * 1)]
        info_list_ptr = ctypes.POINTER(WLAN_INTERFACE_INFO_LIST)()
        if wlan.WlanEnumInterfaces(handle, None, ctypes.byref(info_list_ptr)) != 0:
            return False
        guid = info_list_ptr.contents.InterfaceInfo[0].InterfaceGuid
        ret = wlan.WlanDisconnect(handle, ctypes.byref(guid), None)
        return ret == 0
    except Exception:
        return False
    finally:
        wlan.WlanCloseHandle(handle, None)

def find_matching_saved_wifi_profile(target_ssid: str) -> Optional[str]:
    """Finds a matching saved Windows Wi-Fi profile, handling:
    1. Exact match
    2. Case-insensitive match
    3. Unicode apostrophe vs ASCII apostrophe normalization (e.g. \u2019 vs ')
    """
    if not target_ssid:
        return None

    saved_profiles = []
    try:
        res = subprocess.run(["netsh", "wlan", "show", "profiles"], capture_output=True, text=True, timeout=3)
        for line in res.stdout.splitlines():
            m = re.match(r"^\s*(?:All|Current)\s*User Profile\s*:\s*(.+)$", line, re.IGNORECASE)
            if m:
                prof = m.group(1).strip()
                if prof and prof not in saved_profiles:
                    saved_profiles.append(prof)
    except Exception:
        pass

    target_norm = target_ssid.replace("\u2019", "'").replace("`", "'").strip().lower()

    # Exact match first
    for p in saved_profiles:
        if p == target_ssid:
            return p

    # Normalized match
    for p in saved_profiles:
        p_norm = p.replace("\u2019", "'").replace("`", "'").strip().lower()
        if p_norm == target_norm:
            return p

    # Substring match if name is unique enough (e.g. "iphone" in name)
    for p in saved_profiles:
        p_norm = p.replace("\u2019", "'").replace("`", "'").strip().lower()
        if target_norm in p_norm or p_norm in target_norm:
            return p

    return None

def get_current_wifi_profile() -> Optional[str]:
    r"""
    Extracts the active Wi-Fi profile or network name.
    1. Queries PowerShell Get-NetConnectionProfile for Wi-Fi interface (fast & works without elevation/location).
    2. Falls back to 'netsh wlan show interfaces'.
    """
    try:
        cmd = ["powershell", "-NoProfile", "-Command",
               "(Get-NetConnectionProfile -InterfaceAlias 'Wi-Fi*' -ErrorAction SilentlyContinue).Name"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=2)
        val = res.stdout.strip()
        if val:
            return val
    except Exception:
        pass

    try:
        res = subprocess.run(["netsh", "wlan", "show", "interfaces"], capture_output=True, text=True, timeout=2)
        for line in res.stdout.splitlines():
            m = re.match(r"^\s*Profile\s*:\s*(.+)$", line)
            if m:
                val = m.group(1).strip()
                if val and val.lower() != "<none>":
                    return val
        for line in res.stdout.splitlines():
            if line.strip().lower().startswith("bssid"):
                continue
            m = re.match(r"^\s*SSID\s*:\s*(.+)$", line)
            if m:
                val = m.group(1).strip()
                if val and val.lower() != "<none>":
                    return val
    except Exception:
        pass

    return None

get_current_wifi_connection = get_current_wifi_profile

def get_best_home_wifi_profile(app_instance=None) -> Optional[str]:
    r"""
    Resolves the user's home Wi-Fi profile:
    1. Checks in-memory previous_wifi_ssid (if not a hotspot).
    2. Otherwise reads last_home_wifi.txt if it exists.
    3. Otherwise runs netsh wlan show profiles, extracts saved profiles, filters out hotspots.
    4. Defaults safely to Orange-youssef.
    """
    # 1. In-memory profile
    cand = None
    if app_instance is not None:
        cand = getattr(app_instance, "previous_wifi_ssid", None)
    if not cand:
        global PREVIOUS_WIFI_SSID
        cand = PREVIOUS_WIFI_SSID
    if cand and not is_hotspot_profile_name(cand):
        return cand.strip()

    # 2. Disk persistence (last_home_wifi.txt)
    if os.path.exists(LAST_HOME_WIFI_FILE):
        try:
            with open(LAST_HOME_WIFI_FILE, "r", encoding="utf-8") as f:
                saved = f.read().strip()
                if saved and not is_hotspot_profile_name(saved):
                    return saved
        except Exception:
            pass

    # 3. Query netsh wlan show profiles for saved user profiles
    try:
        res = subprocess.run(["netsh", "wlan", "show", "profiles"], capture_output=True, text=True, timeout=3)
        for line in res.stdout.splitlines():
            m = re.match(r"^\s*(?:All|Current)\s*User Profile\s*:\s*(.+)$", line, re.IGNORECASE)
            if m:
                prof = m.group(1).strip()
                if prof and not is_hotspot_profile_name(prof):
                    return prof
    except Exception:
        pass

    return "Orange-youssef"

def get_wifi_gateway_ip():
    """Queries the default gateway IP on the Wi-Fi interface (tablet DHCP gateway)."""
    # 1. Fast ipconfig parse (~10-15ms)
    try:
        out = subprocess.check_output('ipconfig', text=True, stderr=subprocess.DEVNULL)
        wifi_block = False
        for line in out.splitlines():
            lower = line.lower()
            if 'wireless' in lower or 'wi-fi' in lower:
                wifi_block = True
            elif wifi_block and 'adapter' in lower and 'wi-fi' not in lower and 'wireless' not in lower:
                wifi_block = False
            elif wifi_block and 'default gateway' in lower:
                m = re.search(r'default gateway[ .:]+([0-9\.]+)', line, re.IGNORECASE)
                if m:
                    gw = m.group(1).strip()
                    if gw and gw != '0.0.0.0' and len(gw.split('.')) == 4:
                        return gw
    except Exception:
        pass

    # 2. PowerShell fallback
    try:
        cmd = ["powershell", "-NoProfile", "-Command",
               "(Get-NetIPConfiguration -InterfaceAlias 'Wi-Fi*').IPv4DefaultGateway.NextHop"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
        for line in res.stdout.splitlines():
            ip = line.strip()
            if ip and ip != "0.0.0.0" and len(ip.split(".")) == 4:
                return ip
    except Exception:
        pass
    return None

def connect_windows_to_airbeam(ssid="airbeam", password="airbeam123", app_instance=None):
    """
    Records previous Wi-Fi profile, disconnects from it, auto-generates profile, and connects to airbeam.
    """
    global PREVIOUS_WIFI_SSID
    current_net = get_current_wifi_profile()
    if current_net and current_net.strip().lower() != ssid.lower():
        PREVIOUS_WIFI_SSID = current_net.strip()
        save_last_home_wifi(PREVIOUS_WIFI_SSID)
        if app_instance is not None:
            app_instance.previous_wifi_ssid = PREVIOUS_WIFI_SSID
        try:
            subprocess.run(["netsh", "wlan", "disconnect"], capture_output=True, timeout=2)
            time.sleep(1.2)
        except Exception:
            pass
    elif current_net and current_net.strip().lower() == ssid.lower():
        return True

    # Ensure profile is registered via user=current before connecting
    ensure_windows_airbeam_profile(ssid=ssid, password=password)
    try:
        subprocess.run(["netsh", "wlan", "set", "profileparameter", f"name={ssid}", "connectionmode=manual"], capture_output=True, timeout=2)
        subprocess.run(["netsh", "wlan", "connect", f"name={ssid}", f"ssid={ssid}"], capture_output=True, timeout=3)
        if app_instance is not None:
            app_instance.connected_to_airbeam = True
        return True
    except Exception as e:
        print(f"Error connecting to {ssid}: {e}")
        return False

_EXIT_CLEANUP_DONE = False

def cleanup_airbeam_wifi_on_exit(app_instance=None):
    """
    Disconnects from airbeam, ensures manual connection mode, and reconnects to home Wi-Fi.
    Synchronously performs netsh wlan disconnect in ~90ms so the PC immediately disconnects
    from airbeam before exit, then spawns a detached background PowerShell process to handle
    the Intel AX201 deauth settling delay (1.5s) and reconnect to the home Wi-Fi network.
    """
    global _EXIT_CLEANUP_DONE
    if _EXIT_CLEANUP_DONE:
        return
    _EXIT_CLEANUP_DONE = True

    home_profile = get_best_home_wifi_profile(app_instance)

    # Check whether the app or system is on airbeam or offline hotspot
    is_on_airbeam = False
    is_offline_hotspot = False
    if app_instance is not None:
        switch = getattr(app_instance, "hotspot_switch", None)
        if switch and getattr(switch, "is_on", False):
            is_on_airbeam = True
        if getattr(app_instance, "connected_to_airbeam", False):
            is_on_airbeam = True
        if getattr(app_instance, "connected_to_iphone_hotspot", False):
            is_on_airbeam = True
        offline_sw = getattr(app_instance, "offline_hotspot_loopback_switch", None)
        if (offline_sw and getattr(offline_sw, "is_on", False)) or getattr(app_instance, "offline_hotspot_active", False):
            is_offline_hotspot = True
        try:
            if is_offline_hotspot:
                WindowsHotspotController.stop_offline_loopback_hotspot(async_mode=True)
            else:
                WindowsHotspotController.stop_hotspot(async_mode=True)
        except Exception:
            pass
        portal = getattr(app_instance, "iphone_portal", None)
        if portal:
            try: portal.stop()
            except: pass
        mdns = getattr(app_instance, "mdns_responder", None)
        if mdns:
            try: mdns.stop()
            except: pass

    cur = get_current_wifi_profile()
    if cur and cur.lower() == "airbeam":
        is_on_airbeam = True
    elif cur and home_profile and cur.lower() != home_profile.lower():
        is_on_airbeam = True
    elif not cur:
        if app_instance is not None:
            mode = getattr(app_instance, "connection_mode", None)
            if mode and mode.get() == "TABLET_HOTSPOT":
                is_on_airbeam = True

    # 1. ALWAYS set airbeam & iPhone profiles to manual mode so they never auto-connect
    try:
        subprocess.run(["netsh", "wlan", "set", "profileparameter", "name=airbeam", "connectionmode=manual"], capture_output=True, timeout=2)
        if app_instance is not None:
            ip_ssid = getattr(app_instance, "iphone_hotspot_ssid", None)
            if ip_ssid:
                subprocess.run(["netsh", "wlan", "set", "profileparameter", f"name={ip_ssid}", "connectionmode=manual"], capture_output=True, timeout=2)
    except Exception:
        pass

    # 2. If connected to airbeam or hotspot, disconnect synchronously RIGHT NOW in Python (takes ~90ms)
    if is_on_airbeam:
        try:
            native_wlan_disconnect()
            time.sleep(0.5)
        except Exception:
            pass

    # 3. If home_profile exists, set it to auto-connect immediately and connect natively
    if home_profile:
        try:
            subprocess.run(["netsh", "wlan", "set", "profileparameter", f"name={home_profile}", "connectionmode=auto"], capture_output=True, timeout=2)
            native_wlan_connect(home_profile)
        except Exception:
            pass

        # 4. Spawn detached, silent background PowerShell process to reconnect to home Wi-Fi
        #    after the Intel AX201 1.5s deauthentication settling delay
        escaped_home = home_profile.replace('"', '`"')
        ps_lines = [
            "Start-Sleep -Milliseconds 1500",
            "for ($i = 0; $i -lt 4; $i++) {",
            f'    netsh wlan connect name="{escaped_home}"',
            "    Start-Sleep -Milliseconds 1500",
            '    $curProf = (Get-NetConnectionProfile -InterfaceAlias "Wi-Fi*" -ErrorAction SilentlyContinue).Name',
            f'    if ($curProf -eq "{escaped_home}") {{ break }}',
            "}"
        ]
        if is_offline_hotspot:
            ps_lines.append(
                "$la = Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object { $_.InterfaceDescription -like '*Loopback*' -or $_.Name -like '*Loopback*' } | Select-Object -First 1; if ($la) { Disable-NetAdapter -Name $la.Name -Confirm:$false -ErrorAction SilentlyContinue }"
            )
        ps_script = "\n".join(ps_lines)
        enc = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")

        detached_flags = 0x08000000 | 0x00000008 | 0x00000200
        try:
            subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc],
                creationflags=detached_flags,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True
            )
        except Exception as e:
            print(f"Error launching detached Wi-Fi restore: {e}")

atexit.register(cleanup_airbeam_wifi_on_exit)

# --- WinRT Mobile Hotspot Controller (Auto 5 GHz -> 2.4 GHz) ---
class WindowsHotspotController:
    PS_SCRIPT = r"""
try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    [Windows.Foundation.IAsyncAction, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
    [Windows.Networking.Connectivity.NetworkInformation, Windows.Networking.Connectivity, ContentType=WindowsRuntime] | Out-Null
    [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager, Windows.Networking.NetworkOperators, ContentType=WindowsRuntime] | Out-Null
    [Windows.Networking.NetworkOperators.TetheringWiFiBand, Windows.Networking.NetworkOperators, ContentType=WindowsRuntime] | Out-Null
    [Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult, Windows.Networking.NetworkOperators, ContentType=WindowsRuntime] | Out-Null

    # Firewall inbound rules for AirBeam ports (including iOS portal 8080/8090, mDNS 5353, DNS 53)
    try {
        netsh advfirewall firewall add rule name="AirBeam iOS Web Portal" dir=in action=allow protocol=TCP localport=8090 profile=any 2>$null | Out-Null
        netsh advfirewall firewall add rule name="AirBeam iOS Web Portal 8080" dir=in action=allow protocol=TCP localport=8080 profile=any 2>$null | Out-Null
        netsh advfirewall firewall add rule name="AirBeam High-Speed Transfer" dir=in action=allow protocol=TCP localport=7777 profile=any 2>$null | Out-Null
        netsh advfirewall firewall add rule name="AirBeam APK Server" dir=in action=allow protocol=TCP localport=8888 profile=any 2>$null | Out-Null
        netsh advfirewall firewall add rule name="AirBeam UDP Discovery" dir=in action=allow protocol=UDP localport=7778 profile=any 2>$null | Out-Null
        netsh advfirewall firewall add rule name="AirBeam mDNS Discovery" dir=in action=allow protocol=UDP localport=5353 profile=any 2>$null | Out-Null
        netsh advfirewall firewall add rule name="AirBeam Local DNS" dir=in action=allow protocol=UDP localport=53 profile=any 2>$null | Out-Null
    } catch {}

    $asTaskAction = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq "AsTask" -and -not $_.IsGenericMethod -and $_.GetParameters().Count -eq 1
    } | Select-Object -First 1

    $asTaskOpGeneric = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { 
        $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetGenericArguments().Count -eq 1 -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name.StartsWith('IAsyncOperation')
    } | Select-Object -First 1

    $opResultType = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult]
    $asTaskOp = $asTaskOpGeneric.MakeGenericMethod($opResultType)

    $profile = [Windows.Networking.Connectivity.NetworkInformation]::GetInternetConnectionProfile()
    if ($profile -eq $null) {
        Write-Output '{"error":"No active network connection profile"}'
        exit
    }
    $manager = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($profile)
    $config = $manager.GetCurrentAccessPointConfiguration()

    if ($preferredBand -eq $null -or $preferredBand -eq "") {
        $preferredBand = "5GHz"
    }

    $isOn = ($manager.TetheringOperationalState -eq [Windows.Networking.NetworkOperators.TetheringOperationalState]::On)
    $currentBand = $config.Band.ToString()

    # Determine if we need to stop tethering to change band
    $needsBandChange = $false
    if ($isOn) {
        if ($preferredBand -eq "2.4GHz" -and $currentBand -like "*Five*") {
            $needsBandChange = $true
        } elseif ($preferredBand -eq "5GHz" -and $currentBand -like "*Two*") {
            $needsBandChange = $true
        }
    }

    if ($needsBandChange) {
        try {
            $opStop = $manager.StopTetheringAsync()
            $tStop = $asTaskOp.Invoke($null, @($opStop))
            $tStop.Wait()
            Start-Sleep -Milliseconds 800
        } catch {}
        $isOn = ($manager.TetheringOperationalState -eq [Windows.Networking.NetworkOperators.TetheringOperationalState]::On)
    }

    # Reconfigure and start if not On
    if (-not $isOn) {
        $config = $manager.GetCurrentAccessPointConfiguration()
        if ($preferredBand -eq "2.4GHz") {
            $band24 = [Windows.Networking.NetworkOperators.TetheringWiFiBand]::TwoPointFourGigahertz
            $configured = $false
            try {
                if ($config.IsBandSupported($band24)) {
                    $config.Band = $band24
                    $action = $manager.ConfigureAccessPointAsync($config)
                    $t = $asTaskAction.Invoke($null, @($action))
                    $t.Wait()
                    $configured = $true
                }
            } catch {}

            if (-not $configured) {
                try {
                    $config = $manager.GetCurrentAccessPointConfiguration()
                    $config.Band = [Windows.Networking.NetworkOperators.TetheringWiFiBand]::Auto
                    $action = $manager.ConfigureAccessPointAsync($config)
                    $t = $asTaskAction.Invoke($null, @($action))
                    $t.Wait()
                } catch {}
            }

            # Start tethering on 2.4GHz / Auto
            $op = $manager.StartTetheringAsync()
            $t = $asTaskOp.Invoke($null, @($op))
            $t.Wait()
        } else {
            # 5 GHz preferred
            $band5GHz = [Windows.Networking.NetworkOperators.TetheringWiFiBand]::FiveGigahertz
            if ($config.IsBandSupported($band5GHz)) {
                try {
                    $config.Band = $band5GHz
                    $action = $manager.ConfigureAccessPointAsync($config)
                    $t = $asTaskAction.Invoke($null, @($action))
                    $t.Wait()
                } catch {}
            }

            # Attempt to start tethering
            $op = $manager.StartTetheringAsync()
            $t = $asTaskOp.Invoke($null, @($op))
            $t.Wait()
            $res = $t.Result

            # Fallback to Auto if 5GHz failed to start
            if ($manager.TetheringOperationalState -ne [Windows.Networking.NetworkOperators.TetheringOperationalState]::On -or ($res -ne $null -and $res.Status -ne [Windows.Networking.NetworkOperators.TetheringOperationStatus]::Success)) {
                try {
                    $config = $manager.GetCurrentAccessPointConfiguration()
                    $config.Band = [Windows.Networking.NetworkOperators.TetheringWiFiBand]::Auto
                    $action = $manager.ConfigureAccessPointAsync($config)
                    $t = $asTaskAction.Invoke($null, @($action))
                    $t.Wait()

                    $op = $manager.StartTetheringAsync()
                    $t = $asTaskOp.Invoke($null, @($op))
                    $t.Wait()
                } catch {}
            }
        }
    }

    # Wait for Beacon Warm-Up (4 seconds) so 802.11 beacons and virtual adapter settle
    Start-Sleep -Seconds 4

    $activeConfig = $manager.GetCurrentAccessPointConfiguration()
    $hostIp = "192.168.137.1"
    for ($i = 0; $i -lt 10; $i++) {
        try {
            $ipObj = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { 
                $_.IPAddress -like "192.168.137.*" -or (($_.InterfaceAlias -like "*Wi-Fi Direct*" -or $_.InterfaceAlias -like "*Local Area Connection*") -and $_.IPAddress -notlike "169.254.*" -and $_.IPAddress -ne "127.0.0.1")
            } | Select-Object -First 1
            if ($ipObj -ne $null -and $ipObj.IPAddress) {
                $hostIp = $ipObj.IPAddress
                break
            }
        } catch {}
        Start-Sleep -Milliseconds 400
    }

    $outObj = @{
        enabled = ($manager.TetheringOperationalState -eq [Windows.Networking.NetworkOperators.TetheringOperationalState]::On)
        ssid = $activeConfig.Ssid.Trim()
        passphrase = $activeConfig.Passphrase.Trim()
        band = $activeConfig.Band.ToString()
        host_ip = $hostIp
    }
    Write-Output ($outObj | ConvertTo-Json -Compress)
} catch {
    Write-Output ('{"error":' + ($_.Exception.Message | ConvertTo-Json) + '}')
}
"""

    @classmethod
    def ensure_hotspot_active(cls, preferred_band="5GHz"):
        try:
            ps_script = f'$preferredBand = "{preferred_band}"\n' + cls.PS_SCRIPT
            cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
            output = proc.stdout.strip()
            for line in output.splitlines():
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    data = json.loads(line)
                    if data.get("enabled"):
                        return data
                    elif "error" in data:
                        print(f"Hotspot warning ({preferred_band}):", data["error"])
        except Exception as e:
            print(f"Error starting hotspot ({preferred_band}): {e}")
        return None

    @classmethod
    def ensure_5ghz_hotspot_active(cls):
        return cls.ensure_hotspot_active(preferred_band="5GHz")

    @classmethod
    def stop_hotspot(cls, async_mode=False):
        stop_ps = r"""
try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    [Windows.Foundation.IAsyncAction, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
    [Windows.Networking.Connectivity.NetworkInformation, Windows.Networking.Connectivity, ContentType=WindowsRuntime] | Out-Null
    [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager, Windows.Networking.NetworkOperators, ContentType=WindowsRuntime] | Out-Null
    $profile = [Windows.Networking.Connectivity.NetworkInformation]::GetInternetConnectionProfile()
    if ($profile -ne $null) {
        $manager = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($profile)
        if ($manager -ne $null -and $manager.TetheringOperationalState -eq [Windows.Networking.NetworkOperators.TetheringOperationalState]::On) {
            $asTaskOpGeneric = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { 
                $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetGenericArguments().Count -eq 1 -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name.StartsWith('IAsyncOperation')
            } | Select-Object -First 1
            $opResultType = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult]
            $asTaskOp = $asTaskOpGeneric.MakeGenericMethod($opResultType)
            $op = $manager.StopTetheringAsync()
            $t = $asTaskOp.Invoke($null, @($op))
            $t.Wait()
        }
    }
} catch {}
"""
        try:
            cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", stop_ps]
            if async_mode:
                subprocess.Popen(cmd, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
            else:
                subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        except Exception:
            pass

    OFFLINE_LOOPBACK_PS_SCRIPT = r"""
try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    [Windows.Foundation.IAsyncAction, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
    [Windows.Networking.Connectivity.NetworkInformation, Windows.Networking.Connectivity, ContentType=WindowsRuntime] | Out-Null
    [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager, Windows.Networking.NetworkOperators, ContentType=WindowsRuntime] | Out-Null
    [Windows.Networking.NetworkOperators.TetheringWiFiBand, Windows.Networking.NetworkOperators, ContentType=WindowsRuntime] | Out-Null
    [Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult, Windows.Networking.NetworkOperators, ContentType=WindowsRuntime] | Out-Null

    # Firewall inbound rules
    try {
        netsh advfirewall firewall add rule name="AirBeam iOS Web Portal" dir=in action=allow protocol=TCP localport=8090 profile=any 2>$null | Out-Null
        netsh advfirewall firewall add rule name="AirBeam iOS Web Portal 8080" dir=in action=allow protocol=TCP localport=8080 profile=any 2>$null | Out-Null
        netsh advfirewall firewall add rule name="AirBeam High-Speed Transfer" dir=in action=allow protocol=TCP localport=7777 profile=any 2>$null | Out-Null
        netsh advfirewall firewall add rule name="AirBeam mDNS Discovery" dir=in action=allow protocol=UDP localport=5353 profile=any 2>$null | Out-Null
        netsh advfirewall firewall add rule name="AirBeam Local DNS" dir=in action=allow protocol=UDP localport=53 profile=any 2>$null | Out-Null
    } catch {}

    $asTaskAction = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq "AsTask" -and -not $_.IsGenericMethod -and $_.GetParameters().Count -eq 1
    } | Select-Object -First 1

    $asTaskOpGeneric = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { 
        $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetGenericArguments().Count -eq 1 -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name.StartsWith('IAsyncOperation')
    } | Select-Object -First 1

    $opResultType = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult]
    $asTaskOp = $asTaskOpGeneric.MakeGenericMethod($opResultType)

    # 1. Locate Loopback Adapter
    $adapter = Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object { $_.InterfaceDescription -like "*Loopback*" -or $_.Name -like "*Loopback*" } | Select-Object -First 1
    if (-not $adapter) {
        Write-Output '{"error":"No loopback adapter installed. Turn ON Offline Hotspot to install automatically."}'
        exit
    }

    # 2. Enable Loopback adapter if disabled
    try {
        if ($adapter.Status -eq "Disabled") {
            Enable-NetAdapter -Name $adapter.Name -Confirm:$false -ErrorAction SilentlyContinue
            Start-Sleep -Milliseconds 600
            $adapter = Get-NetAdapter -Name $adapter.Name -ErrorAction SilentlyContinue
        }
    } catch {}

    # 3. Configure IP & Dummy Gateway
    try {
        $curIP = Get-NetIPAddress -InterfaceIndex $adapter.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue
        if (-not $curIP) {
            New-NetIPAddress -InterfaceIndex $adapter.ifIndex -IPAddress "192.168.100.10" -PrefixLength 24 -DefaultGateway "192.168.100.1" -ErrorAction SilentlyContinue | Out-Null
        } else {
            $curGW = Get-NetRoute -InterfaceIndex $adapter.ifIndex -DestinationPrefix "0.0.0.0/0" -ErrorAction SilentlyContinue
            if (-not $curGW) {
                New-NetRoute -InterfaceIndex $adapter.ifIndex -DestinationPrefix "0.0.0.0/0" -NextHop "192.168.100.1" -ErrorAction SilentlyContinue | Out-Null
            }
        }
    } catch {}

    Start-Sleep -Milliseconds 800

    # 4. Find ConnectionProfile for Loopback
    $profile = $null
    $profiles = [Windows.Networking.Connectivity.NetworkInformation]::GetConnectionProfiles()
    foreach ($p in $profiles) {
        if ($p.ProfileName -eq $adapter.Name -or $p.ProfileName -like "*Loopback*" -or ($p.NetworkAdapter -ne $null -and $p.NetworkAdapter.NetworkAdapterId -eq $adapter.InterfaceGuid)) {
            $profile = $p
            break
        }
    }
    if ($profile -eq $null) {
        foreach ($p in $profiles) {
            if (-not $p.IsWlanConnectionProfile) {
                $profile = $p
                break
            }
        }
    }

    if ($profile -eq $null) {
        Write-Output '{"error":"Loopback network profile not active yet. Please wait a moment and try again."}'
        exit
    }

    $manager = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($profile)
    $config = $manager.GetCurrentAccessPointConfiguration()

    if ($preferredBand -eq $null -or $preferredBand -eq "") {
        $preferredBand = "5GHz"
    }

    try {
        if ($preferredBand -eq "5GHz") {
            $band5GHz = [Windows.Networking.NetworkOperators.TetheringWiFiBand]::FiveGigahertz
            if ($config.IsBandSupported($band5GHz)) {
                $config.Band = $band5GHz
                $action = $manager.ConfigureAccessPointAsync($config)
                $t = $asTaskAction.Invoke($null, @($action))
                $t.Wait()
            }
        }
    } catch {}

    if ($manager.TetheringOperationalState -ne [Windows.Networking.NetworkOperators.TetheringOperationalState]::On) {
        $opStart = $manager.StartTetheringAsync()
        $tStart = $asTaskOp.Invoke($null, @($opStart))
        $tStart.Wait()
    }

    $config = $manager.GetCurrentAccessPointConfiguration()
    $enabled = ($manager.TetheringOperationalState -eq [Windows.Networking.NetworkOperators.TetheringOperationalState]::On)

    $host_ip = "192.168.137.1"
    for ($attempt = 0; $attempt -lt 6; $attempt++) {
        Start-Sleep -Milliseconds 500
        $ipObj = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { 
            ($_.IPAddress -like "192.168.137.*" -or $_.InterfaceAlias -like "*Wi-Fi Direct*" -or $_.InterfaceAlias -like "*Local Area Connection*") -and 
            $_.IPAddress -ne "127.0.0.1" -and $_.IPAddress -notlike "169.254.*" -and $_.IPAddress -notlike "192.168.100.*"
        } | Select-Object -First 1
        if ($ipObj) {
            $host_ip = $ipObj.IPAddress
            break
        }
    }

    $res = @{
        enabled = $enabled
        ssid = $config.Ssid
        passphrase = $config.Passphrase
        band = $config.Band.ToString()
        host_ip = $host_ip
    }
    Write-Output ($res | ConvertTo-Json -Compress)
} catch {
    Write-Output ('{"error": "' + $_.Exception.Message.Replace('"', '\"') + '"}')
}
"""

    OFFLINE_LOOPBACK_STOP_PS = r"""
try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    [Windows.Foundation.IAsyncAction, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
    [Windows.Networking.Connectivity.NetworkInformation, Windows.Networking.Connectivity, ContentType=WindowsRuntime] | Out-Null
    [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager, Windows.Networking.NetworkOperators, ContentType=WindowsRuntime] | Out-Null

    $asTaskOpGeneric = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { 
        $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetGenericArguments().Count -eq 1 -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name.StartsWith('IAsyncOperation')
    } | Select-Object -First 1
    $opResultType = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult]
    $asTaskOp = $asTaskOpGeneric.MakeGenericMethod($opResultType)

    # 1. Stop all active tethering managers
    $profiles = [Windows.Networking.Connectivity.NetworkInformation]::GetConnectionProfiles()
    foreach ($p in $profiles) {
        try {
            $m = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($p)
            if ($m -ne $null -and $m.TetheringOperationalState -eq [Windows.Networking.NetworkOperators.TetheringOperationalState]::On) {
                $op = $m.StopTetheringAsync()
                $t = $asTaskOp.Invoke($null, @($op))
                $t.Wait()
            }
        } catch {}
    }

    # 2. Reverse Loopback: disable the Loopback adapter so normal network is unaffected
    $adapter = Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object { $_.InterfaceDescription -like "*Loopback*" -or $_.Name -like "*Loopback*" } | Select-Object -First 1
    if ($adapter) {
        try {
            Disable-NetAdapter -Name $adapter.Name -Confirm:$false -ErrorAction SilentlyContinue
        } catch {}
        try {
            netsh interface set interface name="$($adapter.Name)" admin=disable 2>$null | Out-Null
        } catch {}
        try {
            Get-NetRoute -InterfaceIndex $adapter.ifIndex -DestinationPrefix "0.0.0.0/0" -ErrorAction SilentlyContinue | Remove-NetRoute -Confirm:$false -ErrorAction SilentlyContinue
        } catch {}
    }
} catch {}
"""

    @classmethod
    def ensure_offline_loopback_hotspot_active(cls, preferred_band="5GHz"):
        try:
            ps_script = f'$preferredBand = "{preferred_band}"\n' + cls.OFFLINE_LOOPBACK_PS_SCRIPT
            cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
            output = proc.stdout.strip()
            for line in output.splitlines():
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    data = json.loads(line)
                    return data
        except Exception as e:
            print(f"Error starting offline loopback hotspot: {e}")
        return None

    @classmethod
    def stop_offline_loopback_hotspot(cls, async_mode=False):
        try:
            cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cls.OFFLINE_LOOPBACK_STOP_PS]
            if async_mode:
                subprocess.Popen(cmd, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
            else:
                subprocess.run(cmd, capture_output=True, text=True, timeout=12)
        except Exception:
            pass

# --- Background APK Download Server ---
class ApkServer(threading.Thread):
    def __init__(self, apk_path, port=APK_SERVER_PORT):
        super().__init__(daemon=True)
        self.apk_path = apk_path
        self.port = port

    def run(self):
        apk_dir = os.path.dirname(self.apk_path)
        apk_name = os.path.basename(self.apk_path)

        class CustomHandler(SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=apk_dir, **kwargs)

            def log_message(self, format, *args):
                try:
                    with open(LOG_FILE_PATH, "a", encoding="utf-8") as f:
                        f.write("%s - - [%s] %s\n" % (self.address_string(), self.log_date_time_string(), format % args))
                except Exception:
                    pass

            def guess_type(self, path):
                if str(path).lower().endswith(".apk"):
                    return "application/vnd.android.package-archive"
                return super().guess_type(path)

            def end_headers(self):
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.send_header("Expires", "0")
                super().end_headers()

            def do_GET(self):
                try:
                    if self.path in ('/', '/download', '/apk'):
                        self.send_response(302)
                        self.send_header('Location', f'/{urllib.parse.quote(apk_name)}')
                        self.end_headers()
                        return
                    super().do_GET()
                except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, OSError):
                    pass

        try:
            httpd = HTTPServer(('0.0.0.0', self.port), CustomHandler)
            httpd.serve_forever()
        except Exception:
            pass

# --- High-Speed iPhone / iOS Web Portal (Port 8090) ---
IOS_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="apple-mobile-web-app-capable" content="yes">
    <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
    <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, user-scalable=no">
    <meta name="theme-color" content="#0B1120">
    <title>AirBeam v6.0 • Web Portal</title>
    <style>
        :root {
            --bg: #0B1120;
            --card-bg: rgba(30, 41, 59, 0.78);
            --card-border: rgba(71, 85, 105, 0.45);
            --text-primary: #F8FAFC;
            --text-secondary: #94A3B8;
            --accent-cyan: #38BDF8;
            --accent-green: #10B981;
            --accent-blue: #2563EB;
            --accent-purple: #8B5CF6;
        }
        * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
        body {
            margin: 0;
            padding: env(safe-area-inset-top, 20px) 16px env(safe-area-inset-bottom, 20px);
            font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "SF Pro Display", "Segoe UI", Roboto, sans-serif;
            background: var(--bg);
            color: var(--text-primary);
            min-height: 100vh;
        }
        .header {
            text-align: center;
            padding: 16px 0 20px;
        }
        .header h1 {
            margin: 0;
            font-size: 24px;
            font-weight: 700;
            letter-spacing: -0.5px;
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 8px;
        }
        .header p {
            margin: 6px 0 0;
            color: var(--text-secondary);
            font-size: 13px;
        }
        .badge-p2p {
            display: inline-flex;
            align-items: center;
            gap: 6px;
            background: rgba(16, 185, 129, 0.15);
            border: 1px solid var(--accent-green);
            color: var(--accent-green);
            padding: 4px 12px;
            border-radius: 20px;
            font-size: 11px;
            font-weight: 600;
            margin-top: 10px;
        }
        .pulse-dot {
            width: 8px;
            height: 8px;
            background: var(--accent-green);
            border-radius: 50%;
            animation: pulse 1.5s infinite;
        }
        @keyframes pulse {
            0% { transform: scale(0.95); box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.7); }
            70% { transform: scale(1); box-shadow: 0 0 0 6px rgba(16, 185, 129, 0); }
            100% { transform: scale(0.95); box-shadow: 0 0 0 0 rgba(16, 185, 129, 0); }
        }
        .card {
            background: var(--card-bg);
            backdrop-filter: blur(20px);
            -webkit-backdrop-filter: blur(20px);
            border: 1px solid var(--card-border);
            border-radius: 18px;
            padding: 18px;
            margin-bottom: 16px;
            box-shadow: 0 8px 32px rgba(0, 0, 0, 0.3);
        }
        .card-title {
            font-size: 16px;
            font-weight: 600;
            margin: 0 0 12px 0;
            display: flex;
            align-items: center;
            justify-content: space-between;
        }
        .card-title span.badge {
            font-size: 12px;
            background: rgba(56, 189, 248, 0.2);
            color: var(--accent-cyan);
            padding: 2px 8px;
            border-radius: 10px;
            font-weight: 500;
        }
        .btn {
            display: inline-flex;
            align-items: center;
            justify-content: center;
            gap: 6px;
            padding: 12px 18px;
            border-radius: 12px;
            font-size: 14px;
            font-weight: 600;
            border: none;
            cursor: pointer;
            text-decoration: none;
            transition: all 0.2s ease;
            width: 100%;
        }
        .btn:active { transform: scale(0.98); opacity: 0.9; }
        .btn-primary { background: linear-gradient(135deg, #2563EB, #1D4ED8); color: #fff; }
        .btn-green { background: linear-gradient(135deg, #10B981, #059669); color: #fff; }
        .btn-secondary { background: rgba(51, 65, 85, 0.8); color: var(--text-primary); border: 1px solid var(--card-border); }
        .file-list {
            display: flex;
            flex-direction: column;
            gap: 10px;
            margin-top: 10px;
        }
        .file-item {
            display: flex;
            align-items: center;
            justify-content: space-between;
            background: rgba(15, 23, 42, 0.8);
            border: 1px solid rgba(71, 85, 105, 0.3);
            border-radius: 12px;
            padding: 12px;
            gap: 12px;
        }
        .file-info {
            flex: 1;
            overflow: hidden;
        }
        .file-name {
            font-size: 14px;
            font-weight: 600;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
            color: var(--text-primary);
        }
        .file-size {
            font-size: 12px;
            color: var(--accent-cyan);
            margin-top: 2px;
        }
        .btn-download {
            padding: 8px 14px;
            font-size: 13px;
            width: auto;
            border-radius: 8px;
            white-space: nowrap;
            background: var(--accent-blue);
            color: #fff;
            text-decoration: none;
            font-weight: 600;
        }
        .btn-download:active { opacity: 0.8; }
        .device-switcher-box {
            background: rgba(30, 41, 59, 0.7);
            border: 1px solid rgba(56, 189, 248, 0.3);
            border-radius: 14px;
            padding: 10px 14px;
            margin-bottom: 16px;
            display: flex;
            flex-direction: column;
            gap: 8px;
        }
        .switcher-header {
            font-size: 11px;
            text-transform: uppercase;
            letter-spacing: 0.5px;
            color: var(--text-secondary);
            font-weight: 700;
            display: flex;
            align-items: center;
            justify-content: space-between;
        }
        .pill-group {
            display: flex;
            gap: 8px;
        }
        .device-pill {
            flex: 1;
            padding: 10px 8px;
            border-radius: 10px;
            border: 1px solid rgba(255, 255, 255, 0.1);
            background: rgba(15, 23, 42, 0.6);
            color: var(--text-secondary);
            font-size: 13px;
            font-weight: 600;
            cursor: pointer;
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 6px;
            transition: all 0.2s ease;
        }
        .device-pill.active {
            background: rgba(56, 189, 248, 0.15);
            border-color: var(--accent-cyan);
            color: #fff;
            box-shadow: 0 0 12px rgba(56, 189, 248, 0.25);
        }
        .progress-box {
            margin-top: 12px;
            background: rgba(15, 23, 42, 0.9);
            border-radius: 12px;
            padding: 14px;
            display: none;
        }
        .progress-bar-bg {
            background: #334155;
            height: 10px;
            border-radius: 5px;
            overflow: hidden;
            margin: 8px 0;
        }
        .progress-bar-fill {
            background: linear-gradient(90deg, #10B981, #38BDF8);
            height: 100%;
            width: 0%;
            transition: width 0.15s ease;
        }
        .progress-meta {
            display: flex;
            justify-content: space-between;
            font-size: 12px;
            color: var(--text-secondary);
        }
        .speed-pill {
            color: var(--accent-green);
            font-weight: 600;
        }
        .clipboard-box {
            background: rgba(15, 23, 42, 0.85);
            border: 1px solid var(--card-border);
            border-radius: 12px;
            padding: 12px;
            font-size: 13px;
            word-break: break-all;
            margin-bottom: 10px;
            max-height: 100px;
            overflow-y: auto;
        }
        .clipboard-actions {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 8px;
        }
        textarea.input-box {
            width: 100%;
            background: rgba(15, 23, 42, 0.85);
            border: 1px solid var(--card-border);
            border-radius: 10px;
            color: var(--text-primary);
            padding: 10px;
            font-size: 13px;
            resize: none;
            margin-bottom: 8px;
            font-family: inherit;
        }
        textarea.input-box:focus {
            outline: none;
            border-color: var(--accent-cyan);
        }
        .toast {
            position: fixed;
            bottom: 24px;
            left: 50%;
            transform: translateX(-50%);
            background: rgba(15, 23, 42, 0.95);
            border: 1px solid var(--accent-green);
            color: #fff;
            padding: 10px 20px;
            border-radius: 24px;
            font-size: 13px;
            font-weight: 600;
            display: none;
            z-index: 1000;
            box-shadow: 0 4px 16px rgba(0,0,0,0.4);
        }
    </style>
</head>
<body>
    <div class="header">
        <h1><span>⚡</span> AirBeam v6.0</h1>
        <p>Ultra-Fast Wireless Transfer for PC, Android, iPhone & iPad</p>
        <div class="badge-p2p">
            <div class="pulse-dot"></div>
            <span>DIRECT 5GHz WI-FI PIPE (50-95+ MB/s)</span>
        </div>
        <div id="wakeLockBadge" style="display:none;align-items:center;justify-content:center;gap:6px;background:rgba(16,185,129,0.15);border:1px solid rgba(16,185,129,0.35);color:#10B981;font-size:12px;font-weight:600;padding:4px 12px;border-radius:14px;margin:8px auto 0;width:fit-content;">
            <span>🔒</span> Screen Wake Lock Active during transfer
        </div>
    </div>

    <!-- ⚡ iOS AirDrop Share Sheet Card -->
    <div class="card" style="border: 1px solid rgba(139, 92, 246, 0.45); background: linear-gradient(180deg, rgba(30, 41, 59, 0.85) 0%, rgba(20, 24, 45, 0.9) 100%);">
        <div class="card-title">
            <span style="display:flex;align-items:center;gap:8px;">
                <span style="font-size:18px;">⚡</span>
                <span style="color:#C084FC;font-weight:700;">iOS AirDrop Share Sheet</span>
            </span>
            <span class="badge" style="background:rgba(139, 92, 246, 0.25);color:#C084FC;">AirDrop Mode</span>
        </div>
        <p style="color:var(--text-secondary);font-size:13px;margin:0 0 14px;line-height:1.5;">
            Beam photos, 4K videos, and files directly from your iPhone's native <strong>Share</strong> menu without opening Safari every time!
        </p>

        <!-- Only the button to download the shortcut -->
        <a href="https://www.icloud.com/shortcuts/64fb6a4308124708937953f6fd8f9f62" class="btn" style="background:linear-gradient(135deg, #8B5CF6, #6D28D9);color:#fff;font-weight:700;box-shadow:0 4px 18px rgba(139,92,246,0.45);font-size:15px;padding:14px 16px;text-align:center;text-decoration:none;">
            📥 Download AirBeam Shortcut
        </a>
        <details style="margin-top:10px;background:rgba(15,23,42,0.65);border:1px solid rgba(139,92,246,0.3);border-radius:10px;padding:8px 12px;font-size:12px;color:#E2E8F0;">
            <summary style="cursor:pointer;font-weight:600;color:#C084FC;">📸 Sending multiple photos via Shortcut? (10-sec iPhone fix)</summary>
            <ol style="margin:8px 0 2px;padding-left:18px;line-height:1.6;color:#CBD5E1;">
                <li>Open the <strong>Shortcuts</strong> app on your iPhone &amp; tap <strong>•••</strong> on <strong>Air beam To Pc</strong>.</li>
                <li>Search for <strong>Make Archive</strong> and drag it <strong>above</strong> <em>Get Contents of URL</em> (it says <em>Make .zip archive from Shortcut Input</em>).</li>
                <li>Inside <em>Get Contents of URL</em>, tap <strong>Shortcut Input</strong> (next to File), clear it, and select <strong>Archive</strong>, then tap <strong>Done</strong>! AirBeam PC will auto-unpack all your photos with original filenames.</li>
            </ol>
        </details>
    </div>

    <!-- ⚡ AirBeam Multi-Device Switcher -->
    <div id="deviceSwitcherBar" class="device-switcher-box" style="display:none;">
        <div class="switcher-header">
            <span>AirBeam Connected Devices</span>
            <span id="targetStatusText" style="color:var(--accent-cyan);">● Direct Wi-Fi</span>
        </div>
        <div class="pill-group">
            <button id="pillPC" class="device-pill active" onclick="switchTargetDevice('pc')">
                <span>💻</span>
                <span id="pillPCLabel">Windows PC</span>
            </button>
            <button id="pillTablet" class="device-pill" onclick="switchTargetDevice('tablet')">
                <span>📱</span>
                <span id="pillTabletLabel">Android Device</span>
            </button>
        </div>
    </div>

    <!-- ⚡ Live Active Transfer Card with STOP / RESUME and CANCEL -->
    <div id="liveTransferCard" class="card" style="display:none;border:1.5px solid #38BDF8;background:linear-gradient(180deg, rgba(15,23,42,0.95) 0%, rgba(30,41,59,0.95) 100%);box-shadow:0 8px 24px rgba(56,189,248,0.2);">
        <div class="card-title" style="margin-bottom:8px;">
            <span style="color:#38BDF8;display:flex;align-items:center;gap:8px;">
                <span class="pulse-dot"></span> ⚡ Live Active Transfer
            </span>
            <span id="liveTransferPercent" class="badge" style="background:rgba(56,189,248,0.2);color:#38BDF8;font-size:13px;font-weight:700;">0%</span>
        </div>
        <div id="liveTransferFilename" style="font-weight:600;font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;margin-bottom:8px;color:#F8FAFC;">Active Transfer</div>
        <div class="progress-bar-bg" style="height:10px;border-radius:5px;background:#334155;overflow:hidden;">
            <div id="liveTransferFill" class="progress-bar-fill" style="width:0%;height:100%;background:linear-gradient(90deg,#38BDF8,#818CF8);transition:width 0.2s ease;"></div>
        </div>
        <div style="display:flex;justify-content:space-between;font-size:11px;color:var(--text-secondary);margin-top:6px;">
            <span id="liveTransferBytes">0 MB / 0 MB</span>
            <span id="liveTransferSpeed">⚡ 0.0 MB/s</span>
        </div>
        <div style="display:flex;gap:10px;margin-top:14px;">
            <button id="btnLiveTransferStop" onclick="toggleServerTransfer()" class="btn" style="flex:1;padding:12px;font-size:14px;font-weight:700;background:#F59E0B;color:#fff;border-radius:10px;margin-bottom:0;cursor:pointer;">
                ⏹️ Stop
            </button>
            <button id="btnLiveTransferCancel" onclick="cancelServerTransfer()" class="btn" style="flex:1;padding:12px;font-size:14px;font-weight:700;background:#EF4444;color:#fff;border-radius:10px;margin-bottom:0;cursor:pointer;">
                ❌ Cancel
            </button>
        </div>
    </div>

    <!-- 1. Download Files from PC Card -->
    <div class="card">
        <div class="card-title">
            <span id="stagedCardTitle">📥 Files from PC</span>
            <span class="badge" id="fileCountBadge">0 files</span>
        </div>
        <div id="fileListContainer" class="file-list">
            <p style="color:var(--text-secondary);font-size:13px;margin:8px 0;text-align:center;">No files staged on PC yet. Add files on your PC or wait a moment.</p>
        </div>
        <button id="btnDownloadAll" class="btn btn-green" style="margin-top:12px;display:none;" onclick="downloadAllFiles()">⚡ Download All Files (Single ZIP Stream)</button>
    </div>

    <!-- 2. Send Files to PC Card -->
    <div class="card">
        <div class="card-title">
            <span id="uploadCardTitle">📸 Send to PC</span>
            <span class="badge">Atomic Part Upload</span>
        </div>
        <p style="color:var(--text-secondary);font-size:13px;margin:0 0 12px;">Send photos, 4K videos, or files directly to your PC at full Wi-Fi speed.</p>
        <input type="file" id="filePicker" multiple style="display:none;" onchange="handleFileSelect(this.files)">
        <button class="btn btn-primary" onclick="document.getElementById('filePicker').click()">📸 Select Photos, Videos & Files</button>

        <div id="uploadProgressBox" class="progress-box">
            <div style="font-size:13px;font-weight:600;margin-bottom:4px;" id="uploadFileName">Uploading file...</div>
            <div class="progress-bar-bg">
                <div class="progress-bar-fill" id="uploadBarFill"></div>
            </div>
            <div class="progress-meta">
                <span class="speed-pill" id="uploadSpeed">0.0 MB/s</span>
                <span id="uploadPercent">0%</span>
            </div>
            <div style="display:flex;gap:10px;margin-top:12px;">
                <button id="btnUploadPauseResume" onclick="toggleUploadPauseResume()" class="btn" style="flex:1;padding:12px;font-size:14px;font-weight:700;background:#F59E0B;color:#fff;border-radius:10px;margin-bottom:0;">⏹️ Stop</button>
                <button id="btnUploadCancel" onclick="cancelUpload()" class="btn" style="flex:1;padding:12px;font-size:14px;font-weight:700;background:#EF4444;color:#fff;border-radius:10px;margin-bottom:0;">❌ Cancel</button>
            </div>
        </div>

        <!-- Uploaded Files Section with Clear Button -->
        <div id="uploadedFilesBox" style="margin-top:14px;display:none;">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
                <span style="font-size:13px;font-weight:600;color:var(--text-primary);">✅ Uploaded Files (<span id="uploadedCountBadge">0</span>)</span>
                <button class="btn btn-secondary" style="padding:4px 10px;font-size:12px;margin:0;" onclick="clearUploadedFilesList()">🗑️ Clear Upload List</button>
            </div>
            <div id="uploadedList" class="file-list"></div>
        </div>
    </div>

    <!-- 3. Clipboard Sync Card -->
    <div class="card">
        <div class="card-title">
            <span>📋 Instant Clipboard Sync</span>
            <span class="badge">Two-Way</span>
        </div>
        <div style="font-size:12px;color:var(--text-secondary);margin-bottom:6px;">Current PC Clipboard:</div>
        <div class="clipboard-box" id="pcClipboardText">Loading PC clipboard...</div>
        <div class="clipboard-actions">
            <button class="btn btn-secondary" id="btnCopyClipboard" onclick="copyPcClipboard()">📋 Copy to Phone Clipboard</button>
            <button class="btn btn-secondary" id="btnOpenLink" onclick="openPcLink()" style="display:none;">🌐 Open Link</button>
        </div>

        <hr style="border:none;border-top:1px solid var(--card-border);margin:16px 0;">

        <div style="font-size:12px;color:var(--text-secondary);margin-bottom:6px;">Send Text / Link to PC:</div>
        <textarea id="txtSendClipboard" class="input-box" rows="2" placeholder="Type or paste text/URL here to send to PC clipboard..."></textarea>
        <button class="btn btn-primary" onclick="sendToPcClipboard()">📤 Send to PC Clipboard</button>
    </div>

    <div id="toast" class="toast">Action Complete!</div>

    <script>
        let stagedFiles = [];
        let currentPcClipboard = "";
        let currentTargetDevice = 'pc'; // 'pc' or 'tablet'
        let detectedDevices = null;
        let initialTargetApplied = false;

        function getTargetBaseUrl() {
            if (!detectedDevices || !detectedDevices.peer || !detectedDevices.peer.ip) return '';
            if (detectedDevices.current && detectedDevices.peer.ip === detectedDevices.current.ip) return '';
            if ((currentTargetDevice === 'tablet' || currentTargetDevice === 'android') && (detectedDevices.peer.type === 'tablet' || detectedDevices.peer.type === 'android')) {
                return 'http://' + detectedDevices.peer.ip + ':' + (detectedDevices.peer.port || 8080);
            }
            return '';
        }

        async function loadDevices() {
            try {
                const res = await fetch('/api/devices');
                if (!res.ok) return;
                detectedDevices = await res.json();
                const bar = document.getElementById('deviceSwitcherBar');
                if (detectedDevices && detectedDevices.peer && detectedDevices.peer.ip && (!detectedDevices.current || detectedDevices.peer.ip !== detectedDevices.current.ip)) {
                    bar.style.display = 'flex';
                    const pcName = (detectedDevices.current && detectedDevices.current.type === 'pc') ? detectedDevices.current.name : 'Windows PC';
                    const tabletName = (detectedDevices.peer && (detectedDevices.peer.type === 'tablet' || detectedDevices.peer.type === 'android')) ? detectedDevices.peer.name : 'Android Device';
                    document.getElementById('pillPCLabel').innerText = pcName;
                    document.getElementById('pillTabletLabel').innerText = tabletName;

                    if (!initialTargetApplied) {
                        initialTargetApplied = true;
                        const saved = localStorage.getItem('airbeam_target_device');
                        if (saved === 'pc' || saved === 'tablet' || saved === 'android') {
                            switchTargetDevice(saved, false, true);
                        }
                    }
                } else {
                    if (bar) bar.style.display = 'none';
                    if (currentTargetDevice !== 'pc') {
                        currentTargetDevice = 'pc';
                    }
                }
            } catch (e) {}
        }

        function switchTargetDevice(target, save, silent) {
            if (save === undefined) save = true;
            currentTargetDevice = target;
            if (save) {
                try { localStorage.setItem('airbeam_target_device', target); } catch (e) {}
            }
            const pillPC = document.getElementById('pillPC');
            const pillTablet = document.getElementById('pillTablet');
            const uploadTitle = document.getElementById('uploadCardTitle');
            const stagedTitle = document.getElementById('stagedCardTitle');
            const targetStatusText = document.getElementById('targetStatusText');

            if (target === 'tablet' || target === 'android') {
                if (pillPC) pillPC.classList.remove('active');
                if (pillTablet) pillTablet.classList.add('active');
                if (uploadTitle) uploadTitle.innerText = '📸 Send to Android';
                if (stagedTitle) stagedTitle.innerText = '📥 Files from Android';
                if (targetStatusText) targetStatusText.innerText = '● Android Selected';
                if (!silent) showToast('Target: Android');
            } else {
                if (pillPC) pillPC.classList.add('active');
                if (pillTablet) pillTablet.classList.remove('active');
                if (uploadTitle) uploadTitle.innerText = '📸 Send to Windows PC';
                if (stagedTitle) stagedTitle.innerText = '📥 Files from Windows PC';
                if (targetStatusText) targetStatusText.innerText = '● Windows PC Selected';
                if (!silent) showToast('Target: Windows PC');
            }
            fetchFiles();
            fetchClipboard();
            checkServerTransferStatus();
        }

        function showToast(msg) {
            const t = document.getElementById('toast');
            t.innerText = msg;
            t.style.display = 'block';
            setTimeout(() => { t.style.display = 'none'; }, 2500);
        }

        async function fetchFiles() {
            try {
                const res = await fetch(getTargetBaseUrl() + '/api/files');
                stagedFiles = await res.json();
                renderFiles();
            } catch (e) {
                console.error("Fetch files error:", e);
            }
        }

        function renderFiles() {
            const container = document.getElementById('fileListContainer');
            const badge = document.getElementById('fileCountBadge');
            const btnAll = document.getElementById('btnDownloadAll');

            badge.innerText = `${stagedFiles.length} file${stagedFiles.length === 1 ? '' : 's'}`;

            if (stagedFiles.length === 0) {
                container.innerHTML = '<p style="color:var(--text-secondary);font-size:13px;margin:8px 0;text-align:center;">No files staged on PC yet. Add files in AirBeam PC.</p>';
                btnAll.style.display = 'none';
                return;
            }

            btnAll.style.display = stagedFiles.length > 1 ? 'block' : 'none';

            let html = '';
            stagedFiles.forEach(f => {
                const thumbHtml = f.thumb_url
                    ? `<img src="${(getTargetBaseUrl() || '') + f.thumb_url}" loading="lazy" style="width:48px;height:48px;object-fit:cover;border-radius:8px;flex-shrink:0;border:1px solid rgba(255,255,255,0.15);" alt="thumb" onerror="this.style.display='none'">`
                    : '';
                html += `
                    <div class="file-item">
                        ${thumbHtml}
                        <div class="file-info">
                            <div class="file-name" title="${f.name}">${f.name}</div>
                            <div class="file-size">${f.formatted_size}</div>
                        </div>
                        <a href="${getTargetBaseUrl() ? (getTargetBaseUrl() + '/download?id=' + f.index) : ('/download/' + f.index)}" class="btn-download" download="${f.name}" onclick="acquireWakeLock()">⬇️ Download</a>
                    </div>
                `;
            });
            container.innerHTML = html;
        }

        let wakeLockSentinel = null;

        async function acquireWakeLock() {
            try {
                if ('wakeLock' in navigator) {
                    wakeLockSentinel = await navigator.wakeLock.request('screen');
                    updateWakeLockBadge(true);
                    wakeLockSentinel.addEventListener('release', () => {
                        wakeLockSentinel = null;
                        updateWakeLockBadge(false);
                    });
                }
            } catch (err) {
                console.log("Screen Wake Lock not acquired:", err);
            }
        }

        async function releaseWakeLock() {
            try {
                if (wakeLockSentinel) {
                    await wakeLockSentinel.release();
                    wakeLockSentinel = null;
                }
            } catch (err) {
                console.log("Screen Wake Lock release error:", err);
            }
            updateWakeLockBadge(false);
        }

        function updateWakeLockBadge(active) {
            const b = document.getElementById('wakeLockBadge');
            if (b) {
                b.style.display = active ? 'inline-flex' : 'none';
            }
        }

        async function downloadAllFiles() {
            if (stagedFiles.length === 0) return;
            await acquireWakeLock();
            const a = document.createElement('a');
            a.href = (getTargetBaseUrl() || '') + '/download-all.zip';
            a.download = `AirBeam_Staged_Files_${Date.now()}.zip`;
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            showToast("⚡ Streaming uncompressed ZIP download started!");
            setTimeout(releaseWakeLock, 60000);
        }

        async function fetchClipboard() {
            try {
                const res = await fetch(getTargetBaseUrl() + '/api/clipboard');
                const data = await res.json();
                currentPcClipboard = data.text || "";
                const el = document.getElementById('pcClipboardText');
                const btnLink = document.getElementById('btnOpenLink');

                if (currentPcClipboard.trim()) {
                    el.innerText = currentPcClipboard;
                    if (currentPcClipboard.startsWith('http://') || currentPcClipboard.startsWith('https://')) {
                        btnLink.style.display = 'block';
                    } else {
                        btnLink.style.display = 'none';
                    }
                } else {
                    el.innerText = "(PC Clipboard is empty)";
                    btnLink.style.display = 'none';
                }
            } catch (e) {
                console.error("Fetch clipboard error:", e);
            }
        }

        function copyUploadEndpoint() {
            const host = window.location.hostname || 'airbeam.local';
            const port = window.location.port ? ':' + window.location.port : '';
            const url = 'http://' + host + port + '/upload';
            const btn = document.getElementById('btnCopyEndpoint');
            const originalText = btn ? btn.innerText : '📋 Copy Upload URL';
            const showSuccess = () => {
                showToast("✅ Upload URL copied to clipboard!");
                if (btn) {
                    btn.innerText = "✅ Copied!";
                    setTimeout(() => { btn.innerText = originalText; }, 2000);
                }
            };
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(url).then(showSuccess).catch(() => {
                    fallbackCopy(url, showSuccess);
                });
            } else {
                fallbackCopy(url, showSuccess);
            }
        }

        function copyPcClipboard() {
            if (!currentPcClipboard) return;
            const btn = document.getElementById('btnCopyClipboard');
            const originalText = btn ? btn.innerText : '📋 Copy to Phone Clipboard';
            const showSuccess = () => {
                showToast("✅ Copied!");
                if (btn) {
                    btn.innerText = "✅ Copied!";
                    setTimeout(() => { btn.innerText = originalText; }, 2000);
                }
            };
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(currentPcClipboard).then(showSuccess).catch(() => {
                    fallbackCopy(currentPcClipboard, showSuccess);
                });
            } else {
                fallbackCopy(currentPcClipboard, showSuccess);
            }
        }

        function fallbackCopy(text, onSuccess) {
            try {
                const ta = document.createElement('textarea');
                ta.value = text;
                ta.style.position = 'fixed';
                ta.style.opacity = '0';
                document.body.appendChild(ta);
                ta.focus();
                ta.select();
                const ok = document.execCommand('copy');
                document.body.removeChild(ta);
                if (ok && onSuccess) onSuccess();
                else showToast("✅ Copied!");
            } catch (err) {
                showToast("✅ Copied!");
            }
        }

        function openPcLink() {
            if (currentPcClipboard.startsWith('http://') || currentPcClipboard.startsWith('https://')) {
                window.open(currentPcClipboard, '_blank');
            }
        }

        async function sendToPcClipboard() {
            const txt = document.getElementById('txtSendClipboard').value.trim();
            if (!txt) return;
            try {
                const res = await fetch(getTargetBaseUrl() + '/api/clipboard', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ text: txt })
                });
                if (res.ok) {
                    showToast("Sent to PC Clipboard!");
                    document.getElementById('txtSendClipboard').value = '';
                    fetchClipboard();
                }
            } catch (e) {
                showToast("Error sending clipboard");
            }
        }

        let currentUploadXhr = null;
        let isUploadPaused = false;
        let isUploadCancelled = false;
        let activeUploadFiles = [];
        let activeUploadIndex = 0;
        let activeUploadedBytes = 0;
        let resumeUploadFn = null;
        let uploadedFilesHistory = [];

        function renderUploadedFiles() {
            try {
                const box = document.getElementById('uploadedFilesBox');
                const list = document.getElementById('uploadedList');
                const badge = document.getElementById('uploadedCountBadge');
                if (!box || !list) return;
                if (badge) badge.innerText = uploadedFilesHistory.length.toString();
                if (uploadedFilesHistory.length === 0) {
                    box.style.display = 'none';
                    list.innerHTML = '';
                    return;
                }
                box.style.display = 'block';
                const esc = (s) => String(s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
                list.innerHTML = uploadedFilesHistory.map(item => `
                    <div class="file-item" style="padding:8px 12px;">
                        <div class="file-info">
                            <div class="file-name" title="${esc(item.name)}">✅ ${esc(item.name)}</div>
                            <div class="file-size">${esc(item.size)} • ${esc(item.time)}</div>
                        </div>
                    </div>
                `).join('');
            } catch (e) {
                console.error("renderUploadedFiles error:", e);
            }
        }

        function toggleUploadPauseResume() {
            const btn = document.getElementById('btnUploadPauseResume');
            const speedEl = document.getElementById('uploadSpeed');
            if (!isUploadPaused) {
                // User clicked Stop (Pause)
                isUploadPaused = true;
                if (btn) { btn.innerText = '▶ Resume'; btn.style.background = '#10B981'; }
                if (speedEl) speedEl.innerText = '⏸ Stopped';
                if (currentUploadXhr) {
                    try { currentUploadXhr.abort(); } catch (e) {}
                    currentUploadXhr = null;
                }
                showToast('⏸ Upload stopped');
            } else {
                // User clicked Resume
                isUploadPaused = false;
                if (btn) { btn.innerText = '⏸ Stop'; btn.style.background = '#F59E0B'; }
                showToast('▶ Upload resumed');
                if (resumeUploadFn) {
                    resumeUploadFn();
                }
            }
        }

        async function cancelUpload() {
            isUploadCancelled = true;
            isUploadPaused = false;
            resumeUploadFn = null;
            if (currentUploadXhr) {
                try { currentUploadXhr.abort(); } catch (e) {}
                currentUploadXhr = null;
            }
            const curFile = activeUploadFiles[activeUploadIndex];
            if (curFile) {
                try {
                    fetch(getTargetBaseUrl() + '/upload?action=cancel&filename=' + encodeURIComponent(curFile.name), { method: 'POST' });
                } catch (e) {}
            }
            document.getElementById('uploadProgressBox').style.display = 'none';
            document.getElementById('filePicker').value = '';
            showToast('❌ Upload cancelled');
        }

        async function handleFileSelect(files) {
            if (!files || files.length === 0) return;
            activeUploadFiles = Array.from(files);
            activeUploadIndex = 0;
            isUploadPaused = false;
            isUploadCancelled = false;
            resumeUploadFn = null;

            const progressBox = document.getElementById('uploadProgressBox');
            const fileNameEl = document.getElementById('uploadFileName');
            const barFill = document.getElementById('uploadBarFill');
            const speedEl = document.getElementById('uploadSpeed');
            const percentEl = document.getElementById('uploadPercent');
            const btnPause = document.getElementById('btnUploadPauseResume');

            if (btnPause) {
                btnPause.innerText = '⏸ Stop';
                btnPause.style.background = '#F59E0B';
            }
            progressBox.style.display = 'block';
            await acquireWakeLock();

            let completedCount = 0;
            try {
            for (activeUploadIndex = 0; activeUploadIndex < activeUploadFiles.length; activeUploadIndex++) {
                if (isUploadCancelled) break;
                const file = activeUploadFiles[activeUploadIndex];
                const prefix = activeUploadFiles.length > 1 ? `[${activeUploadIndex + 1}/${activeUploadFiles.length}] ` : '';
                fileNameEl.innerText = prefix + file.name;
                barFill.style.width = '0%';
                percentEl.innerText = '0%';
                activeUploadedBytes = 0;

                let offset = 0;
                let sentOnce = false;
                let fileSucceeded = false;
                let lastTime = Date.now();
                let lastLoaded = 0;

                while ((offset < file.size || !sentOnce) && !isUploadCancelled) {
                    const currentOffset = offset;
                    const isResume = (currentOffset > 0);
                    const bodyToSend = isResume ? file.slice(currentOffset) : file;

                    const chunkOk = await new Promise((resolve) => {
                        let innerResolved = false;
                        let retryCount = 0;

                        function doSend() {
                            if (isUploadCancelled) {
                                if (!innerResolved) { innerResolved = true; resolve(false); }
                                return;
                            }
                            const xhr = new XMLHttpRequest();
                            currentUploadXhr = xhr;

                            xhr.upload.onprogress = (e) => {
                                if (isUploadCancelled || isUploadPaused) return;
                                const totalBytes = file.size > 0 ? file.size : (e.total || 1);
                                const curTotal = currentOffset + e.loaded;
                                activeUploadedBytes = curTotal;
                                const pct = Math.min(100, Math.round((curTotal / totalBytes) * 100));
                                barFill.style.width = pct + '%';
                                percentEl.innerText = pct + '%';

                                const now = Date.now();
                                const dt = (now - lastTime) / 1000;
                                if (dt >= 0.3) {
                                    const speedMB = ((curTotal - lastLoaded) / (1024 * 1024)) / dt;
                                    speedEl.innerText = `⚡ ${speedMB.toFixed(1)} MB/s`;
                                    lastTime = now;
                                    lastLoaded = curTotal;
                                }
                            };

                            xhr.onload = () => {
                                currentUploadXhr = null;
                                resumeUploadFn = null;
                                if (!innerResolved) {
                                    innerResolved = true;
                                    resolve(xhr.status >= 200 && xhr.status < 300);
                                }
                            };

                            xhr.onerror = () => {
                                currentUploadXhr = null;
                                if (!isUploadCancelled && !isUploadPaused && retryCount < 2) {
                                    retryCount++;
                                    setTimeout(doSend, 300 * retryCount);
                                    return;
                                }
                                if (!innerResolved) {
                                    innerResolved = true;
                                    resolve(false);
                                }
                            };

                            xhr.onabort = () => {
                                currentUploadXhr = null;
                                if (isUploadPaused && !isUploadCancelled) {
                                    resumeUploadFn = () => {
                                        offset = activeUploadedBytes;
                                        doSend();
                                    };
                                } else {
                                    if (!innerResolved) {
                                        innerResolved = true;
                                        resolve(false);
                                    }
                                }
                            };

                            let url = getTargetBaseUrl() + '/upload?filename=' + encodeURIComponent(file.name) + '&seq=' + activeUploadIndex;
                            if (currentOffset > 0) {
                                url += '&offset=' + currentOffset + '&total=' + file.size + '&last=1';
                            }
                            xhr.open('POST', url, true);
                            xhr.setRequestHeader('x-file-name', encodeURIComponent(file.name));
                            if (currentOffset > 0) {
                                xhr.setRequestHeader('x-file-offset', currentOffset.toString());
                                xhr.setRequestHeader('x-file-total', file.size.toString());
                            }
                            xhr.send(bodyToSend);
                        }

                        doSend();
                    });

                    sentOnce = true;
                    if (isUploadCancelled) break;
                    if (isUploadPaused) {
                        while (isUploadPaused && !isUploadCancelled) {
                            await new Promise(r => setTimeout(r, 200));
                        }
                    }
                    if (isUploadCancelled) break;

                    if (!chunkOk) {
                        if (!isUploadPaused) {
                            showToast(`❌ Upload error: ${file.name}`);
                            break;
                        }
                    } else {
                        offset = file.size;
                        fileSucceeded = true;
                    }
                }

                if (!isUploadCancelled && fileSucceeded) {
                    completedCount++;
                    showToast(`✅ (${completedCount}/${activeUploadFiles.length}) ${file.name} uploaded!`);
                    try {
                        uploadedFilesHistory.unshift({
                            name: file.name,
                            size: (file.size / (1024 * 1024)).toFixed(2) + ' MB',
                            time: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
                        });
                        renderUploadedFiles();
                    } catch (histErr) {
                        console.error("History update error:", histErr);
                    }
                }
            }
            if (!isUploadCancelled && activeUploadFiles.length > 1 && completedCount === activeUploadFiles.length) {
                showToast(`🎉 All ${completedCount} files uploaded!`);
            }
            } finally {
                if (!isUploadCancelled) {
                    setTimeout(() => { progressBox.style.display = 'none'; }, 2000);
                    const picker = document.getElementById('filePicker');
                    if (picker) picker.value = '';
                }
                releaseWakeLock();
            }
        }

        function clearUploadedFilesList() {
            uploadedFilesHistory = [];
            renderUploadedFiles();
            showToast("Uploaded files list cleared!");
        }

        function uploadSingleFile(file, onProgress) {
            return new Promise((resolve, reject) => {
                const xhr = new XMLHttpRequest();
                let lastTime = Date.now();
                let lastLoaded = 0;

                xhr.upload.onprogress = (e) => {
                    if (e.lengthComputable) {
                        const now = Date.now();
                        const timeDiff = (now - lastTime) / 1000;
                        if (timeDiff >= 0.3) {
                            const bytesDiff = e.loaded - lastLoaded;
                            const speedBytesSec = bytesDiff / timeDiff;
                            const mbSec = (speedBytesSec / (1024 * 1024)).toFixed(1);
                            const mbps = ((speedBytesSec * 8) / (1000 * 1000)).toFixed(0);
                            onProgress(e.loaded, e.total, `⚡ ${mbSec} MB/s (${mbps} Mbps)`);
                            lastTime = now;
                            lastLoaded = e.loaded;
                        } else if (lastLoaded === 0) {
                            onProgress(e.loaded, e.total, `Calculating...`);
                        }
                    }
                };

                xhr.onload = () => {
                    if (xhr.status >= 200 && xhr.status < 300) {
                        resolve();
                    } else {
                        let errMsg = "Upload failed (" + xhr.status + ")";
                        try {
                            const errData = JSON.parse(xhr.responseText);
                            if (errData && errData.message) {
                                errMsg = errData.message;
                            }
                        } catch (e) {}
                        reject(new Error(errMsg));
                    }
                };

                xhr.onerror = () => reject(new Error("Network upload error"));

                const uploadParams = new URLSearchParams(window.location.search || '');
                uploadParams.set('filename', file.name);
                const uploadUrl = '/upload?' + uploadParams.toString();
                xhr.open('POST', uploadUrl, true);
                xhr.send(file);
            });
        }

        async function checkServerTransferStatus() {
            try {
                const res = await fetch(getTargetBaseUrl() + '/api/transfer/status');
                if (!res.ok) return;
                const data = await res.json();
                const card = document.getElementById('liveTransferCard');
                if (!card) return;
                if (data.active) {
                    card.style.display = 'block';
                    document.getElementById('liveTransferFilename').innerText = data.filename || 'Active Transfer';
                    document.getElementById('liveTransferPercent').innerText = (data.percent || 0) + '%';
                    document.getElementById('liveTransferFill').style.width = (data.percent || 0) + '%';
                    const mbDone = ((data.transferred || 0) / (1024 * 1024)).toFixed(1);
                    const mbTotal = ((data.total || 0) / (1024 * 1024)).toFixed(1);
                    document.getElementById('liveTransferBytes').innerText = mbDone + ' MB / ' + mbTotal + ' MB';
                    const speed = (data.speed_mbps || 0).toFixed(1);
                    const btnStop = document.getElementById('btnLiveTransferStop');
                    if (data.is_paused) {
                        document.getElementById('liveTransferSpeed').innerText = '⏹️ Stopped';
                        if (btnStop) { btnStop.innerText = '▶️ Resume'; btnStop.style.background = '#10B981'; }
                    } else {
                        document.getElementById('liveTransferSpeed').innerText = '⚡ ' + speed + ' MB/s';
                        if (btnStop) { btnStop.innerText = '⏹️ Stop'; btnStop.style.background = '#F59E0B'; }
                    }
                } else {
                    card.style.display = 'none';
                }
            } catch (e) {}
        }

        async function toggleServerTransfer() {
            try {
                const res = await fetch(getTargetBaseUrl() + '/api/transfer/toggle_pause', { method: 'POST' });
                const data = await res.json();
                const btn = document.getElementById('btnLiveTransferStop');
                if (data.is_paused) {
                    if (btn) { btn.innerText = '▶️ Resume'; btn.style.background = '#10B981'; }
                    showToast('⏹️ Transfer stopped');
                } else {
                    if (btn) { btn.innerText = '⏹️ Stop'; btn.style.background = '#F59E0B'; }
                    showToast('▶️ Transfer resumed');
                }
            } catch (e) { showToast('Action failed'); }
        }

        async function cancelServerTransfer() {
            try {
                await fetch(getTargetBaseUrl() + '/api/transfer/cancel', { method: 'POST' });
                const card = document.getElementById('liveTransferCard');
                if (card) card.style.display = 'none';
                showToast('❌ Transfer cancelled');
            } catch (e) { showToast('Cancel failed'); }
        }

        // Poll devices, files & clipboard
        loadDevices();
        setInterval(loadDevices, 5000);
        fetchFiles();
        fetchClipboard();
        checkServerTransferStatus();
        setInterval(() => {
            fetchFiles();
            fetchClipboard();
        }, 3500);
        setInterval(checkServerTransferStatus, 1000);
    </script>
</body>
</html>
"""

class IPhonePortalHTTPHandler(BaseHTTPRequestHandler):
    @property
    def app(self):
        return self.server.app_instance

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', '*')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def log_message(self, format, *args):
        try:
            msg = format % args
            # Suppress raw binary dumps if client attempted TLS / HTTPS handshake
            if "\\x" in msg or "\x16" in msg or "Bad request version" in msg:
                msg = "Client attempted HTTPS connection (TLS ClientHello) on HTTP port. Browser must connect to http://, not https://"
            with open(LOG_FILE_PATH, "a", encoding="utf-8") as f:
                f.write("[Web Portal %s] %s\n" % (self.log_date_time_string(), msg))
        except Exception:
            pass

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        clean_path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if clean_path in ('', '/', '/index.html'):
            content = IOS_HTML_TEMPLATE.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(content)))
            self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
            self.end_headers()
            self.wfile.write(content)
            return

        elif clean_path in ('/upload', '/upload/'):
            # If user opens or pastes /upload in browser, redirect directly to the Web Portal
            self.send_response(302)
            self.send_header('Location', '/')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return

        elif clean_path in ('/airbeam.shortcut', '/shortcut'):
            # If client specifically requests a direct file download (e.g. for Mac or offline backup)
            if "download=1" in self.path or "file" in self.path:
                signed_candidates = [
                    os.path.join(APP_ROOT, "desktop-sender", "assets", "AirBeam_Signed.shortcut"),
                    os.path.join(BUNDLE_DIR, "assets", "AirBeam_Signed.shortcut"),
                    os.path.join(APP_ROOT, "assets", "AirBeam_Signed.shortcut"),
                ]
                shortcut_data = None
                for cand in signed_candidates:
                    if os.path.isfile(cand):
                        try:
                            with open(cand, "rb") as sf:
                                shortcut_data = sf.read()
                            break
                        except Exception:
                            pass
                if not shortcut_data:
                    try: srv_port = self.server.server_address[1]
                    except Exception: srv_port = 8080
                    shortcut_data = generate_airbeam_shortcut(port=srv_port, host="airbeam.local")

                self.send_response(200)
                self.send_header('Content-Type', 'application/x-apple-shortcut')
                self.send_header('Content-Disposition', 'attachment; filename="AirBeam to PC.shortcut"')
                self.send_header('Content-Length', str(len(shortcut_data)))
                self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(shortcut_data)
                return
            else:
                # Direct redirect to the official Apple-signed iCloud Shortcut installer
                self.send_response(302)
                self.send_header('Location', AIRBEAM_ICLOUD_SHORTCUT_URL)
                self.send_header('Content-Length', '0')
                self.end_headers()
                return

        elif clean_path == '/api/ping':
            try:
                srv_port = self.server.server_address[1]
            except Exception:
                srv_port = 8080
            resp = json.dumps({
                "status": "ok",
                "app": "AirBeam",
                "version": "6.0",
                "mdns": "airbeam.local",
                "port": srv_port
            }).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(resp)))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(resp)
            return

        elif clean_path in ('/api/devices', '/api/peers'):
            local_ips = get_all_local_ips()
            pc_ip = get_local_ip()
            if pc_ip and not pc_ip.startswith("127."):
                self.app.local_ip = pc_ip
            else:
                pc_ip = getattr(self.app, "local_ip", None) or "127.0.0.1"
            local_ips.add(pc_ip)

            tablet_ip = None
            for cand in (
                getattr(self.app, "target_ip", None),
                getattr(self.app, "discovered_ip", None),
                getattr(self.app, "entry_ip", None).get().strip() if hasattr(self.app, "entry_ip") else None,
                getattr(self.app, "tablet_router_ip", None),
            ):
                if (
                    cand
                    and len(cand.split('.')) == 4
                    and not cand.startswith(("Searching", "127.", "169.254.", "192.168.100."))
                    and cand not in local_ips
                ):
                    # Skip default placeholder 10.150.131.50 unless PC is actually on the 10.150. subnet
                    if cand == "10.150.131.50" and not pc_ip.startswith("10.150."):
                        continue
                    tablet_ip = cand
                    break

            is_valid_tablet = bool(tablet_ip and tablet_ip not in local_ips)
            try: srv_port = self.server.server_address[1]
            except Exception: srv_port = 8080

            resp_data = {
                "current": {
                    "type": "pc",
                    "name": "Windows PC",
                    "ip": pc_ip,
                    "port": srv_port
                },
                "peer": {
                    "type": "android",
                    "name": "Android Device",
                    "ip": tablet_ip,
                    "port": 8080
                } if is_valid_tablet else None
            }
            body = json.dumps(resp_data).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(body)
            return

        elif clean_path == '/api/transfer/status':
            is_active = getattr(self.app, "is_sending", False)
            is_paused = not self.app.pause_event.is_set() if hasattr(self.app, "pause_event") else False
            transferred = getattr(self.app, "last_transferred_bytes", 0)
            total = getattr(self.app, "total_transfer_bytes", 0)
            cur_file = getattr(self.app, "current_sending_file", "Transferring...")
            pct = int((transferred / total) * 100) if total > 0 else 0
            resp = json.dumps({
                "active": is_active,
                "filename": os.path.basename(cur_file) if cur_file else "Active Transfer",
                "transferred": transferred,
                "total": total,
                "percent": pct,
                "speed_mbps": getattr(self.app, "current_speed_mbps", 0.0),
                "is_paused": is_paused
            }).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(resp)))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(resp)
            return

        elif clean_path in ('/api/transfer/toggle_pause', '/api/transfer/pause', '/api/transfer/stop'):
            if hasattr(self.app, "toggle_pause"):
                self.app.after(0, self.app.toggle_pause)
            is_paused = not self.app.pause_event.is_set() if hasattr(self.app, "pause_event") else False
            resp = json.dumps({"status": "ok", "is_paused": not is_paused}).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(resp)))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(resp)
            return

        elif clean_path == '/api/transfer/cancel':
            if hasattr(self.app, "cancel_transfer"):
                self.app.after(0, self.app.cancel_transfer)
            resp = json.dumps({"status": "ok", "cancelled": True}).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(resp)))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(resp)
            return

        elif clean_path == '/api/files':
            files_list = []
            selected = getattr(self.app, "selected_files", [])
            img_exts = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}
            for idx, fpath in enumerate(selected):
                if os.path.exists(fpath):
                    sz = os.path.getsize(fpath)
                    _, ext = os.path.splitext(fpath.lower())
                    has_thumb = ext in img_exts
                    files_list.append({
                        "index": idx,
                        "name": os.path.basename(fpath),
                        "size": sz,
                        "formatted_size": format_bytes(sz),
                        "thumb_url": f"/thumb/{idx}" if has_thumb else None
                    })
            data = json.dumps(files_list).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(data)
            return

        elif clean_path.startswith('/thumb/'):
            try:
                idx_str = clean_path[len('/thumb/'):]
                idx = int(idx_str)
                selected = getattr(self.app, "selected_files", [])
                if idx < 0 or idx >= len(selected):
                    self.send_response(404)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                filepath = selected[idx]
                if not os.path.exists(filepath):
                    self.send_response(404)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return

                with Image.open(filepath) as img:
                    try:
                        img = ImageOps.exif_transpose(img)
                    except Exception:
                        pass

                    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                        bg = Image.new("RGB", img.size, (15, 23, 42))  # matches #0f172a dark card background
                        rgba = img.convert("RGBA")
                        bg.paste(rgba, mask=rgba.split()[3])
                        img = bg
                    elif img.mode != "RGB":
                        img = img.convert("RGB")

                    img.thumbnail((120, 120))
                    bio = io.BytesIO()
                    img.save(bio, format='JPEG', quality=80)
                    thumb_data = bio.getvalue()

                self.send_response(200)
                self.send_header('Content-Type', 'image/jpeg')
                self.send_header('Content-Length', str(len(thumb_data)))
                self.send_header('Cache-Control', 'public, max-age=3600')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(thumb_data)
                return
            except (IndexError, ValueError, OSError, FileNotFoundError):
                try:
                    self.send_response(404)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                except Exception:
                    pass
                return
            except Exception as e:
                try:
                    self.send_error(500, f"Thumbnail generation error: {e}")
                except Exception:
                    pass
                return

        elif clean_path == '/api/clipboard':
            text = self.app.get_clipboard_safe()
            data = json.dumps({"text": text or ""}).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(data)
            return

        elif clean_path.startswith('/download/') or clean_path in ('/download', '/download/'):
            try:
                idx = None
                if clean_path.startswith('/download/'):
                    part = clean_path[len('/download/'):].strip('/')
                    if part.isdigit():
                        idx = int(part)
                if idx is None:
                    param = query.get('id', query.get('index', [None]))[0]
                    if param is not None and param.isdigit():
                        idx = int(param)
                if idx is None:
                    fn = query.get('filename', query.get('name', [None]))[0]
                    if fn:
                        selected = getattr(self.app, "selected_files", [])
                        for i, fp in enumerate(selected):
                            if os.path.basename(fp) == fn:
                                idx = i
                                break
                if idx is None:
                    self.send_response(302)
                    self.send_header('Location', '/')
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                selected = getattr(self.app, "selected_files", [])
                if idx < 0 or idx >= len(selected) or not os.path.exists(selected[idx]):
                    # Redirect to portal root so browser displays fresh staged file list without 404 error
                    self.send_response(302)
                    self.send_header('Location', '/')
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                filepath = selected[idx]

                total_size = os.path.getsize(filepath)
                filename = os.path.basename(filepath)
                mime_type, _ = mimetypes.guess_type(filepath)
                if not mime_type:
                    mime_type = "application/octet-stream"

                range_header = self.headers.get('Range')
                start_byte = 0
                end_byte = total_size - 1

                if range_header and range_header.startswith('bytes='):
                    try:
                        ranges = range_header[6:].split('-')
                        if ranges[0]:
                            start_byte = int(ranges[0])
                        if ranges[1]:
                            end_byte = int(ranges[1])
                    except Exception:
                        start_byte = 0
                        end_byte = total_size - 1

                chunk_len = (end_byte - start_byte) + 1
                status_code = 206 if range_header else 200

                self.send_response(status_code)
                self.send_header('Content-Type', mime_type)
                safe_name = urllib.parse.quote(filename)
                self.send_header('Content-Disposition', f'attachment; filename="{filename}"; filename*=UTF-8\'\'{safe_name}')
                self.send_header('Accept-Ranges', 'bytes')
                if range_header:
                    self.send_header('Content-Range', f'bytes {start_byte}-{end_byte}/{total_size}')
                self.send_header('Content-Length', str(chunk_len))
                self.end_headers()

                # Stream with kernel zero-copy sendfile and 16MB socket buffer
                try:
                    self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16 * 1024 * 1024)
                except Exception:
                    pass

                self.wfile.flush()
                with open(filepath, 'rb') as f:
                    f.seek(start_byte)
                    sent = 0
                    is_ssl = isinstance(self.connection, getattr(ssl, "SSLSocket", ()))
                    if not is_ssl and hasattr(self.connection, "sendfile"):
                        try:
                            while sent < chunk_len:
                                n = self.connection.sendfile(f, offset=start_byte + sent, count=chunk_len - sent)
                                if n == 0:
                                    break
                                sent += n
                                self.app.record_ios_stream_bytes(n, is_upload=False)
                            return
                        except Exception:
                            f.seek(start_byte + sent)

                    CHUNK = 2 * 1024 * 1024
                    bytes_remaining = chunk_len - sent
                    while bytes_remaining > 0:
                        to_read = min(CHUNK, bytes_remaining)
                        buf = f.read(to_read)
                        if not buf:
                            break
                        try:
                            self.connection.sendall(buf)
                        except Exception:
                            self.wfile.write(buf)
                            self.wfile.flush()
                        bytes_remaining -= len(buf)
                        self.app.record_ios_stream_bytes(len(buf), is_upload=False)
                return
            except Exception:
                return

        elif clean_path == '/download-all.zip':
            try:
                selected = [f for f in getattr(self.app, "selected_files", []) if os.path.exists(f)]
                if not selected:
                    self.send_error(404, "No staged files available to download")
                    return

                self.send_response(200)
                self.send_header('Content-Type', 'application/zip')
                zip_filename = f"AirBeam_Bundle_{int(time.time())}.zip"
                safe_name = urllib.parse.quote(zip_filename)
                self.send_header('Content-Disposition', f'attachment; filename="{zip_filename}"; filename*=UTF-8\'\'{safe_name}')
                self.send_header('Connection', 'close')
                self.end_headers()

                seen_counts: Dict[str, int] = {}
                adapter = SocketStreamAdapter(self.wfile, record_cb=lambda n: self.app.record_ios_stream_bytes(n, is_upload=False))
                with zipfile.ZipFile(adapter, mode='w', compression=zipfile.ZIP_STORED) as zf:
                    for fpath in selected:
                        base_arc = sanitize_ntfs_filename(os.path.basename(fpath))
                        if base_arc in seen_counts:
                            seen_counts[base_arc] += 1
                            stem, ext = os.path.splitext(base_arc)
                            arcname = f"{stem} ({seen_counts[base_arc]}){ext}"
                        else:
                            seen_counts[base_arc] = 0
                            arcname = base_arc
                        zf.write(fpath, arcname=arcname)
                return
            except Exception:
                return

        self.send_error(404, "Not Found")

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        clean_path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if clean_path in ('/api/transfer/toggle_pause', '/api/transfer/pause', '/api/transfer/stop'):
            if hasattr(self.app, "toggle_pause"):
                self.app.after(0, self.app.toggle_pause)
            is_paused = not self.app.pause_event.is_set() if hasattr(self.app, "pause_event") else False
            resp = json.dumps({"status": "ok", "is_paused": not is_paused}).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(resp)))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(resp)
            return

        elif clean_path == '/api/transfer/cancel':
            if hasattr(self.app, "cancel_transfer"):
                self.app.after(0, self.app.cancel_transfer)
            resp = json.dumps({"status": "ok", "cancelled": True}).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(resp)))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(resp)
            return

        if clean_path == '/upload':
            if query.get('action', [''])[0] == 'cancel':
                cfn = query.get('filename', [''])[0]
                if cfn:
                    recv_dir = getattr(self.app, "iphone_received_dir", IPHONE_RECEIVED_DIR)
                    part = os.path.join(recv_dir, sanitize_ntfs_filename(urllib.parse.unquote(cfn)) + ".part")
                    if os.path.exists(part):
                        try: os.remove(part)
                        except Exception: pass
                resp = json.dumps({"status": "cancelled"}).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(resp)))
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(resp)
                return
            # Extract filename from query parameter, X-Filename / X-File-Name header, or Content-Disposition
            raw_filename = query.get('filename', [''])[0]
            if not raw_filename:
                raw_filename = (
                    self.headers.get('X-Filename')
                    or self.headers.get('x-filename')
                    or self.headers.get('X-File-Name')
                    or self.headers.get('x-file-name')
                    or ''
                )
            if not raw_filename:
                cd = self.headers.get('Content-Disposition') or self.headers.get('content-disposition') or ''
                m = re.search(r'filename\*?=(?:UTF-8'')?"?([^;\r\n"]+)"?', cd, re.IGNORECASE)
                if m:
                    raw_filename = m.group(1)

            ct_header = self.headers.get('Content-Type', '')
            is_multipart = ct_header.strip().lower().startswith('multipart/form-data')
            boundary_bytes = None
            if is_multipart:
                m_bound = re.search(r'boundary=([^;\s]+)', ct_header, re.IGNORECASE)
                if m_bound:
                    raw_bound = m_bound.group(1).strip('"\'')
                    boundary_bytes = raw_bound.encode('utf-8')

            content_len = int(self.headers.get('Content-Length', 0))

            # Detect whether sender is Android by checking three signals in order
            ref = (self.headers.get("Referer") or "").lower()
            ua = (self.headers.get("User-Agent") or "").lower()
            is_android = (
                query.get("source", [""])[0].lower() == "android"
                or "source=android" in ref
                or "android" in ua
            )

            recv_dir = getattr(self.app, "android_received_dir", ANDROID_RECEIVED_DIR) if is_android else getattr(self.app, "iphone_received_dir", IPHONE_RECEIVED_DIR)
            os.makedirs(recv_dir, exist_ok=True)

            # Free Disk Space Guard: check available disk space before pre-allocation / streaming
            try:
                free_space = shutil.disk_usage(recv_dir).free
                if content_len > free_space:
                    err_resp = json.dumps({
                        "status": "error",
                        "message": "⚠️ Not enough free disk space on receiver"
                    }).encode('utf-8')
                    self.send_response(507)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(err_resp)))
                    self.send_header('Access-Control-Allow-Origin', '*')
                    self.end_headers()
                    self.wfile.write(err_resp)
                    return
            except Exception:
                pass

            # Handle multipart streaming if body is multipart/form-data
            header_len = 0
            if is_multipart and boundary_bytes:
                header_buf = b""
                while b"\r\n\r\n" not in header_buf:
                    chunk = self.rfile.readline()
                    if not chunk:
                        break
                    header_buf += chunk
                header_str = header_buf.decode('utf-8', errors='ignore')
                m_fname = re.search(r'filename\*?=(?:UTF-8'')?"?([^;\r\n"]+)"?', header_str, re.IGNORECASE)
                if m_fname:
                    raw_filename = m_fname.group(1)

                part_tail = b"\r\n--" + boundary_bytes + b"--\r\n"
                tail_len = len(part_tail)
                header_len = len(header_buf)
                payload_len = max(0, content_len - header_len - tail_len)
            else:
                payload_len = content_len

            was_unnamed_upload = (not raw_filename or raw_filename.lower() in ('upload.bin', 'blob', 'unnamed_upload.bin', 'archive.zip'))
            # Fallback extension if filename remains unspecified
            if not raw_filename or raw_filename.lower() in ('upload.bin', 'blob', 'unnamed_upload.bin'):
                ct = ct_header.split(';')[0].strip().lower()
                ext = mimetypes.guess_extension(ct) or ''
                if ct == 'video/quicktime':
                    ext = '.mov'
                elif ct == 'image/jpeg':
                    ext = '.jpg'
                ts_ms = int(time.time() * 1000)
                if ext:
                    raw_filename = f"AirBeam_Beamed_{ts_ms}{ext}"
                else:
                    raw_filename = f"AirBeam_Beamed_{ts_ms}.bin"

            clean_filename = sanitize_ntfs_filename(urllib.parse.unquote(raw_filename))
            if not clean_filename:
                clean_filename = f"AirBeam_Beamed_{int(time.time() * 1000)}.bin"
            filename = clean_filename

            offset_param = query.get('offset', [None])[0]
            if offset_param is None:
                offset_param = self.headers.get('x-file-offset') or self.headers.get('X-File-Offset') or '-1'
            try:
                offset_val = int(offset_param)
            except Exception:
                offset_val = -1

            # Use unique .part filename for single-shot uploads so concurrent/rapid multi-photo uploads never collide
            part_path = os.path.join(recv_dir, filename + ".part") if offset_val >= 0 else os.path.join(recv_dir, f"{filename}.{uuid.uuid4().hex[:6]}.part")
            final_path = os.path.join(recv_dir, filename)

            base, ext = os.path.splitext(filename)
            counter = 1
            while os.path.exists(final_path):
                final_path = os.path.join(recv_dir, f"{base} ({counter}){ext}")
                counter += 1

            try:
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16 * 1024 * 1024)
            except Exception:
                pass

            CHUNK = 2 * 1024 * 1024
            bytes_left = payload_len
            bytes_received = 0
            start_time = time.time()
            try:
                open_mode = 'r+b' if (offset_val > 0 and os.path.exists(part_path)) else 'wb'
                with open(part_path, open_mode, buffering=8 * 1024 * 1024) as f:
                    if offset_val > 0:
                        f.seek(offset_val)
                    while bytes_left > 0:
                        to_read = min(CHUNK, bytes_left)
                        buf = self.rfile.read(to_read)
                        if not buf:
                            break
                        f.write(buf)
                        bytes_left -= len(buf)
                        bytes_received += len(buf)
                        if hasattr(self.app, "record_ios_stream_bytes"):
                            try: self.app.record_ios_stream_bytes(len(buf), is_upload=True)
                            except Exception: pass
                        if hasattr(self.app, "update_ios_upload_progress"):
                            try:
                                total_sz = int(query.get('total', [payload_len])[0])
                                self.app.update_ios_upload_progress(filename, bytes_received + max(0, offset_val), total_sz, start_time)
                            except Exception: pass

                if is_multipart and boundary_bytes:
                    rem = content_len - (header_len + (payload_len - bytes_left))
                    if rem > 0:
                        self.rfile.read(rem)

                is_last_chunk = (
                    query.get('last', ['0'])[0] == '1'
                    or self.headers.get('x-file-last') == '1'
                    or offset_val < 0
                )
                if is_last_chunk:
                    if os.path.exists(part_path):
                        if os.path.exists(final_path):
                            try: os.remove(final_path)
                            except Exception: pass
                        try:
                            os.rename(part_path, final_path)
                        except Exception:
                            try:
                                shutil.copyfile(part_path, final_path)
                                os.remove(part_path)
                            except Exception: pass

                    # Auto-unpack multi-photo ZIP bundles sent by iOS Shortcuts 'Make Archive' (or ?unzip=1)
                    ct_clean = ct_header.split(';')[0].strip().lower()
                    should_auto_unzip = (
                        query.get('unzip', ['0'])[0] == '1'
                        or (
                            query.get('keepzip', ['0'])[0] != '1'
                            and was_unnamed_upload
                            and (ct_clean in ('application/zip', 'application/x-zip-compressed') or final_path.lower().endswith('.zip'))
                            and zipfile.is_zipfile(final_path)
                        )
                    )
                    extracted_paths = []
                    if should_auto_unzip and os.path.exists(final_path):
                        try:
                            with zipfile.ZipFile(final_path, 'r') as zf:
                                for member in zf.infolist():
                                    if member.is_dir():
                                        continue
                                    m_base = os.path.basename(member.filename.replace('\\', '/'))
                                    if not m_base or m_base.startswith('._') or '__MACOSX' in member.filename:
                                        continue
                                    clean_m = sanitize_ntfs_filename(m_base)
                                    out_p = os.path.join(recv_dir, clean_m)
                                    m_stem, m_ext = os.path.splitext(clean_m)
                                    mc = 1
                                    while os.path.exists(out_p):
                                        out_p = os.path.join(recv_dir, f"{m_stem} ({mc}){m_ext}")
                                        mc += 1
                                    with zf.open(member, 'r') as src_f, open(out_p, 'wb') as dst_f:
                                        shutil.copyfileobj(src_f, dst_f, length=2 * 1024 * 1024)
                                    extracted_paths.append(out_p)
                            if extracted_paths:
                                try: os.remove(final_path)
                                except Exception: pass
                                final_path = extracted_paths[-1]
                        except Exception as uz_err:
                            print(f"Auto-unzip skipped: {uz_err}")

                    if hasattr(self.app, "complete_ios_upload_progress"):
                        disp_name = f"{len(extracted_paths)} files" if len(extracted_paths) > 1 else os.path.basename(final_path)
                        self.app.complete_ios_upload_progress(disp_name, payload_len, start_time)

                    if is_android:
                        if hasattr(self.app, "on_android_receive_complete"):
                            self.app.after(0, lambda p=final_path: self.app.on_android_receive_complete(p))
                    else:
                        if hasattr(self.app, "on_ios_receive_complete"):
                            self.app.after(0, lambda p=final_path: self.app.on_ios_receive_complete(p))

                    resp = json.dumps({
                        "status": "ok",
                        "filename": os.path.basename(final_path),
                        "extracted_count": len(extracted_paths) if extracted_paths else 1,
                        "complete": True,
                        "size": payload_len
                    }).encode('utf-8')
                else:
                    resp = json.dumps({"status": "ok", "filename": os.path.basename(part_path), "offset": offset_val, "complete": False, "size": payload_len}).encode('utf-8')
                self.close_connection = True
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(resp)))
                self.send_header('Connection', 'close')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                if os.path.exists(part_path):
                    try: os.remove(part_path)
                    except: pass
                self.send_error(500, f"Upload error: {e}")
                return

        elif clean_path == '/api/clipboard':
            content_len = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_len).decode('utf-8', errors='replace')
            try:
                data = json.loads(body)
                text = data.get('text', '')
                self.app.set_clipboard_safe(text)
                resp = json.dumps({"status": "ok", "text": text}).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(resp)))
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                self.send_error(400, f"Invalid JSON: {e}")
                return

        self.send_error(404, "Not Found")

def get_portal_ssl_context():
    candidates = [
        (os.path.join(BUNDLE_DIR, "assets", "airbeam_cert.pem"), os.path.join(BUNDLE_DIR, "assets", "airbeam_key.pem")),
        (os.path.join(APP_ROOT, "desktop-sender", "assets", "airbeam_cert.pem"), os.path.join(APP_ROOT, "desktop-sender", "assets", "airbeam_key.pem")),
        (os.path.join(APP_ROOT, "assets", "airbeam_cert.pem"), os.path.join(APP_ROOT, "assets", "airbeam_key.pem")),
    ]
    for cert_path, key_path in candidates:
        if os.path.isfile(cert_path) and os.path.isfile(key_path):
            try:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
                return ctx
            except Exception as e:
                log_error_to_file("SSL_INIT", f"Failed loading cert chain from {cert_path}: {e}")
    return None

class DualThreadedServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, RequestHandlerClass, ssl_context=None, bind_and_activate=True):
        self.ssl_context = ssl_context
        super().__init__(server_address, RequestHandlerClass, bind_and_activate)

    def finish_request(self, request, client_address):
        if self.ssl_context is not None:
            try:
                request.settimeout(5.0)
                first_byte = request.recv(1, socket.MSG_PEEK)
                if not first_byte:
                    try:
                        request.close()
                    except Exception:
                        pass
                    return
                request.settimeout(30.0)
                if first_byte == b'\x16':
                    # Client initiated TLS / HTTPS handshake (0x16 = TLS Record Handshake)
                    request = self.ssl_context.wrap_socket(request, server_side=True)
            except (socket.timeout, ssl.SSLError, OSError):
                try:
                    request.close()
                except Exception:
                    pass
                return
            except Exception:
                try:
                    request.settimeout(30.0)
                except Exception:
                    pass
        else:
            try:
                request.settimeout(30.0)
            except Exception:
                pass
        return self.RequestHandlerClass(request, client_address, self)

class IPhonePortalServer:
    def __init__(self, app_instance, ports=IPHONE_PORTAL_PORTS):
        self.app_instance = app_instance
        self.ports = list(ports) if isinstance(ports, (list, tuple)) else [ports]
        self.servers = []
        self.threads = []
        self.ssl_context = get_portal_ssl_context()

    def start(self):
        started = []
        for p in self.ports:
            try:
                srv = DualThreadedServer(('0.0.0.0', p), IPhonePortalHTTPHandler, ssl_context=self.ssl_context)
                srv.app_instance = self.app_instance
                try:
                    srv.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    srv.socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8 * 1024 * 1024)
                except Exception:
                    pass
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                self.servers.append(srv)
                self.threads.append(t)
                started.append(p)
                print(f"IPhonePortalServer running on port {p} (Dual HTTP+HTTPS: {'Active' if self.ssl_context else 'HTTP-only'})")
            except Exception as e:
                print(f"Failed to start IPhonePortalServer on port {p}: {e}")
        return len(started) > 0

    def stop(self):
        for srv in self.servers:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        self.servers.clear()
        self.threads.clear()


def generate_airbeam_shortcut(port: int = 8080, host: str = "airbeam.local") -> bytes:
    """
    Generates a native Apple Shortcut binary plist (bplist00) configured
    as an ActionExtension for the iOS Share Sheet. Allows 1-click beaming
    of photos, videos, and files straight from the Share menu to AirBeam.
    """
    target_url = f"http://{host}:{port}/upload"
    shortcut_dict = {
        "WFWorkflowClientRelease": "15.0",
        "WFWorkflowClientVersion": "2600.0",
        "WFWorkflowMinimumClientVersion": 900,
        "WFWorkflowMinimumClientVersionString": "900",
        "WFWorkflowIcon": {
            "WFWorkflowIconStartColor": 4282601983,
            "WFWorkflowIconGlyphNumber": 59714,
        },
        "WFWorkflowTypes": [
            "ActionExtension"
        ],
        "WFWorkflowInputContentItemClasses": [
            "WFGenericFileContentItem",
            "WFImageContentItem",
            "WFAVAssetContentItem",
            "WFPDFContentItem",
            "WFFolderContentItem"
        ],
        "WFWorkflowActions": [
            {
                "WFWorkflowActionIdentifier": "is.workflow.actions.repeat.each",
                "WFWorkflowActionParameters": {
                    "GroupingIdentifier": "A1B2C3D4-E5F6-47A8-B9C0-1234567890AB",
                    "WFControlFlowMode": 0,
                    "WFInput": {
                        "Value": {
                            "Type": "ExtensionInput"
                        },
                        "WFSerializationType": "WFTextTokenAttachment"
                    }
                }
            },
            {
                "WFWorkflowActionIdentifier": "is.workflow.actions.downloadurl",
                "WFWorkflowActionParameters": {
                    "WFURL": target_url,
                    "WFHTTPMethod": "POST",
                    "WFHTTPBodyType": "File",
                    "WFRequestVariable": {
                        "Value": {
                            "Type": "Variable",
                            "VariableName": "Repeat Item"
                        },
                        "WFSerializationType": "WFTextTokenAttachment"
                    }
                }
            },
            {
                "WFWorkflowActionIdentifier": "is.workflow.actions.repeat.each",
                "WFWorkflowActionParameters": {
                    "GroupingIdentifier": "A1B2C3D4-E5F6-47A8-B9C0-1234567890AB",
                    "WFControlFlowMode": 2
                }
            },
            {
                "WFWorkflowActionIdentifier": "is.workflow.actions.notification",
                "WFWorkflowActionParameters": {
                    "WFNotificationActionTitle": "AirBeam",
                    "WFNotificationActionBody": "All files beamed to PC successfully!"
                }
            }
        ]
    }
    return plistlib.dumps(shortcut_dict, fmt=plistlib.FMT_BINARY)


class AirBeamMDNSResponder:
    """
    Zero-dependency dynamic mDNS (UDP 5353) and local DNS (UDP 53) responder for airbeam.local.
    Subnet-aware & multi-interface dynamic:
      - Automatically discovers all active network adapters (Home Wi-Fi, Windows Hotspot 192.168.137.1,
        and iPhone Personal Hotspot 172.20.10.x) via Win32 iphlpapi GetIpAddrTable with zero CPU overhead.
      - Continuously joins multicast group 224.0.0.251 on newly enabled interfaces (e.g. when Hotspot turns ON).
      - Subnet matches incoming queries:
          * 192.168.137.x query -> answers with 192.168.137.1
          * 172.20.10.x query -> answers with PC's 172.20.10.x IP
          * LAN query -> answers with PC's Wi-Fi IP
      - Interface-directed multicast responses via socket.IP_MULTICAST_IF plus direct unicast reply to client.
      - Dual listener: answers both mDNS queries (UDP 5353) and standard DNS queries (UDP 53) so Apple
        Shortcuts and Safari seamlessly resolve http://airbeam.local:8080 across all 3 networking modes.
    """
    def __init__(self, app_instance, hostname: str = "airbeam.local"):
        self.app = app_instance
        self.hostname = hostname.lower().strip()
        self.running = False
        self.thread = None
        self.sock_mdns = None
        self.sock_dns = None
        self.joined_interfaces = set()

    def _build_dns_label(self, hostname: str) -> bytes:
        parts = hostname.split('.')
        buf = b""
        for p in parts:
            if p:
                b = p.encode('utf-8')
                buf += bytes([len(b)]) + b
        buf += b"\x00"
        return buf

    def get_active_ipv4_interfaces(self) -> list:
        """
        Fast, zero-subprocess discovery of active IPv4 interfaces and subnet masks via Win32 iphlpapi.
        Returns list of tuples: [(ip_str, mask_str), ...]
        """
        res = []
        try:
            GetIpAddrTable = ctypes.windll.iphlpapi.GetIpAddrTable
            buf = ctypes.create_string_buffer(65536)
            size = wintypes.ULONG(65536)
            if GetIpAddrTable(buf, ctypes.byref(size), 0) == 0:
                num = struct.unpack_from('I', buf.raw, 0)[0]
                for i in range(num):
                    offset = 4 + i * 24
                    addr_bytes = buf.raw[offset:offset+4]
                    mask_bytes = buf.raw[offset+8:offset+12]
                    ip = socket.inet_ntoa(addr_bytes)
                    mask = socket.inet_ntoa(mask_bytes)
                    if not ip.startswith(('127.', '169.254.', '0.', '192.168.100.')):
                        res.append((ip, mask))
        except Exception:
            pass

        if not res:
            try:
                for item in socket.getaddrinfo(socket.gethostname(), None):
                    if item[0] == socket.AF_INET:
                        ip = item[4][0]
                        if not ip.startswith(('127.', '169.254.', '0.', '192.168.100.')):
                            res.append((ip, '255.255.255.0'))
            except Exception:
                pass
        return res

    def _sync_memberships(self):
        if not self.sock_mdns:
            return
        interfaces = self.get_active_ipv4_interfaces()
        current_ips = {ip for ip, _ in interfaces}

        for ip, _ in interfaces:
            if ip not in self.joined_interfaces:
                try:
                    mreq = socket.inet_aton('224.0.0.251') + socket.inet_aton(ip)
                    self.sock_mdns.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                    self.joined_interfaces.add(ip)
                except OSError:
                    pass

        stale = self.joined_interfaces - current_ips
        for ip in stale:
            self.joined_interfaces.discard(ip)

    def _get_best_reply_ip(self, client_ip: str) -> str:
        if client_ip.startswith('127.'):
            return '127.0.0.1'

        interfaces = self.get_active_ipv4_interfaces()

        # Match client subnet
        try:
            client_int = struct.unpack('!I', socket.inet_aton(client_ip))[0]
            for if_ip, mask in interfaces:
                if_int = struct.unpack('!I', socket.inet_aton(if_ip))[0]
                mask_int = struct.unpack('!I', socket.inet_aton(mask))[0]
                if (client_int & mask_int) == (if_int & mask_int):
                    return if_ip
        except Exception:
            pass

        # Windows Hotspot client
        if client_ip.startswith('192.168.137.'):
            return '192.168.137.1'

        # iPhone Personal Hotspot client
        if client_ip.startswith('172.20.10.'):
            for if_ip, _ in interfaces:
                if if_ip.startswith('172.20.10.'):
                    return if_ip

        # Tablet / Android Hotspot client (192.168.43.x)
        if client_ip.startswith('192.168.43.'):
            for if_ip, _ in interfaces:
                if if_ip.startswith('192.168.43.'):
                    return if_ip

        # Any matching /24 subnet prefix
        parts = client_ip.split('.')
        if len(parts) == 4:
            pfx = f"{parts[0]}.{parts[1]}.{parts[2]}."
            for if_ip, _ in interfaces:
                if if_ip.startswith(pfx):
                    return if_ip

        cur_app_ip = getattr(self.app, "local_ip", None)
        if cur_app_ip and not cur_app_ip.startswith(('127.', '169.254.')):
            return cur_app_ip

        if interfaces:
            return interfaces[0][0]

        return '192.168.137.1'

    def start(self):
        if self.running:
            return
        self.running = True
        self.thread = threading.Thread(target=self._run, daemon=True, name="AirBeamMDNS")
        self.thread.start()

    def stop(self):
        self.running = False
        for s in (self.sock_mdns, self.sock_dns):
            if s:
                try: s.close()
                except Exception: pass
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=1.5)

    def _run(self):
        target_label = self._build_dns_label(self.hostname)

        # 1. mDNS socket on UDP port 5353
        try:
            self.sock_mdns = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            self.sock_mdns.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock_mdns.bind(('', 5353))
            mreq_any = socket.inet_aton('224.0.0.251') + socket.inet_aton('0.0.0.0')
            self.sock_mdns.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq_any)
            self.sock_mdns.settimeout(0.5)
        except Exception:
            pass

        # 2. Local DNS fallback socket on UDP port 53
        try:
            self.sock_dns = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            self.sock_dns.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock_dns.bind(('', 53))
            self.sock_dns.settimeout(0.5)
        except Exception:
            pass

        self._sync_memberships()
        last_sync = time.time()

        while self.running:
            now = time.time()
            if now - last_sync >= 1.5:
                self._sync_memberships()
                last_sync = now

            # Process incoming mDNS queries (UDP 5353)
            if self.sock_mdns:
                try:
                    data, addr = self.sock_mdns.recvfrom(2048)
                    if len(data) >= 12 and (struct.unpack('!H', data[2:4])[0] & 0x8000) == 0:
                        lower = data.lower()
                        if b'airbeam-android' in lower or b'airbeam-tablet' in lower:
                            continue
                        if b'airbeam' in lower and b'local' in lower:
                            qid = data[:2]
                            client_ip = addr[0]
                            resp_ip = self._get_best_reply_ip(client_ip)

                            # If specifically for airbeam-pc.local, always answer
                            is_pc_query = b'airbeam-pc' in lower

                            # PC always responds for airbeam.local and airbeam-pc.local.
                            # Both PC and Android portals feature the unified Device Switcher so
                            # the user can seamlessly toggle between PC and Tablet with zero conflicts!

                            reply_label = self._build_dns_label("airbeam-pc.local") if is_pc_query else target_label
                            header = qid + struct.pack('!HHHHH', 0x8400, 0, 1, 0, 0)
                            answer = reply_label + struct.pack('!HHIH', 1, 0x8001, 120, 4) + socket.inet_aton(resp_ip)
                            packet = header + answer

                            # Direct unicast to client
                            try:
                                self.sock_mdns.sendto(packet, addr)
                            except Exception:
                                pass

                            # Interface-directed multicast
                            try:
                                if resp_ip != '127.0.0.1':
                                    self.sock_mdns.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(resp_ip))
                                self.sock_mdns.sendto(packet, ('224.0.0.251', 5353))
                            except Exception:
                                pass
                except (socket.timeout, OSError):
                    pass

            # Process incoming standard DNS queries (UDP 53)
            if self.sock_dns:
                try:
                    data, addr = self.sock_dns.recvfrom(2048)
                    if len(data) >= 12 and (struct.unpack('!H', data[2:4])[0] & 0x8000) == 0:
                        lower = data.lower()
                        if b'airbeam' in lower:
                            qid = data[:2]
                            client_ip = addr[0]
                            resp_ip = self._get_best_reply_ip(client_ip)

                            idx = 12
                            while idx < len(data) and data[idx] != 0:
                                idx += 1 + data[idx]
                            idx += 1
                            qsec = data[12:idx+4] if idx + 4 <= len(data) else target_label + b'\x00\x01\x00\x01'

                            dns_header = qid + b'\x81\x80\x00\x01\x00\x01\x00\x00\x00\x00'
                            ans_sec = b'\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x3c\x00\x04' + socket.inet_aton(resp_ip)
                            self.sock_dns.sendto(dns_header + qsec + ans_sec, addr)
                except (socket.timeout, OSError):
                    pass

# --- AirBeam PC-to-PC Multi-Stream Receiver Server ---
class PCReceiverServer:
    def __init__(self, app_instance, port=NIO_PORT):
        self.app_instance = app_instance
        self.port = port
        self.server_sock = None
        self.running = False
        self.active_transfers = {}
        self.transfers_lock = threading.Lock()

    def start(self):
        if self.running:
            return
        self.running = True
        t = threading.Thread(target=self._run, daemon=True)
        t.start()

    def stop(self):
        self.running = False
        if self.server_sock:
            try:
                self.server_sock.close()
            except Exception:
                pass

    def _run(self):
        try:
            self.server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                self.server_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16 * 1024 * 1024)
            except Exception:
                pass
            self.server_sock.bind(("0.0.0.0", self.port))
            self.server_sock.listen(32)
            print(f"PCReceiverServer active and listening on port {self.port}")
            if hasattr(self.app_instance, "on_pc_receiver_ready") and getattr(self.app_instance, "_is_alive", True):
                try:
                    self.app_instance.after(0, lambda: self.app_instance.on_pc_receiver_ready(self.port, True))
                except Exception:
                    pass

            while self.running:
                try:
                    client_sock, client_addr = self.server_sock.accept()
                    client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    try:
                        client_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16 * 1024 * 1024)
                    except Exception:
                        pass
                    threading.Thread(target=self._handle_client, args=(client_sock, client_addr), daemon=True).start()
                except Exception as ex:
                    if self.running:
                        print(f"PCReceiverServer accept error: {ex}")
                    break
        except Exception as e:
            err_msg = str(e)
            print(f"PCReceiverServer bind error on port {self.port}: {err_msg}")
            if hasattr(self.app_instance, "on_pc_receiver_ready") and getattr(self.app_instance, "_is_alive", True):
                try:
                    self.app_instance.after(0, lambda err=err_msg: self.app_instance.on_pc_receiver_ready(self.port, False, err))
                except Exception:
                    pass

    def _read_exact(self, sock, count):
        buf = bytearray(count)
        view = memoryview(buf)
        pos = 0
        while pos < count:
            r = sock.recv_into(view[pos:])
            if not r:
                raise ConnectionResetError("Socket closed prematurely while reading expected data")
            pos += r
        return bytes(buf)

    def _handle_client(self, sock, addr):
        try:
            magic = sock.recv(4)
            if not magic:
                sock.close()
                return

            if magic == b"ABM_":
                rest = self._read_exact(sock, 4)
                if magic + rest == b"ABM_CTRL":
                    self._handle_control_connection(sock, addr)
                else:
                    sock.close()
            elif magic == b"ABM2":
                self._handle_worker_connection(sock, addr)
            elif magic in (b"GET ", b"POST", b"HEAD"):
                ip = get_local_ip()
                body = f"AirBeam v6.0 [{ARCH_TAG}] PC Receiver Active on Port {self.port}!\nTransfer files directly using AirBeam desktop app or open http://{ip}:8080 in your browser.\n".encode("utf-8")
                resp = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: " + str(len(body)).encode("utf-8") + b"\r\nConnection: close\r\n\r\n" + body
                sock.sendall(resp)
                sock.close()
            else:
                sock.close()
        except Exception:
            try:
                sock.close()
            except Exception:
                pass

    def _handle_control_connection(self, sock, addr):
        transfer_id = None
        try:
            hdr_len_bytes = self._read_exact(sock, 4)
            manifest_len = struct.unpack("!I", hdr_len_bytes)[0]
            manifest_json_bytes = self._read_exact(sock, manifest_len)
            manifest = json.loads(manifest_json_bytes.decode("utf-8"))

            transfer_id = manifest["transfer_id"]
            raw_filename = manifest.get("filename", f"received_{int(time.time())}")
            clean_filename = sanitize_ntfs_filename(raw_filename)
            filesize = manifest.get("filesize", 0)
            total_chunks = manifest.get("total_chunks", 1)

            os.makedirs(PC_RECEIVED_DIR, exist_ok=True)

            # Free Disk Space Guard: check available disk space before pre-allocation / streaming
            try:
                free_space = shutil.disk_usage(PC_RECEIVED_DIR).free
                if filesize > free_space:
                    sock.sendall(b"ERR_DISK_SPACE: Not enough free disk space on receiver")
                    sock.close()
                    return
            except Exception:
                pass

            dest_path = os.path.join(PC_RECEIVED_DIR, clean_filename)
            base, ext = os.path.splitext(clean_filename)
            c = 1
            while os.path.exists(dest_path):
                dest_path = os.path.join(PC_RECEIVED_DIR, f"{base} ({c}){ext}")
                c += 1

            part_path = dest_path + ".airbeam.part"

            with open(part_path, "wb") as f_init:
                if filesize > 0:
                    f_init.seek(filesize - 1)
                    f_init.write(b'\0')

            with self.transfers_lock:
                self.active_transfers[transfer_id] = {
                    "transfer_id": transfer_id,
                    "filename": os.path.basename(dest_path),
                    "filesize": filesize,
                    "dest_path": dest_path,
                    "part_path": part_path,
                    "total_chunks": total_chunks,
                    "received_chunks": 0,
                    "bytes_received": 0,
                    "worker_handles": [],
                    "lock": threading.Lock(),
                    "start_time": time.time(),
                    "sender_ip": addr[0],
                    "ctrl_sock": sock,
                    "done_event": threading.Event()
                }

            sock.sendall(b"MANIFEST_OK")

            if hasattr(self.app_instance, "on_pc_receive_start"):
                self.app_instance.after(0, lambda: self.app_instance.on_pc_receive_start(
                    os.path.basename(dest_path), filesize, addr[0]
                ))

            # Wait for client FINALIZE / CANCEL frame (or done_event) and reply FINALIZE_OK cleanly
            try:
                sock.settimeout(300.0)
                fin_len_bytes = self._read_exact(sock, 4)
                fin_len = struct.unpack("!I", fin_len_bytes)[0]
                if 0 < fin_len <= 1024 * 1024:
                    fin_json_bytes = self._read_exact(sock, fin_len)
                    fin_msg = json.loads(fin_json_bytes.decode("utf-8", errors="replace"))
                    fin_action = str(fin_msg.get("action", "")).upper()
                    if fin_action == "FINALIZE":
                        with self.transfers_lock:
                            t_obj = self.active_transfers.get(transfer_id)
                        if t_obj:
                            t_obj["done_event"].wait(timeout=30.0)
                        sock.sendall(b"FINALIZE_OK\n")
                    elif fin_action == "CANCEL":
                        sock.sendall(b"CANCEL_OK\n")
            except Exception:
                with self.transfers_lock:
                    t_obj = self.active_transfers.get(transfer_id)
                if t_obj:
                    t_obj["done_event"].wait(timeout=5.0)

            try:
                sock.close()
            except Exception:
                pass
        except Exception as e:
            print(f"Control connection error: {e}")
            try:
                sock.close()
            except Exception:
                pass
        finally:
            if transfer_id:
                with self.transfers_lock:
                    transfer = self.active_transfers.pop(transfer_id, None)
                if transfer:
                    with transfer["lock"]:
                        for wh in transfer.get("worker_handles", []):
                            try:
                                wh.close()
                            except Exception:
                                pass
                    part_path = transfer.get("part_path")
                    if part_path and os.path.exists(part_path) and not transfer["done_event"].is_set():
                        try:
                            os.remove(part_path)
                        except Exception:
                            pass

    def _handle_worker_connection(self, sock, addr):
        worker_file = None
        current_transfer_id = None
        try:
            while self.running:
                hdr_bytes = bytearray(32)
                hdr_view = memoryview(hdr_bytes)
                pos = 0
                while pos < 32:
                    r = sock.recv_into(hdr_view[pos:])
                    if not r:
                        return
                    pos += r

                transfer_id, chunk_idx, total_chunks, chunk_off, chunk_len = struct.unpack("!QIIQQ", hdr_bytes)

                with self.transfers_lock:
                    transfer = self.active_transfers.get(transfer_id)

                if not transfer:
                    break

                if worker_file is None or current_transfer_id != transfer_id:
                    if worker_file:
                        try:
                            worker_file.close()
                        except Exception:
                            pass
                    current_transfer_id = transfer_id
                    worker_file = open(transfer["part_path"], "r+b", buffering=0)
                    with transfer["lock"]:
                        transfer["worker_handles"].append(worker_file)

                payload = bytearray(chunk_len)
                p_view = memoryview(payload)
                pos = 0
                while pos < chunk_len:
                    r = sock.recv_into(p_view[pos:])
                    if not r:
                        raise ConnectionResetError("Worker socket closed prematurely during chunk payload")
                    pos += r

                # Lock-free parallel NTFS write with independent worker file pointer!
                worker_file.seek(chunk_off)
                worker_file.write(p_view)

                sock.sendall(b"COK!")

                with self.transfers_lock:
                    transfer["bytes_received"] += chunk_len
                    transfer["received_chunks"] += 1
                    done = (transfer["received_chunks"] >= transfer["total_chunks"])
                    cur_bytes = transfer["bytes_received"]
                    tot_bytes = transfer["filesize"]
                    fname = transfer["filename"]
                    elapsed = max(0.001, time.time() - transfer["start_time"])
                    speed = cur_bytes / elapsed

                if hasattr(self.app_instance, "on_pc_receive_progress"):
                    self.app_instance.after(0, lambda fn=fname, cb=cur_bytes, tb=tot_bytes, spd=speed:
                        self.app_instance.on_pc_receive_progress(fn, cb, tb, spd)
                    )

                if done:
                    with transfer["lock"]:
                        for wh in transfer["worker_handles"]:
                            try:
                                wh.flush()
                                wh.close()
                            except Exception:
                                pass
                        transfer["worker_handles"].clear()

                    part_path = transfer["part_path"]
                    dest_path = transfer["dest_path"]
                    try:
                        if os.path.exists(dest_path):
                            os.remove(dest_path)
                        os.replace(part_path, dest_path)
                    except Exception as e:
                        print(f"Error finalizing part file: {e}")

                    transfer["done_event"].set()

                    if hasattr(self.app_instance, "on_pc_receive_complete"):
                        self.app_instance.after(0, lambda fn=fname, tb=tot_bytes, dur=elapsed, spd=speed, dp=dest_path:
                            self.app_instance.on_pc_receive_complete(fn, tb, dur, spd, dp)
                        )
                    with self.transfers_lock:
                        self.active_transfers.pop(transfer_id, None)
                    break
        except Exception:
            try:
                sock.close()
            except Exception:
                pass
        finally:
            if worker_file:
                try:
                    worker_file.close()
                except Exception:
                    pass
            try:
                sock.close()
            except Exception:
                pass

# --- High-Speed Transfer Engine (Multi-Stream Zero-Copy) ---
class HighSpeedTransferEngine:
    def __init__(self, target_host, file_paths, progress_cb, completion_cb, pause_event, cancel_event):
        self.target_host = target_host
        self.file_paths = file_paths
        self.progress_cb = progress_cb
        self.completion_cb = completion_cb
        self.pause_event = pause_event
        self.cancel_event = cancel_event

    def execute(self):
        total_files = len(self.file_paths)
        total_bytes = sum(os.path.getsize(f) for f in self.file_paths if os.path.exists(f))
        sent_total_bytes = 0
        overall_start_time = time.time()
        overall_peak_speed = [0.0]
        errors = []

        for f_idx, file_path in enumerate(self.file_paths):
            if self.cancel_event.is_set():
                break

            filename = os.path.basename(file_path)
            filesize = os.path.getsize(file_path)
            transfer_id = int(time.time() * 1000)

            # Determine chunks & adaptive streams
            if filesize >= 512 * 1024 * 1024:
                num_streams = 8
                stripe_size = 32 * 1024 * 1024
            elif filesize >= 64 * 1024 * 1024:
                num_streams = 6
                stripe_size = 16 * 1024 * 1024
            else:
                num_streams = 4
                stripe_size = 8 * 1024 * 1024
            total_chunks = (filesize + stripe_size - 1) // stripe_size if filesize > 0 else 1

            # 1. Connect Control Socket
            ctrl_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            ctrl_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                ctrl_sock.connect((self.target_host, NIO_PORT))
                # Send MANIFEST
                manifest = {
                    "action": "MANIFEST",
                    "transfer_id": transfer_id,
                    "filename": filename,
                    "filesize": filesize,
                    "stripe_size": stripe_size,
                    "total_chunks": total_chunks,
                    "parallel_streams": num_streams
                }
                manifest_bytes = json.dumps(manifest).encode("utf-8")
                ctrl_hdr = b"ABM_CTRL" + struct.pack("!I", len(manifest_bytes)) + manifest_bytes
                ctrl_sock.sendall(ctrl_hdr)

                resp = ctrl_sock.recv(1024)
                if b"MANIFEST_OK" not in resp:
                    if b"ERR_DISK_SPACE" in resp:
                        errors.append(f"{filename}: ⚠️ Not enough free disk space on receiver")
                    else:
                        errors.append(f"{filename}: Receiver rejected manifest ({resp.decode('utf-8', errors='replace')})")
                    ctrl_sock.close()
                    continue
            except Exception as e:
                errors.append(f"{filename}: Control connection failed: {e}")
                continue

            # 2. Worker Chunks Partitioning
            chunks = []
            for i in range(total_chunks):
                offset = i * stripe_size
                length = min(stripe_size, filesize - offset)
                chunks.append((i, offset, length))

            # Multi-socket worker execution with dedicated smooth progress monitor
            worker_error = [None]
            file_bytes_sent = [0]
            transfer_lock = threading.Lock()
            stop_monitor = threading.Event()

            def progress_monitor():
                samples = deque()  # (timestamp, total_bytes)
                t0 = time.time()
                samples.append((t0, sent_total_bytes))
                last_ema_speed = [0.0]
                paused_accum = [0.0]
                pause_start = [None]

                while not stop_monitor.is_set():
                    time.sleep(0.15)
                    now = time.time()

                    if not self.pause_event.is_set():
                        if pause_start[0] is None:
                            pause_start[0] = now
                        continue
                    else:
                        if pause_start[0] is not None:
                            paused_accum[0] += now - pause_start[0]
                            pause_start[0] = None

                    with transfer_lock:
                        cur_tot = sent_total_bytes + file_bytes_sent[0]

                    samples.append((now, cur_tot))

                    # Retain samples over the last 1.5 seconds
                    while len(samples) > 2 and (now - samples[0][0]) > 1.5:
                        samples.popleft()

                    dt = now - samples[0][0]
                    delta = cur_tot - samples[0][1]

                    if dt >= 0.2 and delta > 0:
                        window_spd = delta / dt
                        if last_ema_speed[0] > 0:
                            cur_spd = 0.30 * window_spd + 0.70 * last_ema_speed[0]
                        else:
                            cur_spd = window_spd
                        last_ema_speed[0] = cur_spd
                    elif last_ema_speed[0] > 0:
                        cur_spd = last_ema_speed[0]
                    else:
                        cur_spd = 0.0

                    if cur_spd > overall_peak_speed[0]:
                        overall_peak_speed[0] = cur_spd

                    active_elapsed = max(0.001, now - t0 - paused_accum[0])
                    avg_spd = (cur_tot - sent_total_bytes) / active_elapsed if cur_tot > sent_total_bytes else cur_spd

                    rem_bytes = max(0, total_bytes - cur_tot)
                    eta_sec = int(rem_bytes / cur_spd) if cur_spd > 0 else 0

                    pct = int((cur_tot * 100) / total_bytes) if total_bytes > 0 else 0
                    self.progress_cb(f_idx + 1, total_files, filename, pct, cur_spd, avg_spd, eta_sec)

            monitor_t = threading.Thread(target=progress_monitor, daemon=True)
            monitor_t.start()

            def worker_thread(worker_id, assigned_chunks):
                if not assigned_chunks:
                    return
                try:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    try:
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SOCKET_SNDBUF_SIZE)
                    except Exception:
                        pass
                    sock.connect((self.target_host, NIO_PORT))

                    # Send magic b"ABM2"
                    sock.sendall(b"ABM2")

                    num_stripes = len(assigned_chunks)
                    acks_received = [0]
                    ack_error = [None]
                    ack_stop = threading.Event()

                    # Concurrent ACK reader collects "COK!" without stalling the send pipeline
                    def ack_reader():
                        try:
                            for _ in range(num_stripes):
                                if ack_stop.is_set() or self.cancel_event.is_set():
                                    return
                                ack = b""
                                while len(ack) < 4:
                                    if ack_stop.is_set() or self.cancel_event.is_set():
                                        return
                                    r = sock.recv(4 - len(ack))
                                    if not r:
                                        if not ack_stop.is_set() and not self.cancel_event.is_set():
                                            ack_error[0] = f"Worker {worker_id}: Socket closed prematurely"
                                        return
                                    ack += r
                                if ack != b"COK!":
                                    ack_error[0] = f"Worker {worker_id} stripe ack failed: {ack}"
                                    return
                                acks_received[0] += 1
                        except Exception as ex:
                            if not ack_stop.is_set() and not self.cancel_event.is_set():
                                ack_error[0] = str(ex)

                    ack_t = threading.Thread(target=ack_reader, daemon=True)
                    ack_t.start()

                    # Pipelined stream with sliding-window backpressure (at most 1 unacknowledged stripe in flight per worker)
                    # Prevents 16MB OS socket buffer bloat from causing premature ACK timeout on slower Wi-Fi links
                    with open(file_path, "rb") as f_obj:
                        buf = bytearray(CHUNK_SLICE_BYTES)
                        view = memoryview(buf)
                        for stripe_seq, (chunk_idx, chunk_off, chunk_len) in enumerate(assigned_chunks):
                            if self.cancel_event.is_set() or worker_error[0] or ack_error[0]:
                                break

                            # Sliding window backpressure: wait until previous stripe (if more than 1 ahead) is ACKed
                            wait_start = time.time()
                            while (stripe_seq - acks_received[0]) >= 1 and not self.cancel_event.is_set() and not worker_error[0] and not ack_error[0]:
                                if not self.pause_event.is_set():
                                    wait_start = time.time()
                                elif (time.time() - wait_start) > 120.0:
                                    ack_error[0] = f"Worker {worker_id}: stripe ACK timed out"
                                    break
                                time.sleep(0.005)

                            if self.cancel_event.is_set() or worker_error[0] or ack_error[0]:
                                break

                            # 32-byte header: transfer_id(Q), chunk_index(I), total_chunks(I), chunk_offset(Q), chunk_length(Q)
                            hdr = struct.pack("!QIIQQ", transfer_id, chunk_idx, total_chunks, chunk_off, chunk_len)
                            sock.sendall(hdr)

                            f_obj.seek(chunk_off)
                            rem_bytes = chunk_len

                            while rem_bytes > 0 and not self.cancel_event.is_set() and not worker_error[0] and not ack_error[0]:
                                self.pause_event.wait()
                                to_read = min(CHUNK_SLICE_BYTES, rem_bytes)
                                bytes_read = f_obj.readinto(view[:to_read])
                                if not bytes_read:
                                    break
                                sock.sendall(view[:bytes_read])
                                rem_bytes -= bytes_read

                                with transfer_lock:
                                    file_bytes_sent[0] += bytes_read

                    # Wait for all stripe ACKs to be confirmed on disk (up to 120s for final stripe drain)
                    if self.cancel_event.is_set():
                        ack_stop.set()
                    ack_t.join(timeout=0.1 if self.cancel_event.is_set() else 120.0)
                    ack_stop.set()
                    try:
                        sock.close()
                    except Exception:
                        pass

                    if ack_error[0]:
                        raise Exception(ack_error[0])
                    if acks_received[0] < num_stripes and not self.cancel_event.is_set():
                        raise Exception(f"Worker {worker_id}: only received {acks_received[0]}/{num_stripes} stripe ACKs")

                except Exception as ex:
                    worker_error[0] = str(ex)

            # Distribute chunks round-robin to adaptive workers
            worker_assignments = [[] for _ in range(num_streams)]
            for idx, c in enumerate(chunks):
                worker_assignments[idx % num_streams].append(c)

            with ThreadPoolExecutor(max_workers=num_streams) as executor:
                futures = [executor.submit(worker_thread, wid, worker_assignments[wid]) for wid in range(num_streams)]
                for fut in futures:
                    fut.result()

            stop_monitor.set()
            monitor_t.join(timeout=0.5)

            sent_total_bytes += file_bytes_sent[0]

            if worker_error[0]:
                errors.append(f"{filename}: {worker_error[0]}")
                try:
                    cancel_payload = json.dumps({"action": "CANCEL", "transfer_id": transfer_id}).encode("utf-8")
                    ctrl_cancel = struct.pack("!I", len(cancel_payload)) + cancel_payload
                    ctrl_sock.sendall(ctrl_cancel)
                except Exception:
                    pass
                ctrl_sock.close()
                continue

            # 3. Finalize on Control Socket
            try:
                if not self.cancel_event.is_set():
                    ctrl_sock.settimeout(30.0)
                    fin_payload = json.dumps({"action": "FINALIZE", "transfer_id": transfer_id}).encode("utf-8")
                    ctrl_fin = struct.pack("!I", len(fin_payload)) + fin_payload
                    ctrl_sock.sendall(ctrl_fin)
                    fin_resp = ctrl_sock.recv(1024)
                    if b"FINALIZE_OK" not in fin_resp:
                        errors.append(f"{filename}: Finalize failed: {fin_resp.decode('utf-8', errors='replace')}")
                else:
                    cancel_payload = json.dumps({"action": "CANCEL", "transfer_id": transfer_id}).encode("utf-8")
                    ctrl_cancel = struct.pack("!I", len(cancel_payload)) + cancel_payload
                    ctrl_sock.sendall(ctrl_cancel)
            except Exception as fin_ex:
                if not self.cancel_event.is_set():
                    errors.append(f"{filename}: Finalize connection error: {fin_ex}")
            finally:
                try:
                    ctrl_sock.close()
                except Exception:
                    pass

        overall_duration = max(0.01, time.time() - overall_start_time)
        overall_avg_speed = sent_total_bytes / overall_duration if overall_duration > 0 else 0.0
        self.completion_cb(total_files, len(errors), errors, sent_total_bytes, overall_duration, overall_avg_speed, overall_peak_speed[0])

class ScrollableFrame(tk.Frame):
    _active_instances = []
    _global_bound = False

    def __init__(self, parent, bg="#0f172a"):
        super().__init__(parent, bg=bg)
        ScrollableFrame._active_instances.append(self)

        # yscrollincrement=1 ensures 1 unit = exactly 1 pixel for smooth touchpad & mouse scrolling
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, yscrollincrement=1)
        self.scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.scrollable_window = tk.Frame(self.canvas, bg=bg)

        self.scrollable_window.bind(
            "<Configure>",
            lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        )
        self.canvas_window = self.canvas.create_window((0, 0), window=self.scrollable_window, anchor="nw")
        self.canvas.configure(yscrollcommand=self.scrollbar.set)

        self.canvas.pack(side="left", fill="both", expand=True)
        self.scrollbar.pack(side="right", fill="y")
        self.canvas.bind('<Configure>', lambda e: self.canvas.itemconfig(self.canvas_window, width=e.width))

        # Comprehensive global bindings for Windows Precision Touchpad (Tk 9.0 TIP 684),
        # physical mouse wheel, and Linux scroll events
        if not ScrollableFrame._global_bound:
            scroll_events = [
                "<MouseWheel>",
                "<TouchpadScroll>",
                "<Shift-MouseWheel>",
                "<Shift-TouchpadScroll>",
                "<Button-4>",
                "<Button-5>"
            ]
            for ev in scroll_events:
                try:
                    self.bind_all(ev, ScrollableFrame._on_global_scroll)
                except Exception:
                    pass
            ScrollableFrame._global_bound = True

    @classmethod
    def _on_global_scroll(cls, event):
        cls._active_instances = [inst for inst in cls._active_instances if inst.winfo_exists()]
        if not cls._active_instances:
            return

        # Allow internal scrollable widgets (like file listbox) to handle their own scroll
        try:
            w = event.widget
            if isinstance(w, tk.Listbox) and w.yview() != (0.0, 1.0):
                return
        except Exception:
            pass

        target = None
        # 1. Prefer instance containing the hovered widget
        try:
            w_str = str(event.widget)
            for inst in cls._active_instances:
                if w_str.startswith(str(inst)) and inst.winfo_ismapped():
                    target = inst
                    break
        except Exception:
            pass

        # 2. Fallback to currently visible (mapped) tab instance
        if not target:
            for inst in cls._active_instances:
                if inst.winfo_ismapped():
                    target = inst
                    break

        if not target:
            return

        cls.handle_scroll_event(target, event)

    @staticmethod
    def handle_scroll_event(target, event):
        if not target.winfo_exists() or not target.canvas.winfo_exists():
            return

        ev_type = str(getattr(event, "type", ""))
        delta = getattr(event, "delta", 0)
        num = getattr(event, "num", None)

        # 1. Tk 9.0 TIP 684 TouchpadScroll or packed 32-bit delta:
        # Repurposes 32-bit keycode: dx in high 16 bits, dy in low 16 bits
        if ev_type in ("39", "TouchpadScroll") or abs(delta) > 32767:
            u32 = int(delta) & 0xFFFFFFFF
            raw_dy = u32 & 0xFFFF
            dy = raw_dy if raw_dy < 0x8000 else raw_dy - 0x10000
            pixels = int(-dy)
        # 2. Standard MouseWheel (discrete clicks = multiples of 120, or continuous trackpad micro-deltas)
        elif delta:
            if abs(delta) >= 120:
                pixels = int(-1 * (delta / 120) * 35)
            else:
                pixels = int(-1 * delta)
                if pixels == 0:
                    pixels = -2 if delta > 0 else 2
        # 3. Linux Button-4 (up) / Button-5 (down)
        elif num == 4:
            pixels = -35
        elif num == 5:
            pixels = 35
        else:
            return

        if pixels == 0:
            return

        try:
            target.canvas.yview_scroll(pixels, "units")
        except Exception:
            pass


# --- GUI Application ---
class AirBeamSenderApp(BaseTkApp):
    def __init__(self):
        super().__init__()
        self.root = self
        self.title(f"AirBeam v6.0 [{ARCH_TAG}] — PC, Android & iPhone Ultra-Speed Wireless Transfer")
        self.geometry("860x780")
        self.minsize(780, 660)
        self.configure(bg="#0f172a")

        self._is_alive = True
        self.session_node_id = SESSION_NODE_ID
        self.selected_files = []
        self._temp_folder_zips: Set[str] = set()
        self.is_sending = False
        self.pause_event = threading.Event()
        self.pause_event.set()
        self.cancel_event = threading.Event()

        self.hotspot_info = None
        self.connection_mode = tk.StringVar(value="TABLET_HOTSPOT")
        self.tablet_router_ip = "10.150.131.50"
        self.hotspot_state = "IDLE"
        self.current_handover_band = "5GHz"
        self.handover_sent_time = 0.0
        self.hotspot_lock = threading.Lock()
        self.is_negotiating = False
        self.last_valid_speed = 0.0
        self.previous_wifi_ssid = None
        self.connected_to_airbeam = False

        # PC-to-PC Variables & Multi-Stream Receiver Server
        self.pc_connection_mode = tk.StringVar(value="HOME_WIFI")
        self.pc_hotspot_active = False
        self.pc_selected_files = []
        self.target_pc_ip = tk.StringVar(value="")
        self.discovered_pcs = {}
        self.is_pc_sending = False
        self.pc_pause_event = threading.Event()
        self.pc_pause_event.set()
        self.pc_cancel_event = threading.Event()
        self.pc_last_valid_speed = 0.0

        # Start PC Receiver server on Port 7777
        self.pc_receiver = PCReceiverServer(self, port=NIO_PORT)
        self.pc_receiver.start()

        # Android & iPhone Portal & Hotspot variables
        self.android_received_dir = ANDROID_RECEIVED_DIR
        os.makedirs(self.android_received_dir, exist_ok=True)
        self.iphone_portal_port = IPHONE_PORTAL_PORT
        self.iphone_received_dir = IPHONE_RECEIVED_DIR
        os.makedirs(self.iphone_received_dir, exist_ok=True)
        self.iphone_hotspot_ssid = "iPhone"
        self.iphone_hotspot_password = ""
        self.connected_to_iphone_hotspot = False
        self.win_hotspot_for_iphone_active = False
        self.active_mobile_mode = "HOME_WIFI"
        self.active_win_hotspot_wifi_str = "WIFI:T:WPA;S:airbeam;P:airbeam123;;"
        self.active_win_hotspot_portal_url = f"http://{AIRBEAM_LOCAL_HOST}:{self.iphone_portal_port}"
        self.active_pc_hotspot_wifi_str = "WIFI:T:WPA;S:airbeam;P:airbeam123;;"
        self.active_pc_hotspot_portal_url = f"http://{AIRBEAM_LOCAL_HOST}:{self.iphone_portal_port}"
        self.load_iphone_hotspot_config()

        # iOS stream byte tracker for precision speedometer
        self.ios_ema_speed = 0.0
        self.last_ios_sample_time = time.time()
        self.ios_bytes_in_window = 0

        # Start iPhone iOS Web Portal server on dual ports (8080 & 8090)
        self.iphone_portal = IPhonePortalServer(self, ports=IPHONE_PORTAL_PORTS)
        self.iphone_portal.start()

        # Start mDNS responder for airbeam.local broadcast (iOS Shortcut / AirDrop receiver)
        self.mdns_responder = AirBeamMDNSResponder(self, hostname="airbeam.local")
        self.mdns_responder.start()

        # Start Single-Instance IPC listener on 127.0.0.1:7779
        self.ipc_server = SingleInstanceIPCServer(self, port=AIRBEAM_IPC_PORT)
        self.ipc_server.start()

        # Capture current Wi-Fi profile on startup and persist if home Wi-Fi
        init_profile = get_current_wifi_profile()
        if init_profile and init_profile.strip().lower() != "airbeam":
            self.previous_wifi_ssid = init_profile.strip()
            global PREVIOUS_WIFI_SSID
            PREVIOUS_WIFI_SSID = self.previous_wifi_ssid
            save_last_home_wifi(self.previous_wifi_ssid)

        # Set Windows AppUserModelID so taskbar displays our icon
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('airbeam.wirelessfiletransfer.sender.6.0')
        except Exception:
            pass

        # Set window and taskbar icon
        assets_candidates = [
            os.path.join(BUNDLE_DIR, "assets"),
            os.path.join(os.path.dirname(__file__), "assets"),
            os.path.join(APP_ROOT, "assets"),
            os.path.join(APP_ROOT, "desktop-sender", "assets")
        ]
        assets_dir = next((d for d in assets_candidates if os.path.exists(d)), os.path.join(APP_ROOT, "assets"))
        ico_file = os.path.join(assets_dir, "airbeam.ico")
        png_file = os.path.join(assets_dir, "airbeam.png")
        if os.path.exists(ico_file):
            try:
                self.iconbitmap(ico_file)
            except Exception:
                pass
        if os.path.exists(png_file):
            try:
                self.app_icon = tk.PhotoImage(file=png_file)
                self.iconphoto(False, self.app_icon)
            except Exception:
                pass

        # Pre-install Windows profile for airbeam inside app folder
        ensure_windows_airbeam_profile()

        self.apk_path = self.locate_apk()
        self.local_ip = get_local_ip()

        # Load user configuration preferences
        cfg = self.load_airbeam_config()
        self.auto_open_incoming_var = tk.BooleanVar(value=bool(cfg.get("auto_open_incoming_files", True)))

        if self.apk_path and os.path.exists(self.apk_path):
            self.apk_server = ApkServer(self.apk_path)
            self.apk_server.start()

        self.setup_styles()
        self.setup_ui()
        self.refresh_file_list()
        self.update_pc_file_listbox()

        # Window-wide Drag-and-Drop Handler (native OLE IDropTarget via TkinterDnD and Win32 fallback)
        if TKDND_AVAILABLE:
            self._last_tkdnd_drop_time = 0.0
            self.register_drop_target(self)
            if hasattr(self, "notebook"):
                self.notebook.bind("<<NotebookTabChanged>>", lambda e: self.after(50, lambda: self.register_drop_target(self)))
        if NATIVE_DND_SUPPORTED:
            self.drop_target = NativeWindowsDropTarget(self, self.on_global_files_dropped)
            self.after(200, self.drop_target.hook_all)
            if hasattr(self, "notebook"):
                self.notebook.bind("<<NotebookTabChanged>>", lambda e: self.after(50, self.drop_target.hook_all), add="+")

        # Global Ctrl+V binding across the entire application
        self.bind_all("<Control-v>", self.on_global_paste)
        self.bind_all("<Control-V>", self.on_global_paste)

        # Process command-line files/arguments on launch
        self.after(350, self.process_cli_arguments)

        # Handle window close to disconnect from airbeam and restore previous Wi-Fi
        self.protocol("WM_DELETE_WINDOW", self.on_window_close)

        # Start Coordinator and Wi-Fi link telemetry poller in background
        self.after(500, self.start_discovery_coordinator)
        self.after(800, self.update_wifi_telemetry_loop)

    def get_universal_portal_url(self) -> str:
        return f"http://{AIRBEAM_LOCAL_HOST}:{self.iphone_portal_port}"

    def bring_to_front(self):
        """Restores window from minimized state and brings it to the top foreground."""
        try:
            self.deiconify()
            self.lift()
            self.focus_force()
            self.attributes('-topmost', True)
            self.after_idle(lambda: self.attributes('-topmost', False))
            if os.name == "nt":
                hwnd = self.winfo_id()
                user32 = getattr(ctypes.windll, "user32", None)
                if user32:
                    parent_hwnd = (
                        (getattr(user32, "GetAncestor", None) and user32.GetAncestor(hwnd, 2))
                        or user32.GetParent(hwnd)
                        or hwnd
                    )
                    user32.ShowWindow(parent_hwnd, 9)  # 9 = SW_RESTORE
                    user32.SetForegroundWindow(parent_hwnd)
        except Exception as e:
            print(f"Error bringing window to front: {e}")

    def on_ipc_received(self, files: List[str]):
        """Handler called on main GUI thread when a secondary instance forwards files or focus."""
        self.bring_to_front()
        if files:
            valid_paths = [os.path.normpath(os.path.abspath(f)) for f in files if os.path.exists(f)]
            if valid_paths:
                self.on_global_files_dropped(valid_paths)

    def load_airbeam_config(self) -> dict:
        if os.path.exists(AIRBEAM_CONFIG_FILE):
            try:
                with open(AIRBEAM_CONFIG_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {}

    def save_airbeam_config(self, cfg: dict):
        try:
            curr = self.load_airbeam_config()
            curr.update(cfg)
            with open(AIRBEAM_CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(curr, f, indent=2)
        except Exception:
            pass

    def on_toggle_auto_open_incoming(self):
        val = self.auto_open_incoming_var.get()
        self.save_airbeam_config({"auto_open_incoming_files": val})

    def notify_incoming_file_arrived(self, dest_path: str):
        if self.auto_open_incoming_var.get():
            try:
                if winsound:
                    winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception:
                pass
            try:
                if os.path.exists(dest_path):
                    norm = os.path.normpath(dest_path)
                    subprocess.Popen(f'explorer.exe /select,"{norm}"')
                else:
                    folder = os.path.dirname(dest_path)
                    if os.path.exists(folder):
                        os.startfile(folder)
            except Exception:
                try:
                    folder = os.path.dirname(dest_path)
                    if os.path.exists(folder):
                        os.startfile(folder)
                except Exception:
                    pass

    def on_ios_receive_complete(self, dest_path: str):
        self.update_ios_files_summary()
        self.notify_incoming_file_arrived(dest_path)

    def on_android_receive_complete(self, dest_path: str):
        self.update_android_received_summary()
        self.notify_incoming_file_arrived(dest_path)

    def preview_selected_file(self, event=None, listbox=None, file_list=None):
        if listbox is None:
            listbox = getattr(self, "listbox_files", None)
        if file_list is None:
            file_list = getattr(self, "selected_files", [])
        if not listbox:
            return
        # If user double clicks on empty-state placeholder, open the file picker!
        if not file_list:
            if listbox == getattr(self, "listbox_pc_files", None):
                self.add_pc_files()
            else:
                self.add_files()
            return
        sel = listbox.curselection()
        if not sel:
            return
        idx = sel[0]
        if 0 <= idx < len(file_list):
            fpath = file_list[idx]
            if os.path.exists(fpath):
                try:
                    os.startfile(fpath)
                except Exception as e:
                    print(f"Error opening file preview for {fpath}: {e}")

    def _get_active_queue_target(self) -> str:
        try:
            if hasattr(self, "notebook"):
                idx = self.notebook.index(self.notebook.select())
                return "pc" if idx == 1 else "mobile"
        except Exception:
            pass
        return "mobile"

    def show_qr_zoom_modal(self, url: str, title: str = "Scan QR Code"):
        if not url:
            return
        modal = tk.Toplevel(self)
        modal.title(title)
        modal.configure(bg="#0f172a")
        modal.attributes("-topmost", True)
        modal.resizable(False, False)
        modal.transient(self)

        qr_img = self.generate_qr_image(url, box_size=9, border=2)

        container = tk.Frame(modal, bg="#0f172a", padx=24, pady=20)
        container.pack(fill="both", expand=True)

        tk.Label(container, text=title, bg="#0f172a", fg="#38bdf8", font=("Segoe UI", 12, "bold")).pack(pady=(0, 10))

        lbl_qr = tk.Label(container, bg="#ffffff", bd=4, relief="solid")
        lbl_qr.pack(pady=6)
        if qr_img:
            lbl_qr.config(image=qr_img)
            lbl_qr.image = qr_img

        url_box = tk.Frame(container, bg="#1e293b", padx=10, pady=6, highlightthickness=1, highlightbackground="#334155")
        url_box.pack(fill="x", pady=(10, 14))
        lbl_url = tk.Label(url_box, text=url, bg="#1e293b", fg="#10b981", font=("Segoe UI", 9, "bold"), wraplength=380)
        lbl_url.pack()

        btn_close = tk.Button(
            container, text="✕ Close (Esc)", bg="#334155", fg="#f8fafc",
            font=("Segoe UI", 9, "bold"), relief="flat", bd=0, padx=16, pady=6, cursor="hand2",
            command=modal.destroy
        )
        btn_close.pack()
        bind_button_hover(btn_close, normal_bg="#334155", hover_bg="#475569", normal_fg="#f8fafc", hover_fg="#ffffff")

        modal.update_idletasks()
        w = modal.winfo_reqwidth()
        h = modal.winfo_reqheight()
        x = max(0, self.winfo_x() + (self.winfo_width() - w) // 2)
        y = max(0, self.winfo_y() + (self.winfo_height() - h) // 2)
        modal.geometry(f"+{x}+{y}")

        modal.bind("<Escape>", lambda e: modal.destroy())
        modal.focus_set()

    def select_all_listbox(self, listbox):
        if listbox and listbox.winfo_exists():
            if listbox == getattr(self, "listbox_pc_files", None):
                if not getattr(self, "pc_selected_files", []):
                    return "break"
            elif not getattr(self, "selected_files", []):
                return "break"
            listbox.select_set(0, tk.END)
        return "break"

    def open_android_received_folder(self):
        os.makedirs(self.android_received_dir, exist_ok=True)
        try:
            os.startfile(self.android_received_dir)
        except Exception:
            subprocess.Popen(["explorer.exe", self.android_received_dir])

    def clear_android_received_folder(self):
        os.makedirs(self.android_received_dir, exist_ok=True)
        try:
            items = os.listdir(self.android_received_dir)
        except Exception:
            items = []

        if not items:
            messagebox.showinfo("Folder Empty", "The 'Received_From_Android' folder is already empty! No files to clear.")
            return

        total_bytes = 0
        file_paths = []
        for name in items:
            fp = os.path.join(self.android_received_dir, name)
            if os.path.isfile(fp):
                total_bytes += os.path.getsize(fp)
                file_paths.append(fp)
            elif os.path.isdir(fp):
                file_paths.append(fp)

        ans = messagebox.askyesno(
            "Clear Uploaded Files",
            f"Are you sure you want to permanently delete all {len(file_paths)} file(s) ({format_bytes(total_bytes)}) in 'Received_From_Android'?"
        )
        if not ans:
            return

        deleted = 0
        for fp in file_paths:
            try:
                if os.path.isfile(fp):
                    os.remove(fp)
                    deleted += 1
                elif os.path.isdir(fp):
                    shutil.rmtree(fp, ignore_errors=True)
                    deleted += 1
            except Exception:
                pass

        self.update_android_received_summary()
        messagebox.showinfo("Files Deleted", f"Successfully cleared {deleted} file(s) from 'Received_From_Android'.")

    def clear_all_received_folders(self):
        cleared_total = 0
        for dir_path in (self.iphone_received_dir, self.android_received_dir):
            if os.path.exists(dir_path):
                for name in os.listdir(dir_path):
                    fp = os.path.join(dir_path, name)
                    try:
                        if os.path.isfile(fp):
                            os.remove(fp)
                            cleared_total += 1
                        elif os.path.isdir(fp):
                            shutil.rmtree(fp, ignore_errors=True)
                            cleared_total += 1
                    except Exception:
                        pass
        self.update_ios_files_summary()
        self.update_android_received_summary()
        messagebox.showinfo("Uploads Cleared", f"Cleared {cleared_total} uploaded file(s) across mobile folders.")

    def update_android_received_summary(self):
        if not hasattr(self, "lbl_android_received_summary") or not self.lbl_android_received_summary.winfo_exists():
            return
        recv_count = 0
        recv_bytes = 0
        try:
            if os.path.exists(self.android_received_dir):
                for name in os.listdir(self.android_received_dir):
                    fp = os.path.join(self.android_received_dir, name)
                    if os.path.isfile(fp):
                        recv_count += 1
                        recv_bytes += os.path.getsize(fp)
        except Exception:
            pass

        text = f"📥 Received from Android: {recv_count} file(s) ({format_bytes(recv_bytes)})"
        self.lbl_android_received_summary.config(text=text)

    def copy_android_portal_url(self):
        ip = get_local_ip()
        if not ip or ip.startswith("127.") or ip.startswith("169.254.") or ip.startswith("192.168.100."):
            if getattr(self, "offline_hotspot_active", False) or getattr(self, "win_hotspot_for_iphone_active", False):
                ip = "192.168.137.1"
        url = f"http://{ip}:{self.iphone_portal_port}/index.html?source=android"
        self.clipboard_clear()
        self.clipboard_append(url)
        messagebox.showinfo("Copied", f"Copied Android Web Portal link to clipboard:\n{url}")

    def update_android_rx_view(self):
        if not hasattr(self, "qr_android_rx_label") or not self.qr_android_rx_label.winfo_exists():
            return
        ip = get_local_ip()
        if not ip or ip.startswith("127.") or ip.startswith("169.254.") or ip.startswith("192.168.100."):
            if getattr(self, "offline_hotspot_active", False) or getattr(self, "win_hotspot_for_iphone_active", False):
                ip = "192.168.137.1"
        self.local_ip = ip
        portal_url = f"http://{ip}:{self.iphone_portal_port}/index.html?source=android"
        qr_img = self.generate_qr_image(portal_url, box_size=3, border=2)
        if qr_img:
            self.qr_android_rx_label.config(image=qr_img)
            self.qr_android_rx_label.image = qr_img
        if hasattr(self, "lbl_android_portal_url") and self.lbl_android_portal_url.winfo_exists():
            self.lbl_android_portal_url.config(text=f"🌐 Portal Link: {portal_url}")
        self.update_android_received_summary()

    def on_global_paste(self, event=None):
        focused = self.focus_get()
        if isinstance(focused, (tk.Entry, ttk.Entry, tk.Text)):
            return None

        # 1. Check for files copied to clipboard (CF_HDROP)
        clip_files = get_windows_clipboard_files()
        if clip_files:
            self.on_global_files_dropped(clip_files)
            return "break"

        # 2. Check for copied text / link
        text = self.get_clipboard_safe()
        if text and text.strip():
            if self._get_active_queue_target() == "pc":
                messagebox.showinfo("Clipboard Text", f"Windows Clipboard text:\n\n{text[:160]}...\n\n(To beam this text to mobile devices, switch to the Web Portal tab).")
            else:
                self.beam_clipboard_to_ios()
            return "break"

        return None

    def process_cli_arguments(self):
        if len(sys.argv) > 1:
            raw_args = sys.argv[1:]
            cli_paths = []
            for arg in raw_args:
                p = os.path.normpath(os.path.abspath(arg))
                if os.path.exists(p):
                    cli_paths.append(p)
            if cli_paths:
                self.on_global_files_dropped(cli_paths)

    def update_context_menu_button_state(self):
        if not hasattr(self, "btn_context_menu"):
            return
        if is_explorer_context_menu_registered():
            self.btn_context_menu.config(
                text="✓ In Windows Right-Click Menu (Click to Remove)",
                bg="#065f46",
                fg="#34d399"
            )
            self.btn_context_menu._cur_bg = "#065f46"
            self.btn_context_menu._cur_fg = "#34d399"
        else:
            self.btn_context_menu.config(
                text="⚡ Add to Windows Right-Click Menu",
                bg="#1e293b",
                fg="#f8fafc"
            )
            self.btn_context_menu._cur_bg = "#1e293b"
            self.btn_context_menu._cur_fg = "#f8fafc"

    def toggle_explorer_context_menu(self):
        if is_explorer_context_menu_registered():
            if unregister_explorer_context_menu():
                messagebox.showinfo("Right-Click Menu", "'Send with AirBeam' removed from Windows Explorer context menu.")
            else:
                messagebox.showerror("Error", "Failed to remove context menu entry.")
        else:
            if register_explorer_context_menu():
                messagebox.showinfo("Right-Click Menu", "'Send with AirBeam' added to Windows Explorer right-click menu for all files and folders!\n\nYou can now right-click any file in Windows Explorer and choose 'Send with AirBeam'.")
            else:
                messagebox.showerror("Error", "Failed to register context menu entry.")
        self.update_context_menu_button_state()

    def cleanup_temp_zip(self, path: str):
        """
        Safely removes a temporary folder .zip created by package_folder_to_zip.
        Strict Guardrail:
        Only deletes if path is registered in self._temp_folder_zips AND resides within TEMP_STAGED_ZIPS_DIR.
        Ensures the file is not currently in selected_files or pc_selected_files before deleting.
        """
        if not path or not isinstance(path, str):
            return
        try:
            norm_p = os.path.normcase(os.path.abspath(path))
            norm_temp_dir = os.path.normcase(os.path.abspath(TEMP_STAGED_ZIPS_DIR))

            # Check if in tracked temp folder zips
            tracked = getattr(self, "_temp_folder_zips", set())
            is_tracked = (path in tracked) or any(os.path.normcase(os.path.abspath(x)) == norm_p for x in tracked)
            if not is_tracked:
                return

            # Verify it resides within TEMP_STAGED_ZIPS_DIR
            common = os.path.commonpath([norm_p, norm_temp_dir])
            if common != norm_temp_dir:
                return

            # Check that it's no longer present in any active queue
            in_selected = any(os.path.normcase(os.path.abspath(f)) == norm_p for f in getattr(self, "selected_files", []))
            in_pc_selected = any(os.path.normcase(os.path.abspath(f)) == norm_p for f in getattr(self, "pc_selected_files", []))
            if in_selected or in_pc_selected:
                return

            # Discard from tracking set
            if hasattr(self, "_temp_folder_zips"):
                self._temp_folder_zips.discard(path)
                to_discard = [x for x in self._temp_folder_zips if os.path.normcase(os.path.abspath(x)) == norm_p]
                for x in to_discard:
                    self._temp_folder_zips.discard(x)

            if os.path.exists(path):
                os.remove(path)
        except Exception as e:
            print(f"cleanup_temp_zip exception for {path}: {e}")

    def remove_selected_file(self):
        if not getattr(self, "selected_files", []):
            return
        if getattr(self, "is_sending", False):
            return
        target_lb = getattr(self, "listbox_files", None)
        sel = list(target_lb.curselection()) if target_lb else []

        removed_paths = []
        if not sel:
            if self.selected_files:
                removed_paths.append(self.selected_files.pop())
        else:
            for idx in sorted(sel, reverse=True):
                if 0 <= idx < len(self.selected_files):
                    removed_paths.append(self.selected_files.pop(idx))

        self.refresh_file_list()
        self.update_ios_files_summary()

        for p in removed_paths:
            self.cleanup_temp_zip(p)

        if target_lb and target_lb.winfo_exists() and self.selected_files:
            next_idx = min(sel[0], len(self.selected_files) - 1) if sel else 0
            target_lb.selection_set(next_idx)
            target_lb.activate(next_idx)

    def remove_selected_pc_file(self):
        if not getattr(self, "pc_selected_files", []):
            return
        if getattr(self, "is_pc_sending", False):
            return
        sel = list(self.listbox_pc_files.curselection()) if hasattr(self, "listbox_pc_files") else []
        removed_paths = []
        if not sel:
            if self.pc_selected_files:
                removed_paths.append(self.pc_selected_files.pop())
        else:
            for idx in sorted(sel, reverse=True):
                if 0 <= idx < len(self.pc_selected_files):
                    removed_paths.append(self.pc_selected_files.pop(idx))

        self.update_pc_file_listbox()

        for p in removed_paths:
            self.cleanup_temp_zip(p)

        if hasattr(self, "listbox_pc_files") and self.listbox_pc_files.winfo_exists() and self.pc_selected_files:
            next_idx = min(sel[0], len(self.pc_selected_files) - 1) if sel else 0
            self.listbox_pc_files.selection_set(next_idx)
            self.listbox_pc_files.activate(next_idx)

    def register_drop_target(self, widget):
        """Safely registers an OLE drop target on any Tk widget and its children recursively."""
        if not TKDND_AVAILABLE or not widget:
            return
        try:
            if hasattr(widget, "drop_target_register"):
                widget.drop_target_register(DND_FILES)
                widget.dnd_bind("<<Drop>>", self._on_tkdnd_drop)
        except Exception:
            pass
        try:
            for child in widget.winfo_children():
                self.register_drop_target(child)
        except Exception:
            pass

    def _on_tkdnd_drop(self, event):
        """Native OLE Drop callback; parses files cleanly and dispatches to on_global_files_dropped."""
        now = time.time()
        if hasattr(self, "_last_tkdnd_drop_time") and (now - self._last_tkdnd_drop_time) < 0.25:
            return "break"
        self._last_tkdnd_drop_time = now

        raw = getattr(event, "data", "")
        if not raw:
            return "break"
        files = []
        try:
            clean_raw = raw.replace('\\', '/')
            items = list(self.tk.splitlist(clean_raw))
            files = [os.path.normpath(it.strip('{}')) for it in items if it]
        except Exception:
            pass
        if not files:
            import re
            matches = re.findall(r'\{([^}]+)\}|(\S+)', raw)
            for m1, m2 in matches:
                p = (m1 or m2).strip()
                if p:
                    files.append(os.path.normpath(p))
        if files:
            self.on_global_files_dropped(files)
        return "break"

    def get_best_home_wifi_profile(self) -> Optional[str]:
        return get_best_home_wifi_profile(app_instance=self)

    def _stage_folder_async(self, folder_path: str, target: str = "main"):
        """
        Packages a folder into a fast uncompressed .zip archive inside a background daemon thread,
        keeping the GUI 100% responsive, updating status labels live, and marshaling the result
        back to the Tkinter UI thread.
        """
        if not folder_path or not os.path.isdir(folder_path):
            return

        folder_name = os.path.basename(os.path.abspath(folder_path).rstrip("\\/"))
        if not folder_name:
            folder_name = "archive"

        def update_status(text: str):
            def _apply():
                if not getattr(self, "_is_alive", True):
                    return
                if target == "pc":
                    status_lbl = getattr(self, "lbl_pc_total_size", None)
                    if status_lbl and status_lbl.winfo_exists():
                        status_lbl.config(text=text)
                else:
                    status_lbl = getattr(self, "lbl_total_size", None)
                    status_ios = getattr(self, "lbl_ios_total_size", None)
                    if status_lbl and status_lbl.winfo_exists():
                        status_lbl.config(text=text)
                    if status_ios and status_ios.winfo_exists():
                        status_ios.config(text=text)
            try:
                self.after(0, _apply)
            except Exception:
                pass

        update_status(f"📦 Packaging folder '{folder_name}'...")

        def _worker():
            zip_path = package_folder_to_zip(folder_path, status_cb=update_status)
            if not zip_path:
                update_status(f"⚠️ Failed to package '{folder_name}'")
                return

            def _on_finish():
                if not getattr(self, "_is_alive", True):
                    return
                if hasattr(self, "_temp_folder_zips"):
                    self._temp_folder_zips.add(zip_path)

                if target == "pc":
                    if zip_path not in self.pc_selected_files:
                        self.pc_selected_files.append(zip_path)
                    self.update_pc_file_listbox()
                else:
                    if zip_path not in self.selected_files:
                        self.selected_files.append(zip_path)
                    self.refresh_file_list()
                    self.update_ios_files_summary()

            try:
                self.after(0, _on_finish)
            except Exception:
                pass

        threading.Thread(target=_worker, name=f"ZipFolder-{folder_name}", daemon=True).start()

    def on_global_files_dropped(self, files):
        """Dispatches dropped files anywhere in the app to the active tab's file queue."""
        if not files:
            return
        if self._get_active_queue_target() == "pc":
            self._on_pc_files_dropped(files)
        else:
            self._on_main_files_dropped(files)

    def on_window_close(self):
        self._is_alive = False
        global _AIRBEAM_APP_MUTEX
        if _AIRBEAM_APP_MUTEX and os.name == "nt":
            try:
                ctypes.windll.kernel32.CloseHandle(_AIRBEAM_APP_MUTEX)
                _AIRBEAM_APP_MUTEX = None
            except Exception:
                pass
        try:
            if hasattr(self, "ipc_server") and self.ipc_server:
                self.ipc_server.stop()
        except Exception:
            pass
        try:
            if hasattr(self, "mdns_responder") and self.mdns_responder:
                self.mdns_responder.stop()
        except Exception:
            pass
        try:
            if hasattr(self, "drop_target"):
                self.drop_target.unhook_all()
        except Exception:
            pass
        try:
            if hasattr(self, "pc_receiver"):
                self.pc_receiver.stop()
        except Exception:
            pass
        try:
            offline_on = bool(
                getattr(self, "offline_hotspot_active", False) or
                (hasattr(self, "offline_hotspot_loopback_switch") and getattr(self.offline_hotspot_loopback_switch, "is_on", False))
            )
            if offline_on:
                WindowsHotspotController.stop_offline_loopback_hotspot(async_mode=True)
            else:
                WindowsHotspotController.stop_hotspot(async_mode=True)
        except Exception:
            pass
        try:
            cleanup_airbeam_wifi_on_exit(app_instance=self)
        except Exception:
            pass
        # Clean up temporary .zip archives created during this session
        try:
            if hasattr(self, "_temp_folder_zips"):
                norm_temp_dir = os.path.normcase(os.path.abspath(TEMP_STAGED_ZIPS_DIR))
                for p in list(self._temp_folder_zips):
                    try:
                        norm_p = os.path.normcase(os.path.abspath(p))
                        if os.path.commonpath([norm_p, norm_temp_dir]) == norm_temp_dir and os.path.exists(p):
                            os.remove(p)
                    except Exception:
                        pass
                self._temp_folder_zips.clear()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass

    def locate_apk(self):
        roots = [
            APP_ROOT,
            BUNDLE_DIR,
            os.path.dirname(__file__),
            os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        ]
        candidates = []
        for r in roots:
            candidates.extend([
                os.path.join(r, "release", "AirBeam-v6.0-Receiver.apk"),
                os.path.join(r, "AirBeam-v6.0-Receiver.apk"),
                os.path.join(r, "release", "AirBeam-v5.7-Receiver.apk"),
                os.path.join(r, "AirBeam-v5.7-Receiver.apk"),
                os.path.join(r, "release", "AirBeam-v5.6-Receiver.apk"),
                os.path.join(r, "AirBeam-v5.6-Receiver.apk"),
                os.path.join(r, "release", "AirBeam-v5.5-Receiver.apk"),
                os.path.join(r, "AirBeam-v5.5-Receiver.apk"),
                os.path.join(r, "release", "AirBeam-v5.4-Receiver.apk"),
                os.path.join(r, "AirBeam-v5.4-Receiver.apk"),
                os.path.join(r, "release", "AirBeam-v5.3-Receiver.apk"),
                os.path.join(r, "AirBeam-v5.3-Receiver.apk"),
                os.path.join(r, "release", "AirBeam-v5.2-Receiver.apk"),
                os.path.join(r, "AirBeam-v5.2-Receiver.apk"),
                os.path.join(r, "release", "AirBeam-v5.1-Receiver.apk"),
                os.path.join(r, "AirBeam-v5.1-Receiver.apk"),
                os.path.join(r, "release", "AirBeam-v5.0-Receiver.apk"),
                os.path.join(r, "AirBeam-v5.0-Receiver.apk"),
                os.path.join(r, "release", "AirBeam-Receiver.apk"),
                os.path.join(r, "AirBeam-Receiver.apk"),
                os.path.join(r, "android-app", "app", "build", "outputs", "apk", "release", "AirBeam-v5.0-Receiver.apk"),
                os.path.join(r, "android-app", "app", "build", "outputs", "apk", "debug", "AirBeam-v5.0-Receiver.apk"),
            ])
        for p in candidates:
            if os.path.exists(p):
                return p
        return None

    def on_hotspot_toggle_changed(self, is_on):
        if is_on:
            self.lbl_hotspot_toggle_state.config(text="Connecting...", fg="#f59e0b")
            self.connect_to_airbeam_hotspot_action()
        else:
            self.lbl_hotspot_toggle_state.config(text="Disconnecting & restoring home Wi-Fi...", fg="#f59e0b")
            self.disconnect_and_restore_wifi_action()

    def disconnect_and_restore_wifi_action(self):
        home_profile = self.get_best_home_wifi_profile()
        self.lbl_hotspot_toggle_state.config(text="Disconnecting & restoring home Wi-Fi...", fg="#f59e0b")
        self.lbl_device_status.config(text="Disconnecting from 'airbeam'...", style="StatusPending.TLabel")

        def bg():
            reconnected = False
            try:
                subprocess.run(["netsh", "wlan", "set", "profileparameter", "name=airbeam", "connectionmode=manual"], capture_output=True, timeout=2)
                subprocess.run(["netsh", "wlan", "disconnect"], capture_output=True, timeout=2)
                # Wait 1.5s for Intel AX201 radio deauth delay
                time.sleep(1.5)

                if home_profile:
                    subprocess.run(["netsh", "wlan", "set", "profileparameter", f"name={home_profile}", "connectionmode=auto"], capture_output=True, timeout=2)
                    for attempt in range(3):
                        subprocess.run(["netsh", "wlan", "connect", f"name={home_profile}"], capture_output=True, timeout=3)
                        time.sleep(1.5)
                        cur = get_current_wifi_profile()
                        if cur and cur.lower() == home_profile.lower():
                            reconnected = True
                            break
                        res = subprocess.run(["netsh", "wlan", "show", "interfaces"], capture_output=True, text=True, timeout=2)
                        if "State" in res.stdout and "connected" in res.stdout:
                            reconnected = True
                            break
            except Exception as e:
                print(f"Error during disconnect/restore: {e}")

            status_text = (
                f"Disconnected from 'airbeam' — Reconnected to Home Wi-Fi ({home_profile})"
                if (home_profile and reconnected)
                else (f"Disconnected from 'airbeam'. Reconnected to Home Wi-Fi ({home_profile})" if home_profile else "Disconnected from 'airbeam'.")
            )
            toggle_text = f"OFF ({home_profile})" if home_profile else "OFF (Disconnected)"

            self.after(0, lambda: (
                self.hotspot_switch.set_state(False, trigger_callback=False),
                self.lbl_hotspot_toggle_state.config(text=toggle_text, fg="#94a3b8"),
                self.lbl_device_status.config(text=status_text, style="StatusSuccess.TLabel" if reconnected else "StatusPending.TLabel")
            ))
        threading.Thread(target=bg, daemon=True).start()

    def update_wifi_telemetry_loop(self):
        def loop():
            while True:
                data = parse_wifi_telemetry()
                self.after(0, lambda d=data: self.on_telemetry_updated(d))
                time.sleep(3.0)
        threading.Thread(target=loop, daemon=True).start()

    def on_telemetry_updated(self, data):
        if not hasattr(self, "lbl_telemetry_badge"):
            return
        if data.get("connected"):
            ssid = data.get("ssid", "Unknown")
            band = data.get("band", "Wi-Fi")
            channel = data.get("channel", "")
            rate = data.get("rate", "")
            sig = data.get("signal", "")

            ch_str = f" (Ch {channel})" if channel else ""
            rate_str = f"{rate} Mbps" if rate and "mbps" not in str(rate).lower() else str(rate)
            text = f"📶 [{ARCH_TAG}] SSID: {ssid} | Band: {band}{ch_str} | Link Rate: {rate_str} | Signal: {sig}"
            self.lbl_telemetry_badge.config(text=text)

            is_airbeam = data.get("is_airbeam", False)
            if hasattr(self, "hotspot_switch"):
                self.hotspot_switch.set_state(is_airbeam, trigger_callback=False)
                if is_airbeam:
                    self.connected_to_airbeam = True
                    self.lbl_hotspot_toggle_state.config(text="ON (Connected)", fg="#10b981")
                else:
                    self.lbl_hotspot_toggle_state.config(text="OFF (Disconnected)", fg="#94a3b8")

            # 2.4 GHz performance alert tip
            is_low_rate = False
            try:
                rate_num = float(str(rate).split()[0])
                if rate_num <= 144.0:
                    is_low_rate = True
            except Exception:
                pass

            if is_airbeam and (band == "2.4 GHz" or is_low_rate):
                self.lbl_telemetry_tip.config(text="⚠️ Tip: Switch Android hotspot band to 5 GHz for 3x–5x faster speeds")
            else:
                self.lbl_telemetry_tip.config(text="")

            # Dynamically sync Option 1 Home Wi-Fi portal URL and QR code if IP changes
            if hasattr(self, "lbl_opt3_status"):
                try:
                    cur_prof = get_current_wifi_profile() or "Wi-Fi"
                    cur_ip = get_local_ip()
                    if cur_ip and not cur_ip.startswith(("127.", "169.254.", "192.168.100.")):
                        self.local_ip = cur_ip
                    if getattr(self, "_last_telem_opt3_ip", None) != cur_ip:
                        self._last_telem_opt3_ip = cur_ip
                        self.lbl_opt3_status.config(text=f"✅ Active on Wi-Fi: {cur_prof}  •  PC IP: {cur_ip}")
                        portal_url = self.get_universal_portal_url()
                        self.active_opt3_portal_url = portal_url
                        if hasattr(self, "lbl_opt3_url"):
                            self.lbl_opt3_url.config(text=f"🌐 Safari Portal URL: {portal_url}")
                        if hasattr(self, "qr_opt3_label"):
                            img = self.generate_qr_image(portal_url, box_size=4, border=2)
                            if img:
                                self.qr_opt3_label.config(image=img)
                                self.qr_opt3_label.image = img
                except Exception:
                    pass

            # Option 3 (Phone Hotspot QR) Telemetry Sync:
            # When the user has switched the Phone Hotspot toggle ON, keep QR and status synced with current IP & SSID
            qr_sw = getattr(self, "phone_hotspot_qr_switch", None) or getattr(self, "ios_connect_hotspot_switch", None)
            if qr_sw and getattr(qr_sw, "state", False):
                cur_ip = get_local_ip()
                active_url = getattr(self, "active_opt2_portal_url", "")
                expected_url = f"http://{cur_ip}:{self.iphone_portal_port}" if (cur_ip and not cur_ip.startswith("127.") and not cur_ip.startswith("169.254.")) else self.get_universal_portal_url()
                if cur_ip and not cur_ip.startswith("127.") and not cur_ip.startswith("169.254.") and active_url != expected_url:
                    self.active_opt2_portal_url = expected_url
                    img_portal = self.generate_qr_image(expected_url, box_size=4, border=2)
                    lbl_st = getattr(self, "lbl_phone_hotspot_qr_state", None) or getattr(self, "lbl_ios_connect_hotspot_state", None)
                    if lbl_st:
                        lbl_st.config(text=f"ON — Portal Active at {cur_ip} ('{ssid}')", fg="#10b981")
                    if hasattr(self, "build_opt2_connected_view"):
                        self.build_opt2_connected_view(expected_url, cur_ip, ssid, img_portal)
        else:
            self.lbl_telemetry_badge.config(text=f"📶 [{ARCH_TAG}] Wi-Fi: Disconnected or Wi-Fi adapter inactive")
            self.lbl_telemetry_tip.config(text="")
            if hasattr(self, "hotspot_switch"):
                self.hotspot_switch.set_state(False, trigger_callback=False)
                self.lbl_hotspot_toggle_state.config(text="OFF (Disconnected)", fg="#94a3b8")
            qr_sw = getattr(self, "phone_hotspot_qr_switch", None) or getattr(self, "ios_connect_hotspot_switch", None)
            if qr_sw and getattr(qr_sw, "state", False):
                lbl_st = getattr(self, "lbl_phone_hotspot_qr_state", None) or getattr(self, "lbl_ios_connect_hotspot_state", None)
                if lbl_st:
                    lbl_st.config(text="ON — Wi-Fi Disconnected (Connect PC to Hotspot)", fg="#ef4444")

        self.update_ios_files_summary()

    def beam_clipboard(self):
        try:
            text = self.clipboard_get()
        except Exception:
            text = None
        if not text or not text.strip():
            messagebox.showinfo("Clipboard Empty", "Your Windows clipboard is empty. Copy text or a URL first!")
            return

        target = self.entry_ip.get().strip()
        if not target or target.startswith("Searching"):
            messagebox.showwarning("No Target", "Target device IP not found. Connect to Android first.")
            return

        def bg_beam():
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(2.5)
                s.connect((target, NIO_PORT))
                payload = json.dumps({"action": "CLIPBOARD", "type": "CLIPBOARD", "text": text.strip()}).encode("utf-8")
                hdr = b"ABM_CTRL" + struct.pack("!I", len(payload)) + payload
                s.sendall(hdr)
                resp = s.recv(1024)
                s.close()
                preview = text.strip()
                if len(preview) > 60:
                    preview = preview[:60] + "..."
                self.after(0, lambda: messagebox.showinfo("Clipboard Beamed", f"Successfully beamed to Android:\n\n{preview}"))
            except Exception as ex:
                self.after(0, lambda: messagebox.showerror("Clipboard Error", f"Failed to beam clipboard: {ex}"))

        threading.Thread(target=bg_beam, daemon=True).start()

    def connect_to_airbeam_hotspot_action(self):
        self.lbl_device_status.config(
            text="Disconnecting other networks & connecting to 'airbeam'...",
            style="StatusPending.TLabel"
        )
        def bg():
            connect_windows_to_airbeam(app_instance=self)
            connected_ip = None

            for _ in range(16):
                time.sleep(0.5)
                local_ips = get_all_local_ips()
                gw = get_wifi_gateway_ip()
                probe_candidates = []
                if gw and gw not in local_ips and gw not in probe_candidates:
                    probe_candidates.append(gw)
                for tip in ("192.168.43.1", "10.150.131.50"):
                    if tip not in local_ips and tip not in probe_candidates:
                        probe_candidates.append(tip)
                for mh in ("airbeam-android.local", "airbeam-tablet.local", "airbeam.local"):
                    try:
                        mdns = socket.gethostbyname(mh)
                        if mdns and mdns not in local_ips and mdns not in probe_candidates:
                            probe_candidates.append(mdns)
                    except Exception:
                        pass

                for tip in probe_candidates:
                    for port in (NIO_PORT,):
                        try:
                            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                            s.settimeout(0.3)
                            if s.connect_ex((tip, port)) == 0:
                                s.close()
                                connected_ip = tip
                                break
                            s.close()
                        except Exception:
                            pass
                    if connected_ip:
                        break
                if connected_ip:
                    break

            if connected_ip:
                self.after(0, lambda t=connected_ip: (
                    self.entry_ip.delete(0, tk.END),
                    self.entry_ip.insert(0, t),
                    self.on_tablet_hotspot_ready("samsung SM-T505N", t),
                    self.hotspot_switch.set_state(True, trigger_callback=False),
                    self.lbl_hotspot_toggle_state.config(text="ON (Connected)", fg="#10b981")
                ))
                return

            cur = get_current_wifi_connection()
            if cur and cur.lower() == "airbeam":
                fallback_target = get_wifi_gateway_ip() or "192.168.43.1"
                self.after(0, lambda ft=fallback_target: (
                    self.entry_ip.delete(0, tk.END),
                    self.entry_ip.insert(0, ft),
                    self.on_tablet_hotspot_ready("samsung SM-T505N", ft),
                    self.hotspot_switch.set_state(True, trigger_callback=False),
                    self.lbl_hotspot_toggle_state.config(text="ON (Connected)", fg="#10b981")
                ))
            else:
                self.after(0, lambda: (
                    self.lbl_device_status.config(
                        text="Could not connect to 'airbeam'. Make sure Hotspot is ON on Android.",
                        style="StatusPending.TLabel"
                    ),
                    self.hotspot_switch.set_state(False, trigger_callback=False),
                    self.lbl_hotspot_toggle_state.config(text="OFF (Failed)", fg="#ef4444")
                ))
        threading.Thread(target=bg, daemon=True).start()

    auto_connect_to_tablet_hotspot = connect_to_airbeam_hotspot_action

    def setup_styles(self):
        style = ttk.Style()
        style.theme_use("clam")

        style.configure(".", background="#0f172a", foreground="#f8fafc")
        style.configure("Card.TFrame", background="#1e293b", relief="solid", borderwidth=1, bordercolor="#334155")
        style.configure("Header.TLabel", background="#0f172a", foreground="#ffffff", font=("Segoe UI", 16, "bold"))
        style.configure("CardHeader.TLabel", background="#1e293b", foreground="#f8fafc", font=("Segoe UI", 11, "bold"))
        style.configure("CardBody.TLabel", background="#1e293b", foreground="#94a3b8", font=("Segoe UI", 9))
        style.configure("StatusSuccess.TLabel", background="#1e293b", foreground="#10b981", font=("Segoe UI", 10, "bold"))
        style.configure("StatusHotspot.TLabel", background="#1e293b", foreground="#38bdf8", font=("Segoe UI", 10, "bold"))
        style.configure("StatusPending.TLabel", background="#1e293b", foreground="#f59e0b", font=("Segoe UI", 10, "bold"))

        style.configure("TNotebook", background="#0f172a", borderwidth=0)
        style.configure("TNotebook.Tab", background="#1e293b", foreground="#94a3b8", font=("Segoe UI", 10, "bold"), padding=[16, 8], borderwidth=1, bordercolor="#334155", lightcolor="#334155", darkcolor="#334155")
        style.map("TNotebook.Tab",
            background=[("selected", "#2563eb"), ("active", "#334155")],
            foreground=[("selected", "#ffffff"), ("active", "#f8fafc")],
            bordercolor=[("selected", "#3b82f6"), ("active", "#475569")],
            lightcolor=[("selected", "#3b82f6"), ("active", "#475569")],
            darkcolor=[("selected", "#3b82f6"), ("active", "#475569")]
        )

        style.configure("Primary.TButton", font=("Segoe UI", 9, "bold"), background="#2563eb", foreground="#ffffff", borderwidth=1, bordercolor="#3b82f6", relief="solid", padding=[12, 6])
        style.map("Primary.TButton", background=[("active", "#1d4ed8"), ("pressed", "#1e40af")], bordercolor=[("active", "#60a5fa")])

        style.configure("Secondary.TButton", font=("Segoe UI", 9), background="#334155", foreground="#f8fafc", borderwidth=1, bordercolor="#475569", relief="solid", padding=[10, 5])
        style.map("Secondary.TButton", background=[("active", "#475569"), ("pressed", "#1e293b")], bordercolor=[("active", "#64748b")])

        style.configure("Accent.TButton", font=("Segoe UI", 10, "bold"), background="#10b981", foreground="#ffffff", borderwidth=1, bordercolor="#34d399", relief="solid", padding=[14, 8])
        style.map("Accent.TButton", background=[("active", "#059669"), ("pressed", "#047857")], bordercolor=[("active", "#6ee7b7")])

        style.configure("Hotspot.TButton", font=("Segoe UI", 9, "bold"), background="#0284c7", foreground="#ffffff", borderwidth=1, bordercolor="#38bdf8", relief="solid", padding=[10, 5])
        style.map("Hotspot.TButton", background=[("active", "#0369a1"), ("pressed", "#075985")], bordercolor=[("active", "#7dd3fc")])

        style.configure("Pause.TButton", font=("Segoe UI", 9, "bold"), background="#f59e0b", foreground="#ffffff", borderwidth=1, bordercolor="#fbbf24", relief="solid", padding=[12, 6])
        style.map("Pause.TButton", background=[("active", "#d97706"), ("pressed", "#b45309")], bordercolor=[("active", "#fde68a")])

        style.configure("Cancel.TButton", font=("Segoe UI", 9, "bold"), background="#ef4444", foreground="#ffffff", borderwidth=1, bordercolor="#f87171", relief="solid", padding=[12, 6])
        style.map("Cancel.TButton", background=[("active", "#dc2626"), ("pressed", "#b91c1c")], bordercolor=[("active", "#fca5a5")])

        style.configure("TProgressbar", thickness=18, troughcolor="#0b1120", background="#38bdf8", bordercolor="#334155", relief="solid", borderwidth=1)

        style.configure("Vertical.TScrollbar", troughcolor="#0b1120", background="#334155", bordercolor="#1e293b", arrowcolor="#94a3b8", relief="flat", borderwidth=0)
        style.map("Vertical.TScrollbar", background=[("active", "#475569")])
        style.configure("Horizontal.TScrollbar", troughcolor="#0b1120", background="#334155", bordercolor="#1e293b", arrowcolor="#94a3b8", relief="flat", borderwidth=0)
        style.map("Horizontal.TScrollbar", background=[("active", "#475569")])

    def setup_ui(self):
        # Top Application Navigation & Integration Bar
        top_bar = tk.Frame(self, bg="#0f172a")
        top_bar.pack(fill="x", padx=16, pady=(10, 6))

        brand_frame = tk.Frame(top_bar, bg="#0f172a")
        brand_frame.pack(side="left")

        lbl_app_brand = tk.Label(
            brand_frame,
            text="⚡ AIRBEAM",
            bg="#0f172a",
            fg="#38bdf8",
            font=("Segoe UI", 12, "bold")
        )
        lbl_app_brand.pack(side="left")

        lbl_ver_badge = tk.Label(
            brand_frame,
            text=f"v6.0 [{ARCH_TAG}]",
            bg="#1e293b",
            fg="#94a3b8",
            font=("Segoe UI", 8, "bold"),
            padx=6,
            pady=2,
            highlightthickness=1,
            highlightbackground="#334155"
        )
        lbl_ver_badge.pack(side="left", padx=(8, 8))

        lbl_tagline = tk.Label(
            brand_frame,
            text="•   Ultra-Speed Cross-Platform Transfer Engine",
            bg="#0f172a",
            fg="#64748b",
            font=("Segoe UI", 9)
        )
        lbl_tagline.pack(side="left")

        # Right-click Context Menu Toggle Button
        self.btn_context_menu = tk.Button(
            top_bar,
            text="⚡ Add to Windows Right-Click Menu",
            bg="#1e293b",
            fg="#f8fafc",
            activebackground="#334155",
            activeforeground="#38bdf8",
            font=("Segoe UI", 8, "bold"),
            relief="flat",
            bd=0,
            padx=12,
            pady=4,
            cursor="hand2",
            highlightthickness=1,
            highlightbackground="#334155",
            command=self.toggle_explorer_context_menu
        )
        self.btn_context_menu.pack(side="right")
        bind_button_hover(self.btn_context_menu, normal_bg="#1e293b", hover_bg="#334155", normal_fg="#f8fafc", hover_fg="#38bdf8")
        self.update_context_menu_button_state()

        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=16, pady=(4, 16))

        tab_portal = tk.Frame(self.notebook, bg="#0f172a")
        tab_pc = tk.Frame(self.notebook, bg="#0f172a")
        tab_apk = tk.Frame(self.notebook, bg="#0f172a")

        self.notebook.add(tab_portal, text="  🌐 Web Portal (iOS & Android)  ")
        self.notebook.add(tab_pc, text="  💻 PC to PC (50-100+ MB/s)  ")
        self.notebook.add(tab_apk, text="  📥 Install Android APK  ")

        self.register_drop_target(self.notebook)
        self.register_drop_target(tab_portal)
        self.register_drop_target(tab_pc)

        self.build_web_portal_tab(tab_portal)
        self.build_pc_tab(tab_pc)
        self.build_apk_tab(tab_apk)

    def build_web_portal_tab(self, parent):
        scroll_frame = ScrollableFrame(parent, bg="#0f172a")
        scroll_frame.pack(fill="both", expand=True)
        container = scroll_frame.scrollable_window

        # 1. Live Wi-Fi Link & Band Telemetry Badge Card (Top of Window)
        self.telemetry_card = tk.Frame(container, bg="#1e293b", padx=12, pady=7, highlightthickness=1, highlightbackground="#334155")
        self.telemetry_card.pack(fill="x", padx=10, pady=(6, 10))

        top_telem = tk.Frame(self.telemetry_card, bg="#1e293b")
        top_telem.pack(fill="x")

        self.lbl_telemetry_badge = tk.Label(
            top_telem, text=f"📶 [{ARCH_TAG}] Wi-Fi: Detecting link telemetry...",
            bg="#1e293b", fg="#38bdf8", font=("Segoe UI", 9, "bold")
        )
        self.lbl_telemetry_badge.pack(side="left")

        self.lbl_telemetry_tip = tk.Label(
            top_telem, text="",
            bg="#1e293b", fg="#f59e0b", font=("Segoe UI", 9, "bold")
        )
        self.lbl_telemetry_tip.pack(side="right")

        # 2. Header Info Card
        header_card = ttk.Frame(container, style="Card.TFrame", padding=14)
        header_card.pack(fill="x", padx=10, pady=(0, 10))
        ttk.Label(header_card, text="🌐 AirBeam Web Portal (Zero-Install Transfer for iOS & Android)", style="CardHeader.TLabel").pack(anchor="w")
        ttk.Label(
            header_card,
            text="No app installation required on iPhone, iPad, or Android! Open in Safari or Chrome. "
                 "Use Option 1 below for instant transfer over Home Wi-Fi, or Options 2 & 3 for direct router-bypass speeds (50–95+ MB/s).",
            style="CardBody.TLabel"
        ).pack(anchor="w", pady=(2, 0))

        # 3. Compact 4-Mode Switcher Bar
        self.pill_bar = tk.Frame(container, bg="#0f172a")
        self.pill_bar.pack(fill="x", padx=10, pady=(0, 10))

        self.btn_pill_home = tk.Button(
            self.pill_bar, text="🏠 1. Home Wi-Fi (Instant QR)",
            font=("Segoe UI", 9, "bold"), relief="flat", bd=0, padx=8, pady=6, cursor="hand2",
            command=lambda: self.select_mobile_connection_mode("HOME_WIFI")
        )
        self.btn_pill_home.pack(side="left", fill="x", expand=True, padx=(0, 3))

        self.btn_pill_win_hotspot = tk.Button(
            self.pill_bar, text="📡 2. Windows 5 GHz Hotspot",
            font=("Segoe UI", 9, "bold"), relief="flat", bd=0, padx=8, pady=6, cursor="hand2",
            command=lambda: self.select_mobile_connection_mode("WIN_HOTSPOT")
        )
        self.btn_pill_win_hotspot.pack(side="left", fill="x", expand=True, padx=3)

        self.btn_pill_phone_hotspot = tk.Button(
            self.pill_bar, text="📱 3. Phone Personal Hotspot",
            font=("Segoe UI", 9, "bold"), relief="flat", bd=0, padx=8, pady=6, cursor="hand2",
            command=lambda: self.select_mobile_connection_mode("PHONE_HOTSPOT")
        )
        self.btn_pill_phone_hotspot.pack(side="left", fill="x", expand=True, padx=3)

        self.btn_pill_native_android = tk.Button(
            self.pill_bar, text="⚡ 4. Native Android App (TCP Turbo)",
            font=("Segoe UI", 9, "bold"), relief="flat", bd=0, padx=8, pady=6, cursor="hand2",
            command=lambda: self.select_mobile_connection_mode("NATIVE_ANDROID")
        )
        self.btn_pill_native_android.pack(side="left", fill="x", expand=True, padx=(3, 0))

        # Dynamic mode container holding the 4 option cards
        self.mobile_mode_container = tk.Frame(container, bg="#0f172a")
        self.mobile_mode_container.pack(fill="x", padx=0, pady=0)

        # --- OPTION 1: Transfer Over Home Wi-Fi Router (Zero Hotspot Required) ---
        self.opt3_card = ttk.Frame(self.mobile_mode_container, style="Card.TFrame", padding=14)
        opt3_card = self.opt3_card

        ttk.Label(opt3_card, text="Option 1 (Recommended — Zero Setup): 🏠 Transfer Over Home Wi-Fi Router", style="CardHeader.TLabel").pack(anchor="w")
        home_name = get_best_home_wifi_profile(self) or "Home Wi-Fi"
        ttk.Label(
            opt3_card,
            text=f"Instant transfer! Both your PC and phone/Android stay connected to your home Wi-Fi ('{home_name}'). No hotspot toggling or disconnecting.",
            style="CardBody.TLabel"
        ).pack(anchor="w", pady=(2, 8))

        self.opt3_action_frame = tk.Frame(opt3_card, bg="#0f172a", padx=12, pady=10, highlightthickness=1, highlightbackground="#334155")
        self.opt3_action_frame.pack(fill="x", pady=(4, 0))
        self.active_opt3_portal_url = None
        self.build_opt3_view()

        # --- OPTION 2: Windows 5 GHz Mobile Hotspot (1-Tap Auto-Join) ---
        self.opt1_card = ttk.Frame(self.mobile_mode_container, style="Card.TFrame", padding=14)
        opt1_card = self.opt1_card

        opt1_top = tk.Frame(opt1_card, bg="#1e293b")
        opt1_top.pack(fill="x", pady=(0, 8))
        ttk.Label(opt1_top, text="Option 2: 📡 Windows 5 GHz Mobile Hotspot (PC Hotspot ➔ Phone / Android)", style="CardHeader.TLabel").pack(side="left")

        # Dual Switch Bar: 1. Standard Windows Hotspot | 2. Offline Hotspot (Loopback Method)
        sw1_frame = tk.Frame(opt1_card, bg="#1e293b")
        sw1_frame.pack(fill="x", pady=(0, 8))

        # Switch 1: Standard Hotspot
        sw1_std = tk.Frame(sw1_frame, bg="#1e293b")
        sw1_std.pack(side="left", padx=(0, 14))

        self.ios_win_hotspot_switch = HotspotToggleSwitch(sw1_std, command=self.toggle_windows_hotspot_for_ios, width=54, height=26, bg="#1e293b")
        self.ios_win_hotspot_switch.pack(side="left", padx=(0, 8))

        self.lbl_ios_win_hotspot_state = tk.Label(
            sw1_std, text="Standard Hotspot: OFF",
            bg="#1e293b", fg="#94a3b8", font=("Segoe UI", 9, "bold")
        )
        self.lbl_ios_win_hotspot_state.pack(side="left")

        # Divider
        div_sw1 = tk.Frame(sw1_frame, width=1, bg="#334155")
        div_sw1.pack(side="left", fill="y", padx=(0, 14), pady=2)

        # Switch 2: Offline Hotspot (Loopback Method)
        sw1_loop = tk.Frame(sw1_frame, bg="#1e293b")
        sw1_loop.pack(side="left", fill="x", expand=True)

        self.offline_hotspot_loopback_switch = HotspotToggleSwitch(sw1_loop, command=self.toggle_offline_hotspot_loopback, width=54, height=26, bg="#1e293b")
        self.offline_hotspot_loopback_switch.pack(side="left", padx=(0, 8))

        self.lbl_offline_hotspot_state = tk.Label(
            sw1_loop, text="Offline Hotspot (Loopback): OFF",
            bg="#1e293b", fg="#94a3b8", font=("Segoe UI", 9, "bold")
        )
        self.lbl_offline_hotspot_state.pack(side="left")

        # Side-by-Side QR Codes Frame
        self.qr_dual_frame = tk.Frame(opt1_card, bg="#1e293b")
        self.qr_dual_frame.pack(fill="x", pady=(6, 8))

        # Left QR: Step 1 Wi-Fi Auto-Join
        step1_box = tk.Frame(self.qr_dual_frame, bg="#0f172a", padx=12, pady=10, highlightbackground="#334155", highlightthickness=1)
        step1_box.pack(side="left", fill="both", expand=True, padx=(0, 6))
        tk.Label(step1_box, text="STEP 1: Join Wi-Fi Hotspot", bg="#0f172a", fg="#10b981", font=("Segoe UI", 10, "bold")).pack()
        tk.Label(step1_box, text="Point Camera here → Tap 'Join Network'", bg="#0f172a", fg="#94a3b8", font=("Segoe UI", 8)).pack(pady=(2, 6))
        self.qr_ios_wifi_label = tk.Label(step1_box, bg="#0f172a", cursor="hand2")
        self.qr_ios_wifi_label.pack(pady=4)
        self.qr_ios_wifi_label.bind("<Button-1>", lambda e: self.show_qr_zoom_modal(getattr(self, "active_win_hotspot_wifi_str", "") or "WIFI:T:WPA;S:airbeam;P:airbeam123;;", "Windows Hotspot Wi-Fi Auto-Join QR"))
        lbl_zoom_w = tk.Label(step1_box, text="🔍 Click QR to enlarge", bg="#0f172a", fg="#38bdf8", font=("Segoe UI", 8, "bold"), cursor="hand2")
        lbl_zoom_w.pack(pady=(0, 2))
        lbl_zoom_w.bind("<Button-1>", lambda e: self.show_qr_zoom_modal(getattr(self, "active_win_hotspot_wifi_str", "") or "WIFI:T:WPA;S:airbeam;P:airbeam123;;", "Windows Hotspot Wi-Fi Auto-Join QR"))

        # Right QR: Step 2 Open AirBeam Portal
        step2_box = tk.Frame(self.qr_dual_frame, bg="#0f172a", padx=12, pady=10, highlightbackground="#334155", highlightthickness=1)
        step2_box.pack(side="right", fill="both", expand=True, padx=(6, 0))
        tk.Label(step2_box, text="STEP 2: Open AirBeam Web Portal", bg="#0f172a", fg="#38bdf8", font=("Segoe UI", 10, "bold")).pack()
        tk.Label(step2_box, text="Point Camera here → Tap 'Open in Browser'", bg="#0f172a", fg="#94a3b8", font=("Segoe UI", 8)).pack(pady=(2, 6))
        self.qr_ios_portal_label = tk.Label(step2_box, bg="#0f172a", cursor="hand2")
        self.qr_ios_portal_label.pack(pady=4)
        self.qr_ios_portal_label.bind("<Button-1>", lambda e: self.show_qr_zoom_modal(getattr(self, "active_win_hotspot_portal_url", "") or self.get_universal_portal_url(), "Windows Hotspot Web Portal QR"))
        lbl_zoom_p = tk.Label(step2_box, text="🔍 Click QR to enlarge", bg="#0f172a", fg="#38bdf8", font=("Segoe UI", 8, "bold"), cursor="hand2")
        lbl_zoom_p.pack(pady=(0, 2))
        lbl_zoom_p.bind("<Button-1>", lambda e: self.show_qr_zoom_modal(getattr(self, "active_win_hotspot_portal_url", "") or self.get_universal_portal_url(), "Windows Hotspot Web Portal QR"))

        self.lbl_ios_win_hotspot_creds = tk.Label(
            opt1_card, text="Turn ON switch above to generate Wi-Fi Auto-Join & Web Portal QR codes.",
            bg="#1e293b", fg="#94a3b8", font=("Segoe UI", 9)
        )
        self.lbl_ios_win_hotspot_creds.pack(anchor="w", pady=(4, 0))
        opt1_card.bind("<Configure>", lambda e: self.lbl_ios_win_hotspot_creds.config(wraplength=max(200, e.width - 28)))

        # Action Buttons Row for Option 2
        btn_win_row = tk.Frame(opt1_card, bg="#1e293b")
        btn_win_row.pack(fill="x", pady=(6, 6))

        self.btn_copy_win_portal_url = tk.Button(
            btn_win_row, text="📋 Copy Portal URL", bg="#334155", fg="#f8fafc",
            font=("Segoe UI", 8, "bold"), relief="flat", bd=0, padx=8, pady=4, cursor="hand2",
            highlightthickness=1, highlightbackground="#475569",
            command=self.copy_win_hotspot_portal_url
        )
        self.btn_copy_win_portal_url.pack(side="left", padx=(0, 6))
        bind_button_hover(self.btn_copy_win_portal_url, normal_bg="#334155", hover_bg="#475569", normal_fg="#f8fafc", hover_fg="#ffffff")

        self.btn_ref_win_hotspot = tk.Button(
            btn_win_row, text="🔄 Refresh IP / QR", bg="#1e293b", fg="#38bdf8",
            font=("Segoe UI", 8, "bold"), relief="flat", bd=0, padx=8, pady=4, cursor="hand2",
            highlightthickness=1, highlightbackground="#38bdf8",
            command=self.refresh_win_hotspot_qr
        )
        self.btn_ref_win_hotspot.pack(side="left", padx=(0, 6))
        bind_button_hover(self.btn_ref_win_hotspot, normal_bg="#1e293b", hover_bg="#334155", normal_fg="#38bdf8", hover_fg="#38bdf8")

        self.btn_switch_port = tk.Button(
            btn_win_row, text=f"🔀 Port: {self.iphone_portal_port}", bg="#1e293b", fg="#a855f7",
            font=("Segoe UI", 8, "bold"), relief="flat", bd=0, padx=8, pady=4, cursor="hand2",
            highlightthickness=1, highlightbackground="#a855f7",
            command=self.toggle_portal_port
        )
        self.btn_switch_port.pack(side="left", padx=(0, 6))
        bind_button_hover(self.btn_switch_port, normal_bg="#1e293b", hover_bg="#334155", normal_fg="#a855f7", hover_fg="#c084fc")

        self.btn_win_copy_shortcut = tk.Button(
            btn_win_row, text="⚡ iOS Shortcut", bg="#4c1d95", fg="#e9d5ff",
            font=("Segoe UI", 8, "bold"), relief="flat", bd=0, padx=8, pady=4, cursor="hand2",
            highlightthickness=1, highlightbackground="#8b5cf6",
            command=self.copy_airbeam_shortcut_url
        )
        self.btn_win_copy_shortcut.pack(side="left", padx=(0, 6))
        bind_button_hover(self.btn_win_copy_shortcut, normal_bg="#4c1d95", hover_bg="#5b21b6", normal_fg="#e9d5ff", hover_fg="#ffffff")

        self.btn_fix_win_firewall = tk.Button(
            btn_win_row, text="🛡️ Fix Firewall", bg="#7f1d1d", fg="#fca5a5",
            font=("Segoe UI", 8, "bold"), relief="flat", bd=0, padx=8, pady=4, cursor="hand2",
            highlightthickness=1, highlightbackground="#f87171",
            command=self.launch_firewall_fix
        )
        self.btn_fix_win_firewall.pack(side="left")
        bind_button_hover(self.btn_fix_win_firewall, normal_bg="#7f1d1d", hover_bg="#991b1b", normal_fg="#fca5a5", hover_fg="#ffffff")

        # Troubleshooting Guide for Option 2
        win_guide_box = tk.Frame(opt1_card, bg="#162032", padx=10, pady=8, highlightthickness=1, highlightbackground="#334155")
        win_guide_box.pack(fill="x", pady=(6, 0))

        tk.Label(win_guide_box, text="💡 If your phone browser says 'Site can't be reached':", bg="#162032", fg="#f59e0b", font=("Segoe UI", 9, "bold")).pack(anchor="w", pady=(0, 4))
        tk.Label(win_guide_box, text="1️⃣ Join Wi-Fi First: Scan STEP 1 QR code with Camera to connect to the PC Hotspot.", bg="#162032", fg="#cbd5e1", font=("Segoe UI", 8), justify="left").pack(anchor="w")
        tk.Label(win_guide_box, text="2️⃣ Turn OFF Mobile Data: In phone Control Center / Settings, temporarily disable Mobile Data so the device doesn't route traffic to cellular.", bg="#162032", fg="#38bdf8", font=("Segoe UI", 8, "bold"), justify="left").pack(anchor="w", pady=2)
        tk.Label(win_guide_box, text="3️⃣ Click '🔀 Port' to Switch: If browser cached HTTPS, click '🔀 Port' above to switch between Port 8080 and 8090.", bg="#162032", fg="#a855f7", font=("Segoe UI", 8, "bold"), justify="left").pack(anchor="w", pady=2)
        tk.Label(win_guide_box, text="4️⃣ Private / Incognito Tab: Open a Private tab in Safari or Chrome, or scan the STEP 2 QR code (includes /index.html).", bg="#162032", fg="#cbd5e1", font=("Segoe UI", 8), justify="left").pack(anchor="w")
        tk.Label(win_guide_box, text="5️⃣ Instant Alternative: Use Option 1 at the top! It connects instantly over Home Wi-Fi with ZERO hotspot toggling.", bg="#162032", fg="#10b981", font=("Segoe UI", 8, "bold"), justify="left").pack(anchor="w", pady=(2, 0))

        # --- OPTION 3: Connect PC to Phone / Tablet Personal Hotspot ---
        self.opt2_card = ttk.Frame(self.mobile_mode_container, style="Card.TFrame", padding=14)
        opt2_card = self.opt2_card

        ttk.Label(opt2_card, text="Option 3: 📱 Connect PC to Phone / Android Personal Hotspot (Android Hotspot ➔ PC)", style="CardHeader.TLabel").pack(anchor="w")
        ttk.Label(opt2_card, text="Turn ON Personal Hotspot on your phone/Android, connect your PC to it via Windows Wi-Fi, then flip the toggle switch to reveal your Web Portal QR code.", style="CardBody.TLabel").pack(anchor="w", pady=(2, 8))

        # Controls Bar: Switch + Status Label + Quick Action Buttons (Open Wi-Fi, Refresh IP/QR, Port Switcher)
        opt2_ctrl_frame = tk.Frame(opt2_card, bg="#1e293b")
        opt2_ctrl_frame.pack(fill="x", pady=(2, 8))

        self.phone_hotspot_qr_switch = HotspotToggleSwitch(
            opt2_ctrl_frame, command=self.on_phone_hotspot_qr_toggle_changed, width=54, height=26, bg="#1e293b"
        )
        self.phone_hotspot_qr_switch.pack(side="left", padx=(0, 10))

        self.lbl_phone_hotspot_qr_state = tk.Label(
            opt2_ctrl_frame, text="OFF (Connect PC to Phone Hotspot, then flip ON to show Web Portal QR)",
            bg="#1e293b", fg="#94a3b8", font=("Segoe UI", 9, "bold")
        )
        self.lbl_phone_hotspot_qr_state.pack(side="left", padx=(0, 10))

        # Backward compatibility aliases
        self.ios_connect_hotspot_switch = self.phone_hotspot_qr_switch
        self.lbl_ios_connect_hotspot_state = self.lbl_phone_hotspot_qr_state
        self.entry_iphone_ssid = tk.Entry()
        self.entry_iphone_pwd = tk.Entry()
        self.btn_toggle_pwd_view = tk.Button()

        opt2_btn_box = tk.Frame(opt2_ctrl_frame, bg="#1e293b")
        opt2_btn_box.pack(side="right")

        self.btn_open_wifi_flyout = tk.Button(
            opt2_btn_box, text="📶 Open Wi-Fi Menu", bg="#334155", fg="#f8fafc",
            font=("Segoe UI", 8, "bold"), relief="flat", bd=0, padx=8, pady=4, cursor="hand2",
            highlightthickness=1, highlightbackground="#475569",
            command=self.open_windows_wifi_flyout
        )
        self.btn_open_wifi_flyout.pack(side="left", padx=(0, 6))
        bind_button_hover(self.btn_open_wifi_flyout, normal_bg="#334155", hover_bg="#475569", normal_fg="#f8fafc", hover_fg="#ffffff")

        self.btn_refresh_phone_hotspot = tk.Button(
            opt2_btn_box, text="🔄 Refresh IP / QR", bg="#0284c7", fg="#ffffff",
            font=("Segoe UI", 8, "bold"), relief="flat", bd=0, padx=8, pady=4, cursor="hand2",
            highlightthickness=1, highlightbackground="#38bdf8",
            command=self.refresh_phone_hotspot_qr
        )
        self.btn_refresh_phone_hotspot.pack(side="left", padx=(0, 6))
        bind_button_hover(self.btn_refresh_phone_hotspot, normal_bg="#0284c7", hover_bg="#0369a1", normal_fg="#ffffff", hover_fg="#ffffff")

        self.btn_opt2_switch_port = tk.Button(
            opt2_btn_box, text=f"🔀 Port: {self.iphone_portal_port}", bg="#1e293b", fg="#a855f7",
            font=("Segoe UI", 8, "bold"), relief="flat", bd=0, padx=8, pady=4, cursor="hand2",
            highlightthickness=1, highlightbackground="#6b21a8",
            command=self.toggle_portal_port
        )
        self.btn_opt2_switch_port.pack(side="left")
        bind_button_hover(self.btn_opt2_switch_port, normal_bg="#1e293b", hover_bg="#334155", normal_fg="#a855f7", hover_fg="#c084fc")

        # Option 3 Next-Steps Guidance & QR Container
        self.opt2_action_frame = tk.Frame(opt2_card, bg="#0f172a", padx=12, pady=10, highlightthickness=1, highlightbackground="#334155")
        self.opt2_action_frame.pack(fill="x", pady=(4, 0))
        self.active_opt2_portal_url = None
        self.build_opt2_disconnected_view()

        # --- OPTION 4: Native Android Receiver App (Direct Socket Beam 50–95+ MB/s) ---
        self.android_app_card = ttk.Frame(self.mobile_mode_container, style="Card.TFrame", padding=14)
        android_app_card = self.android_app_card

        top_app = tk.Frame(android_app_card, bg="#1e293b")
        top_app.pack(fill="x", pady=(0, 4))
        ttk.Label(top_app, text="🤖 Native Android Receiver App (Direct Socket Beam 50–95+ MB/s)", style="CardHeader.TLabel").pack(side="left")

        ttk.Label(
            android_app_card,
            text="Optional: If your Android device has the AirBeam Receiver APK installed, you can beam directly to the app socket with multi-stream acceleration.",
            style="CardBody.TLabel"
        ).pack(anchor="w", pady=(0, 6))

        # Connection Mode Selector Bar
        mode_frame = tk.Frame(android_app_card, bg="#1e293b")
        mode_frame.pack(fill="x", pady=(4, 4))

        tk.Label(mode_frame, text="Mode:", bg="#1e293b", fg="#94a3b8", font=("Segoe UI", 9, "bold")).pack(side="left", padx=(0, 6))

        self.btn_mode_tablet = tk.Button(
            mode_frame, text="📱 Android Hotspot",
            bg="#0284c7", fg="#ffffff", font=("Segoe UI", 9, "bold"),
            relief="flat", bd=0, padx=10, pady=5, cursor="hand2",
            command=lambda: self.set_connection_mode("TABLET_HOTSPOT")
        )
        self.btn_mode_tablet.pack(side="left", fill="x", expand=True, padx=2)
        bind_button_hover(self.btn_mode_tablet, normal_bg="#0284c7", hover_bg="#0369a1", normal_fg="#ffffff", hover_fg="#ffffff")

        self.btn_mode_laptop = tk.Button(
            mode_frame, text="💻 Laptop Hotspot",
            bg="#334155", fg="#94a3b8", font=("Segoe UI", 9, "bold"),
            relief="flat", bd=0, padx=10, pady=5, cursor="hand2",
            command=lambda: self.set_connection_mode("LAPTOP_HOTSPOT")
        )
        self.btn_mode_laptop.pack(side="left", fill="x", expand=True, padx=2)
        bind_button_hover(self.btn_mode_laptop, normal_bg="#334155", hover_bg="#475569", normal_fg="#94a3b8", hover_fg="#ffffff")

        self.btn_mode_router = tk.Button(
            mode_frame, text="🏠 Home Wi-Fi",
            bg="#334155", fg="#94a3b8", font=("Segoe UI", 9, "bold"),
            relief="flat", bd=0, padx=10, pady=5, cursor="hand2",
            command=lambda: self.set_connection_mode("WIFI_ROUTER")
        )
        self.btn_mode_router.pack(side="left", fill="x", expand=True, padx=2)
        bind_button_hover(self.btn_mode_router, normal_bg="#334155", hover_bg="#475569", normal_fg="#94a3b8", hover_fg="#ffffff")

        self.lbl_mode_desc = tk.Label(
            android_app_card,
            text="📱 Android Hotspot: SSID 'airbeam' | Pass 'airbeam123' (50-95+ MB/s). Use the toggle switch below to connect!",
            bg="#1e293b", fg="#38bdf8", font=("Segoe UI", 9), anchor="w"
        )
        self.lbl_mode_desc.pack(fill="x", pady=(2, 6))

        # Hotspot Interactive Toggle Switch Row
        self.switch_row = tk.Frame(android_app_card, bg="#162032", padx=10, pady=8, highlightthickness=1, highlightbackground="#334155")
        self.switch_row.pack(fill="x", pady=(4, 6))

        tk.Label(
            self.switch_row, text="📶 Connect to 'airbeam' Hotspot",
            bg="#162032", fg="#ffffff", font=("Segoe UI", 10, "bold")
        ).pack(side="left")

        self.lbl_hotspot_toggle_state = tk.Label(
            self.switch_row, text="OFF (Disconnected)",
            bg="#162032", fg="#94a3b8", font=("Segoe UI", 9)
        )
        self.lbl_hotspot_toggle_state.pack(side="left", padx=(10, 0))

        self.hotspot_switch = HotspotToggleSwitch(
            self.switch_row, command=self.on_hotspot_toggle_changed, width=52, height=26, bg="#162032"
        )
        self.hotspot_switch.pack(side="right")

        ip_frame = tk.Frame(android_app_card, bg="#1e293b")
        ip_frame.pack(fill="x", pady=(4, 4))

        tk.Label(ip_frame, text="Target Device IP:", bg="#1e293b", fg="#94a3b8", font=("Segoe UI", 9)).pack(side="left")
        self.entry_ip = tk.Entry(ip_frame, font=("Segoe UI", 10, "bold"), bg="#0f172a", fg="#38bdf8", insertbackground="white", bd=0, highlightthickness=1, highlightbackground="#334155", highlightcolor="#38bdf8")
        self.entry_ip.insert(0, "10.150.131.50")
        self.entry_ip.pack(side="left", padx=8, ipady=4, fill="x", expand=True)

        btn_test = ttk.Button(ip_frame, text="⚡ Ping / Connect", style="Secondary.TButton", command=self.ping_target)
        btn_test.pack(side="left", padx=3)

        self.btn_action_aux = ttk.Button(ip_frame, text="🔍 Detect", style="Secondary.TButton", command=self.manual_detect)
        self.btn_action_aux.pack(side="left", padx=3)

        self.lbl_device_status = ttk.Label(android_app_card, text="📱 Ready: Target Device IP 10.150.131.50", style="StatusSuccess.TLabel")
        self.lbl_device_status.pack(anchor="w", pady=(4, 8))

        # Progress & Actions Row for Android App
        self.progress_bar = ttk.Progressbar(android_app_card, mode="determinate")
        self.progress_bar.pack(fill="x", pady=(0, 8))

        progress_info = tk.Frame(android_app_card, bg="#1e293b")
        progress_info.pack(fill="x", pady=(0, 10))

        self.lbl_progress = tk.Label(progress_info, text="Ready to beam", bg="#1e293b", fg="#94a3b8", font=("Segoe UI", 9))
        self.lbl_progress.pack(side="left")

        self.lbl_speed = tk.Label(progress_info, text="", bg="#1e293b", fg="#38bdf8", font=("Segoe UI", 11, "bold"))
        self.lbl_speed.pack(side="right")

        ctrl_frame = tk.Frame(android_app_card, bg="#1e293b")
        ctrl_frame.pack(fill="x")

        self.btn_send = ttk.Button(ctrl_frame, text="⚡ Beam Files to Android App (Multi-Stream)", style="Accent.TButton", command=self.start_send_thread)
        self.btn_send.pack(side="left", fill="x", expand=True, padx=(0, 6))

        self.btn_pause = ttk.Button(ctrl_frame, text="⏸ Pause", style="Pause.TButton", state="disabled", command=self.toggle_pause)
        self.btn_pause.pack(side="left", padx=4)

        self.btn_cancel = ttk.Button(ctrl_frame, text="⏹ Cancel", style="Cancel.TButton", state="disabled", command=self.cancel_transfer)
        self.btn_cancel.pack(side="left", padx=4)

        self.btn_report = ttk.Button(ctrl_frame, text="📊 Speed Report", style="Secondary.TButton", command=self.generate_speed_report)
        self.btn_report.pack(side="right", padx=(6, 0))

        # --- CARD 5: Files Staged for Mobile & Web Portal ---
        files_card = ttk.Frame(container, style="Card.TFrame", padding=14)
        files_card.pack(fill="x", padx=10, pady=(0, 10))

        top_file_bar = tk.Frame(files_card, bg="#1e293b")
        top_file_bar.pack(fill="x", pady=(0, 8))

        ttk.Label(top_file_bar, text="📁 Files Staged for Mobile & Web Portal", style="CardHeader.TLabel").pack(side="left")

        btn_clipboard = ttk.Button(top_file_bar, text="📋 Send Clipboard", style="Secondary.TButton", command=self.beam_clipboard_to_ios)
        btn_clipboard.pack(side="right", padx=(4, 0))

        btn_add_files = ttk.Button(top_file_bar, text="+ Add Files", style="Primary.TButton", command=self.add_files)
        btn_add_files.pack(side="right", padx=4)

        btn_add_folder = ttk.Button(top_file_bar, text="+ Add Folder", style="Secondary.TButton", command=self.add_folder)
        btn_add_folder.pack(side="right", padx=4)

        btn_remove = ttk.Button(top_file_bar, text="➖ Remove", style="Secondary.TButton", command=self.remove_selected_file)
        btn_remove.pack(side="right", padx=4)

        btn_clear = ttk.Button(top_file_bar, text="Clear", style="Secondary.TButton", command=self.clear_files)
        btn_clear.pack(side="right")

        list_frame = tk.Frame(files_card, bg="#0f172a")
        list_frame.pack(fill="x", expand=True)

        scrollbar = tk.Scrollbar(list_frame)
        scrollbar.pack(side="right", fill="y")

        self.listbox_files = tk.Listbox(
            list_frame,
            height=6,
            bg="#0b1120",
            fg="#f8fafc",
            selectmode=tk.EXTENDED,
            selectbackground="#2563eb",
            selectforeground="#ffffff",
            activestyle="none",
            font=("Segoe UI", 9),
            bd=0,
            highlightthickness=1,
            highlightbackground="#334155",
            highlightcolor="#3b82f6",
            yscrollcommand=scrollbar.set
        )
        self.listbox_files.pack(fill="both", expand=True, padx=4, pady=4)
        scrollbar.config(command=self.listbox_files.yview)

        # Backwards compatibility alias
        self.listbox_ios_files = self.listbox_files

        self.listbox_files.bind("<Delete>", lambda e: (self.remove_selected_file(), "break")[1])
        self.listbox_files.bind("<BackSpace>", lambda e: (self.remove_selected_file(), "break")[1])
        self.listbox_files.bind("<Double-Button-1>", lambda e: self.preview_selected_file(e, self.listbox_files, self.selected_files))
        self.listbox_files.bind("<Control-a>", lambda e: self.select_all_listbox(self.listbox_files))
        self.listbox_files.bind("<Control-A>", lambda e: self.select_all_listbox(self.listbox_files))

        self.register_drop_target(files_card)
        self.register_drop_target(self.listbox_files)

        self.lbl_total_size = tk.Label(
            files_card,
            text="0 files selected (0 B) — Drag & drop files anywhere in window or click '+ Add Files' above",
            bg="#1e293b", fg="#94a3b8", font=("Segoe UI", 9)
        )
        self.lbl_total_size.pack(anchor="w", pady=(6, 0))
        self.lbl_ios_total_size = self.lbl_total_size

        # --- CARD 6: Received Files & Live Web Portal Telemetry ---
        rx_tools_card = ttk.Frame(container, style="Card.TFrame", padding=14)
        rx_tools_card.pack(fill="x", padx=10, pady=(0, 10))

        top_rx_tools = tk.Frame(rx_tools_card, bg="#1e293b")
        top_rx_tools.pack(fill="x", pady=(0, 8))

        ttk.Label(top_rx_tools, text="📥 Received Files & Live Web Portal Telemetry", style="CardHeader.TLabel").pack(side="left")

        chk_ios_auto_open = tk.Checkbutton(
            top_rx_tools,
            text="☑ Auto-open folder on arrival",
            variable=self.auto_open_incoming_var,
            command=self.on_toggle_auto_open_incoming,
            bg="#1e293b", fg="#cbd5e1", selectcolor="#0f172a",
            activebackground="#1e293b", activeforeground="#38bdf8",
            font=("Segoe UI", 9)
        )
        chk_ios_auto_open.pack(side="right")

        rx_btn_bar = tk.Frame(rx_tools_card, bg="#1e293b")
        rx_btn_bar.pack(fill="x", pady=(0, 8))

        btn_open_iphone_rx = ttk.Button(rx_btn_bar, text="📂 Open Received_From_iPhone", style="Primary.TButton", command=self.open_iphone_received_folder)
        btn_open_iphone_rx.pack(side="left", padx=(0, 6))

        btn_open_android_rx = ttk.Button(rx_btn_bar, text="📂 Open Received_From_Android", style="Primary.TButton", command=self.open_android_received_folder)
        btn_open_android_rx.pack(side="left", padx=(0, 6))

        btn_clear_recv = ttk.Button(rx_btn_bar, text="🧹 Clear All Uploads", style="Secondary.TButton", command=self.clear_all_received_folders)
        btn_clear_recv.pack(side="left", padx=(0, 6))

        btn_ref_qr = ttk.Button(rx_btn_bar, text="🔄 Refresh QR", style="Secondary.TButton", command=self.refresh_ios_qr_codes)
        btn_ref_qr.pack(side="left")

        # Live file counts summary
        self.lbl_ios_files_summary = tk.Label(
            rx_tools_card, text="📤 Staged: 0 file(s) (0 B)  •  📥 Received iPhone: 0 file(s) (0 B)  •  📥 Received Android: 0 file(s) (0 B)",
            bg="#1e293b", fg="#38bdf8", font=("Segoe UI", 9), anchor="w"
        )
        self.lbl_ios_files_summary.pack(fill="x", pady=(4, 6))
        rx_tools_card.bind("<Configure>", lambda e: self.lbl_ios_files_summary.config(wraplength=max(200, e.width - 28)))
        self.update_ios_files_summary()

        # Live Speedometer readout
        self.lbl_ios_live_speed = tk.Label(
            rx_tools_card, text=f"⚡ Web Portal Status: Active on Port {self.iphone_portal_port} | Live Speed: 0.0 MB/s",
            bg="#0f172a", fg="#10b981", font=("Segoe UI", 10, "bold"), padx=12, pady=8
        )
        self.lbl_ios_live_speed.pack(fill="x")

        # Live Progress Bar for Incoming Mobile / iOS Shortcut Uploads
        self.ios_upload_progress_bar = ttk.Progressbar(rx_tools_card, mode="determinate")
        self.ios_upload_progress_bar.pack(fill="x", pady=(6, 2))
        self.lbl_ios_upload_progress = tk.Label(
            rx_tools_card, text="⚡ Ready to receive files via iOS Shortcut (Share Sheet) or Web Portal",
            bg="#1e293b", fg="#94a3b8", font=("Segoe UI", 9), anchor="w"
        )
        self.lbl_ios_upload_progress.pack(fill="x", pady=(0, 4))

        # Initialize default placeholder QR codes
        self.reset_ios_qr_placeholders()

        # Activate default Mode (Home Wi-Fi)
        self.select_mobile_connection_mode("HOME_WIFI")

    build_send_tab = build_web_portal_tab
    build_ios_tab = build_web_portal_tab

    def select_mobile_connection_mode(self, mode_id: str):
        self.active_mobile_mode = mode_id
        for card in (getattr(self, "opt3_card", None),
                     getattr(self, "opt1_card", None),
                     getattr(self, "opt2_card", None),
                     getattr(self, "android_app_card", None)):
            if card and card.winfo_exists():
                card.pack_forget()

        pills = {
            "HOME_WIFI": getattr(self, "btn_pill_home", None),
            "WIN_HOTSPOT": getattr(self, "btn_pill_win_hotspot", None),
            "PHONE_HOTSPOT": getattr(self, "btn_pill_phone_hotspot", None),
            "NATIVE_ANDROID": getattr(self, "btn_pill_native_android", None),
        }
        for mid, btn in pills.items():
            if btn and btn.winfo_exists():
                if mid == mode_id:
                    btn.config(bg="#0284c7", fg="#ffffff", highlightthickness=1, highlightbackground="#38bdf8")
                    bind_button_hover(btn, normal_bg="#0284c7", hover_bg="#0369a1", normal_fg="#ffffff", hover_fg="#ffffff")
                else:
                    btn.config(bg="#1e293b", fg="#94a3b8", highlightthickness=1, highlightbackground="#334155")
                    bind_button_hover(btn, normal_bg="#1e293b", hover_bg="#334155", normal_fg="#94a3b8", hover_fg="#ffffff")

        if mode_id == "HOME_WIFI":
            if hasattr(self, "opt3_card") and self.opt3_card.winfo_exists():
                self.opt3_card.pack(fill="x", padx=10, pady=(0, 10))
        elif mode_id == "WIN_HOTSPOT":
            if hasattr(self, "opt1_card") and self.opt1_card.winfo_exists():
                self.opt1_card.pack(fill="x", padx=10, pady=(0, 10))
        elif mode_id == "PHONE_HOTSPOT":
            if hasattr(self, "opt2_card") and self.opt2_card.winfo_exists():
                self.opt2_card.pack(fill="x", padx=10, pady=(0, 10))
        elif mode_id == "NATIVE_ANDROID":
            if hasattr(self, "android_app_card") and self.android_app_card.winfo_exists():
                self.android_app_card.pack(fill="x", padx=10, pady=(0, 10))

    build_send_tab = build_web_portal_tab
    build_ios_tab = build_web_portal_tab

    def set_connection_mode(self, mode):
        self.connection_mode.set(mode)
        active_bg = "#0284c7"
        inactive_bg = "#334155"
        active_fg = "#ffffff"
        inactive_fg = "#94a3b8"

        self.btn_mode_tablet.config(
            bg=active_bg if mode == "TABLET_HOTSPOT" else inactive_bg,
            fg=active_fg if mode == "TABLET_HOTSPOT" else inactive_fg
        )
        self.btn_mode_tablet._cur_bg = active_bg if mode == "TABLET_HOTSPOT" else inactive_bg
        self.btn_mode_tablet._cur_fg = active_fg if mode == "TABLET_HOTSPOT" else inactive_fg

        self.btn_mode_laptop.config(
            bg=active_bg if mode == "LAPTOP_HOTSPOT" else inactive_bg,
            fg=active_fg if mode == "LAPTOP_HOTSPOT" else inactive_fg
        )
        self.btn_mode_laptop._cur_bg = active_bg if mode == "LAPTOP_HOTSPOT" else inactive_bg
        self.btn_mode_laptop._cur_fg = active_fg if mode == "LAPTOP_HOTSPOT" else inactive_fg

        self.btn_mode_router.config(
            bg=active_bg if mode == "WIFI_ROUTER" else inactive_bg,
            fg=active_fg if mode == "WIFI_ROUTER" else inactive_fg
        )
        self.btn_mode_router._cur_bg = active_bg if mode == "WIFI_ROUTER" else inactive_bg
        self.btn_mode_router._cur_fg = active_fg if mode == "WIFI_ROUTER" else inactive_fg

        if mode == "TABLET_HOTSPOT":
            self.lbl_mode_desc.config(
                text="📱 Android Hotspot: Connect PC to Android Wi-Fi. Target: 10.150.131.50",
                fg="#38bdf8"
            )
            self.btn_action_aux.config(text="🔍 Detect", command=self.manual_detect)
            try:
                self.switch_row.pack(fill="x", pady=(4, 6))
            except Exception:
                pass
            current = self.entry_ip.get().strip()
            if not current or current.startswith("Searching") or current.startswith("192.168.137."):
                self.entry_ip.delete(0, tk.END)
                self.entry_ip.insert(0, "10.150.131.50")
            self.lbl_device_status.config(
                text="📱 Android Hotspot mode. Use the toggle switch above to connect.",
                style="StatusPending.TLabel"
            )

        elif mode == "LAPTOP_HOTSPOT":
            self.lbl_mode_desc.config(
                text="💻 Laptop Hotspot: PC creates 5 GHz 'joe' hotspot and connects Android automatically.",
                fg="#a78bfa"
            )
            self.btn_action_aux.config(text="⚡ Start Hotspot", command=lambda: self.trigger_hotspot_handover("5GHz"))
            try:
                self.switch_row.pack_forget()
            except Exception:
                pass
            if self.tablet_router_ip:
                self.trigger_hotspot_handover("5GHz")
            else:
                self.lbl_device_status.config(
                    text="Searching local network to initiate Windows Hotspot handover...",
                    style="StatusPending.TLabel"
                )

        elif mode == "WIFI_ROUTER":
            self.lbl_mode_desc.config(
                text="🏠 Home Wi-Fi: Both devices remain on local Wi-Fi router network.",
                fg="#94a3b8"
            )
            self.btn_action_aux.config(text="🔍 Scan Wi-Fi", command=self.manual_detect)
            try:
                self.switch_row.pack_forget()
            except Exception:
                pass
            target_ip = self.tablet_router_ip or "10.150.131.50"
            self.entry_ip.delete(0, tk.END)
            self.entry_ip.insert(0, target_ip)
            self.lbl_device_status.config(
                text=f"Ready on Home Wi-Fi: Android IP {target_ip}",
                style="StatusSuccess.TLabel"
            )

    def manual_detect(self):
        mode = self.connection_mode.get()
        if mode == "TABLET_HOTSPOT":
            self.lbl_device_status.config(text="Probing Android (10.150.131.50)...", style="StatusPending.TLabel")
        elif mode == "LAPTOP_HOTSPOT":
            self.trigger_hotspot_handover("5GHz")
        else:
            self.lbl_device_status.config(text="Broadcasting discovery on home Wi-Fi...", style="StatusPending.TLabel")
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            sock.sendto(b"AIRBEAM_DISCOVER", ("255.255.255.255", UDP_PORT))
            sock.sendto(b"AIRBEAM_DISCOVER", ("192.168.43.1", UDP_PORT))
            sock.sendto(b"AIRBEAM_DISCOVER", ("192.168.43.255", UDP_PORT))
        except Exception:
            pass
        finally:
            sock.close()

    def on_tablet_hotspot_ready(self, model, ip):
        self.hotspot_state = "CONNECTED"
        self.current_handover_band = "5GHz (Android)"
        self.entry_ip.delete(0, tk.END)
        self.entry_ip.insert(0, ip)
        self.lbl_device_status.config(
            text=f"🚀 Android 5 GHz Hotspot: {model} ({ip}) — 50-95+ MB/s Active!",
            style="StatusHotspot.TLabel"
        )

    # =========================================================================
    # TAB: PC TO PC (50-100+ MB/s Ultra-Speed Transfer)
    # =========================================================================
    def build_pc_tab(self, parent):
        scroll_frame = ScrollableFrame(parent, bg="#0f172a")
        scroll_frame.pack(fill="both", expand=True)
        container = scroll_frame.scrollable_window

        # 1. Header & Live PC Receiver Status Card
        header_card = ttk.Frame(container, style="Card.TFrame", padding=14)
        header_card.pack(fill="x", padx=10, pady=(6, 10))

        top_row = tk.Frame(header_card, bg="#1e293b")
        top_row.pack(fill="x")
        ttk.Label(top_row, text="💻 PC to PC Ultra-Speed Wireless Transfer (50–100+ MB/s)", style="CardHeader.TLabel").pack(side="left")

        self.lbl_pc_rx_badge = tk.Label(
            top_row, text="🟢 PC Receiver Active | Port 7777",
            bg="#064e3b", fg="#34d399", font=("Segoe UI", 9, "bold"), padx=8, pady=2
        )
        self.lbl_pc_rx_badge.pack(side="right")

        ttk.Label(
            header_card,
            text=f"Direct peer-to-peer wireless transfer between Windows PCs. This PC: '{socket.gethostname()}' (Local IP: {self.local_ip})",
            style="CardBody.TLabel"
        ).pack(anchor="w", pady=(4, 8))

        rx_action_bar = tk.Frame(header_card, bg="#1e293b")
        rx_action_bar.pack(fill="x")

        self.lbl_pc_received_summary = tk.Label(
            rx_action_bar, text="📥 Received from PC: 0 file(s) (0 B)",
            bg="#1e293b", fg="#38bdf8", font=("Segoe UI", 9, "bold")
        )
        self.lbl_pc_received_summary.pack(side="left")

        btn_clear_pc_rx = ttk.Button(rx_action_bar, text="🧹 Clear Received PC Files", style="Secondary.TButton", command=self.clear_pc_received_folder)
        btn_clear_pc_rx.pack(side="right", padx=(4, 0))

        btn_open_pc_rx = ttk.Button(rx_action_bar, text="📂 Open Received_From_PC Folder", style="Primary.TButton", command=self.open_pc_received_folder)
        btn_open_pc_rx.pack(side="right")

        # Real-time incoming transfers display
        self.pc_incoming_card = tk.Frame(header_card, bg="#0f172a", padx=10, pady=8, highlightthickness=1, highlightbackground="#334155")
        self.pc_incoming_card.pack(fill="x", pady=(10, 0))

        rx_info_row = tk.Frame(self.pc_incoming_card, bg="#0f172a")
        rx_info_row.pack(fill="x")

        self.lbl_pc_incoming_title = tk.Label(
            rx_info_row, text="📥 Incoming Transfers: Idle (Ready to receive on Port 7777)",
            bg="#0f172a", fg="#94a3b8", font=("Segoe UI", 9, "bold")
        )
        self.lbl_pc_incoming_title.pack(side="left")

        self.lbl_pc_incoming_spd = tk.Label(
            rx_info_row, text="", bg="#0f172a", fg="#10b981", font=("Segoe UI", 9, "bold")
        )
        self.lbl_pc_incoming_spd.pack(side="right")

        self.pc_incoming_bar = ttk.Progressbar(self.pc_incoming_card, mode="determinate")
        self.pc_incoming_bar.pack(fill="x", pady=(6, 0))

        # 2. Connection Mode Selector (Home Wi-Fi vs. Windows 5 GHz Hotspot)
        mode_card = ttk.Frame(container, style="Card.TFrame", padding=12)
        mode_card.pack(fill="x", padx=10, pady=(0, 10))

        top_mode_row = tk.Frame(mode_card, bg="#1e293b")
        top_mode_row.pack(fill="x", pady=(0, 6))

        tk.Label(top_mode_row, text="Mode:", bg="#1e293b", fg="#94a3b8", font=("Segoe UI", 9, "bold")).pack(side="left", padx=(0, 8))

        self.btn_pc_mode_wifi = tk.Button(
            top_mode_row, text="🏠 Home / Office Wi-Fi",
            bg="#0284c7", fg="#ffffff", font=("Segoe UI", 9, "bold"),
            relief="flat", bd=0, padx=12, pady=5, cursor="hand2",
            command=lambda: self.set_pc_connection_mode("HOME_WIFI")
        )
        self.btn_pc_mode_wifi.pack(side="left", fill="x", expand=True, padx=3)
        bind_button_hover(self.btn_pc_mode_wifi, normal_bg="#0284c7", hover_bg="#0369a1", normal_fg="#ffffff", hover_fg="#ffffff")

        self.btn_pc_mode_hotspot = tk.Button(
            top_mode_row, text="💻 Windows 5 GHz Hotspot (Router-Bypass 50–100+ MB/s)",
            bg="#334155", fg="#94a3b8", font=("Segoe UI", 9, "bold"),
            relief="flat", bd=0, padx=12, pady=5, cursor="hand2",
            command=lambda: self.set_pc_connection_mode("WINDOWS_HOTSPOT")
        )
        self.btn_pc_mode_hotspot.pack(side="left", fill="x", expand=True, padx=3)
        bind_button_hover(self.btn_pc_mode_hotspot, normal_bg="#334155", hover_bg="#475569", normal_fg="#94a3b8", hover_fg="#ffffff")

        # Panel A: Home Wi-Fi Mode Information
        self.pc_wifi_mode_panel = tk.Frame(mode_card, bg="#0f172a", padx=10, pady=8, highlightthickness=1, highlightbackground="#334155")
        self.pc_wifi_mode_panel.pack(fill="x", pady=(6, 0))

        cur_wifi = get_current_wifi_profile() or "Home Wi-Fi Router"
        self.lbl_pc_wifi_info = tk.Label(
            self.pc_wifi_mode_panel,
            text=f"🏠 Mode: Home / Office Wi-Fi Router  •  Network: '{cur_wifi}'  •  Local IP: {self.local_ip}\nZero setup! Both PCs must be connected to the same Wi-Fi router. AirBeam auto-discovers nearby PCs below.",
            bg="#0f172a", fg="#38bdf8", font=("Segoe UI", 8), justify="left", anchor="w"
        )
        self.lbl_pc_wifi_info.pack(fill="x")

        # Panel B: Windows 5 GHz Hotspot Controls
        self.pc_hotspot_mode_panel = tk.Frame(mode_card, bg="#0f172a", padx=10, pady=8, highlightthickness=1, highlightbackground="#10b981")

        ht_top = tk.Frame(self.pc_hotspot_mode_panel, bg="#0f172a")
        ht_top.pack(fill="x", pady=(0, 6))

        tk.Label(ht_top, text="💻 Windows 5 GHz Mobile Hotspot (Router-Bypass):", bg="#0f172a", fg="#10b981", font=("Segoe UI", 9, "bold")).pack(side="left")

        sw_frame = tk.Frame(ht_top, bg="#0f172a")
        sw_frame.pack(side="right")
        self.pc_hotspot_switch = HotspotToggleSwitch(
            sw_frame, command=self.toggle_windows_hotspot_for_pc,
            width=54, height=26, bg="#0f172a"
        )
        self.pc_hotspot_switch.pack(side="right")

        self.lbl_pc_hotspot_state = tk.Label(
            self.pc_hotspot_mode_panel, text="OFF (Click switch to enable Windows 5 GHz Hotspot)",
            bg="#0f172a", fg="#94a3b8", font=("Segoe UI", 9, "bold")
        )
        self.lbl_pc_hotspot_state.pack(anchor="w", pady=(0, 4))

        self.pc_hotspot_creds_box = tk.Frame(self.pc_hotspot_mode_panel, bg="#162032", padx=8, pady=6, highlightthickness=1, highlightbackground="#334155")
        self.pc_hotspot_creds_box.pack(fill="x", pady=(0, 6))

        self.lbl_pc_hotspot_creds = tk.Label(
            self.pc_hotspot_creds_box,
            text="Turn ON switch above to start 5 GHz Hotspot. Once active, connect the second PC to this hotspot to saturate 50–100+ MB/s!",
            bg="#162032", fg="#94a3b8", font=("Segoe UI", 8), justify="left", anchor="w"
        )
        self.lbl_pc_hotspot_creds.pack(fill="x")

        ht_mid = tk.Frame(self.pc_hotspot_mode_panel, bg="#0f172a")
        ht_mid.pack(fill="x", pady=(2, 0))

        ht_btns = tk.Frame(ht_mid, bg="#0f172a")
        ht_btns.pack(side="left", fill="x", expand=True)

        self.btn_copy_pc_hotspot_url = ttk.Button(ht_btns, text="📋 Copy Hotspot Web URL", style="Primary.TButton", command=self.copy_pc_hotspot_url)
        self.btn_copy_pc_hotspot_url.pack(side="left", padx=(0, 4))

        self.btn_fix_firewall_pc = ttk.Button(ht_btns, text="🛡️ Fix Firewall", style="Secondary.TButton", command=self.launch_firewall_fix)
        self.btn_fix_firewall_pc.pack(side="left", padx=4)

        qr_ht_frame = tk.Frame(ht_mid, bg="#0f172a")
        qr_ht_frame.pack(side="right")

        # QR 1: Wi-Fi Hotspot Auto-Join
        box_qr_wifi = tk.Frame(qr_ht_frame, bg="#162032", padx=6, pady=4, highlightthickness=1, highlightbackground="#334155")
        box_qr_wifi.pack(side="left", padx=4)
        tk.Label(box_qr_wifi, text="📶 Connect Wi-Fi", bg="#162032", fg="#38bdf8", font=("Segoe UI", 8, "bold")).pack()
        self.qr_pc_hotspot_wifi_label = tk.Label(box_qr_wifi, bg="#162032", cursor="hand2")
        self.qr_pc_hotspot_wifi_label.pack(pady=2)
        self.qr_pc_hotspot_wifi_label.bind("<Button-1>", lambda e: self.show_qr_zoom_modal(getattr(self, "active_pc_hotspot_wifi_str", "") or "WIFI:T:WPA;S:airbeam;P:airbeam123;;", "PC Hotspot Wi-Fi Auto-Join QR"))
        lbl_zoom_pc_w = tk.Label(box_qr_wifi, text="🔍 Click to enlarge", bg="#162032", fg="#38bdf8", font=("Segoe UI", 7, "bold"), cursor="hand2")
        lbl_zoom_pc_w.pack()
        lbl_zoom_pc_w.bind("<Button-1>", lambda e: self.show_qr_zoom_modal(getattr(self, "active_pc_hotspot_wifi_str", "") or "WIFI:T:WPA;S:airbeam;P:airbeam123;;", "PC Hotspot Wi-Fi Auto-Join QR"))

        # QR 2: Web Portal Link
        box_qr_portal = tk.Frame(qr_ht_frame, bg="#162032", padx=6, pady=4, highlightthickness=1, highlightbackground="#334155")
        box_qr_portal.pack(side="left", padx=4)
        tk.Label(box_qr_portal, text="🌐 Open Web Portal", bg="#162032", fg="#10b981", font=("Segoe UI", 8, "bold")).pack()
        self.qr_pc_hotspot_portal_label = tk.Label(box_qr_portal, bg="#162032", cursor="hand2")
        self.qr_pc_hotspot_portal_label.pack(pady=2)
        self.qr_pc_hotspot_portal_label.bind("<Button-1>", lambda e: self.show_qr_zoom_modal(getattr(self, "active_pc_hotspot_portal_url", "") or self.get_universal_portal_url(), "PC Hotspot Web Portal QR"))
        lbl_zoom_pc_p = tk.Label(box_qr_portal, text="🔍 Click to enlarge", bg="#162032", fg="#38bdf8", font=("Segoe UI", 7, "bold"), cursor="hand2")
        lbl_zoom_pc_p.pack()
        lbl_zoom_pc_p.bind("<Button-1>", lambda e: self.show_qr_zoom_modal(getattr(self, "active_pc_hotspot_portal_url", "") or self.get_universal_portal_url(), "PC Hotspot Web Portal QR"))

        self.reset_pc_hotspot_qr_placeholders()

        # 3. Target PC & Discovery Card
        target_card = ttk.Frame(container, style="Card.TFrame", padding=14)
        target_card.pack(fill="x", padx=10, pady=(0, 10))

        top_target = tk.Frame(target_card, bg="#1e293b")
        top_target.pack(fill="x", pady=(0, 4))
        ttk.Label(top_target, text="🎯 Target PC (AirBeam-to-AirBeam)", style="CardHeader.TLabel").pack(side="left")

        btn_rescan_pcs = ttk.Button(top_target, text="🔄 Scan for PCs", style="Secondary.TButton", command=self.scan_for_nearby_pcs)
        btn_rescan_pcs.pack(side="right")

        disc_frame = tk.Frame(target_card, bg="#1e293b")
        disc_frame.pack(fill="x", pady=(6, 8))

        tk.Label(disc_frame, text="Discovered AirBeam PCs on Network:", bg="#1e293b", fg="#94a3b8", font=("Segoe UI", 9, "bold")).pack(anchor="w")

        self.pc_discovered_chips_frame = tk.Frame(disc_frame, bg="#1e293b")
        self.pc_discovered_chips_frame.pack(fill="x", pady=(4, 0))

        self.lbl_no_discovered_pcs = tk.Label(
            self.pc_discovered_chips_frame,
            text="🔍 Listening for nearby AirBeam PCs... (Open AirBeam on the other PC to auto-connect)",
            bg="#1e293b", fg="#64748b", font=("Segoe UI", 9, "italic")
        )
        self.lbl_no_discovered_pcs.pack(anchor="w")

        manual_ip_row = tk.Frame(target_card, bg="#1e293b")
        manual_ip_row.pack(fill="x", pady=(4, 0))

        tk.Label(manual_ip_row, text="Target PC IP:", bg="#1e293b", fg="#94a3b8", font=("Segoe UI", 9, "bold")).pack(side="left", padx=(0, 6))

        self.entry_pc_ip = tk.Entry(
            manual_ip_row, textvariable=self.target_pc_ip,
            font=("Consolas", 10, "bold"), bg="#0f172a", fg="#38bdf8",
            insertbackground="#38bdf8", bd=0, highlightthickness=1,
            highlightbackground="#334155", highlightcolor="#38bdf8", width=22
        )
        self.entry_pc_ip.pack(side="left", padx=(0, 8), ipady=3)

        btn_ping_pc = ttk.Button(manual_ip_row, text="⚡ Ping / Test Connection", style="Secondary.TButton", command=self.ping_target_pc)
        btn_ping_pc.pack(side="left")

        self.lbl_pc_ping_result = tk.Label(manual_ip_row, text="", bg="#1e293b", fg="#10b981", font=("Segoe UI", 9))
        self.lbl_pc_ping_result.pack(side="left", padx=(8, 0))

        # 3. File Queue & Beaming Card
        send_card = ttk.Frame(container, style="Card.TFrame", padding=14)
        send_card.pack(fill="x", padx=10, pady=(0, 10))

        top_send_bar = tk.Frame(send_card, bg="#1e293b")
        top_send_bar.pack(fill="x", pady=(0, 8))

        ttk.Label(top_send_bar, text="📁 Files to Beam to PC", style="CardHeader.TLabel").pack(side="left")

        btn_add_pc_files = ttk.Button(top_send_bar, text="+ Add Files", style="Primary.TButton", command=self.add_pc_files)
        btn_add_pc_files.pack(side="right", padx=4)

        btn_add_pc_folder = ttk.Button(top_send_bar, text="+ Add Folder", style="Secondary.TButton", command=self.add_pc_folder)
        btn_add_pc_folder.pack(side="right", padx=4)

        btn_remove_pc = ttk.Button(top_send_bar, text="➖ Remove", style="Secondary.TButton", command=self.remove_selected_pc_file)
        btn_remove_pc.pack(side="right", padx=4)

        btn_clear_pc_files = ttk.Button(top_send_bar, text="Clear", style="Secondary.TButton", command=self.clear_pc_files)
        btn_clear_pc_files.pack(side="right")

        pc_list_frame = tk.Frame(send_card, bg="#0f172a")
        pc_list_frame.pack(fill="x", expand=True)

        pc_scrollbar = tk.Scrollbar(pc_list_frame)
        pc_scrollbar.pack(side="right", fill="y")

        self.listbox_pc_files = tk.Listbox(
            pc_list_frame, height=5, bg="#0b1120", fg="#f8fafc",
            selectmode=tk.EXTENDED,
            selectbackground="#2563eb", selectforeground="#ffffff",
            activestyle="none",
            font=("Segoe UI", 9), bd=0,
            highlightthickness=1, highlightbackground="#334155",
            highlightcolor="#3b82f6",
            yscrollcommand=pc_scrollbar.set
        )
        self.listbox_pc_files.pack(fill="both", expand=True, padx=4, pady=4)
        pc_scrollbar.config(command=self.listbox_pc_files.yview)

        self.listbox_pc_files.bind("<Delete>", lambda e: (self.remove_selected_pc_file(), "break")[1])
        self.listbox_pc_files.bind("<BackSpace>", lambda e: (self.remove_selected_pc_file(), "break")[1])
        self.listbox_pc_files.bind("<Double-Button-1>", lambda e: self.preview_selected_file(e, self.listbox_pc_files, self.pc_selected_files))
        self.listbox_pc_files.bind("<Control-a>", lambda e: self.select_all_listbox(self.listbox_pc_files))
        self.listbox_pc_files.bind("<Control-A>", lambda e: self.select_all_listbox(self.listbox_pc_files))

        self.register_drop_target(send_card)
        self.register_drop_target(self.listbox_pc_files)

        self.lbl_pc_total_size = tk.Label(
            send_card,
            text="0 file(s) selected (0 B) — Drag & drop files anywhere in window or click '+ Add Files' above",
            bg="#1e293b", fg="#94a3b8", font=("Segoe UI", 9)
        )
        self.lbl_pc_total_size.pack(anchor="w", pady=(6, 8))

        # Progress & Controls
        self.pc_progress_bar = ttk.Progressbar(send_card, mode="determinate")
        self.pc_progress_bar.pack(fill="x", pady=(0, 8))

        pc_prog_info = tk.Frame(send_card, bg="#1e293b")
        pc_prog_info.pack(fill="x", pady=(0, 10))

        self.lbl_pc_progress = tk.Label(pc_prog_info, text="Ready to beam to PC", bg="#1e293b", fg="#94a3b8", font=("Segoe UI", 9))
        self.lbl_pc_progress.pack(side="left")

        self.lbl_pc_speed = tk.Label(pc_prog_info, text="", bg="#1e293b", fg="#38bdf8", font=("Segoe UI", 11, "bold"))
        self.lbl_pc_speed.pack(side="right")

        pc_ctrl_frame = tk.Frame(send_card, bg="#1e293b")
        pc_ctrl_frame.pack(fill="x")

        self.btn_send_pc = ttk.Button(pc_ctrl_frame, text="⚡ Beam Files to PC (50-100+ MB/s)", style="Accent.TButton", command=self.start_pc_send_thread)
        self.btn_send_pc.pack(side="left", fill="x", expand=True, padx=(0, 6))

        self.btn_pause_pc = ttk.Button(pc_ctrl_frame, text="⏸ Pause", style="Pause.TButton", state="disabled", command=self.toggle_pc_pause)
        self.btn_pause_pc.pack(side="left", padx=4)

        self.btn_cancel_pc = ttk.Button(pc_ctrl_frame, text="⏹ Cancel", style="Cancel.TButton", state="disabled", command=self.cancel_pc_transfer)
        self.btn_cancel_pc.pack(side="left", padx=4)

        # 4. Received Files History Card
        self.pc_history_card = ttk.Frame(container, style="Card.TFrame", padding=14)
        self.pc_history_card.pack(fill="x", padx=10, pady=(0, 10))

        hist_top = tk.Frame(self.pc_history_card, bg="#1e293b")
        hist_top.pack(fill="x", pady=(0, 6))
        ttk.Label(hist_top, text="📥 Received PC Files History", style="CardHeader.TLabel").pack(side="left")

        chk_pc_auto_open = tk.Checkbutton(
            hist_top,
            text="☑ Auto-open folder when files arrive",
            variable=self.auto_open_incoming_var,
            command=self.on_toggle_auto_open_incoming,
            bg="#1e293b", fg="#cbd5e1", selectcolor="#0f172a",
            activebackground="#1e293b", activeforeground="#38bdf8",
            font=("Segoe UI", 9)
        )
        chk_pc_auto_open.pack(side="right", padx=(6, 0))

        ttk.Label(hist_top, text="(Double-click to open)", style="CardBody.TLabel").pack(side="right", padx=(0, 4))

        hist_list_frame = tk.Frame(self.pc_history_card, bg="#0f172a")
        hist_list_frame.pack(fill="x", expand=True)

        hist_scroll = tk.Scrollbar(hist_list_frame)
        hist_scroll.pack(side="right", fill="y")

        self.listbox_pc_history = tk.Listbox(
            hist_list_frame, height=4, bg="#0b1120", fg="#f8fafc",
            selectbackground="#0284c7", selectforeground="#ffffff",
            activestyle="none",
            font=("Segoe UI", 9), bd=0,
            highlightthickness=1, highlightbackground="#334155",
            highlightcolor="#38bdf8",
            yscrollcommand=hist_scroll.set
        )
        self.listbox_pc_history.pack(fill="both", expand=True, padx=4, pady=4)
        hist_scroll.config(command=self.listbox_pc_history.yview)
        self.listbox_pc_history.bind("<Double-Button-1>", lambda e: self.open_selected_pc_received_file())

        # 5. Zero-Install Web Mode Card (For PCs Without AirBeam)
        web_card = ttk.Frame(container, style="Card.TFrame", padding=14)
        web_card.pack(fill="x", padx=10, pady=(0, 14))

        top_web = tk.Frame(web_card, bg="#1e293b")
        top_web.pack(fill="x", pady=(0, 4))
        ttk.Label(top_web, text="🌐 Zero-Install Web Mode (For PCs Without AirBeam)", style="CardHeader.TLabel").pack(side="left")

        ttk.Label(
            web_card,
            text="If the second PC doesn't have AirBeam installed yet, open this URL in Chrome, Edge, or Firefox on that PC to drag-and-drop send or download files at full Wi-Fi speed:",
            style="CardBody.TLabel"
        ).pack(anchor="w", pady=(2, 8))

        web_mid_row = tk.Frame(web_card, bg="#1e293b")
        web_mid_row.pack(fill="x")

        left_web_box = tk.Frame(web_mid_row, bg="#1e293b")
        left_web_box.pack(side="left", fill="x", expand=True, padx=(0, 10))

        web_url = self.get_universal_portal_url()
        self.lbl_pc_web_url = tk.Label(
            left_web_box, text=f"🌐 Web Portal: {web_url}",
            bg="#0f172a", fg="#38bdf8", font=("Consolas", 10, "bold"),
            padx=10, pady=8, highlightthickness=1, highlightbackground="#334155"
        )
        self.lbl_pc_web_url.pack(fill="x", pady=(0, 8))

        web_btn_row = tk.Frame(left_web_box, bg="#1e293b")
        web_btn_row.pack(fill="x")

        self.btn_copy_pc_web_url = ttk.Button(web_btn_row, text="📋 Copy Web Link", style="Primary.TButton", command=self.copy_pc_web_url)
        self.btn_copy_pc_web_url.pack(side="left", padx=(0, 4))

        self.btn_open_pc_web = ttk.Button(web_btn_row, text="🌐 Open Browser", style="Secondary.TButton", command=self.open_pc_web_browser)
        self.btn_open_pc_web.pack(side="left", padx=4)

        self.btn_share_installer = ttk.Button(web_btn_row, text="💾 Share Setup (.exe)", style="Secondary.TButton", command=self.open_setup_folder_to_share)
        self.btn_share_installer.pack(side="left", padx=4)

        img_qr = self.generate_qr_image(web_url, box_size=3, border=2)
        qr_card = tk.Frame(web_mid_row, bg="#0f172a", padx=8, pady=6, highlightthickness=1, highlightbackground="#334155")
        qr_card.pack(side="right")
        tk.Label(qr_card, text="🌐 Web Portal Link", bg="#0f172a", fg="#38bdf8", font=("Segoe UI", 8, "bold")).pack()
        self.qr_pc_web_label = tk.Label(qr_card, bg="#0f172a", cursor="hand2")
        self.qr_pc_web_label.pack(pady=2)
        self.qr_pc_web_label.bind("<Button-1>", lambda e: self.show_qr_zoom_modal(self.get_universal_portal_url(), "PC Web Portal QR"))
        lbl_zoom_pc_web = tk.Label(qr_card, text="🔍 Click to enlarge", bg="#0f172a", fg="#38bdf8", font=("Segoe UI", 7, "bold"), cursor="hand2")
        lbl_zoom_pc_web.pack()
        lbl_zoom_pc_web.bind("<Button-1>", lambda e: self.show_qr_zoom_modal(self.get_universal_portal_url(), "PC Web Portal QR"))
        tk.Label(qr_card, text="Scan with 2nd PC camera or phone", bg="#0f172a", fg="#64748b", font=("Segoe UI", 7)).pack()
        if img_qr:
            self.qr_pc_web_label.config(image=img_qr)
            self.qr_pc_web_label.image = img_qr

        self.update_pc_received_summary()

    def add_pc_files(self):
        files = filedialog.askopenfilenames(title="Select files to beam to PC")
        if files:
            for f in files:
                if f not in self.pc_selected_files:
                    self.pc_selected_files.append(f)
            self.update_pc_file_listbox()

    def add_pc_folder(self):
        folder = filedialog.askdirectory(title="Select folder to beam to PC")
        if folder:
            self._stage_folder_async(folder, target="pc")

    def clear_pc_files(self):
        old_files = list(self.pc_selected_files)
        self.pc_selected_files.clear()
        self.update_pc_file_listbox()
        for f in old_files:
            self.cleanup_temp_zip(f)

    def update_pc_file_listbox(self):
        if hasattr(self, "listbox_pc_files") and self.listbox_pc_files.winfo_exists():
            self.listbox_pc_files.delete(0, tk.END)
        total_bytes = 0
        if not self.pc_selected_files:
            empty_msg = "   📂  No files staged yet. Drag & drop files or folders here, or click '+ Add Files' above"
            if hasattr(self, "listbox_pc_files") and self.listbox_pc_files.winfo_exists():
                self.listbox_pc_files.config(fg="#64748B")
                self.listbox_pc_files.insert(tk.END, empty_msg)
                try:
                    self.listbox_pc_files.itemconfig(0, fg="#64748B")
                except Exception:
                    pass
        else:
            if hasattr(self, "listbox_pc_files") and self.listbox_pc_files.winfo_exists():
                self.listbox_pc_files.config(fg="#F8FAFC")
            for f in self.pc_selected_files:
                if os.path.exists(f):
                    sz = os.path.getsize(f)
                    total_bytes += sz
                    if hasattr(self, "listbox_pc_files") and self.listbox_pc_files.winfo_exists():
                        self.listbox_pc_files.insert(tk.END, format_file_list_entry(f, sz))
        count = len(self.pc_selected_files)
        size_str = format_bytes(total_bytes)
        if hasattr(self, "lbl_pc_total_size") and self.lbl_pc_total_size.winfo_exists():
            self.lbl_pc_total_size.config(
                text=f"{count} file(s) selected ({size_str}) — Drag & drop files anywhere in window or click '+ Add Files' above"
            )

    refresh_pc_file_list = update_pc_file_listbox

    def start_pc_send_thread(self):
        target = self.target_pc_ip.get().strip()
        if not target:
            messagebox.showwarning("Target PC Required", "Please enter the Target PC IP or click one of the discovered PCs above!")
            return
        if not self.pc_selected_files:
            messagebox.showwarning("No Files", "Please select one or more files to beam to the target PC!")
            return
        if self.is_pc_sending:
            return

        self.is_pc_sending = True
        self.pc_pause_event.set()
        self.pc_cancel_event.clear()

        self.btn_send_pc.config(state="disabled", text="Beaming to PC (50-100+ MB/s)...")
        self.btn_pause_pc.config(state="normal", text="⏸ Pause")
        self.btn_cancel_pc.config(state="normal")

        engine = HighSpeedTransferEngine(
            target, self.pc_selected_files,
            self.on_pc_transfer_progress,
            self.on_pc_transfer_complete,
            self.pc_pause_event,
            self.pc_cancel_event
        )
        def pc_runner():
            try:
                engine.execute()
            except Exception as ex:
                log_error_to_file("PC_SEND_ERROR", traceback.format_exc())
                self.on_pc_transfer_complete(len(self.pc_selected_files), 1, [str(ex)], 0, 0.0, 0.0, 0.0)
        threading.Thread(target=pc_runner, daemon=True).start()

    def toggle_pc_pause(self):
        if self.pc_pause_event.is_set():
            self.pc_pause_event.clear()
            self.btn_pause_pc.config(text="▶ Resume")
            self.lbl_pc_speed.config(text="⏸ Transfer Paused")
        else:
            self.pc_pause_event.set()
            self.btn_pause_pc.config(text="⏸ Pause")

    def cancel_pc_transfer(self):
        if messagebox.askyesno("Cancel Transfer", "Are you sure you want to cancel beaming files to the target PC?"):
            self.pc_cancel_event.set()
            self.btn_pause_pc.config(state="disabled")
            self.btn_cancel_pc.config(state="disabled")
            self.lbl_pc_progress.config(text="Cancelling transfer...")

    def on_pc_transfer_progress(self, file_idx, total_files, filename, pct, cur_spd, avg_spd=0.0, eta_sec=0):
        if cur_spd > 0:
            self.pc_last_valid_speed = cur_spd
            live_str = format_speed_with_mbps(cur_spd)
        elif getattr(self, "pc_last_valid_speed", 0) > 0:
            live_str = format_speed_with_mbps(self.pc_last_valid_speed)
        else:
            live_str = "0.0 MB/s (0 Mbps)"

        avg_str = format_speed(avg_spd)
        eta_str = format_eta(eta_sec)
        spd_display = f"⚡ {live_str}  |  Avg: {avg_str}  |  ETA: {eta_str}"

        self.after(0, lambda: (
            self.lbl_pc_progress.config(text=f"Sending {file_idx}/{total_files}: {filename} ({pct}%)"),
            self.pc_progress_bar.config(value=pct),
            self.lbl_pc_speed.config(text=spd_display)
        ))

    def on_pc_transfer_complete(self, total, error_count, errors, total_bytes=0, duration=0.0, avg_spd=0.0, peak_spd=0.0):
        self.is_pc_sending = False
        avg_str = format_speed_with_mbps(avg_spd)
        peak_str = format_speed(peak_spd)
        final_summary = f"⚡ Completed: Avg {avg_str} | Peak {peak_str}" if avg_spd > 0 else "⚡ Completed"

        def update_ui():
            self.btn_send_pc.config(state="normal", text="⚡ Beam Files to PC (50-100+ MB/s)")
            self.btn_pause_pc.config(state="disabled", text="⏸ Pause")
            self.btn_cancel_pc.config(state="disabled")
            self.lbl_pc_speed.config(text=final_summary)
            self.pc_progress_bar.config(value=100)
            if error_count == 0:
                messagebox.showinfo("PC Transfer Complete", f"Successfully beamed {total} file(s) ({format_bytes(total_bytes)})\nin {duration:.1f}s at {avg_str}!")
            else:
                messagebox.showwarning("Transfer Issues", f"Beamed with {error_count} error(s):\n" + "\n".join(errors[:4]))
        self.after(0, update_ui)

    def scan_for_nearby_pcs(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        my_host = socket.gethostname()
        msg = f"AIRBEAM_PC_PING|{self.session_node_id}|{my_host}|{self.local_ip}".encode("utf-8")
        try:
            sock.sendto(msg, ("255.255.255.255", UDP_PORT))
            sock.sendto(msg, ("192.168.137.255", UDP_PORT))
            if self.local_ip and "." in self.local_ip:
                subnet_bcast = self.local_ip.rsplit(".", 1)[0] + ".255"
                sock.sendto(msg, (subnet_bcast, UDP_PORT))
        except Exception:
            pass
        sock.close()

        # Check connected hotspot clients
        try:
            hotspot_clients = get_connected_hotspot_client_ips()
            now = time.time()
            all_local = get_all_local_ips()
            all_local.add(self.local_ip)
            for hip in hotspot_clients:
                if hip not in all_local and not hip.startswith("127."):
                    self.discovered_pcs[hip] = {
                        "hostname": f"AirBeam Peer ({hip})",
                        "ip": hip,
                        "time": now
                    }
                    if not self.target_pc_ip.get().strip():
                        self.target_pc_ip.set(hip)
        except Exception:
            pass

        now = time.time()
        self.discovered_pcs = {k: v for k, v in self.discovered_pcs.items() if (now - v["time"]) < 30.0}
        self.update_discovered_pcs_ui()

    def update_discovered_pcs_ui(self):
        if not hasattr(self, "pc_discovered_chips_frame"):
            return
        for w in self.pc_discovered_chips_frame.winfo_children():
            w.destroy()

        if not self.discovered_pcs:
            lbl = tk.Label(
                self.pc_discovered_chips_frame,
                text="🔍 Listening for nearby AirBeam PCs... (Open AirBeam on the other PC to auto-connect)",
                bg="#1e293b", fg="#64748b", font=("Segoe UI", 9, "italic")
            )
            lbl.pack(anchor="w")
            return

        for ip, info in list(self.discovered_pcs.items()):
            hostname = info.get("hostname", "AirBeam PC")
            chip = tk.Frame(self.pc_discovered_chips_frame, bg="#0f172a", padx=8, pady=4, highlightthickness=1, highlightbackground="#10b981")
            chip.pack(side="left", padx=(0, 8), pady=2)

            tk.Label(
                chip, text=f"💻 {hostname} ({ip})",
                bg="#0f172a", fg="#f8fafc", font=("Segoe UI", 9, "bold")
            ).pack(side="left", padx=(0, 6))

            btn_select = tk.Button(
                chip, text="⚡ Select", bg="#10b981", fg="#0f172a",
                font=("Segoe UI", 8, "bold"), relief="flat", bd=0, padx=8, pady=3,
                cursor="hand2", command=lambda target_ip=ip: self.select_target_pc(target_ip)
            )
            btn_select.pack(side="left")
            bind_button_hover(btn_select, normal_bg="#10b981", hover_bg="#34d399", normal_fg="#0f172a", hover_fg="#0f172a")

    def select_target_pc(self, ip):
        self.target_pc_ip.set(ip)
        if hasattr(self, "lbl_pc_ping_result"):
            self.lbl_pc_ping_result.config(text=f"Selected: {ip} ✅", fg="#10b981")

    def ping_target_pc(self):
        target = self.target_pc_ip.get().strip()
        if not target:
            messagebox.showwarning("Enter IP", "Please select a discovered PC or enter a target PC IP address.")
            return
        def _test():
            try:
                t0 = time.time()
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(2.0)
                s.connect((target, NIO_PORT))
                rtt = (time.time() - t0) * 1000.0
                s.close()
                self.after(0, lambda: self.lbl_pc_ping_result.config(text=f"Connected! RTT: {rtt:.1f} ms ✅", fg="#10b981"))
                self.after(0, lambda: messagebox.showinfo(
                    "Connection OK",
                    f"Successfully connected to AirBeam PC at {target}:7777!\n\n"
                    f"Latency (RTT): {rtt:.1f} ms\n"
                    f"High-speed NIO transfer link ready!"
                ))
            except Exception as e:
                self.after(0, lambda: self.lbl_pc_ping_result.config(text="Connection Failed ❌", fg="#ef4444"))
                self.after(0, lambda: messagebox.showerror(
                    "Connection Failed",
                    f"Could not connect to {target}:{NIO_PORT}.\n\n"
                    f"Error: {e}\n\n"
                    f"Troubleshooting:\n"
                    f"1. Make sure AirBeam is running on the target PC.\n"
                    f"2. Ensure both PCs are connected to the same Wi-Fi or Hotspot.\n"
                    f"3. Run 'Fix-AirBeam-Firewall.bat' if Windows Firewall is blocking port 7777."
                ))
        threading.Thread(target=_test, daemon=True).start()

    def open_pc_received_folder(self):
        os.makedirs(PC_RECEIVED_DIR, exist_ok=True)
        try:
            os.startfile(PC_RECEIVED_DIR)
        except Exception:
            try:
                subprocess.Popen(["explorer.exe", PC_RECEIVED_DIR])
            except Exception as e:
                messagebox.showerror("Error", f"Failed to open folder: {e}")

    def update_pc_received_summary(self):
        if not os.path.exists(PC_RECEIVED_DIR):
            return
        files = [f for f in os.listdir(PC_RECEIVED_DIR) if not f.endswith(".part") and os.path.isfile(os.path.join(PC_RECEIVED_DIR, f))]
        tot_sz = sum(os.path.getsize(os.path.join(PC_RECEIVED_DIR, f)) for f in files)
        if hasattr(self, "lbl_pc_received_summary"):
            self.lbl_pc_received_summary.config(text=f"📥 Received from PC: {len(files)} file(s) ({format_bytes(tot_sz)})")
        if hasattr(self, "update_pc_received_history_ui"):
            self.update_pc_received_history_ui()

    def update_pc_received_history_ui(self):
        if not hasattr(self, "listbox_pc_history"):
            return
        self.listbox_pc_history.delete(0, tk.END)
        if not os.path.exists(PC_RECEIVED_DIR):
            self.listbox_pc_history.insert(tk.END, "  (No files received from other PCs yet)")
            return
        files = [f for f in os.listdir(PC_RECEIVED_DIR) if not f.endswith(".part") and os.path.isfile(os.path.join(PC_RECEIVED_DIR, f))]
        if not files:
            self.listbox_pc_history.insert(tk.END, "  (No files received from other PCs yet)")
            return
        files.sort(key=lambda f: os.path.getmtime(os.path.join(PC_RECEIVED_DIR, f)), reverse=True)
        for f in files:
            fp = os.path.join(PC_RECEIVED_DIR, f)
            sz = os.path.getsize(fp)
            mtime = time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(fp)))
            self.listbox_pc_history.insert(tk.END, f"  📄 {f}  ({format_bytes(sz)})  —  {mtime}")

    def open_selected_pc_received_file(self):
        if not hasattr(self, "listbox_pc_history"):
            return
        sel = self.listbox_pc_history.curselection()
        if not sel:
            return
        idx = sel[0]
        files = [f for f in os.listdir(PC_RECEIVED_DIR) if not f.endswith(".part") and os.path.isfile(os.path.join(PC_RECEIVED_DIR, f))]
        files.sort(key=lambda f: os.path.getmtime(os.path.join(PC_RECEIVED_DIR, f)), reverse=True)
        if 0 <= idx < len(files):
            target = os.path.join(PC_RECEIVED_DIR, files[idx])
            try:
                os.startfile(target)
            except Exception:
                try:
                    subprocess.Popen(["explorer.exe", f"/select,{target}"])
                except Exception:
                    pass

    def clear_pc_received_folder(self):
        if not os.path.exists(PC_RECEIVED_DIR):
            messagebox.showinfo("Folder Empty", "The 'Received_From_PC' folder is already empty!")
            return
        files = [os.path.join(PC_RECEIVED_DIR, f) for f in os.listdir(PC_RECEIVED_DIR) if not f.endswith(".part") and os.path.isfile(os.path.join(PC_RECEIVED_DIR, f))]
        if not files:
            messagebox.showinfo("Folder Empty", "The 'Received_From_PC' folder is already empty!")
            return
        tot_sz = sum(os.path.getsize(f) for f in files)
        if not messagebox.askyesno("Confirm Clear", f"Permanently delete all {len(files)} received file(s) ({format_bytes(tot_sz)}) from 'Received_From_PC'?"):
            return
        deleted = 0
        for f in files:
            try:
                os.remove(f)
                deleted += 1
            except Exception:
                pass
        self.update_pc_received_summary()
        messagebox.showinfo("Cleared", f"Deleted {deleted} file(s) from 'Received_From_PC'.")

    def _on_pc_files_dropped(self, files):
        if not files:
            return
        for f in files:
            path = f.decode('utf-8', errors='replace') if isinstance(f, bytes) else str(f)
            path = os.path.normpath(os.path.abspath(path))
            if os.path.isfile(path):
                if path not in self.pc_selected_files:
                    self.pc_selected_files.append(path)
            elif os.path.isdir(path):
                self._stage_folder_async(path, target="pc")
        self.update_pc_file_listbox()

    def _on_main_files_dropped(self, files):
        if not files:
            return
        for f in files:
            path = f.decode('utf-8', errors='replace') if isinstance(f, bytes) else str(f)
            path = os.path.normpath(os.path.abspath(path))
            if os.path.isfile(path):
                if path not in self.selected_files:
                    self.selected_files.append(path)
            elif os.path.isdir(path):
                self._stage_folder_async(path, target="main")
        self.refresh_file_list()
        self.update_ios_files_summary()

    def on_pc_receiver_ready(self, port, success, err=""):
        if hasattr(self, "lbl_pc_rx_badge"):
            if success:
                self.lbl_pc_rx_badge.config(text=f"🟢 PC Receiver Active | Port {port}", bg="#064e3b", fg="#34d399")
            else:
                self.lbl_pc_rx_badge.config(text=f"⚠️ Port {port} Conflict", bg="#7f1d1d", fg="#fca5a5")

    def on_pc_receive_start(self, filename, filesize, sender_ip):
        if hasattr(self, "lbl_pc_incoming_title"):
            self.lbl_pc_incoming_title.config(
                text=f"📥 Receiving: '{filename}' ({format_bytes(filesize)}) from {sender_ip}...",
                fg="#38bdf8"
            )
            self.pc_incoming_bar.config(value=0)
            self.lbl_pc_incoming_spd.config(text="Connecting streams...")

    def on_pc_receive_progress(self, filename, cur_bytes, total_bytes, speed):
        if hasattr(self, "pc_incoming_bar"):
            pct = int((cur_bytes * 100) / total_bytes) if total_bytes > 0 else 0
            spd_str = format_speed_with_mbps(speed)
            self.pc_incoming_bar.config(value=pct)
            self.lbl_pc_incoming_spd.config(text=f"⚡ {spd_str} ({pct}%)")

    def on_pc_receive_complete(self, filename, total_bytes, duration, avg_speed, dest_path):
        if hasattr(self, "lbl_pc_incoming_title"):
            spd_str = format_speed_with_mbps(avg_speed)
            self.pc_incoming_bar.config(value=100)
            self.lbl_pc_incoming_title.config(
                text=f"✅ Received: '{filename}' ({format_bytes(total_bytes)}) in {duration:.1f}s!",
                fg="#10b981"
            )
            self.lbl_pc_incoming_spd.config(text=f"⚡ Avg: {spd_str}")
            self.update_pc_received_summary()
        self.notify_incoming_file_arrived(dest_path)

    def copy_pc_web_url(self):
        url = f"http://{self.local_ip}:{self.iphone_portal_port}/index.html"
        self.clipboard_clear()
        self.clipboard_append(url)
        self.btn_copy_pc_web_url.config(text="Copied! ✅")
        self.after(2000, lambda: self.btn_copy_pc_web_url.config(text="📋 Copy Web Link"))

    def open_pc_web_browser(self):
        url = f"http://127.0.0.1:{self.iphone_portal_port}/index.html"
        try:
            webbrowser.open(url)
        except Exception:
            pass

    def open_setup_folder_to_share(self):
        setup_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "setup-output")
        if not os.path.exists(setup_dir):
            setup_dir = os.path.join(APP_ROOT, "setup-output")
        if os.path.exists(setup_dir):
            try:
                os.startfile(setup_dir)
            except Exception:
                pass
        else:
            messagebox.showinfo("Setup Folder", f"Setup files are located in:\n{setup_dir}")

    def set_pc_connection_mode(self, mode):
        self.pc_connection_mode.set(mode)
        if mode == "HOME_WIFI":
            self.btn_pc_mode_wifi.config(bg="#0284c7", fg="#ffffff")
            self.btn_pc_mode_hotspot.config(bg="#334155", fg="#94a3b8")
            self.btn_pc_mode_wifi._cur_bg = "#0284c7"
            self.btn_pc_mode_wifi._cur_fg = "#ffffff"
            self.btn_pc_mode_hotspot._cur_bg = "#334155"
            self.btn_pc_mode_hotspot._cur_fg = "#94a3b8"
            self.pc_wifi_mode_panel.pack(fill="x", pady=(6, 0))
            self.pc_hotspot_mode_panel.pack_forget()
            web_url = self.get_universal_portal_url()
            if hasattr(self, "lbl_pc_web_url"):
                self.lbl_pc_web_url.config(text=f"🌐 Web Portal: {web_url}")
            img_qr = self.generate_qr_image(web_url, box_size=3, border=2)
            if img_qr and hasattr(self, "qr_pc_web_label"):
                self.qr_pc_web_label.config(image=img_qr)
                self.qr_pc_web_label.image = img_qr
        else:
            self.btn_pc_mode_wifi.config(bg="#334155", fg="#94a3b8")
            self.btn_pc_mode_hotspot.config(bg="#0284c7", fg="#ffffff")
            self.btn_pc_mode_wifi._cur_bg = "#334155"
            self.btn_pc_mode_wifi._cur_fg = "#94a3b8"
            self.btn_pc_mode_hotspot._cur_bg = "#0284c7"
            self.btn_pc_mode_hotspot._cur_fg = "#ffffff"
            self.pc_wifi_mode_panel.pack_forget()
            self.pc_hotspot_mode_panel.pack(fill="x", pady=(6, 0))
            hotspot_ip = "192.168.137.1"
            web_url = self.get_universal_portal_url()
            if hasattr(self, "lbl_pc_web_url"):
                self.lbl_pc_web_url.config(text=f"🌐 Web Portal: {web_url}")
            img_qr = self.generate_qr_image(web_url, box_size=3, border=2)
            if img_qr and hasattr(self, "qr_pc_web_label"):
                self.qr_pc_web_label.config(image=img_qr)
                self.qr_pc_web_label.image = img_qr
            self.scan_for_nearby_pcs()

    def toggle_windows_hotspot_for_pc(self, target_state):
        if target_state:
            self.lbl_pc_hotspot_state.config(text="Starting Windows 5 GHz Hotspot...", fg="#f59e0b")
            def worker():
                res = WindowsHotspotController.ensure_hotspot_active("5GHz")
                if res and res.get("enabled"):
                    self.pc_hotspot_active = True
                    ssid = res.get("ssid", "airbeam").strip()
                    pwd = res.get("passphrase", "airbeam123").strip()
                    host_ip = res.get("host_ip", "192.168.137.1").strip()
                    wifi_qr = f"WIFI:T:WPA;S:{ssid};P:{pwd};;"
                    portal_url = f"http://{host_ip}:{self.iphone_portal_port}"
                    self.active_pc_hotspot_wifi_str = wifi_qr
                    self.active_pc_hotspot_portal_url = portal_url
                    img_wifi = self.generate_qr_image(wifi_qr, box_size=3, border=2)
                    img_portal = self.generate_qr_image(portal_url, box_size=3, border=2)
                    def update_ui():
                        self.lbl_pc_hotspot_state.config(text=f"ON — Active at {host_ip} (5 GHz)", fg="#10b981")
                        self.lbl_pc_hotspot_creds.config(
                            text=f"Network: {ssid}  •  Password: {pwd}  •  Hotspot IP: {host_ip}\nSecond PC: Connect to '{ssid}', then open AirBeam or {portal_url}",
                            fg="#38bdf8"
                        )
                        if img_wifi and hasattr(self, "qr_pc_hotspot_wifi_label"):
                            self.qr_pc_hotspot_wifi_label.config(image=img_wifi)
                            self.qr_pc_hotspot_wifi_label.image = img_wifi
                        if img_portal and hasattr(self, "qr_pc_hotspot_portal_label"):
                            self.qr_pc_hotspot_portal_label.config(image=img_portal)
                            self.qr_pc_hotspot_portal_label.image = img_portal
                        if hasattr(self, "lbl_pc_web_url"):
                            self.lbl_pc_web_url.config(text=f"🌐 Web Portal: {portal_url}")
                        if hasattr(self, "qr_pc_web_label") and img_portal:
                            self.qr_pc_web_label.config(image=img_portal)
                            self.qr_pc_web_label.image = img_portal
                        self.scan_for_nearby_pcs()
                    self.after(0, update_ui)
                else:
                    def on_fail():
                        self.pc_hotspot_switch.set_state(False, trigger_callback=False)
                        self.lbl_pc_hotspot_state.config(text="Failed to start Windows Hotspot. Check Wi-Fi adapter.", fg="#ef4444")
                    self.after(0, on_fail)
            threading.Thread(target=worker, daemon=True).start()
        else:
            self.lbl_pc_hotspot_state.config(text="Stopping Windows Hotspot...", fg="#f59e0b")
            def stop_worker():
                WindowsHotspotController.stop_hotspot()
                self.pc_hotspot_active = False
                def update_stop():
                    self.lbl_pc_hotspot_state.config(text="OFF (Click switch to enable Windows 5 GHz Hotspot)", fg="#94a3b8")
                    self.lbl_pc_hotspot_creds.config(text="Turn ON switch above to start 5 GHz Hotspot and generate connection credentials.", fg="#94a3b8")
                    self.reset_pc_hotspot_qr_placeholders()
                    web_url = self.get_universal_portal_url()
                    if hasattr(self, "lbl_pc_web_url"):
                        self.lbl_pc_web_url.config(text=f"🌐 Web Portal: {web_url}")
                    img_qr = self.generate_qr_image(web_url, box_size=3, border=2)
                    if hasattr(self, "qr_pc_web_label") and img_qr:
                        self.qr_pc_web_label.config(image=img_qr)
                        self.qr_pc_web_label.image = img_qr
                self.after(0, update_stop)
            threading.Thread(target=stop_worker, daemon=True).start()

    def reset_pc_hotspot_qr_placeholders(self):
        dummy_wifi = self.generate_qr_image("WIFI:T:WPA;S:airbeam;P:airbeam123;;", box_size=3, border=2)
        dummy_portal = self.generate_qr_image(self.get_universal_portal_url(), box_size=3, border=2)
        if dummy_wifi and hasattr(self, "qr_pc_hotspot_wifi_label"):
            self.qr_pc_hotspot_wifi_label.config(image=dummy_wifi)
            self.qr_pc_hotspot_wifi_label.image = dummy_wifi
        if dummy_portal and hasattr(self, "qr_pc_hotspot_portal_label"):
            self.qr_pc_hotspot_portal_label.config(image=dummy_portal)
            self.qr_pc_hotspot_portal_label.image = dummy_portal

    def copy_pc_hotspot_url(self):
        url = getattr(self, "active_pc_hotspot_portal_url", None) or f"http://192.168.137.1:{self.iphone_portal_port}"
        self.clipboard_clear()
        self.clipboard_append(url)
        if hasattr(self, "btn_copy_pc_hotspot_url"):
            self.btn_copy_pc_hotspot_url.config(text="Copied! ✅")
            self.after(2000, lambda: self.btn_copy_pc_hotspot_url.config(text="📋 Copy Hotspot Web URL"))

    def build_apk_tab(self, parent):
        scroll_frame = ScrollableFrame(parent, bg="#0f172a")
        scroll_frame.pack(fill="both", expand=True)
        container = ttk.Frame(scroll_frame.scrollable_window, style="Card.TFrame", padding=20)
        container.pack(fill="both", expand=True)

        apk_filename = os.path.basename(self.apk_path) if self.apk_path else ("AirBeam-v5.2-Receiver.apk" if os.path.exists(os.path.join(APP_ROOT, "AirBeam-v5.2-Receiver.apk")) else "AirBeam-v5.0-Receiver.apk")
        ttk.Label(container, text=f"Install {apk_filename} on Android", style="CardHeader.TLabel").pack(anchor="center")
        ttk.Label(container, text="Scan with your Android camera or browser to download the updated APK with App Hotspot & Mode Selector!", style="CardBody.TLabel").pack(anchor="center", pady=(4, 16))

        apk_url = f"http://{self.local_ip}:{APK_SERVER_PORT}/download"
        self.apk_download_url = apk_url
        self.qr_label = tk.Label(container, bg="#1e293b", cursor="hand2")
        self.qr_label.pack(anchor="center", pady=(10, 2))
        self.qr_label.bind("<Button-1>", lambda e: self.show_qr_zoom_modal(getattr(self, "apk_download_url", apk_url), "AirBeam Receiver APK Download QR"))
        lbl_zoom_apk = tk.Label(container, text="🔍 Click QR to enlarge", bg="#1e293b", fg="#38bdf8", font=("Segoe UI", 9, "bold"), cursor="hand2")
        lbl_zoom_apk.pack(anchor="center", pady=(0, 6))
        lbl_zoom_apk.bind("<Button-1>", lambda e: self.show_qr_zoom_modal(getattr(self, "apk_download_url", apk_url), "AirBeam Receiver APK Download QR"))
        self.lbl_apk_url = tk.Label(container, text=f"Direct Link: {apk_url}\nFile: {apk_filename}", bg="#1e293b", fg="#38bdf8", font=("Segoe UI", 10, "bold"), justify="center")
        self.lbl_apk_url.pack(anchor="center", pady=8)

        apk_btn_row = tk.Frame(container, bg="#1e293b")
        apk_btn_row.pack(anchor="center", pady=(2, 10))

        self.btn_copy_apk_url = tk.Button(
            apk_btn_row, text="📋 Copy Download Link", bg="#334155", fg="#f8fafc",
            font=("Segoe UI", 9, "bold"), relief="flat", bd=0, padx=12, pady=5, cursor="hand2",
            highlightthickness=1, highlightbackground="#475569",
            command=self.copy_apk_url
        )
        self.btn_copy_apk_url.pack(side="left", padx=4)
        bind_button_hover(self.btn_copy_apk_url, normal_bg="#334155", hover_bg="#475569", normal_fg="#f8fafc", hover_fg="#ffffff")

        btn_open_apk_url = tk.Button(
            apk_btn_row, text="🌐 Open in Browser", bg="#0284c7", fg="#ffffff",
            font=("Segoe UI", 9, "bold"), relief="flat", bd=0, padx=12, pady=5, cursor="hand2",
            highlightthickness=1, highlightbackground="#38bdf8",
            command=lambda: webbrowser.open(apk_url)
        )
        btn_open_apk_url.pack(side="left", padx=4)
        bind_button_hover(btn_open_apk_url, normal_bg="#0284c7", hover_bg="#0369a1", normal_fg="#ffffff", hover_fg="#ffffff")

        instructions = (
            "AirBeam v5.4 Update Features:\n"
            "• Dual HTTP & HTTPS Web Portal: Simultaneous plain HTTP & TLS SSL support eliminating mobile ERR_SSL_PROTOCOL_ERROR.\n"
            "• Unified Web Portal: One streamlined portal for both iOS & Android with direct camera QR auto-join.\n"
            "• Native Android Receiver App Support: Direct socket multi-stream beam (50–95+ MB/s) with full mode switching.\n"
            "• Robust Image Thumbnails: Safe mode conversions (RGBA/LA/P) on dark card background and portrait EXIF auto-rotation.\n"
            "• Asynchronous Folder Staging: Non-blocking background zip archiving with live status tracking.\n"
            "• Automatic Lifecycle Cleanup: Dedicated temp_staged_zips/ directory with safe item and session deletion."
        )
        lbl_instruct = tk.Label(container, text=instructions, justify="left", bg="#0f172a", fg="#cbd5e1", font=("Segoe UI", 9), padx=14, pady=12)
        lbl_instruct.pack(fill="x", pady=14)

        self.generate_qr_code(apk_url)

    def copy_apk_url(self):
        apk_url = f"http://{self.local_ip}:{APK_SERVER_PORT}/download"
        self.clipboard_clear()
        self.clipboard_append(apk_url)
        if hasattr(self, "btn_copy_apk_url"):
            self.btn_copy_apk_url.config(text="Copied! ✅", fg="#10b981")
            self.after(2000, lambda: self.btn_copy_apk_url.config(text="📋 Copy Download Link", fg="#f8fafc"))

    def generate_qr_code(self, data):
        try:
            qr = qrcode.QRCode(box_size=6, border=2)
            qr.add_data(data)
            qr.make(fit=True)
            img = qr.make_image(fill_color="#0f172a", back_color="#ffffff")
            photo = ImageTk.PhotoImage(img)
            self.qr_label.config(image=photo)
            self.qr_label.image = photo
        except Exception:
            pass

    def generate_qr_image(self, data, box_size=4, border=2):
        try:
            qr = qrcode.QRCode(box_size=box_size, border=border)
            qr.add_data(data)
            qr.make(fit=True)
            img = qr.make_image(fill_color="#0f172a", back_color="#ffffff")
            return ImageTk.PhotoImage(img)
        except Exception:
            return None

    def build_ios_tab(self, parent):
        return self.build_web_portal_tab(parent)

    def toggle_windows_hotspot_for_ios(self, target_state):
        if target_state:
            self.lbl_ios_win_hotspot_state.config(text="Starting Windows 5 GHz Hotspot...", fg="#f59e0b")
            def worker():
                res = WindowsHotspotController.ensure_hotspot_active("5GHz")
                if res and res.get("enabled"):
                    self.win_hotspot_for_iphone_active = True
                    ssid = res.get("ssid", "WindowsHotspot").strip()
                    pwd = res.get("passphrase", "").strip()
                    host_ip = res.get("host_ip", "192.168.137.1").strip()

                    wifi_qr = f"WIFI:T:WPA;S:{ssid};P:{pwd};;"
                    portal_url = f"http://{host_ip}:{self.iphone_portal_port}"
                    self.active_win_hotspot_wifi_str = wifi_qr
                    self.active_win_hotspot_portal_url = portal_url

                    img_wifi = self.generate_qr_image(wifi_qr, box_size=4, border=2)
                    img_portal = self.generate_qr_image(portal_url, box_size=4, border=2)

                    def update_ui():
                        self.lbl_ios_win_hotspot_state.config(text=f"ON — Active at {host_ip} (5 GHz)", fg="#10b981")
                        self.lbl_ios_win_hotspot_creds.config(
                            text=f"SSID: {ssid}  •  Password: {pwd}  •  Direct URL: {portal_url} (or http://{AIRBEAM_LOCAL_HOST}:{self.iphone_portal_port})",
                            fg="#38bdf8"
                        )
                        if img_wifi:
                            self.qr_ios_wifi_label.config(image=img_wifi)
                            self.qr_ios_wifi_label.image = img_wifi
                        if img_portal:
                            self.qr_ios_portal_label.config(image=img_portal)
                            self.qr_ios_portal_label.image = img_portal
                    self.after(0, update_ui)
                else:
                    def on_fail():
                        self.ios_win_hotspot_switch.set_state(False, trigger_callback=False)
                        self.lbl_ios_win_hotspot_state.config(text="Failed to start Windows Hotspot. Check Wi-Fi adapter.", fg="#ef4444")
                    self.after(0, on_fail)
            threading.Thread(target=worker, daemon=True).start()
        else:
            self.lbl_ios_win_hotspot_state.config(text="Stopping Windows Hotspot...", fg="#f59e0b")
            def stop_worker():
                WindowsHotspotController.stop_hotspot()
                self.win_hotspot_for_iphone_active = False
                def update_stop():
                    self.lbl_ios_win_hotspot_state.config(text="Standard Hotspot: OFF", fg="#94a3b8")
                    if hasattr(self, "offline_hotspot_loopback_switch"):
                        self.offline_hotspot_loopback_switch.set_state(False, trigger_callback=False)
                    if hasattr(self, "lbl_offline_hotspot_state"):
                        self.lbl_offline_hotspot_state.config(text="Offline Hotspot (Loopback): OFF", fg="#94a3b8")
                    self.lbl_ios_win_hotspot_creds.config(text="Turn ON switch above to generate Wi-Fi & Portal QR codes.", fg="#94a3b8")
                    self.reset_ios_qr_placeholders()
                self.after(0, update_stop)
            threading.Thread(target=stop_worker, daemon=True).start()

    def check_loopback_setup_needed(self):
        """Checks whether the Microsoft KM-TEST Loopback Adapter is already installed on Windows.
        Returns True if setup IS needed (adapter not installed), False if already installed."""
        try:
            import winreg
            net_key_path = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e972-e325-11ce-bfc1-08002be10318}"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, net_key_path) as net_key:
                subkeys_count, _, _ = winreg.QueryInfoKey(net_key)
                for i in range(subkeys_count):
                    try:
                        subkey_name = winreg.EnumKey(net_key, i)
                        with winreg.OpenKey(net_key, subkey_name) as dev_key:
                            try:
                                desc, _ = winreg.QueryValueEx(dev_key, "DriverDesc")
                                cid, _ = winreg.QueryValueEx(dev_key, "ComponentId")
                                if "loopback" in str(desc).lower() or str(cid).lower() == "*msloop":
                                    return False
                            except FileNotFoundError:
                                pass
                    except Exception:
                        pass
        except Exception:
            pass

        # Fallback check via PowerShell
        try:
            cmd = ["powershell", "-NoProfile", "-Command",
                   "Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object { $_.InterfaceDescription -like '*Loopback*' -or $_.Name -like '*Loopback*' } | Select-Object -ExpandProperty Name -First 1"]
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=3).stdout.strip()
            if out:
                return False
        except Exception:
            pass
        return True

    def install_loopback_adapter_silent(self):
        """Silently installs the Microsoft KM-TEST Loopback Adapter using InstallLoopback.exe.
        Requests elevation via Windows UAC so the driver installation succeeds without any wizard dialog."""
        exe_candidates = [
            os.path.join(APP_ROOT, "InstallLoopback.exe"),
            os.path.join(APP_ROOT, "desktop-sender", "InstallLoopback.exe"),
            os.path.join(APP_ROOT, "desktop-sender", "assets", "InstallLoopback.exe"),
            os.path.join(BUNDLE_DIR, "InstallLoopback.exe"),
            os.path.join(BUNDLE_DIR, "assets", "InstallLoopback.exe"),
        ]
        exe = next((e for e in exe_candidates if os.path.exists(e)), None)
        if not exe:
            return False

        # Attempt 1: Elevated execution via ShellExecuteExW (cleanest, handles UAC and waits for completion)
        try:
            import ctypes
            from ctypes import wintypes

            class SHELLEXECUTEINFOW(ctypes.Structure):
                _fields_ = [
                    ('cbSize',       wintypes.DWORD),
                    ('fMask',        wintypes.ULONG),
                    ('hwnd',         wintypes.HWND),
                    ('lpVerb',       wintypes.LPCWSTR),
                    ('lpFile',       wintypes.LPCWSTR),
                    ('lpParameters', wintypes.LPCWSTR),
                    ('lpDirectory',  wintypes.LPCWSTR),
                    ('nShow',        ctypes.c_int),
                    ('hInstApp',     wintypes.HINSTANCE),
                    ('lpIDList',     wintypes.LPVOID),
                    ('lpClass',      wintypes.LPCWSTR),
                    ('hkeyClass',    wintypes.HKEY),
                    ('dwHotKey',     wintypes.DWORD),
                    ('hIconOrMonitor', wintypes.HANDLE),
                    ('hProcess',     wintypes.HANDLE)
                ]

            SEE_MASK_NOCLOSEPROCESS = 0x00000040
            SW_SHOWNORMAL = 1

            sei = SHELLEXECUTEINFOW()
            sei.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
            sei.fMask = SEE_MASK_NOCLOSEPROCESS
            sei.hwnd = None
            sei.lpVerb = "runas"
            sei.lpFile = exe
            sei.lpParameters = ""
            sei.lpDirectory = os.path.dirname(exe)
            sei.nShow = SW_SHOWNORMAL

            if ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei)):
                hProcess = sei.hProcess
                if hProcess:
                    try:
                        ctypes.windll.kernel32.WaitForSingleObject(hProcess, 20000)
                    finally:
                        ctypes.windll.kernel32.CloseHandle(hProcess)
                # Poll registry for up to 10 seconds to confirm adapter is ready
                for _ in range(20):
                    time.sleep(0.5)
                    if not self.check_loopback_setup_needed():
                        return True
        except Exception as e:
            print("ShellExecuteExW notice:", e)

        # Attempt 2: Elevated execution via PowerShell Start-Process -Verb RunAs -Wait
        try:
            cmd = [
                "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                f"Start-Process -FilePath '{exe}' -Verb RunAs -Wait"
            ]
            subprocess.run(cmd, capture_output=True, timeout=25)
            for _ in range(10):
                time.sleep(0.5)
                if not self.check_loopback_setup_needed():
                    return True
        except Exception as e:
            print("PowerShell Start-Process notice:", e)

        return not self.check_loopback_setup_needed()

    def toggle_offline_hotspot_loopback(self, target_state):
        if target_state:
            self.lbl_offline_hotspot_state.config(text="Checking Loopback status...", fg="#f59e0b")

            def loopback_worker():
                # 1. Check if setup is needed before doing anything
                needed = self.check_loopback_setup_needed()
                if needed:
                    def notify_install():
                        self.lbl_offline_hotspot_state.config(
                            text="Setting up Loopback (please accept UAC prompt)...", fg="#38bdf8"
                        )
                    self.after(0, notify_install)
                    installed = self.install_loopback_adapter_silent()
                    if not installed and self.check_loopback_setup_needed():
                        def on_installer_failed():
                            self.offline_hotspot_loopback_switch.set_state(False, trigger_callback=False)
                            self.lbl_offline_hotspot_state.config(
                                text="Offline Hotspot: Setup Required", fg="#ef4444"
                            )
                            messagebox.showerror(
                                "Offline Hotspot Setup",
                                "The Loopback Adapter installation requires Administrator permissions.\n\n"
                                "Please turn the switch ON again and click 'Yes' when Windows prompts for permission."
                            )
                        self.after(0, on_installer_failed)
                        return

                # 2. Setup is done or was already installed: Start offline hotspot
                def notify_starting():
                    self.lbl_offline_hotspot_state.config(text="Starting Offline Hotspot...", fg="#f59e0b")
                self.after(0, notify_starting)

                res = WindowsHotspotController.ensure_offline_loopback_hotspot_active("5GHz")
                if res and res.get("enabled"):
                    self.win_hotspot_for_iphone_active = True
                    self.offline_hotspot_active = True
                    ssid = res.get("ssid", "WindowsHotspot").strip()
                    pwd = res.get("passphrase", "").strip()
                    host_ip = res.get("host_ip", "192.168.137.1").strip()

                    wifi_qr = f"WIFI:T:WPA;S:{ssid};P:{pwd};;"
                    portal_url = f"http://{host_ip}:{self.iphone_portal_port}"
                    self.active_win_hotspot_wifi_str = wifi_qr
                    self.active_win_hotspot_portal_url = portal_url

                    img_wifi = self.generate_qr_image(wifi_qr, box_size=4, border=2)
                    img_portal = self.generate_qr_image(portal_url, box_size=4, border=2)

                    def update_ui():
                        self.offline_hotspot_loopback_switch.set_state(True, trigger_callback=False)
                        self.ios_win_hotspot_switch.set_state(True, trigger_callback=False)
                        self.lbl_offline_hotspot_state.config(text="Offline Hotspot (Loopback): ON", fg="#10b981")
                        self.lbl_ios_win_hotspot_state.config(text=f"ON — Loopback at {host_ip}", fg="#10b981")
                        self.lbl_ios_win_hotspot_creds.config(
                            text=f"SSID: {ssid}  •  Password: {pwd}  •  Direct URL: {portal_url} (or http://{AIRBEAM_LOCAL_HOST}:{self.iphone_portal_port})",
                            fg="#38bdf8"
                        )
                        if img_wifi:
                            self.qr_ios_wifi_label.config(image=img_wifi)
                            self.qr_ios_wifi_label.image = img_wifi
                        if img_portal:
                            self.qr_ios_portal_label.config(image=img_portal)
                            self.qr_ios_portal_label.image = img_portal
                    self.after(0, update_ui)
                else:
                    err_msg = res.get("error", "Failed to start offline hotspot") if isinstance(res, dict) else "Could not start offline hotspot"
                    def on_fail():
                        self.offline_hotspot_loopback_switch.set_state(False, trigger_callback=False)
                        self.lbl_offline_hotspot_state.config(text="Offline Hotspot: Failed", fg="#ef4444")
                        messagebox.showerror("Offline Hotspot Error", f"Could not start offline hotspot:\n{err_msg}")
                    self.after(0, on_fail)

            threading.Thread(target=loopback_worker, daemon=True).start()
        else:
            self.lbl_offline_hotspot_state.config(text="Reversing Loopback & stopping hotspot...", fg="#f59e0b")
            def stop_worker():
                WindowsHotspotController.stop_offline_loopback_hotspot()
                self.win_hotspot_for_iphone_active = False
                self.offline_hotspot_active = False
                def update_stop():
                    self.offline_hotspot_loopback_switch.set_state(False, trigger_callback=False)
                    self.ios_win_hotspot_switch.set_state(False, trigger_callback=False)
                    self.lbl_offline_hotspot_state.config(text="Offline Hotspot (Loopback): OFF", fg="#94a3b8")
                    self.lbl_ios_win_hotspot_state.config(text="Standard Hotspot: OFF", fg="#94a3b8")
                    self.lbl_ios_win_hotspot_creds.config(text="Turn ON switch above to generate Wi-Fi & Portal QR codes.", fg="#94a3b8")
                    self.reset_ios_qr_placeholders()
                self.after(0, update_stop)
            threading.Thread(target=stop_worker, daemon=True).start()

    def toggle_pwd_visibility(self):
        if self.entry_iphone_pwd.cget("show") == "*":
            self.entry_iphone_pwd.config(show="")
            self.btn_toggle_pwd_view.config(text="🔒")
        else:
            self.entry_iphone_pwd.config(show="*")
            self.btn_toggle_pwd_view.config(text="👁")

    def copy_opt2_portal_url(self):
        if getattr(self, "active_opt2_portal_url", None):
            self.clipboard_clear()
            self.clipboard_append(self.active_opt2_portal_url)
            if hasattr(self, "btn_copy_portal_url"):
                self.btn_copy_portal_url.config(text="Copied! ✅", fg="#10b981")
                self.after(2000, lambda: self.btn_copy_portal_url.config(text="📋 Copy Portal URL", fg="#f8fafc"))

    def toggle_portal_port(self):
        self.iphone_portal_port = 8090 if self.iphone_portal_port == 8080 else 8080
        if hasattr(self, "btn_switch_port"):
            self.btn_switch_port.config(text=f"🔀 Port: {self.iphone_portal_port}")
        if hasattr(self, "btn_opt3_switch_port"):
            self.btn_opt3_switch_port.config(text=f"🔀 Port: {self.iphone_portal_port}")
        if hasattr(self, "btn_opt2_switch_port"):
            self.btn_opt2_switch_port.config(text=f"🔀 Port: {self.iphone_portal_port}")
        if hasattr(self, "lbl_ios_live_speed"):
            self.lbl_ios_live_speed.config(text=f"⚡ Web Portal Status: Active on Ports 8080 & 8090 | Current: {self.iphone_portal_port}")
        if hasattr(self, "opt3_action_frame"):
            self.refresh_opt3_home_portal()
        if getattr(self, "win_hotspot_for_iphone_active", False):
            self.refresh_win_hotspot_qr()
        elif getattr(self, "phone_hotspot_qr_switch", None) and self.phone_hotspot_qr_switch.state:
            self.refresh_phone_hotspot_qr()
        elif getattr(self, "connected_to_iphone_hotspot", False):
            self.refresh_ios_qr_codes()

    def open_opt2_portal_browser(self):
        url = getattr(self, "active_opt2_portal_url", None) or f"http://127.0.0.1:{self.iphone_portal_port}/index.html"
        try:
            webbrowser.open(url)
        except Exception:
            pass

    def copy_airbeam_shortcut_url(self):
        self.clipboard_clear()
        self.clipboard_append(AIRBEAM_ICLOUD_SHORTCUT_URL)
        for btn_attr in ("btn_copy_shortcut_url", "btn_win_copy_shortcut"):
            if hasattr(self, btn_attr):
                btn = getattr(self, btn_attr)
                btn.config(text="Link Copied! ✅", fg="#10b981")
                self.after(2500, lambda b=btn: b.config(text="⚡ iOS Shortcut", fg="#e9d5ff"))
        self.show_ios_shortcut_modal()

    def show_ios_shortcut_modal(self):
        modal = tk.Toplevel(self)
        modal.title("⚡ iOS AirDrop Share Sheet Setup (Apple Signed)")
        modal.configure(bg="#0f172a")
        modal.attributes("-topmost", True)
        modal.geometry("560x560")
        modal.resizable(False, False)
        modal.transient(self)

        content = tk.Frame(modal, bg="#0f172a", padx=20, pady=16)
        content.pack(fill="both", expand=True)

        header_row = tk.Frame(content, bg="#0f172a")
        header_row.pack(fill="x", pady=(0, 6))
        tk.Label(header_row, text="⚡ iOS AirDrop Share Sheet (Apple Signed)", bg="#0f172a", fg="#c084fc", font=("Segoe UI", 13, "bold")).pack(side="left")
        badge = tk.Label(header_row, text="✅ 100% Signed by Apple", bg="#064e3b", fg="#34d399", font=("Segoe UI", 8, "bold"), padx=6, pady=2)
        badge.pack(side="right")

        tk.Label(
            content,
            text="Beam photos & 4K videos directly from your iPhone's native Share menu (under AirDrop) straight to this PC at full Wi-Fi speed!",
            bg="#0f172a", fg="#94a3b8", font=("Segoe UI", 9), wraplength=520, justify="left"
        ).pack(anchor="w", pady=(0, 8))

        # Middle section: QR Code on Left, Steps on Right
        mid_row = tk.Frame(content, bg="#0f172a")
        mid_row.pack(fill="x", pady=(0, 10))

        qr_frame = tk.Frame(mid_row, bg="#1e293b", padx=10, pady=8, highlightthickness=1, highlightbackground="#8b5cf6")
        qr_frame.pack(side="left", padx=(0, 14))

        tk.Label(qr_frame, text="📲 Scan with iPhone Camera", bg="#1e293b", fg="#c084fc", font=("Segoe UI", 8, "bold")).pack(pady=(0, 4))
        img_qr = self.generate_qr_image(AIRBEAM_ICLOUD_SHORTCUT_URL, box_size=4, border=2)
        lbl_qr = tk.Label(qr_frame, bg="#ffffff")
        lbl_qr.pack()
        if img_qr:
            lbl_qr.config(image=img_qr)
            lbl_qr.image = img_qr
        tk.Label(qr_frame, text="Tap 'Open in Shortcuts'", bg="#1e293b", fg="#10b981", font=("Segoe UI", 8)).pack(pady=(4, 0))

        # Instructions on Right
        guide_box = tk.Frame(mid_row, bg="#1e293b", padx=10, pady=8, highlightthickness=1, highlightbackground="#334155")
        guide_box.pack(side="left", fill="both", expand=True)

        steps = [
            ("1.", "Point your iPhone Camera at the QR code (or click Copy Link below)."),
            ("2.", "Tap 'Open in Shortcuts' ➡️ 'Add Shortcut'."),
            ("3.", "For MULTI-PHOTO beaming: tap ••• on 'Air beam To Pc', add 'Make Archive' above 'Get Contents of URL', and change File to 'Archive'!"),
            ("4.", "In Photos or Files, select 1 or 50+ photos/videos, tap Share ➡️ 'Air beam To Pc' ⚡!"),
            ("5.", "AirBeam PC auto-unpacks all photos with original filenames at 50-95+ MB/s!")
        ]
        for num, txt in steps:
            row = tk.Frame(guide_box, bg="#1e293b")
            row.pack(fill="x", pady=2)
            tk.Label(row, text=num, bg="#1e293b", fg="#38bdf8", font=("Segoe UI", 8, "bold"), width=3, anchor="w").pack(side="left")
            tk.Label(row, text=txt, bg="#1e293b", fg="#f8fafc", font=("Segoe UI", 8), wraplength=270, justify="left").pack(side="left")

        # Bottom Buttons Row
        btn_box = tk.Frame(content, bg="#0f172a")
        btn_box.pack(fill="x", pady=(6, 0))

        def copy_icloud_link():
            self.clipboard_clear()
            self.clipboard_append(AIRBEAM_ICLOUD_SHORTCUT_URL)
            btn_copy.config(text="Apple iCloud Link Copied! ✅", fg="#10b981")
            modal.after(2000, lambda: btn_copy.config(text="📋 Copy Apple iCloud Shortcut Link", fg="#ffffff"))

        def open_browser():
            try:
                webbrowser.open(AIRBEAM_ICLOUD_SHORTCUT_URL)
            except Exception:
                pass

        btn_copy = tk.Button(
            btn_box, text="📋 Copy Apple iCloud Shortcut Link",
            bg="#4c1d95", fg="#ffffff", font=("Segoe UI", 9, "bold"),
            relief="flat", bd=0, padx=12, pady=7, cursor="hand2", command=copy_icloud_link
        )
        btn_copy.pack(fill="x", pady=(0, 6))

        btn_open = tk.Button(
            btn_box, text="🌐 Open iCloud Shortcut Page in Browser",
            bg="#0284c7", fg="#ffffff", font=("Segoe UI", 9, "bold"),
            relief="flat", bd=0, padx=12, pady=6, cursor="hand2", command=open_browser
        )
        btn_open.pack(fill="x", pady=(0, 6))

        btn_close = tk.Button(
            btn_box, text="Close (Esc)",
            bg="#334155", fg="#f8fafc", font=("Segoe UI", 9),
            relief="flat", bd=0, padx=12, pady=5, cursor="hand2", command=modal.destroy
        )
        btn_close.pack(fill="x")
        modal.bind("<Escape>", lambda e: modal.destroy())

    def copy_win_hotspot_portal_url(self):
        url = getattr(self, "active_win_hotspot_portal_url", None)
        if url:
            self.clipboard_clear()
            self.clipboard_append(url)
            if hasattr(self, "btn_copy_win_portal_url"):
                self.btn_copy_win_portal_url.config(text="Copied! ✅", fg="#10b981")
                self.after(2000, lambda: self.btn_copy_win_portal_url.config(text="📋 Copy Portal URL", fg="#f8fafc"))
        else:
            messagebox.showinfo("Hotspot Inactive", "Please turn ON the Windows Hotspot switch above first.")

    def refresh_win_hotspot_qr(self):
        if not getattr(self, "win_hotspot_for_iphone_active", False):
            messagebox.showinfo("Hotspot Inactive", "Please turn ON the Windows Hotspot switch above first.")
            return
        host_ip = "192.168.137.1"
        try:
            cmd = ["powershell", "-NoProfile", "-Command", "Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -like '192.168.137.*' -or (($_.InterfaceAlias -like '*Wi-Fi Direct*' -or $_.InterfaceAlias -like '*Local Area Connection*') -and $_.IPAddress -notlike '169.254.*' -and $_.IPAddress -ne '127.0.0.1') } | Select-Object -ExpandProperty IPAddress -First 1"]
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout.strip()
            if out:
                host_ip = out.splitlines()[0].strip()
        except Exception:
            pass

        portal_url = f"http://{host_ip}:{self.iphone_portal_port}"
        self.active_win_hotspot_portal_url = portal_url
        img = self.generate_qr_image(portal_url, box_size=4, border=2)
        if img:
            self.qr_ios_portal_label.config(image=img)
            self.qr_ios_portal_label.image = img
            self.lbl_ios_win_hotspot_creds.config(text=f"Direct URL: {portal_url} (or http://{AIRBEAM_LOCAL_HOST}:{self.iphone_portal_port})")
        messagebox.showinfo("Hotspot Refreshed", f"Windows Hotspot Portal refreshed at:\n{portal_url}\n\nDirect IP QR code ensures instant connection on mobile devices!")

    def build_opt2_disconnected_view(self):
        for widget in self.opt2_action_frame.winfo_children():
            widget.destroy()

        h_frame = tk.Frame(self.opt2_action_frame, bg="#0f172a")
        h_frame.pack(fill="x", pady=(0, 6))

        tk.Label(
            h_frame, text="📱 How Option 3 Works (Phone / Android Personal Hotspot ➔ PC):",
            bg="#0f172a", fg="#38bdf8", font=("Segoe UI", 9, "bold")
        ).pack(side="left")

        steps = [
            "1️⃣  On your Phone / Android: Turn ON Personal Hotspot in Settings (iPhone: 'Allow Others to Join' | Android: 'Portable Hotspot').",
            "2️⃣  On your PC: Connect Windows Wi-Fi to your phone's hotspot (click [ 📶 Open Wi-Fi Menu ] above).",
            "3️⃣  Flip Switch ON: Turn the toggle switch ON above. Your AirBeam Web Portal QR code and direct link appear right here to start ultra-fast transfers!"
        ]
        step_labels = []
        for s in steps:
            lbl = tk.Label(
                self.opt2_action_frame, text=s,
                bg="#0f172a", fg="#94a3b8", font=("Segoe UI", 8), anchor="w", justify="left"
            )
            lbl.pack(fill="x", pady=1)
            step_labels.append(lbl)

        def _adjust_opt2_disc_wrap(e):
            w = max(240, e.width - 24)
            for l in step_labels:
                if l.winfo_exists():
                    l.config(wraplength=w)
        self.opt2_action_frame.bind("<Configure>", _adjust_opt2_disc_wrap)

    def build_opt2_failed_view(self, target_ssid, restored_net):
        for widget in self.opt2_action_frame.winfo_children():
            widget.destroy()

        h_frame = tk.Frame(self.opt2_action_frame, bg="#0f172a")
        h_frame.pack(fill="x", pady=(0, 6))

        tk.Label(
            h_frame, text=f"⚠️ Wi-Fi Network Notice: Currently on '{restored_net}'",
            bg="#0f172a", fg="#f59e0b", font=("Segoe UI", 9, "bold")
        ).pack(side="left")

        box = tk.Frame(self.opt2_action_frame, bg="#162032", padx=10, pady=8, highlightthickness=1, highlightbackground="#f59e0b")
        box.pack(fill="x", pady=(0, 4))

        steps = [
            ("1️⃣ Connect to Phone Hotspot:", "Click [ 📶 Open Wi-Fi Menu ] above and select your phone's Wi-Fi hotspot in Windows."),
            ("2️⃣ Flip Switch ON:", "Once Windows is connected, turn the switch ON to display your QR code."),
            ("💡 Instant Alternative:", f"Use Option 1 at the top of this tab to transfer over '{restored_net}' with ZERO hotspot setup.")
        ]
        failed_labels = []
        for title, desc in steps:
            r = tk.Frame(box, bg="#162032")
            r.pack(fill="x", pady=2)
            tk.Label(r, text=title, bg="#162032", fg="#38bdf8", font=("Segoe UI", 8, "bold")).pack(anchor="w")
            dl = tk.Label(r, text=desc, bg="#162032", fg="#cbd5e1", font=("Segoe UI", 8), justify="left")
            dl.pack(anchor="w", padx=(14, 0))
            failed_labels.append(dl)

        def _adjust_failed_wrap(e):
            w = max(240, e.width - 36)
            for l in failed_labels:
                if l.winfo_exists():
                    l.config(wraplength=w)
        box.bind("<Configure>", _adjust_failed_wrap)

    def build_opt2_connected_view(self, portal_url, pc_ip, ssid, img_portal):
        for widget in self.opt2_action_frame.winfo_children():
            widget.destroy()

        self.active_opt2_portal_url = portal_url

        # Top row: Left = QR code, Right = Actions & Instructions
        top_row = tk.Frame(self.opt2_action_frame, bg="#0f172a")
        top_row.pack(fill="x", pady=(0, 4))

        # Left Column: Dedicated High-Res QR Code Card
        qr_box = tk.Frame(top_row, bg="#1e293b", padx=10, pady=8, highlightthickness=1, highlightbackground="#38bdf8")
        qr_box.pack(side="left", padx=(0, 12))

        tk.Label(qr_box, text="📲 Scan with Phone Camera", bg="#1e293b", fg="#10b981", font=("Segoe UI", 9, "bold")).pack(pady=(0, 2))
        self.qr_opt2_label = tk.Label(qr_box, bg="#1e293b", cursor="hand2")
        self.qr_opt2_label.pack(pady=2)
        if img_portal:
            self.qr_opt2_label.config(image=img_portal)
            self.qr_opt2_label.image = img_portal
        self.qr_opt2_label.bind("<Button-1>", lambda e: self.show_qr_zoom_modal(getattr(self, "active_opt2_portal_url", None) or portal_url, "Option 3: Phone Hotspot Web Portal QR"))
        lbl_zoom2 = tk.Label(qr_box, text="🔍 Click QR to enlarge", bg="#1e293b", fg="#38bdf8", font=("Segoe UI", 8, "bold"), cursor="hand2")
        lbl_zoom2.pack(pady=(0, 2))
        lbl_zoom2.bind("<Button-1>", lambda e: self.show_qr_zoom_modal(getattr(self, "active_opt2_portal_url", None) or portal_url, "Option 3: Phone Hotspot Web Portal QR"))
        tk.Label(qr_box, text="Tap banner to open Safari / Chrome", bg="#1e293b", fg="#94a3b8", font=("Segoe UI", 8)).pack(pady=(1, 0))

        # Right Column: Live Status & Next Actions
        info_box = tk.Frame(top_row, bg="#0f172a")
        info_box.pack(side="left", fill="both", expand=True)

        tk.Label(
            info_box, text=f"🎉 Connected to '{ssid}' Hotspot!",
            bg="#0f172a", fg="#10b981", font=("Segoe UI", 10, "bold"), anchor="w"
        ).pack(fill="x", pady=(0, 3))

        url_badge = tk.Frame(info_box, bg="#1e293b", padx=8, pady=5, highlightthickness=1, highlightbackground="#0284c7")
        url_badge.pack(fill="x", pady=(0, 6))
        tk.Label(
            url_badge, text=f"🌐 Web Portal URL: {portal_url}  (or http://{AIRBEAM_LOCAL_HOST}:{self.iphone_portal_port})",
            bg="#1e293b", fg="#38bdf8", font=("Segoe UI", 9, "bold"), anchor="w"
        ).pack(side="left")

        # Action Buttons Row (3-column responsive grid)
        btn_act_row = tk.Frame(info_box, bg="#0f172a")
        btn_act_row.pack(fill="x", pady=(0, 6))
        btn_act_row.grid_columnconfigure(0, weight=1)
        btn_act_row.grid_columnconfigure(1, weight=1)
        btn_act_row.grid_columnconfigure(2, weight=1)

        self.btn_copy_portal_url = tk.Button(
            btn_act_row, text="📋 Copy Portal URL", bg="#334155", fg="#f8fafc",
            font=("Segoe UI", 8, "bold"), relief="flat", bd=0, padx=6, pady=4, cursor="hand2",
            highlightthickness=1, highlightbackground="#475569",
            command=self.copy_opt2_portal_url
        )
        self.btn_copy_portal_url.grid(row=0, column=0, sticky="ew", padx=(0, 3), pady=2)
        bind_button_hover(self.btn_copy_portal_url, normal_bg="#334155", hover_bg="#475569", normal_fg="#f8fafc", hover_fg="#ffffff")

        self.btn_open_portal_pc = tk.Button(
            btn_act_row, text="🌐 Open in PC Browser", bg="#0284c7", fg="#ffffff",
            font=("Segoe UI", 8, "bold"), relief="flat", bd=0, padx=6, pady=4, cursor="hand2",
            highlightthickness=1, highlightbackground="#38bdf8",
            command=self.open_opt2_portal_browser
        )
        self.btn_open_portal_pc.grid(row=0, column=1, sticky="ew", padx=(3, 3), pady=2)
        bind_button_hover(self.btn_open_portal_pc, normal_bg="#0284c7", hover_bg="#0369a1", normal_fg="#ffffff", hover_fg="#ffffff")

        self.btn_opt2_switch_port = tk.Button(
            btn_act_row, text=f"🔀 Port: {self.iphone_portal_port}", bg="#1e293b", fg="#a855f7",
            font=("Segoe UI", 8, "bold"), relief="flat", bd=0, padx=6, pady=4, cursor="hand2",
            highlightthickness=1, highlightbackground="#6b21a8",
            command=self.toggle_portal_port
        )
        self.btn_opt2_switch_port.grid(row=0, column=2, sticky="ew", padx=(3, 0), pady=2)
        bind_button_hover(self.btn_opt2_switch_port, normal_bg="#1e293b", hover_bg="#334155", normal_fg="#a855f7", hover_fg="#c084fc")

        # Numbered 4-Step Checklist: Adaptive text wrapping
        guide_box = tk.Frame(info_box, bg="#162032", padx=8, pady=5, highlightthickness=1, highlightbackground="#334155")
        guide_box.pack(fill="x")

        guide_steps = [
            ("📸 Step 1:", "Open Camera on your Phone/Android and scan the QR code to open the Web Portal."),
            ("📥 Step 2 (PC ➔ Mobile):", "Click '+ Add Files for Mobile' below on PC; they appear instantly in browser to Download."),
            ("📤 Step 3 (Mobile ➔ PC):", "In phone browser, tap 'Upload Photos/Files' — they stream to 'Received_From_Mobile/'!"),
            ("📋 Step 4 (Clipboard):", "Sync copied text or links between devices with one tap using clipboard buttons.")
        ]
        opt2_desc_labels = []
        for tag, desc in guide_steps:
            row = tk.Frame(guide_box, bg="#162032")
            row.pack(fill="x", pady=1)
            tk.Label(row, text=tag, bg="#162032", fg="#38bdf8", font=("Segoe UI", 8, "bold")).pack(side="left", anchor="n")
            dl = tk.Label(row, text=" " + desc, bg="#162032", fg="#cbd5e1", font=("Segoe UI", 8), justify="left", anchor="w")
            dl.pack(side="left", fill="x", expand=True)
            opt2_desc_labels.append(dl)

        def _adjust_opt2_conn_wrap(e):
            w = max(180, e.width - 70)
            for l in opt2_desc_labels:
                if l.winfo_exists():
                    l.config(wraplength=w)
        guide_box.bind("<Configure>", _adjust_opt2_conn_wrap)

    def build_opt3_view(self):
        for widget in self.opt3_action_frame.winfo_children():
            widget.destroy()

        ip = get_local_ip()
        portal_url = self.get_universal_portal_url()
        self.active_opt3_portal_url = portal_url
        img_portal = self.generate_qr_image(portal_url, box_size=4, border=2)
        cur_wifi = get_current_wifi_profile() or get_best_home_wifi_profile(self) or "Home Wi-Fi"
        self.update_android_rx_view()

        top_row = tk.Frame(self.opt3_action_frame, bg="#0f172a")
        top_row.pack(fill="x", pady=(0, 4))

        # Left Column: Dedicated High-Res QR Code Card
        qr_box = tk.Frame(top_row, bg="#1e293b", padx=10, pady=8, highlightthickness=1, highlightbackground="#10b981")
        qr_box.pack(side="left", padx=(0, 12))

        tk.Label(qr_box, text="📲 Scan with Phone Camera", bg="#1e293b", fg="#10b981", font=("Segoe UI", 9, "bold")).pack(pady=(0, 2))
        self.qr_opt3_label = tk.Label(qr_box, bg="#1e293b", cursor="hand2")
        self.qr_opt3_label.pack(pady=2)
        if img_portal:
            self.qr_opt3_label.config(image=img_portal)
            self.qr_opt3_label.image = img_portal
        self.qr_opt3_label.bind("<Button-1>", lambda e: self.show_qr_zoom_modal(getattr(self, "active_opt3_portal_url", None) or portal_url, "Option 1: Home Wi-Fi Web Portal QR"))
        lbl_zoom = tk.Label(qr_box, text="🔍 Click QR to enlarge", bg="#1e293b", fg="#38bdf8", font=("Segoe UI", 8, "bold"), cursor="hand2")
        lbl_zoom.pack(pady=(0, 2))
        lbl_zoom.bind("<Button-1>", lambda e: self.show_qr_zoom_modal(getattr(self, "active_opt3_portal_url", None) or portal_url, "Option 1: Home Wi-Fi Web Portal QR"))
        tk.Label(qr_box, text="Tap banner to open Safari or Chrome", bg="#1e293b", fg="#94a3b8", font=("Segoe UI", 8)).pack(pady=(1, 0))

        # Right Column: Live Status & Actions
        info_box = tk.Frame(top_row, bg="#0f172a")
        info_box.pack(side="left", fill="both", expand=True)

        status_txt = f"✅ Active on Wi-Fi: {cur_wifi}  •  PC IP: {ip}"
        self.lbl_opt3_status = tk.Label(
            info_box, text=status_txt,
            bg="#0f172a", fg="#10b981", font=("Segoe UI", 10, "bold"), anchor="w"
        )
        self.lbl_opt3_status.pack(fill="x", pady=(0, 4))

        url_badge = tk.Frame(info_box, bg="#1e293b", padx=8, pady=5, highlightthickness=1, highlightbackground="#0284c7")
        url_badge.pack(fill="x", pady=(0, 4))
        self.lbl_opt3_url = tk.Label(
            url_badge, text=f"🌐 Web Portal: {portal_url}",
            bg="#1e293b", fg="#38bdf8", font=("Segoe UI", 9, "bold"), anchor="w"
        )
        self.lbl_opt3_url.pack(side="left")

        lbl_http_note = tk.Label(
            url_badge, text="🔒 Supports HTTP & HTTPS",
            bg="#1e293b", fg="#38bdf8", font=("Segoe UI", 8, "bold")
        )
        lbl_http_note.pack(side="right")

        shortcut_badge = tk.Frame(info_box, bg="#1e293b", padx=8, pady=4, highlightthickness=1, highlightbackground="#8b5cf6")
        shortcut_badge.pack(fill="x", pady=(0, 6))
        tk.Label(
            shortcut_badge, text=f"⚡ iOS AirDrop Shortcut: Active (http://airbeam.local:{self.iphone_portal_port})",
            bg="#1e293b", fg="#c084fc", font=("Segoe UI", 8, "bold"), anchor="w"
        ).pack(side="left")

        # Action Buttons Row (Responsive 3-column grid)
        btn_row = tk.Frame(info_box, bg="#0f172a")
        btn_row.pack(fill="x", pady=(0, 6))
        btn_row.grid_columnconfigure(0, weight=1)
        btn_row.grid_columnconfigure(1, weight=1)
        btn_row.grid_columnconfigure(2, weight=1)

        self.btn_copy_opt3_url = tk.Button(
            btn_row, text="📋 Copy Portal URL", bg="#334155", fg="#f8fafc",
            font=("Segoe UI", 8, "bold"), relief="flat", bd=0, padx=6, pady=4, cursor="hand2",
            highlightthickness=1, highlightbackground="#475569",
            command=self.copy_opt3_portal_url
        )
        self.btn_copy_opt3_url.grid(row=0, column=0, sticky="ew", padx=(0, 2), pady=2)
        bind_button_hover(self.btn_copy_opt3_url, normal_bg="#334155", hover_bg="#475569", normal_fg="#f8fafc", hover_fg="#ffffff")

        self.btn_open_opt3_pc = tk.Button(
            btn_row, text="🌐 Open in Browser", bg="#0284c7", fg="#ffffff",
            font=("Segoe UI", 8, "bold"), relief="flat", bd=0, padx=6, pady=4, cursor="hand2",
            highlightthickness=1, highlightbackground="#38bdf8",
            command=self.open_opt3_portal_browser
        )
        self.btn_open_opt3_pc.grid(row=0, column=1, sticky="ew", padx=(2, 2), pady=2)
        bind_button_hover(self.btn_open_opt3_pc, normal_bg="#0284c7", hover_bg="#0369a1", normal_fg="#ffffff", hover_fg="#ffffff")

        self.btn_opt3_switch_port = tk.Button(
            btn_row, text=f"🔀 Port: {self.iphone_portal_port}", bg="#1e293b", fg="#a855f7",
            font=("Segoe UI", 8, "bold"), relief="flat", bd=0, padx=6, pady=4, cursor="hand2",
            highlightthickness=1, highlightbackground="#a855f7",
            command=self.toggle_portal_port
        )
        self.btn_opt3_switch_port.grid(row=0, column=2, sticky="ew", padx=(2, 0), pady=2)
        bind_button_hover(self.btn_opt3_switch_port, normal_bg="#1e293b", hover_bg="#334155", normal_fg="#a855f7", hover_fg="#c084fc")

        self.btn_ref_opt3 = tk.Button(
            btn_row, text="🔄 Refresh IP / QR", bg="#1e293b", fg="#38bdf8",
            font=("Segoe UI", 8, "bold"), relief="flat", bd=0, padx=6, pady=4, cursor="hand2",
            highlightthickness=1, highlightbackground="#38bdf8",
            command=self.refresh_opt3_home_portal
        )
        self.btn_ref_opt3.grid(row=1, column=0, sticky="ew", padx=(0, 2), pady=2)
        bind_button_hover(self.btn_ref_opt3, normal_bg="#1e293b", hover_bg="#334155", normal_fg="#38bdf8", hover_fg="#38bdf8")

        self.btn_copy_shortcut_url = tk.Button(
            btn_row, text="⚡ iOS Shortcut", bg="#4c1d95", fg="#e9d5ff",
            font=("Segoe UI", 8, "bold"), relief="flat", bd=0, padx=6, pady=4, cursor="hand2",
            highlightthickness=1, highlightbackground="#8b5cf6",
            command=self.copy_airbeam_shortcut_url
        )
        self.btn_copy_shortcut_url.grid(row=1, column=1, sticky="ew", padx=(2, 2), pady=2)
        bind_button_hover(self.btn_copy_shortcut_url, normal_bg="#4c1d95", hover_bg="#5b21b6", normal_fg="#e9d5ff", hover_fg="#ffffff")

        self.btn_fix_firewall = tk.Button(
            btn_row, text="🛡️ Fix Firewall", bg="#7f1d1d", fg="#fca5a5",
            font=("Segoe UI", 8, "bold"), relief="flat", bd=0, padx=6, pady=4, cursor="hand2",
            highlightthickness=1, highlightbackground="#f87171",
            command=self.launch_firewall_fix
        )
        self.btn_fix_firewall.grid(row=1, column=2, sticky="ew", padx=(2, 0), pady=2)
        bind_button_hover(self.btn_fix_firewall, normal_bg="#7f1d1d", hover_bg="#991b1b", normal_fg="#fca5a5", hover_fg="#ffffff")

        # 4-Step Guide with Adaptive Text Wrapping
        guide_box = tk.Frame(info_box, bg="#162032", padx=8, pady=5, highlightthickness=1, highlightbackground="#334155")
        guide_box.pack(fill="x")

        guide_steps = [
            ("📸 Step 1:", f"Ensure phone or Android is on '{cur_wifi}'. Scan QR with Camera → Tap link."),
            ("📥 Step 2 (PC ➔ Phone):", "Click '+ Add Files' below on PC; they appear instantly in browser!"),
            ("📤 Step 3 (Phone ➔ PC):", "In mobile browser, tap 'Upload Photos/Files' — saves straight to PC!"),
            ("🔒 'Secure Connection' Error?:", "Make sure link starts with 'http://' (NOT 'https://'). If Chrome forces HTTPS, click '🔀 Port' to switch to 8090, or open an Incognito tab!"),
            ("🛡️ Tip:", "If browser says 'Can't reach site', click '🛡️ Fix Firewall' above (runs once as Admin).")
        ]
        desc_labels = []
        for tag, desc in guide_steps:
            row = tk.Frame(guide_box, bg="#162032")
            row.pack(fill="x", pady=1)
            tk.Label(row, text=tag, bg="#162032", fg="#38bdf8", font=("Segoe UI", 8, "bold")).pack(side="left", anchor="n")
            dl = tk.Label(row, text=" " + desc, bg="#162032", fg="#cbd5e1", font=("Segoe UI", 8), justify="left", anchor="w")
            dl.pack(side="left", fill="x", expand=True)
            desc_labels.append(dl)

        def _adjust_opt3_wrap(e):
            w = max(180, e.width - 70)
            for l in desc_labels:
                if l.winfo_exists():
                    l.config(wraplength=w)
        guide_box.bind("<Configure>", _adjust_opt3_wrap)

    def copy_opt3_portal_url(self):
        if getattr(self, "active_opt3_portal_url", None):
            self.clipboard_clear()
            self.clipboard_append(self.active_opt3_portal_url)
            if hasattr(self, "btn_copy_opt3_url"):
                self.btn_copy_opt3_url.config(text="Copied! ✅", fg="#10b981")
                self.after(2000, lambda: self.btn_copy_opt3_url.config(text="📋 Copy Portal URL", fg="#f8fafc"))

    def open_opt3_portal_browser(self):
        url = getattr(self, "active_opt3_portal_url", None) or f"http://127.0.0.1:{self.iphone_portal_port}/index.html"
        try:
            webbrowser.open(url)
        except Exception:
            pass

    def refresh_opt3_home_portal(self):
        self.local_ip = get_local_ip()
        self.build_opt3_view()
        if hasattr(self, "btn_ref_opt3"):
            self.btn_ref_opt3.config(text="Updated! ✅", fg="#10b981")
            self.after(2000, lambda: self.btn_ref_opt3.config(text="🔄 Refresh IP / QR", fg="#38bdf8"))

    def launch_firewall_fix(self):
        bat_candidates = [
            os.path.join(APP_ROOT, "Fix-AirBeam-Firewall.bat"),
            os.path.join(BUNDLE_DIR, "Fix-AirBeam-Firewall.bat"),
            os.path.join(os.path.dirname(APP_ROOT), "Fix-AirBeam-Firewall.bat"),
            os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "Fix-AirBeam-Firewall.bat")),
        ]
        bat = next((b for b in bat_candidates if os.path.exists(b)), None)
        if os.path.exists(bat):
            try:
                import ctypes
                ret = ctypes.windll.shell32.ShellExecuteW(None, "runas", bat, None, None, 1)
                if ret <= 32:
                    subprocess.Popen([bat], shell=True)
            except Exception:
                try:
                    subprocess.Popen([bat], shell=True)
                except Exception as e:
                    messagebox.showerror("Firewall Error", f"Failed to run Fix-AirBeam-Firewall.bat: {e}")
        else:
            messagebox.showinfo("Firewall", "Please run Fix-AirBeam-Firewall.bat in your AirBeam v5.4 folder.")

    def on_phone_hotspot_qr_toggle_changed(self, target_state):
        """Called when the user toggles the Option 3 Phone Hotspot QR switch (Instant & Non-blocking)."""
        lbl_st = getattr(self, "lbl_phone_hotspot_qr_state", None) or getattr(self, "lbl_ios_connect_hotspot_state", None)
        if target_state:
            if lbl_st:
                lbl_st.config(text="ON — Generating Web Portal QR...", fg="#38bdf8")

            def async_portal_worker():
                cur_ip = get_local_ip()
                ssid = "Phone Hotspot"
                try:
                    prof = get_current_wifi_profile()
                    if prof:
                        ssid = prof
                except Exception:
                    pass

                is_valid_ip = bool(cur_ip and not cur_ip.startswith("127.") and not cur_ip.startswith("169.254."))
                portal_url = f"http://{cur_ip}:{self.iphone_portal_port}" if is_valid_ip else self.get_universal_portal_url()
                self.active_opt2_portal_url = portal_url
                img_portal = self.generate_qr_image(portal_url, box_size=4, border=2)

                def update_portal_ui():
                    sw = getattr(self, "phone_hotspot_qr_switch", None) or getattr(self, "ios_connect_hotspot_switch", None)
                    if sw and not getattr(sw, "state", False):
                        return
                    lbl = getattr(self, "lbl_phone_hotspot_qr_state", None) or getattr(self, "lbl_ios_connect_hotspot_state", None)
                    if lbl:
                        if is_valid_ip:
                            lbl.config(text=f"ON — Portal Active at {cur_ip} ('{ssid}')", fg="#10b981")
                        else:
                            lbl.config(text="ON — Wi-Fi waiting for IP... Connect via [ 📶 Open Wi-Fi Menu ]", fg="#f59e0b")
                    self.build_opt2_connected_view(portal_url, cur_ip, ssid, img_portal)

                self.after(0, update_portal_ui)

            threading.Thread(target=async_portal_worker, daemon=True).start()
        else:
            self.active_opt2_portal_url = None
            if lbl_st:
                lbl_st.config(
                    text="OFF (Connect PC to Phone Hotspot, then flip ON to show Web Portal QR)",
                    fg="#94a3b8"
                )
            self.build_opt2_disconnected_view()

    def open_windows_wifi_flyout(self):
        """Open the native Windows 10/11 Wi-Fi available networks menu directly."""
        try:
            subprocess.Popen(["explorer.exe", "ms-availablenetworks:"], shell=False)
        except Exception:
            try:
                os.system("start ms-availablenetworks:")
            except Exception:
                pass

    def refresh_phone_hotspot_qr(self):
        """Manually re-probe local IP and re-render Option 3 QR code (Non-blocking)."""
        lbl_st = getattr(self, "lbl_phone_hotspot_qr_state", None) or getattr(self, "lbl_ios_connect_hotspot_state", None)
        if lbl_st:
            lbl_st.config(text="Refreshing IP & QR...", fg="#38bdf8")

        def async_ref_worker():
            cur_ip = get_local_ip()
            ssid = "Phone Hotspot"
            try:
                prof = get_current_wifi_profile()
                if prof:
                    ssid = prof
            except Exception:
                pass

            is_valid_ip = bool(cur_ip and not cur_ip.startswith("127.") and not cur_ip.startswith("169.254."))
            portal_url = f"http://{cur_ip}:{self.iphone_portal_port}" if is_valid_ip else self.get_universal_portal_url()
            self.active_opt2_portal_url = portal_url
            img_portal = self.generate_qr_image(portal_url, box_size=4, border=2)

            def update_ref_ui():
                qr_sw = getattr(self, "phone_hotspot_qr_switch", None) or getattr(self, "ios_connect_hotspot_switch", None)
                if qr_sw and getattr(qr_sw, "state", False):
                    lbl = getattr(self, "lbl_phone_hotspot_qr_state", None) or getattr(self, "lbl_ios_connect_hotspot_state", None)
                    if lbl:
                        if is_valid_ip:
                            lbl.config(text=f"ON — Refreshed: {cur_ip} ('{ssid}')", fg="#10b981")
                        else:
                            lbl.config(text="ON — Waiting for Wi-Fi IP... Check Wi-Fi connection.", fg="#f59e0b")
                    self.build_opt2_connected_view(portal_url, cur_ip, ssid, img_portal)
                else:
                    if qr_sw:
                        qr_sw.set_state(True, trigger_callback=True)
                    else:
                        self.on_phone_hotspot_qr_toggle_changed(True)

            self.after(0, update_ref_ui)

        threading.Thread(target=async_ref_worker, daemon=True).start()

    def toggle_connect_to_iphone_hotspot(self, target_state):
        """Legacy compatibility wrapper redirecting to on_phone_hotspot_qr_toggle_changed."""
        self.on_phone_hotspot_qr_toggle_changed(target_state)

    def toggle_pwd_visibility(self):
        """Legacy compatibility no-op."""
        pass

    def load_iphone_hotspot_config(self):
        if os.path.exists(IPHONE_CONFIG_FILE):
            try:
                with open(IPHONE_CONFIG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self.iphone_hotspot_ssid = data.get("ssid", "iPhone")
                    self.iphone_hotspot_password = data.get("password", "")
            except Exception:
                pass

    def save_iphone_hotspot_config(self):
        try:
            with open(IPHONE_CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump({"ssid": self.iphone_hotspot_ssid, "password": self.iphone_hotspot_password}, f, indent=2)
        except Exception:
            pass

    def open_iphone_received_folder(self):
        os.makedirs(self.iphone_received_dir, exist_ok=True)
        try:
            os.startfile(self.iphone_received_dir)
        except Exception:
            subprocess.Popen(["explorer.exe", self.iphone_received_dir])

    def clear_ios_staged_files(self):
        if getattr(self, "is_sending", False):
            return
        count = len(getattr(self, "selected_files", []))
        if count == 0:
            messagebox.showinfo("No Files", "There are no staged files for iPhone to clear.")
            return
        old_files = list(self.selected_files)
        self.selected_files.clear()
        self.refresh_file_list()
        self.update_ios_files_summary()
        for f in old_files:
            self.cleanup_temp_zip(f)
        messagebox.showinfo("Files Cleared", f"Cleared {count} staged file(s). iPhone Safari will now show 0 files.")

    def clear_iphone_received_folder(self):
        os.makedirs(self.iphone_received_dir, exist_ok=True)
        try:
            items = os.listdir(self.iphone_received_dir)
        except Exception:
            items = []

        if not items:
            messagebox.showinfo("Folder Empty", "The 'Received_From_iPhone' folder is already empty! No uploaded files to clear.")
            return

        total_bytes = 0
        file_paths = []
        for name in items:
            fp = os.path.join(self.iphone_received_dir, name)
            if os.path.isfile(fp):
                total_bytes += os.path.getsize(fp)
                file_paths.append(fp)
            elif os.path.isdir(fp):
                file_paths.append(fp)

        ans = messagebox.askyesno(
            "Clear Uploaded Files",
            f"Are you sure you want to permanently delete all {len(file_paths)} uploaded file(s) ({format_bytes(total_bytes)}) in 'Received_From_iPhone'?"
        )
        if not ans:
            return

        deleted = 0
        for fp in file_paths:
            try:
                if os.path.isfile(fp):
                    os.remove(fp)
                    deleted += 1
                elif os.path.isdir(fp):
                    shutil.rmtree(fp, ignore_errors=True)
                    deleted += 1
            except Exception:
                pass

        self.update_ios_files_summary()
        messagebox.showinfo("Files Deleted", f"Successfully cleared {deleted} uploaded file(s) from 'Received_From_iPhone'.")

    def update_ios_files_summary(self):
        if not hasattr(self, "lbl_ios_files_summary"):
            return
        staged_count = len(getattr(self, "selected_files", []))
        staged_bytes = sum(os.path.getsize(f) for f in self.selected_files if os.path.isfile(f))

        ios_recv_count = 0
        ios_recv_bytes = 0
        try:
            if os.path.exists(self.iphone_received_dir):
                for name in os.listdir(self.iphone_received_dir):
                    fp = os.path.join(self.iphone_received_dir, name)
                    if os.path.isfile(fp):
                        ios_recv_count += 1
                        ios_recv_bytes += os.path.getsize(fp)
        except Exception:
            pass

        android_recv_count = 0
        android_recv_bytes = 0
        try:
            if os.path.exists(self.android_received_dir):
                for name in os.listdir(self.android_received_dir):
                    fp = os.path.join(self.android_received_dir, name)
                    if os.path.isfile(fp):
                        android_recv_count += 1
                        android_recv_bytes += os.path.getsize(fp)
        except Exception:
            pass

        text = (
            f"📤 Staged for Mobile: {staged_count} file(s) ({format_bytes(staged_bytes)})  •  "
            f"📥 iPhone Uploads: {ios_recv_count} file(s) ({format_bytes(ios_recv_bytes)})  •  "
            f"📥 Android Uploads: {android_recv_count} file(s) ({format_bytes(android_recv_bytes)})"
        )
        self.lbl_ios_files_summary.config(text=text)

    def beam_clipboard_to_ios(self):
        txt = self.get_clipboard_safe()
        if not txt or not txt.strip():
            messagebox.showinfo("Clipboard Empty", "Your Windows clipboard is empty. Copy text or a link first!")
            return
        messagebox.showinfo("Clipboard Ready", f"Windows Clipboard is now live in the Web Portal!\n\nContent:\n{txt[:120]}...\n\nOpen Safari or Chrome on your device to copy or open the link.")

    def reset_ios_qr_placeholders(self):
        portal_url = self.get_universal_portal_url()
        dummy_wifi = self.generate_qr_image("WIFI:T:WPA;S:AirBeamHotspot;P:airbeam123;;", box_size=4, border=2)
        dummy_portal = self.generate_qr_image(portal_url, box_size=4, border=2)
        if dummy_wifi:
            self.qr_ios_wifi_label.config(image=dummy_wifi)
            self.qr_ios_wifi_label.image = dummy_wifi
        if dummy_portal:
            self.qr_ios_portal_label.config(image=dummy_portal)
            self.qr_ios_portal_label.image = dummy_portal

    def refresh_ios_qr_codes(self):
        ip = get_local_ip()
        portal_url = f"http://{ip}:{self.iphone_portal_port}" if (ip and not ip.startswith("127.")) else self.get_universal_portal_url()
        img = self.generate_qr_image(portal_url, box_size=4, border=2)
        if img:
            self.qr_ios_portal_label.config(image=img)
            self.qr_ios_portal_label.image = img
            self.lbl_ios_win_hotspot_creds.config(text=f"Direct Portal URL: {portal_url} (or http://{AIRBEAM_LOCAL_HOST}:{self.iphone_portal_port})")
        messagebox.showinfo("Portal Refreshed", f"iOS Portal QR Code refreshed for IP: {ip}\nURL: {portal_url}")

    def get_clipboard_safe(self):
        try:
            return self.clipboard_get()
        except Exception:
            return ""

    def set_clipboard_safe(self, text):
        try:
            self.after(0, lambda: (self.clipboard_clear(), self.clipboard_append(text)))
        except Exception:
            pass

    def record_ios_stream_bytes(self, num_bytes, is_upload=False):
        now = time.time()
        self.ios_bytes_in_window += num_bytes
        dt = now - self.last_ios_sample_time
        if dt >= 0.5:
            cur_speed = self.ios_bytes_in_window / dt
            self.ios_bytes_in_window = 0
            self.last_ios_sample_time = now
            if self.ios_ema_speed <= 0.0:
                self.ios_ema_speed = cur_speed
            else:
                self.ios_ema_speed = 0.3 * cur_speed + 0.7 * self.ios_ema_speed

            spd_mb = self.ios_ema_speed / (1024 * 1024)
            spd_mbps = (self.ios_ema_speed * 8) / (1000 * 1000)
            tag = "⬆️ Uploading from iPhone" if is_upload else "⬇️ Downloading to iPhone"
            spd_text = f"⚡ {tag}: {spd_mb:.1f} MB/s ({spd_mbps:.0f} Mbps)"
            if hasattr(self, "lbl_ios_live_speed"):
                self.after(0, lambda: self.lbl_ios_live_speed.config(text=spd_text))

    def update_ios_upload_progress(self, filename: str, bytes_received: int, total_bytes: int, start_time: float):
        now = time.time()
        elapsed = max(0.001, now - start_time)
        cur_speed = bytes_received / elapsed
        spd_mb = cur_speed / (1024 * 1024)
        pct = min(100, int((bytes_received / total_bytes) * 100)) if total_bytes > 0 else 0
        eta = int((total_bytes - bytes_received) / cur_speed) if cur_speed > 0 else 0

        # Throttle GUI update to once every 0.1s to maintain high performance
        last_up = getattr(self, "_last_ios_prog_gui_update", 0.0)
        if now - last_up < 0.1 and bytes_received < total_bytes:
            return
        self._last_ios_prog_gui_update = now

        rec_mb = bytes_received / (1024 * 1024)
        tot_mb = total_bytes / (1024 * 1024)
        status_txt = f"📥 Receiving '{filename}': {rec_mb:.1f} / {tot_mb:.1f} MB ({pct}%) • {spd_mb:.1f} MB/s • ETA: {eta}s"

        def _gui():
            if hasattr(self, "ios_upload_progress_bar") and self.ios_upload_progress_bar.winfo_exists():
                self.ios_upload_progress_bar.config(value=pct)
            if hasattr(self, "lbl_ios_upload_progress") and self.lbl_ios_upload_progress.winfo_exists():
                self.lbl_ios_upload_progress.config(text=status_txt, fg="#38bdf8")
            if hasattr(self, "lbl_ios_live_speed") and self.lbl_ios_live_speed.winfo_exists():
                self.lbl_ios_live_speed.config(text=f"⚡ Live Transfer: {rec_mb:.1f}/{tot_mb:.1f} MB ({pct}%) • {spd_mb:.1f} MB/s")

        self.after(0, _gui)

    def complete_ios_upload_progress(self, filename: str, total_bytes: int, start_time: float):
        elapsed = max(0.001, time.time() - start_time)
        spd_mb = (total_bytes / elapsed) / (1024 * 1024) if elapsed > 0 else 0.0
        tot_mb = total_bytes / (1024 * 1024)
        status_txt = f"✅ Received '{filename}' ({tot_mb:.1f} MB) in {elapsed:.1f}s at {spd_mb:.1f} MB/s"

        def _gui():
            if hasattr(self, "ios_upload_progress_bar") and self.ios_upload_progress_bar.winfo_exists():
                self.ios_upload_progress_bar.config(value=100)
            if hasattr(self, "lbl_ios_upload_progress") and self.lbl_ios_upload_progress.winfo_exists():
                self.lbl_ios_upload_progress.config(text=status_txt, fg="#10b981")
            if hasattr(self, "lbl_ios_live_speed") and self.lbl_ios_live_speed.winfo_exists():
                self.lbl_ios_live_speed.config(text=f"⚡ Transfer Complete: {tot_mb:.1f} MB at {spd_mb:.1f} MB/s")

        self.after(0, _gui)

    def add_files(self):
        files = filedialog.askopenfilenames(title="Select files to beam")
        if files:
            for f in files:
                if f not in self.selected_files:
                    self.selected_files.append(f)
            self.refresh_file_list()

    def add_folder(self):
        folder = filedialog.askdirectory(title="Select folder to beam")
        if folder:
            self._stage_folder_async(folder, target="main")

    def clear_files(self):
        if self.is_sending: return
        old_files = list(self.selected_files)
        self.selected_files.clear()
        self.refresh_file_list()
        self.update_ios_files_summary()
        for f in old_files:
            self.cleanup_temp_zip(f)

    def refresh_file_list(self):
        if hasattr(self, "listbox_files") and self.listbox_files.winfo_exists():
            self.listbox_files.delete(0, tk.END)
        if hasattr(self, "listbox_ios_files") and self.listbox_ios_files.winfo_exists() and self.listbox_ios_files is not self.listbox_files:
            self.listbox_ios_files.delete(0, tk.END)

        total_bytes = 0
        if not self.selected_files:
            empty_msg = "   📂  No files staged yet. Drag & drop files or folders here, or click '+ Add Files'"
            if hasattr(self, "listbox_files") and self.listbox_files.winfo_exists():
                self.listbox_files.config(fg="#64748B")
                self.listbox_files.insert(tk.END, empty_msg)
                try:
                    self.listbox_files.itemconfig(0, fg="#64748B")
                except Exception:
                    pass
            if hasattr(self, "listbox_ios_files") and self.listbox_ios_files.winfo_exists() and self.listbox_ios_files is not self.listbox_files:
                self.listbox_ios_files.config(fg="#64748B")
                self.listbox_ios_files.insert(tk.END, empty_msg)
                try:
                    self.listbox_ios_files.itemconfig(0, fg="#64748B")
                except Exception:
                    pass
        else:
            if hasattr(self, "listbox_files") and self.listbox_files.winfo_exists():
                self.listbox_files.config(fg="#F8FAFC")
            if hasattr(self, "listbox_ios_files") and self.listbox_ios_files.winfo_exists() and self.listbox_ios_files is not self.listbox_files:
                self.listbox_ios_files.config(fg="#F8FAFC")
            for f in self.selected_files:
                try:
                    size = os.path.getsize(f)
                    total_bytes += size
                    item_str = format_file_list_entry(f, size)
                except Exception:
                    item_str = format_file_list_entry(f)

                if hasattr(self, "listbox_files") and self.listbox_files.winfo_exists():
                    self.listbox_files.insert(tk.END, item_str)
                if hasattr(self, "listbox_ios_files") and self.listbox_ios_files.winfo_exists() and self.listbox_ios_files is not self.listbox_files:
                    self.listbox_ios_files.insert(tk.END, item_str)

        count = len(self.selected_files)
        size_str = format_bytes(total_bytes)
        status_txt = f"{count} files selected ({size_str}) — Drag & drop files anywhere in window or click '+ Add Files' above"

        if hasattr(self, "lbl_total_size") and self.lbl_total_size.winfo_exists():
            self.lbl_total_size.config(text=status_txt)
        if hasattr(self, "lbl_ios_total_size") and self.lbl_ios_total_size.winfo_exists() and self.lbl_ios_total_size is not self.lbl_total_size:
            self.lbl_ios_total_size.config(text=status_txt)

        self.update_ios_files_summary()

    # --- Discovery & Hotspot Handover Coordinator ---
    def start_discovery_coordinator(self):
        def coordinator_loop():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            except Exception:
                pass
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(1.5)
            try:
                sock.bind(("", UDP_PORT))
            except Exception as e:
                print(f"UDP discovery coordinator socket bind warning: {e}")

            while getattr(self, "_is_alive", True):
                now = time.time()
                # 1. Fallback / Resend timers (ONLY in LAPTOP_HOTSPOT mode!)
                try:
                    mode = self.connection_mode.get()
                except Exception:
                    break
                if not self.is_sending and mode == "LAPTOP_HOTSPOT":
                    if self.hotspot_state == "WAITING_5GHZ" and (now - self.handover_sent_time) >= 10.0:
                        print("5 GHz handover timed out (10s) with no connection. Auto-falling back to 2.4 GHz hotspot...")
                        self.after(0, self.switch_to_24ghz_hotspot)
                    elif self.hotspot_state == "WAITING_24GHZ" and (now - self.handover_sent_time) >= 8.0:
                        self.handover_sent_time = now
                        target_ip = self.tablet_router_ip or self.entry_ip.get().strip()
                        if self.hotspot_info and target_ip and not target_ip.startswith("Searching") and not target_ip.startswith("192.168.137.") and not target_ip.startswith("192.168.43."):
                            ssid = str(self.hotspot_info["ssid"]).strip()
                            passphrase = str(self.hotspot_info["passphrase"]).strip()
                            host_ip = str(self.hotspot_info.get("host_ip", "192.168.137.1")).strip()
                            re_msg = f"AIRBEAM_HOTSPOT_HANDOVER|{ssid}|{passphrase}|{host_ip}|2.4GHz".encode("utf-8")
                            try:
                                sock.sendto(re_msg, (target_ip, UDP_PORT))
                            except Exception:
                                pass

                # 2. Broadcast discovery across all subnets
                try:
                    sock.sendto(b"AIRBEAM_DISCOVER", ("255.255.255.255", UDP_PORT))
                    sock.sendto(b"AIRBEAM_DISCOVER", ("192.168.43.1", UDP_PORT))
                    sock.sendto(b"AIRBEAM_DISCOVER", ("192.168.43.255", UDP_PORT))
                    sock.sendto(b"AIRBEAM_DISCOVER", ("192.168.137.255", UDP_PORT))
                    if self.local_ip and "." in self.local_ip:
                        subnet_bcast = self.local_ip.rsplit(".", 1)[0] + ".255"
                        sock.sendto(b"AIRBEAM_DISCOVER", (subnet_bcast, UDP_PORT))

                    # Direct unicast probe to candidates if available
                    for target_candidate in (self.tablet_router_ip, self.entry_ip.get().strip()):
                        if target_candidate and not target_candidate.startswith("Searching") and not target_candidate.startswith("192.168.137.") and not target_candidate.startswith("192.168.43."):
                            try:
                                sock.sendto(b"AIRBEAM_DISCOVER", (target_candidate, UDP_PORT))
                            except Exception:
                                pass

                    # Broadcast PC-to-PC discovery announcement
                    pc_ping = f"AIRBEAM_PC_PING|{self.session_node_id}|{socket.gethostname()}|{self.local_ip}".encode("utf-8")
                    sock.sendto(pc_ping, ("255.255.255.255", UDP_PORT))
                    sock.sendto(pc_ping, ("192.168.137.255", UDP_PORT))
                    if self.local_ip and "." in self.local_ip:
                        sock.sendto(pc_ping, (subnet_bcast, UDP_PORT))
                except Exception:
                    pass

                # 3. Receive incoming UDP packets
                try:
                    data, addr = sock.recvfrom(2048)
                    text = data.decode("utf-8", errors="ignore").strip()

                    all_local = get_all_local_ips()
                    all_local.add(self.local_ip)

                    if text.startswith("AIRBEAM_PC_PING"):
                        parts = text.split("|")
                        if len(parts) > 2 and len(parts[1]) == 8:
                            node_id = parts[1]
                            peer_name = parts[2]
                        else:
                            node_id = None
                            peer_name = parts[1] if len(parts) > 1 else "AirBeam PC"
                        peer_ip = addr[0]

                        if node_id != self.session_node_id and peer_ip not in all_local and not peer_ip.startswith("127."):
                            self.discovered_pcs[peer_ip] = {"hostname": peer_name, "ip": peer_ip, "time": time.time()}
                            pong = f"AIRBEAM_PC_PONG|{self.session_node_id}|{socket.gethostname()}|{self.local_ip}".encode("utf-8")
                            try:
                                sock.sendto(pong, (peer_ip, UDP_PORT))
                            except Exception:
                                pass
                            self.after(0, self.update_discovered_pcs_ui)

                    elif text.startswith("AIRBEAM_PC_PONG") or text.startswith("AIRBEAM_PC_ACK"):
                        parts = text.split("|")
                        if len(parts) > 2 and len(parts[1]) == 8:
                            node_id = parts[1]
                            peer_name = parts[2]
                        else:
                            node_id = None
                            peer_name = parts[1] if len(parts) > 1 else "AirBeam PC"
                        peer_ip = addr[0]

                        if node_id != self.session_node_id and peer_ip not in all_local and not peer_ip.startswith("127."):
                            self.discovered_pcs[peer_ip] = {"hostname": peer_name, "ip": peer_ip, "time": time.time()}
                            self.after(0, self.update_discovered_pcs_ui)

                    elif text.startswith("AIRBEAM_ACK"):
                        parts = text.split("|")
                        model = parts[1] if len(parts) > 1 else "Android Device"
                        tablet_ip = addr[0]

                        if tablet_ip.startswith("192.168.43."):
                            self.after(0, lambda m=model, ip=tablet_ip: self.on_tablet_hotspot_ready(m, ip))
                        elif tablet_ip.startswith("192.168.137."):
                            self.after(0, lambda m=model, ip=tablet_ip: self.on_hotspot_ready(m, ip))
                        else:
                            self.tablet_router_ip = tablet_ip
                            self.after(0, lambda m=model, ip=tablet_ip: self.on_router_discovered(m, ip))

                    elif text.startswith("AIRBEAM_HOTSPOT_READY"):
                        parts = text.split("|")
                        model = parts[1] if len(parts) > 1 else "Android Device"
                        tablet_ip = addr[0]
                        if tablet_ip.startswith("192.168.43."):
                            self.after(0, lambda m=model, ip=tablet_ip: self.on_tablet_hotspot_ready(m, ip))
                        else:
                            self.after(0, lambda m=model, ip=tablet_ip: self.on_hotspot_ready(m, ip))

                    elif text.startswith("AIRBEAM_NEED_24GHZ"):
                        if self.connection_mode.get() == "LAPTOP_HOTSPOT":
                            parts = text.split("|")
                            model = parts[1] if len(parts) > 1 else "Android Device"
                            print(f"Received AIRBEAM_NEED_24GHZ from {model} ({addr[0]}). Switching hotspot to 2.4 GHz...")
                            self.after(0, self.switch_to_24ghz_hotspot)

                except socket.timeout:
                    pass
                except Exception:
                    pass

                # 4. Check for connected Android device (strictly excluding this PC's own IPs)
                if not self.is_sending:
                    try:
                        all_local_now = get_all_local_ips()
                        hip = find_hotspot_device_ip()
                        if hip and hip not in all_local_now:
                            current_val = self.entry_ip.get().strip()
                            if hip.startswith("192.168.43.") or hip.startswith("10.150."):
                                if current_val != hip or self.hotspot_state != "CONNECTED":
                                    self.after(0, lambda ip=hip: self.on_tablet_hotspot_ready("Android Device", ip))
                            elif hip.startswith("192.168.137."):
                                if current_val != hip or self.hotspot_state != "CONNECTED":
                                    self.after(0, lambda ip=hip: self.on_hotspot_ready("Android Device", ip))
                            else:
                                self.tablet_router_ip = hip
                                if current_val != hip:
                                    self.after(0, lambda ip=hip: self.on_router_discovered("Android Device", ip))
                    except Exception:
                        pass

                time.sleep(1.0)

        threading.Thread(target=coordinator_loop, daemon=True).start()

    def on_router_discovered(self, model, ip):
        mode = self.connection_mode.get()
        if mode == "WIFI_ROUTER":
            self.entry_ip.delete(0, tk.END)
            self.entry_ip.insert(0, ip)
            self.lbl_device_status.config(
                text=f"🏠 Home Wi-Fi: Found {model} ({ip}). Ready to beam!",
                style="StatusSuccess.TLabel"
            )
        elif mode == "LAPTOP_HOTSPOT":
            current = self.entry_ip.get().strip()
            if not current.startswith("192.168.137.") and not current.startswith("192.168.43."):
                self.entry_ip.delete(0, tk.END)
                self.entry_ip.insert(0, ip)
                if self.hotspot_state == "IDLE":
                    self.lbl_device_status.config(
                        text=f"Found: {model} on router ({ip}). Upgrading to Laptop Hotspot...",
                        style="StatusPending.TLabel"
                    )
            if not self.is_sending and self.hotspot_state == "IDLE":
                self.tablet_router_ip = ip
                self.negotiate_hotspot_bypass(preferred_band="5GHz")
        elif mode == "TABLET_HOTSPOT":
            cur_wifi = get_current_wifi_connection()
            if (cur_wifi and cur_wifi.lower() == "airbeam") or getattr(self, "connected_to_airbeam", False) or self.hotspot_state == "CONNECTED":
                return
            # Android found on Home Wi-Fi router: populate its live IP so sending works immediately,
            # while still letting the user flip the 5 GHz Hotspot toggle anytime!
            self.tablet_router_ip = ip
            current = self.entry_ip.get().strip()
            if not current or current.startswith("Searching") or current == "10.150.131.50" or current in get_all_local_ips() or current != ip:
                self.entry_ip.delete(0, tk.END)
                self.entry_ip.insert(0, ip)
            self.lbl_device_status.config(
                text=f"🏠 Found {model} on Home Wi-Fi ({ip}) — Ready to beam! (Or turn ON Android Hotspot for 5 GHz)",
                style="StatusSuccess.TLabel"
            )

    def trigger_hotspot_handover(self, preferred_band=None):
        self.hotspot_state = "IDLE"
        band = preferred_band or "5GHz"
        self.negotiate_hotspot_bypass(preferred_band=band)

    def switch_to_24ghz_hotspot(self):
        if self.hotspot_state in ("SWITCHING_24GHZ", "WAITING_24GHZ", "CONNECTED") or self.is_sending:
            return
        self.hotspot_state = "SWITCHING_24GHZ"
        self.lbl_device_status.config(
            text="Switched to 2.4 GHz direct hotspot (5 GHz not visible on Android). Connecting...",
            style="StatusPending.TLabel"
        )
        self.negotiate_hotspot_bypass(preferred_band="2.4GHz")

    def negotiate_hotspot_bypass(self, preferred_band="5GHz"):
        if self.connection_mode.get() != "LAPTOP_HOTSPOT":
            return
        if self.is_sending or self.hotspot_state == "CONNECTED":
            return

        def worker():
            with self.hotspot_lock:
                if self.is_negotiating:
                    return
                self.is_negotiating = True

            try:
                target_ip = self.tablet_router_ip or self.entry_ip.get().strip()
                if not target_ip or target_ip.startswith("Searching"):
                    return

                band_str = "5 GHz" if preferred_band == "5GHz" else "2.4 GHz"
                self.after(0, lambda: self.lbl_device_status.config(
                    text=f"Starting Windows {band_str} Mobile Hotspot...", style="StatusPending.TLabel"
                ))

                info = WindowsHotspotController.ensure_hotspot_active(preferred_band=preferred_band)
                if not info or not info.get("enabled"):
                    self.after(0, lambda: self.lbl_device_status.config(
                        text="Hotspot couldn't start automatically. Using standard Wi-Fi.", style="StatusPending.TLabel"
                    ))
                    self.hotspot_state = "IDLE"
                    return

                self.hotspot_info = info
                ssid = str(info["ssid"]).strip()
                passphrase = str(info["passphrase"]).strip()
                host_ip = str(info.get("host_ip", "192.168.137.1")).strip()

                self.current_handover_band = preferred_band
                self.handover_sent_time = time.time()
                self.hotspot_state = "WAITING_5GHZ" if preferred_band == "5GHz" else "WAITING_24GHZ"

                status_msg = (
                    f"Hotspot active ({ssid}). Sending 5 GHz handover to Android..."
                    if preferred_band == "5GHz"
                    else "Switched to 2.4 GHz direct hotspot (5 GHz not visible on Android). Connecting..."
                )
                self.after(0, lambda m=status_msg: self.lbl_device_status.config(
                    text=m, style="StatusHotspot.TLabel"
                ))

                # Send AIRBEAM_HOTSPOT_HANDOVER|<ssid>|<passphrase>|<host_ip>|<preferred_band>
                handover_msg = f"AIRBEAM_HOTSPOT_HANDOVER|{ssid}|{passphrase}|{host_ip}|{preferred_band}".encode("utf-8")
                try:
                    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    s.sendto(handover_msg, (target_ip, UDP_PORT))
                    s.close()
                except Exception as e:
                    print(f"Error sending handover packet: {e}")

            finally:
                with self.hotspot_lock:
                    self.is_negotiating = False

        threading.Thread(target=worker, daemon=True).start()

    def on_hotspot_ready(self, model, ip):
        if ip.startswith("192.168.43."):
            self.on_tablet_hotspot_ready(model, ip)
            return
        self.hotspot_state = "CONNECTED"
        self.entry_ip.delete(0, tk.END)
        self.entry_ip.insert(0, ip)
        band_disp = self.current_handover_band or "Direct"
        self.lbl_device_status.config(
            text=f"🚀 {band_disp} Laptop Hotspot: {model} ({ip}) — Connected!",
            style="StatusHotspot.TLabel"
        )

    def _on_ping_success(self, ip, port, rtt, is_on_airbeam=False):
        self.entry_ip.delete(0, tk.END)
        self.entry_ip.insert(0, ip)
        if is_on_airbeam or ip.startswith("192.168.43.") or ip.startswith("10.150."):
            self.on_tablet_hotspot_ready("samsung SM-T505N", ip)
            try:
                self.hotspot_switch.set_state(True, trigger_callback=False)
                self.lbl_hotspot_toggle_state.config(text="ON (Connected)", fg="#10b981")
            except Exception:
                pass
        elif ip.startswith("192.168.137."):
            self.on_hotspot_ready("samsung SM-T505N", ip)
        else:
            self.lbl_device_status.config(
                text=f"Connected to {ip} (Wi-Fi, {rtt:.1f}ms) — Ready!",
                style="StatusSuccess.TLabel"
            )
        messagebox.showinfo("Success", f"Connected to {ip}:{port}!\nPing: {rtt:.1f} ms\nHigh-speed transfer ready!")

    def ping_target(self):
        target = self.entry_ip.get().strip()
        mode = self.connection_mode.get()

        def worker():
            local_ips = get_all_local_ips()
            cur_wifi = get_current_wifi_connection()
            is_on_airbeam = bool((cur_wifi and cur_wifi.lower() == "airbeam") or getattr(self, "connected_to_airbeam", False))

            # Collect candidates in priority order (strictly excluding this PC's own local IPs)
            candidates = []
            router_ip = getattr(self, "tablet_router_ip", None)
            if router_ip and router_ip not in local_ips and router_ip != "10.150.131.50":
                candidates.append(router_ip)
            gw = get_wifi_gateway_ip()
            if gw and gw not in local_ips and gw not in candidates:
                candidates.append(gw)
            if "192.168.43.1" not in local_ips and "192.168.43.1" not in candidates:
                candidates.append("192.168.43.1")
            for mh in ("airbeam-android.local", "airbeam-tablet.local", "airbeam.local"):
                try:
                    mdns = socket.gethostbyname(mh)
                    if mdns and mdns not in local_ips and mdns not in candidates and not mdns.startswith(("127.", "169.254.", "192.168.100.")):
                        candidates.append(mdns)
                except Exception:
                    pass
            if "10.150.131.50" not in local_ips and "10.150.131.50" not in candidates:
                candidates.append("10.150.131.50")

            if target and not target.startswith("Searching") and len(target.split('.')) == 4 and target not in local_ips:
                # Prioritize testing target directly!
                candidates.insert(0, target)

            found_ip = None
            found_port = None
            found_rtt = 0.0

            for cand in candidates:
                if cand in local_ips:
                    continue
                for port in (NIO_PORT,):
                    try:
                        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                        s.settimeout(0.4)
                        t0 = time.time()
                        if s.connect_ex((cand, port)) == 0:
                            found_rtt = (time.time() - t0) * 1000
                            found_ip = cand
                            found_port = port
                            s.close()
                            break
                        s.close()
                    except Exception:
                        pass
                if found_ip:
                    break

            if found_ip:
                self.after(0, lambda ip=found_ip, p=found_port, rtt=found_rtt: self._on_ping_success(ip, p, rtt, is_on_airbeam))
                return

            # Broadcast discovery on UDP
            try:
                ds = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                ds.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                ds.sendto(b"AIRBEAM_DISCOVER", ("255.255.255.255", UDP_PORT))
                ds.sendto(b"AIRBEAM_DISCOVER", ("192.168.43.255", UDP_PORT))
                ds.close()
            except Exception:
                pass

            time.sleep(0.3)
            gw2 = get_wifi_gateway_ip()
            if gw2:
                for p in (NIO_PORT, 8080):
                    try:
                        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                        s.settimeout(0.4)
                        t0 = time.time()
                        if s.connect_ex((gw2, p)) == 0:
                            rtt = (time.time() - t0) * 1000
                            s.close()
                            self.after(0, lambda ip=gw2, port=p, r=rtt: self._on_ping_success(ip, port, r, is_on_airbeam))
                            return
                        s.close()
                    except Exception:
                        pass

            if mode == "TABLET_HOTSPOT" or is_on_airbeam:
                self.after(0, lambda: messagebox.showerror(
                    "Android Hotspot Not Reachable",
                    f"Could not connect to Android at {target or '192.168.43.1'}.\n\n"
                    "Please check:\n"
                    "1. Is Mobile Hotspot turned ON on your Android device (5 GHz preferred)?\n"
                    "2. Is your PC Wi-Fi connected to 'airbeam'?\n"
                    "3. Is the AirBeam Receiver app open on your Android screen?"
                ))
            elif mode == "LAPTOP_HOTSPOT":
                self.after(0, lambda: self.lbl_device_status.config(text="Scanning Laptop Hotspot subnet...", style="StatusPending.TLabel"))
                hip = find_hotspot_device_ip()
                if hip:
                    self.after(0, lambda: self.on_hotspot_ready("samsung SM-T505N", hip))
                    self.after(0, lambda: messagebox.showinfo("Found Hotspot Device", f"Found Android at {hip}:7777!\nReady to beam."))
                else:
                    self.after(0, lambda: messagebox.showerror(
                        "Device Not Found",
                        f"Could not reach {target}:7777 and no Android device responded on Laptop Hotspot.\n\n"
                        "1. Ensure AirBeam Receiver is opened on your Android screen.\n"
                        "2. In the Android app, ensure 'Laptop AP' mode is selected."
                    ))
            else:
                self.after(0, lambda: messagebox.showerror(
                    "Device Not Found",
                    f"Could not reach {target}:7777 on your home Wi-Fi network.\n\n"
                    "1. Ensure both PC and Android are connected to the same Wi-Fi router.\n"
                    "2. Check the IP shown on your Android's AirBeam screen and enter it manually."
                ))

        threading.Thread(target=worker, daemon=True).start()

    # --- Transfer Controls ---
    def toggle_pause(self):
        if not self.is_sending: return
        if self.pause_event.is_set():
            self.pause_event.clear()
            self.btn_pause.config(text="▶ Resume")
            self.lbl_progress.config(text="Transfer Paused")
            self.lbl_speed.config(text="Paused")
        else:
            self.pause_event.set()
            self.btn_pause.config(text="⏸ Pause")
            self.lbl_progress.config(text="Resuming...")

    def cancel_transfer(self):
        if not self.is_sending: return
        if messagebox.askyesno("Cancel Transfer", "Cancel active multi-stream transfer?"):
            self.cancel_event.set()
            self.pause_event.set()
            self.lbl_progress.config(text="Cancelling...")
            self.btn_send.config(state="normal", text="⚡ Beam Files (Multi-Stream)")
            self.btn_pause.config(state="disabled", text="⏸ Pause")
            self.btn_cancel.config(state="disabled")
            self.is_sending = False

    def start_send_thread(self):
        if self.is_sending: return
        if not self.selected_files:
            messagebox.showwarning("No Files", "Please select files to beam first.")
            return

        target = self.entry_ip.get().strip()
        if not target or target.startswith("Searching"):
            messagebox.showwarning("No Target", "Target device IP not found. Click Scan or enter IP.")
            return

        self.is_sending = True
        self.pause_event.set()
        self.cancel_event.clear()

        self.btn_send.config(state="disabled", text="Beaming 50-95+ MB/s...")
        self.btn_pause.config(state="normal", text="⏸ Pause")
        self.btn_cancel.config(state="normal")
        self.lbl_progress.config(text="Connecting to Android socket...")

        def runner():
            nonlocal target
            local_ips = get_all_local_ips()
            connected = False

            # 1. Proactively test target in background thread — NEVER allow sending to this PC itself!
            if target and target not in local_ips:
                try:
                    test_s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    test_s.settimeout(1.5)
                    err = test_s.connect_ex((target, NIO_PORT))
                    test_s.close()
                    if err == 0:
                        connected = True
                except Exception:
                    pass

            # 2. If target failed (or was accidentally this PC's own IP), try discovered Android IPs
            if not connected:
                fallback_ips = []
                r_ip = getattr(self, "tablet_router_ip", None)
                if r_ip and r_ip not in local_ips and r_ip != "10.150.131.50":
                    fallback_ips.append(r_ip)
                hip = find_hotspot_device_ip()
                if hip and hip not in local_ips and hip not in fallback_ips:
                    fallback_ips.append(hip)

                for cand_ip in fallback_ips:
                    try:
                        test_s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                        test_s.settimeout(1.5)
                        if test_s.connect_ex((cand_ip, NIO_PORT)) == 0:
                            test_s.close()
                            target = cand_ip
                            connected = True
                            is_hs = cand_ip.startswith(("192.168.43.", "192.168.137.", "10.150."))
                            st_txt = f"🚀 Direct Hotspot Active: ({cand_ip}) — 50-95+ MB/s Active!" if is_hs else f"🏠 Home Wi-Fi: Connected to Android ({cand_ip})"
                            st_sty = "StatusHotspot.TLabel" if is_hs else "StatusSuccess.TLabel"
                            self.after(0, lambda h=cand_ip, t=st_txt, st=st_sty: (
                                self.entry_ip.delete(0, tk.END),
                                self.entry_ip.insert(0, h),
                                self.lbl_device_status.config(text=t, style=st)
                            ))
                            break
                        else:
                            test_s.close()
                    except Exception:
                        pass

            if not connected:
                self.after(0, lambda: (
                    self.btn_send.config(state="normal", text="⚡ Beam Files (Multi-Stream)"),
                    self.btn_pause.config(state="disabled", text="⏸ Pause"),
                    self.btn_cancel.config(state="disabled"),
                    self.lbl_progress.config(text="Ready to beam"),
                    messagebox.showerror(
                        "Cannot Connect",
                        f"Cannot connect to Android device ({target}:7777).\n\n"
                        "1. Make sure AirBeam Receiver is OPEN on your Android screen.\n"
                        "2. Ensure PC and Android are connected to the same Wi-Fi or Android hotspot.\n"
                        "3. Check the IP shown on your Android's AirBeam screen."
                    )
                ))
                self.is_sending = False
                return

            try:
                engine = HighSpeedTransferEngine(
                    target, self.selected_files,
                    self.on_transfer_progress,
                    self.on_transfer_complete,
                    self.pause_event,
                    self.cancel_event
                )
                engine.execute()
            except Exception as ex:
                log_error_to_file("TRANSFER_THREAD_ERROR", traceback.format_exc())
                self.on_transfer_complete(len(self.selected_files), 1, [f"Unexpected error: {ex}"], 0, 0.0, 0.0, 0.0)

        threading.Thread(target=runner, daemon=True).start()

    def on_transfer_progress(self, file_idx, total_files, filename, pct, cur_spd, avg_spd=0.0, eta_sec=0):
        if cur_spd > 0:
            self.last_valid_speed = cur_spd
            live_str = format_speed_with_mbps(cur_spd)
        elif getattr(self, "last_valid_speed", 0) > 0:
            live_str = format_speed_with_mbps(self.last_valid_speed)
        else:
            live_str = "0.0 MB/s (0 Mbps)"

        avg_str = format_speed(avg_spd)
        eta_str = format_eta(eta_sec)
        spd_display = f"⚡ {live_str}  |  Avg: {avg_str}  |  ETA: {eta_str}"

        self.after(0, lambda: (
            self.lbl_progress.config(text=f"Sending {file_idx}/{total_files}: {filename} ({pct}%)"),
            self.progress_bar.config(value=pct),
            self.lbl_speed.config(text=spd_display)
        ))

    def on_transfer_complete(self, total, error_count, errors, total_bytes=0, duration=0.0, avg_spd=0.0, peak_spd=0.0):
        self.is_sending = False
        avg_str = format_speed_with_mbps(avg_spd)
        peak_str = format_speed(peak_spd)
        final_summary = f"⚡ Completed: Avg {avg_str} | Peak {peak_str}" if avg_spd > 0 else "⚡ Completed"

        self.after(0, lambda: (
            self.btn_send.config(state="normal", text="⚡ Beam Files (Multi-Stream)"),
            self.btn_pause.config(state="disabled", text="⏸ Pause"),
            self.btn_cancel.config(state="disabled"),
            self.lbl_speed.config(text=final_summary),
            self.progress_bar.config(value=100)
        ))

        # Save stats to last_transfer_stats.json and log to airbeam_sender.log
        if total_bytes > 0:
            stats = {
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                "files_count": total,
                "total_bytes": total_bytes,
                "total_formatted": format_bytes(total_bytes),
                "duration_seconds": round(duration, 2),
                "avg_speed_mb_s": round(avg_spd / (1024 * 1024), 2),
                "avg_speed_mbps": round((avg_spd * 8) / (1000 * 1000), 1),
                "peak_speed_mb_s": round(peak_spd / (1024 * 1024), 2),
                "errors": errors
            }
            try:
                stats_path = os.path.join(APP_ROOT, "last_transfer_stats.json")
                with open(stats_path, "w", encoding="utf-8") as f:
                    json.dump(stats, f, indent=2)
                with open(LOG_FILE_PATH, "a", encoding="utf-8") as f:
                    f.write(f"[{stats['timestamp']}] Beam Complete: {total} file(s) ({stats['total_formatted']}) in {stats['duration_seconds']}s — Avg: {stats['avg_speed_mb_s']} MB/s ({stats['avg_speed_mbps']} Mbps) | Peak: {stats['peak_speed_mb_s']} MB/s\n")
            except Exception:
                pass

        if self.cancel_event.is_set():
            self.after(0, lambda: self.lbl_progress.config(text="Transfer was cancelled."))
            return

        if error_count == 0:
            dur_text = f" in {duration:.1f}s" if duration > 0 else ""
            stats_msg = f"Successfully beamed {total} file(s) ({format_bytes(total_bytes)}){dur_text}!\n\n⚡ Average Speed: {avg_str}\n🚀 Peak Speed: {peak_str}" if avg_spd > 0 else f"Successfully beamed {total} files to Android!"
            self.after(0, lambda: (
                self.lbl_progress.config(text=f"All {total} files transferred successfully at max speed!"),
                messagebox.showinfo("Success", stats_msg)
            ))
        else:
            err_msg = "\n".join(errors[:4])
            self.after(0, lambda: messagebox.showerror("Transfer Error", f"{error_count} error(s):\n{err_msg}"))

    def generate_speed_report(self):
        target = self.entry_ip.get().strip()
        is_tablet_hotspot = (
            target.startswith("192.168.43.") or
            target.startswith("10.") or
            getattr(self, "connected_to_airbeam", False) or
            (hasattr(self, "hotspot_switch") and getattr(self.hotspot_switch, "is_on", False)) or
            self.connection_mode.get() == "TABLET_HOTSPOT"
        )
        is_laptop_hotspot = target.startswith("192.168.137.")
        is_direct_hotspot = is_tablet_hotspot or is_laptop_hotspot

        if is_tablet_hotspot:
            mode_desc = "Android-Hosted 5 GHz Mobile Hotspot ('airbeam')"
            band_analysis = f"Operating on Android 5 GHz Hotspot ('airbeam' at {target}). Full 433–866 Mbps PHY / 60–95+ MB/s. Router bypassed!"
        elif is_laptop_hotspot:
            mode_desc = f"Laptop Direct Hotspot ({self.current_handover_band})"
            band_analysis = f"Operating on Windows Hotspot ({self.current_handover_band}). Router bypassed."
        else:
            mode_desc = "Home Wi-Fi Router Subnet"
            band_analysis = "Operating over home Wi-Fi network."

        report = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "connection_mode": self.connection_mode.get(),
            "hotspot": self.hotspot_info or {"status": "Not active / Handled via Wi-Fi"},
            "active_target_ip": target,
            "is_direct_hotspot_connected": is_direct_hotspot,
            "active_band": self.current_handover_band,
            "parallel_streams": PARALLEL_STREAMS,
            "stripe_size_mb": DEFAULT_STRIPE_SIZE // (1024 * 1024),
            "chunk_slice_kb": CHUNK_SLICE_BYTES // 1024,
            "status": "AirBeam v5.4 Ultra-Speed Multi-Stream Ready",
            "diagnostics": {
                "router_bypassed": is_direct_hotspot,
                "connection_mode_description": mode_desc,
                "band_analysis": band_analysis
            }
        }
        stats_path = os.path.join(APP_ROOT, "last_transfer_stats.json")
        if os.path.exists(stats_path):
            try:
                with open(stats_path, "r", encoding="utf-8") as sf:
                    report["last_transfer"] = json.load(sf)
            except Exception:
                pass
        app_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        report_path = os.path.join(app_dir, "AirBeam_Diagnostic_Report.json")
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
        messagebox.showinfo("Speed Report", f"AirBeam V2 Telemetry report saved to:\n{report_path}")

if __name__ == "__main__":
    # Check if files or arguments are provided and if an instance is already running
    cli_files = []
    if len(sys.argv) > 1:
        for arg in sys.argv[1:]:
            p = os.path.normpath(os.path.abspath(arg))
            if os.path.exists(p):
                cli_files.append(p)

    if try_forward_to_running_instance(cli_files):
        # Successfully forwarded to existing running AirBeam window!
        sys.exit(0)

    try:
        app = AirBeamSenderApp()
        app.mainloop()
    except Exception as e:
        log_error_to_file("MAIN CRASH", traceback.format_exc())
