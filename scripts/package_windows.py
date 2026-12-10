"""Assemble Windows portable editions using the official CPython embeddable ZIPs."""

import argparse
import hashlib
import io
import shutil
from pathlib import Path
import struct
import subprocess
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PYTHON_VERSION = "3.14.11"
RUNTIMES = {
    "x64": (0x8664, "amd64", "52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964"),
    "arm64": (0xAA64, "arm64", "e3468b4af2bec7dd6390a271f347213b1a18658b0bf33a9d2b73554a2fba536e"),
}
PROJECT_FILES = (
    "README.md", "SKILL.md", "app/index.html", "app/server.py",
    "scripts/launch.py", "scripts/win_bridge.ps1", "tests/verify_all.py",
)
LAUNCHER = "桌面游乐场.exe"
TARGETS = {"x64": "x86_64-windows-gnu", "arm64": "aarch64-windows-gnu"}
GUIDE = """桌面图标三合一游乐场 | Windows {label} 便携版

1. 将 ZIP 全部解压到一个保留的位置。
2. 双击「桌面游乐场.exe」。首次运行会尝试创建同名桌面快捷方式。
3. 窗口可用 Edge 或 Chrome 的独立应用模式打开。需要其中一款浏览器。
4. 点「参赛文件」勾选桌面文件，或点「从本机选文件…」打开系统选择器。
5. 台球和弹弓的「去向」默认是仅进球。选择归档或回收站后，关闭文件保护才会移动文件。
6. 按 Esc 或点「退出」关闭窗口。按 Z 可以撤回最近一次归档或回收。

适用系统：{platform}
内置 Python {version} 官方嵌入式运行时，解压后可用，无需安装 Python、pip 或 npm。
游戏使用原文件。撤回库保存在当前 Windows 用户文件夹下的 .desktop_playground_vault。
如果移动了便携目录，双击新位置中的 .exe 重开。

运行时来源 https://www.python.org/downloads/release/python-31411/
授权信息位于 runtime/LICENSE.txt。
"""


def pe_machine(data):
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[:2] != b"MZ" or data[pe:pe + 4] != b"PE\0\0":
        raise ValueError("expected a Windows PE executable")
    return struct.unpack_from("<H", data, pe + 4)[0]


def icon_resources(icon):
    """Encode ICO images as a Win32 .res icon group, with no host SDK required."""
    def entry(kind, name, data, flags=0x0030):
        # A 32-byte RESOURCEHEADER with numeric type and name, followed by DWORD-aligned data.
        return (struct.pack("<IIHHHHIHHII", len(data), 32, 0xffff, kind, 0xffff, name, 0, flags, 0, 0, 0)
                + data + b"\0" * (-len(data) % 4))

    _, _, count = struct.unpack_from("<HHH", icon)
    resources = bytearray(entry(0, 0, b"", flags=0))
    group = bytearray(icon[:6])
    for index in range(count):
        offset = 6 + index * 16
        size, data = struct.unpack_from("<II", icon, offset + 8)
        icon_id = index + 1
        resources.extend(entry(3, icon_id, icon[data:data + size]))  # RT_ICON
        group.extend(icon[offset:offset + 12])
        group.extend(struct.pack("<H", icon_id))
    resources.extend(entry(14, 1, group))  # RT_GROUP_ICON
    return resources


def build_launcher(zig, arch, staging):
    resource = staging / "launcher.res"
    executable = staging / (arch + ".exe")
    resource.write_bytes(icon_resources((ROOT / "scripts/windows_launcher.ico").read_bytes()))
    subprocess.run(
        [zig, "cc", "-target", TARGETS[arch], "-municode", "-Wl,--subsystem,windows", "-Oz", "-s",
         "-Wall", "-Wextra", "-Werror", str(ROOT / "scripts/windows_launcher.c"),
         str(resource), "-luser32", "-o", str(executable)],
        cwd=staging, check=True,
    )
    binary = executable.read_bytes()
    pe = struct.unpack_from("<I", binary, 0x3C)[0]
    optional = pe + 24
    if (pe_machine(binary) != RUNTIMES[arch][0]
            or struct.unpack_from("<H", binary, optional + 68)[0] != 2
            or not struct.unpack_from("<I", binary, optional + 112 + 16)[0]):
        raise ValueError("launcher must be a Windows GUI executable with icon resources")
    return binary


def package(arch, runtime, launcher, output_dir):
    machine, slug, expected = RUNTIMES[arch]
    payload = runtime.read_bytes()
    if hashlib.sha256(payload).hexdigest() != expected:
        raise ValueError(f"{runtime}: Python.org SHA-256 mismatch for {arch}")
    output_dir.mkdir(exist_ok=True, parents=True)
    name = f"Desktop-Icon-Playground-Windows-{arch}"
    output = output_dir / (name + ".zip")
    pending = output.with_suffix(".tmp")
    label = "x64" if arch == "x64" else "ARM64"
    platform = "Windows 10 / 11（64 位 Intel 或 AMD）" if arch == "x64" else "Windows 11（ARM64）"
    with zipfile.ZipFile(io.BytesIO(payload)) as python, zipfile.ZipFile(pending, "w", zipfile.ZIP_DEFLATED) as result:
        assert pe_machine(python.read("python.exe")) == machine
        assert python.testzip() is None
        for source in PROJECT_FILES:
            data = (ROOT / source).read_bytes()
            if source.endswith(".ps1"):
                # Windows PowerShell 5.1 expects a BOM for an explicitly UTF-8 script.
                data = data.decode("utf-8-sig").encode("utf-8-sig")
            result.writestr(name + "/" + source, data)
        for entry in python.infolist():
            if not entry.is_dir():
                result.writestr(name + "/runtime/" + entry.filename, python.read(entry))
        result.writestr(name + "/" + LAUNCHER, launcher)
        guide = GUIDE.format(label=label, platform=platform, version=PYTHON_VERSION)
        result.writestr(name + "/先读我.txt", guide.replace("\n", "\r\n").encode("utf-8-sig"))
    with zipfile.ZipFile(pending) as result:
        assert result.testzip() is None
        assert "runtime/python.exe" in {entry.split("/", 1)[1] for entry in result.namelist()}
    pending.replace(output)
    print(f"{output} | {output.stat().st_size:,} bytes | Python {PYTHON_VERSION} embeddable {slug} SHA-256 verified")
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--x64", type=Path, help="official Python 3.14.11 amd64 embeddable ZIP")
    parser.add_argument("--arm64", type=Path, help="official Python 3.14.11 arm64 embeddable ZIP")
    parser.add_argument("--zig", default="zig", help="path to the Zig cross-compiler")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    if args.x64 is None and args.arm64 is None:
        parser.error("provide --x64 and/or --arm64")
    compiler = shutil.which(args.zig)
    if compiler is None:
        parser.error("Zig compiler not found; pass its path with --zig")
    compiler = str(Path(compiler).resolve())
    with tempfile.TemporaryDirectory(prefix="playground-win-build-") as directory:
        for arch in RUNTIMES:
            runtime = getattr(args, arch)
            if runtime is not None:
                launcher = build_launcher(compiler, arch, Path(directory))
                package(arch, runtime, launcher, args.output_dir)


if __name__ == "__main__":
    main()
