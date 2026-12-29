"""Ephemeral research sessions for on-demand tender analysis.

The database keeps only the small metadata needed to find a session and
show its status. Page text, document text, chunks and embeddings live in
a file under :func:`default_root` and are removed when the session
expires or is cleaned up. A file (rather than a process-local dict) lets
the API and a separate worker serve the same session as long as they
share that directory.

Nothing in this module writes to Supabase/Postgres. Nothing here is a
permanent document store: all files are under ``var/`` by default and
are deleted by :meth:`SessionManager.cleanup_expired`.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_TTL_SECONDS = 3600
_SESSIONS_DIRNAME = "analysis_sessions"
_STAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%f%z"


class SessionExpiredError(LookupError):
    """The session existed but its inactivity window has closed."""


def utc_now() -> datetime:
    """Timezone-aware current UTC time."""
    return datetime.now(timezone.utc)


def stamp(value: datetime) -> str:
    """Stable ISO-8601 stamp shared by SQLite and Postgres rows."""
    return value.astimezone(timezone.utc).strftime(_STAMP_FORMAT)


def parse_stamp(value: str | None) -> datetime | None:
    """Parse a stamp written by :func:`stamp`, tolerating a trailing Z."""
    if not value:
        return None
    raw = str(value)
    if raw.endswith("Z"):
        raw = raw[:-1] + "+0000"
    try:
        return datetime.strptime(raw, _STAMP_FORMAT).astimezone(timezone.utc)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)


def default_root() -> Path:
    """Directory holding temporary sessions, overridable by env."""
    configured = os.environ.get("TENDERSCOUT_SESSION_DIR")
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[2] / "var" / _SESSIONS_DIRNAME


@dataclass
class SessionChunk:
    """One retrievable passage with its citation metadata."""

    document: str
    page: int
    text: str
    source_url: str | None = None
    embedding: list[float] | None = None
    section: str | None = None
    source_type: str | None = None
    field_name: str | None = None
    notice_reference: str | None = None
    official_source_url: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SessionChunk:
        embedding = data.get("embedding")
        return cls(
            document=str(data.get("document") or ""),
            page=int(data.get("page") or 1),
            text=str(data.get("text") or ""),
            source_url=data.get("source_url"),
            embedding=[float(value) for value in embedding]
            if isinstance(embedding, list)
            else None,
            section=data.get("section"),
            source_type=data.get("source_type"),
            field_name=data.get("field_name"),
            notice_reference=data.get("notice_reference"),
            official_source_url=data.get("official_source_url"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "document": self.document,
            "page": self.page,
            "text": self.text,
            "source_url": self.source_url,
            "embedding": self.embedding,
            "section": self.section,
            "source_type": self.source_type,
            "field_name": self.field_name,
            "notice_reference": self.notice_reference,
            "official_source_url": self.official_source_url,
        }


@dataclass
class ResearchSession:
    """All transient state for one tender analysis."""

    session_id: str
    opportunity_id: int
    created_at: str
    expires_at: str
    updated_at: str
    ttl_seconds: int = DEFAULT_TTL_SECONDS
    source_url: str | None = None
    page_url: str | None = None
    page_text: str | None = None
    pages: list[dict[str, Any]] = field(default_factory=list)
    documents: list[dict[str, Any]] = field(default_factory=list)
    chunks: list[SessionChunk] = field(default_factory=list)
    progress: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    temp_dir: str | None = None
    embedding_model: str | None = None

    def is_expired(self, now: datetime | None = None) -> bool:
        """True after the inactivity window, or when explicitly expired."""
        if str(self.progress.get("status") or "").lower() == "expired":
            return True
        expires = parse_stamp(self.expires_at)
        return expires is None or (now or utc_now()) >= expires

    def touch(self, *, ttl_seconds: int | None = None) -> None:
        """Extend the inactivity window after real activity."""
        now = utc_now()
        lifetime = ttl_seconds or self.ttl_seconds or DEFAULT_TTL_SECONDS
        self.updated_at = stamp(now)
        self.expires_at = stamp(now + timedelta(seconds=lifetime))

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "opportunity_id": self.opportunity_id,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "updated_at": self.updated_at,
            "ttl_seconds": self.ttl_seconds,
            "source_url": self.source_url,
            "page_url": self.page_url,
            "page_text": self.page_text,
            "pages": self.pages,
            "documents": self.documents,
            "chunks": [chunk.to_dict() for chunk in self.chunks],
            "progress": self.progress,
            "notes": self.notes,
            "tool_calls": self.tool_calls,
            "temp_dir": self.temp_dir,
            "embedding_model": self.embedding_model,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ResearchSession:
        chunks = [
            SessionChunk.from_dict(item)
            for item in (data.get("chunks") or [])
            if isinstance(item, dict)
        ]
        return cls(
            session_id=str(data.get("session_id") or ""),
            opportunity_id=int(data.get("opportunity_id") or 0),
            created_at=str(data.get("created_at") or ""),
            expires_at=str(data.get("expires_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            ttl_seconds=int(data.get("ttl_seconds") or DEFAULT_TTL_SECONDS),
            source_url=data.get("source_url"),
            page_url=data.get("page_url"),
            page_text=data.get("page_text"),
            pages=[item for item in (data.get("pages") or []) if isinstance(item, dict)],
            documents=[
                item for item in (data.get("documents") or []) if isinstance(item, dict)
            ],
            chunks=chunks,
            progress=data.get("progress")
            if isinstance(data.get("progress"), dict)
            else {},
            notes=[str(item) for item in (data.get("notes") or [])],
            tool_calls=[
                item for item in (data.get("tool_calls") or []) if isinstance(item, dict)
            ],
            temp_dir=data.get("temp_dir"),
            embedding_model=data.get("embedding_model"),
        )


class SessionManager:
    """File-backed, TTL-limited session store shared by API and worker."""

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
    ) -> None:
        self.root = Path(root) if root is not None else default_root()
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.root, 0o700)
        except OSError:  # Windows ignores POSIX mode bits
            pass
        self.ttl_seconds = max(60, int(ttl_seconds))
        self._lock = threading.RLock()

    def _path(self, session_id: str) -> Path:
        digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
        return self.root / f"{digest}.json"

    def create(
        self,
        opportunity_id: int,
        *,
        source_url: str | None = None,
        ttl_seconds: int | None = None,
    ) -> ResearchSession:
        """Create one session and its private temporary working directory."""
        lifetime = max(60, int(ttl_seconds or self.ttl_seconds))
        now = utc_now()
        session_id = uuid.uuid4().hex
        temp_dir = Path(
            tempfile.mkdtemp(prefix=f"{session_id[:8]}-", dir=str(self.root))
        )
        session = ResearchSession(
            session_id=session_id,
            opportunity_id=int(opportunity_id),
            created_at=stamp(now),
            expires_at=stamp(now + timedelta(seconds=lifetime)),
            updated_at=stamp(now),
            ttl_seconds=lifetime,
            source_url=source_url,
            temp_dir=str(temp_dir),
        )
        with self._lock:
            self._write(session)
        return session

    def _write(self, session: ResearchSession) -> None:
        path = self._path(session.session_id)
        temp_path = path.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
        path.parent.mkdir(parents=True, exist_ok=True)
        with temp_path.open("w", encoding="utf-8") as handle:
            json.dump(session.to_dict(), handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def save(self, session: ResearchSession, *, touch: bool = True) -> ResearchSession:
        """Persist a session; by default activity extends its TTL."""
        if touch:
            session.touch()
        with self._lock:
            self._write(session)
        return session

    def load(
        self,
        session_id: str | None,
        *,
        opportunity_id: int | None = None,
        touch: bool = False,
    ) -> ResearchSession | None:
        """Return an active session, or None when missing or expired."""
        if not session_id:
            return None
        path = self._path(session_id)
        with self._lock:
            if not path.exists():
                return None
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
            session = ResearchSession.from_dict(data)
            if session.session_id != session_id:
                return None
            if opportunity_id is not None and session.opportunity_id != int(opportunity_id):
                return None
            if session.is_expired():
                self._remove(session)
                return None
            if touch:
                session.touch()
                self._write(session)
            return session

    def load_strict(
        self,
        session_id: str | None,
        *,
        opportunity_id: int | None = None,
    ) -> ResearchSession:
        """Like :meth:`load`, but distinguishes an expired session."""
        if not session_id:
            raise LookupError("no research session id")
        path = self._path(session_id)
        with self._lock:
            if not path.exists():
                raise LookupError("research session not found")
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise LookupError("research session is unreadable") from exc
            session = ResearchSession.from_dict(data)
            if session.session_id != session_id:
                raise LookupError("research session id mismatch")
            if opportunity_id is not None and session.opportunity_id != int(opportunity_id):
                raise LookupError("research session belongs to another tender")
            if session.is_expired():
                self._remove(session)
                raise SessionExpiredError("research session expired")
            session.touch()
            self._write(session)
            return session

    def _remove(self, session: ResearchSession) -> None:
        path = self._path(session.session_id)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        temp_dir = session.temp_dir
        if temp_dir:
            try:
                shutil.rmtree(temp_dir, ignore_errors=True)
            except OSError:
                pass

    def delete(self, session_id: str) -> bool:
        """Delete one session and its temporary directory."""
        session = self.load(session_id)
        if session is None:
            path = self._path(session_id)
            existed = path.exists()
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return existed
        with self._lock:
            self._remove(session)
        return True

    def cleanup_expired(self, *, now: datetime | None = None) -> int:
        """Remove all expired sessions; returns the number removed."""
        moment = now or utc_now()
        removed = 0
        with self._lock:
            for path in self.root.glob("*.json"):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    removed += 1
                    continue
                session = ResearchSession.from_dict(data)
                if session.is_expired(moment):
                    self._remove(session)
                    removed += 1
        return removed


_MANAGER: SessionManager | None = None
_MANAGER_LOCK = threading.Lock()


def default_session_manager() -> SessionManager:
    """Process-wide manager built from the environment on first use."""
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            try:
                ttl = int(os.environ.get("TENDERSCOUT_SESSION_TTL_SECONDS", "3600"))
            except ValueError:
                ttl = DEFAULT_TTL_SECONDS
            _MANAGER = SessionManager(root=default_root(), ttl_seconds=ttl)
        return _MANAGER


def set_default_session_manager(manager: SessionManager | None) -> None:
    """Replace the singleton, mainly for tests and alternate deployments."""
    global _MANAGER
    with _MANAGER_LOCK:
        _MANAGER = manager
