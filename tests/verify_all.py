"""End-to-end checks using an isolated Desktop folder and the OS recycle bridge."""

import ast
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import sysconfig
import tempfile
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import wave
import zipfile

ROOT = Path(__file__).resolve().parents[1]
NAMES = {
    "老板画的大饼.pptx", "打死不改终版_v18.docx", "下班前5分钟急活.pdf",
    "无效会议纪要.txt", "甲方凌晨语音需求.wav", "忘贴的报销发票.png",
}
SHORTCUT = "启动桌面游乐场.command" if sys.platform == "darwin" else "启动桌面游乐场.bat"


def dependencies():
    standard = set(getattr(sys, "stdlib_module_names", ())) | set(sys.builtin_module_names)
    if not getattr(sys, "stdlib_module_names", None):
        library = Path(sysconfig.get_path("stdlib"))
        standard.update(child.stem for child in library.iterdir()
                        if child.is_dir() and (child / "__init__.py").is_file() or child.suffix == ".py")
        standard.update(child.name.split(".")[0] for child in (library / "lib-dynload").glob("*"))
        standard.update({"msvcrt", "fcntl", "winreg"})
    forbidden = {("os", "remove"), ("os", "unlink"), ("shutil", "rmtree"), ("Path", "unlink")}
    for path in ROOT.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(value.name.split(".")[0] in standard for value in node.names), path
            if isinstance(node, ast.ImportFrom):
                assert not node.level and node.module.split(".")[0] in standard, path
                assert all((node.module, value.name) not in forbidden for value in node.names), path
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in {"unlink", "rmtree"}, (path, node.lineno)
                if isinstance(node.func.value, ast.Name):
                    assert (node.func.value.id, node.func.attr) not in forbidden, (path, node.lineno)
    for path in (ROOT / "app/index.html", ROOT / "scripts/mac_desktop_window.js"):
        html = path.read_text(encoding="utf-8")
        assert 'https://' not in html and '<script src=' not in html
    skill = (ROOT / "SKILL.md").read_text(encoding="utf-8")
    assert skill.startswith("---\nname: desktop-icon-playground\ndescription: ")
    assert skill.split("---\n", 2)[2].startswith("\n# ")
    assert '--detach --create-shortcut' in skill


class Client:
    def __init__(self, data):
        self.port = data["port"]
        self.token = data["token"]
        self.url = f"http://127.0.0.1:{self.port}"

    def request(self, path, body=None, *, raw=False, auth=True):
        headers = {"X-Playground-Key": self.token} if auth else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        with urlopen(
            Request(self.url + path, json.dumps(body).encode() if body is not None else None, headers),
            timeout=140,
        ) as response:
            payload = response.read()
            return (response.status, response.headers.get_content_type(), payload) if raw else json.loads(payload)

    def get(self, name, **kwargs):
        return self.request("/api/" + name, **kwargs)

    def post(self, name, body=None):
        return self.request("/api/" + name, {} if body is None else body)


@contextmanager
def service(desktop, vault, port, picked_folder=None, picked_files=()):
    server = ROOT / "app/server.py"
    command = [sys.executable, "-B", str(server)]
    if picked_folder or picked_files:
        # Stub the dialog results. The service, file moves and persisted state are real.
        select = (
            'import json,runpy,sys; from pathlib import Path; '
            'server,folder,files=sys.argv[1:4]; sys.argv=[server,*sys.argv[4:]]; '
            'app=runpy.run_path(server); native=app["Native"]; '
            'native.choose_folder=lambda self,initial:Path(folder) if folder else None; '
            'native.choose_files=lambda self,initial:[Path(p) for p in json.loads(files)]; app["main"]()'
        )
        command = [sys.executable, "-B", "-c", select, str(server), str(picked_folder or ""),
                   json.dumps(list(map(str, picked_files)))]
    process = subprocess.Popen(
        [*command, "--desktop", str(desktop), "--vault", str(vault), "--port", str(port)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    client = None
    try:
        line = process.stdout.readline()
        assert line, process.stderr.read()
        client = Client(json.loads(line))
        yield client
    finally:
        if process.poll() is None:
            try:
                if client:
                    client.post("quit")
                process.wait(timeout=6)
            except (OSError, subprocess.TimeoutExpired):
                process.kill()
                process.wait(timeout=6)
        process.stdout.close()
        diagnostics = process.stderr.read()
        process.stderr.close()
        assert process.returncode == 0, diagnostics


def status(expected, call):
    try:
        call()
    except HTTPError as failure:
        assert failure.code == expected, (failure.code, failure.read())
    else:
        raise AssertionError(f"Expected HTTP {expected}")


def main():
    dependencies()
    print("PASS 1/9 零外部依赖、技能入口、禁止永久删除调用", flush=True)
    with tempfile.TemporaryDirectory(prefix="playground-verify-") as temp:
        base = Path(temp).resolve()
        desktop = base / "Desktop"
        desktop.mkdir()
        vault = base / "Vault"
        hidden = desktop / ".DS_Store"
        hidden.write_bytes(b"finder fixture")
        hidden_sentinel = desktop / ".playground-hidden-test"
        hidden_sentinel.write_bytes(b"hidden")
        (desktop / SHORTCUT).write_bytes(b"shortcut")
        personal = desktop / "真实文件.txt"
        personal.write_bytes(b"keep my file")
        outside = base / "outside.txt"
        outside.write_bytes(b"outside")
        if sys.platform == "darwin":
            (desktop / "链接.txt").symlink_to(outside)
        collision = desktop / "无效会议纪要.txt"
        collision.write_bytes(b"existing personal notes")
        with socket.socket() as occupied:
            occupied.bind(("127.0.0.1", 0))
            occupied.listen(1)
            port = occupied.getsockname()[1]
            with service(desktop, vault, port) as client:
                assert client.port != port
                result = client.get("init")
                assert result["os"] in {"macOS", "Windows"} and result["safeLockTargetsOnly"] is False
                assert {item["name"] for item in result["items"]} == {personal.name, collision.name}
                first_icon = result["items"][0]["iconUrl"]
                status(403, lambda: client.get("init", auth=False))
                status(404, lambda: client.post("trash", {"id": "../outside.txt"}))
                icon = client.request(first_icon + "?" + urlencode({"key": client.token}), raw=True)
                assert icon[0] == 200 and icon[1] in {"image/png", "image/svg+xml"} and icon[2]
                assert client.get("wallpaper?" + urlencode({"key": client.token}), raw=True)[0] in {200, 204}
                print("PASS 2/9 服务启动、动态端口、桌面扫描和访问边界", flush=True)

                items = client.post("spawn-dummies")["items"]
                assert len(items) == 6 and all(item["isDummy"] for item in items)
                names = {item["name"] for item in items}
                assert names == NAMES - {collision.name} | {"无效会议纪要（2）.txt"}, names
                assert {item["id"] for item in client.post("spawn-dummies")["items"]} == {item["id"] for item in items}
                assert all((desktop / item["name"]).stat().st_size > 10 for item in items)
                assert zipfile.is_zipfile(desktop / "老板画的大饼.pptx")
                assert zipfile.is_zipfile(desktop / "打死不改终版_v18.docx")
                with wave.open(str(desktop / "甲方凌晨语音需求.wav")) as sample:
                    assert sample.getnframes() > 0
                print("PASS 3/9 生成六种靶子、重复调用及同名保护", flush=True)

                target = next(item for item in items if item["ext"] == "png")
                original = desktop / target["name"]
                exact = original.read_bytes()
                result = client.post("trash", {"id": target["id"], "onlyDummies": True})
                assert result == {"trashed": True, "undoCount": 1}, result
                assert not original.exists()
                record = json.loads((vault / "undo_stack.json").read_text(encoding="utf-8"))["stack"][0]
                assert Path(record["backupPath"]).read_bytes() == exact
                if sys.platform == "darwin":
                    assert record["trashPath"] and Path(record["trashPath"]).name
                original.write_bytes(b"new file at the same path")
                blocked = client.post("restore", {"mode": "last"})
                assert blocked["blocked"] == [original.name] and blocked["undoCount"] == 1
                assert original.read_bytes() == b"new file at the same path"
                original.rename(base / "new file preserved")
            with service(desktop, vault, port) as client:
                assert client.get("init")["undoCount"] == 1
                result = client.post("restore", {"mode": "last"})
                assert result["undoCount"] == 0 and original.read_bytes() == exact, result
                assert result["restoredItems"][0]["isDummy"]
                print("PASS 4/9 系统废纸篓、逐字节恢复、同名冲突与跨启动撤回", flush=True)

                true_item = next(item for item in client.get("init")["items"] if item["name"] == personal.name)
                result = client.post("trash", {"id": true_item["id"], "onlyDummies": True})
                assert result["protected"] and not result["trashed"] and personal.read_bytes() == b"keep my file"
                assert outside.read_bytes() == b"outside"
                print("PASS 5/9 保护真文件", flush=True)

                result = client.post("clean-dummies")
                assert len(result["cleanedIds"]) == 6 and not result["failures"], result
                assert all(not (desktop / name).exists() for name in names)
                assert collision.read_bytes() == b"existing personal notes"
                assert hidden_sentinel.read_bytes() == b"hidden" and personal.read_bytes() == b"keep my file"
                assert not client.post("clean-dummies")["cleanedIds"]
                print("PASS 6/9 一键清场、真实文件及隐藏文件保持原样", flush=True)
            folder = base / "归档 文件夹"
            folder.mkdir()
            with service(desktop, vault, port, picked_folder=folder) as client:
                status(400, lambda: client.post("choose-destination", {"path": str(folder)}))
                picked = client.post("choose-destination")
                selected = picked["destination"]
                assert not picked["cancelled"] and selected["kind"] == "folder" and selected["name"] == folder.name
                assert client.get("init")["destination"] == selected
                assert client.post("window-ready")["ready"]
                previous_activation = client.get("ping", auth=False)["activation"]
                assert client.post("activate")["active"]
                assert client.get("ping", auth=False)["activation"] == previous_activation + 1
                source = desktop / "真实文件.txt"
                archive_copy = folder / source.name
                archive_copy.write_bytes(b"previous archive copy")
                item = next(item for item in client.get("init")["items"] if item["name"] == source.name)
                request = {"id": item["id"], "protectFiles": False, "destination": selected}
                protected = client.post("pocket", {**request, "protectFiles": True})
                assert protected["pocketed"] and protected["protected"] and source.read_bytes() == b"keep my file"
                dummy = client.post("spawn-dummies")["items"][0]
                dummy_path = desktop / dummy["name"]
                dummy_bytes = dummy_path.read_bytes()
                dummy_result = client.post("pocket", {"id": dummy["id"], "protectFiles": True,
                                                      "destination": selected})
                assert dummy_result["pocketed"] and dummy_path.read_bytes() == dummy_bytes
                status(409, lambda: client.post("pocket", request))
                assert source.read_bytes() == b"keep my file" and archive_copy.read_bytes() == b"previous archive copy"
                archive_copy.rename(base / "preserved archive copy")
                status(409, lambda: client.post("pocket", {**request, "destination": {"kind": "trash"}}))
                result = client.post("pocket", request)
                assert result["archived"] and not source.exists() and archive_copy.read_bytes() == b"keep my file"
                archive_copy.write_bytes(b"edited after archiving")
            with service(desktop, vault, port) as client:
                assert client.get("init")["destination"] == selected
                assert client.post("destination", {"kind": "trash"})["destination"] == {"kind": "trash"}
                result = client.post("restore", {"mode": "last"})
                assert result["restoredItems"] and not archive_copy.exists()
                assert source.read_bytes() == b"edited after archiving"
                assert (base / "preserved archive copy").read_bytes() == b"previous archive copy"
                print("PASS 7/9 文件夹归档、保护与同名冲突、切回废纸篓后仍可撤回、窗口唤回接口", flush=True)
            older = desktop / "一份旧文件.txt"
            older.write_bytes(b"picked for a solo game")
            os.utime(older, (1, 1))
            for i in range(29):
                (desktop / f"较新文件{i:02}.txt").write_text("untouched", encoding="utf-8")
            with service(desktop, vault, port) as client:
                before = client.get("init")
                assert before["destination"] == {"kind": "trash"}
                assert client.post("destination", {"kind": "none"})["destination"] == {"kind": "none"}
                catalog = client.get("play-files")
                chosen = next(item for item in catalog["items"] if item["name"] == older.name)
                assert chosen["id"] not in catalog["activeIds"]
                formerly_active = catalog["activeIds"][0]
                result = client.post("play-files", {"mode": "custom", "ids": [chosen["id"]]})
                assert result["activeItems"] == [chosen] and result["playSelection"]["count"] == 1
                dropped = client.post("pocket", {"id": chosen["id"], "protectFiles": False,
                                                 "destination": {"kind": "none"}})
                assert dropped["pocketed"] and dropped["unchanged"] and older.read_bytes() == b"picked for a solo game"
                status(409, lambda: client.post("pocket", {"id": formerly_active, "protectFiles": False,
                                                           "destination": {"kind": "none"}}))
            with service(desktop, vault, port) as client:
                status_now = client.get("init")
                assert status_now["destination"] == {"kind": "none"}
                assert [item["name"] for item in status_now["items"]] == [older.name]
                result = client.post("play-files", {"mode": "custom", "ids": []})
                assert result["activeItems"] == []
                result = client.post("play-files", {"mode": "desktop"})
                assert len(result["activeItems"]) > 1 and result["playSelection"]["mode"] == "desktop"
                print("PASS 8/9 无去向进球、自选单文件、空名单、名单持久化", flush=True)
            documents = base / "本地文件"
            documents.mkdir()
            selected_file = documents / "同名.txt"
            selected_file.write_bytes(b"original in Documents")
            sibling = desktop / selected_file.name
            sibling.write_bytes(b"different item on Desktop")
            with service(desktop, vault, port, picked_folder=folder, picked_files=[selected_file]) as client:
                assert not any(item.get("sourceFolder") for item in client.get("play-files")["items"])
                status(400, lambda: client.post("choose-play-files", {"path": str(selected_file)}))
                chosen = client.post("choose-play-files")["items"][0]
                choices = [item for item in client.get("play-files")["items"] if item["name"] == sibling.name]
                assert len(choices) == 2 and len({item["id"] for item in choices}) == 2
                assert chosen["sourceFolder"] == str(documents)
                state = client.post("play-files", {"mode": "custom", "ids": [chosen["id"]]})
                assert state["activeItems"] == [chosen]
                status(403, lambda: client.post("trash", {"id": chosen["id"]}))
                target = client.post("choose-destination")["destination"]
                moved = client.post("pocket", {"id": chosen["id"], "destination": target})
                archived = folder / selected_file.name
                assert moved["archived"] and not selected_file.exists() and archived.read_bytes() == b"original in Documents"
                assert sibling.read_bytes() == b"different item on Desktop"
            with service(desktop, vault, port) as client:
                assert not client.get("init")["items"]
                undone = client.post("restore", {"mode": "last"})
                assert [item["sourceFolder"] for item in undone["activeItems"]] == [str(documents)]
                assert selected_file.read_bytes() == b"original in Documents" and not archived.exists()
                print("PASS 9/9 本机多选入口、同名区分、桌面外文件归档与跨启动原目录撤回", flush=True)
    print("全部通过（9/9）")


if __name__ == "__main__":
    main()
