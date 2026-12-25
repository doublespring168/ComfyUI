import asyncio
import filecmp
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import uuid
from collections import Counter, defaultdict
from contextlib import ExitStack
from functools import lru_cache
from pathlib import Path

from aiohttp import web
from PIL import Image, ImageOps

import folder_paths
from app import workflow_square
from app.database import db

if db.dependencies_available():
    from app.assets.services.asset_management import delete_job_outputs, delete_selected_media, list_job_export_files
    from app.assets.services.file_utils import verify_file_unchanged


VIDEO = {".mp4", ".m4v", ".webm", ".mov", ".avi", ".mkv"}
UUID = re.compile(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}")
ARTWORK = re.compile(
    rf"({UUID.pattern})_"
    r"([0-9]{1,15})_([a-f0-9]{64})_[0-9]+(?:_(output|temp))?"
    r"\.(?:png|webp|jpe?g|gif|avif|bmp|tiff?|mp4|m4v|webm|mov|avi|mkv)"
)


def _checked(root, path):
    relative = path.relative_to(root)
    if ".." in relative.parts or path.is_symlink() or path.resolve() != root.resolve() / relative:
        raise ValueError("Invalid file path")
    if path.exists() and not path.is_file():
        raise ValueError("Expected a file")
    return path


def _read(path):
    try:
        data = json.loads(path.read_bytes())
    except RecursionError as error:
        raise ValueError("Gallery record nested too deeply") from error
    if not isinstance(data, dict):
        raise ValueError("Invalid gallery record")
    return data


def _kind(run, entry):
    match = ARTWORK.fullmatch(entry["filename"])
    if not match or match.groups()[:3] != (run["jobId"], str(run["createdAt"]), run["versionId"]):
        raise ValueError("Artwork does not match its run")
    kind = match[4] or entry.get("type")
    if kind:
        if kind not in ("output", "temp") or entry.get("type", kind) != kind:
            raise ValueError("Invalid output type")
        return kind

    return _legacy_kind(run, entry)


def _legacy_kind(run, entry):
    node = run.get("prompt", {}).get(entry["nodeId"], {}).get("class_type")
    if node in ("PreviewImage", "ImageCropV2") or (node != "SaveImage" and entry["originalFilename"].lower().startswith("comfyui_temp_")):
        return "temp"
    return "output"


def _archive(directory, filename):
    if Path(filename).suffix in VIDEO:
        return directory / "videos" / (filename + ".json")
    return directory / "images" / filename


def _history_files(job):
    for node_id, output in job.get("outputs", {}).items():
        if not isinstance(output, dict):
            continue
        for items in output.values():
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, dict) and item.get("filename"):
                    yield node_id, item


def _media_path(kind, name, subfolder):
    if not isinstance(subfolder, str) or "\x00" in subfolder or ":" in subfolder:
        raise ValueError("Invalid subfolder")
    folder = Path(subfolder.replace("\\", "/"))
    if folder.is_absolute() or ".." in folder.parts:
        raise ValueError("Invalid subfolder")
    return Path(folder_paths.get_directory_by_type(kind)).absolute() / folder / name


def _original_name(entry):
    name = entry["originalFilename"]
    if not isinstance(name, str) or any(c in name for c in "/\\:\x00") or Path(name).suffix.lower() != Path(entry["filename"]).suffix:
        raise ValueError("Invalid original filename")
    return name


def _original(entry, archive, kind, history, assets, legacy):
    name = _original_name(entry)
    base = Path(folder_paths.get_directory_by_type(kind)).absolute()
    subfolder = entry.get("subfolder")
    if archive.suffix == ".json":
        ref = _read(archive)
        if (ref["filename"] != name or not isinstance(ref["subfolder"], str) or kind != "output"
                or subfolder is not None and subfolder != ref["subfolder"]):
            raise ValueError("Invalid video reference")
        subfolder = ref["subfolder"]

    candidates = history.get((entry["nodeId"], kind, name), set()) if history is not None else set()
    if history is not None and not candidates and kind == "output":
        raise ValueError("Output does not match its job")
    if not candidates:
        candidates = {path for path in assets.get(name, ()) if path.is_relative_to(base)}
    if subfolder is not None:
        path = _media_path(kind, name, subfolder)
        if candidates and path not in candidates:
            raise ValueError("Output does not match its job")
        return _checked(base, path)
    if len(candidates) == 1:
        return _checked(base, next(iter(candidates)))
    if not candidates:
        if kind not in legacy:
            index = defaultdict(list)
            for parent, _, files in os.walk(base):
                for file in files:
                    index[file].append(parent)
            legacy[kind] = index
        candidates = [Path(parent) / name for parent in legacy[kind].get(name, ())]
    matches = [path for path in candidates if _checked(base, path).exists() and filecmp.cmp(archive, path, shallow=False)]
    if len(matches) > 1:
        raise ValueError("Ambiguous original file")
    return matches[0] if matches else None


def _materials(prompt):
    for node in prompt.values():
        for value in node.get("inputs", {}).values():
            for item in value if isinstance(value, list) else [value]:
                if not isinstance(item, str):
                    continue
                name, _, suffix = item.rstrip().rpartition("[")
                if suffix.lower() in ("output]", "temp]"):
                    root = folder_paths.get_directory_by_type(suffix[:-1].lower())
                    yield Path(root).absolute() / name.rstrip().replace("\\", "/")


def _references(users, directory, files, updates, originals, versions):
    # Count references in the gallery as it will look after the entire selection is removed.
    shared = set()
    retained = defaultdict(set)
    unused_versions = versions.copy()
    by_name = defaultdict(set)
    for path, kind in originals.items():
        by_name[path.name, kind].add(path)

    names = {p.name for p in originals}
    encoded = {json.dumps(name, ensure_ascii=ascii_only)[1:-1].encode() for name in names for ascii_only in (True, False)}
    version_ids = {version.encode() for version in versions}
    for other in users.glob("*/workflow-works/*/runs/*.json"):
        if other in files or not UUID.fullmatch(other.stem) or not UUID.fullmatch(other.parents[1].name):
            continue
        same_workflow = other.parent.parent == directory
        data = updates.get(other)
        if data is None:
            raw = _checked(users, other).read_bytes()
            if not any(name in raw for name in encoded) and not (same_workflow and any(key in raw for key in version_ids)):
                continue
            data = json.loads(raw)
        if same_workflow:
            unused_versions.discard(data["versionId"])
        shared.update(originals.keys() & _materials(data.get("prompt", {})))
        for entry in data["images"]:
            name = entry.get("originalFilename")
            if name not in names:
                continue
            kind = _kind(data, entry)
            candidates = by_name.get((name, kind))
            if not candidates:
                continue
            folder = entry.get("subfolder")
            if folder is None:
                archive = _checked(users, _archive(other.parent.parent, entry["filename"]))
                if archive.suffix == ".json":
                    folder = _read(archive)["subfolder"]
            if folder is not None:
                paths = {_media_path(kind, name, folder)} & candidates
            else:
                paths = {p for p in candidates if not archive.exists() or not p.exists() or filecmp.cmp(archive, p, shallow=False)}
            shared.update(paths)
            retained[data["jobId"]].update(paths)

    # A concurrent save writes its archives before publishing the run.
    for sub in ("images", "videos"):
        for path in (directory / sub).glob("*"):
            if path not in files and (match := ARTWORK.fullmatch(path.name.removesuffix(".json"))):
                unused_versions.discard(match[3])
    return shared, retained, unused_versions


def _updated_history(job, workflow_id, removed, last):
    if not job:
        return None
    if workflow_id is not None:
        workflow = job["prompt"][3].get("extra_pnginfo", {}).get("workflow", {})
        if workflow.get("id", workflow_id).lower() != workflow_id:
            raise ValueError("Job belongs to a different workflow")

    def keep(item):
        if not isinstance(item, dict) or not item.get("filename"):
            return True
        kind = item.get("type", "output")
        return kind not in ("output", "temp") or _media_path(kind, item["filename"], item.get("subfolder", "")) not in removed

    outputs = job["outputs"].copy()
    for node, output in job["outputs"].items():
        if not isinstance(output, dict):
            continue
        updated = output.copy()
        for key, items in output.items():
            if isinstance(items, list):
                updated[key] = [item for item in items if keep(item)]
                if not updated[key]:
                    del updated[key]
        if updated:
            outputs[node] = updated
        else:
            del outputs[node]
    result = {**job, "outputs": outputs}
    return None if last and not outputs else result


def _remove_sources(users, gallery, originals, updates, expected):
    sources = _checked(users, gallery / "material-sources.json")
    if sources.is_file() and originals:
        expected[sources] = sources.stat()
        data = _read(sources)
        for path, kind in originals.items():
            key = kind + "/" + path.relative_to(Path(folder_paths.get_directory_by_type(kind)).absolute()).as_posix()
            if key in data:
                del data[key]
                updates[sources] = data


def _apply_changes(files, updates, session, expected):
    # Keep each original on its own filesystem until the edits and database commit succeed.
    with ExitStack() as staging, ExitStack() as rollback:
        folders = {}
        for index, path in enumerate(files | updates.keys()):
            if path not in expected and not path.exists():
                continue
            if path.parent not in folders:
                folders[path.parent] = Path(staging.enter_context(tempfile.TemporaryDirectory(prefix=".gallery-", dir=path.parent)))
            work = folders[path.parent]
            old = work / str(index)
            path.replace(old)
            rollback.callback(old.replace, path)
            if path in expected:
                before = expected[path]
                after = old.stat()
                if not os.path.samestat(before, after) or (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
                    raise ValueError("File changed during deletion")
            if path in updates:
                new = work / "new"
                new.write_text(json.dumps(updates[path], ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
                new.replace(path)
        if session is not None:
            session.commit()
        rollback.pop_all()


def _selected_run(users, directory, run_path, names):
    run = _read(run_path) if run_path.exists() else None
    entries = {entry["filename"]: _kind(run, entry) for entry in run["images"]} if run else {}
    # A retry may include items that have already been removed.
    for name in names - entries.keys():
        if _checked(users, _archive(directory, name)).exists():
            raise ValueError("Missing run entry")
    selected = names & entries.keys()
    if not selected:
        return None
    if (run["jobId"] != run_path.stem or not isinstance(run["createdAt"], int)
            or run.get("workflow", {}).get("id", directory.name).lower() != directory.name
            or len(entries) != len(run["images"]) or any(entries[name] != "output" for name in selected)):
        raise ValueError("Invalid artwork")
    remaining = [entry for entry in run["images"] if entry["filename"] not in selected]
    if not any(entries[entry["filename"]] == "output" for entry in remaining):
        remaining = []
    removed = [(entry, entries[entry["filename"]]) for entry in run["images"] if not remaining or entry["filename"] in selected]
    return {**run, "images": remaining}, removed


def _delete(profile, workflow_id, selection, queue):
    users = Path(folder_paths.get_user_directory()).absolute()
    directory = profile / "workflow-works" / workflow_id
    history = queue.get_history()
    assets = defaultdict(lambda: defaultdict(set))
    if db.can_create_session():
        for asset in list_job_export_files(list(selection.keys() - history.keys()), include_previews=True):
            path = Path(asset.path)
            assets[asset.job_id][path.name].add(path)

    files, updates, expected = set(), {}, {}
    originals, legacy = {}, {}
    verified, versions = set(), set()
    job_paths = {}
    for job_id, names in selection.items():
        run_path = _checked(users, directory / "runs" / (job_id + ".json"))
        if run_path.exists():
            expected[run_path] = run_path.stat()
        result = _selected_run(users, directory, run_path, names)
        if not result:
            continue
        run, removed = result
        if run["images"]:
            updates[run_path] = run
        else:
            files.add(run_path)
            files.add(_checked(users, directory.parent / "pending" / f"{job_id}_{workflow_id}.json"))
            versions.add(run["versionId"])

        job_paths[job_id] = set()
        history_files = None
        if job_id in history:
            history_files = defaultdict(set)
            for node, item in _history_files(history[job_id]):
                kind = item.get("type", "output")
                if kind in ("output", "temp"):
                    name = item["filename"]
                    history_files[node, kind, name].add(_media_path(kind, name, item.get("subfolder", "")))
        for entry, kind in removed:
            archive = _checked(users, _archive(directory, entry["filename"]))
            expected[archive] = archive.stat()
            files.add(archive)
            path = _original(entry, archive, kind, history_files, assets[job_id], legacy)
            if path is None:
                continue
            job_paths[job_id].add(path)
            originals[path] = kind
            if not path.exists():
                verified.add(path)
                continue
            expected[path] = path.stat()
            if archive.suffix == ".json":
                if expected[path].st_mtime_ns <= expected[archive].st_mtime_ns:
                    verified.add(path)
            elif filecmp.cmp(archive, path, shallow=False):
                verified.add(path)

    if not job_paths:
        return
    shared, retained, unused_versions = _references(users, directory, files, updates, originals, versions)
    for version in unused_versions:
        files.add(_checked(users, directory / "versions" / (version + ".json")))

    updated_jobs = {}
    for job_id, paths in job_paths.items():
        paths.difference_update(retained[job_id])
        if job_id in history:
            last = directory / "runs" / (job_id + ".json") in files
            updated_jobs[job_id] = _updated_history(history[job_id], workflow_id, paths, last)
    names = {path.name for path in originals}
    for job_id, job in history.items():
        job = updated_jobs.get(job_id, job)
        if job is None:
            continue
        for _, item in _history_files(job):
            kind = item.get("type", "output")
            if kind in ("output", "temp") and item["filename"] in names:
                shared.add(_media_path(kind, item["filename"], item.get("subfolder", "")))

    with workflow_square.deletion_session() as (session, square):
        if session is not None:
            keep, previews = delete_job_outputs(
                session, {job: {str(p) for p in paths} for job, paths in job_paths.items()}, {str(p) for p in verified - shared},
            )
            shared.update(Path(p) for p in keep)
            base = Path(folder_paths.get_previews_directory()).absolute()
            files.update(_checked(base, Path(p)) for p in previews)
        removed = verified - shared
        files.update(removed & expected.keys())
        _remove_sources(users, directory.parent, {path: originals[path] for path in removed}, updates, expected)
        workflow_square.remove_archives(square, profile, files)
        _apply_changes(files, updates, session or square, expected)

    with queue.mutex:
        for job_id, updated in updated_jobs.items():
            if queue.history.get(job_id) is not history[job_id]:
                continue
            if updated is None:
                queue.delete_history_item(job_id)
            else:
                queue.history[job_id] = updated


def _selected_archives(users, gallery, selection, expected):
    files, updates, legacy = set(), {}, {}
    job_paths = defaultdict(set)
    jobs = selection.jobs
    for (_, path), ids in jobs.items():
        for job in ids:
            if job is not None:
                job_paths[job].add(path)
    names = {path.name for kind, path in jobs if kind != "input"}
    if not names:
        return files, updates, job_paths
    scanned = any(None in ids for ids in jobs.values())
    for source in gallery.glob("*/runs/*.json"):
        job = source.stem
        directory = source.parent.parent
        if not UUID.fullmatch(job) or not UUID.fullmatch(directory.name) or (not scanned and job not in job_paths):
            continue
        stat = _checked(users, source).stat()
        run = _read(source)
        if run["jobId"] != job or run["workflow"].get("id", directory.name).lower() != directory.name:
            raise ValueError("Run does not belong to workflow")
        entries = {}
        selected = set()
        for entry in run["images"]:
            kind = _kind(run, entry)
            archive = _checked(users, _archive(directory, entry["filename"]))
            entries[archive] = (kind, entry)
            if entry["originalFilename"] not in names:
                continue
            path = _original(entry, archive, kind, None, {}, legacy)
            ids = jobs.get((kind, path), set())
            if job not in ids and not (None in ids and path in selection.exclusive):
                continue
            if path.exists():
                if archive.suffix == ".json":
                    if path.stat().st_mtime_ns > archive.stat().st_mtime_ns:
                        raise ValueError("Replaced video")
                elif not filecmp.cmp(archive, path, shallow=False):
                    raise ValueError("Replaced image")
            selected.add(archive)
            job_paths[job].add(path)
        if not selected:
            continue
        if len(entries) != len(run["images"]):
            raise ValueError("Duplicate gallery entry")
        remaining = [entry for archive, (_, entry) in entries.items() if archive not in selected]
        expected[source] = stat
        if (remaining and job not in selection.remaining_jobs and any(entries[p][0] == "output" for p in selected)
                and all(_kind(run, entry) == "temp" for entry in remaining)):
            for entry in remaining:
                subfolder = entry.get("subfolder")
                if subfolder is not None:
                    job_paths[job].add(_media_path("temp", entry["originalFilename"], subfolder))
            selected.update(entries)
            remaining = []
        if not remaining:
            files.add(source)
            marker = _checked(users, gallery / "pending" / f"{job}_{directory.name}.json")
            if marker.is_file():
                expected[marker] = marker.stat()
                files.add(marker)
        else:
            updates[source] = {**run, "images": remaining}
        for archive in selected:
            expected[archive] = archive.stat()
            files.add(archive)
    return files, updates, job_paths


def _verify_content(root, path, content, expected):
    _checked(root, path)
    if path.resolve().is_relative_to(Path(folder_paths.get_user_directory()).resolve()):
        raise PermissionError("Protected user data")
    if path.exists():
        stat = path.stat()
        if not verify_file_unchanged(content.mtime_ns, content.size_bytes, stat):
            raise ValueError("Media file changed")
        expected[path] = stat


def _delete_selected(profile, asset_ids, queue):
    users = Path(folder_paths.get_user_directory()).absolute()
    gallery = profile / "workflow-works"
    expected = {}
    with workflow_square.deletion_session() as (session, square):
        selection = delete_selected_media(session, asset_ids)
        originals = {}
        for kind, path in selection.jobs:
            root = Path(folder_paths.get_directory_by_type(kind)).absolute()
            _verify_content(root, path, selection.files[path], expected)
            if path in selection.exclusive:
                originals[path] = kind

        files, updates, job_paths = _selected_archives(users, gallery, selection, expected)
        shared, _, _ = _references(users, gallery, files, updates, originals, set())
        if shared:
            raise ValueError("Other artwork still uses this file")
        files.update(selection.exclusive & expected.keys())
        for path, content in selection.previews.items():
            _verify_content(Path(folder_paths.get_previews_directory()).absolute(), path, content, expected)
            if path in expected:
                files.add(path)
        _remove_sources(users, gallery, originals, updates, expected)

        with queue.mutex:
            changed = {}
            for job_id, job in queue.history.items():
                if job_id in job_paths:
                    job = _updated_history(job, None, job_paths[job_id], True)
                    changed[job_id] = job
                if job is None:
                    continue
                for _, item in _history_files(job):
                    kind = item.get("type", "output")
                    if kind in ("output", "temp") and _media_path(kind, item["filename"], item.get("subfolder", "")) in selection.exclusive:
                        raise ValueError("Other history item uses this file")
            workflow_square.remove_archives(square, profile, files)
            _apply_changes(files, updates, session, expected)
            for job_id, job in changed.items():
                if job is None:
                    queue.delete_history_item(job_id)
                else:
                    queue.history[job_id] = job


def _artwork_order(filename):
    created = int(filename.split("_", 2)[1])
    natural = tuple(int(p) if i % 2 else p for i, p in enumerate(re.split(r"([0-9]+)", filename)))
    return -created, natural


def _square_artwork(profile, workflow_id, filename):
    if not isinstance(workflow_id, str) or not isinstance(filename, str):
        return None
    match = ARTWORK.fullmatch(filename)
    if not UUID.fullmatch(workflow_id) or not match or match[4] == "temp":
        return None
    users = profile.parent
    directory = profile / "workflow-works" / workflow_id
    try:
        version = _checked(users, directory / "versions" / (match[3] + ".json"))
        if not version.is_file():
            return None
        run = _read(_checked(users, directory / "runs" / (match[1] + ".json")))
        if run["workflow"].get("id", workflow_id).lower() != workflow_id or not isinstance(run["createdAt"], int):
            return None
        entries = [entry for entry in run["images"] if isinstance(entry, dict) and entry.get("filename") == filename]
        if len(entries) != 1:
            return None
        entry = entries[0]
        if not isinstance(entry.get("nodeId"), str) or _kind(run, entry) != "output":
            return None
        if not match[4] and (Path(filename).suffix in VIDEO or _legacy_kind(run, entry) != "output"):
            return None
        path = _checked(users, _archive(directory, filename))
        item = dict(workflowId=workflow_id, filename=filename, jobId=match[1], versionId=match[3], createdAt=run["createdAt"])
        if path.suffix == ".json":
            video = _original(entry, path, "output", None, {}, {})
            if not video.is_file() or not video.stat().st_size:
                return None
        else:
            _media_path("output", _original_name(entry), entry.get("subfolder", ""))
            with Image.open(path) as image:
                if image.format not in ("PNG", "WEBP", "JPEG", "GIF", "AVIF", "BMP", "TIFF"):
                    return None
                width, height = image.size
                if width <= 0 or height <= 0:
                    return None
                if ("exif" in image.info or image.format == "TIFF") and image.getexif().get(274) in (5, 6, 7, 8):
                    width, height = height, width
                item.update(width=width, height=height)
        return item
    except (ValueError, KeyError, TypeError, AttributeError, OSError, Image.DecompressionBombError):
        return None


def _latest_artworks(profile, excluded=()):
    for directory in (profile / "workflow-works").glob("*"):
        if directory.name in excluded or not UUID.fullmatch(directory.name) or directory.is_symlink():
            continue
        names = [p.name for p in directory.glob("images/*")]
        names.extend(p.stem for p in directory.glob("videos/*.json"))
        for name in sorted(filter(ARTWORK.fullmatch, names), key=_artwork_order):
            if _square_artwork(profile, directory.name, name):
                yield directory.name, name
                break


def _workflow_paths(profile, cache=None):
    root = profile / "workflows"
    paths = {}
    current = {}
    for path in sorted(root.rglob("*.json")):
        try:
            if cache is None:
                workflow_id = _read(_checked(profile.parent, path)).get("id")
            else:
                info = path.stat(follow_symlinks=False)
                key = (path, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
                workflow_id = cache[key] if key in cache else _read(_checked(profile.parent, path)).get("id")
                current[key] = workflow_id if isinstance(workflow_id, str) else None
        except (ValueError, OSError):
            continue
        if isinstance(workflow_id, str) and UUID.fullmatch(workflow_id.lower()):
            paths.setdefault(workflow_id.lower(), path.relative_to(root).as_posix())
    if cache is not None:
        cache.clear()
        cache.update(current)
    return paths


def _workflow_source(profile, workflow_id, key):
    root = profile / "workflows"
    if key:
        if Path(key).is_absolute() or ".." in Path(key).parts or not key.endswith(".json"):
            raise ValueError("Invalid workflow path")
        path = _checked(profile.parent, root / key)
        if path.is_file() and str(_read(path).get("id")).lower() == workflow_id:
            return path
    current = _workflow_paths(profile).get(workflow_id)
    return root / current if current else None


def _copy_reference(profile, workflow_id, version, filename, rollback):
    match = ARTWORK.fullmatch(filename)
    if not match or match[3] != version or Path(filename).suffix in VIDEO:
        return False
    gallery = profile / "workflow-works" / workflow_id
    source = _checked(profile.parent, gallery / "images" / filename)
    inputs = Path(folder_paths.get_input_directory()).absolute()
    target = _checked(inputs, inputs / "workflow-references" / workflow_id / filename)
    if target.is_file():
        return filecmp.cmp(source, target, shallow=False)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        staged = Path(directory) / "image"
        shutil.copyfile(source, staged)
        with Image.open(staged) as image:
            image.verify()
        os.link(staged, target)
        rollback.callback(target.unlink, missing_ok=True)
    return True


def _fork_workflow(profile, workflow_id, body):
    workflow = body.get("workflow")
    version = body.get("versionId")
    key = body.get("workflowPath", "")
    reference = body.get("referenceFilename")
    reserved = body.get("reservedPaths", [])
    if (not isinstance(workflow, dict) or not isinstance(workflow.get("nodes"), list)
            or str(workflow.get("id", workflow_id)).lower() != workflow_id
            or not isinstance(version, str) or not re.fullmatch("[a-f0-9]{64}", version)
            or not isinstance(key, str) or not isinstance(reserved, list) or not all(isinstance(p, str) for p in reserved)):
        raise ValueError("Invalid workflow data")
    source = _workflow_source(profile, workflow_id, key)
    if not source:
        return web.Response(status=409)
    name = f"{source.stem}-V-{version[:8].upper()}"
    data = {**workflow, "id": str(uuid.uuid4()), "revision": 0}
    with ExitStack() as rollback, tempfile.TemporaryDirectory(dir=source.parent) as directory:
        staged = Path(directory) / "workflow"
        staged.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        if reference is not None:
            try:
                if not isinstance(reference, str) or not _copy_reference(profile, workflow_id, version, reference, rollback):
                    return web.Response(status=422)
            except (OSError, ValueError, Image.DecompressionBombError):
                return web.Response(status=422)
        index = 1
        while True:
            suffix = "" if index == 1 else f" ({index})"
            target = source.with_name(f"{name}{suffix}.json")
            index += 1
            path = target.relative_to(profile).as_posix()
            if path in reserved:
                continue
            try:
                os.link(staged, target)
            except FileExistsError:
                continue
            rollback.pop_all()
            return web.json_response({"path": path}, status=201)


def _square_records(profile, workflow_id=None):
    with workflow_square.stars(profile, _latest_artworks(profile)) as connection:
        query = "SELECT workflow_id, filename FROM workflow_square WHERE profile=?"
        if workflow_id:
            return connection.execute(query + " AND workflow_id=?", (profile.name, workflow_id)).fetchall()
        return connection.execute(query, (profile.name,)).fetchall()


def list_square(profile, workflow_id=None):
    records = _square_records(profile, workflow_id)
    items = [item for workflow, name in records if (item := _square_artwork(profile, workflow, name))]
    items.sort(key=lambda item: _artwork_order(item["filename"]))
    if items and not workflow_id:
        paths = _workflow_paths(profile)
        for item in items:
            item["workflowPath"] = paths.get(item["workflowId"], "")
    return items


def _has_square_files(profile, workflow, filename):
    match = ARTWORK.fullmatch(filename)
    if not UUID.fullmatch(workflow) or not match or match[4] == "temp":
        return False
    directory = profile / "workflow-works" / workflow
    files = (_archive(directory, filename), directory / "runs" / (match[1] + ".json"),
             directory / "versions" / (match[3] + ".json"))
    try:
        return all(stat.S_ISREG(path.stat(follow_symlinks=False).st_mode) for path in files)
    except OSError:
        return False


class _SquarePages:
    def __init__(self, profile):
        self.profile = profile
        self.workflow_files = {}
        self.paths = {}
        self.records = []
        self.ordered = {}

    def page(self, limit, offset, query, folder):
        records = _square_records(self.profile)
        if not offset or records != self.records:
            self.paths = _workflow_paths(self.profile, self.workflow_files) if records else {}
            invalid = set(self.records).difference(self.ordered) if offset else set()
            candidates = (key for key in records if key not in invalid and _has_square_files(self.profile, *key))
            self.ordered = dict.fromkeys(sorted(candidates, key=lambda key: _artwork_order(key[1])))
            self.records = records

        prefix = folder + "/" if folder else ""
        matches = []
        for workflow, filename in self.ordered:
            path = self.paths.get(workflow, "")
            if path.startswith(prefix) and query in path.rpartition("/")[2].removesuffix(".json").casefold():
                matches.append((workflow, filename))

        items = []
        total = len(matches)
        for workflow, filename in matches[offset:]:
            item = _square_artwork(self.profile, workflow, filename)
            if not item:
                del self.ordered[workflow, filename]
                total -= 1
                continue
            item["workflowPath"] = self.paths.get(workflow, "")
            items.append(item)
            if len(items) == limit:
                break

        result = dict(items=items, total=total, allTotal=len(self.ordered), hasMore=offset + len(items) < total)
        if not offset:
            counts = Counter(self.paths.get(workflow, "").rpartition("/")[0] for workflow, _ in self.ordered)
            result["folders"] = [dict(path=path, count=count) for path, count in counts.items() if path]
        return result


def _sync_square(profile):
    with workflow_square.stars(profile, ()) as connection:
        visible = set()
        records = connection.execute("SELECT workflow_id, filename FROM workflow_square WHERE profile=?", (profile.name,))
        for workflow, name in records:
            if workflow not in visible and _square_artwork(profile, workflow, name):
                visible.add(workflow)
        additions = ((profile.name, workflow, name) for workflow, name in _latest_artworks(profile, visible))
        return connection.executemany("INSERT OR IGNORE INTO workflow_square VALUES (?, ?, ?)", additions).rowcount


def _set_star(profile, workflow_id, filename, starred):
    with workflow_square.stars(profile, _latest_artworks(profile)) as connection:
        key = (profile.name, workflow_id, filename)
        if starred:
            if not _square_artwork(profile, workflow_id, filename):
                return False
            connection.execute("INSERT OR IGNORE INTO workflow_square VALUES (?, ?, ?)", key)
        else:
            connection.execute("DELETE FROM workflow_square WHERE profile=? AND workflow_id=? AND filename=?", key)
    return True


def _thumbnail(profile, workflow_id, filename):
    if Path(filename).suffix in VIDEO or not _square_artwork(profile, workflow_id, filename):
        return None
    try:
        path = _checked(profile.parent, _archive(profile / "workflow-works" / workflow_id, filename))
        with Image.open(path) as image:
            image.thumbnail((512, 512), Image.Resampling.LANCZOS)
            data = io.BytesIO()
            ImageOps.exif_transpose(image).save(data, format="WEBP", quality=82)
            return data.getvalue()
    except (ValueError, OSError, Image.DecompressionBombError):
        return None


def add_routes(routes, users, queue):
    lock = asyncio.Lock()
    previews = asyncio.Semaphore(3)
    pages = lru_cache(maxsize=8)(_SquarePages)

    def request_profile(request):
        try:
            user = users.get_request_user_filepath(request, None, create_dir=False)
        except KeyError:
            return None
        if not user:
            return None
        profile = Path(user).absolute()
        if profile.is_symlink() or profile.parent != Path(folder_paths.get_user_directory()).absolute():
            return None
        return profile

    @routes.post("/workflow-works/{workflow_id}/fork")
    async def fork(request):
        profile = request_profile(request)
        if not profile:
            return web.Response(status=403)
        workflow_id = request.match_info["workflow_id"]
        if not UUID.fullmatch(workflow_id) or request.content_type != "application/json":
            return web.Response(status=400)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                return web.Response(status=400)
            async with lock:
                return await asyncio.to_thread(_fork_workflow, profile, workflow_id, body)
        except (ValueError, RecursionError):
            return web.Response(status=400)
        except OSError:
            logging.exception("Failed to create workflow from artwork")
            return web.Response(status=500)

    @routes.get("/workflow-square")
    @routes.post("/workflow-square/sync")
    @routes.get("/workflow-square/{workflow_id}")
    @routes.put("/workflow-square/{workflow_id}/{filename}")
    @routes.delete("/workflow-square/{workflow_id}/{filename}")
    @routes.get("/workflow-square/{workflow_id}/{filename}/thumbnail")
    async def square(request):
        profile = request_profile(request)
        if not profile:
            return web.Response(status=403)
        workflow_id = request.match_info.get("workflow_id")
        filename = request.match_info.get("filename")
        if (workflow_id and not UUID.fullmatch(workflow_id)) or (filename and not ARTWORK.fullmatch(filename)):
            return web.Response(status=400)
        try:
            if filename and request.method in ("GET", "HEAD"):
                async with previews:
                    data = await asyncio.to_thread(_thumbnail, profile, workflow_id, filename)
                if not data:
                    return web.Response(status=404)
                return web.Response(body=data, content_type="image/webp",
                                    headers={"Cache-Control": "private, max-age=3600", "Vary": "Comfy-User"})
            async with lock:
                if request.method == "POST":
                    added = await asyncio.to_thread(_sync_square, profile)
                    return web.json_response({"added": added})
                if filename:
                    changed = await asyncio.to_thread(_set_star, profile, workflow_id, filename, request.method == "PUT")
                    return web.Response(status=204 if changed else 404)
                params = request.query
                if not workflow_id and params.keys() & {"limit", "offset", "q", "folder"}:
                    try:
                        limit = min(100, int(params.get("limit", "100")))
                        offset = int(params.get("offset", "0"))
                    except ValueError:
                        return web.Response(status=400)
                    if limit <= 0 or offset < 0:
                        return web.Response(status=400)
                    query = params.get("q", "").strip().casefold()
                    folder = params.get("folder", "").rstrip("/")
                    page = await asyncio.to_thread(pages(profile).page, limit, offset, query, folder)
                    return web.json_response(page)
                items = await asyncio.to_thread(list_square, profile, workflow_id)
            if workflow_id:
                return web.json_response({"filenames": [item["filename"] for item in items]})
            return web.json_response({"items": items})
        except (OSError, sqlite3.Error):
            logging.exception("Failed to access workflow square")
            return web.Response(status=500)

    @routes.post("/assets/delete-selected")
    async def delete_selected(request):
        if db.args.disable_assets or not db.can_create_session():
            return web.Response(status=503)
        if db.args.multi_user:
            return web.Response(status=403)
        if request.content_type != "application/json":
            return web.Response(status=400)
        try:
            body = await request.json()
        except ValueError:
            return web.Response(status=400)
        if not isinstance(body, dict) or set(body) != {"asset_ids"}:
            return web.Response(status=400)
        ids = body["asset_ids"]
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and UUID.fullmatch(i) for i in ids):
            return web.Response(status=400)
        profile = users.get_request_user_filepath(request, None, create_dir=False)
        if not profile:
            return web.Response(status=403)
        try:
            async with lock:
                await asyncio.to_thread(_delete_selected, Path(profile).absolute(), set(ids), queue)
        except PermissionError:
            return web.Response(status=403)
        except (ValueError, KeyError, TypeError, AttributeError, FileNotFoundError):
            return web.Response(status=409, text="Missing, changed or shared media")
        except (OSError, sqlite3.Error):
            logging.exception("Failed to delete selected media")
            return web.Response(status=500)
        return web.Response(status=204)

    @routes.post("/userdata/workflow-works/{workflow_id}/delete")
    @routes.delete("/userdata/workflow-works/{workflow_id}/{filename}")
    async def delete_artwork(request):
        workflow_id = request.match_info["workflow_id"]
        try:
            profile = users.get_request_user_filepath(request, None, create_dir=False)
        except KeyError:
            return web.Response(status=403)
        if not profile:
            return web.Response(status=403)
        if not UUID.fullmatch(workflow_id):
            return web.Response(status=400)
        if request.method == "POST":
            if request.content_type != "application/json":
                return web.Response(status=400)
            try:
                body = await request.json()
            except ValueError:
                return web.Response(status=400)
            if not isinstance(body, dict) or not isinstance(body.get("filenames"), list) or not body["filenames"]:
                return web.Response(status=400)
            filenames = body["filenames"]
        else:
            filenames = [request.match_info["filename"]]
        selection = defaultdict(set)
        for filename in filenames:
            if not isinstance(filename, str) or not (match := ARTWORK.fullmatch(filename)):
                return web.Response(status=400)
            selection[match[1]].add(filename)
        try:
            async with lock:
                await asyncio.to_thread(_delete, Path(profile).absolute(), workflow_id, selection, queue)
        except (ValueError, KeyError, TypeError, AttributeError, FileNotFoundError):
            return web.Response(status=409, text="Invalid or conflicting artwork records")
        except (OSError, sqlite3.Error):
            logging.exception("Failed to delete artwork")
            return web.Response(status=500)
        return web.Response(status=204)
