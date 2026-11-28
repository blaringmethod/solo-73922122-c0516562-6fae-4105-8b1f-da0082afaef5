"""SQLite persistence and transactional domain operations."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

from .models import CopySubmission, ModelDeclaration
from .resolver import (
    Resolution,
    resolve_language,
    unresolved_languages,
)
from .resume import generate_resume_code, unconfirmed_parameter_gaps

SCHEMA = """
CREATE TABLE IF NOT EXISTS models (
    key                TEXT PRIMARY KEY,
    name               TEXT NOT NULL,
    required_languages TEXT NOT NULL,
    page_params        TEXT NOT NULL,
    enabled            INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    enabled_at         TEXT
);

CREATE TABLE IF NOT EXISTS releases (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    note           TEXT,
    pages          TEXT NOT NULL,
    fallback_order TEXT NOT NULL,
    copy           TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('draft', 'published')),
    active         INTEGER NOT NULL DEFAULT 0 CHECK (active IN (0, 1)),
    created_at     TEXT NOT NULL,
    published_at   TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS releases_one_active
    ON releases(active) WHERE active = 1;

CREATE TABLE IF NOT EXISTS sessions (
    code               TEXT PRIMARY KEY,
    release_id         INTEGER NOT NULL,
    requested_language TEXT NOT NULL,
    language           TEXT NOT NULL,
    fallback_used      INTEGER NOT NULL CHECK (fallback_used IN (0, 1)),
    origin_terminal    TEXT NOT NULL,
    origin_model       TEXT NOT NULL,
    current_terminal   TEXT NOT NULL,
    current_model      TEXT NOT NULL,
    resumed            INTEGER NOT NULL DEFAULT 0 CHECK (resumed IN (0, 1)),
    created_at         TEXT NOT NULL,
    resumed_at         TEXT,
    updated_at         TEXT NOT NULL,
    FOREIGN KEY (release_id) REFERENCES releases(id)
);

CREATE TABLE IF NOT EXISTS session_confirmations (
    code         TEXT NOT NULL,
    page         TEXT NOT NULL,
    terminal_id  TEXT NOT NULL,
    model        TEXT NOT NULL,
    page_index   INTEGER NOT NULL,
    confirmed_at TEXT NOT NULL,
    PRIMARY KEY (code, page),
    FOREIGN KEY (code) REFERENCES sessions(code) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS session_confirmations_order
    ON session_confirmations(code, page_index);
"""


class NotFound(LookupError):
    """The requested model or release does not exist."""


class Conflict(RuntimeError):
    """A state change would break the serving guarantee."""

    def __init__(
        self,
        message: str,
        details: dict[str, Any] | None = None,
        *,
        code: str = "conflict",
    ):
        super().__init__(message)
        self.details = details or {}
        self.code = code


class Unserviceable(Conflict):
    """Copy cannot serve one or more languages of a model."""

    def __init__(self, message: str, details: dict[str, Any]):
        super().__init__(message, details, code="unserviceable")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


@dataclass(frozen=True)
class ModelRecord:
    key: str
    name: str
    required_languages: tuple[str, ...]
    page_params: dict[str, tuple[str, ...]]
    enabled: bool
    created_at: str
    updated_at: str
    enabled_at: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "required_languages": list(self.required_languages),
            "page_params": {
                page: list(params) for page, params in self.page_params.items()
            },
            "enabled": self.enabled,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "enabled_at": self.enabled_at,
        }


@dataclass(frozen=True)
class ReleaseRecord:
    id: int
    note: str | None
    pages: tuple[str, ...]
    fallback_order: dict[str, tuple[str, ...]]
    copy: dict[str, dict[str, str]]
    status: str
    active: bool
    created_at: str
    published_at: str | None

    def as_dict(self, *, include_copy: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "note": self.note,
            "pages": list(self.pages),
            "fallback_order": {
                lang: list(candidates)
                for lang, candidates in self.fallback_order.items()
            },
            "status": self.status,
            "active": self.active,
            "created_at": self.created_at,
            "published_at": self.published_at,
        }
        if include_copy:
            data["copy"] = self.copy
        return data


@dataclass(frozen=True)
class SessionRecord:
    """A visitor's in-progress workflow, keyed by the resume code.

    The release and the resolved language are fixed when the session starts:
    a takeover on another machine keeps serving the same copy in the same
    language, even if the active release changes in the meantime.
    """

    code: str
    release_id: int
    requested_language: str
    language: str
    fallback_used: bool
    origin_terminal: str
    origin_model: str
    current_terminal: str
    current_model: str
    resumed: bool
    created_at: str
    resumed_at: str | None
    updated_at: str


class Store:
    """File-backed SQLite store.

    Every operation runs under a process-wide lock *and* an immediate SQLite
    transaction, so validation and the write it guards are one atomic step
    across threads and processes.  This is what keeps the invariant "every
    enabled model's required languages are servable by the active release"
    true under concurrent enable/publish calls.
    """

    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._memory_conn: sqlite3.Connection | None = None
        if self.path == ":memory:":
            # Every connection to ":memory:" is a distinct database, so the
            # in-memory mode shares a single connection guarded by the lock.
            self._memory_conn = self._open_connection()
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            if self._memory_conn is not None:
                self._memory_conn.close()
                self._memory_conn = None

    # ------------------------------------------------------------------ infra
    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.path, timeout=30, isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self._memory_conn is not None:
            yield self._memory_conn
            return
        conn = self._open_connection()
        try:
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            if self.path != ":memory:":
                conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._connect() as conn:
            if self._memory_conn is None:
                conn.execute("BEGIN IMMEDIATE")
            else:
                conn.execute("BEGIN")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    @contextmanager
    def _snapshot(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN")
            try:
                yield conn
            finally:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")

    # ------------------------------------------------------------------ models
    def _model_from_row(self, row: sqlite3.Row) -> ModelRecord:
        page_params = json.loads(row["page_params"])
        return ModelRecord(
            key=row["key"],
            name=row["name"],
            required_languages=tuple(json.loads(row["required_languages"])),
            page_params={
                page: tuple(params) for page, params in page_params.items()
            },
            enabled=bool(row["enabled"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            enabled_at=row["enabled_at"],
        )

    def _release_from_row(self, row: sqlite3.Row) -> ReleaseRecord:
        fallback = json.loads(row["fallback_order"])
        return ReleaseRecord(
            id=row["id"],
            note=row["note"],
            pages=tuple(json.loads(row["pages"])),
            fallback_order={
                lang: tuple(candidates) for lang, candidates in fallback.items()
            },
            copy=json.loads(row["copy"]),
            status=row["status"],
            active=bool(row["active"]),
            created_at=row["created_at"],
            published_at=row["published_at"],
        )

    def _get_model(self, conn: sqlite3.Connection, key: str) -> ModelRecord:
        row = conn.execute(
            "SELECT * FROM models WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            raise NotFound(f"model {key!r} not found")
        return self._model_from_row(row)

    def list_models(self) -> list[ModelRecord]:
        with self._snapshot() as conn:
            rows = conn.execute("SELECT * FROM models ORDER BY key").fetchall()
        return [self._model_from_row(row) for row in rows]

    def get_model(self, key: str) -> ModelRecord:
        with self._snapshot() as conn:
            return self._get_model(conn, key)

    def upsert_model(
        self, declaration: ModelDeclaration
    ) -> tuple[ModelRecord, bool]:
        """Create or replace a declaration without breaking an enabled model.

        Returns ``(record, created)``.  Replacing an *enabled* model is only
        allowed if the active release still serves every declared language
        with the new page/parameter contract; otherwise nothing changes.
        """
        payload = declaration.model_dump()
        languages_json = _dumps(payload["required_languages"])
        params_json = _dumps(payload["page_params"])
        with self._transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM models WHERE key = ?", (declaration.key,)
            ).fetchone()
            now = _now()
            if existing is None:
                conn.execute(
                    """INSERT INTO models
                       (key, name, required_languages, page_params, enabled,
                        created_at, updated_at, enabled_at)
                       VALUES (?, ?, ?, ?, 0, ?, ?, NULL)""",
                    (declaration.key, declaration.name, languages_json,
                     params_json, now, now),
                )
                record = self._get_model(conn, declaration.key)
                return record, True

            current = self._model_from_row(existing)
            if current.enabled:
                active = self._active_release(conn)
                if active is None:
                    failures = [
                        {
                            "requested_language": language,
                            "language": None,
                            "fallback_used": False,
                            "candidates": [],
                            "reason": "当前没有生效的发布版",
                        }
                        for language in declaration.required_languages
                    ]
                    raise Unserviceable(
                        f"机型 {declaration.key} 已启用，但当前没有生效的发布版，"
                        "无法按新申报校验文案；请先发布文案或停用机型",
                        {"model": declaration.key, "languages": failures},
                    )
                self._assert_model_servable(
                    languages=declaration.required_languages,
                    page_params=declaration.page_params,
                    release=active,
                    model_key=declaration.key,
                    context="修改已启用机型的申报",
                )
            conn.execute(
                """UPDATE models
                   SET name = ?, required_languages = ?, page_params = ?,
                       updated_at = ?
                   WHERE key = ?""",
                (declaration.name, languages_json, params_json, now,
                 declaration.key),
            )
            record = self._get_model(conn, declaration.key)
            return record, False

    def delete_model(self, key: str) -> None:
        with self._transaction() as conn:
            record = self._get_model(conn, key)
            if record.enabled:
                raise Conflict(
                    f"机型 {key} 仍在启用中，请先停用再删除",
                    {"model": key},
                )
            conn.execute("DELETE FROM models WHERE key = ?", (key,))

    # ---------------------------------------------------------------- releases
    def _get_release(self, conn: sqlite3.Connection, release_id: int) -> ReleaseRecord:
        row = conn.execute(
            "SELECT * FROM releases WHERE id = ?", (release_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"release {release_id} not found")
        return self._release_from_row(row)

    def _active_release(self, conn: sqlite3.Connection) -> ReleaseRecord | None:
        row = conn.execute(
            "SELECT * FROM releases WHERE active = 1"
        ).fetchone()
        return None if row is None else self._release_from_row(row)

    def active_release(self) -> ReleaseRecord | None:
        with self._snapshot() as conn:
            return self._active_release(conn)

    def list_releases(self) -> list[ReleaseRecord]:
        with self._snapshot() as conn:
            rows = conn.execute("SELECT * FROM releases ORDER BY id").fetchall()
        return [self._release_from_row(row) for row in rows]

    def get_release(self, release_id: int) -> ReleaseRecord:
        with self._snapshot() as conn:
            return self._get_release(conn, release_id)

    def create_release(self, submission: CopySubmission) -> tuple[ReleaseRecord, dict]:
        payload = submission.model_dump()
        with self._transaction() as conn:
            cursor = conn.execute(
                """INSERT INTO releases
                   (note, pages, fallback_order, copy, status, active,
                    created_at, published_at)
                   VALUES (?, ?, ?, ?, 'draft', 0, ?, NULL)""",
                (
                    payload["note"],
                    _dumps(payload["pages"]),
                    _dumps(payload["fallback_order"]),
                    _dumps(payload["copy_text"]),
                    _now(),
                ),
            )
            release = self._get_release(conn, int(cursor.lastrowid))
            preview = self.draft_preview(conn, release)
        return release, preview

    def update_release(
        self, release_id: int, submission: CopySubmission
    ) -> tuple[ReleaseRecord, dict]:
        payload = submission.model_dump()
        with self._transaction() as conn:
            release = self._get_release(conn, release_id)
            if release.status != "draft":
                raise Conflict(
                    f"发布版 {release_id} 已发布，不能修改；请新建一份草稿",
                    {"release": release_id},
                )
            conn.execute(
                """UPDATE releases
                   SET note = ?, pages = ?, fallback_order = ?, copy = ?
                   WHERE id = ?""",
                (
                    payload["note"],
                    _dumps(payload["pages"]),
                    _dumps(payload["fallback_order"]),
                    _dumps(payload["copy_text"]),
                    release_id,
                ),
            )
            release = self._get_release(conn, release_id)
            preview = self.draft_preview(conn, release)
        return release, preview

    # ----------------------------------------------------------------- preview
    def draft_preview(
        self, conn: sqlite3.Connection, release: ReleaseRecord
    ) -> dict[str, Any]:
        models = [
            self._model_from_row(row)
            for row in conn.execute("SELECT * FROM models ORDER BY key").fetchall()
        ]
        return self._preview_models(release, models)

    def _preview_models(
        self, release: ReleaseRecord, models: Sequence[ModelRecord]
    ) -> dict[str, Any]:
        entries: list[dict[str, Any]] = []
        for model in models:
            resolutions = [
                resolve_language(
                    pages=release.pages,
                    copy=release.copy,
                    fallback_order=release.fallback_order,
                    page_params=model.page_params,
                    target_language=language,
                )
                for language in model.required_languages
            ]
            failures = [r for r in resolutions if r.resolved_language is None]
            entries.append(
                {
                    "model": model.key,
                    "enabled": model.enabled,
                    "servable": not failures,
                    "languages": [r.as_dict() for r in resolutions],
                    "unserviceable_languages": [
                        r.target_language for r in failures
                    ],
                }
            )
        return {
            "servable_for_all_models": all(e["servable"] for e in entries),
            "servable_for_all_enabled_models": all(
                e["servable"] for e in entries if e["enabled"]
            ),
            "models": entries,
        }

    def preview_submission(self, submission: CopySubmission) -> dict[str, Any]:
        release = ReleaseRecord(
            id=0,
            note=submission.note,
            pages=tuple(submission.pages),
            fallback_order={
                lang: tuple(candidates)
                for lang, candidates in submission.fallback_order.items()
            },
            copy=submission.copy_text,
            status="draft",
            active=False,
            created_at="",
            published_at=None,
        )
        with self._snapshot() as conn:
            models = [
                self._model_from_row(row)
                for row in conn.execute(
                    "SELECT * FROM models ORDER BY key"
                ).fetchall()
            ]
        return self._preview_models(release, models)

    # ----------------------------------------------------------------- publish
    def _assert_model_servable(
        self,
        *,
        languages: Sequence[str],
        page_params: dict[str, Sequence[str]],
        release: ReleaseRecord,
        model_key: str,
        context: str,
    ) -> None:
        failures = unresolved_languages(
            languages=languages,
            pages=release.pages,
            copy=release.copy,
            fallback_order=release.fallback_order,
            page_params=page_params,
        )
        if failures:
            raise Unserviceable(
                f"{context}：发布版 {release.id} 不能服务机型 {model_key} 的 "
                + "、".join(r.target_language for r in failures),
                {
                    "model": model_key,
                    "release": release.id,
                    "languages": [self._failure_payload(r) for r in failures],
                },
            )

    def _failure_payload(self, resolution: Resolution) -> dict[str, Any]:
        return {
            **resolution.as_dict(),
            "reason": "候补链中没有各页齐全且占位符可填的语种",
        }

    def publish_release(self, release_id: int) -> ReleaseRecord:
        with self._transaction() as conn:
            release = self._get_release(conn, release_id)
            if release.status != "draft":
                raise Conflict(
                    f"发布版 {release_id} 不是草稿（当前 {release.status}）",
                    {"release": release_id},
                )
            return self._activate_checked(conn, release, reverted=False)

    def rollback_to(self, release_id: int) -> ReleaseRecord:
        """Re-activate an earlier published release.

        Used when a recently published revision must be withdrawn.  The same
        all-enabled-models check applies, so a rollback can never strand a
        model that was enabled in the meantime.
        """
        with self._transaction() as conn:
            release = self._get_release(conn, release_id)
            if release.status != "published":
                raise Conflict(
                    f"发布版 {release_id} 尚未发布（当前 {release.status}），"
                    "不能作为退回目标",
                    {"release": release_id},
                )
            if release.active:
                raise Conflict(
                    f"发布版 {release_id} 已经是当前生效版本",
                    {"release": release_id},
                )
            return self._activate_checked(conn, release, reverted=True)

    def _activate_checked(
        self, conn: sqlite3.Connection, release: ReleaseRecord, *, reverted: bool
    ) -> ReleaseRecord:
        models = [
            self._model_from_row(row)
            for row in conn.execute(
                "SELECT * FROM models WHERE enabled = 1 ORDER BY key"
            ).fetchall()
        ]
        blocked: list[dict[str, Any]] = []
        for model in models:
            failures = unresolved_languages(
                languages=model.required_languages,
                pages=release.pages,
                copy=release.copy,
                fallback_order=release.fallback_order,
                page_params=model.page_params,
            )
            if failures:
                blocked.append(
                    {
                        "model": model.key,
                        "languages": [
                            self._failure_payload(r) for r in failures
                        ],
                        "unserviceable_languages": [
                            r.target_language for r in failures
                        ],
                    }
                )
        if blocked:
            action = "退回" if reverted else "发布"
            raise Unserviceable(
                f"{action}被拒绝：发布版 {release.id} 不能服务已启用机型的语种 "
                + "；".join(
                    f"{item['model']}: {', '.join(item['unserviceable_languages'])}"
                    for item in blocked
                ),
                {
                    "release": release.id,
                    "blocked_models": blocked,
                    "reverted": reverted,
                },
            )
        now = _now()
        conn.execute("UPDATE releases SET active = 0 WHERE active = 1")
        conn.execute(
            """UPDATE releases
               SET status = 'published', active = 1,
                   published_at = COALESCE(published_at, ?)
               WHERE id = ?""",
            (now, release.id),
        )
        return self._get_release(conn, release.id)

    # ------------------------------------------------------------------ enable
    def enable_model(self, key: str) -> tuple[ModelRecord, dict[str, Any]]:
        """Enable a model only if the active release serves all its languages."""
        with self._transaction() as conn:
            model = self._get_model(conn, key)
            release = self._active_release(conn)
            if release is None:
                raise Unserviceable(
                    f"机型 {key} 无法启用：当前没有生效的发布版，"
                    "所有语种都无法服务",
                    {
                        "model": key,
                        "active_release": None,
                        "languages": [
                            {
                                "requested_language": language,
                                "language": None,
                                "fallback_used": False,
                                "candidates": [],
                                "reason": "当前没有生效的发布版",
                            }
                            for language in model.required_languages
                        ],
                    },
                )
            self._assert_model_servable(
                languages=model.required_languages,
                page_params=model.page_params,
                release=release,
                model_key=key,
                context="启用机型被拒绝",
            )
            now = _now()
            if not model.enabled:
                conn.execute(
                    """UPDATE models
                       SET enabled = 1, enabled_at = ?, updated_at = ?
                       WHERE key = ?""",
                    (now, now, key),
                )
            updated = self._get_model(conn, key)
            resolutions = [
                resolve_language(
                    pages=release.pages,
                    copy=release.copy,
                    fallback_order=release.fallback_order,
                    page_params=updated.page_params,
                    target_language=language,
                )
                for language in updated.required_languages
            ]
        return updated, {
            "release": release.id,
            "languages": [r.as_dict() for r in resolutions],
        }

    def disable_model(self, key: str) -> ModelRecord:
        with self._transaction() as conn:
            self._get_model(conn, key)
            now = _now()
            conn.execute(
                """UPDATE models
                   SET enabled = 0, enabled_at = NULL, updated_at = ?
                   WHERE key = ?""",
                (now, key),
            )
            return self._get_model(conn, key)

    # ---------------------------------------------------------------- terminal
    def _terminal_context(
        self, conn: sqlite3.Connection, key: str, target_language: str
    ) -> tuple[ModelRecord, ReleaseRecord, Resolution]:
        """Apply the original serving rules for a model taking copy."""
        model = self._get_model(conn, key)
        if not model.enabled:
            raise Conflict(
                f"机型 {key} 未启用，无法提供文案",
                {"model": key},
            )
        release = self._active_release(conn)
        if release is None:
            raise Conflict(
                "当前没有生效的发布版，无法提供文案",
                {"model": key},
            )
        if target_language not in model.required_languages:
            raise Conflict(
                f"机型 {key} 申报支持的语种为 "
                + "、".join(model.required_languages)
                + f"，不支持 {target_language}",
                {
                    "model": key,
                    "supported_languages": list(model.required_languages),
                },
            )
        resolution = resolve_language(
            pages=release.pages,
            copy=release.copy,
            fallback_order=release.fallback_order,
            page_params=model.page_params,
            target_language=target_language,
        )
        if resolution.resolved_language is None:
            raise Unserviceable(
                f"机型 {key} 的 {target_language} 当前无可用文案",
                {
                    "model": key,
                    "release": release.id,
                    "languages": [self._failure_payload(resolution)],
                },
            )
        return model, release, resolution

    def _all_pages(
        self, release: ReleaseRecord, language: str
    ) -> list[dict[str, Any]]:
        return [
            {
                "page": page,
                "index": index,
                "text": release.copy[page][language],
            }
            for index, page in enumerate(release.pages, start=1)
        ]

    def kiosk_copy(self, key: str, target_language: str) -> dict[str, Any]:
        with self._snapshot() as conn:
            model, release, resolution = self._terminal_context(
                conn, key, target_language
            )
            language = resolution.resolved_language
            return {
                "model": model.key,
                "model_name": model.name,
                "release": release.id,
                "requested_language": target_language,
                "language": language,
                "fallback_used": resolution.fallback_used,
                "pages": self._all_pages(release, language),
            }

    # ---------------------------------------------------------------- sessions
    def _get_session(
        self, conn: sqlite3.Connection, code: str
    ) -> SessionRecord:
        row = conn.execute(
            "SELECT * FROM sessions WHERE code = ?", (code,)
        ).fetchone()
        if row is None:
            raise NotFound(f"续办码 {code!r} 不存在或已失效")
        return self._session_from_row(row)

    def _confirmed_pages(
        self, conn: sqlite3.Connection, code: str
    ) -> list[sqlite3.Row]:
        return conn.execute(
            """SELECT * FROM session_confirmations
               WHERE code = ? ORDER BY page_index""",
            (code,),
        ).fetchall()

    def _session_from_row(self, row: sqlite3.Row) -> SessionRecord:
        return SessionRecord(
            code=row["code"],
            release_id=row["release_id"],
            requested_language=row["requested_language"],
            language=row["language"],
            fallback_used=bool(row["fallback_used"]),
            origin_terminal=row["origin_terminal"],
            origin_model=row["origin_model"],
            current_terminal=row["current_terminal"],
            current_model=row["current_model"],
            resumed=bool(row["resumed"]),
            created_at=row["created_at"],
            resumed_at=row["resumed_at"],
            updated_at=row["updated_at"],
        )

    def _session_payload(
        self, conn: sqlite3.Connection, session: SessionRecord
    ) -> dict[str, Any]:
        """Public session view: the resume code, progress, and remaining copy."""
        payload = self._session_state(conn, session)
        payload["code"] = session.code
        return payload

    def _session_state(
        self, conn: sqlite3.Connection, session: SessionRecord
    ) -> dict[str, Any]:
        """Session details without the code itself (safe inside error details)."""
        release = self._get_release(conn, session.release_id)
        confirmed = self._confirmed_pages(conn, session.code)
        confirmed_ids = [row["page"] for row in confirmed]
        confirmed_set = set(confirmed_ids)
        pages = self._all_pages(release, session.language)
        remaining = [page for page in pages if page["page"] not in confirmed_set]
        return {
            "release": session.release_id,
            "requested_language": session.requested_language,
            "language": session.language,
            "fallback_used": session.fallback_used,
            "origin_terminal": session.origin_terminal,
            "origin_model": session.origin_model,
            "terminal_id": session.current_terminal,
            "model": session.current_model,
            "resumed": session.resumed,
            "resumed_at": session.resumed_at,
            "created_at": session.created_at,
            "confirmed_pages": confirmed_ids,
            "next_page": remaining[0]["page"] if remaining else None,
            "resume_from": remaining[0]["index"] if remaining else None,
            "completed": not remaining,
            "pages": pages,
            "remaining_pages": remaining,
        }

    def _new_resume_code(self, conn: sqlite3.Connection) -> str:
        while True:
            code = generate_resume_code()
            exists = conn.execute(
                "SELECT 1 FROM sessions WHERE code = ?", (code,)
            ).fetchone()
            if exists is None:
                return code

    def start_session(
        self, *, terminal_id: str, model_key: str, target_language: str
    ) -> dict[str, Any]:
        """Start a workflow: full copy by the original rules, plus a resume code.

        The session pins the active release id and the resolved language, so a
        later takeover keeps serving exactly that version and language.
        """
        with self._transaction() as conn:
            model, release, resolution = self._terminal_context(
                conn, model_key, target_language
            )
            code = self._new_resume_code(conn)
            now = _now()
            conn.execute(
                """INSERT INTO sessions
                   (code, release_id, requested_language, language,
                    fallback_used, origin_terminal, origin_model,
                    current_terminal, current_model, resumed, created_at,
                    resumed_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, ?)""",
                (
                    code,
                    release.id,
                    target_language,
                    resolution.resolved_language,
                    int(resolution.fallback_used),
                    terminal_id,
                    model.key,
                    terminal_id,
                    model.key,
                    now,
                    now,
                ),
            )
            session = self._get_session(conn, code)
            payload = self._session_payload(conn, session)
            payload.update(
                {
                    "model_name": model.name,
                    "started": True,
                }
            )
            return payload

    def get_session(self, code: str) -> dict[str, Any]:
        with self._snapshot() as conn:
            session = self._get_session(conn, code)
            return self._session_payload(conn, session)

    def confirm_page(
        self, *, code: str, terminal_id: str, page: str
    ) -> dict[str, Any]:
        """Record one page as confirmed, in release page order.

        Re-sending a page that is already confirmed records nothing new.
        Only the terminal that currently holds the session may confirm; once
        a takeover succeeds, the original machine's late confirmations are
        rejected.
        """
        with self._transaction() as conn:
            session = self._get_session(conn, code)
            release = self._get_release(conn, session.release_id)
            if terminal_id != session.current_terminal:
                raise Conflict(
                    f"终端 {terminal_id} 不是续办码 {code} 的当前终端"
                    f"（当前为 {session.current_terminal}），确认未记录",
                    {
                        "resume_code": code,
                        "terminal_id": terminal_id,
                        "current_terminal": session.current_terminal,
                    },
                    code="stale_terminal",
                )
            if page not in release.pages:
                raise Conflict(
                    f"页 {page!r} 不在发布版 {release.id} 的办事流程中",
                    {"resume_code": code, "page": page, "pages": list(release.pages)},
                    code="unknown_page",
                )
            confirmed = self._confirmed_pages(conn, code)
            confirmed_ids = {row["page"] for row in confirmed}
            if page in confirmed_ids:
                payload = self._session_payload(conn, session)
                payload.update(
                    {"confirmed_page": page, "duplicate": True, "recorded": False}
                )
                return payload
            expected = next(
                (name for name in release.pages if name not in confirmed_ids),
                None,
            )
            if page != expected:
                raise Conflict(
                    f"确认顺序不符：续办码 {code} 的下一页应为 {expected!r}，"
                    f"收到 {page!r}",
                    {
                        "resume_code": code,
                        "expected_page": expected,
                        "page": page,
                        "confirmed_pages": sorted(
                            confirmed_ids,
                            key=release.pages.index,
                        ),
                    },
                    code="out_of_order",
                )
            index = release.pages.index(page) + 1
            conn.execute(
                """INSERT INTO session_confirmations
                   (code, page, terminal_id, model, page_index, confirmed_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    code,
                    page,
                    terminal_id,
                    session.current_model,
                    index,
                    _now(),
                ),
            )
            payload = self._session_payload(conn, session)
            payload.update(
                {"confirmed_page": page, "duplicate": False, "recorded": True}
            )
            return payload

    def resume_session(
        self, *, code: str, terminal_id: str, model_key: str
    ) -> dict[str, Any]:
        """Move a session to another terminal, at most once.

        The decision uses the progress confirmed *now* and the takeover
        model's declaration.  Nothing changes unless every check passes, so a
        failed attempt leaves the original machine working and the code valid.
        A successful takeover makes this terminal the only one that may
        confirm; the same terminal may scan the code again to fetch the
        remaining pages.
        """
        with self._transaction() as conn:
            session = self._get_session(conn, code)
            release = self._get_release(conn, session.release_id)
            model = self._get_model(conn, model_key)

            if session.resumed:
                if (
                    terminal_id == session.current_terminal
                    and model_key == session.current_model
                ):
                    payload = self._session_payload(conn, session)
                    payload.update(
                        {"taken_over": False, "already_taken_over": True}
                    )
                    return payload
                raise Conflict(
                    f"续办码 {code} 已在终端 {session.current_terminal} 接手，"
                    "每个续办码只允许换机一次",
                    {
                        "resume_code": code,
                        "current_terminal": session.current_terminal,
                        "current_model": session.current_model,
                        "terminal_id": terminal_id,
                        "model": model_key,
                    },
                    code="already_resumed",
                )

            if (
                terminal_id == session.current_terminal
                and model_key == session.current_model
            ):
                # Scanning the code on the machine that already holds the
                # session is not a machine switch, so it does not consume the
                # one takeover; it just returns the remaining pages.
                payload = self._session_payload(conn, session)
                payload.update(
                    {
                        "taken_over": False,
                        "already_taken_over": False,
                        "same_terminal": True,
                    }
                )
                return payload

            if not model.enabled:
                raise Conflict(
                    f"接手机型 {model_key} 未启用，不能接手续办码 {code}",
                    {
                        "resume_code": code,
                        "model": model_key,
                        "reason": f"机型 {model_key} 未启用",
                    },
                    code="model_disabled",
                )

            if session.language not in model.required_languages:
                raise Conflict(
                    f"接手机型 {model_key} 申报支持的语种为 "
                    + "、".join(model.required_languages)
                    + f"，不能接手使用 {session.language} 的续办码 {code}",
                    {
                        "resume_code": code,
                        "model": model_key,
                        "language": session.language,
                        "supported_languages": list(model.required_languages),
                    },
                    code="language_unsupported",
                )

            confirmed = self._confirmed_pages(conn, code)
            gaps = unconfirmed_parameter_gaps(
                pages=release.pages,
                copy=release.copy,
                language=session.language,
                page_params=model.page_params,
                confirmed_pages=[row["page"] for row in confirmed],
            )
            if gaps:
                raise Conflict(
                    f"接手机型 {model_key} 无法填齐续办码 {code} 未确认页的占位符",
                    {
                        "resume_code": code,
                        "model": model_key,
                        "release": release.id,
                        "language": session.language,
                        "pages": gaps,
                        "missing_parameters": sorted(
                            {
                                name
                                for gap in gaps
                                for name in gap["missing_parameters"]
                            }
                        ),
                    },
                    code="missing_parameters",
                )

            now = _now()
            # ``BEGIN IMMEDIATE`` (plus the process-wide lock) serialises this
            # whole read-check-write, so two terminals scanning the same code
            # at once cannot both pass the checks above.
            cursor = conn.execute(
                """UPDATE sessions
                   SET current_terminal = ?, current_model = ?, resumed = 1,
                       resumed_at = ?, updated_at = ?
                   WHERE code = ? AND resumed = 0""",
                (terminal_id, model.key, now, now, code),
            )
            if cursor.rowcount != 1:  # defensive; the write lock serialises us
                raise Conflict(
                    f"续办码 {code} 已被另一台终端接手",
                    {"resume_code": code, "terminal_id": terminal_id},
                    code="already_resumed",
                )
            session = self._get_session(conn, code)
            payload = self._session_payload(conn, session)
            payload.update(
                {
                    "taken_over": True,
                    "already_taken_over": False,
                    "model_name": model.name,
                }
            )
            return payload
