import asyncio
import json
import threading
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio
from aiohttp import web

import folder_paths
from app import workflow_gallery
from app.assets.database.models import Asset, AssetContent
from app.assets.database.queries.records import create_content, create_record
from app.assets.helpers import mtime_ns_to_utc
from app.assets.services.ingest import register_cached_output, register_executed_output
from app.database import db
from app.user_manager import UserManager


pytestmark = pytest.mark.asyncio
WORKFLOW = str(uuid.uuid4())
VERSION = "a" * 64


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())
    return path


def read(path):
    return json.loads(path.read_bytes())


@pytest_asyncio.fixture
async def site(tmp_path, monkeypatch, aiohttp_client):
    for name in ("user", "input", "output", "temp", "previews"):
        monkeypatch.setattr(folder_paths, name + "_directory", str(tmp_path / name))
    monkeypatch.setattr(db.args, "multi_user", False)
    users = UserManager()
    history = {}
    queue = SimpleNamespace(history=history, mutex=threading.RLock(), get_history=history.copy, delete_history_item=history.pop)
    routes = web.RouteTableDef()
    users.add_routes(routes)
    workflow_gallery.add_routes(routes, users, queue)
    app = web.Application()
    app.add_routes(routes)
    client = await aiohttp_client(app)
    return SimpleNamespace(root=tmp_path, client=client, history=history, gallery=tmp_path / "user/default/workflow-works")


def save(site, *outputs, workflow=WORKFLOW, user="default", legacy=False, job_id=None, version=VERSION):
    job_id = job_id or str(uuid.uuid4())
    gallery = site.root / "user" / user / "workflow-works"
    folder = gallery / workflow
    config = {"id": workflow}
    run = {"jobId": job_id, "versionId": version, "createdAt": 123, "workflow": config, "images": [], "prompt": {}}
    archives = []
    urls = []
    media = []
    history = {"prompt": [0, job_id, {}, {"extra_pnginfo": {"workflow": config}}, []], "outputs": {}}
    for index, (kind, relative, content) in enumerate(outputs):
        path = write(site.root / kind / relative, content)
        media.append(path)
        node = "2" if kind == "temp" else "11"
        name = f"{job_id}_123_{version}_{index}" + ("" if legacy else "_" + kind) + path.suffix
        urls.append(f"/userdata/workflow-works/{workflow}/{name}")
        ref = {"filename": path.name, "subfolder": relative.rpartition("/")[0]}
        if path.suffix in workflow_gallery.VIDEO:
            archives.append(write(folder / "videos" / (name + ".json"), ref))
        else:
            archives.append(write(folder / "images" / name, content))
        entry = {"nodeId": node, "filename": name, "originalFilename": path.name}
        if not legacy:
            entry.update(type=kind, subfolder=ref["subfolder"])
        run["images"].append(entry)
        run["prompt"][node] = {"class_type": "ImageCropV2" if kind == "temp" else "SaveImage"}
        history["outputs"].setdefault(node, {"images": []})["images"].append({**ref, "type": kind})
    site.history[job_id] = history
    return SimpleNamespace(
        job=job_id, media=media, archives=archives, urls=urls,
        run=write(folder / "runs" / (job_id + ".json"), run),
        version=write(folder / "versions" / (version + ".json"), {"id": version, "workflow": config}),
        marker=write(gallery / "pending" / f"{job_id}_{workflow}.json", {}),
    )


async def test_delete_batch_with_hidden_preview_and_video(site, file_db):
    batch = save(site, ("temp", "hidden.png", b"crop"), ("output", "a/scene.png", b"image"), ("output", "作品/movie.mp4", b"movie"))
    records = [register_executed_output(str(path), batch.job) for path in batch.media]
    sources = write(site.gallery / "material-sources.json", {"output/a/scene.png": {}, "input/source.png": None})
    workflow = write(site.gallery.parent / "workflows/main.json", {"id": WORKFLOW})
    source = write(site.root / "input/source.png", b"source")
    draft = write(batch.version.parent / ("b" * 64 + ".json"), {"id": "b" * 64})
    original = read(batch.run)
    assert (await site.client.delete(batch.urls[0])).status == 409
    assert (await site.client.delete(batch.urls[1])).status == 204
    assert not batch.media[1].exists() and not batch.archives[1].exists()
    assert read(batch.run) == {**original, "images": original["images"][::2]}
    assert read(sources) == {"input/source.png": None}
    assert batch.version.is_file() and batch.marker.is_file()
    assert all(path.is_file() for path in batch.media[::2] + batch.archives[::2])
    assert [item["filename"] for item in site.history[batch.job]["outputs"]["11"]["images"]] == ["movie.mp4"]
    with db.create_session() as session:
        assert session.get(Asset, records[1].id) is None
        assert session.query(Asset).count() == 2

    assert (await site.client.delete(batch.urls[2])).status == 204
    assert (await site.client.delete(batch.urls[2])).status == 204
    assert not any(p.exists() for p in [*batch.media, *batch.archives, batch.run, batch.marker, batch.version])
    assert not site.history
    assert all(p.is_file() for p in (source, workflow, draft))
    with db.create_session() as session:
        assert session.query(Asset).count() == session.query(AssetContent).count() == 0


async def test_legacy_image_after_restart_and_shared_version(site):
    first = save(site, ("temp", "crop.png", b"crop"), ("output", "first/work.png", b"first"), legacy=True)
    other = save(site, ("output", "second/work.png", b"second"), legacy=True)
    site.history.clear()
    assert (await site.client.delete(first.urls[1])).status == 204
    assert not any(p.exists() for p in [*first.media, *first.archives, first.run, first.marker])
    assert other.version.exists() and other.run.exists()
    assert other.media[0].read_bytes() == other.archives[0].read_bytes() == b"second"
    assert (await site.client.delete(other.urls[0])).status == 204
    assert not other.version.exists()


async def test_cached_output_kept_until_last_workflow_releases_it(site, file_db):
    output = ("output", "shared.png", b"original")
    first = save(site, output)
    other = save(site, output, workflow=str(uuid.uuid4()))
    path = str(first.media[0])
    original = register_executed_output(path, first.job)
    cached = register_cached_output(path, other.job)
    site.history.clear()
    assert (await site.client.delete(first.urls[0])).status == 204
    assert other.media[0].is_file() and other.run.is_file() and other.version.is_file()
    with db.create_session() as session:
        assert session.get(Asset, original.id) is None
        assert session.get(Asset, cached.id).content_id == original.content_id
    assert (await site.client.delete(other.urls[0])).status == 204
    assert not other.media[0].exists()


async def test_other_user_and_same_job_archive_are_preserved(site, monkeypatch):
    output = ("output", "work.png", b"image")
    first = save(site, output)
    other = save(site, output, user="second", job_id=first.job)
    monkeypatch.setattr(db.args, "multi_user", True)
    assert (await site.client.delete(first.urls[0], headers={"Comfy-User": "__system"})).status == 403
    assert first.run.exists() and other.run.exists()
    assert (await site.client.delete(first.urls[0])).status == 204
    assert not first.run.exists() and first.job in site.history
    assert all(p.exists() for p in [other.run, other.marker, other.version, *other.archives, *other.media])


async def test_preserves_version_used_by_temporary_only_run(site):
    first = save(site, ("output", "work.png", b"image"))
    preview = save(site, ("temp", "preview.png", b"preview"))
    assert (await site.client.delete(first.urls[0])).status == 204
    assert all(p.is_file() for p in (preview.run, preview.version, *preview.media, *preview.archives))


async def test_concurrent_deletion_is_idempotent(site):
    batch = save(site, ("output", "one.png", b"1"), ("output", "two.png", b"2"))
    responses = await asyncio.gather(*(site.client.delete(url) for url in [*batch.urls, batch.urls[0]]))
    assert [response.status for response in responses] == [204, 204, 204]
    assert not site.history and not any(path.is_file() for path in site.root.rglob("*"))


@pytest.mark.parametrize("invalid", ["job", "version", "filename", "subfolder", "symlink", "archive", "workflow"])
async def test_refuses_inconsistent_records_and_paths(site, invalid):
    batch = save(site, ("output", "a/work.png", b"image"))
    data = read(batch.run)
    source = write(site.root / "input/work.png", b"image")
    if invalid == "job":
        data["jobId"] = str(uuid.uuid4())
    if invalid == "version":
        data["versionId"] = "b" * 64
    if invalid == "filename":
        data["images"][0]["originalFilename"] = "../../input/work.png"
    if invalid == "subfolder":
        data["images"][0]["subfolder"] = "../input"
    if invalid == "symlink":
        batch.media[0].unlink()
        batch.media[0].symlink_to(source)
    if invalid == "archive":
        batch.archives[0].unlink()
        batch.archives[0].symlink_to(source)
    if invalid == "workflow":
        data["workflow"]["id"] = str(uuid.uuid4())
    write(batch.run, data)
    assert (await site.client.delete(batch.urls[0])).status == 409
    assert all(path.exists() for path in (source, batch.run, batch.marker, batch.version, *batch.archives, *batch.media))
    assert batch.job in site.history


async def test_preserves_replaced_image_and_unrelated_history(site):
    first = save(site, ("output", "work.png", b"old"))
    other = save(site, ("output", "other.png", b"other"))
    first.media[0].write_bytes(b"replacement")
    assert (await site.client.delete(first.urls[0])).status == 204
    assert first.media[0].read_bytes() == b"replacement"
    assert first.job not in site.history and other.job in site.history


async def test_failed_commit_restores_files_and_history(site, file_db, monkeypatch):
    batch = save(site, ("output", "one.png", b"1"), ("output", "two.png", b"2"))
    preview = write(site.root / "previews" / ("1" * 64 + ".jpg"), b"preview")
    record = register_executed_output(str(batch.media[0]), batch.job, {"filename": preview.name, "width": 1, "height": 1})
    assert record.preview_id
    before = batch.run.read_bytes()

    def fail(session):
        raise OSError("Cannot commit")

    monkeypatch.setattr(db.WriteSession.class_, "commit", fail)
    assert (await site.client.delete(batch.urls[0])).status == 500
    assert batch.run.read_bytes() == before and preview.read_bytes() == b"preview"
    assert all(p.is_file() for p in (*batch.archives, *batch.media, batch.version, batch.marker))
    assert len(site.history[batch.job]["outputs"]["11"]["images"]) == 2
    with db.create_session() as session:
        assert session.get(Asset, record.id) is not None


async def test_scanned_legacy_output_without_job_id(site, file_db):
    batch = save(site, ("output", "old/work.png", b"image"), legacy=True)
    site.history.clear()
    path = batch.media[0]
    stat = path.stat()
    with db.create_write_session() as session:
        content = create_content(session, str(path), size_bytes=stat.st_size, mtime_ns=stat.st_mtime_ns)
        create_record(session, content.id, path.name, tags=["output"], created_at=mtime_ns_to_utc(stat.st_mtime_ns, stat.st_ctime_ns))
        session.commit()
    assert (await site.client.delete(batch.urls[0])).status == 204
    assert not path.exists()
    with db.create_session() as session:
        assert session.query(Asset).count() == session.query(AssetContent).count() == 0


async def test_keep_original_used_as_material_in_another_workflow(site):
    batch = save(site, ("output", "shots/source.mp4", b"source"))
    other = save(site, ("output", "final.mp4", b"final"), workflow=str(uuid.uuid4()))
    data = read(other.run)
    data["prompt"]["12"] = {"class_type": "LoadVideo", "inputs": {"video": ["shots/source.mp4 [output]"]}}
    write(other.run, data)
    site.history.clear()
    assert (await site.client.delete(batch.urls[0])).status == 204
    assert not batch.archives[0].exists() and not batch.run.exists()
    assert batch.media[0].read_bytes() == b"source"
    assert other.media[0].exists() and other.run.exists()


async def test_refuse_ambiguous_legacy_filenames(site):
    batch = save(site, ("output", "one/work.png", b"same"), legacy=True)
    copy = write(site.root / "output/two/work.png", b"same")
    site.history.clear()
    assert (await site.client.delete(batch.urls[0])).status == 409
    assert all(p.is_file() for p in (copy, batch.media[0], batch.run, batch.version, batch.archives[0]))


async def test_protect_other_types_of_output_in_job_history(site):
    batch = save(site, ("output", "one.png", b"1"))
    audio = {"filename": "sound.flac", "type": "output"}
    site.history[batch.job]["outputs"]["55"] = {"audio": [audio]}
    assert (await site.client.delete(batch.urls[0])).status == 204
    assert site.history[batch.job]["outputs"] == {"55": {"audio": [audio]}}


async def test_refuses_to_remove_an_output_replaced_during_deletion(site, monkeypatch):
    batch = save(site, ("output", "one.png", b"original"))
    references = workflow_gallery._references

    def overwrite(*args):
        batch.media[0].write_bytes(b"replacement")
        return references(*args)

    monkeypatch.setattr(workflow_gallery, "_references", overwrite)
    assert (await site.client.delete(batch.urls[0])).status == 409
    assert batch.media[0].read_bytes() == b"replacement"
    assert batch.archives[0].read_bytes() == b"original"
    assert batch.run.exists() and batch.version.exists() and batch.job in site.history


async def test_rejects_tampered_video_reference(site):
    batch = save(site, ("output", "shots/work.mp4", b"video"))
    source = write(site.root / "input/work.mp4", b"input")
    ref = read(batch.archives[0])
    write(batch.archives[0], {**ref, "subfolder": "../input"})
    assert (await site.client.delete(batch.urls[0])).status == 409
    assert all(p.is_file() for p in (source, *batch.archives, *batch.media, batch.run, batch.version))


async def test_keeps_other_archives_using_the_same_version_during_save(site):
    batch = save(site, ("output", "finished.png", b"finished"))
    incoming = write(batch.archives[0].parent / f"{uuid.uuid4()}_456_{VERSION}_0_output.png", b"incoming")
    assert (await site.client.delete(batch.urls[0])).status == 204
    assert batch.version.is_file() and incoming.is_file()
    assert not batch.run.exists() and not batch.media[0].exists()


async def delete_selection(site, *urls):
    filenames = [url.rsplit("/", 1)[1] for url in urls]
    return (await site.client.post(f"/userdata/workflow-works/{WORKFLOW}/delete", json={"filenames": filenames})).status


async def test_selection_across_runs_keeps_unselected_outputs_until_select_all(site):
    batch = save(site, ("temp", "crop.png", b"t"), ("output", "one.png", b"1"),
                 ("output", "two.mp4", b"2"), ("output", "keep.png", b"3"))
    second = save(site, ("output", "four.png", b"4"))
    third = save(site, ("output", "five.png", b"5"))
    other = save(site, ("output", "elsewhere.png", b"6"), workflow=str(uuid.uuid4()))
    original = read(batch.run)
    selected = [batch.urls[1], second.urls[0], batch.urls[2], batch.urls[1]]
    assert await delete_selection(site, *selected) == 204
    assert await delete_selection(site, *selected) == 204
    assert read(batch.run) == {**original, "images": original["images"][::3]}
    assert [item["filename"] for item in site.history[batch.job]["outputs"]["11"]["images"]] == ["keep.png"]
    assert second.job not in site.history
    assert not any(p.exists() for p in (*batch.archives[1:3], *batch.media[1:3], *second.archives, *second.media, second.run, second.marker))
    assert all(p.exists() for p in (*batch.archives[::3], *batch.media[::3], batch.marker, batch.version, third.run, *third.media))

    assert await delete_selection(site, batch.urls[3], *third.urls) == 204
    assert not any(p.is_file() for p in (site.gallery / WORKFLOW).rglob("*"))
    assert not any(p.exists() for p in (*batch.media, *third.media, batch.marker, third.marker))
    assert set(site.history) == {other.job}
    assert all(p.is_file() for p in (other.run, other.version, other.marker, *other.media, *other.archives))


async def test_selection_reclaims_cached_file_and_preview_only_after_last_selected_reference(site, file_db):
    first, second, third = [save(site, ("output", "shared.png", b"image")) for _ in range(3)]
    path = str(first.media[0])
    preview = write(site.root / "previews" / ("2" * 64 + ".jpg"), b"preview")
    record = register_executed_output(path, first.job, {"filename": preview.name, "width": 1, "height": 1})
    assert record.preview_id
    for run in (second, third):
        assert register_cached_output(path, run.job).preview_id == record.preview_id
    assert await delete_selection(site, *first.urls) == 204
    assert preview.is_file() and first.media[0].is_file()
    with db.create_session() as session:
        assert session.get(Asset, record.id) is None
        assert session.get(Asset, record.preview_id) is not None
    assert await delete_selection(site, *second.urls, *third.urls) == 204
    assert not preview.exists() and not first.media[0].exists()
    with db.create_session() as session:
        assert session.query(Asset).count() == session.query(AssetContent).count() == 0


@pytest.mark.parametrize("invalid", ["hidden", "corrupt", "incomplete", "commit"])
async def test_failed_selection_leaves_every_run_unchanged(site, file_db, monkeypatch, invalid):
    first = save(site, ("output", "one.png", b"1"), ("output", "keep.png", b"2"))
    second = save(site, ("temp", "hidden.png", b"crop"), ("output", "two.png", b"3"))
    record = register_executed_output(str(first.media[0]), first.job)
    if invalid == "corrupt":
        write(second.run, {**read(second.run), "versionId": "b" * 64})
    if invalid == "incomplete":
        write(second.run, {**read(second.run), "images": []})
    if invalid == "commit":
        def fail(session):
            raise OSError("Cannot commit")
        monkeypatch.setattr(db.WriteSession.class_, "commit", fail)

    before = {p: p.read_bytes() for p in site.gallery.rglob("*") if p.is_file()}
    history = json.dumps(site.history)
    status = await delete_selection(site, first.urls[0], second.urls[0 if invalid == "hidden" else 1])
    assert status == (500 if invalid == "commit" else 409)
    assert before == {p: p.read_bytes() for p in site.gallery.rglob("*") if p.is_file()}
    assert all(p.is_file() for p in (*first.media, *second.media))
    assert json.dumps(site.history) == history
    with db.create_session() as session:
        assert session.get(Asset, record.id) is not None


@pytest.mark.parametrize("invalid", ["empty", "string", "null", "path"])
async def test_selection_requires_a_list_of_valid_archive_names(site, invalid):
    batch = save(site, ("output", "one.png", b"1"))
    name = batch.archives[0].name
    filenames = {"empty": [], "string": name, "null": [name, None], "path": [name, "../other.png"]}[invalid]
    response = await site.client.post(f"/userdata/workflow-works/{WORKFLOW}/delete", json={"filenames": filenames})
    assert response.status == 400
    assert batch.job in site.history and batch.run.is_file() and batch.archives[0].is_file() and batch.media[0].is_file()


async def test_selection_matches_each_job_to_its_own_selected_paths(site, file_db):
    outputs = [("output", "a.png", b"a"), ("output", "b.png", b"b")]
    first, second = save(site, *outputs), save(site, *outputs)
    originals = [register_executed_output(str(path), first.job) for path in first.media]
    cached = [register_cached_output(str(path), second.job) for path in second.media]
    assert await delete_selection(site, first.urls[0], second.urls[1]) == 204
    with db.create_session() as session:
        assert {asset.id for asset in session.query(Asset)} == {originals[1].id, cached[0].id}
    assert all(path.is_file() for path in first.media)
    assert await delete_selection(site, first.urls[1], second.urls[0]) == 204
    assert not any(path.exists() for path in first.media)


async def test_selection_includes_both_old_and_current_output_at_reused_path(site):
    old = save(site, ("output", "work.png", b"old"))
    current = save(site, ("output", "work.png", b"current"))
    assert await delete_selection(site, current.urls[0], old.urls[0]) == 204
    assert not current.media[0].exists() and not site.history
