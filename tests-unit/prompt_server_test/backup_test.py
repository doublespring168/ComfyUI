import asyncio
import io
import os
import sqlite3
import stat
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import pytest_asyncio
from aiohttp import web

import folder_paths
from app import backup
from app.backup_routes import BackupRoutes
from app.database import db
from app.user_manager import UserManager


STAMP = "20261221001"
JOB = "2d42d6ac-40cc-47c3-b310-4ea72ca2f565"
EXPORT = f"/api/backup/export?stamp={STAMP}&job={JOB}"
INSPECT = "/api/backup/inspect"
RESTORE = "/api/backup/restore"
PROGRESS = f"/api/backup/progress?job={JOB}"
LOCAL = {"X-Comfy-Backup": "local"}


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def zip_bytes(files):
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w") as archive:
        for name, data in files:
            archive.writestr(name, data)
    return result.getvalue()


def bundle(*children):
    return zip_bytes([(f"{label}-{STAMP}.zip", zip_bytes(files)) for label, files in children])


@pytest_asyncio.fixture
async def site(tmp_path, monkeypatch, aiohttp_client):
    monkeypatch.delenv("COMFYUI_BACKUP_TOKEN", raising=False)
    monkeypatch.setattr(folder_paths, "base_path", str(tmp_path))
    for name in ("user", "input", "output", "previews"):
        monkeypatch.setattr(folder_paths, name + "_directory", str(tmp_path / name))
    monkeypatch.setattr(db.args, "database_url", None)
    monkeypatch.setattr(db.args, "multi_user", False)
    users = UserManager()
    queue = Mock()
    queue.get_tasks_remaining.return_value = 0
    routes = BackupRoutes(users, queue, Mock())
    app = web.Application(client_max_size=1024)
    routes.register(app)
    user_routes = web.RouteTableDef()
    users.add_routes(user_routes)
    app.add_routes(user_routes)
    client = await aiohttp_client(app)
    profile = tmp_path / "user/default"
    return SimpleNamespace(root=tmp_path, profile=profile, client=client, routes=routes, queue=queue)


async def export(site):
    response = await site.client.post(EXPORT, headers=LOCAL)
    assert response.status == 200, await response.text()
    data = await response.read()
    assert response.content_type == "application/zip"
    assert response.content_length == len(data)
    return data


async def inspect(site, data):
    response = await site.client.post(INSPECT, data=data, headers=LOCAL)
    assert response.status == 200, await response.text()
    return await response.json()


async def restore(site, ticket, ids, headers=LOCAL):
    return await site.client.post(RESTORE, json={"ticket": ticket, "ids": ids}, headers=headers)


pytestmark = pytest.mark.asyncio


async def test_back_up_and_restore_all_present_categories(site):
    files = {
        "workflows": ("user/default/workflows/海报/工作流.json", "海报".encode()),
        "bookmarks": ("user/default/workflows/.index.json", b"[]"),
        "versions": ("user/default/workflow-works/a/versions/v1.json", b'{"id":1}'),
        "runs": ("user/default/workflow-works/a/runs/j.json", b'{"versionId":1}'),
        "images": ("user/default/workflow-works/b/images/1.png", os.urandom(4096)),
        "videos": ("user/default/workflow-works/a/videos/1.mp4.json", b'{"filename":"v.mp4"}'),
        "sources": ("user/default/workflow-works/material-sources.json", b"{}"),
        "settings": ("user/default/comfy.settings.json", b'{"language":"zh"}'),
        "keybindings": ("user/default/keybindings/keys.json", b"[]"),
        "css": ("user/default/user.css", b"body {}"),
        "templates": ("user/default/comfy.templates.json", b"[]"),
        "subgraphs": ("user/default/subgraphs/a.json", b"{}"),
        "input": ("input/原图.png", os.urandom(2000)),
        "output": ("output/folder/v.mp4", os.urandom(8192)),
        "datasets": ("datasets/train/a.txt", b"caption"),
        "previews": ("previews/p.webp", b"preview"),
        "nodes": ("custom_nodes/ala_poster/__init__.py", b"enabled = True"),
        "scripts": ("z_shell/start.sh", b"echo ok"),
        "model_paths": ("extra_model_paths.yaml", b"paths: {}"),
    }
    excluded = ["user/another/workflows/b.json", "user/default/workflow-works/pending/j.json",
                "models/b.safetensors", "temp/preview.png", "custom_nodes/.git/config",
                "custom_nodes/__pycache__/old.pyc"]
    for name, content in files.values():
        write(site.root / name, content)
    for name in excluded:
        write(site.root / name, b"excluded")
    (site.root / "z_shell/start.sh").chmod(0o755)
    data = await export(site)
    result = await inspect(site, data)
    assert {item["id"] for item in result["entries"]} == set(files)
    with zipfile.ZipFile(io.BytesIO(data)) as outer:
        assert len(outer.namelist()) == len(files)
        for item in result["entries"]:
            filename = item["filename"]
            assert filename.endswith("-20261221001.zip")
            assert item["count"] == 1
            expected = files[item["id"]][1]
            assert item["size"] == len(expected)
            with zipfile.ZipFile(io.BytesIO(outer.read(filename))) as inner:
                assert inner.read(inner.namelist()[0]) == expected
    for name, _ in files.values():
        (site.root / name).unlink()
    response = await restore(site, result["ticket"], list(files))
    assert await response.json() == {"ok": True}
    for name, expected in files.values():
        assert (site.root / name).read_bytes() == expected
    if os.name != "nt":
        assert os.access(site.root / "z_shell/start.sh", os.X_OK)
    assert all((site.root / name).read_bytes() == b"excluded" for name in excluded)


async def test_only_selected_snapshots_replace_newer_data(site):
    workflow = write(site.profile / "workflows/a.json", b"saved")
    bookmark = write(site.profile / "workflows/.index.json", b"old")
    version = write(site.profile / "workflow-works/id/versions/1.json", b"version")
    image = write(site.profile / "workflow-works/id/images/a.png", b"image")
    result = await inspect(site, await export(site))
    for path in (workflow, bookmark, version, image):
        path.write_bytes(b"new")
    extra = write(site.profile / "workflows/new.json", b"new workflow")
    new_image = write(site.profile / "workflow-works/new/images/b.png", b"new image")
    other = write(site.profile / "workflow-works/new/runs/r.json", b"new run")
    response = await restore(site, result["ticket"], ["images", "workflows"])
    assert response.status == 200
    assert workflow.read_bytes() == b"saved"
    assert image.read_bytes() == b"image"
    assert not extra.exists() and not new_image.exists()
    assert bookmark.read_bytes() == version.read_bytes() == b"new"
    assert other.read_bytes() == b"new run"
    assert (await restore(site, result["ticket"], ["workflows"])).status == 410


async def test_active_wal_database_preserves_committed_changes(site):
    path = site.root / "user/comfyui.db"
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE tags (name TEXT)")
        conn.execute("INSERT INTO tags VALUES ('before')")
        conn.commit()
        assert Path(str(path) + "-wal").stat().st_size > 0
        result = await inspect(site, await export(site))
        conn.execute("UPDATE tags SET name='after'")
        conn.commit()
        response = await restore(site, result["ticket"], ["database"])
        assert response.status == 200
        assert conn.execute("SELECT name FROM tags").fetchall() == [("before",)]
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    finally:
        conn.close()


async def test_rejects_foreign_code_before_any_selected_write(site):
    path = write(site.profile / "workflows/a.json", b"old")
    script = write(site.root / "z_shell/start.sh", b"saved")
    result = await inspect(site, await export(site))
    (site.root / "user/__backup/signing.key").write_bytes(os.urandom(32))
    path.write_bytes(b"changed")
    script.write_bytes(b"live")
    response = await restore(site, result["ticket"], ["workflows", "scripts"])
    assert await response.json() == {"error": "untrusted"}
    assert path.read_bytes() == b"changed" and script.read_bytes() == b"live"
    assert (await restore(site, result["ticket"], ["workflows"])).status == 200
    assert path.read_bytes() == b"old" and script.read_bytes() == b"live"


async def test_failed_file_commit_rolls_back_all_files(site, monkeypatch):
    folder = site.profile / "workflows"
    files = [write(folder / name, b"archive") for name in ["a.json", "b.json"]]
    result = await inspect(site, await export(site))
    for file in files:
        file.write_bytes(b"current")
    original = Path.replace
    writes = []

    def fail_second_write(source, target):
        if source.parent.name == "new":
            writes.append(target)
            if len(writes) == 2:
                raise OSError("disk unavailable")
        return original(source, target)

    monkeypatch.setattr(Path, "replace", fail_second_write)
    response = await restore(site, result["ticket"], ["workflows"])
    assert response.status == 500
    assert [p.read_bytes() for p in files] == [b"current", b"current"]


@pytest.mark.parametrize("name", ["../x", "/x", "C:/windows", "x\\..\\y", "x//y", "./a", ".index.json", ".INDEX.JSON"])
async def test_rejects_unsafe_or_out_of_category_workflow_paths(site, name):
    response = await site.client.post(INSPECT, data=bundle(("工作流", [(name, b"{}")])), headers=LOCAL)
    assert await response.json() == {"error": "invalid"}


@pytest.mark.parametrize("data", [
    b"not a zip", zip_bytes([]), zip_bytes([("工作流-20261221001.zip", b"broken")]),
    bundle(("未知类别", [("file", b"1")])), bundle(("工作流", [])),
    bundle(("工作流", [("A.json", b"1"), ("a.json", b"2")])),
    bundle(("用户设置", [("user.css", b"1")])),
    bundle(("历史图片", [("id/versions/a.json", b"1")])),
    bundle(("工作流版本", [("pending/versions/a.json", b"1")])),
])
async def test_rejects_malformed_or_ambiguous_zip_before_restore(site, data):
    current = write(site.profile / "workflows/a.json", b"unchanged")
    response = await site.client.post(INSPECT, data=data, headers=LOCAL)
    assert response.status == 400 and await response.json() == {"error": "invalid"}
    assert current.read_bytes() == b"unchanged"


async def test_no_symlinks_in_archive_or_restore_destination(site):
    link = zipfile.ZipInfo("a")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    response = await site.client.post(INSPECT, data=bundle(("输入素材", [(link, b"outside")])), headers=LOCAL)
    assert response.status == 400
    outside = write(site.root / "elsewhere/a", b"safe")
    (site.root / "input").mkdir()
    (site.root / "input/sub").symlink_to(outside.parent, target_is_directory=True)
    data = bundle(("输入素材", [("sub/a", b"changed")]))
    ticket = (await inspect(site, data))["ticket"]
    assert (await restore(site, ticket, ["input"])).status == 400
    assert outside.read_bytes() == b"safe"
    assert (await site.client.post(EXPORT, headers=LOCAL)).status == 400


async def test_preview_ticket_is_scoped_expires_and_rejects_invalid_selections(site, monkeypatch):
    path = write(site.profile / "comfy.settings.json", b"{}")
    data = await export(site)
    old = await inspect(site, data)
    ticket = (await inspect(site, data))["ticket"]
    path.write_bytes(b"changed")
    assert (await restore(site, old["ticket"], ["settings"])).status == 410
    for ids in ([], ["settings", "settings"], ["input"], ["settings", 3], "settings"):
        assert (await restore(site, ticket, ids)).status == 400
    monkeypatch.setattr(db.args, "multi_user", True)
    user = site.routes.users.add_user("other")
    assert (await restore(site, ticket, ["settings"], {**LOCAL, "Comfy-User": user})).status == 410
    site.routes.discard()
    assert (await restore(site, ticket, ["settings"])).status == 410
    assert path.read_bytes() == b"changed"


async def test_routes_require_local_request_or_configured_token(site, monkeypatch):
    for headers in ({}, {**LOCAL, "X-Forwarded-For": "192.0.2.1"}, {**LOCAL, "Origin": "https://other.test"}):
        assert (await site.client.get(PROGRESS, headers=headers)).status == 403
        for url in (EXPORT, INSPECT, RESTORE):
            assert (await site.client.post(url, headers=headers)).status == 403
    monkeypatch.setenv("COMFYUI_BACKUP_TOKEN", "test-token")
    assert (await site.client.get(PROGRESS, headers=LOCAL)).status == 403
    assert (await site.client.get(PROGRESS, headers={"X-Comfy-Backup": "test-token"})).status == 200


async def test_progress_is_live_and_writers_are_excluded(site, monkeypatch):
    write(site.root / "input/a.bin", b"data")
    site.queue.get_tasks_remaining.return_value = 1
    assert (await site.client.post(EXPORT, headers=LOCAL)).status == 409
    site.queue.get_tasks_remaining.return_value = 0
    started = threading.Event()
    finish = threading.Event()
    real_export = backup.export_backup

    def pause(target, groups, stamp, progress):
        progress(47)
        started.set()
        assert finish.wait(5)
        real_export(target, groups, stamp, progress)

    monkeypatch.setattr(backup, "export_backup", pause)
    task = asyncio.create_task(export(site))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        assert await (await site.client.get(PROGRESS, headers=LOCAL)).json() == {"progress": 47}
        assert (await site.client.post(EXPORT, headers=LOCAL)).status == 409
        assert (await site.client.post("/settings", json={})).status == 409
    finally:
        finish.set()
        await task
    assert await (await site.client.get(PROGRESS, headers=LOCAL)).json() == {"progress": 100}
    assert (await site.client.post("/settings", json={})).status == 200


async def test_modified_protected_archive_cannot_replace_node_code(site):
    node = write(site.root / "custom_nodes/pack/__init__.py", b"original")
    with zipfile.ZipFile(io.BytesIO(await export(site))) as archive:
        metadata = archive.infolist()[0]
        edited = zip_bytes([(metadata, zip_bytes([("pack/__init__.py", b"changed")]))])
    ticket = (await inspect(site, edited))["ticket"]
    response = await restore(site, ticket, ["nodes"])
    assert await response.json() == {"error": "untrusted"}
    assert node.read_bytes() == b"original"


async def test_conflicting_roots_do_not_expose_other_users_or_signing_keys(site, monkeypatch):
    write(site.root / "user/__backup/signing.key", b"x" * 32)
    monkeypatch.setattr(folder_paths, "input_directory", str(site.root / "user"))
    assert (await site.client.post(EXPORT, headers=LOCAL)).status == 400


async def test_size_limit_and_corrupt_inner_payload_leave_originals_intact(site, monkeypatch):
    old = write(site.root / "input/a.png", b"current")
    with monkeypatch.context() as limited:
        limited.setattr(backup, "MAX_BYTES", 9)
        data = bundle(("输入素材", [("a.png", b"0123456789")]))
        assert (await site.client.post(INSPECT, data=data, headers=LOCAL)).status == 400
    corrupted = zip_bytes([("a.png", b"original")]).replace(b"original", b"modified")
    ticket = (await inspect(site, zip_bytes([("输入素材-20261221001.zip", corrupted)])))["ticket"]
    assert (await restore(site, ticket, ["input"])).status == 400
    assert old.read_bytes() == b"current"


@pytest.mark.parametrize("stamp", ["20260230001", "20261221000", "2026122101", "202612211000", "../outside"])
async def test_export_rejects_invalid_date_or_sequence(site, stamp):
    write(site.root / "input/original", b"safe")
    response = await site.client.post(EXPORT.replace(STAMP, stamp), headers=LOCAL)
    assert response.status == 400
    assert await response.json() == {"error": "invalid"}


async def test_empty_profile_and_expired_token_cannot_clear_a_category(site):
    response = await site.client.post(EXPORT, headers=LOCAL)
    assert await response.json() == {"error": "empty"}
    assert (await site.client.post(RESTORE, json={}, headers=LOCAL)).status == 410


async def test_profile_workflow_snapshot_uses_the_requested_user(site, monkeypatch):
    monkeypatch.setattr(db.args, "multi_user", True)
    name = site.routes.users.add_user("carol")
    headers = {**LOCAL, "Comfy-User": name}
    home = site.root / "user" / name
    mine = write(home / "workflows/目录/.keep", b"")
    theirs = write(site.profile / "workflows/test.json", b"other user")
    response = await site.client.post(EXPORT, headers=headers)
    data = await response.read()
    inspection = await site.client.post(INSPECT, data=data, headers=headers)
    result = await inspection.json()
    assert result["entries"] == [dict(id="workflows", filename="工作流-20261221001.zip", count=1, size=0)]
    mine.unlink()
    assert (await restore(site, result["ticket"], ["workflows"], headers)).status == 200
    assert mine.read_bytes() == b""
    assert theirs.read_bytes() == b"other user"


async def test_chunked_upload_requires_matching_ticket_and_offset_before_preview(site):
    data = bundle(("工作流", [("大文件.json", b"data")]))
    first = await site.client.post(INSPECT + "?offset=0&more=1", data=data[:20], headers=LOCAL)
    assert first.status == 202
    upload = (await first.json())["upload"]
    assert (await restore(site, upload, ["workflows"])).status == 410
    for offset, token in [(19, upload), (20, "unknown")]:
        response = await site.client.post(
            INSPECT + f"?offset={offset}&more=0", data=data[20:], headers={**LOCAL, "X-Comfy-Upload": token}
        )
        assert response.status == 410
    second = await site.client.post(
        INSPECT + "?offset=20&more=1", data=data[20:50], headers={**LOCAL, "X-Comfy-Upload": upload}
    )
    assert second.status == 202
    last = await site.client.post(
        INSPECT + "?offset=50&more=0", data=data[50:], headers={**LOCAL, "X-Comfy-Upload": (await second.json())["upload"]}
    )
    result = await last.json()
    assert result["entries"] == [dict(id="workflows", filename="工作流-20261221001.zip", count=1, size=4)]
    assert (await restore(site, result["ticket"], ["workflows"])).status == 200
    assert (site.profile / "workflows/大文件.json").read_bytes() == b"data"
