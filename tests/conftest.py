from __future__ import annotations

import pytest

from onionvault.api import AppState, create_app


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """Keep every test away from the real runtime directory and env secrets."""
    monkeypatch.setenv("OV_AUTOSTART_PIPELINE", "0")
    monkeypatch.delenv("OV_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("OV_WORKER_TOKEN", raising=False)
    monkeypatch.delenv("OV_WORKER_TOKEN_FILE", raising=False)
    # The keeper check talks to the live Worker when a key is present, and the
    # machine running the tests has one.
    monkeypatch.delenv("OPENHANDS_API_KEY", raising=False)
    monkeypatch.delenv("SUPABASE_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("TURSO_TOKEN", raising=False)
    monkeypatch.setenv("TURSO_TOKEN_FILE", str(tmp_path / "missing-token"))
    # A backup push in a background thread once stopped the suite at a git
    # password prompt. Tests never talk to a remote and never ask for a login.
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.setenv("GIT_ASKPASS", "/bin/false")
    return tmp_path


@pytest.fixture(autouse=True)
def no_network_liveness(request, monkeypatch):
    """Hosters count as alive unless a test says otherwise.

    The catalogue asks the hoster domains whether they still serve a matching
    certificate; a test that answered that with real DNS would fail offline and
    whenever a hoster has a bad day. Tests about liveness patch this on purpose.
    """
    from onionvault import hosts as hosts_mod

    hosts_mod._DOMAINS.clear()
    if request.node.get_closest_marker("real_liveness"):
        yield
    else:
        monkeypatch.setattr(hosts_mod, "domain_live", lambda domain, **kw: True)
        yield
    hosts_mod._DOMAINS.clear()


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
            # The mock serves a stub MP4; the size floor is exercised on its own,
            # and so are the preview and duplicate guards.
            "min_video_kb": 0,
            "min_upload_seconds": 0,
            "min_upload_mb": 0,
            "backup_push": 0,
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


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "real_liveness: exercise the real hoster certificate probe"
    )

@pytest.fixture(autouse=True)
def no_media_tools(monkeypatch):
    """Behave like the image: no ffmpeg, ffprobe or yt-dlp on PATH.

    Whether the machine running the tests happens to have ffmpeg decides
    whether a fake MP4 is validated, which made results depend on the host.
    A test that needs a tool patches ``onionvault.tools.which`` itself.
    """
    from onionvault import tools

    monkeypatch.setattr(tools, "which", lambda name: "")
    yield
