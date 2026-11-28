from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(tmp_path / "test.db")
    with TestClient(app) as test_client:
        yield test_client


def model_payload(**overrides):
    payload = {
        "key": "kiosk-a",
        "name": "A 款自助机",
        "required_languages": ["zh", "en", "fr"],
        "page_params": {
            "welcome": ["visitor_name", "member_id"],
            "tickets": ["visit_date", "ticket_type", "group_size"],
            "visit": ["exhibit_name", "floor"],
        },
    }
    payload.update(overrides)
    return payload


def copy_payload(**overrides):
    payload = {
        "pages": ["welcome", "tickets", "visit"],
        "fallback_order": {"zh": ["en"], "en": ["zh"], "fr": ["en", "zh"]},
        "copy": {
            "welcome": {
                "zh": "欢迎，{visitor_name}！",
                "en": "Welcome, {visitor_name}!",
            },
            "tickets": {
                "zh": "{visit_date} 的 {ticket_type} 票，共 {group_size} 人。",
                "en": "{ticket_type} for {visit_date}, party of {group_size}.",
            },
            "visit": {
                "zh": "展览：{exhibit_name}，位于 {floor} 层。",
                "en": "Exhibition: {exhibit_name} on floor {floor}.",
            },
        },
        "note": "初始版本",
    }
    payload.update(overrides)
    return payload


def setup_release(client, model=None, copy=None):
    response = client.put(
        "/api/models/kiosk-a", json=model or model_payload()
    )
    assert response.status_code == 201, response.text
    response = client.post("/api/releases", json=copy or copy_payload())
    assert response.status_code == 201, response.text
    release = response.json()["release"]
    return release


def publish(client, release_id):
    return client.post(f"/api/releases/{release_id}/publish")
