import hashlib
import hmac
import os
import re
import secrets
import shutil
import stat
import tempfile
import time
import unicodedata
import zipfile
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import folder_paths
from app.database import db


CHUNK = 1024 * 1024
STAMP = re.compile(r"[0-9]{8}(?!000)[0-9]{3}")
GALLERY = {"versions", "runs", "images", "videos"}
SIGNED = {"nodes", "scripts", "model_paths", "database"}
SKIP = {".git", ".venv", "__pycache__", ".ds_store"}
RESERVED = re.compile(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$")
MAX_BYTES = 64 * 1024**3
MAX_FILES = 200000


class BackupError(ValueError):
    pass


@dataclass(frozen=True)
class Category:
    id: str
    label: str
    root: Path
    single: str = ""

    def includes(self, name):
        if self.single:
            return name == self.single
        parts = name.split("/")
        if self.id in GALLERY:
            return len(parts) >= 3 and parts[1] == self.id and parts[0].casefold() != "pending"
        if self.id == "workflows":
            return parts[0].casefold() != ".index.json"
        return True

    def files(self):
        if self.single:
            path = self.root / self.single
            if path.is_file() and not path.is_symlink():
                yield self.single, path
            return
        for parent, dirs, files in os.walk(self.root, onerror=_walk_error):
            directory = Path(parent)
            dirs[:] = [d for d in dirs if d.casefold() not in SKIP and not (directory / d).is_symlink()]
            if self.id in GALLERY and directory.parent == self.root:
                dirs[:] = [d for d in dirs if d == self.id]
            for filename in files:
                path = directory / filename
                name = path.relative_to(self.root).as_posix()
                if filename.casefold() in SKIP or filename.endswith((".pyc", ".pyo")):
                    continue
                if self.includes(name) and not path.is_symlink() and path.is_file():
                    yield name, path


def _walk_error(error):
    if not isinstance(error, FileNotFoundError):
        raise error


def _validate_name(group, name, seen):
    parts = name.split("/")
    key = unicodedata.normalize("NFC", name).casefold()
    if (key in seen or not group.includes(name) or key.endswith((".pyc", ".pyo"))
            or any(c in name for c in ("\\", ":", "\0"))
            or any(not part or part.casefold() in SKIP or part.endswith((" ", ".")) or RESERVED.fullmatch(part) for part in parts)):
        raise BackupError("invalid")
    seen.add(key)


def categories(profile):
    base = Path(folder_paths.base_path)
    gallery = profile / "workflow-works"
    workflows = profile / "workflows"
    groups = [
        Category("workflows", "工作流", workflows),
        Category("bookmarks", "工作流收藏", workflows, ".index.json"),
        Category("versions", "工作流版本", gallery),
        Category("runs", "执行记录", gallery),
        Category("images", "历史图片", gallery),
        Category("videos", "视频引用", gallery),
        Category("sources", "素材来源", gallery, "material-sources.json"),
        Category("settings", "用户设置", profile, "comfy.settings.json"),
        Category("keybindings", "快捷键", profile / "keybindings"),
        Category("css", "用户样式", profile, "user.css"),
        Category("templates", "节点模板", profile, "comfy.templates.json"),
        Category("subgraphs", "子图", profile / "subgraphs"),
        Category("input", "输入素材", Path(folder_paths.get_input_directory())),
        Category("output", "输出作品", Path(folder_paths.get_output_directory())),
        Category("datasets", "训练数据集", base / "datasets"),
        Category("previews", "资产预览", Path(folder_paths.get_previews_directory())),
        Category("nodes", "自定义节点", base / "custom_nodes"),
        Category("scripts", "启动脚本", base / "z_shell"),
        Category("model_paths", "模型路径配置", base, "extra_model_paths.yaml"),
    ]
    database = db.get_db_path() if db.dependencies_available() else None
    if database and database != ":memory:":
        path = Path(database).absolute()
        groups.append(Category("database", "资产数据库", path.parent, path.name))
    user = Path(folder_paths.get_user_directory())
    if profile.is_symlink() or profile.parent.resolve() != user.resolve() or any(g.root.is_symlink() for g in groups):
        raise BackupError("invalid")
    shared = [g.root.resolve() for g in groups if g.id in ("input", "output", "datasets", "previews", "nodes", "scripts")]
    for i, root in enumerate(shared):
        for other in [user.resolve(), *shared[:i]]:
            if other.is_relative_to(root) or root.is_relative_to(other):
                raise BackupError("invalid")
        if database and database != ":memory:" and Path(database).resolve().is_relative_to(root):
            raise BackupError("invalid")
    return {group.id: group for group in groups}


def _signature(filename, stream, create=False):
    directory = Path(folder_paths.get_system_user_directory("backup"))
    key = directory / "signing.key"
    if directory.is_symlink():
        raise BackupError("untrusted")
    if create and not key.exists():
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with os.fdopen(os.open(key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
            f.write(secrets.token_bytes(32))
    if not key.is_file() or key.is_symlink() or key.stat().st_size != 32:
        raise BackupError("untrusted")
    mac = hmac.new(key.read_bytes(), filename.encode(), hashlib.sha256)
    stream.seek(0)
    for chunk in iter(lambda: stream.read(CHUNK), b""):
        mac.update(chunk)
    return mac.hexdigest().encode()


def export_backup(target, groups, stamp, progress):
    if not STAMP.fullmatch(stamp):
        raise BackupError("invalid")
    datetime.strptime(stamp[:8], "%Y%m%d")
    plan = [(group, list(group.files())) for group in groups.values()]
    total = sum(path.stat().st_size for _, files in plan for _, path in files)
    if not any(files for _, files in plan):
        raise BackupError("empty")
    if total > MAX_BYTES or sum(len(files) for _, files in plan) > MAX_FILES:
        raise BackupError("failed")

    done = 0
    with zipfile.ZipFile(target, "w") as outer, tempfile.TemporaryDirectory() as workspace:
        for group, files in plan:
            if not files:
                continue
            name = f"{group.label}-{stamp}.zip"
            seen = set()
            with tempfile.TemporaryFile(dir=workspace) as child:
                with zipfile.ZipFile(child, "w") as inner:
                    for relative, path in files:
                        _validate_name(group, relative, seen)
                        if group.id == "database":
                            snapshot = Path(workspace) / "catalog.db"
                            db._backup_database(str(path), str(snapshot))
                            path = snapshot
                        info = zipfile.ZipInfo.from_file(path, relative, strict_timestamps=False)
                        if path.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".mp4", ".mov", ".zip"):
                            info.compress_type = zipfile.ZIP_STORED
                        else:
                            info.compress_type = zipfile.ZIP_DEFLATED
                        with path.open("rb") as source, inner.open(info, "w") as output:
                            for chunk in iter(lambda: source.read(CHUNK), b""):
                                output.write(chunk)
                                done += len(chunk)
                                progress(min(99, done * 100 // max(total, 1)))
                entry = zipfile.ZipInfo(name, datetime.now().timetuple()[:6])
                if group.id in SIGNED:
                    entry.comment = _signature(name, child, create=True)
                child.seek(0)
                with outer.open(entry, "w", force_zip64=True) as output:
                    shutil.copyfileobj(child, output, CHUNK)
    progress(100)


def _children(outer, groups):
    labels = {group.label: group for group in groups.values()}
    seen = set()
    stamp = None
    for info in outer.infolist():
        label, _, suffix = info.filename.rpartition("-")
        current = suffix.removesuffix(".zip")
        if (label not in labels or label in seen or not suffix.endswith(".zip")
                or not STAMP.fullmatch(current) or (stamp and stamp != current)
                or info.compress_type != zipfile.ZIP_STORED or info.orig_filename != info.filename
                or info.flag_bits & 1 or info.compress_size != info.file_size or info.file_size > MAX_BYTES + 1024**3):
            raise BackupError("invalid")
        if not stamp:
            datetime.strptime(current[:8], "%Y%m%d")
        seen.add(label)
        stamp = current
        yield labels[label], info
    if not seen:
        raise BackupError("invalid")


@contextmanager
def _child(outer, info, verify):
    with tempfile.TemporaryFile() as stream:
        with outer.open(info) as source:
            shutil.copyfileobj(source, stream, CHUNK)
        if verify and not hmac.compare_digest(info.comment, _signature(info.filename, stream)):
            raise BackupError("untrusted")
        with zipfile.ZipFile(stream) as inner:
            yield inner


def inspect_backup(source, groups):
    entries = []
    size = count = 0
    with zipfile.ZipFile(source) as outer:
        for group, child in _children(outer, groups):
            with _child(outer, child, False) as inner:
                files = inner.infolist()
                seen = set()
                for info in files:
                    _validate_name(group, info.filename, seen)
                    if (info.orig_filename != info.filename or info.flag_bits & 1
                            or stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG)
                            or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
                        raise BackupError("invalid")
                length = sum(info.file_size for info in files)
                size += length
                count += len(files)
                if not files or size > MAX_BYTES or count > MAX_FILES:
                    raise BackupError("invalid")
                entries.append(dict(id=group.id, filename=child.filename, size=length, count=len(files)))
    return entries


def _destination(group, name):
    root = group.root
    path = root / name
    if not path.is_relative_to(root) or root.is_symlink() or path.resolve() != root.resolve() / name or path.is_symlink():
        raise BackupError("invalid")
    return path


def restore_backup(source, groups, selected):
    # The ticket owns an already inspected, immutable archive. Stage all selected files before replacing any.
    with zipfile.ZipFile(source) as outer, ExitStack() as staging:
        children = {group.id: (group, info) for group, info in _children(outer, groups)}
        if not selected or not selected <= children.keys():
            raise BackupError("invalid")
        originals = []
        replacements = []
        database = None
        for key in selected:
            group, info = children[key]
            with _child(outer, info, key in SIGNED) as inner:
                existing = [_destination(group, name) for name, _ in group.files()]
                parent = group.root if key in ("model_paths", "database") or group.root.is_mount() else group.root.parent
                parent.mkdir(parents=True, exist_ok=True)
                work = Path(staging.enter_context(tempfile.TemporaryDirectory(dir=parent)))
                incoming = {}
                seen = set()
                for entry in inner.infolist():
                    _validate_name(group, entry.filename, seen)
                    dest = _destination(group, entry.filename)
                    new = work / "new" / entry.filename
                    new.parent.mkdir(parents=True, exist_ok=True)
                    with inner.open(entry) as src, new.open("xb") as dst:
                        shutil.copyfileobj(src, dst, CHUNK)
                    new.chmod(0o700 if key in SIGNED and (entry.external_attr >> 16) & 0o111 else 0o600)
                    modified = time.mktime(entry.date_time + (0, 0, -1))
                    os.utime(new, (modified, modified))
                    incoming[dest] = new
                if key == "database":
                    if not db.can_create_session() and db.lock_holder_db_path():
                        raise BackupError("busy")
                    database = next(iter(incoming.items()))
                    continue
                originals.extend((path, work / str(index)) for index, path in enumerate(existing))
                replacements.extend(incoming.items())

        with ExitStack() as rollback:
            for path, old in originals:
                path.replace(old)
                rollback.callback(old.replace, path)
            for path, new in replacements:
                path.parent.mkdir(parents=True, exist_ok=True)
                new.replace(path)
                rollback.callback(path.unlink)
            if database:
                destination, snapshot = database
                db._backup_database(str(snapshot), str(destination))
            rollback.pop_all()
