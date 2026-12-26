"""安全响应头：所有 HTTP 响应（含 401 与静态外壳）都带 CSP / 防嗅探 / 防点击劫持。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from stock_agent import auth, web


def _client() -> TestClient:
    return TestClient(web.app, base_url="http://127.0.0.1:8766")


def test_security_headers_on_public_endpoints():
    client = _client()
    for path in ("/healthz", "/api/health"):
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["referrer-policy"] == "strict-origin-when-cross-origin"
        assert "camera=()" in response.headers["permissions-policy"]
        csp = response.headers["content-security-policy"]
        assert "default-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "object-src 'none'" in csp


def test_security_headers_on_auth_rejection(monkeypatch):
    monkeypatch.setattr(auth, "auth_enabled", lambda: True)
    response = _client().get("/api/dashboard")
    assert response.status_code == 401
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
