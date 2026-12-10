"""Start Desktop Icon Playground using the OS's native desktop tools."""

import argparse
import ctypes
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
MAC = sys.platform == "darwin"
WINDOWS = sys.platform == "win32"
VAULT = Path.home() / ".desktop_playground_vault"
LOOPBACK = build_opener(ProxyHandler({}))


def child_options(detach):
    if WINDOWS:
        flags = subprocess.CREATE_NEW_PROCESS_GROUP
        if detach:
            flags |= subprocess.DETACHED_PROCESS
        return {"creationflags": flags}
    return {"start_new_session": detach}


def windows_browsers():
    import winreg

    for application in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe"):
        executable = Path(application).name
        locations = []
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                registry_path = r"Software\Microsoft\Windows\CurrentVersion\App Paths" + "\\" + executable
                with winreg.OpenKey(hive, registry_path) as key:
                    registered = winreg.QueryValueEx(key, "")[0]
                if isinstance(registered, str):
                    locations.append(Path(os.path.expandvars(registered.strip('"'))))
            except OSError:
                pass
        for variable in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
            directory = os.environ.get(variable)
            if directory:
                locations.append(Path(directory) / application)
        found = next((str(candidate) for candidate in locations if candidate.is_file()), None) or shutil.which(executable)
        if found:
            yield found


def raise_browser_window(process_id):
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    @callback_type
    def visit(window, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(window, ctypes.byref(owner))
        if owner.value == process_id and user32.IsWindowVisible(window):
            if user32.IsIconic(window):
                user32.ShowWindowAsync(window, 9)  # SW_RESTORE
            user32.SetForegroundWindow(window)
            return False
        return True

    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user32.EnumWindows(visit, 0)


def localhost_post(port, token, endpoint, body, timeout=1):
    request = Request(f"http://127.0.0.1:{port}/api/{endpoint}", json.dumps(body).encode(),
                      {"Content-Type": "application/json", "X-Playground-Key": token})
    with LOOPBACK.open(request, timeout=timeout) as response:
        return json.load(response)


def open_fallback(url):
    chrome_paths = (Path("/Applications/Google Chrome.app"), Path.home() / "Applications/Google Chrome.app")
    if MAC and any(path.is_dir() for path in chrome_paths):
        result = subprocess.run(
            ["/usr/bin/open", "-a", "Google Chrome", "--args", f"--app={url}"],
            capture_output=True, timeout=8,
        )
        if result.returncode == 0:
            return "Chrome 应用窗口"
    if webbrowser.open(url, new=1):
        return "默认浏览器"
    raise OSError("无法打开浏览器窗口")


def ready(process, timeout):
    response = []
    reader = threading.Thread(target=lambda: response.append(process.stdout.readline()), daemon=True)
    reader.start()
    reader.join(timeout)
    if not response or not response[0]:
        raise OSError("本地服务未能启动。")
    return json.loads(response[0])


def wait_for_window(ping, server, window, seconds=22):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if server.poll() is not None or (window is not None and window.poll() is not None):
            return False
        try:
            with LOOPBACK.open(ping, timeout=1) as response:
                if json.load(response)["windowConnected"]:
                    return True
        except (OSError, URLError, ValueError):
            pass
        time.sleep(0.22)
    return False


def existing_window(seconds=1):
    deadline = time.monotonic() + seconds
    while True:
        try:
            state = json.loads((VAULT / "session.json").read_text(encoding="utf-8"))
            port = int(state["port"])
            response = localhost_post(port, state["token"], "activate", {}, timeout=0.6)
            if response["active"]:
                if WINDOWS and response.get("browserPid"):
                    raise_browser_window(response["browserPid"])
                return state
        except (OSError, URLError, KeyError, TypeError, ValueError):
            pass
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.2)


def report_start(label, runtime, shortcut):
    print(f"已启动（{label}，端口 {runtime['port']}）", flush=True)
    if shortcut:
        try:
            print(f"重开入口：{create_shortcut(Path(runtime['desktop']))}", flush=True)
        except (OSError, subprocess.SubprocessError) as error:
            print(str(error), file=sys.stderr, flush=True)


def batch_path(path, working_directory):
    try:
        relative = os.path.relpath(path, working_directory)
    except ValueError:  # The portable folder and Desktop can be on different drives.
        return '"' + str(path).replace("%", "%%") + '"'
    return '"%~dp0' + relative.replace("%", "%%") + '"'


def create_portable_shortcut(desktop, target):
    shortcut = desktop / "桌面游乐场.lnk"
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(ROOT / "scripts/win_bridge.ps1"), "create-shortcut", str(target), str(shortcut)],
        capture_output=True, encoding="utf-8", errors="replace", timeout=10,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode:
        raise OSError(result.stderr.strip() or "无法创建 Windows 桌面快捷方式")
    return shortcut


def create_shortcut(desktop):
    portable = ROOT / "桌面游乐场.exe"
    if WINDOWS and portable.is_file():
        return create_portable_shortcut(desktop, portable)
    script = str((ROOT / "scripts/launch.py").absolute())
    if MAC:
        name = "启动桌面游乐场.command"
        lines = "#!/bin/sh\nexec " + shlex.join([sys.executable, script, "--detach"]) + "\n"
        encoding = "utf-8"
    else:
        name = "启动桌面游乐场.bat"
        encoding = "utf-8"
    for directory in dict.fromkeys((desktop, ROOT)):
        path = directory / name
        if WINDOWS:
            lines = '@echo off\nchcp 65001 >nul\nsetlocal DisableDelayedExpansion\n'
            lines += f'{batch_path(sys.executable, directory)} -X utf8 {batch_path(script, directory)} --detach\n'
            lines += 'if errorlevel 1 pause\n'
        try:
            with path.open("x", encoding=encoding) as handle:
                handle.write(lines)
            if MAC:
                path.chmod(0o755)
            return path
        except FileExistsError:
            try:
                if path.read_text(encoding=encoding) == lines and (not MAC or os.access(path, os.X_OK)):
                    return path
            except (OSError, UnicodeError):
                pass
        except OSError:
            continue
    raise OSError("桌面和仓库目录均未能创建快捷入口")


def end(process):
    if process and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--detach", action="store_true", help="窗口就绪后退出启动器")
    parser.add_argument("--create-shortcut", action="store_true", help="创建一键重开的启动文件")
    args = parser.parse_args()
    if not (MAC or WINDOWS):
        parser.error("需要 macOS 或 Windows")
    active = existing_window(seconds=0)
    if active:
        report_start("已唤回游乐场窗口", active, args.create_shortcut)
        return
    options = child_options(args.detach)
    server_log = tempfile.TemporaryFile()
    window_log = tempfile.TemporaryFile()
    server = subprocess.Popen(
        [sys.executable, "-X", "utf8", "-B", str(ROOT / "app/server.py")], stdout=subprocess.PIPE,
        stderr=server_log, stdin=subprocess.DEVNULL, text=True, **options,
    )
    window = None
    connected = False
    try:
        try:
            runtime = ready(server, 25)
        except OSError:
            if server.poll() == 23:
                active = existing_window(seconds=10)
                if active:
                    report_start("已唤回游乐场窗口", active, args.create_shortcut)
                    return
            raise
        base = f"http://127.0.0.1:{runtime['port']}"
        url = base + "/index.html#key=" + runtime["token"]
        ping = base + "/api/ping"
        if MAC:
            label = "macOS 原生桌面窗口"
            window = subprocess.Popen(
                ["/usr/bin/osascript", "-l", "JavaScript", str(ROOT / "scripts/mac_desktop_window.js"), url, ping],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=window_log, **options,
            )
            connected = wait_for_window(ping, server, window)
            if not connected:
                end(window)
                window_log.seek(0)
                diagnostics = window_log.read().decode("utf-8", errors="replace").strip()
                if diagnostics:
                    print(diagnostics, file=sys.stderr, flush=True)
                window = None
                label = open_fallback(url)
                connected = wait_for_window(ping, server, None, 25)
        else:
            candidates = list(windows_browsers())
            if not candidates:
                raise OSError("找不到 Microsoft Edge 或 Google Chrome。Windows 桌面版需要其中一款浏览器。")
            profile = VAULT / "browser-profile"
            for browser in candidates:
                try:
                    window = subprocess.Popen(
                        [browser, f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
                         "--disable-background-mode", f"--app={url}", "--start-maximized"],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=window_log, **options,
                    )
                except OSError:
                    continue
                if wait_for_window(ping, server, window):
                    localhost_post(runtime["port"], runtime["token"], "watch-browser", {"pid": window.pid})
                    label = f"{Path(browser).stem} 桌面窗口"
                    connected = True
                    break
                end(window)
        if not connected:
            raise OSError("窗口未能连接本地游乐场")
        report_start(label, runtime, args.create_shortcut)
        if not args.detach:
            while server.poll() is None and (window is None or window.poll() is None):
                time.sleep(0.4)
            if MAC and window is not None and server.poll() is not None:
                try:
                    window.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        server_log.seek(0)
        diagnostics = server_log.read().decode("utf-8", errors="replace").strip()
        if diagnostics:
            print(diagnostics, file=sys.stderr, flush=True)
            if MAC and ("Permission" in diagnostics or "权限" in diagnostics):
                print("请在系统设置 → 隐私与安全性 → 文件与文件夹，允许终端访问桌面文件夹。",
                      file=sys.stderr, flush=True)
        parser.exit(1, str(error) + "\n")
    except KeyboardInterrupt:
        pass
    finally:
        server.stdout.close()
        server_log.close()
        window_log.close()
        if not args.detach or not connected:
            end(window)
            end(server)


if __name__ == "__main__":
    main()
