import asyncio
import hmac
import ipaddress
import logging
import os
import secrets
import sqlite3
import tempfile
import uuid
import zipfile
import zlib
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

from app import backup


def _authorized(request):
    token = request.headers.get("X-Comfy-Backup", "")
    configured = os.environ.get("COMFYUI_BACKUP_TOKEN")
    if configured:
        return token != "local" and hmac.compare_digest(token.encode(), configured.encode())
    if token != "local" or request.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
        return False
    if any(header in request.headers for header in ("Forwarded", "X-Forwarded-For", "X-Real-IP")):
        return False
    try:
        host = urlsplit("//" + request.host).hostname
        origin = urlsplit(request.headers.get("Origin", "//" + request.host)).hostname
        return (ipaddress.ip_address(request.remote).is_loopback
                and host in ("localhost", "127.0.0.1", "::1") and origin == host)
    except ValueError:
        return False


class BackupRoutes:
    def __init__(self, users, queue, assets):
        self.users = users
        self.queue = queue
        self.assets = assets
        self.active = False
        self.saving = False
        self.writers = 0
        self.job = None
        self.progress = 0
        self.ticket = None
        self.archive = None
        self.expiry = None

    def register(self, app):
        app.middlewares.append(self.guard_writes)
        app.router.add_post("/api/backup/{action:export|inspect|restore}", self.run)
        app.router.add_get("/api/backup/progress", self.status)
        app.on_cleanup.append(self.cleanup)

    @web.middleware
    async def guard_writes(self, request, handler):
        path = request.path.removeprefix("/api")
        if request.method in ("POST", "PUT", "DELETE", "PATCH") and path.startswith(
            ("/prompt", "/settings", "/userdata", "/upload/", "/assets")
        ):
            if self.saving:
                return web.json_response({"error": "busy"}, status=409)
            self.writers += 1
            try:
                return await handler(request)
            finally:
                self.writers -= 1
        return await handler(request)

    def discard(self):
        if self.archive is not None:
            self.expiry.cancel()
            self.archive.close()
            self.archive = self.ticket = None

    async def cleanup(self, app):
        self.discard()

    async def status(self, request):
        if not _authorized(request):
            return web.json_response({"error": "authentication"}, status=403)
        progress = self.progress if self.job == request.query.get("job") else 0
        return web.json_response({"progress": progress}, headers={"Cache-Control": "no-store"})

    async def run(self, request):
        if not _authorized(request):
            return web.json_response({"error": "authentication"}, status=403)
        try:
            profile = self.users.get_request_user_filepath(request, None, create_dir=False)
        except KeyError:
            return web.json_response({"error": "authentication"}, status=403)
        if not profile:
            return web.json_response({"error": "authentication"}, status=403)
        action = request.match_info["action"]
        if self.active or (action != "inspect" and (self.writers or self.queue.get_tasks_remaining())):
            return web.json_response({"error": "busy"}, status=409)

        self.active = True
        try:
            groups = backup.categories(Path(profile))
            if action == "inspect":
                return await self.inspect(request, profile, groups)
            if action == "restore":
                return await self.restore(request, profile, groups)
            self.saving = True
            return await self.export(request, groups)
        except backup.BackupError as error:
            return web.json_response({"error": str(error)}, status=400)
        except (ValueError, zipfile.BadZipFile, NotImplementedError, EOFError, zlib.error):
            return web.json_response({"error": "invalid"}, status=400)
        except (OSError, sqlite3.Error):
            logging.exception("Backup operation failed")
            return web.json_response({"error": "failed"}, status=500)
        finally:
            self.saving = False
            self.active = False

    async def export(self, request, groups):
        stamp = request.query.get("stamp", "")
        self.job = str(uuid.UUID(request.query.get("job", "")))
        self.progress = 0

        def update(percent):
            self.progress = percent

        with tempfile.TemporaryFile() as archive:
            await asyncio.to_thread(backup.export_backup, archive, groups, stamp, update)
            self.saving = False
            response = web.StreamResponse(headers={
                "Content-Type": "application/zip",
                "Content-Length": str(archive.tell()),
                "Content-Disposition": f'attachment; filename="ComfyUI-{stamp}.zip"',
                "Cache-Control": "no-store",
            })
            archive.seek(0)
            await response.prepare(request)
            while chunk := await asyncio.to_thread(archive.read, backup.CHUNK):
                await response.write(chunk)
            await response.write_eof()
            return response

    async def inspect(self, request, profile, groups):
        offset = int(request.query.get("offset", 0))
        if offset:
            if self.ticket != (profile, request.headers.get("X-Comfy-Upload"), offset):
                return web.json_response({"error": "expired"}, status=410)
            self.expiry.cancel()
            archive = self.archive
            self.archive = self.ticket = None
        else:
            self.discard()
            archive = tempfile.TemporaryFile()
        try:
            async for chunk in request.content.iter_chunked(backup.CHUNK):
                if archive.tell() + len(chunk) > backup.MAX_BYTES + 1024**3:
                    raise backup.BackupError("invalid")
                await asyncio.to_thread(archive.write, chunk)
            ticket = secrets.token_urlsafe(32)
            if request.query.get("more") == "1":
                if archive.tell() <= offset:
                    raise backup.BackupError("invalid")
                result = web.json_response({"upload": ticket}, status=202)
                self.ticket = (profile, ticket, archive.tell())
            else:
                entries = await asyncio.to_thread(backup.inspect_backup, archive, groups)
                result = web.json_response({"ticket": ticket, "entries": entries})
                self.ticket = (profile, ticket, 0)
            self.archive = archive
            self.expiry = asyncio.get_running_loop().call_later(900, self.discard)
            return result
        finally:
            if archive is not self.archive:
                archive.close()

    async def restore(self, request, profile, groups):
        body = await request.json()
        if not isinstance(body, dict):
            raise backup.BackupError("invalid")
        if self.ticket != (profile, body.get("ticket"), 0):
            return web.json_response({"error": "expired"}, status=410)
        ids = body.get("ids")
        if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids) or len(set(ids)) != len(ids):
            raise backup.BackupError("invalid")
        if self.writers or self.queue.get_tasks_remaining():
            return web.json_response({"error": "busy"}, status=409)

        self.saving = True
        self.expiry.cancel()
        self.assets.pause_background_scan()
        try:
            await asyncio.to_thread(backup.restore_backup, self.archive, groups, set(ids))
        finally:
            self.expiry = asyncio.get_running_loop().call_later(900, self.discard)
            self.assets.resume_background_scan()
        self.discard()
        return web.json_response({"ok": True})
