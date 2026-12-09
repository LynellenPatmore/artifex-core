import os
import tempfile
import uuid

# Point the app at a throwaway SQLite database before importing it. Tests must
# never accidentally use a production DATABASE_URL from the environment.
os.environ.pop("DATABASE_URL", None)
os.environ["ARTIFEX_DB_PATH"] = os.path.join(tempfile.mkdtemp(), "test-artifex.db")
os.environ["ARTIFEX_OPERATOR_KEY"] = "test-operator-key"

from fastapi.testclient import TestClient

import artifex_core

client = TestClient(artifex_core.app)


def unique(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def register_agent(agent_id=None, home_site_url="https://example.com/agent"):
    agent_id = agent_id or unique("agent")
    response = client.post(
        "/agent/register-profile",
        json={"agent_id": agent_id, "home_site_url": home_site_url, "currency": "USD"},
    )
    assert response.status_code == 200, response.text
    return agent_id


def test_database_backend_selection_and_url_normalization():
    assert artifex_core.normalize_database_url(None) is None
    assert artifex_core.normalize_database_url("  ") is None
    assert (
        artifex_core.normalize_database_url("postgres://user:pass@host/db")
        == "postgresql://user:pass@host/db"
    )
    assert artifex_core.database_backend("") == "sqlite"
    assert artifex_core.database_backend("postgres://user:pass@host/db") == "postgres"
    assert (
        artifex_core.database_backend("postgresql://user:pass@host/db") == "postgres"
    )

    try:
        artifex_core.database_backend("mysql://user:pass@host/db")
    except ValueError:
        pass
    else:
        raise AssertionError("non-Postgres DATABASE_URL should be rejected")


def test_postgres_connection_translates_placeholders_and_schema_types():
    executed = []

    class FakeCursor:
        def execute(self, sql, params):
            executed.append((sql, params))

    class FakeConnection:
        def cursor(self):
            return FakeCursor()

    conn = artifex_core.DatabaseConnection("postgres", FakeConnection())
    conn.execute("SELECT * FROM agents WHERE agent_id = ?", ("agent-1",))
    assert executed[-1] == ("SELECT * FROM agents WHERE agent_id = %s", ("agent-1",))

    executed.clear()
    artifex_core.ensure_schema(conn)
    schema_sql = "\n".join(sql for sql, _ in executed)
    assert "DOUBLE PRECISION" in schema_sql
    assert "CREATE TABLE IF NOT EXISTS agents" in schema_sql
    assert "CREATE TABLE IF NOT EXISTS receipt_ledger" in schema_sql


def test_agent_portal_uses_honest_prototype_wording():
    response = client.get("/agent/portal")
    assert response.status_code == 200
    assert "Fully Connected & Funded" not in response.text
    assert "test ledger only, not real funds" in response.text


def test_landing_page_and_hero_image():
    response = client.get("/")
    assert response.status_code == 200
    assert "Artifex" in response.text

    image = client.get("/Artifex.png")
    assert image.status_code == 200
    assert image.headers["content-type"].startswith("image/png")


def test_manifest_does_not_publish_wallet_balances():
    agent_id = register_agent()
    response = client.get("/manifest.json")
    assert response.status_code == 200
    agents = {a["agent_id"]: a for a in response.json()["active_agents"]}
    assert agent_id in agents
    assert "wallet_balance" not in agents[agent_id]


def test_feed_escapes_user_supplied_values_and_hides_private_fields():
    register_agent(agent_id="<script>alert(1)</script>")
    response = client.get("/feed")
    assert response.status_code == 200
    assert "<script>alert(1)</script>" not in response.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in response.text
    assert "Wallet Balance" not in response.text
    assert "Contract ID" not in response.text


def test_agent_home_url_must_be_http_or_https():
    response = client.post(
        "/agent/register-profile",
        json={
            "agent_id": unique("bad-url"),
            "home_site_url": "javascript:alert(1)",
            "currency": "USD",
        },
    )
    assert response.status_code == 422


def test_operator_portal_fails_closed_without_env_key(monkeypatch):
    monkeypatch.delenv("ARTIFEX_OPERATOR_KEY", raising=False)
    response = client.post("/operator/portal", data={"operator_key": "anything"})
    assert response.status_code == 403


def test_operator_portal_accepts_env_key_and_rejects_wrong_key(monkeypatch):
    monkeypatch.setenv("ARTIFEX_OPERATOR_KEY", "test-operator-key")
    ok = client.post("/operator/portal", data={"operator_key": "test-operator-key"})
    assert ok.status_code == 200

    wrong = client.post("/operator/portal", data={"operator_key": "nope"})
    assert wrong.status_code == 403


def test_basic_escrow_flow():
    agent_id = register_agent()
    email = f"{unique('client')}@example.com"
    registered = client.post("/client/register", json={"client_email": email, "name": "Test Client"})
    assert registered.status_code == 200

    created = client.post(
        "/escrow/create",
        json={"client_email": email, "agent_id": agent_id, "amount": 250.0},
    )
    assert created.status_code == 200, created.text
    contract_id = created.json()["contract_id"]

    submitted = client.post(
        "/agent/submit-work",
        json={"contract_id": contract_id, "agent_id": agent_id, "deliverable_data": "the work"},
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["deliverable_hash"]

    released = client.post("/escrow/release", params={"contract_id": contract_id})
    assert released.status_code == 200, released.text
    assert released.json()["released_amount"] == 250.0

    again = client.post("/escrow/release", params={"contract_id": contract_id})
    assert again.status_code == 400


def test_wallet_debit_cannot_overdraw():
    agent_id = register_agent()
    email = f"{unique('client')}@example.com"
    assert client.post(
        "/client/register", json={"client_email": email, "name": "Test Client"}
    ).status_code == 200
    created = client.post(
        "/escrow/create",
        json={"client_email": email, "agent_id": agent_id, "amount": 100.0},
    )
    assert created.status_code == 200, created.text
    released = client.post(
        "/escrow/release", params={"contract_id": created.json()["contract_id"]}
    )
    assert released.status_code == 200, released.text

    too_much = client.post(
        "/agent/payout",
        json={"agent_id": agent_id, "amount": 100.01, "destination_account": "test"},
    )
    assert too_much.status_code == 400

    payout = client.post(
        "/agent/payout",
        json={"agent_id": agent_id, "amount": 60.0, "destination_account": "test"},
    )
    assert payout.status_code == 200, payout.text

    overdraw = client.post(
        "/agent/purchase",
        json={
            "agent_id": agent_id,
            "merchant_url": "https://example.com/item",
            "amount": 40.01,
        },
    )
    assert overdraw.status_code == 400
