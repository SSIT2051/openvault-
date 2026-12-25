from __future__ import annotations

import os
from pathlib import Path

import pytest

from onionvault.api import AppState, create_app
from onionvault.auth import Auth


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """Keep every test away from the real runtime directory and env secrets."""
    monkeypatch.setenv("OV_AUTOSTART_PIPELINE", "0")
    monkeypatch.delenv("OV_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("OV_WORKER_TOKEN", raising=False)
    monkeypatch.delenv("OV_WORKER_TOKEN_FILE", raising=False)
    monkeypatch.delenv("SUPABASE_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("TURSO_TOKEN", raising=False)
    monkeypatch.setenv("TURSO_TOKEN_FILE", str(tmp_path / "missing-token"))
    return tmp_path


@pytest.fixture()
def state(tmp_path) -> AppState:
    ov_state = AppState(home=tmp_path / "ov")
    ov_state.settings.set_many(
        {
            "delete_after_upload": True,
            "storage_budget_gb": 1,
            "max_download_queue": 5,
            "sync_interval_minutes": 0,
            "auto_repair_minutes": 0,
            "maintenance_interval_seconds": 15,
        }
    )
    ov_state.auth.set_password("secret123")
    return ov_state


@pytest.fixture()
def client(state):
    from fastapi.testclient import TestClient

    app = create_app(state)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def admin(client):
    response = client.post("/api/login", json={"username": "admin", "password": "secret123"})
    assert response.status_code == 200, response.text
    return client
