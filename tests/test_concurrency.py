"""Concurrency: enabling and publishing must preserve the serving invariant.

Each thread owns its own ``Store`` instance so that the in-process lock does
*not* serialise the work; mutual exclusion has to come from SQLite's
``BEGIN IMMEDIATE`` across connections, which is also what protects multiple
container replicas.
"""

from __future__ import annotations

import multiprocessing as mp
import sqlite3
import threading
from pathlib import Path

import pytest

from app.models import CopySubmission, ModelDeclaration
from app.resolver import resolve_language
from app.store import Conflict, Store, Unserviceable


@pytest.fixture(autouse=True)
def _short_busy_timeout(monkeypatch):
    # Keep contention tests fast rather than waiting the production 30 s.
    monkeypatch.setattr(Store, "_open_connection", _open_connection_fast(Store))


def _open_connection_fast(cls):
    def opener(self):
        conn = sqlite3.connect(
            self.path, timeout=10, isolation_level=None, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        return conn

    return opener


def declaration(key: str, languages: list[str], floor: bool = True) -> ModelDeclaration:
    return ModelDeclaration(
        key=key,
        name=key,
        required_languages=languages,
        page_params={
            "welcome": ["visitor_name"],
            "visit": ["exhibit_name", *(["floor"] if floor else [])],
        },
    )


def submission(include_floor: bool = True) -> CopySubmission:
    return CopySubmission(
        pages=["welcome", "visit"],
        fallback_order={"fr": ["en"]},
        copy={
            "welcome": {
                "zh": "欢迎，{visitor_name}！",
                "en": "Welcome, {visitor_name}!",
            },
            "visit": {
                "zh": (
                    "展览：{exhibit_name}，{floor} 层。"
                    if include_floor
                    else "展览：{exhibit_name}。"
                ),
                "en": (
                    "Exhibition: {exhibit_name}, floor {floor}."
                    if include_floor
                    else "Exhibition: {exhibit_name}."
                ),
            },
        },
    )


def seed(db_path: Path) -> None:
    """Create a clean baseline: one active release and a few models."""
    store = Store(db_path)
    try:
        release, _ = store.create_release(submission())
        store.publish_release(release.id)
        for key, floor in (
            ("needs-floor", True),
            ("plain", False),
            ("other", True),
        ):
            store.upsert_model(declaration(key, ["zh", "en", "fr"], floor=floor))
    finally:
        store.close()


def assert_invariant(db_path: Path) -> None:
    store = Store(db_path)
    try:
        active = store.active_release()
        assert active is not None
        for model in store.list_models():
            if not model.enabled:
                continue
            for language in model.required_languages:
                resolution = resolve_language(
                    pages=active.pages,
                    copy=active.copy,
                    fallback_order=active.fallback_order,
                    page_params=model.page_params,
                    target_language=language,
                )
                assert resolution.resolved_language is not None, (
                    model.key,
                    language,
                    active.id,
                )
                assert store.kiosk_copy(model.key, language)["language"]
    finally:
        store.close()
    with sqlite3.connect(db_path) as conn:
        (count,) = conn.execute(
            "SELECT COUNT(*) FROM releases WHERE active = 1"
        ).fetchone()
    assert count == 1


def worker(db_path: str, action: str, target: str) -> None:
    """One work item in its own Store/connection; expected refusals are fine."""
    store = Store(db_path)
    try:
        if action == "enable":
            store.enable_model(target)
        elif action == "publish":
            store.publish_release(int(target))
        else:
            raise AssertionError(action)
    except (Unserviceable, Conflict):
        pass
    finally:
        store.close()


def test_threads_with_separate_connections_keep_invariant(tmp_path):
    db_path = tmp_path / "threads.db"
    seed(db_path)

    probe = Store(db_path)
    try:
        poor, _ = probe.create_release(submission(include_floor=False))
        rich, _ = probe.create_release(submission(include_floor=True))
    finally:
        probe.close()

    jobs = [
        ("enable", key)
        for key in ("needs-floor", "plain", "other") * 6
    ] + [("publish", poor.id), ("publish", rich.id)] * 9

    errors: list[BaseException] = []

    def run(action: str, target: str) -> None:
        try:
            worker(str(db_path), action, target)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=job) for job in jobs]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors, errors
    assert_invariant(db_path)


def test_multiprocess_enable_and_publish_keep_invariant(tmp_path):
    db_path = tmp_path / "procs.db"
    seed(db_path)

    probe = Store(db_path)
    try:
        poor, _ = probe.create_release(submission(include_floor=False))
        rich, _ = probe.create_release(submission(include_floor=True))
    finally:
        probe.close()

    jobs = [
        (str(db_path), "enable", key)
        for key in ("needs-floor", "plain", "other") * 5
    ] + [(str(db_path), "publish", str(poor.id))] * 6 + [
        (str(db_path), "publish", str(rich.id))
    ] * 6

    context = mp.get_context("forkserver")
    with context.Pool(8) as pool:
        pool.starmap(worker, jobs)

    assert_invariant(db_path)


def test_concurrent_publishes_leave_single_active(tmp_path):
    db_path = tmp_path / "publish-race.db"
    store = Store(db_path)
    try:
        releases = [store.create_release(submission())[0].id for _ in range(8)]
    finally:
        store.close()

    errors: list[BaseException] = []

    def publish(release_id: int) -> None:
        try:
            worker(str(db_path), "publish", str(release_id))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [
        threading.Thread(target=publish, args=(release_id,))
        for release_id in releases
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors, errors
    store = Store(db_path)
    try:
        assert store.active_release() is not None
    finally:
        store.close()
    with sqlite3.connect(db_path) as conn:
        (count,) = conn.execute(
            "SELECT COUNT(*) FROM releases WHERE active = 1"
        ).fetchone()
        (published,) = conn.execute(
            "SELECT COUNT(*) FROM releases WHERE status = 'published'"
        ).fetchone()
    assert count == 1
    assert published == len(releases)


def test_rollback_races_with_enable_keep_invariant(tmp_path):
    """A rollback to poorer copy racing an enable must never strand a model."""
    db_path = tmp_path / "rollback-race.db"
    store = Store(db_path)
    try:
        poorer, _ = store.create_release(submission(include_floor=False))
        store.publish_release(poorer.id)
        richer, _ = store.create_release(submission(include_floor=True))
        store.publish_release(richer.id)
        store.upsert_model(declaration("needs-floor", ["zh", "en"], floor=True))
    finally:
        store.close()

    jobs = [(str(db_path), "enable", "needs-floor")] * 4

    def rollback(_db: str) -> None:
        store = Store(_db)
        try:
            try:
                store.rollback_to(poorer.id)
            except Unserviceable:
                pass
        finally:
            store.close()

    threads = [threading.Thread(target=worker, args=job) for job in jobs]
    threads.append(threading.Thread(target=rollback, args=(str(db_path),)))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert_invariant(db_path)
