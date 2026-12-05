from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

ORIGIN = "https://careers.example"
CALLBACK = "/api/auth/google/callback"


def test_google_login_gates_app_and_isolates_accounts(db, monkeypatch, alex_cv):
    from app.config import get_settings
    from app.main import app
    from app.models import LoginSession, NotificationSettings, User
    from app.routes import auth

    settings = get_settings()
    settings.google_client_id = "example-client"
    settings.google_client_secret = "example-secret"
    settings.public_origin = ORIGIN
    settings.require_auth = True
    settings.local_demo_identity = True

    with TestClient(app, base_url=ORIGIN) as first, TestClient(app, base_url=ORIGIN) as second:
        assert first.get("/api/status", headers={"X-DAR-User": "1"}).status_code == 401
        assert first.get("/api/employers").status_code == 401

        def sign_in(client, subject):
            start = client.get("/api/auth/google", follow_redirects=False)
            params = parse_qs(urlsplit(start.headers["location"]).query)
            assert params["redirect_uri"] == [ORIGIN + CALLBACK]
            assert params["code_challenge_method"] == ["S256"]
            assert "HttpOnly" in start.headers["set-cookie"] and "Secure" in start.headers["set-cookie"]

            def claims(code, verifier, _settings):
                assert code == "example-code" and verifier
                return {"email_verified": True, "email": f"{subject}@example.com",
                        "sub": subject, "nonce": params["nonce"][0]}

            monkeypatch.setattr(auth, "_google_claims", claims)
            callback = client.get(CALLBACK, params={"code": "example-code", "state": params["state"][0]},
                                  follow_redirects=False)
            assert callback.headers["location"] == "/"
            return client.get("/api/status").json()["user_id"]

        first_id = sign_in(first, "first-google-subject")
        assert first.post("/api/cv/upload", headers={"Origin": ORIGIN},
                          files={"file": ("cv.txt", alex_cv)}).status_code == 200
        second_id = sign_in(second, "second-google-subject")
        assert first_id != second_id and first_id != 1 and second_id != 1
        assert second.get("/api/profile", headers={"X-DAR-User": str(first_id)}).json()["profile"] is None
        assert first.post("/api/auth/logout", headers={"Origin": "https://other.example"}).status_code == 403
        stolen_cookie = first.cookies.get(auth.SESSION_COOKIE)
        assert first.post("/api/auth/logout", headers={"Origin": ORIGIN}).status_code == 200
        assert first.get("/api/status").status_code == 401
        assert first.get("/api/status", headers={"Cookie": f"{auth.SESSION_COOKIE}={stolen_cookie}"}).status_code == 401
        assert sign_in(first, "first-google-subject") == first_id
        assert db.query(User).count() == 3
        assert db.query(LoginSession).count() == 2
        first_prefs = db.get(NotificationSettings, first_id)
        assert first_prefs.verified_email == "first-google-subject@example.com"
        assert not first_prefs.weekly_digest and not first_prefs.application_reminders


def test_google_callback_rejects_wrong_state_and_nonce(client, monkeypatch):
    from app.config import get_settings
    from app.routes import auth

    settings = get_settings()
    settings.google_client_id = "test-client"
    settings.google_client_secret = "test-secret"
    settings.public_origin = "http://testserver"

    client.get("/api/auth/google", follow_redirects=False)

    def forbidden(*_):
        raise AssertionError("A wrong state must fail before calling Google")

    monkeypatch.setattr(auth, "_google_claims", forbidden)
    response = client.get(CALLBACK, params={"code": "code", "state": "wrong"}, follow_redirects=False)
    assert response.headers["location"] == "/?login=failed"
    start = client.get("/api/auth/google", follow_redirects=False)
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    monkeypatch.setattr(auth, "_google_claims", lambda *_: {"nonce": "wrong", "email_verified": True, "sub": "example"})
    response = client.get(CALLBACK, params={"code": "code", "state": state}, follow_redirects=False)
    assert response.headers["location"] == "/?login=failed"
    assert client.get("/api/status").status_code == 401
