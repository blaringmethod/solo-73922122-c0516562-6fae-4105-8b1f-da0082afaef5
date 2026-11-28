"""Resume-code sessions: start, ordered confirmations, and one takeover."""

from __future__ import annotations

import threading

from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import copy_payload, model_payload, publish


def start(client, *, terminal="K-A-01", model="kiosk-a", language="zh"):
    response = client.post(
        "/api/sessions",
        json={
            "terminal_id": terminal,
            "model": model,
            "language": language,
        },
    )
    return response


def confirm(client, code, page, terminal="K-A-01"):
    return client.post(
        f"/api/sessions/{code}/confirm",
        json={"terminal_id": terminal, "page": page},
    )


def resume(client, code, *, terminal="K-B-01", model="kiosk-b"):
    return client.post(
        f"/api/sessions/{code}/resume",
        json={"terminal_id": terminal, "model": model},
    )


def seed_release(client, model=None):
    response = client.put("/api/models/kiosk-a", json=model or model_payload())
    assert response.status_code == 201, response.text
    draft = client.post("/api/releases", json=copy_payload()).json()["release"]
    assert publish(client, draft["id"]).status_code == 200
    assert client.post("/api/models/kiosk-a/enable").status_code == 200
    return draft


def add_model(client, **overrides):
    payload = model_payload(key="kiosk-b", name="B 款自助机", **overrides)
    response = client.put("/api/models/kiosk-b", json=payload)
    assert response.status_code == 201, response.text
    return payload


def test_start_returns_full_copy_and_resume_code(client):
    release = seed_release(client)
    response = start(client, language="fr")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["code"]
    assert body["release"] == release["id"]
    assert body["language"] == "en"
    assert body["requested_language"] == "fr"
    assert body["fallback_used"] is True
    assert [page["page"] for page in body["pages"]] == [
        "welcome",
        "tickets",
        "visit",
    ]
    assert body["remaining_pages"] == body["pages"]
    assert body["next_page"] == "welcome"
    assert body["confirmed_pages"] == []
    assert body["terminal_id"] == "K-A-01"
    assert body["model"] == "kiosk-a"
    # The code survives a restart of the app against the same database.
    same_code = body["code"].lower()
    again = client.get(f"/api/sessions/{same_code}")
    assert again.status_code == 200
    assert again.json()["code"] == body["code"]


def test_start_uses_the_original_serving_rules(client):
    seed_release(client)
    # Unsupported target language.
    response = start(client, language="ja")
    assert response.status_code == 409, response.text
    assert "不支持" in response.json()["detail"]
    # Unknown or disabled model.
    response = start(client, model="kiosk-b")
    assert response.status_code == 404
    client.post("/api/models/kiosk-a/disable")
    response = start(client)
    assert response.status_code == 409
    assert "未启用" in response.json()["detail"]


def test_confirmations_must_be_in_order_and_are_idempotent(client):
    seed_release(client)
    code = start(client).json()["code"]

    assert confirm(client, code, "visit").status_code == 409
    body = confirm(client, code, "visit").json()
    assert body["code"] == "out_of_order"
    assert body["expected_page"] == "welcome"

    assert confirm(client, code, "welcome").status_code == 200
    first = confirm(client, code, "welcome").json()
    assert first["duplicate"] is True
    assert first["recorded"] is False
    assert first["confirmed_pages"] == ["welcome"]
    assert first["next_page"] == "tickets"
    assert [page["page"] for page in first["remaining_pages"]] == [
        "tickets",
        "visit",
    ]

    assert confirm(client, code, "tickets").status_code == 200
    body = confirm(client, code, "visit").json()
    assert body["recorded"] is True
    assert body["completed"] is True
    assert body["confirmed_pages"] == ["welcome", "tickets", "visit"]
    assert body["remaining_pages"] == []
    assert body["next_page"] is None

    # An unknown page cannot be confirmed.
    unknown = client.post(
        f"/api/sessions/{code}/confirm",
        json={"terminal_id": "K-A-01", "page": "shop"},
    )
    assert unknown.status_code == 409
    assert unknown.json()["code"] == "unknown_page"


def test_unknown_and_malformed_codes(client):
    assert client.get("/api/sessions/ZZZZZZZZ").status_code == 404
    bad = client.get("/api/sessions/not-a-code")
    assert bad.status_code == 422, bad.text


def test_takeover_continues_with_start_version_and_language(client):
    """A session pinned to v1 keeps v1 + its language after v2 goes active."""
    v1 = seed_release(client)
    body = start(client, language="fr").json()
    code = body["code"]
    assert body["language"] == "en"

    # The old machine confirms two pages; the new machine only gets the rest.
    assert confirm(client, code, "welcome").status_code == 200
    assert confirm(client, code, "tickets").status_code == 200

    # v2 drops {floor} from the visit copy, so model B (which cannot fill
    # {floor}) can be enabled under v2.  The session stays pinned to v1.
    v2_payload = copy_payload(note="v2：visit 页不再需要楼层")
    v2_payload["copy"] = {
        **v2_payload["copy"],
        "visit": {
            "zh": "展览：{exhibit_name}，请按现场指引前往。",
            "en": "Exhibition: {exhibit_name}. Please follow the signs.",
        },
    }
    v2 = client.post("/api/releases", json=v2_payload).json()["release"]
    assert publish(client, v2["id"]).status_code == 200
    assert client.get("/api/releases/active").json()["id"] == v2["id"]

    add_model(
        client,
        required_languages=["zh", "en"],
        page_params={
            "welcome": ["visitor_name"],
            "tickets": ["visit_date", "ticket_type", "group_size"],
            "visit": ["exhibit_name"],  # cannot fill {floor}
        },
    )
    assert client.post("/api/models/kiosk-b/enable").status_code == 200

    # 'visit' is still unconfirmed, and its *pinned* v1 copy needs {floor}.
    failed = resume(client, code)
    assert failed.status_code == 409, failed.text
    failure = failed.json()
    assert failure["code"] == "missing_parameters"
    assert [gap["page"] for gap in failure["pages"]] == ["visit"]
    assert failure["pages"][0]["missing_parameters"] == ["floor"]
    assert failure["missing_parameters"] == ["floor"]

    # The original machine keeps working after a failed attempt.
    assert confirm(client, code, "visit", terminal="K-A-01").status_code == 200

    # Nothing is left unconfirmed, so the takeover check passes even though
    # model B could not fill v1's visit page.
    taken = resume(client, code)
    assert taken.status_code == 200, taken.text
    body = taken.json()
    assert body["taken_over"] is True
    assert body["resumed"] is True
    assert body["release"] == v1["id"]  # still the start release
    assert body["language"] == "en"     # still the start language
    assert body["terminal_id"] == "K-B-01"
    assert body["model"] == "kiosk-b"
    assert body["confirmed_pages"] == ["welcome", "tickets", "visit"]
    assert body["remaining_pages"] == []
    visit_page = next(p for p in body["pages"] if p["page"] == "visit")
    assert visit_page["text"] == "Exhibition: {exhibit_name} on floor {floor}."

    # Late confirmations from the old machine are refused.
    late = confirm(client, code, "visit", terminal="K-A-01")
    assert late.status_code == 409, late.text
    assert late.json()["code"] == "stale_terminal"
    assert late.json()["current_terminal"] == "K-B-01"


def test_takeover_requires_enabled_model_and_only_once(client):
    seed_release(client)
    code = start(client).json()["code"]

    add_model(client, required_languages=["zh", "en", "fr"])
    # Not enabled yet.
    disabled = resume(client, code)
    assert disabled.status_code == 409
    assert disabled.json()["code"] == "model_disabled"
    assert confirm(client, code, "welcome").status_code == 200

    client.post("/api/models/kiosk-b/enable")
    assert resume(client, code).status_code == 200

    # A second, different terminal cannot take over.
    second = resume(client, code, terminal="K-C-01", model="kiosk-b")
    assert second.status_code == 409
    assert second.json()["code"] == "already_resumed"
    assert second.json()["current_terminal"] == "K-B-01"

    # Re-scanning with the same takeover terminal just fetches the rest.
    rescan = resume(client, code, terminal="K-B-01", model="kiosk-b")
    assert rescan.status_code == 200, rescan.text
    body = rescan.json()
    assert body["already_taken_over"] is True
    assert body["taken_over"] is False
    assert [page["page"] for page in body["remaining_pages"]] == [
        "tickets",
        "visit",
    ]
    # The takeover terminal can finish the workflow.
    assert confirm(client, code, "tickets", terminal="K-B-01").status_code == 200
    assert confirm(client, code, "visit", terminal="K-B-01").status_code == 200


def test_takeover_model_is_checked_against_progress_at_that_moment(client):
    """The same takeover can flip from refused to allowed as pages confirm."""
    seed_release(client)

    # The visitor starts under v1, whose visit page needs {floor}.
    code = start(client, language="fr").json()["code"]

    # v2 later drops {floor}, so model B (which cannot fill it) can be enabled
    # while the session stays pinned to v1.
    v2_payload = copy_payload(note="v2：visit 页不再需要楼层")
    v2_payload["copy"] = {
        **v2_payload["copy"],
        "visit": {
            "zh": "展览：{exhibit_name}，请按现场指引前往。",
            "en": "Exhibition: {exhibit_name}. Please follow the signs.",
        },
    }
    v2 = client.post("/api/releases", json=v2_payload).json()["release"]
    assert publish(client, v2["id"]).status_code == 200

    add_model(
        client,
        required_languages=["zh", "en"],
        page_params={
            "welcome": ["visitor_name"],
            "tickets": ["visit_date", "ticket_type", "group_size"],
            "visit": ["exhibit_name"],  # cannot fill {floor}
        },
    )
    assert client.post("/api/models/kiosk-b/enable").status_code == 200

    refused = resume(client, code)
    assert refused.status_code == 409
    # Refusal names the pages that still need a parameter B lacks.
    assert [gap["page"] for gap in refused.json()["pages"]] == ["visit"]
    assert refused.json()["pages"][0]["missing_parameters"] == ["floor"]

    assert confirm(client, code, "welcome").status_code == 200
    assert confirm(client, code, "tickets").status_code == 200
    assert resume(client, code).status_code == 409  # visit still unconfirmed
    # With the visitor checking 'visit' on the original machine, nothing is
    # left for the takeover model to fill; the same code now takes over.
    assert confirm(client, code, "visit").status_code == 200
    assert resume(client, code).status_code == 200


def test_takeover_model_must_declare_the_session_language(client):
    seed_release(client)
    code = start(client, language="fr").json()["code"]  # resolves to en

    add_model(client, required_languages=["zh"])  # does not declare en
    client.post("/api/models/kiosk-b/enable")
    refused = resume(client, code)
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "language_unsupported"
    assert refused.json()["language"] == "en"
    assert refused.json()["supported_languages"] == ["zh"]
    # Still no takeover: the original machine can carry on.
    assert confirm(client, code, "welcome").status_code == 200


def test_rescanning_on_the_current_terminal_does_not_consume_takeover(client):
    seed_release(client)
    code = start(client).json()["code"]
    add_model(client, required_languages=["zh", "en", "fr"])
    client.post("/api/models/kiosk-b/enable")

    same = resume(client, code, terminal="K-A-01", model="kiosk-a")
    assert same.status_code == 200, same.text
    assert same.json()["same_terminal"] is True
    assert same.json()["resumed"] is False
    assert same.json()["taken_over"] is False

    # The one real takeover is still available.
    assert resume(client, code, terminal="K-B-01", model="kiosk-b").status_code == 200


def test_two_terminals_scrapping_at_once_only_one_wins(tmp_path):
    app = create_app(tmp_path / "race.db")
    with TestClient(app) as setup:
        seed_release(setup)
        add_model(setup, required_languages=["zh", "en", "fr"])
        setup.post("/api/models/kiosk-b/enable")
        code = start(setup).json()["code"]

    results: list[int] = []
    outcomes: list[dict] = []
    barrier = threading.Barrier(2)

    def attempt(terminal: str) -> None:
        # Each terminal uses its own app/Store/connection, as replicas would.
        local_app = create_app(tmp_path / "race.db")
        with TestClient(local_app) as local:
            barrier.wait()
            response = local.post(
                f"/api/sessions/{code}/resume",
                json={"terminal_id": terminal, "model": "kiosk-b"},
            )
            results.append(response.status_code)
            outcomes.append(response.json())

    threads = [
        threading.Thread(target=attempt, args=("K-B-01",)),
        threading.Thread(target=attempt, args=("K-C-01",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(results) == [200, 409], outcomes
    winner = next(o for o, status in zip(outcomes, results) if status == 200)
    loser = next(o for o, status in zip(outcomes, results) if status == 409)
    assert loser["code"] == "already_resumed"
    assert loser["current_terminal"] == winner["terminal_id"]


def test_session_survives_restart(tmp_path):
    db_path = tmp_path / "restart.db"
    with TestClient(create_app(db_path)) as first:
        release = seed_release(first)
        body = start(first, language="fr").json()
        code = body["code"]
        assert confirm(first, code, "welcome").status_code == 200
        add_model(first, required_languages=["zh", "en", "fr"])
        first.post("/api/models/kiosk-b/enable")

    with TestClient(create_app(db_path)) as second:
        progress = second.get(f"/api/sessions/{code}")
        assert progress.status_code == 200, progress.text
        assert progress.json()["confirmed_pages"] == ["welcome"]
        assert progress.json()["release"] == release["id"]
        resumed = resume(second, code)
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["resumed"] is True
        assert resumed.json()["language"] == "en"
        assert confirm(second, code, "tickets", terminal="K-B-01").status_code == 200
