"""Vercel Python serverless entrypoint for the TenderScout API.

``vercel dev`` / ``vercel deploy`` build a Python function from this file;
the Vercel Python runtime serves the ASGI ``app`` object.

Database selection happens here before the app is built:

* If ``DATABASE_URL`` is set, the API serves from Supabase/Postgres via
  :mod:`collector.storage_postgres` (``/search`` uses the ILIKE fallback).
* Otherwise it falls back to a bundled SQLite snapshot
  (``collector/demo/db.tenderscout`` - the 4 400+ row collection demo). The
  serverless filesystem is read-only, so the snapshot is copied to the
  writable temp dir and ``TENDERSCOUT_DB_PATH`` points at the copy.
* On preview deployments with a Vercel Blob store connected
  (``BLOB_READ_WRITE_TOKEN``), the writable SQLite database and fetched
  document files are synced to the private Blob store after mutations and
  restored on cold starts, so staged fetch and chat survive serverless
  instance restarts.
"""

import asyncio
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from urllib.parse import quote

import requests

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_COLLECTOR = os.path.join(_ROOT, "collector")
if _COLLECTOR not in sys.path:
    sys.path.insert(0, _COLLECTOR)

_TEMP = tempfile.gettempdir()
_DEMO_DB = os.path.join(_COLLECTOR, "demo", "db.tenderscout")
_DB_TARGET = os.path.join(_TEMP, "tenderscout.db")
_DOCS_DIR = os.path.join(_TEMP, "documents")

# Vercel's function filesystem is read-only except the temp directory.
# Keep runtime-written documents and analysis sessions under /tmp when
# the deployment has not set an explicit directory.
if not os.environ.get("TENDERSCOUT_DOCUMENTS_DIR"):
    os.environ["TENDERSCOUT_DOCUMENTS_DIR"] = _DOCS_DIR
if not os.environ.get("TENDERSCOUT_SESSION_DIR"):
    os.environ["TENDERSCOUT_SESSION_DIR"] = os.path.join(
        _TEMP, "analysis_sessions"
    )
_DOCS_DIR = os.environ.get("TENDERSCOUT_DOCUMENTS_DIR", _DOCS_DIR)


class _BlobSync:
    """Tiny private Vercel Blob REST client for the preview database."""

    def __init__(self, token: str) -> None:
        self.token = token
        prefix = "vercel_blob_rw_"
        if token.startswith(prefix):
            self.store_id = token[len(prefix) :].split("_", 1)[0]
        else:
            self.store_id = token.split("_")[0]
        self.api = "https://vercel.com/api/blob/"
        self.db_path = "state/tenderscout-v4.db"

    def _headers(self) -> dict[str, str]:
        return {
            "authorization": f"Bearer {self.token}",
            "x-api-version": "13",
            "x-vercel-blob-store-id": self.store_id,
            "x-api-blob-request-id": (
                f"{self.store_id}:{int(time.time() * 1000)}:tenderscout"
            ),
            "x-api-blob-request-attempt": "0",
        }

    def put(self, pathname: str, data: bytes, content_type: str) -> None:
        response = requests.put(
            self.api,
            params={"pathname": pathname},
            data=data,
            headers={
                **self._headers(),
                "x-vercel-blob-access": "private",
                "x-add-random-suffix": "0",
                "x-allow-overwrite": "1",
                "x-content-type": content_type,
                "content-type": content_type,
            },
            timeout=60,
        )
        response.raise_for_status()

    def get(self, pathname: str) -> bytes | None:
        url = (
            f"https://{self.store_id}.private.blob.vercel-storage.com/"
            f"{quote(pathname)}?cache=0"
        )
        response = requests.get(
            url,
            headers={"authorization": f"Bearer {self.token}"},
            timeout=60,
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.content


def _blob_sync() -> _BlobSync | None:
    if os.environ.get("DATABASE_URL"):
        return None
    token = (os.environ.get("BLOB_READ_WRITE_TOKEN") or "").strip()
    if not token:
        return None
    try:
        return _BlobSync(token)
    except Exception:  # noqa: BLE001 - keep the read-only fallback alive
        return None


_BLOBS = _blob_sync()

if "DATABASE_URL" not in os.environ:
    restored = False
    if _BLOBS is not None:
        try:
            payload = _BLOBS.get(_BLOBS.db_path)
            if payload:
                with open(_DB_TARGET, "wb") as handle:
                    handle.write(payload)
                restored = True
        except Exception:  # noqa: BLE001 - fall back to the bundled snapshot
            restored = False
    if not restored and os.path.exists(_DEMO_DB):
        shutil.copy2(_DEMO_DB, _DB_TARGET)
    os.environ["TENDERSCOUT_DB_PATH"] = _DB_TARGET

# Importing collector/api builds the ASGI app (module-level `app`).
from api import app as _app  # noqa: E402

_DOC_PATH_RE = re.compile(r"^/documents/(\d+)/file/?$")
_MUTATING = {"POST", "PUT", "PATCH", "DELETE"}


def _restore_document(document_id: str) -> None:
    if _BLOBS is None or not os.path.exists(_DB_TARGET):
        return
    try:
        conn = sqlite3.connect(_DB_TARGET)
        row = conn.execute(
            "SELECT storage_path FROM opportunity_documents WHERE id = ?",
            (int(document_id),),
        ).fetchone()
        conn.close()
    except Exception:  # noqa: BLE001
        return
    relative = row[0] if row else None
    if not relative:
        return
    target = os.path.join(_DOCS_DIR, relative)
    if os.path.exists(target):
        return
    try:
        payload = _BLOBS.get(f"docs/{relative}")
        if payload is None:
            return
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as handle:
            handle.write(payload)
    except Exception:  # noqa: BLE001 - the route reports a clean 404
        return


def _persist_db() -> None:
    if _BLOBS is None or not os.path.exists(_DB_TARGET):
        return
    try:
        with open(_DB_TARGET, "rb") as handle:
            _BLOBS.put(
                _BLOBS.db_path, handle.read(), "application/octet-stream"
            )
        if os.path.isdir(_DOCS_DIR):
            for root, _dirs, files in os.walk(_DOCS_DIR):
                for name in files:
                    full = os.path.join(root, name)
                    relative = os.path.relpath(full, _DOCS_DIR).replace(
                        os.sep, "/"
                    )
                    with open(full, "rb") as handle:
                        _BLOBS.put(
                            f"docs/{relative}",
                            handle.read(),
                            "application/octet-stream",
                        )
    except Exception:  # noqa: BLE001 - never fail the user's request
        return


class _ApiPrefixStrip:
    """Normalize the path FastAPI sees and persist preview state."""

    def __init__(self, application):
        self.application = application

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.application(scope, receive, send)
            return
        original_path = scope.get("path", "")
        path = original_path
        if path.startswith("/api"):
            path = path[4:] or "/"
        if scope.get("method") == "GET":
            match = _DOC_PATH_RE.match(path)
            if match:
                await asyncio.to_thread(_restore_document, match.group(1))
        if path != original_path:
            scope = dict(scope)
            scope["path"] = path
            scope["raw_path"] = path.encode("ascii", "ignore")
        else:
            scope = dict(scope)
        await self.application(scope, receive, send)
        if scope.get("method") in _MUTATING and _BLOBS is not None:
            await asyncio.to_thread(_persist_db)


app = _ApiPrefixStrip(_app)
