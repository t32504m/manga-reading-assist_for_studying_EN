"""
Chrome Native Messaging ホスト: 拡張機能からバックエンドサーバーを自動起動する軽量ランチャー

プロトコル:
  stdin  から 4byte (uint32 little-endian) 長さ + UTF-8 JSON を1件受信
  stdout へ  4byte (uint32 little-endian) 長さ + UTF-8 JSON を1件返却して終了

受信コマンド例:
  {"action": "start", "host": "127.0.0.1", "port": 8000, "idle_timeout_min": 10}
  {"action": "status", "host": "127.0.0.1", "port": 8000}
  {"action": "kill"}
  {"action": "ping"}
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wintypes
import json
import os
import struct
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

if os.name == "nt":
    import msvcrt

SERVER_DIR = Path(__file__).resolve().parent
VENV_PYTHON = SERVER_DIR / "venv" / "Scripts" / "python.exe"
VENV_PYTHONW = SERVER_DIR / "venv" / "Scripts" / "pythonw.exe"
LOG_PATH = SERVER_DIR / "server.log"
PID_PATH = SERVER_DIR / "server.pid"
LOCK_PATH = SERVER_DIR / ".launcher.lock"

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


def _read_message() -> dict | None:
    raw_len = sys.stdin.buffer.read(4)
    if not raw_len or len(raw_len) < 4:
        return None
    msg_len = struct.unpack("<I", raw_len)[0]
    if msg_len <= 0 or msg_len > 1024 * 1024:
        return None
    raw = sys.stdin.buffer.read(msg_len)
    return json.loads(raw.decode("utf-8"))


def _send_message(payload: dict) -> None:
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    sys.stdout.buffer.write(struct.pack("<I", len(encoded)))
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()


@contextlib.contextmanager
def _launcher_lock(timeout_sec: float = 3.0):
    """Windows / POSIX 間で複数起動レースを防ぐ排他ファイルロック。"""
    f = open(LOCK_PATH, "a+b")
    locked = False
    try:
        if os.name == "nt":
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                f.write(b"0")
                f.flush()
            deadline = time.monotonic() + timeout_sec
            while True:
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
        yield
    finally:
        if locked and os.name == "nt":
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        f.close()


def _is_server_pid_alive(pid: int | None) -> bool:
    """PID が生存中の Python プロセスか高速判定する (サブプロセス不要)。"""
    if not pid or pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        if exit_code.value != _STILL_ACTIVE:
            return False
        buf_len = wintypes.DWORD(512)
        buf = ctypes.create_unicode_buffer(buf_len.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
            exe_name = Path(buf.value).name.lower()
            if "python" not in exe_name and "uvicorn" not in exe_name:
                return False
        return True
    except Exception:
        return False
    finally:
        kernel32.CloseHandle(handle)


def _read_pid_info() -> dict | None:
    if not PID_PATH.exists():
        return None
    try:
        raw = PID_PATH.read_text(encoding="utf-8").strip()
        if not raw:
            return None
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("pid"):
                data["pid"] = int(data["pid"])
                return data
        except Exception:
            pass
        if raw.isdigit():
            return {"pid": int(raw)}
    except Exception:
        pass
    return None


def _write_pid_info(pid: int, port: int) -> None:
    try:
        PID_PATH.write_text(
            json.dumps({
                "pid": int(pid),
                "launcher_pid": int(pid),
                "port": int(port),
                "started_at": time.time(),
            }),
            encoding="utf-8",
        )
    except Exception:
        pass


def _clear_pid_info() -> None:
    try:
        PID_PATH.unlink(missing_ok=True)
    except Exception:
        pass


def _read_log_tail(max_lines: int = 8) -> str:
    if not LOG_PATH.exists():
        return ""
    try:
        lines = [ln.rstrip() for ln in LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        return "\n".join(lines[-max_lines:])
    except Exception:
        return ""


def _get_health(host: str, port: int) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/health", timeout=1.5) as r:
            d = json.load(r)
            if isinstance(d, dict) and d.get("status") == "ok":
                return d
    except Exception:
        pass
    return None


def _start_server(host: str = "127.0.0.1", port: int = 8000, idle_timeout_min: int = 10) -> dict:
    if not VENV_PYTHON.exists():
        return {"ok": False, "error": f"venv python が見つかりません: {VENV_PYTHON}"}

    with _launcher_lock():
        h = _get_health(host, port)
        if h:
            return {
                "ok": True,
                "already_running": True,
                "health": h,
                "pid": h.get("pid"),
                "host": host,
                "port": port,
            }

        info = _read_pid_info()
        if info and _is_server_pid_alive(info.get("pid")):
            return {
                "ok": True,
                "already_starting": True,
                "pid": info["pid"],
                "launcher_pid": info.get("launcher_pid") or info["pid"],
                "host": host,
                "port": port,
            }

        _clear_pid_info()

        env = os.environ.copy()
        env["IDLE_TIMEOUT_MIN"] = str(max(0, int(idle_timeout_min)))
        env["PYTHONUTF8"] = "1"
        env["PYTHONUNBUFFERED"] = "1"

        py_exe = VENV_PYTHONW if (os.name == "nt" and VENV_PYTHONW.exists()) else VENV_PYTHON
        cmd = [
            str(py_exe),
            "-m", "uvicorn",
            "main:app",
            "--host", host,
            "--port", str(port),
        ]

        creationflags = 0
        if os.name == "nt":
            # pythonw.exe + CREATE_NO_WINDOW (DETACHED_PROCESS を混ぜるとコンソール誤生成されるため外す)
            creationflags = (
                subprocess.CREATE_NEW_PROCESS_GROUP
                | subprocess.CREATE_NO_WINDOW
            )

        # 起動ログは server/server.log に記録（上書きで肥大化防止）
        log_f = open(LOG_PATH, "w", encoding="utf-8", errors="replace")
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(SERVER_DIR),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_f,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
                close_fds=True,
            )
        finally:
            log_f.close()

        _write_pid_info(proc.pid, port)
        return {"ok": True, "started": True, "pid": proc.pid, "host": host, "port": port}


def _get_status(host: str = "127.0.0.1", port: int = 8000, log_lines: int = 20) -> dict:
    h = _get_health(host, port)
    info = _read_pid_info()
    pid_alive = bool(info and _is_server_pid_alive(info.get("pid")))
    if info and not pid_alive and not h:
        _clear_pid_info()
    n_logs = max(1, min(int(log_lines), 200))
    return {
        "ok": True,
        "running": bool(h),
        "starting": (not h) and pid_alive,
        "pid": h.get("pid") if h else (info["pid"] if pid_alive and info else None),
        "health": h,
        "log_tail": _read_log_tail(n_logs),
    }


def _kill_server() -> dict:
    killed = False
    pid = None
    with _launcher_lock():
        info = _read_pid_info()
        pid = info.get("pid") if info else None
        if pid and _is_server_pid_alive(pid):
            if os.name == "nt":
                try:
                    creationflags = subprocess.CREATE_NO_WINDOW
                    res = subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=creationflags,
                        timeout=5,
                    )
                    killed = res.returncode == 0 or not _is_server_pid_alive(pid)
                except Exception:
                    killed = False
            else:
                try:
                    os.kill(pid, 9)
                    killed = True
                except Exception:
                    killed = False
        _clear_pid_info()
    return {
        "ok": True,
        "killed": killed,
        "pid": pid,
        "log_tail": _read_log_tail(8),
    }


def main() -> None:
    try:
        msg = _read_message()
        if not msg:
            _send_message({"ok": False, "error": "empty message"})
            return
        action = msg.get("action", "start")
        host = str(msg.get("host") or "127.0.0.1")
        port = int(msg.get("port") or 8000)
        if action == "ping":
            _send_message({"ok": True, "pong": True})
            return
        if action == "start":
            idle = int(msg.get("idle_timeout_min") if msg.get("idle_timeout_min") is not None else 10)
            res = _start_server(host=host, port=port, idle_timeout_min=idle)
            _send_message(res)
            return
        if action == "status":
            log_lines = int(msg.get("log_lines") if msg.get("log_lines") is not None else 20)
            _send_message(_get_status(host=host, port=port, log_lines=log_lines))
            return
        if action == "kill":
            _send_message(_kill_server())
            return
        _send_message({"ok": False, "error": f"unknown action: {action}"})
    except Exception as e:
        _send_message({"ok": False, "error": str(e)})


if __name__ == "__main__":
    main()
