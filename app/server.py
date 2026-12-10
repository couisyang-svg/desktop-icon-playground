"""Loopback-only desktop service. All file mutations share one vault lock."""

import argparse
import ctypes
import errno
import hashlib
import hmac
import io
import json
import math
import mimetypes
import os
from pathlib import Path
import secrets
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
import uuid
import wave
import zipfile
import zlib

ROOT = Path(__file__).resolve().parents[1]
PLAY_MAX = 28
SHORTCUTS = {"启动桌面游乐场.command", "启动桌面游乐场.bat", "桌面游乐场.lnk", "桌面游乐场.exe"}
DUMMIES = (
    "老板画的大饼.pptx", "打死不改终版_v18.docx", "下班前5分钟急活.pdf",
    "无效会议纪要.txt", "甲方凌晨语音需求.wav", "忘贴的报销发票.png",
)
OFFICE = "http://schemas.openxmlformats.org"
PLATFORM = {"darwin": "macOS", "win32": "Windows"}.get(sys.platform)


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def exists(path):
    return os.path.lexists(path)


def identity(info):
    return [info.st_dev, info.st_ino, getattr(info, "st_birthtime", info.st_ctime if os.name == "nt" else 0)]


def copy_snapshot(source, destination):
    if sys.platform == "darwin":
        subprocess.run(
            ["/usr/bin/ditto", "--rsrc", "--extattr", "--acl", str(source), str(destination)],
            check=True, capture_output=True, timeout=180,
        )
    elif source.is_dir():
        copy = subprocess.run(
            ["robocopy.exe", str(source), str(destination), "/E", "/COPY:DAT", "/DCOPY:DAT",
             "/SL", "/SJ", "/R:0", "/W:0", "/NFL", "/NDL", "/NJH", "/NJS"],
            capture_output=True, timeout=180, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if copy.returncode >= 8:
            raise OSError("Windows 无法完整复制文件夹")
    else:
        copy = ctypes.WinDLL("kernel32", use_last_error=True).CopyFileW
        copy.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int]
        if not copy(str(source), str(destination), True):
            raise ctypes.WinError(ctypes.get_last_error())


def move_exclusive(source, destination):
    """Rename without replacing a file created concurrently at the original location."""
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        if rename(os.fsencode(source), os.fsencode(destination), 4) != 0:  # RENAME_EXCL
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), str(destination))
    else:
        os.rename(source, destination)  # Windows refuses an existing destination.


def identity_at(path):
    try:
        return identity(path.lstat())
    except FileNotFoundError:
        return None


def profile_path(profile, desktop):
    return Path(profile["path"]) if "path" in profile else desktop / profile["name"]


def original_parent_matches(entry, path, desktop):
    if "sourceParentIdentity" not in entry:
        return path.parent == desktop
    try:
        return (path.is_absolute() and path.parent.resolve(strict=True) == path.parent
                and identity_at(path.parent) == entry["sourceParentIdentity"])
    except OSError:
        return False


class Native:
    def run(self, command, *args, timeout=12):
        if sys.platform == "darwin":
            base = ["/usr/bin/osascript", "-l", "JavaScript", str(ROOT / "scripts/mac_bridge.js")]
            extra = {}
        elif sys.platform == "win32":
            base = [
                "powershell.exe", "-NoProfile", "-NonInteractive", "-STA", "-ExecutionPolicy", "Bypass",
                "-File", str(ROOT / "scripts/win_bridge.ps1"),
            ]
            extra = {"creationflags": subprocess.CREATE_NO_WINDOW}
        else:
            raise OSError("需要 macOS 或 Windows")
        result = subprocess.run(
            [*base, command, *map(str, args)], capture_output=True, encoding="utf-8",
            errors="replace", timeout=timeout, **extra,
        )
        if result.returncode:
            raise OSError(result.stderr.strip() or f"系统操作失败 ({result.returncode})")
        return result.stdout.strip()

    def desktop(self):
        return Path(self.run("desktop") or Path.home() / "Desktop")

    def choose_folder(self, initial):
        result = json.loads(self.run("choose-folder", initial, timeout=240))
        return Path(result["path"]) if result.get("path") else None

    def choose_files(self, initial):
        result = json.loads(self.run("choose-files", initial, timeout=240))
        return [Path(path) for path in result["paths"]]

    def trash(self, path):
        return json.loads(self.run("trash", path, timeout=90)).get("trashPath")

    def open(self, path):
        if sys.platform == "darwin":
            subprocess.run(["/usr/bin/open", str(path)], capture_output=True, check=True, timeout=10)
        else:
            os.startfile(str(path))


class UndoVault:
    def __init__(self, directory):
        self.root = directory
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock_file = (directory / "service.lock").open("a+b")
        if os.name == "nt":
            import msvcrt
            if self.lock_file.seek(0, os.SEEK_END) == 0:
                self.lock_file.write(b"\0")
                self.lock_file.flush()
            self.lock_file.seek(0)
            msvcrt.locking(self.lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(self.lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.file = directory / "undo_stack.json"
        self.data = json.loads(self.file.read_text(encoding="utf-8")) if self.file.exists() else {
            "stack": [], "dummies": {},
        }
        self.stack = self.data["stack"]
        self.dummies = self.data["dummies"]

    def save(self):
        temporary = self.file.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(self.data, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.file)

    def recover(self, desktop):
        for entry in self.stack[:]:
            original = Path(entry["originalPath"])
            if not original_parent_matches(entry, original, desktop):
                continue
            try:
                current = identity(original.lstat())
            except FileNotFoundError:
                current = None
            except PermissionError:
                continue
            if entry["stage"] == "pending" and current == entry["originalIdentity"]:
                self.stack.remove(entry)
            elif entry["stage"] == "restoring" and current in entry.get("restoreIdentities", []):
                if entry["isDummy"]:
                    self.dummies[original.name] = current
                self.refresh_selection(desktop, original, entry["originalIdentity"], current)
                self.stack.remove(entry)
            else:
                entry["stage"] = "ready"
        self.save()

    def refresh_selection(self, desktop, path, previous, current):
        for candidate in self.data.get("playSelection", []):
            if profile_path(candidate, desktop) == path and candidate["identity"] == previous:
                candidate["identity"] = current


def office_document(extension):
    if extension == ".docx":
        part = "word/document.xml"
        mime = "wordprocessingml.document.main+xml"
        parts = {part: f'<w:document xmlns:w="{OFFICE}/wordprocessingml/2006/main"><w:body>'
                       '<w:p><w:r><w:t>终版真的终了。</w:t></w:r></w:p></w:body></w:document>'}
        extra = {}
    else:
        part = "ppt/presentation.xml"
        mime = "presentationml.presentation.main+xml"
        # The slide is intentionally blank, with its own background and group transform.
        ns = f'xmlns:p="{OFFICE}/presentationml/2006/main" xmlns:a="{OFFICE}/drawingml/2006/main"'
        parts = {
            part: f'<p:presentation {ns} xmlns:r="{OFFICE}/officeDocument/2006/relationships">'
                  '<p:sldIdLst><p:sldId id="256" r:id="slide"/></p:sldIdLst>'
                  '<p:sldSz cx="9144000" cy="5143500"/><p:notesSz cx="6858000" cy="9144000"/></p:presentation>',
            "ppt/slides/slide1.xml": f'<p:sld {ns}><p:cSld name="老板画的大饼">'
                '<p:bg><p:bgPr><a:solidFill><a:srgbClr val="BD613D"/></a:solidFill><a:effectLst/></p:bgPr></p:bg>'
                '<p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
                '<p:grpSpPr/></p:spTree></p:cSld></p:sld>',
        }
        extra = {"ppt/slides/slide1.xml": "presentationml.slide+xml"}
        parts["ppt/_rels/presentation.xml.rels"] = relationships("slide", "slide", "slides/slide1.xml")
    types = f'<Types xmlns="{OFFICE}/package/2006/content-types"><Default Extension="rels" ' \
            f'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    for name, subtype in {part: mime, **extra}.items():
        types += f'<Override PartName="/{name}" ContentType="application/vnd.openxmlformats-officedocument.{subtype}"/>'
    parts["[Content_Types].xml"] = types + "</Types>"
    parts["_rels/.rels"] = relationships("document", "officeDocument", part)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in parts.items():
            archive.writestr(name, '<?xml version="1.0" encoding="UTF-8"?>' + data)
    return output.getvalue()


def relationships(key, kind, destination):
    return (f'<Relationships xmlns="{OFFICE}/package/2006/relationships">'
            f'<Relationship Id="{key}" Type="{OFFICE}/officeDocument/2006/relationships/{kind}" '
            f'Target="{destination}"/></Relationships>')


def dummy_data(extension):
    if extension in {".pptx", ".docx"}:
        return office_document(extension)
    if extension == ".pdf":
        pdf = bytearray(b"%PDF-1.4\n")
        offsets = []
        objects = (
            b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 360 210] /Contents 4 0 R >>",
            b"<< /Length 29 >>\nstream\n0.93 0.75 0.3 rg 25 25 310 160 re f\nendstream",
        )
        content = objects[-1].split(b"\nstream\n")[1].split(b"\nendstream")[0] + b"\n"
        objects = (*objects[:-1], f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"endstream")
        for number, item in enumerate(objects, 1):
            offsets.append(len(pdf))
            pdf.extend(f"{number} 0 obj\n".encode() + item + b"\nendobj\n")
        xref = len(pdf)
        pdf.extend(b"xref\n0 5\n0000000000 65535 f \n")
        for index in offsets:
            pdf.extend(f"{index:010} 00000 n \n".encode())
        pdf.extend(f"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
        return bytes(pdf)
    if extension == ".png":
        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        width, height = 80, 104
        pixels = bytearray()
        for y in range(height):
            pixels.append(0)
            for x in range(width):
                ink = 10 < x < (52 if y == 16 else 68) and y in {16, 17, 36, 48, 60, 73, 85}
                pixels.extend((77, 97, 92) if ink else (246, 237, 214))
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))
    if extension == ".wav":
        output = io.BytesIO()
        with wave.open(output, "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(b"".join(
                struct.pack("<h", int(5000 * math.sin(index / 16000 * math.tau * frequency)
                                      * math.sin(math.pi * index / 1760)))
                for frequency in (392, 294, 220) for index in range(1760)
            ))
        return output.getvalue()
    return "会议结论：下次开会再议。\n这是桌面游乐场生成的试玩文件。\n".encode()


class Desktop:
    def __init__(self, directory, vault, token, native):
        self.root = directory.resolve(strict=True)
        self.vault = vault
        self.token = token
        self.native = native
        self.mutex = threading.RLock()
        self.picker_lock = threading.Lock()
        self.vault.recover(self.root)
        self.cache = vault.root / "icons"
        self.cache.mkdir(exist_ok=True)
        self.items = {}
        self.advertised = {}  # Includes items active in a window before another scan.
        self.picked_files = {}
        self.wallpaper, self.screen, self.wallpaper_fit = self.read_wallpaper()

    def read_wallpaper(self):
        try:
            data = json.loads(self.native.run("wallpaper"))
            screen = data.get("screen", {})
            path = Path(data.get("path") or "")
            if path.is_file():
                if path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"}:
                    return path, screen, data.get("fit", "cover")
                if sys.platform == "darwin":
                    converted = self.vault.root / "wallpaper.png"
                    subprocess.run(
                        ["/usr/bin/sips", "-s", "format", "png", str(path), "--out", str(converted)],
                        check=True, capture_output=True, timeout=12,
                    )
                    return converted, screen, data.get("fit", "cover")
            return None, screen, "cover"
        except (OSError, ValueError, subprocess.SubprocessError):
            return None, {}, "cover"

    def validate(self, path, source_parent=None):
        external = path.parent != self.root
        if path.name.startswith(".") or path.name in SHORTCUTS:
            raise RequestError(403, "这个文件不可用于游乐场")
        if external:
            if (source_parent is None or not path.is_absolute()
                    or path.parent.resolve(strict=True) != path.parent
                    or identity_at(path.parent) != source_parent
                    or self.vault.root in path.parents or Path.home() / ".Trash" in path.parents):
                raise RequestError(403, "只可使用您明确选中的本地文件")
        info = path.lstat()
        attributes = getattr(info, "st_file_attributes", 0)
        kind_allowed = stat.S_ISREG(info.st_mode) or (not external and stat.S_ISDIR(info.st_mode))
        if (not kind_allowed or attributes & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_HIDDEN)
                or Path(os.path.realpath(path)) != path):
            raise RequestError(403, "这个文件不可用于游乐场")
        return info

    def describe(self, path, info, *, register=True, source_parent=None):
        signature = identity(info)
        key = hmac.new(self.token.encode(), repr((str(path), signature)).encode(), hashlib.sha1).hexdigest()
        item = {
            "id": key, "name": path.name, "ext": path.suffix.lower().lstrip("."),
            "isDir": stat.S_ISDIR(info.st_mode),
            "isDummy": path.parent == self.root and self.vault.dummies.get(path.name) == signature,
            "iconUrl": f"/api/icon/{key}",
        }
        if source_parent is not None:
            item["sourceFolder"] = str(path.parent)
        if register:
            self.advertised[key] = (item, signature, path, source_parent)
        return item

    def candidates(self):
        for path in self.root.iterdir():
            try:
                yield self.validate(path), path
            except (OSError, RequestError):
                continue

    def read_profile(self, profile):
        path = profile_path(profile, self.root)
        parent = profile.get("parentIdentity")
        try:
            info = self.validate(path, parent)
        except (OSError, RequestError):
            return None
        if identity(info) != profile["identity"]:
            return None
        return info, path, parent

    def scan(self, preferred=()):
        selection = self.vault.data.get("playSelection")
        if selection is not None:
            selected = [self.read_profile(record) for record in selection]
            items = [self.describe(path, info, source_parent=parent)
                     for info, path, parent in (item for item in selected if item)]
        else:
            real, dummies = [], []
            for info, path in self.candidates():
                collection = dummies if self.vault.dummies.get(path.name) == identity(info) else real
                collection.append((info, path))
            priority = {item["name"] for item in preferred}
            order = lambda entry: (entry[1].name not in priority, -entry[0].st_mtime_ns,
                                   entry[1].name.casefold(), entry[1].name)
            chosen = sorted(dummies, key=order)[:PLAY_MAX]
            chosen.extend(sorted(real, key=order)[:min(24, PLAY_MAX - len(chosen))])
            items = [self.describe(path, info) for info, path in chosen]
        self.items = {item["id"]: item for item in items}
        self.cache_icons(items)
        return items

    def play_catalog(self):
        choices = {path: (self.describe(path, info, register=False),
                          {"name": path.name, "identity": identity(info)}) for info, path in self.candidates()}
        for profile in [*self.vault.data.get("playSelection", []), *self.picked_files.values()]:
            if "path" not in profile:
                continue
            selected = self.read_profile(profile)
            if selected is not None:
                info, path, parent = selected
                choices[path] = (self.describe(path, info, register=False, source_parent=parent), profile)
        return sorted(choices.values(), key=lambda entry: (not entry[0]["isDummy"], entry[0]["name"].casefold(),
                                                           entry[0].get("sourceFolder", "")))

    def choose_play_files(self):
        if not self.picker_lock.acquire(blocking=False):
            raise RequestError(409, "系统文件选择窗口已打开")
        try:
            paths = self.native.choose_files(self.root)
            items, skipped = [], []
            with self.mutex:
                for requested in dict.fromkeys(paths):
                    if len(items) >= PLAY_MAX:
                        skipped.append(requested.name)
                        continue
                    try:
                        path = requested.parent.resolve(strict=True) / requested.name
                        parent = None if path.parent == self.root else identity_at(path.parent)
                        info = self.validate(path, parent)
                    except (OSError, RequestError):
                        skipped.append(requested.name)
                        continue
                    item = self.describe(path, info, register=False, source_parent=parent)
                    if parent is not None:
                        self.picked_files[path] = {"path": str(path), "identity": identity(info), "parentIdentity": parent}
                    items.append(item)
            return {"items": items, "skipped": skipped, "cancelled": not paths}
        finally:
            self.picker_lock.release()

    def play_status(self):
        return {"mode": "custom" if "playSelection" in self.vault.data else "desktop",
                "count": len(self.items), "limit": PLAY_MAX}

    def set_play_selection(self, request):
        if request == {"mode": "desktop"}:
            current = None
        elif request.get("mode") == "custom":
            ids = request.get("ids")
            if (not isinstance(ids, list) or len(ids) > PLAY_MAX
                    or any(not isinstance(key, str) for key in ids) or len(set(ids)) != len(ids)):
                raise RequestError(400, f"最多可选 {PLAY_MAX} 个文件")
            entries = {item["id"]: profile for item, profile in self.play_catalog()}
            if any(key not in entries for key in ids):
                raise RequestError(409, "桌面文件已变更，请重新选择")
            current = [entries[key] for key in ids]
        else:
            raise RequestError(400, "请选择桌面文件或自选文件")
        previous = self.vault.data.get("playSelection")
        if current is None:
            self.vault.data.pop("playSelection", None)
        else:
            self.vault.data["playSelection"] = current
        try:
            self.vault.save()
        except OSError:
            if previous is None:
                self.vault.data.pop("playSelection", None)
            else:
                self.vault.data["playSelection"] = previous
            raise

    def cache_icons(self, items):
        if sys.platform != "darwin":
            return
        entries = [{"path": str(self.advertised[item["id"]][2]), "key": item["id"]}
                   for item in items if not (self.cache / (item["id"] + ".png")).is_file()]
        if not entries:
            return
        manifest = self.vault.root / "icon_paths.json"
        manifest.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
        try:
            self.native.run("icons", manifest, self.cache, timeout=12)
        except (OSError, subprocess.SubprocessError):
            pass

    def target(self, key):
        if not isinstance(key, str) or key not in self.advertised:
            raise RequestError(404, "图标已离开桌面")
        item, signature, path, source_parent = self.advertised[key]
        if identity(self.validate(path, source_parent)) != signature:
            raise RequestError(409, "文件已被替换，请重新打开游乐场")
        return path, item, signature

    def create_dummies(self):
        additions = []
        for name in DUMMIES:
            base = Path(name)
            for number in range(1, 1000):
                proposed = base if number == 1 else base.with_stem(f"{base.stem}（{number}）")
                path = self.root / proposed
                if exists(path):
                    try:
                        info = self.validate(path)
                    except (OSError, RequestError):
                        continue
                    if self.vault.dummies.get(path.name) == identity(info):
                        additions.append(self.describe(path, info))
                        break
                    continue
                try:
                    with path.open("xb") as handle:
                        handle.write(dummy_data(path.suffix))
                except FileExistsError:
                    continue
                info = self.validate(path)
                self.vault.dummies[path.name] = identity(info)
                self.vault.save()
                additions.append(self.describe(path, info))
                break
        return additions

    def destination(self):
        folder = self.vault.data.get("archive")
        return {"kind": "folder", "name": Path(folder["path"]).name or folder["path"],
                "path": folder["path"]} if folder else {"kind": self.vault.data.get("destinationKind", "none")}

    def choose_destination(self):
        if not self.picker_lock.acquire(blocking=False):
            raise RequestError(409, "文件夹选择窗口已打开")
        try:
            saved = self.destination()
            initial = Path(saved.get("path", self.root))
            selected = self.native.choose_folder(initial if initial.is_dir() else self.root)
            with self.mutex:
                if selected is not None:
                    self.set_destination(selected)
                return {"destination": self.destination(), "cancelled": selected is None}
        finally:
            self.picker_lock.release()

    def set_destination(self, folder, kind="none"):
        previous = self.vault.data.get("archive")
        previous_kind = self.vault.data.get("destinationKind")
        if folder is None:
            self.vault.data["destinationKind"] = kind
            self.vault.data.pop("archive", None)
        else:
            folder = folder.resolve(strict=True)
            if (not folder.is_dir() or folder == self.root or folder == self.vault.root
                    or self.vault.root in folder.parents or not os.access(folder, os.W_OK | os.X_OK)):
                raise RequestError(409, "请选择一个可写的本地文件夹，桌面本身和撤回库不可选")
            self.vault.data["archive"] = {"path": str(folder), "identity": identity(folder.lstat())}
            self.vault.data.pop("destinationKind", None)
        try:
            self.vault.save()
        except OSError:
            if previous is None:
                self.vault.data.pop("archive", None)
            else:
                self.vault.data["archive"] = previous
            if previous_kind is None:
                self.vault.data.pop("destinationKind", None)
            else:
                self.vault.data["destinationKind"] = previous_kind
            raise

    def prepare_move(self, path, item, signature, **details):
        source_parent = self.advertised[item["id"]][3]
        before = self.validate(path, source_parent)
        if identity(before) != signature:
            raise RequestError(409, "文件已被替换")
        backup = self.vault.root / f"{uuid.uuid4().hex}_{path.name}"
        if len(os.fsencode(backup.name)) > 245:
            backup = self.vault.root / uuid.uuid4().hex
        copy_snapshot(path, backup)
        after = self.validate(path, source_parent)
        if (identity(after) != signature
                or (after.st_mtime_ns, after.st_ctime_ns, after.st_size) !=
                (before.st_mtime_ns, before.st_ctime_ns, before.st_size)):
            raise RequestError(409, "备份时文件发生变动，请重试")
        entry = {
            "originalPath": str(path), "originalIdentity": signature,
            "backupPath": str(backup), "backupIdentity": identity(backup.lstat()),
            "trashPath": None, "isDummy": item["isDummy"], "stage": "pending", **details,
        }
        if source_parent is not None:
            entry["sourceParentIdentity"] = source_parent
        self.vault.stack.append(entry)
        try:
            self.vault.save()
        except OSError:
            self.vault.stack.remove(entry)
            raise
        return entry

    def finish_move(self, entry, item):
        entry["stage"] = "ready"
        self.items.pop(item["id"], None)
        self.advertised.pop(item["id"], None)
        self.vault.save()

    def discard_move(self, entry):
        self.vault.stack.remove(entry)
        self.vault.save()

    def trash(self, path, item, signature):
        entry = self.prepare_move(path, item, signature)
        error = None
        try:
            entry["trashPath"] = self.native.trash(path)
        except (OSError, subprocess.SubprocessError, ValueError) as caught:
            error = caught
        if identity_at(path) == signature:
            self.discard_move(entry)
            raise RequestError(409, "系统废纸篓未移走该文件" + (f"。{error}" if error else ""))
        self.finish_move(entry, item)

    def archive(self, path, item, signature):
        selected = self.vault.data["archive"]
        folder = Path(selected["path"])
        if folder.resolve() != folder or identity_at(folder) != selected["identity"]:
            raise RequestError(409, "归档文件夹已移动或离线，请重新选择")
        if folder == path or path in folder.parents:
            raise RequestError(409, "文件夹不能归档到自己或它的子文件夹")
        target = folder / path.name
        if exists(target):
            raise RequestError(409, f"归档文件夹里已有同名项目「{path.name}」")
        entry = self.prepare_move(path, item, signature, archivePath=str(target),
                                  archiveParentIdentity=selected["identity"], archiveIdentity=signature)

        def staged(staging_id):
            entry["archiveIdentity"] = staging_id
            self.vault.save()

        try:
            self.transfer(path, target, staged)
        except (OSError, subprocess.SubprocessError, RequestError):
            if identity_at(path) == signature:
                self.discard_move(entry)
            raise
        self.finish_move(entry, item)

    def transfer(self, source, target, record_published_identity):
        """Move exclusively. A cross-volume move retires the source through the system Trash."""
        try:
            move_exclusive(source, target)
            return
        except OSError as error:
            if error.errno != errno.EXDEV and getattr(error, "winerror", None) != 17:
                raise
        before = source.lstat()
        signature = identity(before)
        staging = target.parent / f".playground-transfer-{uuid.uuid4().hex}"
        copy_snapshot(source, staging)
        staged_id = identity(staging.lstat())
        record_published_identity(staged_id)
        after = source.lstat()
        if (identity(after) != signature or after.st_mtime_ns != before.st_mtime_ns
                or after.st_ctime_ns != before.st_ctime_ns or after.st_size != before.st_size):
            self.native.trash(staging)
            raise RequestError(409, "跨磁盘复制时源文件发生变化，请重试")
        try:
            move_exclusive(staging, target)
        except OSError:
            self.native.trash(staging)
            raise
        cause = None
        try:
            self.native.trash(source)
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            cause = error
        if identity_at(source) == signature:
            if identity_at(target) == staged_id:
                try:
                    self.native.trash(target)
                except (OSError, subprocess.SubprocessError, ValueError):
                    raise RequestError(409, "源文件仍在原处，跨磁盘副本也已保留") from cause
            raise RequestError(409, "跨磁盘移动需要源磁盘的废纸篓可用，源文件仍在原处") from cause

    def restore(self, mode):
        records = self.vault.stack[-1:] if mode == "last" else self.vault.stack[:]
        restored, blocked = [], []
        for entry in reversed(records):
            original = Path(entry["originalPath"])
            if (not original_parent_matches(entry, original, self.root)
                    or original.name.startswith(".") or original.name in SHORTCUTS):
                blocked.append(original.name)
                continue
            if exists(original):
                blocked.append(original.name)
                continue
            backup = Path(entry["backupPath"])
            if backup.parent != self.vault.root:
                blocked.append(original.name)
                continue
            entry["stage"] = "restoring"
            entry["restoreIdentities"] = [entry["originalIdentity"], entry["backupIdentity"]]
            if entry.get("archiveIdentity"):
                entry["restoreIdentities"].append(entry["archiveIdentity"])
            self.vault.save()
            try:
                self.restore_entry(original, backup, entry)
            except (OSError, subprocess.SubprocessError, RequestError):
                entry["stage"] = "ready"
                self.vault.save()
                blocked.append(original.name)
                continue
            parent = entry.get("sourceParentIdentity")
            info = self.validate(original, parent)
            if entry["isDummy"]:
                self.vault.dummies[original.name] = identity(info)
            self.vault.refresh_selection(self.root, original, entry["originalIdentity"], identity(info))
            self.vault.stack.remove(entry)
            self.vault.save()
            restored.append(self.describe(original, info, source_parent=parent))
        return restored, blocked

    def restore_entry(self, original, backup, entry):
        if entry.get("archivePath"):
            archived = Path(entry["archivePath"])
            if (archived.parent.resolve() == archived.parent
                    and identity_at(archived.parent) == entry["archiveParentIdentity"]
                    and identity_at(archived) == entry["archiveIdentity"]):
                def staged(staging_id):
                    entry["restoreIdentities"].append(staging_id)
                    self.vault.save()
                self.transfer(archived, original, staged)
                return
        if sys.platform == "darwin" and entry["trashPath"]:
            try:
                trash_path = Path(entry["trashPath"])
                if identity(trash_path.lstat()) == entry["originalIdentity"]:
                    move_exclusive(trash_path, original)
                    return
            except FileExistsError:
                raise
            except OSError:
                pass
        if identity(backup.lstat()) != entry["backupIdentity"]:
            raise OSError("撤回备份已被替换")
        try:
            move_exclusive(backup, original)
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise
            staging = original.parent / f".playground-restore-{uuid.uuid4().hex}"
            copy_snapshot(backup, staging)
            entry["restoreIdentities"].append(identity(staging.lstat()))
            self.vault.save()
            move_exclusive(staging, original)

    def clean_dummies(self):
        cleaned, failures = [], []
        for name, signature in list(self.vault.dummies.items()):
            path = self.root / name
            try:
                info = self.validate(path)
            except (OSError, RequestError):
                continue
            if identity(info) != signature:
                continue
            item = self.describe(path, info)
            try:
                self.trash(path, item, signature)
                cleaned.append(item["id"])
            except (OSError, RequestError, subprocess.SubprocessError):
                failures.append(name)
        return cleaned, failures


def fallback_icon(item):
    if item["isDir"]:
        content = ('<path fill="#2681cb" d="M7 30q0-6 6-6h35l11 10h58q6 0 6 7v66q0 7-7 7H14q-7 0-7-7Z"/>'
                   '<rect x="5" y="42" width="118" height="69" rx="8" fill="url(#a)"/>'
                   '<path d="M12 43h104" stroke="#b4efff" stroke-opacity=".6"/>')
        colors = ("#85dbfc", "#299ada")
    else:
        label, color = {
            "png": ("PNG", "#36a886"), "jpg": ("JPG", "#36a886"), "jpeg": ("JPG", "#36a886"),
            "pdf": ("PDF", "#d75553"), "docx": ("DOC", "#367bc4"), "pptx": ("PPT", "#ce6b4e"),
            "txt": ("TXT", "#61728b"), "wav": ("WAV", "#7865b9"), "zip": ("ZIP", "#ad7942"),
        }.get(item["ext"], ("FILE", "#526681"))
        content = (
            '<path fill="url(#a)" stroke="#dbe1ed" d="M28 8h50l25 25v77q0 10-10 10H34q-10 0-10-10V18q0-10 4-10Z"/>'
            '<path fill="#c2ccdc" d="M78 8v20q0 5 5 5h20Z"/>'
            '<path d="M38 49h50M38 58h39M38 67h48" stroke="#c9d1de" stroke-width="3" stroke-linecap="round"/>'
            f'<rect x="32" y="77" width="63" height="24" rx="6" fill="{color}"/>'
            f'<text x="63.5" y="94" text-anchor="middle" font-family="sans-serif" font-weight="700" '
            f'font-size="13" fill="#fff">{label}</text>'
        )
        colors = ("#ffffff", "#dbe3ef")
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128" viewBox="0 0 128 128">'
            f'<defs><linearGradient id="a" x2="0%" y2="100%"><stop stop-color="{colors[0]}"/>'
            f'<stop offset="1" stop-color="{colors[1]}"/></linearGradient></defs>{content}</svg>').encode()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def send_data(self, status, body=b"", mime="application/json; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self'; connect-src 'self'",
        )
        self.end_headers()
        if body:
            self.wfile.write(body)

    def send_json(self, result, status=200):
        self.send_data(status, json.dumps(result, ensure_ascii=False).encode())

    def do_GET(self):
        self.handle_request(False)

    def do_POST(self):
        self.handle_request(True)

    def handle_request(self, post):
        try:
            parsed = urlsplit(self.path)
            host = f"127.0.0.1:{self.server.server_port}"
            if self.headers.get("Host") != host or parsed.scheme or parsed.netloc:
                raise RequestError(403, "只接受本机连接")
            origin = self.headers.get("Origin")
            if origin and origin != "http://" + host:
                raise RequestError(403, "来源不匹配")
            if not post and parsed.path in {"/", "/index.html"}:
                self.send_data(200, (ROOT / "app/index.html").read_bytes(), "text/html; charset=utf-8")
                return
            if not post and parsed.path == "/api/ping":
                self.send_json({"running": True, "windowConnected": self.server.window_connected,
                                "activation": self.server.activation})
                return
            key = self.headers.get("X-Playground-Key", "")
            if not post and (parsed.path == "/api/wallpaper" or parsed.path.startswith("/api/icon/")):
                key = parse_qs(parsed.query).get("key", [""])[0]
            desktop = self.server.desktop
            if not hmac.compare_digest(key.encode(), desktop.token.encode()):
                raise RequestError(403, "请由启动器打开游乐场")
            if not post and parsed.path == "/api/init":
                self.server.last_seen = time.monotonic()
            if post:
                if self.headers.get_content_type() != "application/json":
                    raise RequestError(415, "需要 JSON 请求")
                size = int(self.headers.get("Content-Length") or "0")
                if not 0 < size <= 4096:
                    raise RequestError(400, "请求大小无效")
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise RequestError(400, "请求必须是 JSON 对象")
            else:
                data = {}
            if post and parsed.path == "/api/activate":
                self.server.activation += 1
                self.send_json({"active": self.server.window_connected, "browserPid": self.server.browser_pid})
                return
            if post and parsed.path in {"/api/choose-destination", "/api/choose-play-files"}:
                if data:
                    raise RequestError(400, "路径请通过系统选择窗口设置")
                try:
                    result = (desktop.choose_destination() if parsed.path == "/api/choose-destination"
                              else desktop.choose_play_files())
                finally:
                    self.server.activation += 1
                self.send_json(result)
                return
            with desktop.mutex:
                if post:
                    result = self.mutate(desktop, parsed.path, data)
                else:
                    result = self.read_api(desktop, parsed.path)
            if result is not None:
                self.send_json(result)
        except RequestError as error:
            self.send_json({"error": str(error)}, error.status)
        except FileNotFoundError:
            self.send_json({"error": "该文件已离开桌面"}, 404)
        except (ValueError, UnicodeError):
            self.send_json({"error": "请求参数无效"}, 400)
        except (OSError, subprocess.SubprocessError) as error:
            if not isinstance(error, (BrokenPipeError, ConnectionResetError, socket.timeout)):
                self.send_json({"error": f"系统操作未完成。{error}"}, 409)

    def read_api(self, desktop, path):
        if path == "/api/init":
            return {
                "os": PLATFORM, "screen": desktop.screen, "hasWallpaper": desktop.wallpaper is not None,
                "wallpaperFit": desktop.wallpaper_fit, "safeLockTargetsOnly": False,
                "undoCount": len(desktop.vault.stack), "items": desktop.scan(),
                "destination": desktop.destination(), "playSelection": desktop.play_status(),
            }
        if path == "/api/play-files":
            return {"items": [item for item, _ in desktop.play_catalog()], "activeIds": list(desktop.items),
                    "playSelection": desktop.play_status()}
        if path == "/api/wallpaper":
            try:
                data = desktop.wallpaper.read_bytes() if desktop.wallpaper else b""
            except OSError:
                data = b""
            if data:
                self.send_data(200, data, mimetypes.guess_type(str(desktop.wallpaper))[0] or "image/png")
            else:
                self.send_data(204)
            return None
        if path.startswith("/api/icon/"):
            key = path.rsplit("/", 1)[-1]
            known = desktop.advertised.get(key)
            if known is None:
                raise RequestError(404, "图标不存在")
            item = known[0]
            cached = desktop.cache / f"{key}.png"
            try:
                data = cached.read_bytes() if sys.platform == "darwin" else b""
            except OSError:
                data = b""
            self.send_data(200, data or fallback_icon(item), "image/png" if data else "image/svg+xml")
            return None
        raise RequestError(404, "接口不存在")

    def mutate(self, desktop, path, data):
        stack = desktop.vault.stack
        if path == "/api/watch-browser" and sys.platform == "win32":
            pid = data.get("pid")
            if type(pid) is not int or not 0 < pid < 2 ** 32:
                raise RequestError(400, "无效的浏览器进程")
            self.server.watch_browser(pid)
            return {"watching": True}
        if path == "/api/window-ready":
            self.server.window_connected = True
            self.server.last_seen = time.monotonic()
            return {"ready": True}
        if path == "/api/quit":
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return {"quitting": True}
        if path == "/api/spawn-dummies":
            added = desktop.create_dummies()
            return {"items": added, "activeItems": desktop.scan(), "undoCount": len(stack),
                    "playSelection": desktop.play_status()}
        if path == "/api/play-files":
            desktop.set_play_selection(data)
            return {"activeItems": desktop.scan(), "playSelection": desktop.play_status()}
        if path == "/api/destination":
            kind = data.get("kind")
            if kind not in ("none", "trash") or len(data) != 1:
                raise RequestError(400, "归档路径请通过系统文件夹选择窗口设置")
            desktop.set_destination(None, kind)
            return {"destination": desktop.destination()}
        if path in {"/api/trash", "/api/pocket"}:
            destination = desktop.destination() if path == "/api/pocket" else {"kind": "trash"}
            if path == "/api/pocket" and data.get("destination") != destination:
                raise RequestError(409, "进袋去向已变更，请重新击球")
            if type(data.get("onlyDummies", False)) is not bool or type(data.get("protectFiles", False)) is not bool:
                raise RequestError(400, "文件保护状态必须为布尔值")
            target, item, signature = desktop.target(data.get("id"))
            if path == "/api/trash" and target.parent != desktop.root:
                raise RequestError(403, "桌面外文件须通过参赛进袋处理")
            if path == "/api/pocket":
                if item["id"] not in desktop.items:
                    raise RequestError(409, "这个文件已不在当前参赛名单")
                if data.get("protectFiles") or destination["kind"] == "none":
                    return {"pocketed": True, "unchanged": True, "protected": bool(data.get("protectFiles")),
                            "undoCount": len(stack)}
            if data.get("onlyDummies") and not item["isDummy"]:
                return {"trashed": False, "protected": True, "undoCount": len(stack)}
            if destination["kind"] == "folder":
                desktop.archive(target, item, signature)
                return {"archived": True, "destination": destination, "undoCount": len(stack)}
            desktop.trash(target, item, signature)
            result = {"trashed": True, "undoCount": len(stack)}
            if path == "/api/pocket":
                result["destination"] = destination
            return result
        if path == "/api/restore":
            mode = data.get("mode", "last")
            if mode not in ("last", "all"):
                raise RequestError(400, "mode 必须为 last 或 all")
            restored, blocked = desktop.restore(mode)
            return {"restoredItems": restored, "blocked": blocked, "undoCount": len(stack),
                    "activeItems": desktop.scan(preferred=restored), "playSelection": desktop.play_status()}
        if path == "/api/clean-dummies":
            cleaned, failures = desktop.clean_dummies()
            return {"cleanedIds": cleaned, "failures": failures, "activeItems": desktop.scan(),
                    "undoCount": len(stack), "playSelection": desktop.play_status()}
        if path == "/api/open":
            target, _, _ = desktop.target(data.get("id"))
            desktop.native.open(target)
            return {"opened": True}
        raise RequestError(404, "接口不存在")


class Service(ThreadingHTTPServer):
    daemon_threads = False
    allow_reuse_address = True

    def watch_browser(self, pid):
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self.browser_pid = pid

        def wait_until_closed():
            try:
                exited = kernel.WaitForSingleObject(handle, 0xffffffff) == 0
            finally:
                kernel.CloseHandle(handle)
            if exited and self.browser_pid == pid:
                self.window_connected = False
                self.shutdown()

        threading.Thread(target=wait_until_closed, daemon=True).start()

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(15)
        return connection, address

    def service_actions(self):
        if self.last_seen is not None and time.monotonic() - self.last_seen > 75:
            threading.Thread(target=self.shutdown, daemon=True).start()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=17890)
    parser.add_argument("--desktop", type=Path)
    parser.add_argument("--vault", type=Path, default=Path.home() / ".desktop_playground_vault")
    args = parser.parse_args()
    if not PLATFORM:
        parser.error("需要 macOS 或 Windows")
    native = Native()
    directory = args.desktop if args.desktop is not None else native.desktop()
    vault_path = args.vault.resolve()
    if vault_path == directory.resolve() or directory.resolve() in vault_path.parents:
        parser.error("撤回库必须在桌面目录之外")
    try:
        vault = UndoVault(vault_path)
    except OSError as error:
        if error.errno in {errno.EAGAIN, errno.EACCES, errno.EDEADLK} and (vault_path / "service.lock").exists():
            parser.exit(23, "本地服务已在运行。\n")
        raise
    try:
        desktop = Desktop(directory, vault, secrets.token_urlsafe(32), native)
    except PermissionError as error:
        parser.exit(1, f"没有权限读取桌面或撤回库。{error}\n")
    try:
        service = Service(("127.0.0.1", args.port), Handler)
    except OSError as error:
        if error.errno not in (errno.EADDRINUSE, 10048):
            raise
        service = Service(("127.0.0.1", 0), Handler)
    service.desktop = desktop
    service.window_connected = False
    service.last_seen = time.monotonic()
    service.activation = 0
    service.browser_pid = None
    runtime = {"port": service.server_port, "token": desktop.token, "desktop": str(desktop.root)}
    with service:
        pending = vault.root / "session.tmp"
        descriptor = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as state:
            json.dump(runtime, state, ensure_ascii=False)
        os.replace(pending, vault.root / "session.json")
        print(json.dumps(runtime), flush=True)
        try:
            service.serve_forever(poll_interval=0.25)
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
