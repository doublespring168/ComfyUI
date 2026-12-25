import asyncio
import io
import json
import threading
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio
from aiohttp import web
from PIL import Image

import folder_paths
from app import workflow_gallery
from app.assets.database.models import Asset, AssetContent, AssetTag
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


def save(site, *outputs, workflow=WORKFLOW, user="default", legacy=False, job_id=None, version=VERSION, created=123):
    job_id = job_id or str(uuid.uuid4())
    gallery = site.root / "user" / user / "workflow-works"
    folder = gallery / workflow
    config = {"id": workflow}
    run = {"jobId": job_id, "versionId": version, "createdAt": created, "workflow": config, "images": [], "prompt": {}}
    archives = []
    urls = []
    media = []
    history = {"prompt": [0, job_id, {}, {"extra_pnginfo": {"workflow": config}}, []], "outputs": {}}
    for index, (kind, relative, content) in enumerate(outputs):
        path = write(site.root / kind / relative, content)
        media.append(path)
        node = "2" if kind == "temp" else "11"
        name = f"{job_id}_{created}_{version}_{index}" + ("" if legacy else "_" + kind) + path.suffix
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


@pytest.fixture
def media(file_db, monkeypatch, site):
    monkeypatch.setattr(db.args, "disable_assets", False)

    async def delete(*ids):
        return (await site.client.post("/assets/delete-selected", json={"asset_ids": ids})).status

    return delete


async def test_selected_assets_remove_only_the_matching_outputs_and_keep_workflow_versions(site, media):
    first = save(site, ("output", "a/shared.png", b"selected"), ("output", "b/shared.png", b"retained"))
    second = save(site, ("temp", "preview.png", b"thumbnail"), ("output", "scene.mp4", b"film"), workflow=str(uuid.uuid4()))
    config = write(site.gallery.parent / "workflows/main.json", {"id": WORKFLOW})
    sources = write(site.gallery / "material-sources.json", {"output/a/shared.png": {}, "output/b/shared.png": None})
    a, b = [register_executed_output(str(path), first.job) for path in first.media]
    movie = register_executed_output(str(second.media[1]), second.job)
    assert await media(a.id, movie.id, a.id) == 204
    assert not any(p.exists() for p in [first.media[0], first.archives[0], second.media[1], *second.archives, second.run, second.marker])
    assert all(p.exists() for p in [config, first.media[1], first.archives[1], first.version, second.version])
    assert read(first.run)["images"][0]["subfolder"] == "b" and len(read(first.run)["images"]) == 1
    assert read(sources) == {"output/b/shared.png": None}
    assert second.job not in site.history
    assert site.history[first.job]["outputs"]["11"]["images"] == [{"type": "output", "filename": "shared.png", "subfolder": "b"}]
    with db.create_session() as session:
        assert {r.id for r in session.query(Asset)} == {b.id}
        assert {r.asset_id for r in session.query(AssetTag)} == {b.id}
        assert {c.path for c in session.query(AssetContent)} == {str(first.media[1])}


async def test_selected_assets_preserve_shared_files_and_previews_until_last_reference(site, media):
    runs = [save(site, ("output", "scene.png", b"render")) for _ in range(2)]
    path = runs[0].media[0]
    preview = write(site.root / "previews" / ("2" * 64 + ".jpg"), b"preview")
    first = register_executed_output(str(path), runs[0].job, {"filename": preview.name, "width": 1, "height": 1})
    second = register_cached_output(str(path), runs[1].job)
    assert await media(first.id) == 204
    assert path.exists() and preview.exists() and not runs[0].run.exists() and runs[1].run.exists()
    assert await media(second.id) == 204
    assert not path.exists() and not preview.exists() and not runs[1].run.exists()
    assert not site.history
    with db.create_session() as session:
        assert session.query(Asset).count() == session.query(AssetContent).count() == 0


async def test_selected_assets_include_scanned_files_from_multiple_pages(site, media):
    items = [write(site.root / "output" / f"page-{i}.png", b"frame") for i in range(1471)]
    items.append(write(site.root / "input/source.png", b"source"))
    with db.create_write_session() as session:
        ids = []
        for path in items:
            stat = path.stat()
            content = create_content(session, str(path), size_bytes=stat.st_size, mtime_ns=stat.st_mtime_ns)
            ids.append(create_record(session, content.id, path.name, tags=[path.parent.name]).id)
        session.commit()
    assert await media(*ids) == 204
    assert all(not path.exists() for path in items)
    with db.create_session() as session:
        assert session.query(Asset).count() == session.query(AssetContent).count() == 0


async def test_selected_asset_purges_its_scanned_copy_but_retains_same_name_elsewhere(site, media):
    batch = save(site, ("output", "album/scene.png", b"selected"), ("output", "movie/scene.png", b"keep"))
    site.history.clear()
    path = batch.media[0]
    with db.create_write_session() as session:
        content = create_content(session, str(path), size_bytes=path.stat().st_size, mtime_ns=path.stat().st_mtime_ns)
        selected = create_record(session, content.id, path.name, tags=["output"]).id
        session.commit()
    assert await media(selected) == 204
    assert not path.exists() and not batch.archives[0].exists()
    assert batch.media[1].read_bytes() == batch.archives[1].read_bytes() == b"keep"
    assert [image["subfolder"] for image in read(batch.run)["images"]] == ["movie"]


async def test_selected_deletion_keeps_another_record_for_the_same_job(site, media):
    run = save(site, ("output", "a.png", b"a"))
    first = register_executed_output(str(run.media[0]), run.job)
    with db.create_write_session() as session:
        second = create_record(session, first.content_id, "renamed.png", job_id=run.job, tags=["output"]).id
        session.commit()
    assert await media(first.id) == 204
    assert run.job in site.history and run.run.exists() and run.archives[0].exists() and run.media[0].exists()
    assert await media(second) == 204
    assert run.job not in site.history and not run.run.exists()
    assert not run.archives[0].exists() and not run.media[0].exists()


async def test_selected_deletion_preserves_a_separately_indexed_preview(site, media):
    run = save(site, ("temp", "preview.png", b"preview"), ("output", "saved.png", b"image"))
    preview, saved = [register_executed_output(str(path), run.job) for path in run.media]
    assert await media(saved.id) == 204
    assert run.media[0].is_file() and run.archives[0].is_file()
    assert [entry["type"] for entry in read(run.run)["images"]] == ["temp"]
    assert set(site.history[run.job]["outputs"]) == {"2"}
    assert await media(preview.id) == 204
    assert not run.run.exists() and not run.media[0].exists() and run.job not in site.history


async def test_selected_deletion_only_accepts_json_asset_ids(site, media):
    item = save(site, ("output", "a.png", b"a"))
    asset = register_executed_output(str(item.media[0]), item.job)
    endpoint = "/assets/delete-selected"
    assert (await site.client.post(endpoint, data=json.dumps({"asset_ids": [asset.id]}))).status == 400
    assert (await site.client.post(endpoint, json={"asset_ids": [asset.id], "path": "other.png"})).status == 400
    assert await media() == 400
    assert item.run.exists() and item.media[0].exists() and item.archives[0].exists()


@pytest.mark.parametrize("cause,status", [
    ("unknown", 409), ("replaced", 409), ("symlink", 409), ("shared", 409),
    ("bad_path", 400), ("model", 403), ("multi_user", 403), ("disabled", 503), ("commit", 500)
])
async def test_selected_assets_reject_unsafe_batches_without_partial_deletion(site, media, monkeypatch, cause, status):
    run = save(site, ("output", "work.png", b"selected"))
    first = register_executed_output(str(run.media[0]), run.job)
    other = write(site.root / "output/b.png", b"also selected")
    second = register_executed_output(str(other), str(uuid.uuid4()))
    target = second.id
    if cause == "unknown":
        target = str(uuid.uuid4())
    if cause == "replaced":
        other.write_bytes(b"replacement")
    if cause == "symlink":
        other.unlink()
        other.symlink_to(run.media[0])
    if cause == "shared":
        unselected = save(site, ("output", "third.png", b"frame"))
        data = read(unselected.run)
        data["prompt"]["22"] = {"inputs": {"image": "b.png [output]"}}
        write(unselected.run, data)
    if cause == "bad_path":
        target = "../output/b.png"
    if cause == "model":
        with db.create_write_session() as session:
            target = create_record(session, second.content_id, "model", tags=["models"]).id
            session.commit()
    if cause == "multi_user":
        monkeypatch.setattr(db.args, "multi_user", True)
    if cause == "disabled":
        monkeypatch.setattr(db.args, "disable_assets", True)
    if cause == "commit":
        def fail(session):
            raise OSError("test rollback")
        monkeypatch.setattr(db.WriteSession.class_, "commit", fail)
    before = {p: p.read_bytes() for p in [run.run, run.marker, *run.archives, *run.media, other]}
    assert await media(first.id, target) == status
    assert before == {p: p.read_bytes() for p in before}
    assert run.job in site.history
    with db.create_session() as session:
        assert session.get(Asset, first.id) and session.get(Asset, second.id)


SQUARE = "/workflow-square"
STARS = f"{SQUARE}/{WORKFLOW}"
SYNC = f"{SQUARE}/sync"


@pytest.fixture
def png():
    stream = io.BytesIO()
    Image.new("RGB", (480, 960), "teal").save(stream, format="PNG")
    return stream.getvalue()


FORK = f"/workflow-works/{WORKFLOW}/fork"


async def test_fork_preserves_preview_graph_under_moved_workflow_and_skips_reserved_names(site):
    source = write(site.gallery.parent / "workflows/海报/测试.1.json", {"id": WORKFLOW.upper(), "nodes": []})
    old = write(site.gallery.parent / "workflows/old.json", {"id": str(uuid.uuid4())})
    existing = write(source.with_name("测试.1-V-AAAAAAAA.json"), b"existing")
    graph = {"id": WORKFLOW, "nodes": [{"type": "LoadImage", "widgets_values": ["origin.png"]}], "revision": 12}
    body = dict(workflow=graph, workflowPath=old.name, versionId=VERSION, reservedPaths=["workflows/海报/测试.1-V-AAAAAAAA (2).json"])
    responses = await asyncio.gather(site.client.post(FORK, json=body), site.client.post(FORK, json=body))
    assert [r.status for r in responses] == [201, 201]
    created = sorted([(await r.json())["path"] for r in responses])
    assert created == ["workflows/海报/测试.1-V-AAAAAAAA (3).json", "workflows/海报/测试.1-V-AAAAAAAA (4).json"]
    copies = [read(site.gallery.parent / name) for name in created]
    assert len({WORKFLOW, *(str(uuid.UUID(copy["id"])) for copy in copies)}) == 3
    for copy in copies:
        assert copy == {**graph, "id": copy["id"], "revision": 0}
    assert read(source) == {"id": WORKFLOW.upper(), "nodes": []}
    assert existing.read_bytes() == b"existing"


async def test_fork_copies_archived_image_once_and_preserves_changed_input(site, png):
    work = save(site, ("output", "result.png", png))
    work.media[0].unlink()
    name = work.archives[0].name
    ref = f"workflow-references/{WORKFLOW}/{name}"
    target = site.root / "input" / ref
    source = write(site.gallery.parent / "workflows/Photos/test.json", {"id": WORKFLOW})
    write(site.gallery.parent / "workflows/Another.json", {"id": WORKFLOW})
    graph = {"nodes": [{"type": "LoadImage", "widgets_values": [ref]}]}
    body = dict(workflow=graph, versionId=VERSION, workflowPath="Photos/test.json", referenceFilename=name)
    first = await site.client.post(FORK, json=body)
    assert first.status == 201
    assert await first.json() == {"path": "workflows/Photos/test-V-AAAAAAAA.json"}
    assert read(source.with_name("test-V-AAAAAAAA.json"))["nodes"] == graph["nodes"]
    assert target.read_bytes() == png
    assert (await site.client.post(FORK, json=body)).status == 201
    target.write_bytes(b"changed")
    assert (await site.client.post(FORK, json=body)).status == 422
    assert target.read_bytes() == b"changed"
    assert len(list(source.parent.glob("*.json"))) == 3


@pytest.mark.parametrize("problem", ["wrong_version", "video", "symlink", "bad_image", "traversal"])
async def test_fork_rejects_unsafe_references_without_writing_workflow(site, png, problem):
    work = save(site, ("output", "result.png", png))
    archive = work.archives[0]
    name = archive.name
    source = write(site.gallery.parent / "workflows/example.json", {"id": WORKFLOW})
    if problem == "wrong_version":
        name = name.replace(VERSION, "b" * 64)
    elif problem == "video":
        name = archive.with_suffix(".mp4").name
    elif problem == "symlink":
        archive.unlink()
        archive.symlink_to(work.media[0])
    elif problem == "bad_image":
        archive.write_bytes(b"broken")
    elif problem == "traversal":
        name = "../images/" + name
    body = dict(workflow={"nodes": []}, versionId=VERSION, referenceFilename=name)
    assert (await site.client.post(FORK, json=body)).status == 422
    assert list(source.parent.iterdir()) == [source]
    assert not any((site.root / "input").rglob("*.png"))


async def test_fork_never_writes_to_another_profile_or_missing_workflow(site, monkeypatch):
    source = write(site.gallery.parent / "workflows/example.json", {"id": WORKFLOW})
    body = dict(workflow={"nodes": []}, versionId=VERSION, workflowPath=source.name)
    monkeypatch.setattr(db.args, "multi_user", True)
    user = await (await site.client.post("/users", json={"username": "another"})).json()
    headers = {"Comfy-User": user}
    assert (await site.client.post(FORK, json=body, headers=headers)).status == 409
    body["workflowPath"] = "../../default/workflows/example.json"
    assert (await site.client.post(FORK, json=body, headers=headers)).status == 400
    assert list(source.parent.iterdir()) == [source]


async def test_square_pages_cap_results_and_open_only_the_requested_images(site, png, monkeypatch):
    works = [save(site, ("output", f"{index}.png", png), workflow=str(uuid.uuid4()), created=index)
             for index in range(103)]
    assert (await (await site.client.post(SYNC)).json())["added"] == 103
    works[3].archives[0].unlink()
    opened = []
    open_image = Image.open

    def track(path):
        opened.append(path)
        return open_image(path)

    monkeypatch.setattr(Image, "open", track)
    first = await (await site.client.get(SQUARE, params={"limit": "999"})).json()
    assert first["total"] == first["allTotal"] == 102 and first["hasMore"]
    assert first["folders"] == []
    assert len(first["items"]) == len(opened) == 100
    second = await (await site.client.get(SQUARE, params={"offset": "100"})).json()
    assert not second["hasMore"] and second["total"] == len(opened) == 102
    assert [item["jobId"] for item in first["items"] + second["items"]] == [
        work.job for work in reversed(works) if work is not works[3]
    ]


async def test_square_search_and_directory_totals_cover_all_pages_and_track_moves(site, png):
    for index, path in enumerate(["Art/Winter", "Art/旅行/Sunrise.v2", "Artist/Sunrise", "Sunrise/Forest"]):
        workflow_id = str(uuid.uuid4())
        write(site.gallery.parent / ("workflows/" + path + ".json"), {"id": workflow_id})
        save(site, ("output", f"{index}.png", png), workflow=workflow_id, created=index)
    first = await (await site.client.get(SQUARE, params={"limit": "1"})).json()
    assert first["items"][0]["workflowPath"] == "Sunrise/Forest.json"
    filters = {"q": " SunRISe ", "folder": "Art", "limit": "1", "offset": "0"}
    filtered = await (await site.client.get(SQUARE, params=filters)).json()
    assert filtered["total"] == 1 and filtered["allTotal"] == 4 and not filtered["hasMore"]
    assert [item["workflowPath"] for item in filtered["items"]] == ["Art/旅行/Sunrise.v2.json"]
    assert {f["path"]: f["count"] for f in filtered["folders"]} == {"Art": 1, "Art/旅行": 1, "Artist": 1, "Sunrise": 1}
    moved = site.gallery.parent / "workflows/Art/旅行/Sunrise.v2.json"
    moved.rename(moved.parent.parent / "Dawn.json")
    refreshed = await (await site.client.get(SQUARE, params=filters)).json()
    assert refreshed["items"] == [] and refreshed["total"] == 0 and not refreshed["hasMore"]
    assert {f["path"]: f["count"] for f in refreshed["folders"]} == {"Art": 2, "Artist": 1, "Sunrise": 1}


async def test_square_pages_follow_unstarring_and_fill_holes_from_invalid_archives(site, png):
    works = [save(site, ("output", f"{index}.png", png), workflow=str(uuid.uuid4()), created=index)
             for index in range(5)]
    assert (await (await site.client.post(SYNC)).json())["added"] == 5
    works[4].archives[0].write_bytes(b"corrupt")
    first = await (await site.client.get(SQUARE, params={"limit": "2"})).json()
    assert [item["jobId"] for item in first["items"]] == [works[3].job, works[2].job]
    assert first["total"] == 4 and first["hasMore"]
    item = first["items"][0]
    assert (await site.client.delete(f"{SQUARE}/{item['workflowId']}/{item['filename']}")).status == 204
    second = await (await site.client.get(SQUARE, params={"limit": "2", "offset": "1"})).json()
    assert [item["jobId"] for item in second["items"]] == [works[1].job, works[0].job]
    assert second["total"] == 3 and not second["hasMore"]


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": -1}, {"offset": -1}, {"offset": "hello"}])
async def test_square_rejects_invalid_pagination(site, params):
    assert (await site.client.get(SQUARE, params=params)).status == 400


async def test_square_defaults_to_latest_valid_artwork_per_workflow_and_tracks_moves(site, png):
    path = write(site.gallery.parent / "workflows/分类/示例.json", {"id": WORKFLOW.upper()})
    save(site, ("output", "old.png", png), created=45)
    latest = save(site, ("temp", "preview.png", png), ("output", "latest.png", png), legacy=True, created=101)
    save(site, ("output", "invalid.png", b"invalid"), created=102)
    save(site, ("temp", "hidden.png", png), created=103)
    other = str(uuid.uuid4())
    video = save(site, ("output", "video.mp4", b"video"), workflow=other, created=88)
    response = await site.client.get(SQUARE)
    assert await response.json() == {"items": [
        dict(workflowId=WORKFLOW, workflowPath="分类/示例.json", filename=latest.archives[1].name, jobId=latest.job,
             versionId=VERSION, createdAt=101, width=480, height=960),
        dict(workflowId=other, workflowPath="", filename=video.archives[0].stem, jobId=video.job,
             versionId=VERSION, createdAt=88),
    ]}
    path.rename(path.parent.parent / "新名称.json")
    save(site, ("output", "future.png", png), created=104)
    items = (await (await site.client.get(SQUARE)).json())["items"]
    assert [item["workflowPath"] for item in items] == ["新名称.json", ""]
    assert items[0]["filename"] == latest.archives[1].name


async def test_square_seeds_before_first_mutation_and_does_not_restore_removed_stars(site, png):
    work = save(site, ("output", "first.png", png), ("output", "second.png", png))
    first, second = (path.name for path in work.archives)
    save(site, ("output", "older.png", png), created=111)
    assert (await site.client.delete(f"{STARS}/{first}")).status == 204
    assert (await site.client.delete(f"{STARS}/{first}")).status == 204
    assert await (await site.client.get(STARS)).json() == {"filenames": []}
    requests = await asyncio.gather(*(site.client.put(f"{STARS}/{second}") for _ in range(3)))
    assert [response.status for response in requests] == [204, 204, 204]
    assert await (await site.client.get(STARS)).json() == {"filenames": [second]}
    assert all(p.is_file() for p in work.archives + work.media)


async def test_square_empty_profile_initializes_only_once(site, png):
    assert await (await site.client.get(SQUARE)).json() == {"items": []}
    work = save(site, ("output", "first.png", png))
    assert await (await site.client.get(STARS)).json() == {"filenames": []}
    name = work.archives[0].name
    assert (await site.client.put(f"{STARS}/{name}")).status == 204
    assert await (await site.client.get(STARS)).json() == {"filenames": [name]}


async def test_square_sync_counts_first_use_once_across_concurrent_requests(site, png):
    save(site, ("output", "older.png", png), created=10)
    latest = save(site, ("output", "latest.png", png), created=20)
    save(site, ("output", "broken.png", b"broken"), created=30)
    save(site, ("temp", "hidden.png", png), workflow=str(uuid.uuid4()))
    video = save(site, ("output", "video.mp4", b"video"), workflow=str(uuid.uuid4()), created=15)

    responses = await asyncio.gather(site.client.post(SYNC), site.client.post(SYNC))
    assert [response.status for response in responses] == [200, 200]
    assert sorted([(await response.json())["added"] for response in responses]) == [0, 2]
    items = (await (await site.client.get(SQUARE)).json())["items"]
    assert [item["filename"] for item in items] == [latest.archives[0].name, video.archives[0].stem]


async def test_square_sync_only_fills_workflows_without_visible_stars(site, png):
    favorite = save(site, ("output", "favorite.png", png), created=10)
    missing_id = str(uuid.uuid4())
    missing = save(site, ("output", "missing.png", png), workflow=missing_id)
    unstarred_id = str(uuid.uuid4())
    unstarred = save(site, ("output", "unstarred.png", png), workflow=unstarred_id)
    assert (await site.client.delete(f"{SQUARE}/{unstarred_id}/{unstarred.archives[0].name}")).status == 204
    missing.archives[0].unlink()
    save(site, ("output", "newer.png", png), created=40)
    replacement = save(site, ("output", "replacement.png", png), workflow=missing_id, created=20)
    latest = save(site, ("output", "latest.png", png), workflow=unstarred_id, created=130)

    assert await (await site.client.post(SYNC)).json() == {"added": 2}
    items = (await (await site.client.get(SQUARE)).json())["items"]
    assert [item["filename"] for item in items] == [latest.archives[0].name, replacement.archives[0].name, favorite.archives[0].name]


async def test_square_sync_only_changes_the_request_user(site, png, monkeypatch):
    monkeypatch.setattr(db.args, "multi_user", True)
    user = await (await site.client.post("/users", json={"username": "another"})).json()
    assert await (await site.client.get(SQUARE)).json() == {"items": []}
    save(site, ("output", "default.png", png))
    work = save(site, ("output", "other.png", png), user=user)
    headers = {"Comfy-User": user}

    assert (await site.client.post(SYNC, headers={"Comfy-User": "unknown"})).status == 403
    assert await (await site.client.post(SYNC, headers=headers)).json() == {"added": 1}
    assert await (await site.client.get(STARS, headers=headers)).json() == {"filenames": [work.archives[0].name]}
    assert await (await site.client.get(STARS)).json() == {"filenames": []}


@pytest.mark.parametrize("bad", ["sibling", "nested_run", "nested_workflow", "timestamp", "not_object", "missing", "preview", "node"])
async def test_square_keeps_valid_output_when_a_record_is_malformed_or_hidden(site, png, bad):
    work = save(site, ("output", "valid.png", png), created=11)
    extra = save(site, ("output", "extra.png", png), created=22, legacy=True)
    record = read(extra.run)
    nested = b"[" * 20000 + b"]" * 20000
    if bad == "sibling":
        write(work.run, {**read(work.run), "images": [None, *read(work.run)["images"]]})
        extra.run.unlink()
    if bad == "nested_run":
        write(extra.run, nested)
    if bad == "nested_workflow":
        write(site.gallery.parent / "workflows/corrupt.json", nested)
        extra.run.unlink()
    if bad == "timestamp":
        write(extra.run, {**record, "createdAt": "22"})
    if bad == "node":
        record["images"][0]["nodeId"] = 11
        write(extra.run, record)
    if bad == "not_object":
        write(extra.run, [])
    if bad == "missing":
        extra.run.unlink()
    if bad == "preview":
        record["images"][0]["type"] = "output"
        record["prompt"]["11"]["class_type"] = "PreviewImage"
        write(extra.run, record)
    response = await site.client.get(SQUARE)
    assert response.status == 200
    assert [item["filename"] for item in (await response.json())["items"]] == [work.archives[0].name]


async def test_square_first_put_adds_to_all_workflow_defaults_in_natural_order(site, png):
    older = save(site, ("output", "older.png", png), created=100)
    work = save(site, *(("output", f"{index}.png", png) for index in range(11)))
    other = str(uuid.uuid4())
    more = save(site, ("output", "other.png", png), workflow=other, created=80)
    assert (await site.client.put(f"{STARS}/{older.archives[0].name}")).status == 204
    for index in (10, 2):
        assert (await site.client.put(f"{STARS}/{work.archives[index].name}")).status == 204
    items = (await (await site.client.get(SQUARE)).json())["items"]
    assert [item["filename"] for item in items] == [
        work.archives[0].name, work.archives[2].name, work.archives[10].name, older.archives[0].name, more.archives[0].name
    ]


async def test_square_and_thumbnails_are_scoped_to_the_request_user(site, png, monkeypatch):
    work = save(site, ("output", "example.png", png))
    name = work.archives[0].name
    url = f"{STARS}/{name}"
    monkeypatch.setattr(db.args, "multi_user", True)
    user = await (await site.client.post("/users", json={"username": "another"})).json()
    headers = {"Comfy-User": user}
    assert (await site.client.get(SQUARE, headers={"Comfy-User": "__system"})).status == 403
    assert (await site.client.get(SQUARE, headers={"Comfy-User": "unknown"})).status == 403
    assert await (await site.client.get(STARS)).json() == {"filenames": [name]}
    assert (await site.client.put(url, headers=headers)).status == 404
    assert (await site.client.get(url + "/thumbnail", headers=headers)).status == 404
    save(site, ("output", "example.png", png), user=user, job_id=work.job)
    assert await (await site.client.get(STARS, headers=headers)).json() == {"filenames": []}
    assert (await site.client.put(url, headers=headers)).status == 204
    assert (await site.client.delete(url)).status == 204
    assert await (await site.client.get(STARS, headers=headers)).json() == {"filenames": [name]}
    assert await (await site.client.get(STARS)).json() == {"filenames": []}
    preview = await site.client.get(url + "/thumbnail", headers=headers)
    assert preview.content_type == "image/webp"
    with Image.open(io.BytesIO(await preview.read())) as image:
        assert image.size == (256, 512)


@pytest.mark.parametrize("invalid", ["temp", "legacy_preview", "symlink", "missing_version", "bad_run", "wrong_workflow", "video_path"])
async def test_square_skips_missing_unsafe_and_temporary_artwork(site, png, invalid):
    if invalid == "video_path":
        work = save(site, ("output", "scene.mp4", b"video"))
        write(work.archives[0], {"filename": "scene.mp4", "subfolder": "../input"})
    else:
        kind = "temp" if invalid in ("temp", "legacy_preview") else "output"
        work = save(site, (kind, "example.png", png), legacy=invalid == "legacy_preview")
    if invalid == "missing_version":
        work.version.unlink()
    if invalid == "symlink":
        work.archives[0].unlink()
        work.archives[0].symlink_to(work.media[0])
    if invalid == "wrong_workflow":
        write(work.run, {**read(work.run), "workflow": {"id": str(uuid.uuid4())}})
    if invalid == "bad_run":
        work.run.write_bytes(b"{")
    name = read(work.run)["images"][0]["filename"] if invalid != "bad_run" else work.archives[0].name
    assert await (await site.client.get(SQUARE)).json() == {"items": []}
    assert (await site.client.put(f"{STARS}/{name}")).status == 404
    assert (await site.client.get(f"{STARS}/{name}/thumbnail")).status == 404


async def test_square_deletion_with_assets_off_removes_the_link_instead_of_only_hiding_it(site, png):
    work = save(site, ("output", "photo.png", png))
    assert await (await site.client.get(STARS)).json() == {"filenames": [work.archives[0].name]}
    assert (await site.client.delete(work.urls[0])).status == 204
    save(site, ("output", "photo.png", png), job_id=work.job)
    assert await (await site.client.get(STARS)).json() == {"filenames": []}


@pytest.mark.parametrize("source", ["gallery", "media"])
async def test_square_cleanup_commits_with_asset_deletion_and_rolls_back_on_error(site, media, png, source, monkeypatch):
    work = save(site, ("output", "photo.png", png))
    asset = register_executed_output(str(work.media[0]), work.job)
    assert await (await site.client.get(STARS)).json() == {"filenames": [work.archives[0].name]}

    async def delete():
        if source == "gallery":
            return (await site.client.delete(work.urls[0])).status
        return await media(asset.id)

    def fail(session):
        raise OSError("test rollback")

    with monkeypatch.context() as patch:
        patch.setattr(db.WriteSession.class_, "commit", fail)
        assert await delete() == 500
    assert await (await site.client.get(STARS)).json() == {"filenames": [work.archives[0].name]}
    assert await delete() == 204
    save(site, ("output", "photo.png", png), job_id=work.job)
    assert await (await site.client.get(STARS)).json() == {"filenames": []}
