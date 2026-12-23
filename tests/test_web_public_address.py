"""Listening address and trusted public addresses for the dashboard, without models or a real server."""
import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from swarmforge.db import Store
from swarmforge.services.dashboard import DashboardActions
from swarmforge.webapp import hosts
from swarmforge.webapp.app import create_app

PUBLIC = "https://demo.example.com"


@pytest.fixture
def history(tmp_path):
    path = tmp_path / "history.db"
    Store(path).close()
    return path


@pytest.mark.parametrize("text, origin", [
    ("https://demo.example.com", "https://demo.example.com"),
    ("https://Demo.Example.com/", "https://demo.example.com"),
    ("https://demo.example.com:443", "https://demo.example.com"),
    ("http://box.lan:8600", "http://box.lan:8600"),
    ("  http://10.0.0.5:80 ", "http://10.0.0.5"),
])
def test_public_url_is_normalized_to_the_browser_origin(text, origin):
    assert hosts.public_origin(text) == origin


@pytest.mark.parametrize("text", [
    "demo.example.com", "ftp://demo.example.com", "https://", "https://demo.example.com/path",
    "https://user:pw@demo.example.com", "https://demo.example.com?x=1", "https://*.example.com", "https://demo:99999",
])
def test_unsafe_or_ambiguous_public_urls_are_rejected(text):
    with pytest.raises(ValueError):
        hosts.public_origin(text)


def test_several_public_urls_are_deduplicated_and_add_only_their_host_names():
    origins = hosts.public_origins(["https://demo.example.com, http://box.lan:8600", "https://demo.example.com/", ""])
    assert origins == ("https://demo.example.com", "http://box.lan:8600")
    assert hosts.allowed_hosts(origins) == ["localhost", "127.0.0.1", "[::1]", "demo.example.com", "box.lan"]


@pytest.mark.parametrize("host, loopback", [
    ("127.0.0.1", True), ("localhost", True), ("::1", True), ("[::1]", True), ("127.0.0.2", True),
    ("0.0.0.0", False), ("::", False), ("192.168.1.20", False), ("box.lan", False),
])
def test_loopback_bind_detection(host, loopback):
    assert hosts.is_loopback_bind(host) is loopback


def test_default_still_rejects_public_host_names(history, tmp_path):
    with TestClient(create_app(history, tmp_path), base_url="http://demo.example.com") as client:
        assert client.get("/api/v1/work").status_code == 400
    with TestClient(create_app(history, tmp_path), base_url="http://127.0.0.1") as client:
        assert client.get("/api/v1/work").status_code == 200
        assert client.get("/api/v1/work", headers={"origin": PUBLIC}).status_code == 403


def test_trusted_public_address_is_accepted_behind_a_tls_proxy(history, tmp_path):
    # cloudflared or another proxy talks plain HTTP to the app while the browser shows https://.
    app = create_app(history, tmp_path, public_urls=[PUBLIC])
    with TestClient(app, base_url="http://demo.example.com") as client:
        assert client.get("/api/v1/work").status_code == 200
        assert client.get("/api/v1/work", headers={"origin": PUBLIC}).status_code == 200
        assert client.get("/api/v1/work", headers={"origin": "https://evil.example"}).status_code == 403
        assert client.get("/api/v1/work", headers={"origin": "http://demo.example.com:8080"}).status_code == 403
        assert client.get("/api/v1/work", headers={"sec-fetch-site": "cross-site"}).status_code == 403
        # Host names that were not listed are still refused (DNS rebinding guard).
        assert client.get("/api/v1/work", headers={"host": "evil.example"}).status_code == 400
        assert client.post("/api/v1/work").status_code == 405
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/api/v1/work").status_code == 200
        # A trusted origin is only same-origin for requests addressed to that host.
        assert client.get("/api/v1/work", headers={"origin": PUBLIC}).status_code == 403


def test_controls_work_from_the_trusted_public_address_and_nowhere_else(cfg, tmp_path):
    store = Store(cfg.db_path)
    try:
        actions = DashboardActions(store, cfg)
        with TestClient(create_app(cfg.db_path, tmp_path, actions=actions, public_urls=[PUBLIC]),
                        base_url="http://demo.example.com") as client:
            session = client.get("/api/v1/session").json()
            headers = {"origin": PUBLIC, "x-csrf-token": session["csrf_token"], "idempotency-key": "request-00000000000077",
                       "x-swarmforge-workspace": session["workspace_id"]}
            body = {"operation": "pause_queue"}
            assert client.post("/api/v1/actions", json=body, headers={**headers, "origin": "https://evil.example"}).status_code == 403
            assert client.post("/api/v1/actions", json=body, headers={**headers, "x-csrf-token": "wrong"}).status_code == 403
            missing_origin = {k: v for k, v in headers.items() if k != "origin"}
            assert client.post("/api/v1/actions", json=body, headers=missing_origin).status_code == 403
            assert client.post("/api/v1/actions", json=body, headers=headers).json()["ok"]
            assert store.kv_get("queue_paused") == "1"
    finally:
        store.close()


def run_demo_launcher(monkeypatch, *argv, env=None):
    from swarmforge.webapp.__main__ import main
    observed = []

    def fake_server(app, *, host, port):
        observed.append((host, port, app))

    monkeypatch.setattr("uvicorn.run", fake_server)
    monkeypatch.delenv(hosts.PUBLIC_URL_ENV, raising=False)
    if env is not None:
        monkeypatch.setenv(hosts.PUBLIC_URL_ENV, env)
    monkeypatch.setattr("sys.argv", ["swarmforge.webapp", "--demo", *argv])
    main()
    return observed


def test_launcher_defaults_to_loopback_without_warnings(monkeypatch, capsys):
    (host, port, app), = run_demo_launcher(monkeypatch, "--port", "8613")
    assert (host, port) == ("127.0.0.1", 8613)
    assert capsys.readouterr().err == ""
    with TestClient(app, base_url="http://demo.example.com") as client:
        assert client.get("/api/v1/session").status_code == 400


def test_launcher_host_and_public_url_warn_and_reach_the_app(monkeypatch, capsys):
    (host, _, app), = run_demo_launcher(monkeypatch, "--host", "0.0.0.0", "--public-url", PUBLIC)
    assert host == "0.0.0.0"
    err = capsys.readouterr().err
    assert "WARNING: listening on 0.0.0.0" in err and "no login" in err
    assert "Trusting browser address https://demo.example.com" in err and "Cloudflare Access" in err
    with TestClient(app, base_url="http://demo.example.com") as client:
        assert client.get("/api/v1/session", headers={"origin": PUBLIC}).status_code == 200


def test_launcher_reads_public_urls_from_the_environment(monkeypatch):
    (_, _, app), = run_demo_launcher(monkeypatch, env="https://one.example.com,https://two.example.com")
    for name in ("one.example.com", "two.example.com"):
        with TestClient(app, base_url=f"http://{name}") as client:
            assert client.get("/api/v1/session", headers={"origin": f"https://{name}"}).status_code == 200


@pytest.mark.parametrize("argv", [["--public-url", "demo.example.com"], ["--host", " "]])
def test_launcher_rejects_bad_addresses_before_serving(monkeypatch, argv):
    with pytest.raises(SystemExit) as error:
        run_demo_launcher(monkeypatch, *argv)
    assert error.value.code == 2
