"""What leaves the process for AgentOps: labels, timings and counts, never lead content."""

from verdict import agentops_runtime as ops


def _submit(client, monkeypatch, path, **request):
    sent = []
    monkeypatch.setenv("AGENTOPS_ENABLED", "true")
    monkeypatch.setenv("AGENTOPS_WRITE_KEY", "test")
    monkeypatch.setattr(ops, "_enqueue", sent.append)
    response = client.post(path, **request)
    assert response.status_code == 202, response.text
    from verdict.worker import run_once

    while run_once():
        pass
    assert len(sent) == 1
    return sent[0]


def test_guided_scenario_is_a_demo_with_steps(client, monkeypatch):
    from verdict.fixtures import DEMO_SCENARIOS

    event = _submit(client, monkeypatch, f"/api/v1/scenarios/{DEMO_SCENARIOS[0]['key']}")
    assert event["traffic"] == "demo"
    assert event["decision"] in {
        "sales_ready", "needs_review", "nurture", "disqualified", "insufficient_evidence",
    }
    names = [span["name"] for span in event["spans"]]
    assert names[0] == "identity_resolution"
    assert "qualify" in names
    # No model ran, so nothing may be reported as measured.
    assert event["usage"] == {"source": "unknown"}
    assert "model" not in event["attributes"]


def test_custom_lead_is_not_labelled_and_content_stays_private(client, monkeypatch):
    lead = {
        "submission_id": "telemetry-private-1",
        "source": "website",
        "first_name": "Canaryfirst",
        "last_name": "Canarylast",
        "work_email": "canary@canary-company.test",
        "company_name": "Canary Company",
        "website": "https://canary-company.test",
        "job_title": "Canary Officer",
        "country": "US",
        "message": "Canary message about workflow software.",
        "consent_to_contact": True,
        "submitted_at": "2026-12-31T00:00:00+00:00",
    }
    event = _submit(client, monkeypatch, "/api/v1/leads", json=lead)
    assert event["traffic"] == "unknown"
    assert "canary" not in str(event).lower()
