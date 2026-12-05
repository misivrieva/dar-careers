from app.agents import memory
from app.config import get_settings
from app.models import Job
from app.services import role_notes
from helpers import seed_catalogue


def _roles(db):
    seed_catalogue(db)
    return db.query(Job).order_by(Job.id).limit(2).all()


def test_compare_preserves_order_and_isolates_private_notes(client, db, monkeypatch):
    monkeypatch.setattr(get_settings(), "local_demo_identity", True)
    first, second = _roles(db)
    notes_url = f"/api/jobs/{second.id}/notes"
    text = "I like working with customers. Four days in the office would wipe me out."
    saved = client.put(notes_url, json={"text": text})
    assert saved.status_code == 200
    assert saved.json()["text"] == text
    assert client.get(notes_url, headers={"X-DAR-User": "2"}).json()["text"] == ""

    memory.set_requirement_trusted(db, 1, "max_office_days", 1)
    db.commit()
    compared = client.get("/api/jobs/compare", params={"left": second.id, "right": first.id}).json()
    assert [role["id"] for role in compared["roles"]] == [second.id, first.id]
    assert compared["roles"][0]["note"]["text"] == text
    assert compared["roles"][1]["note"]["text"] == ""
    assert compared["roles"][0]["office_days"] == second.office_days_per_week
    assert compared["roles"][0]["comparison_eligibility"]["status"] == "ineligible"

    assert client.get("/api/jobs/compare", params={"left": first.id, "right": first.id}).status_code == 422
    assert client.get("/api/jobs/compare", params={"left": first.id, "right": 999999}).status_code == 404
    assert client.get("/api/jobs/compare", params={"left": second.id}).json()["roles"][0]["id"] == second.id
    assert client.delete("/api/profile/data").status_code == 200
    assert client.get(notes_url).json()["text"] == ""


def test_notes_organise_only_on_request_and_only_remember_after_confirmation(client, db, monkeypatch):
    first, _ = _roles(db)
    url = f"/api/jobs/{first.id}/notes"
    monkeypatch.setattr(get_settings(), "llm_api_key", "test")
    calls = []

    def organise_with_model(*args, **kw):
        calls.append(kw["user"])
        return role_notes.NoteSections(
            positives=["Customer-facing work"], possible_preferences=["Prefer customer-facing roles"]
        ), {}

    monkeypatch.setattr(role_notes.llm, "parse", organise_with_model)
    text = "I love working with customers. I prefer talking to customers in most roles. What does success look like?"
    assert client.put(url, json={"text": text}).status_code == 200
    assert calls == []
    offline = client.post(f"{url}/organise").json()
    assert calls == []
    assert offline["organised"]["method"] == "rule_based"
    assert offline["organised"]["positives"] == ["I love working with customers."]
    assert offline["organised"]["questions"] == ["What does success look like?"]

    assert client.post("/api/consent", json={"llm_consent": True}).status_code == 200
    interpreted = client.post(f"{url}/organise", json={"expected_updated_at": offline["updated_at"]}).json()
    assert len(calls) == 1
    assert interpreted["text"] == text
    assert interpreted["organised"]["method"] == "llm"
    assert interpreted["remembered_preferences"] == []
    assert client.post(f"{url}/remember", json={"preference": "Unrelated preference"}).status_code == 422

    edited = client.put(f"{url}/organised", json={
        "positives": ["Technical customer work"],
        "possible_preferences": ["Prefer technical customer-facing roles"],
        "expected_updated_at": interpreted["updated_at"],
    }).json()
    assert edited["organised"]["method"] == "edited"
    assert edited["text"] == text
    assert edited["remembered_preferences"] == []
    for _ in range(2):
        remembered = client.post(f"{url}/remember", json={"preference": "Prefer technical customer-facing roles"}).json()
        assert remembered["remembered_preferences"] == ["Prefer technical customer-facing roles"]
    result = client.get("/api/jobs/compare", params={"left": first.id}).json()
    assert result["preferences"]["role_comparison_preferences"] == ["Prefer technical customer-facing roles"]
    assert result["requirements"] == {}
    assert client.post("/api/jobs/compare/forget", json={
        "preference": "Prefer technical customer-facing roles"
    }).json()["remembered_preferences"] == []
    assert client.get(url).json()["remembered_preferences"] == []

    stale = client.put(url, json={"text": "Old revision", "expected_updated_at": offline["updated_at"]})
    assert stale.status_code == 409
    modified = client.put(url, json={"text": "Still thinking about it.", "expected_updated_at": edited["updated_at"]}).json()
    assert modified["organised"] is None


def test_provider_failure_keeps_notes_and_uses_labelled_fallback(monkeypatch):
    monkeypatch.setattr(get_settings(), "llm_api_key", "test")

    def offline(*args, **kwargs):
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(role_notes.llm, "parse", offline)
    result = role_notes.organise("I like the product, but I am worried about the commute.", "Example role", consent=True)
    assert result.method == "rule_based"
    assert result.positives == ["I like the product"]
    assert result.concerns == ["I am worried about the commute."]


def test_new_revision_is_preserved_when_organisation_finishes_late(client, db, monkeypatch):
    from app.database import SessionLocal
    from app.models import RoleNote, now

    first, _ = _roles(db)
    url = f"/api/jobs/{first.id}/notes"
    assert client.put(url, json={"text": "I like this role."}).status_code == 200

    def organise_while_edited(*args, **kwargs):
        with SessionLocal() as other:
            note = other.get(RoleNote, (1, first.id))
            note.text = "I changed my mind."
            note.updated_at = now()
            other.commit()
        return role_notes.OrganisedNote(method="llm", positives=["I like this role."])

    monkeypatch.setattr(role_notes, "organise", organise_while_edited)
    assert client.post(f"{url}/organise").status_code == 409
    latest = client.get(url).json()
    assert latest["text"] == "I changed my mind."
    assert latest["organised"] is None
