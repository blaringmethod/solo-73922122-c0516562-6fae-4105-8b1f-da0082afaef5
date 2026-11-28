from tests.conftest import (
    copy_payload,
    model_payload,
    publish,
    setup_release,
)


def test_full_happy_path(client):
    release = setup_release(client)
    assert release["status"] == "draft"

    response = publish(client, release["id"])
    assert response.status_code == 200, response.text
    assert response.json()["release"]["active"] is True

    response = client.post("/api/models/kiosk-a/enable")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["model"]["enabled"] is True
    # fr falls back to en; zh and en serve themselves.
    assert [item["language"] for item in body["languages"]] == ["zh", "en", "en"]

    response = client.get(
        "/api/kiosk/kiosk-a/copy", params={"language": "fr"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["language"] == "en"
    assert body["requested_language"] == "fr"
    assert body["fallback_used"] is True
    assert [page["page"] for page in body["pages"]] == [
        "welcome",
        "tickets",
        "visit",
    ]
    assert body["pages"][0]["text"] == "Welcome, {visitor_name}!"
    assert body["pages"][0]["index"] == 1

    body = client.get(
        "/api/kiosk/kiosk-a/copy", params={"language": "zh"}
    ).json()
    assert body["language"] == "zh"
    assert body["fallback_used"] is False


def test_candidate_missing_a_page_is_skipped(client):
    """The whole workflow uses one language; partial copy cannot be mixed in."""
    copy = copy_payload(
        fallback_order={"fr": ["zh", "en"]},
        copy={
            "welcome": {
                "zh": "欢迎，{visitor_name}！",
                "en": "Welcome, {visitor_name}!",
            },
            "tickets": {
                "zh": "{visit_date} {ticket_type}",
                "en": "{ticket_type} {visit_date}",
            },
            "visit": {
                "zh": "展览：{exhibit_name}",
                "en": "Exhibition: {exhibit_name}.",
            },
        },
    )
    release = setup_release(client, copy=copy)
    publish(client, release["id"])
    client.post("/api/models/kiosk-a/enable")

    body = client.get(
        "/api/kiosk/kiosk-a/copy", params={"language": "fr"}
    ).json()
    # fr has no copy at all; zh is complete, so the whole workflow is zh.
    assert body["language"] == "zh"
    assert {p["text"] for p in body["pages"]} == {
        "欢迎，{visitor_name}！",
        "{visit_date} {ticket_type}",
        "展览：{exhibit_name}",
    }


def test_placeholder_must_be_declared_for_the_same_page(client):
    """en avoids {floor} on visit; ja uses it and the model cannot supply it."""
    model = model_payload(
        required_languages=["zh", "en", "ja"],
        page_params={
            "welcome": ["visitor_name", "member_id"],
            "tickets": ["visit_date", "ticket_type", "group_size"],
            "visit": ["exhibit_name"],  # deliberately no 'floor'
        },
    )
    copy = copy_payload(
        fallback_order={},  # ja has no fallback
        copy={
            "welcome": {
                "zh": "欢迎，{visitor_name}！",
                "en": "Welcome, {visitor_name}!",
            },
            "tickets": {
                "zh": "{visit_date} 的 {ticket_type} 票，共 {group_size} 人。",
                "en": "{ticket_type} for {visit_date}, party of {group_size}.",
            },
            "visit": {
                "zh": "展览：{exhibit_name}。",
                "en": "Exhibition: {exhibit_name}.",
                "ja": "展覧会：{exhibit_name}、{floor} 階。",
            },
        },
    )
    client.put("/api/models/kiosk-a", json=model)
    release = client.post("/api/releases", json=copy).json()["release"]
    publish(client, release["id"])

    response = client.post("/api/models/kiosk-a/enable")
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == "unserviceable"
    assert body["languages"][0]["requested_language"] == "ja"
    assert [c["language"] for c in body["languages"][0]["candidates"]] == ["ja"]
    assert any(
        "floor" in problem
        for problem in body["languages"][0]["candidates"][0]["problems"]
    )
    assert client.get("/api/models/kiosk-a").json()["enabled"] is False


def test_fallback_skips_unfillable_candidate(client):
    """ja copy needs {floor}; fallback en does not, so ja falls back to en."""
    model = model_payload(
        required_languages=["zh", "en", "ja"],
        page_params={
            "welcome": ["visitor_name", "member_id"],
            "tickets": ["visit_date", "ticket_type", "group_size"],
            "visit": ["exhibit_name"],  # no floor
        },
    )
    copy = copy_payload(
        fallback_order={"ja": ["en"]},
        copy={
            **copy_payload()["copy"],
            "visit": {
                "zh": "展览：{exhibit_name}。",
                "en": "Exhibition: {exhibit_name}.",
                "ja": "展覧会：{exhibit_name}、{floor} 階。",
            },
        },
    )
    client.put("/api/models/kiosk-a", json=model)
    release = client.post("/api/releases", json=copy).json()["release"]
    publish(client, release["id"])
    response = client.post("/api/models/kiosk-a/enable")
    assert response.status_code == 200, response.text
    ja = next(
        item for item in response.json()["languages"]
        if item["requested_language"] == "ja"
    )
    assert ja["language"] == "en"
    assert ja["fallback_used"] is True
    assert [c["language"] for c in ja["candidates"]] == ["ja", "en"]
    assert ja["candidates"][0]["suitable"] is False


def test_publish_rejected_keeps_old_release_active(client):
    first = setup_release(client)
    publish(client, first["id"])
    client.post("/api/models/kiosk-a/enable")

    bad = copy_payload(
        fallback_order={},
        copy={
            "welcome": {"zh": "欢迎，{visitor_name}！"},
            "tickets": {"zh": "{visit_date} {ticket_type} {group_size}"},
            "visit": {"zh": "展览：{exhibit_name} {floor}"},
        },
    )
    response = client.post("/api/releases", json=bad)
    assert response.status_code == 201, response.text
    second = response.json()["release"]
    preview = response.json()["preview"]
    entry = preview["models"][0]
    assert entry["servable"] is False
    assert set(entry["unserviceable_languages"]) == {"en", "fr"}

    response = publish(client, second["id"])
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == "unserviceable"
    assert body["blocked_models"][0]["model"] == "kiosk-a"
    assert set(body["blocked_models"][0]["unserviceable_languages"]) == {
        "en",
        "fr",
    }
    assert "kiosk-a" in body["detail"]
    assert "en" in body["detail"]

    active = client.get("/api/releases/active").json()
    assert active["id"] == first["id"]
    assert client.get(f"/api/releases/{second['id']}").json()["status"] == "draft"
    response = client.get("/api/kiosk/kiosk-a/copy", params={"language": "en"})
    assert response.status_code == 200, response.text


def test_draft_revised_then_published_and_model_enabled(client):
    first = setup_release(client)
    publish(client, first["id"])
    assert client.post("/api/models/kiosk-a/enable").status_code == 200

    bad = copy_payload(
        pages=["welcome", "tickets", "visit"],
        fallback_order={},
        copy={
            "welcome": {"zh": "欢迎，{visitor_name}！"},
            "tickets": {"zh": "{visit_date} {ticket_type} {group_size}"},
            "visit": {"zh": "展览：{exhibit_name} {floor}"},
        },
    )
    created = client.post("/api/releases", json=bad).json()["release"]
    assert publish(client, created["id"]).status_code == 409

    base = copy_payload()
    revised = {
        **base,
        "copy": {
            **base["copy"],
            "visit": {
                "zh": "展览：{exhibit_name}，位于 {floor} 层。",
                "en": "Exhibition: {exhibit_name} on floor {floor}.",
            },
        },
    }
    response = client.put(f"/api/releases/{created['id']}", json=revised)
    assert response.status_code == 200, response.text
    assert response.json()["preview"]["servable_for_all_models"] is True
    assert publish(client, created["id"]).status_code == 200
    assert client.get("/api/models/kiosk-a").json()["enabled"] is True
    assert client.get(
        "/api/kiosk/kiosk-a/copy", params={"language": "fr"}
    ).status_code == 200


def test_published_release_is_immutable(client):
    release = setup_release(client)
    assert publish(client, release["id"]).status_code == 200
    response = client.put(
        f"/api/releases/{release['id']}", json=copy_payload(note="改稿")
    )
    assert response.status_code == 409
    assert response.json()["code"] == "conflict"


def test_kiosk_rejects_unsupported_and_disabled(client):
    release = setup_release(client)
    publish(client, release["id"])
    client.post("/api/models/kiosk-a/enable")

    response = client.get(
        "/api/kiosk/kiosk-a/copy", params={"language": "ja"}
    )
    assert response.status_code == 409
    assert "不支持" in response.json()["detail"]

    client.post("/api/models/kiosk-a/disable")
    response = client.get(
        "/api/kiosk/kiosk-a/copy", params={"language": "zh"}
    )
    assert response.status_code == 409
    assert "未启用" in response.json()["detail"]


def test_modifying_enabled_model_contract_is_rejected(client):
    release = setup_release(client)
    publish(client, release["id"])
    client.post("/api/models/kiosk-a/enable")

    incompatible = model_payload(
        page_params={
            "welcome": ["visitor_name"],
            "tickets": ["visit_date", "ticket_type", "group_size"],
            "visit": ["exhibit_name"],  # no floor
        }
    )
    response = client.put("/api/models/kiosk-a", json=incompatible)
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "unserviceable"

    current = client.get("/api/models/kiosk-a").json()
    assert current["page_params"]["visit"] == ["exhibit_name", "floor"]
    assert client.get(
        "/api/kiosk/kiosk-a/copy", params={"language": "zh"}
    ).status_code == 200


def test_deleting_enabled_model_is_rejected(client):
    release = setup_release(client)
    publish(client, release["id"])
    client.post("/api/models/kiosk-a/enable")
    assert client.delete("/api/models/kiosk-a").status_code == 409
    client.post("/api/models/kiosk-a/disable")
    assert client.delete("/api/models/kiosk-a").status_code == 204


def test_copy_validation_rejects_bad_templates_and_mismatched_pages(client):
    bad_templates = [
        "你好 {name",              # malformed
        "你好 {visitor_name:>10}",  # format spec
        "你好 {0}",                # positional
        "你好 {visitor_name.x}",    # attribute access
    ]
    for text in bad_templates:
        payload = copy_payload()
        payload["copy"]["welcome"] = {"zh": text}
        response = client.post("/api/releases", json=payload)
        assert response.status_code == 422, (text, response.text)

    payload = copy_payload()
    payload["copy"].pop("visit")
    assert client.post("/api/releases", json=payload).status_code == 422

    payload = copy_payload()
    payload["copy"]["extra"] = {"zh": "多余"}
    assert client.post("/api/releases", json=payload).status_code == 422

    payload = copy_payload()
    payload["pages"] = ["welcome", "welcome"]
    assert client.post("/api/releases", json=payload).status_code == 422


def test_rollback_restores_previous_published_release(client):
    first = setup_release(client)
    publish(client, first["id"])
    client.post("/api/models/kiosk-a/enable")

    revised = copy_payload(note="第二版：只有中文，供 fr 回退用")
    revised["copy"] = {
        page: {"zh": text["zh"]} for page, text in copy_payload()["copy"].items()
    }
    second = client.post("/api/releases", json=revised).json()["release"]
    assert publish(client, second["id"]).status_code == 200
    assert client.get("/api/releases/active").json()["id"] == second["id"]

    response = client.post(f"/api/releases/{first['id']}/rollback")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["reverted"] is True and body["release"]["id"] == first["id"]
    assert client.get("/api/releases/active").json()["id"] == first["id"]
    assert client.get(
        "/api/kiosk/kiosk-a/copy", params={"language": "fr"}
    ).json()["language"] == "en"


def test_rollback_rejected_if_it_would_strand_enabled_model(client):
    first = setup_release(client)
    publish(client, first["id"])

    # Older release only has zh copy, so it cannot serve en/fr.
    zh_only = copy_payload(fallback_order={})
    zh_only["copy"] = {
        page: {"zh": text["zh"]} for page, text in copy_payload()["copy"].items()
    }
    older = client.post("/api/releases", json=zh_only).json()["release"]
    assert publish(client, older["id"]).status_code == 200  # no model enabled yet

    second = client.post("/api/releases", json=copy_payload(note="v2")).json()["release"]
    assert publish(client, second["id"]).status_code == 200
    client.post("/api/models/kiosk-a/enable")

    response = client.post(f"/api/releases/{older['id']}/rollback")
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["reverted"] is True
    assert set(body["blocked_models"][0]["unserviceable_languages"]) == {"en", "fr"}
    assert client.get("/api/releases/active").json()["id"] == second["id"]
    assert client.get(
        "/api/kiosk/kiosk-a/copy", params={"language": "en"}
    ).status_code == 200


def test_rollback_requires_published_target(client):
    draft = client.post("/api/releases", json=copy_payload()).json()["release"]
    response = client.post(f"/api/releases/{draft['id']}/rollback")
    assert response.status_code == 409
    assert client.get("/api/releases/active").status_code == 404
