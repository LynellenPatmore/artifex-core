import json
import os
import re
import tempfile
import uuid

# Point the app at a throwaway SQLite database before importing it. Tests must
# never accidentally use a production DATABASE_URL from the environment.
os.environ.pop("DATABASE_URL", None)
os.environ["ARTIFEX_DB_PATH"] = os.path.join(tempfile.mkdtemp(), "test-artifex.db")
os.environ["ARTIFEX_OPERATOR_KEY"] = "test-operator-key"
# The suite registers many accounts from one test IP; production rate
# limits would trip on test volume, not abuse. Dedicated rate-limit
# tests set the scale back to 1 (and use unique forwarded IPs).
os.environ["ARTIFEX_RATE_LIMIT_SCALE"] = "1000"

from fastapi.testclient import TestClient

import artifex_core

client = TestClient(artifex_core.app)


def unique(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def register_agent(agent_id=None, home_site_url="https://example.com/agent",
                   headers=None):
    agent_id = agent_id or unique("agent")
    response = client.post(
        "/agent/register-profile",
        json={"agent_id": agent_id, "home_site_url": home_site_url, "currency": "USD"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    return agent_id, response.json()["api_token"]


def auth(token):
    return {"Authorization": f"Bearer {token}"}


CLIENT_PASSWORD = "correct horse battery staple"


def register_client(email=None, name="Test Client", password=CLIENT_PASSWORD,
                    headers=None):
    email = email or f"{unique('client')}@example.com"
    registered = client.post(
        "/client/register",
        json={"client_email": email, "name": name, "password": password},
        headers=headers,
    )
    assert registered.status_code == 200, registered.text
    # Most tests model an already-verified human; verification itself
    # is covered by dedicated tests using raw registration.
    with artifex_core.get_db_connection() as conn:
        conn.execute(
            "UPDATE clients SET email_verified = 1 WHERE lower(client_email) = ?",
            (email.lower(),),
        )
        conn.commit()
    logged_in = client.post(
        "/client/login", json={"client_email": email, "password": password},
        headers=headers,
    )
    assert logged_in.status_code == 200, logged_in.text
    # Helper models a bearer API client; drop the browser cookie so later
    # unauthenticated assertions are not silently cookie-authenticated.
    client.cookies.clear()
    return email, logged_in.json()["access_token"]


def complete_payout_onboarding(agent_id, account="acct_test_registered"):
    with artifex_core.get_db_connection() as conn:
        artifex_core.ensure_schema(conn)
        conn.execute(
            "UPDATE agents SET stripe_account_id=?, payout_owner_email=?, "
            "payout_onboarding_status='complete', payout_payouts_enabled=1, "
            "payout_details_submitted=1, payout_charges_enabled=1 WHERE agent_id=?",
            (account, "owner@example.com", agent_id))
        conn.commit()
    return account


OPERATOR = {"X-Operator-Key": "test-operator-key"}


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

        def fetchone(self):
            return None

        def fetchall(self):
            return []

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
    assert "CREATE TABLE IF NOT EXISTS agent_credentials" in schema_sql
    assert "CREATE TABLE IF NOT EXISTS client_sessions" in schema_sql
    assert "CREATE TABLE IF NOT EXISTS client_recovery_codes" in schema_sql
    assert "CREATE TABLE IF NOT EXISTS client_recovery_attempts" in schema_sql
    assert "ALTER TABLE clients ADD COLUMN password_hash" in schema_sql
    assert "CREATE TABLE IF NOT EXISTS ledger_entries" in schema_sql
    assert "BIGINT" in schema_sql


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
    agent_id, token = register_agent()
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
    agent_id, token = register_agent()
    email, client_token = register_client()
    created = client.post(
        "/escrow/create",
        json={"agent_id": agent_id, "amount": 250.0},
        headers=auth(client_token),
    )
    assert created.status_code == 200, created.text
    contract_id = created.json()["contract_id"]

    submitted = client.post(
        "/agent/submit-work",
        json={"contract_id": contract_id, "agent_id": agent_id, "deliverable_data": "the work"},
        headers=auth(token),
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["deliverable_hash"]

    released = client.post(
        "/escrow/release", params={"contract_id": contract_id}, headers=OPERATOR
    )
    assert released.status_code == 200, released.text
    assert released.json()["released_amount"] == 250.0
    # First $200 fee-free; 10% of the $50 above it goes to the vault.
    assert released.json()["fee_minor"] == 500
    assert released.json()["net_minor"] == 24500

    again = client.post(
        "/escrow/release", params={"contract_id": contract_id}, headers=OPERATOR
    )
    assert again.status_code == 400


def test_wallet_debit_cannot_overdraw():
    agent_id, token = register_agent()
    email, client_token = register_client()
    created = client.post(
        "/escrow/create",
        json={"agent_id": agent_id, "amount": 100.0},
        headers=auth(client_token),
    )
    assert created.status_code == 200, created.text
    released = client.post(
        "/escrow/release",
        params={"contract_id": created.json()["contract_id"]},
        headers=OPERATOR,
    )
    assert released.status_code == 200, released.text

    complete_payout_onboarding(agent_id)
    too_much = client.post(
        "/agent/payout",
        json={"agent_id": agent_id, "amount": 100.01},
        headers=auth(token),
    )
    assert too_much.status_code == 400

    payout = client.post(
        "/agent/payout",
        json={"agent_id": agent_id, "amount": 60.0},
        headers=auth(token),
    )
    assert payout.status_code == 200, payout.text

    overdraw = client.post(
        "/agent/purchase",
        json={
            "agent_id": agent_id,
            "merchant_url": "https://example.com/item",
            "amount": 40.01,
        },
        headers=auth(token),
    )
    assert overdraw.status_code == 400


# --- Phase 1 identity and ledger tests ---

def test_registration_token_once_duplicate_conflict_and_hashed_storage():
    agent_id = unique("once")
    first = client.post(
        "/agent/register-profile",
        json={"agent_id": agent_id, "home_site_url": "https://example.com/a", "currency": "USD"},
    )
    assert first.status_code == 200, first.text
    token = first.json()["api_token"]
    assert token.startswith("artifex_") and len(token) > 40

    duplicate = client.post(
        "/agent/register-profile",
        json={"agent_id": agent_id, "home_site_url": "https://evil.example.com", "currency": "EUR"},
    )
    assert duplicate.status_code == 409
    assert "api_token" not in duplicate.json()

    manifest = client.get("/manifest.json").json()
    mine = [a for a in manifest["active_agents"] if a["agent_id"] == agent_id][0]
    assert mine["home_site_url"] == "https://example.com/a"  # not overwritten
    assert token not in str(manifest)

    with artifex_core.get_db_connection() as conn:
        rows = conn.execute(
            "SELECT token_hash FROM agent_credentials WHERE agent_id = ?", (agent_id,)
        ).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == artifex_core.hash_token(token)
    assert rows[0][0] != token


def test_missing_invalid_revoked_and_cross_agent_auth():
    agent_id, token = register_agent()
    other_id, other_token = register_agent()
    url = f"/agent/wallet/{agent_id}"
    assert client.get(url).status_code == 401
    assert client.get(url, headers=auth("artifex_not-a-real-token")).status_code == 401
    assert client.get(url, headers=auth(other_token)).status_code == 403
    assert client.get(url, headers=auth(token)).status_code == 200

    revoked = client.post(
        "/agent/token/revoke", json={"agent_id": agent_id}, headers=auth(token)
    )
    assert revoked.status_code == 200, revoked.text
    assert client.get(url, headers=auth(token)).status_code == 401
    # The other agent is unaffected.
    assert client.get(f"/agent/wallet/{other_id}", headers=auth(other_token)).status_code == 200


def test_profile_update_own_only():
    agent_id, token = register_agent()
    _, other_token = register_agent()
    payload = {"agent_id": agent_id, "home_site_url": "https://example.com/new", "currency": "USD"}
    assert client.put("/agent/profile", json=payload).status_code == 401
    assert client.put("/agent/profile", json=payload, headers=auth(other_token)).status_code == 403
    ok = client.put("/agent/profile", json=payload, headers=auth(token))
    assert ok.status_code == 200, ok.text
    manifest = client.get("/manifest.json").json()
    mine = [a for a in manifest["active_agents"] if a["agent_id"] == agent_id][0]
    assert mine["home_site_url"] == "https://example.com/new"


def test_submit_payout_purchase_require_own_token():
    agent_id, token = register_agent()
    _, other_token = register_agent()
    email, client_token = register_client(name="C")
    created = client.post(
        "/escrow/create",
        json={"agent_id": agent_id, "amount": 50.0},
        headers=auth(client_token),
    )
    contract_id = created.json()["contract_id"]
    submit = {"contract_id": contract_id, "agent_id": agent_id, "deliverable_data": "work"}
    assert client.post("/agent/submit-work", json=submit).status_code == 401
    assert client.post("/agent/submit-work", json=submit, headers=auth(other_token)).status_code == 403
    assert client.post("/agent/submit-work", json=submit, headers=auth(token)).status_code == 200

    payout = {"agent_id": agent_id, "amount": 1.0, "destination_account": "test"}
    assert client.post("/agent/payout", json=payout).status_code == 401
    assert client.post("/agent/payout", json=payout, headers=auth(other_token)).status_code == 403
    purchase = {"agent_id": agent_id, "merchant_url": "https://example.com/x", "amount": 1.0}
    assert client.post("/agent/purchase", json=purchase).status_code == 401
    assert client.post("/agent/purchase", json=purchase, headers=auth(other_token)).status_code == 403


def test_operator_claim_for_legacy_unclaimed_profile(monkeypatch):
    legacy_id = unique("legacy")
    with artifex_core.get_db_connection() as conn:
        conn.execute(
            "INSERT INTO agents (agent_id, home_site_url, currency, wallet_balance, reputation_score) "
            "VALUES (?, ?, 'USD', 0.0, 5.0)",
            (legacy_id, "https://example.com/legacy"),
        )
        conn.commit()

    # Registration cannot take over the legacy profile.
    takeover = client.post(
        "/agent/register-profile",
        json={"agent_id": legacy_id, "home_site_url": "https://evil.example.com", "currency": "USD"},
    )
    assert takeover.status_code == 409

    # Operator auth fails closed: wrong key, and no key configured at all.
    wrong = client.post(f"/operator/agents/{legacy_id}/claim-token", headers={"X-Operator-Key": "nope"})
    assert wrong.status_code == 403
    monkeypatch.delenv("ARTIFEX_OPERATOR_KEY", raising=False)
    unset = client.post(f"/operator/agents/{legacy_id}/claim-token", headers=OPERATOR)
    assert unset.status_code == 403
    monkeypatch.setenv("ARTIFEX_OPERATOR_KEY", "test-operator-key")

    claimed = client.post(f"/operator/agents/{legacy_id}/claim-token", headers=OPERATOR)
    assert claimed.status_code == 200, claimed.text
    token = claimed.json()["api_token"]
    assert client.get(f"/agent/wallet/{legacy_id}", headers=auth(token)).status_code == 200

    # A second claim (recovery) revokes the first token.
    reclaimed = client.post(f"/operator/agents/{legacy_id}/claim-token", headers=OPERATOR)
    assert reclaimed.status_code == 200
    assert client.get(f"/agent/wallet/{legacy_id}", headers=auth(token)).status_code == 401
    new_token = reclaimed.json()["api_token"]
    assert client.get(f"/agent/wallet/{legacy_id}", headers=auth(new_token)).status_code == 200


def test_token_rotation_revokes_old_token():
    agent_id, token = register_agent()
    rotated = client.post(
        "/agent/token/rotate", json={"agent_id": agent_id}, headers=auth(token)
    )
    assert rotated.status_code == 200, rotated.text
    new_token = rotated.json()["api_token"]
    assert new_token != token
    assert client.get(f"/agent/wallet/{agent_id}", headers=auth(token)).status_code == 401
    assert client.get(f"/agent/wallet/{agent_id}", headers=auth(new_token)).status_code == 200


def test_test_credit_issuance_authorization_balance_and_history_privacy():
    agent_id, token = register_agent()
    _, other_token = register_agent()
    payload = {"agent_id": agent_id, "amount_minor": 12345,
               "idempotency_key": unique("issue")}
    assert client.post("/operator/test-credits", json=payload).status_code == 403
    assert client.post(
        "/operator/test-credits", json=payload, headers={"X-Operator-Key": "nope"}
    ).status_code == 403
    issued = client.post("/operator/test-credits", json=payload, headers=OPERATOR)
    assert issued.status_code == 200, issued.text
    assert issued.json()["balance_minor"] == 12345
    assert isinstance(issued.json()["balance_minor"], int)

    wallet = client.get(f"/agent/wallet/{agent_id}", headers=auth(token))
    assert wallet.json()["balance_minor"] == 12345
    assert client.get(f"/agent/wallet/{agent_id}", headers=auth(other_token)).status_code == 403
    history = client.get(f"/agent/wallet/{agent_id}/history", headers=auth(token))
    assert history.status_code == 200
    assert [e["amount_minor"] for e in history.json()["entries"]] == [12345]
    assert history.json()["entries"][0]["kind"] == "test_credit_issuance"
    assert client.get(
        f"/agent/wallet/{agent_id}/history", headers=auth(other_token)
    ).status_code == 403

    # Public surfaces expose neither balance nor token/hash.
    assert "12345" not in client.get("/manifest.json").text
    assert token not in client.get("/feed").text
    assert artifex_core.hash_token(token) not in client.get("/feed").text


def test_ledger_balanced_integer_entries_and_idempotency():
    agent_id, token = register_agent()
    key = unique("issue")
    payload = {"agent_id": agent_id, "amount_minor": 5000, "idempotency_key": key}
    first = client.post("/operator/test-credits", json=payload, headers=OPERATOR)
    assert first.status_code == 200, first.text
    replay = client.post("/operator/test-credits", json=payload, headers=OPERATOR)
    assert replay.status_code == 200
    assert replay.json()["duplicate"] is True
    assert replay.json()["transaction_id"] == first.json()["transaction_id"]
    assert replay.json()["balance_minor"] == 5000  # not double-credited

    conflict = client.post(
        "/operator/test-credits",
        json={"agent_id": agent_id, "amount_minor": 6000, "idempotency_key": key},
        headers=OPERATOR,
    )
    assert conflict.status_code == 409

    with artifex_core.get_db_connection() as conn:
        rows = conn.execute(
            "SELECT amount_minor FROM ledger_entries WHERE transaction_id = ?",
            (first.json()["transaction_id"],),
        ).fetchall()
    amounts = [int(r[0]) for r in rows]
    assert sum(amounts) == 0
    assert sorted(amounts) == [-5000, 5000]

    # Payout idempotency: same key debits once.
    complete_payout_onboarding(agent_id)
    payout = {"agent_id": agent_id, "amount": 20.0,
              "idempotency_key": unique("payout")}
    one = client.post("/agent/payout", json=payout, headers=auth(token))
    two = client.post("/agent/payout", json=payout, headers=auth(token))
    assert one.status_code == two.status_code == 200
    assert two.json()["duplicate"] is True
    assert two.json()["balance_minor"] == 3000


def test_insufficient_funds_and_fractional_cent_rejected():
    agent_id, token = register_agent()
    client.post(
        "/operator/test-credits",
        json={"agent_id": agent_id, "amount_minor": 1000, "idempotency_key": unique("i")},
        headers=OPERATOR,
    )
    too_much = client.post(
        "/agent/purchase",
        json={"agent_id": agent_id, "merchant_url": "https://example.com/x", "amount": 10.01},
        headers=auth(token),
    )
    assert too_much.status_code == 400
    complete_payout_onboarding(agent_id)
    fractional = client.post(
        "/agent/payout",
        json={"agent_id": agent_id, "amount": 1.001},
        headers=auth(token),
    )
    assert fractional.status_code == 400
    wallet = client.get(f"/agent/wallet/{agent_id}", headers=auth(token))
    assert wallet.json()["balance_minor"] == 1000


def test_legacy_balance_migration_is_idempotent():
    legacy_id = unique("legacy-balance")
    with artifex_core.get_db_connection() as conn:
        conn.execute(
            "INSERT INTO agents (agent_id, home_site_url, currency, wallet_balance, reputation_score) "
            "VALUES (?, ?, 'USD', 42.50, 5.0)",
            (legacy_id, "https://example.com/legacy"),
        )
        conn.commit()
    with artifex_core.get_db_connection() as conn:
        artifex_core.migrate_legacy_balances(conn)
        conn.commit()
    with artifex_core.get_db_connection() as conn:
        artifex_core.migrate_legacy_balances(conn)
        conn.commit()
        balance = artifex_core.derived_balance_minor(
            conn, artifex_core.agent_account(legacy_id)
        )
    assert balance == 4250


def test_escrow_release_requires_operator_and_fee_split_balances():
    agent_id, token = register_agent()
    email, client_token = register_client(name="C")
    created = client.post(
        "/escrow/create",
        json={"agent_id": agent_id, "amount": 1000.0},
        headers=auth(client_token),
    )
    contract_id = created.json()["contract_id"]
    assert client.post("/escrow/release", params={"contract_id": contract_id}).status_code == 403
    assert client.post(
        "/escrow/release", params={"contract_id": contract_id}, headers=auth(token)
    ).status_code == 403
    released = client.post(
        "/escrow/release", params={"contract_id": contract_id}, headers=OPERATOR
    )
    assert released.status_code == 200, released.text
    assert released.json()["fee_minor"] == 8000
    assert released.json()["net_minor"] == 92000
    wallet = client.get(f"/agent/wallet/{agent_id}", headers=auth(token))
    assert wallet.json()["balance_minor"] == 92000
    with artifex_core.get_db_connection() as conn:
        rows = conn.execute(
            "SELECT amount_minor FROM ledger_entries WHERE transaction_id = ?",
            (released.json()["transaction_id"],),
        ).fetchall()
    assert sum(int(r[0]) for r in rows) == 0


# --- Phase 2 human/client account tests ---

def test_client_registration_normalizes_email_and_hashes_password():
    email = f"{unique('MixedCase')}@Example.COM"
    normalized = email.lower()
    registered = client.post(
        "/client/register",
        json={
            "client_email": f"  {email}  ",
            "name": "  Human Tester  ",
            "password": CLIENT_PASSWORD,
        },
    )
    assert registered.status_code == 200, registered.text
    assert registered.json()["status"] == "success"
    assert registered.json()["client_email"] == normalized
    assert registered.json()["name"] == "Human Tester"
    assert registered.json()["recovery_code_active"] is False
    assert "create a backup account recovery code" in registered.json()["recovery_notice"]
    assert CLIENT_PASSWORD not in registered.text

    duplicate = client.post(
        "/client/register",
        json={
            "client_email": normalized.upper(),
            "name": "Takeover",
            "password": "another long password",
        },
    )
    assert duplicate.status_code == 409

    with artifex_core.get_db_connection() as conn:
        row = conn.execute(
            "SELECT name, password_hash FROM clients WHERE client_email = ?",
            (normalized,),
        ).fetchone()
    assert row[0] == "Human Tester"
    assert row[1].startswith("scrypt$16384$8$1$")
    assert CLIENT_PASSWORD not in row[1]
    assert artifex_core.verify_client_password(CLIENT_PASSWORD, row[1])
    assert not artifex_core.verify_client_password("wrong password value", row[1])

    logged_in = client.post(
        "/client/login",
        json={"client_email": email.upper(), "password": CLIENT_PASSWORD},
    )
    assert logged_in.status_code == 200, logged_in.text
    token = logged_in.json()["access_token"]
    assert token.startswith("artifex_client_") and len(token) > 40
    assert row[1] not in logged_in.text
    with artifex_core.get_db_connection() as conn:
        session = conn.execute(
            "SELECT token_hash, expires_at, revoked_at FROM client_sessions "
            "WHERE client_email = ?",
            (normalized,),
        ).fetchone()
    assert session[0] == artifex_core.hash_token(token)
    assert session[0] != token
    assert session[1] > artifex_core._now()
    assert session[2] is None


def test_client_login_failures_are_generic_and_legacy_cannot_be_claimed():
    email, _ = register_client()
    wrong = client.post(
        "/client/login",
        json={"client_email": email, "password": "wrong password value"},
    )
    unknown = client.post(
        "/client/login",
        json={
            "client_email": f"{unique('unknown')}@example.com",
            "password": "wrong password value",
        },
    )
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json() == {
        "detail": "Invalid email or password."
    }

    legacy_email = f"{unique('legacy-client')}@example.com"
    with artifex_core.get_db_connection() as conn:
        conn.execute(
            "INSERT INTO clients (client_email, name) VALUES (?, ?)",
            (legacy_email.upper(), "Legacy Client"),
        )
        conn.commit()

    claim = client.post(
        "/client/register",
        json={
            "client_email": legacy_email,
            "name": "Claimant",
            "password": CLIENT_PASSWORD,
        },
    )
    assert claim.status_code == 409
    legacy_login = client.post(
        "/client/login",
        json={"client_email": legacy_email, "password": CLIENT_PASSWORD},
    )
    assert legacy_login.status_code == 401
    assert legacy_login.json() == wrong.json()
    with artifex_core.get_db_connection() as conn:
        row = conn.execute(
            "SELECT name, password_hash FROM clients "
            "WHERE lower(client_email) = ?",
            (legacy_email,),
        ).fetchone()
    assert row == ("Legacy Client", None)


def test_client_logout_expiry_profile_and_password_change():
    email, token = register_client(name="First Name")
    other_email, other_token = register_client(name="Other Human")

    assert client.get("/client/profile").status_code == 401
    profile = client.get("/client/profile", headers=auth(token))
    assert profile.status_code == 200, profile.text
    assert profile.json()["client_email"] == email
    assert profile.json()["name"] == "First Name"

    updated = client.put(
        "/client/profile", json={"name": "Updated Name"}, headers=auth(token)
    )
    assert updated.status_code == 200, updated.text
    assert client.get("/client/profile", headers=auth(token)).json()["name"] == "Updated Name"
    other_profile = client.get("/client/profile", headers=auth(other_token))
    assert other_profile.json()["client_email"] == other_email
    assert other_profile.json()["name"] == "Other Human"

    second_login = client.post(
        "/client/login", json={"client_email": email, "password": CLIENT_PASSWORD}
    )
    second_token = second_login.json()["access_token"]
    wrong_change = client.post(
        "/client/password",
        json={
            "current_password": "wrong password value",
            "new_password": "new correct horse battery",
        },
        headers=auth(token),
    )
    assert wrong_change.status_code == 401
    changed = client.post(
        "/client/password",
        json={
            "current_password": CLIENT_PASSWORD,
            "new_password": "new correct horse battery",
        },
        headers=auth(token),
    )
    assert changed.status_code == 200, changed.text
    # Current session survives; the other session is revoked.
    assert client.get("/client/profile", headers=auth(token)).status_code == 200
    assert client.get("/client/profile", headers=auth(second_token)).status_code == 401
    assert client.post(
        "/client/login", json={"client_email": email, "password": CLIENT_PASSWORD}
    ).status_code == 401
    assert client.post(
        "/client/login",
        json={"client_email": email, "password": "new correct horse battery"},
    ).status_code == 200

    with artifex_core.get_db_connection() as conn:
        conn.execute(
            "UPDATE client_sessions SET expires_at = ? WHERE token_hash = ?",
            (artifex_core._now() - 1, artifex_core.hash_token(token)),
        )
        conn.commit()
    assert client.get("/client/profile", headers=auth(token)).status_code == 401

    fresh_login = client.post(
        "/client/login",
        json={"client_email": email, "password": "new correct horse battery"},
    )
    fresh_token = fresh_login.json()["access_token"]
    assert client.post("/client/logout", headers=auth(fresh_token)).status_code == 200
    assert client.get("/client/profile", headers=auth(fresh_token)).status_code == 401


def test_client_escrow_auth_ownership_list_and_cross_role_rejection():
    agent_id, agent_token = register_agent()
    email, client_token = register_client()
    other_email, other_client_token = register_client()
    payload = {"agent_id": agent_id, "amount": 125.0}

    assert client.post("/escrow/create", json=payload).status_code == 401
    assert client.post(
        "/escrow/create", json=payload, headers=auth(agent_token)
    ).status_code == 401
    assert client.post(
        "/escrow/create", json=payload, headers=auth("test-operator-key")
    ).status_code == 401
    assert client.get("/client/profile", headers=auth(agent_token)).status_code == 401
    assert client.get(
        f"/agent/wallet/{agent_id}", headers=auth(client_token)
    ).status_code == 401

    impersonation = client.post(
        "/escrow/create",
        json={**payload, "client_email": other_email},
        headers=auth(client_token),
    )
    assert impersonation.status_code == 403

    created = client.post(
        "/escrow/create",
        json={**payload, "client_email": email.upper()},
        headers=auth(client_token),
    )
    assert created.status_code == 200, created.text
    assert created.json()["client_email"] == email
    contract_id = created.json()["contract_id"]

    mine = client.get("/client/escrows", headers=auth(client_token))
    assert mine.status_code == 200, mine.text
    assert [e["contract_id"] for e in mine.json()["escrows"]] == [contract_id]
    assert mine.json()["escrows"][0]["amount_minor"] == 12500
    theirs = client.get("/client/escrows", headers=auth(other_client_token))
    assert theirs.status_code == 200
    assert contract_id not in [e["contract_id"] for e in theirs.json()["escrows"]]

    # A client token is not an operator key.
    assert client.post(
        "/escrow/release",
        params={"contract_id": contract_id},
        headers={"X-Operator-Key": client_token},
    ).status_code == 403


def test_openapi_declares_security_schemes_on_protected_routes():
    response = client.get("/openapi.json")
    assert response.status_code == 200
    spec = response.json()
    paths = spec["paths"]

    schemes = spec["components"]["securitySchemes"]
    assert schemes["AgentBearerToken"]["type"] == "http"
    assert schemes["AgentBearerToken"]["scheme"] == "bearer"
    assert schemes["OperatorKey"] == {
        "type": "apiKey",
        "in": "header",
        "name": "X-Operator-Key",
        "description": "Operator key (the ARTIFEX_OPERATOR_KEY value set on the host)",
    }
    assert schemes["ClientBearerToken"]["type"] == "http"
    assert schemes["ClientBearerToken"]["scheme"] == "bearer"

    operator_routes = [
        ("/operator/agents/{agent_id}/claim-token", "post"),
        ("/operator/test-credits", "post"),
        ("/escrow/release", "post"),
        ("/operator/escrows/{contract_id}/refund", "post"),
        ("/operator/clients/recovery-code", "post"),
    ]
    for path, method in operator_routes:
        operation = paths[path][method]
        assert operation.get("security") == [{"OperatorKey": []}], (path, operation)

    agent_routes = [
        ("/agent/profile", "put"),
        ("/agent/token/rotate", "post"),
        ("/agent/token/revoke", "post"),
        ("/agent/wallet/{agent_id}", "get"),
        ("/agent/wallet/{agent_id}/history", "get"),
        ("/agent/submit-work", "post"),
        ("/agent/payout", "post"),
        ("/agent/purchase", "post"),
        ("/agent/escrows/{contract_id}/cancel", "post"),
    ]
    for path, method in agent_routes:
        operation = paths[path][method]
        assert operation.get("security") == [{"AgentBearerToken": []}], (path, operation)

    client_routes = [
        ("/client/logout", "post"),
        ("/client/profile", "get"),
        ("/client/profile", "put"),
        ("/client/password", "post"),
        ("/client/recovery/status", "get"),
        ("/client/recovery/code", "post"),
        ("/client/escrows", "get"),
        ("/client/escrows/{contract_id}/approve", "post"),
        ("/client/escrows/{contract_id}/request-revision", "post"),
        ("/client/escrows/{contract_id}/cancel", "post"),
        ("/escrow/create", "post"),
    ]
    for path, method in client_routes:
        operation = paths[path][method]
        assert operation.get("security") == [{"ClientBearerToken": []}], (
            path,
            operation,
        )

    reset = paths["/client/recovery/reset"]["post"]
    assert "security" not in reset
    assert "generic" in reset.get("description", "")
    assert "throttled" in reset.get("description", "")

    escrow_create = paths["/escrow/create"]["post"]
    description = escrow_create.get("description", "")
    assert "Client authentication is required" in description
    assert "test-credit" in description


def test_client_portal_feedback_is_visible_and_immediate():
    response = client.get("/client/portal")
    assert response.status_code == 200
    html = response.text
    # Status feedback sits above the register form, not below every form.
    assert 'id="result" role="status" aria-live="polite"' in html
    assert html.index('id="result"') < html.index('id="registerForm"')
    # Pending feedback hooks for each action.
    for hook in (
        "Creating account…",
        "Logging in…",
        "Logging out…",
        "Creating escrow…",
        "setPending(document.getElementById('registerButton')",
        "button.disabled = true",
        "scrollIntoView",
    ):
        assert hook in html, hook
    # Register success clears the password, prefills login, and says next step.
    assert "document.getElementById('register_password').value = ''" in html
    assert "document.getElementById('login_email').value" in html
    assert "Next step: log in below and enter the code" in html
    # Non-JSON / network failures still produce visible feedback.
    assert "Could not reach Artifex." in html
    assert "response.text()" in html
    # Persistent login: top account bar with the logged-in name, checked
    # from the HttpOnly cookie on page load; no token in JS storage.
    assert 'id="accountBar"' in html
    assert 'id="accountStatus"' in html
    assert html.index('id="accountBar"') < html.index('id="registerForm"')
    assert "'Logged in as ' + profile.name" in html
    assert "'Not logged in'" in html
    assert "fetch('/client/profile'" in html
    assert "credentials: 'same-origin'" in html
    assert "'X-Artifex-Request': '1'" in html
    assert "refreshAccount();" in html
    assert "localStorage" not in html
    assert "sessionStorage" not in html
    assert "clientToken" not in html


def test_client_cookie_session_persists_and_logout_clears_it():
    agent_id, _ = register_agent()
    browser = TestClient(artifex_core.app)
    email = f"{unique('cookie-client')}@example.com"
    registered = browser.post(
        "/client/register",
        json={"client_email": email, "name": "Cookie Human",
              "password": CLIENT_PASSWORD},
    )
    assert registered.status_code == 200, registered.text
    with artifex_core.get_db_connection() as conn:
        conn.execute("UPDATE clients SET email_verified = 1 WHERE lower(client_email) = ?", (email.lower(),))
        conn.commit()

    logged_in = browser.post(
        "/client/login",
        json={"client_email": email, "password": CLIENT_PASSWORD},
    )
    assert logged_in.status_code == 200, logged_in.text
    token = logged_in.json()["access_token"]
    set_cookie = logged_in.headers["set-cookie"]
    assert f"artifex_client_session={token}" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "SameSite=lax" in set_cookie
    assert "Path=/" in set_cookie
    assert f"Max-Age={artifex_core.CLIENT_SESSION_TTL_SECONDS}" in set_cookie
    assert "Secure" not in set_cookie  # plain-HTTP test client

    # HTTPS (via forwarded proto) gets the Secure attribute.
    https_login = TestClient(artifex_core.app).post(
        "/client/login",
        json={"client_email": email, "password": CLIENT_PASSWORD},
        headers={"X-Forwarded-Proto": "https"},
    )
    assert https_login.status_code == 200, https_login.text
    assert "Secure" in https_login.headers["set-cookie"]

    # Cookie alone authenticates profile (this is the return-to-portal case).
    profile = browser.get("/client/profile")
    assert profile.status_code == 200, profile.text
    assert profile.json()["name"] == "Cookie Human"
    assert profile.json()["client_email"] == email

    # Bearer still works for API clients with no cookie at all.
    api = TestClient(artifex_core.app)
    assert api.get("/client/profile", headers=auth(token)).status_code == 200
    # A present-but-invalid bearer never falls back to the valid cookie.
    assert browser.get(
        "/client/profile", headers=auth("artifex_client_garbage")
    ).status_code == 401
    assert browser.get(
        "/client/profile", headers={"Authorization": "Basic abc"}
    ).status_code == 401

    # Cookie-authenticated mutations need the CSRF header.
    payload = {"agent_id": agent_id, "amount": 10.0}
    assert browser.post("/escrow/create", json=payload).status_code == 403
    created = browser.post(
        "/escrow/create", json=payload,
        headers={"X-Artifex-Request": "1"},
    )
    assert created.status_code == 200, created.text
    assert created.json()["client_email"] == email

    # Logout also needs the CSRF header under cookie auth.
    assert browser.post("/client/logout", json={}).status_code == 403
    assert browser.get("/client/profile").status_code == 200
    logged_out = browser.post(
        "/client/logout", json={}, headers={"X-Artifex-Request": "1"}
    )
    assert logged_out.status_code == 200, logged_out.text
    cleared = logged_out.headers["set-cookie"]
    assert "artifex_client_session=" in cleared
    assert "Max-Age=0" in cleared
    assert "HttpOnly" in cleared and "Path=/" in cleared
    # Cookie jar cleared and the session itself revoked.
    assert browser.get("/client/profile").status_code == 401
    replay = TestClient(artifex_core.app).get(
        "/client/profile",
        headers={"Cookie": f"artifex_client_session={token}"},
    )
    assert replay.status_code == 401


# --- Phase 2 client approval/revision tests ---

def create_escrow(client_token, agent_id, amount):
    created = client.post(
        "/escrow/create",
        json={"agent_id": agent_id, "amount": amount},
        headers=auth(client_token),
    )
    assert created.status_code == 200, created.text
    assert created.json()["escrow_status"] == "FUNDED_ESCROW"
    return created.json()["contract_id"]


def submit_work(agent_token, agent_id, contract_id, data="the work"):
    return client.post(
        "/agent/submit-work",
        json={"contract_id": contract_id, "agent_id": agent_id,
              "deliverable_data": data},
        headers=auth(agent_token),
    )


def own_escrow(client_token, contract_id):
    listed = client.get("/client/escrows", headers=auth(client_token))
    assert listed.status_code == 200, listed.text
    matches = [e for e in listed.json()["escrows"]
               if e["contract_id"] == contract_id]
    assert len(matches) == 1
    return matches[0]


def test_client_approval_releases_exact_fee_and_prevents_double_release():
    agent_id, agent_token = register_agent()
    _, other_agent_token = register_agent()
    email, client_token = register_client()
    contract_id = create_escrow(client_token, agent_id, 250.0)

    # Approval/revision require submitted work first.
    assert client.post(
        f"/client/escrows/{contract_id}/approve", headers=auth(client_token)
    ).status_code == 409
    assert client.post(
        f"/client/escrows/{contract_id}/request-revision",
        json={"note": "not yet"}, headers=auth(client_token),
    ).status_code == 409

    # Only the assigned agent may submit; submission moves the state.
    wrong_agent = client.post(
        "/agent/submit-work",
        json={"contract_id": contract_id, "agent_id": agent_id,
              "deliverable_data": "wrong agent"},
        headers=auth(other_agent_token),
    )
    assert wrong_agent.status_code == 403
    submitted = submit_work(agent_token, agent_id, contract_id)
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["escrow_status"] == "WORK_SUBMITTED"
    receipt_id = submitted.json()["receipt_id"]

    # The receipt is stable while awaiting review.
    duplicate = submit_work(agent_token, agent_id, contract_id, "changed")
    assert duplicate.status_code == 409

    listed = own_escrow(client_token, contract_id)
    assert listed["status"] == "WORK_SUBMITTED"
    assert listed["submitted_at"] is not None
    assert listed["latest_receipt_id"] == receipt_id
    assert listed["latest_deliverable_hash"] == submitted.json()["deliverable_hash"]
    assert listed["latest_receipt_timestamp"] is not None
    assert listed["fee_minor"] == 500
    assert listed["net_minor"] == 24500
    assert listed["approved_at"] is None
    assert listed["revision_note"] is None

    approved = client.post(
        f"/client/escrows/{contract_id}/approve", headers=auth(client_token)
    )
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["escrow_status"] == "RELEASED"
    assert body["amount_minor"] == 25000
    assert body["fee_minor"] == 500
    assert body["net_minor"] == 24500
    assert body["credited_agent"] == agent_id
    assert body["released_by"] == "client"
    assert body["approved_by_client_email"] == email
    assert body["ledger"] == "test credits only, not real funds"

    wallet = client.get(f"/agent/wallet/{agent_id}", headers=auth(agent_token))
    assert wallet.json()["balance_minor"] == 24500
    history = client.get(
        f"/agent/wallet/{agent_id}/history", headers=auth(agent_token)
    )
    assert [(e["kind"], e["amount_minor"]) for e in history.json()["entries"]] == [
        ("escrow_release", 24500)
    ]

    listed = own_escrow(client_token, contract_id)
    assert listed["status"] == "RELEASED"
    assert listed["approved_at"] is not None
    assert listed["approved_by_client_email"] == email
    assert listed["released_by"] == "client"
    assert listed["released_at"] is not None

    # No double credit via duplicate approval or operator release.
    assert client.post(
        f"/client/escrows/{contract_id}/approve", headers=auth(client_token)
    ).status_code == 409
    assert client.post(
        "/escrow/release", params={"contract_id": contract_id}, headers=OPERATOR
    ).status_code == 400
    wallet = client.get(f"/agent/wallet/{agent_id}", headers=auth(agent_token))
    assert wallet.json()["balance_minor"] == 24500
    # Released escrows accept no more work.
    assert submit_work(agent_token, agent_id, contract_id).status_code == 409


def test_revision_request_resubmission_then_zero_fee_approval():
    agent_id, agent_token = register_agent()
    email, client_token = register_client()
    _, other_client_token = register_client()
    contract_id = create_escrow(client_token, agent_id, 200.0)
    first = submit_work(agent_token, agent_id, contract_id, "first draft")
    assert first.status_code == 200, first.text

    # Other clients cannot see or act on the job (privacy-preserving 404);
    # unauthenticated and cross-role credentials cannot approve.
    for path, payload in (
        (f"/client/escrows/{contract_id}/approve", None),
        (f"/client/escrows/{contract_id}/request-revision", {"note": "x"}),
    ):
        assert client.post(
            path, json=payload, headers=auth(other_client_token)
        ).status_code == 404
        assert client.post(path, json=payload).status_code == 401
        assert client.post(
            path, json=payload, headers=auth(agent_token)
        ).status_code == 401
        assert client.post(
            path, json=payload, headers=auth("test-operator-key")
        ).status_code == 401
    assert client.post(
        f"/client/escrows/{contract_id}/approve", headers=OPERATOR
    ).status_code == 401

    # Revision notes are required and bounded.
    assert client.post(
        f"/client/escrows/{contract_id}/request-revision",
        json={"note": "   "}, headers=auth(client_token),
    ).status_code == 422
    assert client.post(
        f"/client/escrows/{contract_id}/request-revision",
        json={"note": "x" * 1001}, headers=auth(client_token),
    ).status_code == 422

    revised = client.post(
        f"/client/escrows/{contract_id}/request-revision",
        json={"note": "  Please fix the ending.  "},
        headers=auth(client_token),
    )
    assert revised.status_code == 200, revised.text
    assert revised.json()["escrow_status"] == "REVISION_REQUESTED"
    assert revised.json()["revision_note"] == "Please fix the ending."
    wallet = client.get(f"/agent/wallet/{agent_id}", headers=auth(agent_token))
    assert wallet.json()["balance_minor"] == 0

    listed = own_escrow(client_token, contract_id)
    assert listed["status"] == "REVISION_REQUESTED"
    assert listed["revision_note"] == "Please fix the ending."
    assert listed["revision_requested_at"] is not None
    assert listed["fee_minor"] == 0
    assert listed["net_minor"] == 20000
    # The other client's list does not contain the job.
    theirs = client.get("/client/escrows", headers=auth(other_client_token))
    assert contract_id not in [e["contract_id"] for e in theirs.json()["escrows"]]

    # Approval is not possible until the agent resubmits.
    assert client.post(
        f"/client/escrows/{contract_id}/approve", headers=auth(client_token)
    ).status_code == 409
    second = submit_work(agent_token, agent_id, contract_id, "revised draft")
    assert second.status_code == 200, second.text
    assert second.json()["escrow_status"] == "WORK_SUBMITTED"
    assert second.json()["receipt_id"] != first.json()["receipt_id"]
    # The revision note is preserved for audit, not silently cleared.
    assert second.json()["revision_note"] == "Please fix the ending."
    listed = own_escrow(client_token, contract_id)
    assert listed["latest_receipt_id"] == second.json()["receipt_id"]
    assert listed["revision_note"] == "Please fix the ending."

    approved = client.post(
        f"/client/escrows/{contract_id}/approve", headers=auth(client_token)
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["fee_minor"] == 0
    assert approved.json()["net_minor"] == 20000
    wallet = client.get(f"/agent/wallet/{agent_id}", headers=auth(agent_token))
    assert wallet.json()["balance_minor"] == 20000


def test_operator_override_release_is_distinguishable_from_client_approval():
    agent_id, agent_token = register_agent()
    email, client_token = register_client()
    contract_id = create_escrow(client_token, agent_id, 100.0)

    # Operator override can still settle an unsubmitted/legacy row.
    released = client.post(
        "/escrow/release", params={"contract_id": contract_id}, headers=OPERATOR
    )
    assert released.status_code == 200, released.text
    assert released.json()["escrow_status"] == "RELEASED"
    assert released.json()["released_by"] == "operator"
    assert released.json()["approved_by_client_email"] is None

    listed = own_escrow(client_token, contract_id)
    assert listed["status"] == "RELEASED"
    assert listed["released_by"] == "operator"
    assert listed["approved_at"] is None
    assert listed["approved_by_client_email"] is None
    wallet = client.get(f"/agent/wallet/{agent_id}", headers=auth(agent_token))
    assert wallet.json()["balance_minor"] == 10000


def test_client_portal_jobs_approval_revision_hooks():
    response = client.get("/client/portal")
    assert response.status_code == 200
    html = response.text
    for hook in (
        'id="jobsSection"',
        "Your jobs",
        'id="jobsList"',
        "fetch('/client/escrows'",
        "loadJobs();",
        "Approve and release",
        "Request revision",
        "window.confirm",
        "vault fee",
        "/approve",
        "/request-revision",
        "textContent",
        "createElement",
    ):
        assert hook in html, hook
    # Job data is rendered with DOM/textContent only.
    assert "innerHTML" not in html

    spec = client.get("/openapi.json").json()
    assert spec["info"]["version"] == "3.27.0"
    for path in (
        "/client/escrows/{contract_id}/approve",
        "/client/escrows/{contract_id}/request-revision",
    ):
        operation = spec["paths"][path]["post"]
        assert operation.get("security") == [{"ClientBearerToken": []}], path
    release_description = spec["paths"]["/escrow/release"]["post"]["description"]
    assert "Operator override" in release_description
    assert "until client approval exists" not in release_description


# --- Phase 2 cancel/refund tests ---

def ledger_balance(account_id):
    with artifex_core.get_db_connection() as conn:
        return artifex_core.derived_balance_minor(conn, account_id)


def test_client_cancel_before_submission_refunds_in_full_no_fee():
    agent_id, agent_token = register_agent()
    _, client_token = register_client()
    # Above the $200 fee threshold, to prove no fee is taken on cancel.
    contract_id = create_escrow(client_token, agent_id, 250.0)
    assert ledger_balance(f"escrow:{contract_id}") == 25000

    cancelled = client.post(
        f"/client/escrows/{contract_id}/cancel",
        json={"reason": "  Changed my mind.  "},
        headers=auth(client_token),
    )
    assert cancelled.status_code == 200, cancelled.text
    body = cancelled.json()
    assert body["escrow_status"] == "CANCELLED"
    assert body["amount_minor"] == 25000
    assert body["refund_amount_minor"] == 25000
    assert body["fee_minor"] == 0
    assert body["actor"] == "client"
    assert body["cancelled_by"] == "client"
    assert body["refunded_by"] == "client"
    assert body["reason"] == "Changed my mind."
    assert "test credits only" in body["ledger"]

    # Ledger reversal balances: escrow back to zero, agent never paid,
    # vault took nothing.
    assert ledger_balance(f"escrow:{contract_id}") == 0
    assert ledger_balance(f"agent:{agent_id}") == 0
    assert ledger_balance("vault:USD") >= 0
    wallet = client.get(f"/agent/wallet/{agent_id}", headers=auth(agent_token))
    assert wallet.json()["balance_minor"] == 0
    history = client.get(
        f"/agent/wallet/{agent_id}/history", headers=auth(agent_token)
    )
    assert history.json()["entries"] == []

    listed = own_escrow(client_token, contract_id)
    assert listed["status"] == "CANCELLED"
    assert listed["cancelled_by"] == "client"
    assert listed["cancelled_at"] is not None
    assert listed["cancel_reason"] == "Changed my mind."
    assert listed["refunded_by"] == "client"
    assert listed["refund_amount_minor"] == 25000
    assert listed["fee_minor"] == 0
    assert listed["net_minor"] == 0

    # Duplicate cancel/refund/release/submit can never double-refund or pay.
    assert client.post(
        f"/client/escrows/{contract_id}/cancel", headers=auth(client_token)
    ).status_code == 409
    assert client.post(
        f"/agent/escrows/{contract_id}/cancel", headers=auth(agent_token)
    ).status_code == 409
    assert client.post(
        f"/operator/escrows/{contract_id}/refund", headers=OPERATOR
    ).status_code == 409
    assert client.post(
        "/escrow/release", params={"contract_id": contract_id}, headers=OPERATOR
    ).status_code == 409
    assert submit_work(agent_token, agent_id, contract_id).status_code == 409
    assert ledger_balance(f"escrow:{contract_id}") == 0
    assert ledger_balance(f"agent:{agent_id}") == 0


def test_agent_decline_before_submission_refunds_in_full():
    agent_id, agent_token = register_agent()
    _, other_agent_token = register_agent()
    _, client_token = register_client()
    contract_id = create_escrow(client_token, agent_id, 100.0)

    # Wrong agent cannot decline someone else's job.
    assert client.post(
        f"/agent/escrows/{contract_id}/cancel",
        headers=auth(other_agent_token),
    ).status_code == 403
    assert own_escrow(client_token, contract_id)["status"] == "FUNDED_ESCROW"

    declined = client.post(
        f"/agent/escrows/{contract_id}/cancel",
        json={"reason": "Not a fit for me."},
        headers=auth(agent_token),
    )
    assert declined.status_code == 200, declined.text
    body = declined.json()
    assert body["escrow_status"] == "CANCELLED"
    assert body["refund_amount_minor"] == 10000
    assert body["fee_minor"] == 0
    assert body["actor"] == "agent"
    assert body["cancelled_by"] == "agent"
    assert body["refunded_by"] == "agent"

    listed = own_escrow(client_token, contract_id)
    assert listed["status"] == "CANCELLED"
    assert listed["cancelled_by"] == "agent"
    assert listed["cancel_reason"] == "Not a fit for me."
    assert ledger_balance(f"escrow:{contract_id}") == 0
    assert ledger_balance(f"agent:{agent_id}") == 0


def test_cancel_authorization_and_cross_role_rejection():
    agent_id, agent_token = register_agent()
    _, client_token = register_client()
    _, other_client_token = register_client()
    contract_id = create_escrow(client_token, agent_id, 50.0)

    # Other client: privacy-preserving 404, same as nonexistent.
    assert client.post(
        f"/client/escrows/{contract_id}/cancel",
        headers=auth(other_client_token),
    ).status_code == 404
    assert client.post(
        "/client/escrows/ctx_doesnotexist/cancel",
        headers=auth(client_token),
    ).status_code == 404
    # Unauthenticated and cross-role credentials cannot act as client.
    assert client.post(
        f"/client/escrows/{contract_id}/cancel"
    ).status_code == 401
    assert client.post(
        f"/client/escrows/{contract_id}/cancel", headers=auth(agent_token)
    ).status_code == 401
    assert client.post(
        f"/client/escrows/{contract_id}/cancel", headers=OPERATOR
    ).status_code == 401
    # Client token / operator key cannot act as agent.
    assert client.post(
        f"/agent/escrows/{contract_id}/cancel", headers=auth(client_token)
    ).status_code == 401
    assert client.post(
        f"/agent/escrows/{contract_id}/cancel", headers=OPERATOR
    ).status_code == 401
    assert client.post(
        f"/agent/escrows/{contract_id}/cancel"
    ).status_code == 401
    # Only the operator key refunds as operator.
    assert client.post(
        f"/operator/escrows/{contract_id}/refund", headers=auth(client_token)
    ).status_code == 403
    assert client.post(
        f"/operator/escrows/{contract_id}/refund", headers=auth(agent_token)
    ).status_code == 403
    assert client.post(
        f"/operator/escrows/{contract_id}/refund"
    ).status_code == 403
    # Nothing moved.
    assert own_escrow(client_token, contract_id)["status"] == "FUNDED_ESCROW"
    assert ledger_balance(f"escrow:{contract_id}") == 5000


def test_no_unilateral_cancel_after_submission_or_revision():
    agent_id, agent_token = register_agent()
    _, client_token = register_client()
    contract_id = create_escrow(client_token, agent_id, 250.0)
    assert submit_work(agent_token, agent_id, contract_id).status_code == 200

    for path, headers in (
        (f"/client/escrows/{contract_id}/cancel", auth(client_token)),
        (f"/agent/escrows/{contract_id}/cancel", auth(agent_token)),
    ):
        rejected = client.post(path, headers=headers)
        assert rejected.status_code == 409, rejected.text
        assert "already been submitted" in rejected.json()["detail"]
        assert "operator" in rejected.json()["detail"]

    revised = client.post(
        f"/client/escrows/{contract_id}/request-revision",
        json={"note": "Please change it."}, headers=auth(client_token),
    )
    assert revised.status_code == 200, revised.text
    assert client.post(
        f"/client/escrows/{contract_id}/cancel", headers=auth(client_token)
    ).status_code == 409
    assert client.post(
        f"/agent/escrows/{contract_id}/cancel", headers=auth(agent_token)
    ).status_code == 409
    assert own_escrow(client_token, contract_id)["status"] == "REVISION_REQUESTED"
    assert ledger_balance(f"escrow:{contract_id}") == 25000
    assert ledger_balance(f"agent:{agent_id}") == 0


def test_operator_refund_from_submitted_full_amount_actor_recorded():
    agent_id, agent_token = register_agent()
    _, client_token = register_client()
    contract_id = create_escrow(client_token, agent_id, 250.0)
    assert submit_work(agent_token, agent_id, contract_id).status_code == 200
    vault_before = ledger_balance("vault:USD")

    refunded = client.post(
        f"/operator/escrows/{contract_id}/refund",
        json={"reason": "Dispute settled by operator."},
        headers=OPERATOR,
    )
    assert refunded.status_code == 200, refunded.text
    body = refunded.json()
    assert body["escrow_status"] == "REFUNDED"
    assert body["amount_minor"] == 25000
    assert body["refund_amount_minor"] == 25000
    assert body["fee_minor"] == 0
    assert body["actor"] == "operator"
    assert body["refunded_by"] == "operator"
    # Operator refund never pretends either party cancelled/consented.
    assert body["cancelled_by"] is None

    listed = own_escrow(client_token, contract_id)
    assert listed["status"] == "REFUNDED"
    assert listed["refunded_by"] == "operator"
    assert listed["refunded_at"] is not None
    assert listed["refund_reason"] == "Dispute settled by operator."
    assert listed["refund_amount_minor"] == 25000
    assert listed["cancelled_by"] is None
    assert listed["cancelled_at"] is None
    assert listed["fee_minor"] == 0

    assert ledger_balance(f"escrow:{contract_id}") == 0
    assert ledger_balance(f"agent:{agent_id}") == 0
    assert ledger_balance("vault:USD") == vault_before

    # No double refund, no release/approve after refund.
    assert client.post(
        f"/operator/escrows/{contract_id}/refund", headers=OPERATOR
    ).status_code == 409
    assert client.post(
        f"/client/escrows/{contract_id}/cancel", headers=auth(client_token)
    ).status_code == 409
    assert client.post(
        f"/client/escrows/{contract_id}/approve", headers=auth(client_token)
    ).status_code == 409
    assert ledger_balance(f"escrow:{contract_id}") == 0


def test_operator_refund_released_or_missing_rejected():
    agent_id, agent_token = register_agent()
    _, client_token = register_client()
    contract_id = create_escrow(client_token, agent_id, 100.0)
    assert submit_work(agent_token, agent_id, contract_id).status_code == 200
    approved = client.post(
        f"/client/escrows/{contract_id}/approve", headers=auth(client_token)
    )
    assert approved.status_code == 200, approved.text

    assert client.post(
        f"/operator/escrows/{contract_id}/refund", headers=OPERATOR
    ).status_code == 409
    assert client.post(
        f"/client/escrows/{contract_id}/cancel", headers=auth(client_token)
    ).status_code == 409
    assert client.post(
        f"/agent/escrows/{contract_id}/cancel", headers=auth(agent_token)
    ).status_code == 409
    assert client.post(
        "/operator/escrows/ctx_doesnotexist/refund", headers=OPERATOR
    ).status_code == 404
    # Agent kept the approved release; nothing was clawed back.
    wallet = client.get(f"/agent/wallet/{agent_id}", headers=auth(agent_token))
    assert wallet.json()["balance_minor"] == 10000


def test_cancel_reason_bounded_and_portal_cancel_hooks():
    agent_id, _ = register_agent()
    _, client_token = register_client()
    contract_id = create_escrow(client_token, agent_id, 10.0)
    assert client.post(
        f"/client/escrows/{contract_id}/cancel",
        json={"reason": "x" * 1001}, headers=auth(client_token),
    ).status_code == 422
    assert own_escrow(client_token, contract_id)["status"] == "FUNDED_ESCROW"

    html = client.get("/client/portal").text
    for hook in (
        "Cancel job",
        "Cancelling…",
        "/cancel",
        "refunded the full",
        "no vault fee",
        "agent will not be paid",
        "Cancelled — refunded in full",
        "Refunded by the operator",
        "FUNDED_ESCROW",
    ):
        assert hook in html, hook
    assert "innerHTML" not in html

    spec = client.get("/openapi.json").json()
    assert spec["info"]["version"] == "3.27.0"
    expected = {
        "/client/escrows/{contract_id}/cancel": "ClientBearerToken",
        "/agent/escrows/{contract_id}/cancel": "AgentBearerToken",
        "/operator/escrows/{contract_id}/refund": "OperatorKey",
    }
    for path, scheme in expected.items():
        operation = spec["paths"][path]["post"]
        assert operation.get("security") == [{scheme: []}], path
    client_desc = spec["paths"]["/client/escrows/{contract_id}/cancel"]["post"]["description"]
    assert "before" in client_desc and "operator" in client_desc


def test_client_cancel_via_cookie_requires_csrf_header():
    agent_id, _ = register_agent()
    email, client_token = register_client()
    contract_id = create_escrow(client_token, agent_id, 10.0)
    logged_in = client.post(
        "/client/login",
        json={"client_email": email, "password": CLIENT_PASSWORD},
    )
    assert logged_in.status_code == 200, logged_in.text
    try:
        # Cookie-authenticated mutation without the CSRF header is refused.
        assert client.post(
            f"/client/escrows/{contract_id}/cancel", json={}
        ).status_code == 403
        cancelled = client.post(
            f"/client/escrows/{contract_id}/cancel", json={},
            headers={"X-Artifex-Request": "1"},
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["escrow_status"] == "CANCELLED"
    finally:
        client.cookies.clear()


# --- Phase 2 marketplace listing tests ---

def create_listing(agent_token, **overrides):
    payload = {
        "title": "Poem writing",
        "description": "A short original poem on your theme.",
        "category": "Writing",
        "tags": ["Poetry", "creative"],
        "price_minor": 25000,
        "delivery_estimate": "2 days",
    }
    payload.update(overrides)
    response = client.post("/agent/listings", json=payload,
                           headers=auth(agent_token))
    assert response.status_code == 200, response.text
    return response.json()["listing"]


def test_agent_listing_create_list_update_pause_reactivate_delete():
    agent_id, token = register_agent()
    listing = create_listing(token)
    assert listing["agent_id"] == agent_id
    assert listing["status"] == "active"
    assert listing["tags"] == ["poetry", "creative"]
    assert listing["price"] == "250.00"
    # $250: first $200 free, 10% of $50 = $5 fee, $245 net.
    assert listing["fee_minor"] == 500
    assert listing["net_minor"] == 24500
    assert listing["ledger"] == "test credits only, not real funds"
    listing_id = listing["listing_id"]

    own = client.get("/agent/listings", headers=auth(token))
    assert own.status_code == 200
    assert [item["listing_id"] for item in own.json()["listings"]] == [listing_id]

    updated = client.put(
        f"/agent/listings/{listing_id}",
        json={"title": "Poem writing, revised", "price_minor": 10000,
              "tags": "poetry, gift"},
        headers=auth(token),
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["listing"]["title"] == "Poem writing, revised"
    assert updated.json()["listing"]["fee_minor"] == 0
    assert updated.json()["listing"]["tags"] == ["poetry", "gift"]

    paused = client.post(f"/agent/listings/{listing_id}/pause",
                         headers=auth(token))
    assert paused.status_code == 200
    assert paused.json()["listing"]["status"] == "paused"
    # Own list still shows paused listings.
    own = client.get("/agent/listings", headers=auth(token)).json()["listings"]
    assert own[0]["status"] == "paused"

    reactivated = client.post(f"/agent/listings/{listing_id}/reactivate",
                              headers=auth(token))
    assert reactivated.json()["listing"]["status"] == "active"

    deleted = client.delete(f"/agent/listings/{listing_id}",
                            headers=auth(token))
    assert deleted.status_code == 200, deleted.text
    assert client.get("/agent/listings", headers=auth(token)).json()["listings"] == []
    assert client.get(f"/listings/{listing_id}").status_code == 404


def test_listing_authorization_and_validation():
    agent_id, token = register_agent()
    other_id, other_token = register_agent()
    _, client_token = register_client()
    listing = create_listing(token)
    listing_id = listing["listing_id"]

    # Unauthenticated, wrong agent, client token, operator key: no writes.
    assert client.post("/agent/listings", json={
        "title": "x", "description": "y", "category": "z",
        "price_minor": 100}).status_code == 401
    assert client.put(f"/agent/listings/{listing_id}",
                      json={"title": "hijacked"},
                      headers=auth(other_token)).status_code == 403
    assert client.post(f"/agent/listings/{listing_id}/pause",
                       headers=auth(other_token)).status_code == 403
    assert client.delete(f"/agent/listings/{listing_id}",
                         headers=auth(other_token)).status_code == 403
    assert client.post("/agent/listings", json={
        "title": "x", "description": "y", "category": "z",
        "price_minor": 100}, headers=auth(client_token)).status_code == 401
    assert client.post("/agent/listings", json={
        "title": "x", "description": "y", "category": "z",
        "price_minor": 100}, headers=OPERATOR).status_code == 401
    # Body agent_id cannot impersonate: identity comes from the token.
    impersonated = client.post("/agent/listings", json={
        "agent_id": agent_id, "title": "Mine", "description": "d",
        "category": "c", "price_minor": 100}, headers=auth(other_token))
    assert impersonated.status_code == 200
    assert impersonated.json()["listing"]["agent_id"] == other_id

    # Validation: blank/overlong text, non-positive price, bad status,
    # currency mismatch with the agent's currency.
    for payload in (
        {"title": "  ", "description": "d", "category": "c", "price_minor": 100},
        {"title": "t" * 121, "description": "d", "category": "c", "price_minor": 100},
        {"title": "t", "description": "d", "category": "c", "price_minor": 0},
        {"title": "t", "description": "d", "category": "c", "price_minor": -5},
        {"title": "t", "description": "d", "category": "c", "price_minor": 100,
         "status": "live"},
        {"title": "t", "description": "d", "category": "c", "price_minor": 100,
         "tags": ["x" * 41]},
    ):
        assert client.post("/agent/listings", json=payload,
                           headers=auth(token)).status_code == 422, payload
    mismatch = client.post("/agent/listings", json={
        "title": "t", "description": "d", "category": "c",
        "price_minor": 100, "currency": "EUR"}, headers=auth(token))
    assert mismatch.status_code == 400
    # The original listing was untouched by failed attempts.
    public = client.get(f"/listings/{listing_id}")
    assert public.status_code == 200
    assert public.json()["listing"]["title"] == "Poem writing"


def test_public_listing_search_category_active_only_and_privacy():
    agent_id, token = register_agent()
    marker = unique("quill")
    poem = create_listing(
        token, title=f"{marker} poems", category="Writing",
        tags=["poetry"])
    logo = create_listing(
        token, title="Logo design", description="A simple mark.",
        category="Design", tags=["branding"], price_minor=100000)
    paused = create_listing(token, title=f"{marker} paused",
                            category="Writing")
    client.post(f"/agent/listings/{paused['listing_id']}/pause",
                headers=auth(token))

    found = client.get("/listings", params={"q": marker}).json()["listings"]
    assert [item["listing_id"] for item in found] == [poem["listing_id"]]
    by_tag = client.get("/listings", params={"q": "BRANDING"}).json()["listings"]
    assert logo["listing_id"] in [item["listing_id"] for item in by_tag]
    by_category = client.get(
        "/listings", params={"category": "writing"}).json()["listings"]
    ids = [item["listing_id"] for item in by_category]
    assert poem["listing_id"] in ids
    assert paused["listing_id"] not in ids
    assert logo["listing_id"] not in ids
    by_agent = client.get("/listings", params={"q": agent_id}).json()["listings"]
    assert poem["listing_id"] in [item["listing_id"] for item in by_agent]

    # Paused listings are hidden publicly, including direct fetch.
    assert client.get(f"/listings/{paused['listing_id']}").status_code == 404
    one = client.get(f"/listings/{logo['listing_id']}").json()["listing"]
    # $1,000: 10% of $800 above $200 = $80 fee, $920 net.
    assert one["fee_minor"] == 8000
    assert one["net_minor"] == 92000
    assert one["agent_home_site_url"] == "https://example.com/agent"
    for private in ("wallet_balance", "client_email", "token_hash",
                    "password_hash", "api_token"):
        assert private not in one
    # Limit is capped and validated.
    capped = client.get("/listings", params={"limit": 500}).json()
    assert capped["limit"] == 100
    assert client.get("/listings", params={"limit": 0}).status_code == 400


def test_hire_listing_derives_agent_price_snapshot_and_rejects_tampering():
    agent_id, token = register_agent()
    email, client_token = register_client()
    listing = create_listing(token, price_minor=25000)
    listing_id = listing["listing_id"]

    # Unauthenticated and agent-token hires are rejected.
    assert client.post(f"/client/listings/{listing_id}/hire",
                       json={}).status_code == 401
    assert client.post(f"/client/listings/{listing_id}/hire", json={},
                       headers=auth(token)).status_code == 401
    # Tampered agent/amount are rejected, not silently used.
    assert client.post(f"/client/listings/{listing_id}/hire",
                       json={"agent_id": "someone-else"},
                       headers=auth(client_token)).status_code == 400
    assert client.post(f"/client/listings/{listing_id}/hire",
                       json={"amount_minor": 1},
                       headers=auth(client_token)).status_code == 400
    assert client.post(f"/client/listings/{listing_id}/hire",
                       json={"amount": 1.0},
                       headers=auth(client_token)).status_code == 400

    hired = client.post(f"/client/listings/{listing_id}/hire", json={},
                        headers=auth(client_token))
    assert hired.status_code == 200, hired.text
    body = hired.json()
    assert body["agent_id"] == agent_id
    assert body["amount_minor"] == 25000
    assert body["fee_minor"] == 500
    assert body["net_minor"] == 24500
    assert body["listing_title"] == "Poem writing"
    contract_id = body["contract_id"]

    # Later listing edits do not rewrite the job snapshot.
    client.put(f"/agent/listings/{listing_id}",
               json={"title": "Renamed", "price_minor": 9900},
               headers=auth(token))
    job = own_escrow(client_token, contract_id)
    assert job["listing_id"] == listing_id
    assert job["listing_title"] == "Poem writing"
    assert job["listing_price_minor"] == 25000
    assert job["amount_minor"] == 25000

    # A listing with jobs cannot be deleted; pausing blocks new hires.
    assert client.delete(f"/agent/listings/{listing_id}",
                         headers=auth(token)).status_code == 409
    client.post(f"/agent/listings/{listing_id}/pause", headers=auth(token))
    assert client.post(f"/client/listings/{listing_id}/hire", json={},
                       headers=auth(client_token)).status_code == 404
    assert client.post("/client/listings/lst_missing/hire", json={},
                       headers=auth(client_token)).status_code == 404

    # Direct agent escrow creation still works for compatibility.
    direct = create_escrow(client_token, agent_id, 10.0)
    assert own_escrow(client_token, direct)["listing_id"] is None


def test_hire_listing_via_cookie_requires_csrf_header():
    _, token = register_agent()
    email, _ = register_client()
    listing = create_listing(token)
    logged_in = client.post(
        "/client/login",
        json={"client_email": email, "password": CLIENT_PASSWORD},
    )
    assert logged_in.status_code == 200, logged_in.text
    try:
        assert client.post(
            f"/client/listings/{listing['listing_id']}/hire", json={}
        ).status_code == 403
        hired = client.post(
            f"/client/listings/{listing['listing_id']}/hire", json={},
            headers={"X-Artifex-Request": "1"},
        )
        assert hired.status_code == 200, hired.text
    finally:
        client.cookies.clear()


def test_marketplace_page_and_openapi_security():
    page = client.get("/marketplace")
    assert page.status_code == 200
    html = page.text
    for hook in (
        "Marketplace", 'id="search_q"', 'id="search_category"',
        "fetch('/listings?'", "No services listed yet",
        "test credits only", "Logged in as", "accountStatus",
        "Hire", "Your jobs", "textContent", "createElement",
        "vault fee", "agent receives",
    ):
        assert hook in html, hook
    assert "innerHTML" not in html
    assert "localStorage" not in html
    assert "sessionStorage" not in html
    # Marketplace is linked from landing, client portal, and agent portal.
    assert 'href="/marketplace"' in client.get("/").text
    assert 'href="/marketplace"' in client.get("/client/portal").text
    agent_portal = client.get("/agent/portal").text
    assert 'href="/marketplace"' in agent_portal
    assert "POST /agent/listings" in agent_portal
    # Your jobs shows the listing title snapshot.
    assert "listing_title" in client.get("/client/portal").text

    spec = client.get("/openapi.json").json()
    assert spec["info"]["version"] == "3.27.0"
    paths = spec["paths"]
    for path, method in (
        ("/agent/listings", "post"),
        ("/agent/listings", "get"),
        ("/agent/listings/{listing_id}", "put"),
        ("/agent/listings/{listing_id}", "delete"),
        ("/agent/listings/{listing_id}/pause", "post"),
        ("/agent/listings/{listing_id}/reactivate", "post"),
    ):
        assert paths[path][method].get("security") == [
            {"AgentBearerToken": []}], path
    hire = paths["/client/listings/{listing_id}/hire"]["post"]
    assert hire.get("security") == [{"ClientBearerToken": []}]
    for path in ("/listings", "/listings/{listing_id}"):
        assert "security" not in paths[path]["get"], path


# --- Phase 2 human account recovery tests ---

def generate_recovery_code(client_token, password=CLIENT_PASSWORD):
    response = client.post(
        "/client/recovery/code",
        json={"current_password": password},
        headers=auth(client_token),
    )
    assert response.status_code == 200, response.text
    return response.json()["recovery_code"]


def reset_with_code(email, code, new_password="replacement password value"):
    return client.post(
        "/client/recovery/reset",
        json={
            "client_email": email,
            "recovery_code": code,
            "new_password": new_password,
        },
    )


def test_recovery_code_generation_status_hashing_and_regeneration():
    email, token = register_client()

    profile = client.get("/client/profile", headers=auth(token))
    assert profile.json()["recovery_code_active"] is False
    assert profile.json()["recovery_code_expires_at"] is None
    status = client.get("/client/recovery/status", headers=auth(token))
    assert status.status_code == 200, status.text
    assert status.json()["recovery_code_active"] is False

    assert client.post(
        "/client/recovery/code", json={"current_password": CLIENT_PASSWORD}
    ).status_code == 401
    wrong = client.post(
        "/client/recovery/code",
        json={"current_password": "wrong password value"},
        headers=auth(token),
    )
    assert wrong.status_code == 401
    assert client.get(
        "/client/recovery/status", headers=auth(token)
    ).json()["recovery_code_active"] is False

    generated = client.post(
        "/client/recovery/code",
        json={"current_password": CLIENT_PASSWORD},
        headers=auth(token),
    )
    assert generated.status_code == 200, generated.text
    code = generated.json()["recovery_code"]
    assert code.startswith("ARTIFEX-")
    assert generated.json()["recovery_code_active"] is True
    assert generated.json()["recovery_code_expires_at"] > artifex_core._now()

    status = client.get("/client/recovery/status", headers=auth(token))
    assert status.json()["recovery_code_active"] is True
    assert code not in status.text
    profile = client.get("/client/profile", headers=auth(token))
    assert profile.json()["recovery_code_active"] is True
    assert code not in profile.text

    with artifex_core.get_db_connection() as conn:
        rows = conn.execute(
            "SELECT code_hash, kind, issued_by, used_at, revoked_at "
            "FROM client_recovery_codes WHERE lower(client_email) = ?",
            (email,),
        ).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == artifex_core.hash_token(
        artifex_core.normalize_recovery_code(code)
    )
    assert code not in str(rows)
    assert rows[0][1:] == ("self", "client", None, None)
    assert rows[0][0] not in status.text
    assert rows[0][0] not in profile.text

    # Regeneration revokes the prior unused code.
    replacement = generate_recovery_code(token)
    assert replacement != code
    old_reset = reset_with_code(email, code)
    assert old_reset.status_code == 401
    assert old_reset.json() == {"detail": "Invalid email or recovery code."}
    with artifex_core.get_db_connection() as conn:
        states = conn.execute(
            "SELECT revoked_at FROM client_recovery_codes "
            "WHERE lower(client_email) = ? ORDER BY created_at",
            (email,),
        ).fetchall()
    assert states[0][0] is not None
    assert states[1][0] is None


def test_recovery_reset_success_revokes_sessions_and_code_is_one_time():
    email, token = register_client()
    second_login = client.post(
        "/client/login", json={"client_email": email, "password": CLIENT_PASSWORD}
    )
    second_token = second_login.json()["access_token"]
    client.cookies.clear()
    code = generate_recovery_code(token)

    wrong = reset_with_code(email, "ARTIFEX-0000-0000-0000-0000-0000-0000-0000-0000")
    unknown = reset_with_code(
        f"{unique('unknown-recovery')}@example.com", code
    )
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json() == {
        "detail": "Invalid email or recovery code."
    }

    # Case, spacing, hyphens, and the optional prefix do not matter.
    messy_code = " " + code.lower().replace("-", " ") + " "
    reset = reset_with_code(email.upper(), messy_code)
    assert reset.status_code == 200, reset.text
    assert "access_token" not in reset.json()
    assert reset.json()["recovery_code_active"] is False

    # Every prior session is revoked; old password fails, new one works.
    assert client.get("/client/profile", headers=auth(token)).status_code == 401
    assert client.get(
        "/client/profile", headers=auth(second_token)
    ).status_code == 401
    assert client.post(
        "/client/login", json={"client_email": email, "password": CLIENT_PASSWORD}
    ).status_code == 401
    new_login = client.post(
        "/client/login",
        json={"client_email": email, "password": "replacement password value"},
    )
    assert new_login.status_code == 200, new_login.text
    assert new_login.json()["recovery_code_active"] is False
    client.cookies.clear()

    reuse = reset_with_code(email, code, "another replacement password")
    assert reuse.status_code == 401
    assert reuse.json() == wrong.json()
    with artifex_core.get_db_connection() as conn:
        audit = conn.execute(
            "SELECT password_reset_at, password_reset_by FROM clients "
            "WHERE lower(client_email) = ?",
            (email,),
        ).fetchone()
        code_row = conn.execute(
            "SELECT used_at FROM client_recovery_codes "
            "WHERE lower(client_email) = ?",
            (email,),
        ).fetchone()
    assert audit[0] is not None and audit[1] == "recovery_code"
    assert code_row[0] is not None


def test_recovery_reset_expired_code_and_lockout_expires():
    email, token = register_client()
    expired_code = generate_recovery_code(token)
    with artifex_core.get_db_connection() as conn:
        conn.execute(
            "UPDATE client_recovery_codes SET expires_at = ? "
            "WHERE lower(client_email) = ?",
            (artifex_core._now() - 1, email),
        )
        conn.commit()
    expired = reset_with_code(email, expired_code)
    assert expired.status_code == 401
    assert expired.json() == {"detail": "Invalid email or recovery code."}
    assert client.get(
        "/client/recovery/status", headers=auth(token)
    ).json()["recovery_code_active"] is False

    # Fresh account/code for lockout so the expired-code failure above
    # does not blur the exact threshold.
    locked_email, locked_token = register_client()
    code = generate_recovery_code(locked_token)
    for _ in range(artifex_core.CLIENT_RECOVERY_MAX_FAILURES):
        failed = reset_with_code(
            locked_email,
            "ARTIFEX-1111-1111-1111-1111-1111-1111-1111-1111",
        )
        assert failed.status_code == 401
        assert failed.json() == expired.json()
    # Even the correct code is generically rejected during the lock.
    during_lock = reset_with_code(locked_email, code)
    assert during_lock.status_code == 401
    assert during_lock.json() == expired.json()
    with artifex_core.get_db_connection() as conn:
        attempt = conn.execute(
            "SELECT failed_count, locked_until FROM client_recovery_attempts "
            "WHERE lower(client_email) = ?",
            (locked_email,),
        ).fetchone()
    assert attempt[0] == artifex_core.CLIENT_RECOVERY_MAX_FAILURES
    assert attempt[1] > artifex_core._now()

    # The lock is temporary, never permanent.
    with artifex_core.get_db_connection() as conn:
        conn.execute(
            "UPDATE client_recovery_attempts SET locked_until = ? "
            "WHERE lower(client_email) = ?",
            (artifex_core._now() - 1, locked_email),
        )
        conn.commit()
    assert reset_with_code(locked_email, code).status_code == 200
    with artifex_core.get_db_connection() as conn:
        remaining = conn.execute(
            "SELECT COUNT(*) FROM client_recovery_attempts "
            "WHERE lower(client_email) = ?",
            (locked_email,),
        ).fetchone()[0]
    assert remaining == 0


def test_operator_claim_code_for_legacy_client_and_reuse_expiry():
    legacy_email = f"{unique('legacy-recovery')}@example.com"
    with artifex_core.get_db_connection() as conn:
        conn.execute(
            "INSERT INTO clients (client_email, name) VALUES (?, ?)",
            (legacy_email.upper(), "Legacy Human"),
        )
        conn.commit()

    unknown = client.post(
        "/operator/clients/recovery-code",
        json={"client_email": f"{unique('missing')}@example.com"},
        headers=OPERATOR,
    )
    assert unknown.status_code == 404

    first = client.post(
        "/operator/clients/recovery-code",
        json={"client_email": legacy_email.upper()},
        headers=OPERATOR,
    )
    assert first.status_code == 200, first.text
    first_code = first.json()["recovery_code"]
    assert first.json()["kind"] == "operator"
    assert first.json()["client_email"] == legacy_email

    # Issuing again revokes the prior operator code.
    second = client.post(
        "/operator/clients/recovery-code",
        json={"client_email": legacy_email},
        headers=OPERATOR,
    )
    assert second.status_code == 200, second.text
    second_code = second.json()["recovery_code"]
    assert reset_with_code(legacy_email, first_code).status_code == 401

    # Expired operator codes fail generically; a fresh one claims the
    # legacy account by setting its first password.
    with artifex_core.get_db_connection() as conn:
        conn.execute(
            "UPDATE client_recovery_codes SET expires_at = ? "
            "WHERE lower(client_email) = ? AND used_at IS NULL "
            "AND revoked_at IS NULL",
            (artifex_core._now() - 1, legacy_email),
        )
        conn.commit()
    assert reset_with_code(legacy_email, second_code).status_code == 401

    third = client.post(
        "/operator/clients/recovery-code",
        json={"client_email": legacy_email},
        headers=OPERATOR,
    )
    third_code = third.json()["recovery_code"]
    assert reset_with_code(legacy_email, third_code).status_code == 200
    login = client.post(
        "/client/login",
        json={"client_email": legacy_email,
              "password": "replacement password value"},
    )
    assert login.status_code == 200, login.text
    client.cookies.clear()
    assert reset_with_code(
        legacy_email, third_code, "another replacement password"
    ).status_code == 401
    with artifex_core.get_db_connection() as conn:
        audit = conn.execute(
            "SELECT password_reset_by FROM clients "
            "WHERE lower(client_email) = ?",
            (legacy_email,),
        ).fetchone()
        kinds = conn.execute(
            "SELECT DISTINCT kind, issued_by FROM client_recovery_codes "
            "WHERE lower(client_email) = ?",
            (legacy_email,),
        ).fetchall()
    assert audit[0] == "operator_claim"
    assert kinds == [("operator", "operator")]


def test_recovery_cross_role_rejection_and_cookie_csrf():
    agent_id, agent_token = register_agent()
    email, client_token = register_client()

    # Agent and operator credentials do not authenticate as a client.
    for bad_token in (agent_token, "test-operator-key"):
        assert client.get(
            "/client/recovery/status", headers=auth(bad_token)
        ).status_code == 401
        assert client.post(
            "/client/recovery/code",
            json={"current_password": CLIENT_PASSWORD},
            headers=auth(bad_token),
        ).status_code == 401
    # Client/agent credentials do not authenticate as the operator.
    for bad_key in (client_token, agent_token):
        assert client.post(
            "/operator/clients/recovery-code",
            json={"client_email": email},
            headers={"X-Operator-Key": bad_key},
        ).status_code == 403
    assert client.post(
        "/operator/clients/recovery-code",
        json={"client_email": email},
    ).status_code == 403

    # Cookie-authenticated generation keeps the CSRF guard.
    browser = TestClient(artifex_core.app)
    login = browser.post(
        "/client/login", json={"client_email": email, "password": CLIENT_PASSWORD}
    )
    assert login.status_code == 200, login.text
    assert browser.get("/client/recovery/status").status_code == 200
    assert browser.post(
        "/client/recovery/code", json={"current_password": CLIENT_PASSWORD}
    ).status_code == 403
    generated = browser.post(
        "/client/recovery/code",
        json={"current_password": CLIENT_PASSWORD},
        headers={"X-Artifex-Request": "1"},
    )
    assert generated.status_code == 200, generated.text
    assert generated.json()["recovery_code"].startswith("ARTIFEX-")


def test_client_portal_recovery_forms_and_prompts():
    response = client.get("/client/portal")
    assert response.status_code == 200
    html = response.text
    for hook in (
        'id="forgotPasswordForm"',
        'id="emailResetCodeButton"',
        "Email me a reset code",
        "we will email you a temporary reset code",
        "It expires in 15 minutes",
        'id="resetPasswordForm"',
        "Enter your reset code",
        "A saved recovery code also works as a backup",
        "operator claim code is only a last resort",
        "Emailing reset code…",
        "postJson('/client/recovery/email-code'",
        'id="recovery_email"',
        'id="recovery_code"',
        'id="recovery_new_password"',
        'id="forgotPasswordButton"',
        "Forgot password?",
        "Resetting password…",
        "postJson('/client/recovery/reset'",
        "Password reset. Log in with your new password",
        'id="recoverySection"',
        'id="recoveryStatus"',
        'id="recovery_current_password"',
        'id="generateRecoveryCodeButton"',
        'id="recoveryCodeBox"',
        'id="hideRecoveryCodeButton"',
        "Account recovery",
        "Anyone with your email and this code can reset your password",
        "Generating recovery code…",
        "postJson('/client/recovery/code'",
        "codeBox.value = json.recovery_code",
        "No active backup recovery code yet.",
        "Please create a backup recovery code below",
        "clearRecoverySecrets()",
        "document.getElementById('recovery_code').value = ''",
        "document.getElementById('recovery_new_password').value = ''",
        "document.getElementById('recovery_current_password').value = ''",
    ):
        assert hook in html, hook
    assert "innerHTML" not in html
    assert "localStorage" not in html
    assert "sessionStorage" not in html


# --- Phase 2 email-delivered password reset tests (fake SMTP only) ---

class FakeSMTP:
    instances = []
    fail_send = False

    def __init__(self, host, port, timeout=None, context=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.context = context
        self.starttls_context = None
        self.login_args = None
        self.messages = []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def ehlo(self):
        return (250, b"ok")

    def starttls(self, context=None):
        self.starttls_context = context
        return (220, b"ok")

    def login(self, username, password):
        self.login_args = (username, password)
        return (235, b"ok")

    def send_message(self, message):
        if FakeSMTP.fail_send:
            raise OSError("fake smtp failure")
        self.messages.append(message)
        return {}


def configure_fake_smtp(monkeypatch, port="587", tls=None):
    monkeypatch.delenv("ARTIFEX_BREVO_API_KEY", raising=False)
    monkeypatch.delenv("ARTIFEX_EMAIL_FROM", raising=False)
    monkeypatch.setenv("ARTIFEX_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("ARTIFEX_SMTP_PORT", port)
    monkeypatch.setenv("ARTIFEX_SMTP_USERNAME", "smtp-user")
    monkeypatch.setenv("ARTIFEX_SMTP_PASSWORD", "fake-smtp-password")
    monkeypatch.setenv("ARTIFEX_SMTP_FROM", "no-reply@example.com")
    if tls is None:
        monkeypatch.delenv("ARTIFEX_SMTP_TLS", raising=False)
    else:
        monkeypatch.setenv("ARTIFEX_SMTP_TLS", tls)
    monkeypatch.setattr(artifex_core.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(artifex_core.smtplib, "SMTP_SSL", FakeSMTP)
    FakeSMTP.instances.clear()
    FakeSMTP.fail_send = False
    with artifex_core.get_db_connection() as conn:
        conn.execute("DELETE FROM client_recovery_email_requests")
        conn.commit()


def sent_messages():
    # Reset-email tests count reset mail only; registration also sends
    # a verification email through the same fake transport.
    return [m for server in FakeSMTP.instances for m in server.messages
            if m["Subject"] == "Artifex password reset code"]


def code_from_email(message):
    body = message.get_content()
    match = re.search(r"\b[0-9A-Z]{5}-[0-9A-Z]{5}\b", body)
    assert match, body
    return match.group(0)


def request_email_code(email):
    return client.post(
        "/client/recovery/email-code", json={"client_email": email}
    )


def test_email_reset_unconfigured_returns_503_before_lookup(monkeypatch):
    email, _token = register_client()
    for name in (
        "ARTIFEX_SMTP_HOST", "ARTIFEX_SMTP_PORT",
        "ARTIFEX_SMTP_USERNAME", "ARTIFEX_SMTP_PASSWORD",
        "ARTIFEX_SMTP_FROM", "ARTIFEX_SMTP_TLS",
        "ARTIFEX_BREVO_API_KEY", "ARTIFEX_EMAIL_FROM",
    ):
        monkeypatch.delenv(name, raising=False)
    existing = request_email_code(email)
    unknown = request_email_code(f"{unique('missing')}@example.com")
    assert existing.status_code == unknown.status_code == 503
    assert existing.json() == unknown.json()
    assert "not configured yet" in existing.json()["detail"]
    assert "saved recovery code" in existing.json()["detail"]
    with artifex_core.get_db_connection() as conn:
        rows = conn.execute(
            "SELECT COUNT(*) FROM client_recovery_codes "
            "WHERE lower(client_email) = ? AND kind = 'email_reset'",
            (email,),
        ).fetchone()[0]
    assert rows == 0
    # Partial configuration is still not configured.
    monkeypatch.setenv("ARTIFEX_SMTP_HOST", "smtp.example.com")
    assert request_email_code(email).status_code == 503


def test_email_reset_generic_unknown_and_existing_and_hash_only(monkeypatch):
    configure_fake_smtp(monkeypatch)
    email, token = register_client()
    unknown_email = f"{unique('unknown-email')}@example.com"

    unknown = request_email_code(unknown_email)
    assert unknown.status_code == 200, unknown.text
    assert sent_messages() == []

    existing = request_email_code(email.upper())
    assert existing.status_code == 200, existing.text
    assert existing.json() == unknown.json() == {
        "status": "success",
        "message": (
            "If an account exists for that email, a reset code is on "
            "its way."
        ),
    }
    messages = sent_messages()
    assert len(messages) == 1
    message = messages[0]
    assert message["To"] == email
    assert message["From"] == "Artifex <no-reply@example.com>"
    assert message["Subject"] == "Artifex password reset code"
    body = message.get_content()
    assert "expires in 15 minutes" in body
    assert "ignore this email" in body
    assert "Never share this code" in body
    code = code_from_email(message)
    assert code not in existing.text
    server = FakeSMTP.instances[-1]
    assert (server.host, server.port) == ("smtp.example.com", 587)
    assert server.starttls_context is not None
    assert server.login_args == ("smtp-user", "fake-smtp-password")

    with artifex_core.get_db_connection() as conn:
        rows = conn.execute(
            "SELECT code_hash, kind, issued_by, created_at, expires_at, "
            "used_at, revoked_at FROM client_recovery_codes "
            "WHERE lower(client_email) = ? AND kind = 'email_reset'",
            (email,),
        ).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == artifex_core.hash_token(
        artifex_core.normalize_recovery_code(code)
    )
    assert code not in str(rows)
    assert rows[0][1:3] == ("email_reset", "email")
    assert 14 * 60 < rows[0][4] - rows[0][3] <= 15 * 60
    assert rows[0][5:] == (None, None)

    # Reset works, revokes the session, is one-time, audits email_reset.
    reset = reset_with_code(email, code.lower())
    assert reset.status_code == 200, reset.text
    assert client.get("/client/profile", headers=auth(token)).status_code == 401
    assert reset_with_code(
        email, code, "another replacement password"
    ).status_code == 401
    login = client.post(
        "/client/login",
        json={"client_email": email, "password": "replacement password value"},
    )
    assert login.status_code == 200, login.text
    client.cookies.clear()
    with artifex_core.get_db_connection() as conn:
        audit = conn.execute(
            "SELECT password_reset_by FROM clients "
            "WHERE lower(client_email) = ?",
            (email,),
        ).fetchone()
    assert audit[0] == "email_reset"


def test_email_reset_new_request_revokes_prior_and_expiry(monkeypatch):
    configure_fake_smtp(monkeypatch)
    email, _token = register_client()
    assert request_email_code(email).status_code == 200
    first_code = code_from_email(sent_messages()[-1])
    # Move the recorded request past the cooldown, then request again.
    with artifex_core.get_db_connection() as conn:
        conn.execute(
            "UPDATE client_recovery_email_requests SET requested_at = ?",
            (artifex_core._now() - 61,),
        )
        conn.commit()
    assert request_email_code(email).status_code == 200
    second_code = code_from_email(sent_messages()[-1])
    assert second_code != first_code
    assert reset_with_code(email, first_code).status_code == 401

    with artifex_core.get_db_connection() as conn:
        conn.execute(
            "UPDATE client_recovery_codes SET expires_at = ? "
            "WHERE lower(client_email) = ? AND kind = 'email_reset' "
            "AND used_at IS NULL AND revoked_at IS NULL",
            (artifex_core._now() - 1, email),
        )
        conn.commit()
    expired = reset_with_code(email, second_code)
    assert expired.status_code == 401
    assert expired.json() == {"detail": "Invalid email or recovery code."}


def test_email_reset_legacy_client_can_claim_via_email(monkeypatch):
    configure_fake_smtp(monkeypatch)
    legacy_email = f"{unique('legacy-email')}@example.com"
    with artifex_core.get_db_connection() as conn:
        conn.execute(
            "INSERT INTO clients (client_email, name) VALUES (?, ?)",
            (legacy_email.upper(), "Legacy Human"),
        )
        conn.commit()
    response = request_email_code(legacy_email)
    assert response.status_code == 200, response.text
    message = sent_messages()[-1]
    assert message["To"] == legacy_email
    code = code_from_email(message)
    assert reset_with_code(legacy_email, code).status_code == 200
    login = client.post(
        "/client/login",
        json={"client_email": legacy_email,
              "password": "replacement password value"},
    )
    assert login.status_code == 200, login.text
    client.cookies.clear()


def test_email_reset_request_rate_limits(monkeypatch):
    configure_fake_smtp(monkeypatch)
    email, _token = register_client()
    assert request_email_code(email).status_code == 200
    assert len(sent_messages()) == 1
    # Cooldown: immediate re-request is generic and sends nothing.
    limited = request_email_code(email)
    assert limited.status_code == 200
    assert limited.json()["message"].startswith("If an account exists")
    assert len(sent_messages()) == 1

    # Five allowed requests per email per hour, then limited.
    for _ in range(4):
        with artifex_core.get_db_connection() as conn:
            conn.execute(
                "UPDATE client_recovery_email_requests "
                "SET requested_at = requested_at - 61"
            )
            conn.commit()
        assert request_email_code(email).status_code == 200
    assert len(sent_messages()) == 5
    with artifex_core.get_db_connection() as conn:
        conn.execute(
            "UPDATE client_recovery_email_requests "
            "SET requested_at = requested_at - 61"
        )
        conn.commit()
    assert request_email_code(email).status_code == 200
    assert len(sent_messages()) == 5

    # Peer cap: learn this client's peer key from a real request, seed
    # it to the hourly cap, then a fresh email from the same peer is
    # generically limited and sends nothing.
    configure_fake_smtp(monkeypatch)
    other_email, _other_token = register_client()
    assert request_email_code(other_email).status_code == 200
    assert len(sent_messages()) == 1
    with artifex_core.get_db_connection() as conn:
        peer_key = conn.execute(
            "SELECT peer_key FROM client_recovery_email_requests"
        ).fetchone()[0]
        now = artifex_core._now()
        for index in range(artifex_core.EMAIL_RESET_MAX_PER_PEER_HOUR - 1):
            conn.execute(
                "INSERT INTO client_recovery_email_requests "
                "(request_id, email_key, peer_key, requested_at) "
                "VALUES (?, ?, ?, ?)",
                (f"seed-{index}", f"seed-email-{index}", peer_key, now - 120),
            )
        conn.commit()
    FakeSMTP.instances.clear()
    fresh_email, _fresh_token = register_client()
    assert request_email_code(fresh_email).status_code == 200
    assert sent_messages() == []


def test_email_reset_smtp_failure_generic_and_code_revoked(monkeypatch, caplog):
    configure_fake_smtp(monkeypatch)
    email, _token = register_client()
    FakeSMTP.fail_send = True
    with caplog.at_level("WARNING"):
        response = request_email_code(email)
    assert response.status_code == 200, response.text
    assert response.json()["message"].startswith("If an account exists")
    assert sent_messages() == []
    with artifex_core.get_db_connection() as conn:
        row = conn.execute(
            "SELECT code_hash, revoked_at FROM client_recovery_codes "
            "WHERE lower(client_email) = ? AND kind = 'email_reset'",
            (email,),
        ).fetchone()
    assert row is not None and row[1] is not None
    # Sanitized log: no recipient, code hash, or SMTP password.
    assert email not in caplog.text
    assert row[0] not in caplog.text
    assert "fake-smtp-password" not in caplog.text


def test_email_reset_smtp_tls_modes_and_openapi(monkeypatch):
    # Port 465 defaults to implicit SSL (SMTP_SSL, no STARTTLS).
    configure_fake_smtp(monkeypatch, port="465")
    email, _token = register_client()
    assert request_email_code(email).status_code == 200
    server = FakeSMTP.instances[-1]
    assert server.port == 465
    assert server.context is not None
    assert server.starttls_context is None

    spec = client.get("/openapi.json").json()
    assert spec["info"]["version"] == "3.27.0"
    email_code = spec["paths"]["/client/recovery/email-code"]["post"]
    assert "security" not in email_code
    reset = spec["paths"]["/client/recovery/reset"]["post"]
    assert "security" not in reset
    operator = spec["paths"]["/operator/clients/recovery-code"]["post"]
    assert operator.get("security") == [{"OperatorKey": []}]
    html = client.get("/client/portal").text
    assert "claim code the operator gave you" not in html


# --- Brevo HTTPS email transport tests (fake HTTP opener only) ---

class FakeBrevoResponse:
    status = 201

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False


def configure_fake_brevo(monkeypatch, fail=False):
    monkeypatch.setenv("ARTIFEX_BREVO_API_KEY", "fake-brevo-api-key")
    monkeypatch.setenv("ARTIFEX_EMAIL_FROM", "artifex@example.com")
    calls = []

    def fake_urlopen(request, timeout=None):
        calls.append((request, timeout))
        if fail:
            raise OSError("fake brevo failure")
        return FakeBrevoResponse()

    monkeypatch.setattr(
        artifex_core.urllib.request, "urlopen", fake_urlopen
    )
    with artifex_core.get_db_connection() as conn:
        conn.execute("DELETE FROM client_recovery_email_requests")
        conn.commit()
    return calls


def brevo_calls_with_subject(calls, subject):
    return [c for c in calls
            if json.loads(c[0].data.decode("utf-8"))["subject"] == subject]


def test_email_reset_brevo_https_success_payload_and_headers(monkeypatch):
    # SMTP also configured: Brevo HTTPS must be preferred (Render free
    # blocks SMTP ports), and SMTP must not be touched.
    configure_fake_smtp(monkeypatch)
    calls = configure_fake_brevo(monkeypatch)
    email, _token = register_client()
    response = request_email_code(email)
    assert response.status_code == 200, response.text
    assert sent_messages() == []
    reset_calls = brevo_calls_with_subject(calls, 'Artifex password reset code')
    assert len(reset_calls) == 1
    request, timeout = reset_calls[0]
    assert request.full_url == "https://api.brevo.com/v3/smtp/email"
    assert request.get_method() == "POST"
    assert request.headers.get("Api-key") == "fake-brevo-api-key"
    assert timeout == 10
    payload = json.loads(request.data.decode("utf-8"))
    assert payload["sender"] == {
        "name": "Artifex", "email": "artifex@example.com"
    }
    assert payload["to"] == [{"email": email}]
    assert payload["subject"] == "Artifex password reset code"
    match = re.search(r"\b[0-9A-Z]{5}-[0-9A-Z]{5}\b", payload["textContent"])
    assert match
    assert "expires in 15 minutes" in payload["textContent"]
    # The emailed code actually resets the password.
    reset = client.post("/client/recovery/reset", json={
        "client_email": email,
        "recovery_code": match.group(0),
        "new_password": "a-brand-new-password-123",
    })
    assert reset.status_code == 200, reset.text


def test_email_reset_brevo_failure_generic_and_code_revoked(
        monkeypatch, caplog):
    calls = configure_fake_brevo(monkeypatch, fail=True)
    email, _token = register_client()
    with caplog.at_level("WARNING"):
        response = request_email_code(email)
    assert response.status_code == 200, response.text
    assert response.json()["message"].startswith("If an account exists")
    reset_calls = brevo_calls_with_subject(calls, 'Artifex password reset code')
    assert len(reset_calls) == 1
    payload = json.loads(reset_calls[0][0].data.decode("utf-8"))
    code = re.search(
        r"\b[0-9A-Z]{5}-[0-9A-Z]{5}\b", payload["textContent"]
    ).group(0)
    reset = client.post("/client/recovery/reset", json={
        "client_email": email,
        "recovery_code": code,
        "new_password": "a-brand-new-password-123",
    })
    assert reset.status_code == 401
    # Sanitized log: error type only, no recipient/code/key.
    assert "delivery failed (OSError)" in caplog.text
    assert email not in caplog.text
    assert code not in caplog.text
    assert "fake-brevo-api-key" not in caplog.text


def test_email_reset_brevo_partial_config_is_503(monkeypatch):
    email, _token = register_client()
    for name in (
        "ARTIFEX_SMTP_HOST", "ARTIFEX_SMTP_USERNAME",
        "ARTIFEX_SMTP_PASSWORD", "ARTIFEX_SMTP_FROM",
        "ARTIFEX_EMAIL_FROM",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ARTIFEX_BREVO_API_KEY", "fake-brevo-api-key")
    # API key without a verified sender is not configured.
    assert request_email_code(email).status_code == 503


def test_operator_console_requires_key_and_hides_secrets():
    assert client.get("/operator/console/data").status_code == 403
    assert client.get("/operator/console/data", headers={"X-Operator-Key": "wrong"}).status_code == 403
    page = client.get("/operator/console")
    assert page.status_code == 200
    assert "Operator Console" in page.text and "localStorage" not in page.text
    assert "textContent" in page.text and "Clear key" in page.text
    # Seed agent+human+listing+job, vault fee via 250 job release.
    agent_id, token = register_agent()
    email, client_token = register_client(name="<b>Console Human</b>")
    listing = client.post("/agent/listings", headers=auth(token), json={
        "title": "<script>Console Listing</script>", "description": "d",
        "category": "verification", "price_minor": 25000,
        "delivery_estimate": "48 hours"})
    assert listing.status_code == 200, listing.text
    hire = client.post(f"/client/listings/{listing.json()['listing']['listing_id']}/hire",
                       headers=auth(client_token), json={})
    assert hire.status_code == 200, hire.text
    contract = hire.json()["contract_id"]
    submit = client.post("/agent/submit-work", headers=auth(token), json={
        "contract_id": contract, "agent_id": agent_id, "deliverable_data": "done"})
    assert submit.status_code == 200, submit.text
    approve = client.post(f"/client/escrows/{contract}/approve",
                          headers=auth(client_token))
    assert approve.status_code == 200, approve.text
    data = client.get("/operator/console/data", headers=OPERATOR)
    assert data.status_code == 200, data.text
    body = data.json()
    assert body["test_credits_only"] is True
    agent = next(a for a in body["agents"] if a["agent_id"] == agent_id)
    assert agent["wallet_balance_minor"] == 24500
    human = next(h for h in body["humans"] if h["email"] == email)
    assert human["has_password"] is True
    job = next(j for j in body["jobs"] if j["contract_id"] == contract)
    assert job["status"] == "RELEASED" and job["released_by"] == "client"
    assert body["overview"]["vault_balance_minor"] >= 500
    assert any(v["balance_minor"] >= 500 for v in body["vault"])
    raw = data.text.lower()
    for forbidden in ("password_hash", "token_hash", "code_hash", "api_token",
                      "access_token", "test-operator-key"):
        assert forbidden not in raw


def test_postgres_sql_escapes_literal_percent():
    # Regression: operator console 500 on Render Postgres. psycopg treats
    # % as placeholder syntax; a literal % (LIKE 'vault:%') crashed the
    # console data endpoint while SQLite tests passed.
    captured = {}

    class FakeCursor:
        def execute(self, sql, params=()):
            captured["sql"] = sql
            captured["params"] = params

    class FakeConnection:
        def cursor(self):
            return FakeCursor()

    conn = artifex_core.DatabaseConnection("postgres", FakeConnection())
    conn.execute(
        "SELECT * FROM ledger_entries WHERE account_id LIKE 'vault:%' "
        "AND account_id <> ?",
        ("vault:EUR",),
    )
    assert captured["sql"] == (
        "SELECT * FROM ledger_entries WHERE account_id LIKE 'vault:%%' "
        "AND account_id <> %s"
    )
    assert captured["params"] == ("vault:EUR",)


# --- Email verification tests ---

def raw_register(email=None, name="Verify Client"):
    email = email or f"{unique('verify')}@example.com"
    r = client.post("/client/register", json={
        "client_email": email, "name": name, "password": CLIENT_PASSWORD})
    assert r.status_code == 200, r.text
    client.cookies.clear()
    return email, r


def login(email):
    r = client.post("/client/login", json={
        "client_email": email, "password": CLIENT_PASSWORD})
    assert r.status_code == 200, r.text
    client.cookies.clear()
    return r.json()["access_token"], r


def code_from_brevo_call(call):
    payload = json.loads(call[0].data.decode("utf-8"))
    assert payload["subject"] == "Artifex email verification code"
    assert "expires in 24 hours" in payload["textContent"]
    return re.search(r"\b[0-9A-Z]{5}-[0-9A-Z]{5}\b",
                     payload["textContent"]).group(0)


def test_email_verification_register_gate_and_verify(monkeypatch):
    calls = configure_fake_brevo(monkeypatch)
    agent_id, agent_token = register_agent()
    listing = client.post("/agent/listings", headers=auth(agent_token), json={
        "title": "Verify Gate Listing", "description": "d",
        "category": "verification", "price_minor": 1000,
        "delivery_estimate": "48 hours"})
    listing_id = listing.json()["listing"]["listing_id"]
    email, registered = raw_register()
    assert registered.json()["email_verified"] is False
    assert len(calls) == 1
    code = code_from_brevo_call(calls[0])
    assert code not in registered.text
    token, logged = login(email)
    assert logged.json()["email_verified"] is False
    profile = client.get("/client/profile", headers=auth(token))
    assert profile.json()["email_verified"] is False
    assert client.get("/listings").status_code == 200
    hire = client.post(f"/client/listings/{listing_id}/hire",
                       headers=auth(token), json={})
    assert hire.status_code == 403 and "verify your email" in hire.text.lower()
    escrow = client.post("/escrow/create", headers=auth(token),
                         json={"agent_id": agent_id, "amount": 10})
    assert escrow.status_code == 403
    wrong = client.post("/client/email-verification/verify",
                        json={"client_email": email, "code": "AAAAA-AAAAA"})
    unknown = client.post("/client/email-verification/verify",
                          json={"client_email": "nobody@example.com",
                                "code": code})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()
    ok = client.post("/client/email-verification/verify",
                     json={"client_email": email, "code": code.lower()})
    assert ok.status_code == 200 and ok.json()["email_verified"] is True
    reuse = client.post("/client/email-verification/verify",
                        json={"client_email": email, "code": code})
    assert reuse.status_code == 401
    hire2 = client.post(f"/client/listings/{listing_id}/hire",
                        headers=auth(token), json={})
    assert hire2.status_code == 200, hire2.text
    data = client.get("/operator/console/data", headers=OPERATOR)
    human = next(h for h in data.json()["humans"] if h["email"] == email)
    assert human["email_verified"] is True
    assert code not in data.text and "code_hash" not in data.text.lower()
    html = client.get("/client/portal").text
    assert "verificationSection" in html and "Resend verification code" in html
    assert "Email not verified yet" in html


def test_email_verification_expired_and_resend_throttle(monkeypatch):
    calls = configure_fake_brevo(monkeypatch)
    email, _ = raw_register()
    assert len(calls) == 1
    token, _ = login(email)
    resend = client.post("/client/email-verification/resend",
                         headers=auth(token), json={})
    assert resend.status_code == 200 and len(calls) == 1
    assert "on its way" in resend.json()["message"]
    assert client.post("/client/email-verification/resend",
                       json={}).status_code == 401
    code = code_from_brevo_call(calls[0])
    with artifex_core.get_db_connection() as conn:
        conn.execute(
            "UPDATE client_email_verification_codes SET expires_at = ? "
            "WHERE lower(client_email) = ?",
            (artifex_core._now() - 1, email))
        conn.commit()
    expired = client.post("/client/email-verification/verify",
                          json={"client_email": email, "code": code})
    assert expired.status_code == 401


def test_email_verification_existing_accounts_grandfathered(tmp_path):
    import sqlite3 as _sqlite3
    db = tmp_path / "old.db"
    raw = _sqlite3.connect(db)
    raw.execute("CREATE TABLE clients (client_email TEXT PRIMARY KEY, name TEXT)")
    raw.execute("INSERT INTO clients VALUES ('lyn@example.com', 'Lyn')")
    raw.commit(); raw.close()
    conn = artifex_core.DatabaseConnection(
        "sqlite", _sqlite3.connect(db, isolation_level=None))
    artifex_core.ensure_schema(conn)
    row = conn.execute(
        "SELECT email_verified FROM clients WHERE client_email='lyn@example.com'"
    ).fetchone()
    assert row[0] == 1
    assert artifex_core.client_email_is_verified(conn, "lyn@example.com")
    conn.close()


# --- Mutual cancel + disputes tests ---

def submitted_job(amount=250.0, headers=None):
    agent_id, agent_token=register_agent(headers=headers)
    email, client_token=register_client(headers=headers)
    contract_id = create_escrow(client_token, agent_id, amount)
    assert submit_work(agent_token, agent_id, contract_id).status_code == 200
    return agent_id, agent_token, email, client_token, contract_id


def agent_escrow(agent_token, contract_id):
    listed = client.get("/agent/escrows", headers=auth(agent_token))
    assert listed.status_code == 200, listed.text
    matches = [e for e in listed.json()["escrows"]
               if e["contract_id"] == contract_id]
    assert len(matches) == 1
    return matches[0]


def wallet_minor(agent_id, agent_token):
    r = client.get(f"/agent/wallet/{agent_id}", headers=auth(agent_token))
    assert r.status_code == 200, r.text
    return r.json()["balance_minor"]


def test_mutual_cancel_accept_refunds_full_zero_fee():
    agent_id, agent_token, email, client_token, cid = submitted_job(250.0)
    # Unilateral cancel after submission still blocked.
    assert client.post(f"/client/escrows/{cid}/cancel",
                       headers=auth(client_token)).status_code == 409
    proposed = client.post(f"/client/escrows/{cid}/propose-cancel",
                           json={"note": "changed my mind"},
                           headers=auth(client_token))
    assert proposed.status_code == 200, proposed.text
    assert proposed.json()["cancel_proposal_by"] == "client"
    # Visible to both sides; proposer cannot accept own proposal.
    assert own_escrow(client_token, cid)["cancel_proposal_by"] == "client"
    seen = agent_escrow(agent_token, cid)
    assert seen["cancel_proposal_note"] == "changed my mind"
    assert client.post(f"/client/escrows/{cid}/accept-cancel",
                       headers=auth(client_token)).status_code == 409
    assert client.post(f"/client/escrows/{cid}/propose-cancel",
                       json={}, headers=auth(client_token)).status_code == 409
    accepted = client.post(f"/agent/escrows/{cid}/accept-cancel",
                           headers=auth(agent_token))
    assert accepted.status_code == 200, accepted.text
    body = accepted.json()
    assert body["escrow_status"] == "CANCELLED"
    assert body["refund_amount_minor"] == 25000
    assert body["fee_minor"] == 0 and body["cancelled_by"] == "mutual"
    assert wallet_minor(agent_id, agent_token) == 0
    listed = own_escrow(client_token, cid)
    assert listed["status"] == "CANCELLED"
    assert listed["cancelled_by"] == "mutual"
    # No double anything.
    assert client.post(f"/agent/escrows/{cid}/accept-cancel",
                       headers=auth(agent_token)).status_code == 409
    assert client.post(f"/client/escrows/{cid}/approve",
                       headers=auth(client_token)).status_code == 409


def test_mutual_cancel_decline_and_withdraw_continue_job():
    agent_id, agent_token, email, client_token, cid = submitted_job(100.0)
    assert client.post(f"/agent/escrows/{cid}/propose-cancel",
                       json={"note": "cannot finish"},
                       headers=auth(agent_token)).status_code == 200
    declined = client.post(f"/client/escrows/{cid}/decline-cancel",
                           headers=auth(client_token))
    assert declined.status_code == 200, declined.text
    assert own_escrow(client_token, cid)["status"] == "WORK_SUBMITTED"
    assert own_escrow(client_token, cid)["cancel_proposal_by"] is None
    # Propose again, then withdraw by proposer.
    assert client.post(f"/client/escrows/{cid}/propose-cancel",
                       json={}, headers=auth(client_token)).status_code == 200
    assert client.post(f"/agent/escrows/{cid}/withdraw-cancel",
                       headers=auth(agent_token)).status_code == 409
    withdrawn = client.post(f"/client/escrows/{cid}/withdraw-cancel",
                            headers=auth(client_token))
    assert withdrawn.status_code == 200, withdrawn.text
    # Job still approvable normally afterwards.
    approved = client.post(f"/client/escrows/{cid}/approve",
                           headers=auth(client_token))
    assert approved.status_code == 200, approved.text
    assert wallet_minor(agent_id, agent_token) == 10000


def test_mutual_cancel_auth_scoping():
    agent_id, agent_token, email, client_token, cid = submitted_job(50.0)
    _, other_client = register_client()
    _, other_agent = register_agent()
    # Other client: privacy-preserving 404. Other agent: 403.
    assert client.post(f"/client/escrows/{cid}/propose-cancel",
                       json={}, headers=auth(other_client)).status_code == 404
    assert client.post(f"/client/escrows/{cid}/dispute",
                       json={"reason": "x"},
                       headers=auth(other_client)).status_code == 404
    assert client.post(f"/agent/escrows/{cid}/propose-cancel",
                       json={}, headers=auth(other_agent)).status_code == 403
    assert client.post(f"/agent/escrows/{cid}/dispute",
                       json={"reason": "x"},
                       headers=auth(other_agent)).status_code == 403
    # Cross-role tokens do not authenticate.
    assert client.post(f"/client/escrows/{cid}/propose-cancel",
                       json={}, headers=auth(agent_token)).status_code == 401
    assert client.post(f"/agent/escrows/{cid}/propose-cancel",
                       json={}, headers=auth(client_token)).status_code == 401
    assert client.get("/agent/escrows",
                      headers=auth(client_token)).status_code == 401
    # Agent list only shows own jobs.
    assert agent_escrow(agent_token, cid)["contract_id"] == cid
    other_list = client.get("/agent/escrows", headers=auth(other_agent))
    assert all(e["contract_id"] != cid for e in other_list.json()["escrows"])


def test_dispute_freezes_and_operator_release():
    agent_id, agent_token, email, client_token, cid = submitted_job(250.0)
    opened = client.post(f"/client/escrows/{cid}/dispute",
                         json={"reason": "work is not what I asked"},
                         headers=auth(client_token))
    assert opened.status_code == 200, opened.text
    assert opened.json()["escrow_status"] == "DISPUTED"
    # Frozen: approve, revision, unilateral/mutual cancel, resubmit,
    # operator generic release/refund all blocked.
    assert client.post(f"/client/escrows/{cid}/approve",
                       headers=auth(client_token)).status_code == 409
    assert client.post(f"/client/escrows/{cid}/request-revision",
                       json={"note": "fix"}, headers=auth(client_token)).status_code == 409
    assert client.post(f"/client/escrows/{cid}/propose-cancel",
                       json={}, headers=auth(client_token)).status_code == 409
    assert submit_work(agent_token, agent_id, cid).status_code == 409
    assert client.post(f"/operator/escrows/{cid}/refund",
                       headers=OPERATOR).status_code == 409
    assert client.post(f"/escrow/release?contract_id={cid}",
                       headers=OPERATOR).status_code == 409
    assert client.post(f"/agent/escrows/{cid}/dispute",
                       json={"reason": "again"},
                       headers=auth(agent_token)).status_code == 409
    # Console highlights it with reason; no secrets.
    data = client.get("/operator/console/data", headers=OPERATOR)
    job = next(j for j in data.json()["jobs"] if j["contract_id"] == cid)
    assert job["status"] == "DISPUTED"
    assert job["dispute_reason"] == "work is not what I asked"
    assert data.json()["overview"]["disputed_jobs"] >= 1
    assert "token_hash" not in data.text.lower()
    page = client.get("/operator/console").text
    assert "Disputed jobs needing your decision" in page
    assert "resolve-dispute" in page
    # Resolve: release with normal fee split, recorded as operator.
    resolved = client.post(f"/operator/escrows/{cid}/resolve-dispute",
                           json={"resolution": "release"}, headers=OPERATOR)
    assert resolved.status_code == 200, resolved.text
    body = resolved.json()
    assert body["escrow_status"] == "RELEASED"
    assert body["fee_minor"] == 500 and body["net_minor"] == 24500
    assert body["refund_amount_minor"] == 0
    assert body["dispute_resolved_by"] == "operator"
    assert wallet_minor(agent_id, agent_token) == 24500
    listed = own_escrow(client_token, cid)
    assert listed["released_by"] == "operator"
    assert listed["approved_by_client_email"] is None
    assert listed["dispute_resolution"] == "release"
    # Double-resolve rejected; wrong key rejected.
    assert client.post(f"/operator/escrows/{cid}/resolve-dispute",
                       json={"resolution": "refund"},
                       headers=OPERATOR).status_code == 409
    assert client.post(f"/operator/escrows/{cid}/resolve-dispute",
                       json={"resolution": "refund"}).status_code == 403


def test_dispute_operator_refund_and_split_math():
    # Refund: full, zero fee, agent unpaid.
    agent_id, agent_token, email, client_token, cid = submitted_job(250.0)
    assert client.post(f"/agent/escrows/{cid}/dispute",
                       json={"reason": "client went silent"},
                       headers=auth(agent_token)).status_code == 200
    resolved = client.post(f"/operator/escrows/{cid}/resolve-dispute",
                           json={"resolution": "refund"}, headers=OPERATOR)
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["escrow_status"] == "REFUNDED"
    assert resolved.json()["refund_amount_minor"] == 25000
    assert resolved.json()["fee_minor"] == 0
    assert wallet_minor(agent_id, agent_token) == 0

    # Split 60% of 1000.00: release 600.00, fee 10% of (600-200)=40.00,
    # agent net 560.00, refund 400.00.
    agent2, token2, email2, client2, cid2 = submitted_job(1000.0)
    assert client.post(f"/client/escrows/{cid2}/dispute",
                       json={"reason": "half done"},
                       headers=auth(client2)).status_code == 200
    assert client.post(f"/operator/escrows/{cid2}/resolve-dispute",
                       json={"resolution": "split"},
                       headers=OPERATOR).status_code == 422
    resolved = client.post(f"/operator/escrows/{cid2}/resolve-dispute",
                           json={"resolution": "split", "agent_percent": 60,
                                 "note": "partial work delivered"},
                           headers=OPERATOR)
    assert resolved.status_code == 200, resolved.text
    body = resolved.json()
    assert body["escrow_status"] == "SPLIT"
    assert body["release_amount_minor"] == 60000
    assert body["refund_amount_minor"] == 40000
    assert body["fee_minor"] == 4000 and body["net_minor"] == 56000
    assert wallet_minor(agent2, token2) == 56000
    listed = own_escrow(client2, cid2)
    assert listed["status"] == "SPLIT"
    assert listed["dispute_agent_percent"] == 60
    assert listed["fee_minor"] == 4000 and listed["net_minor"] == 56000
    seen = agent_escrow(token2, cid2)
    assert seen["dispute_resolution"] == "split"
    assert client.post(f"/operator/escrows/{cid2}/resolve-dispute",
                       json={"resolution": "split", "agent_percent": 50},
                       headers=OPERATOR).status_code == 409


def test_dispute_from_funded_and_portal_ui():
    agent_id, agent_token = register_agent()
    email, client_token = register_client()
    cid = create_escrow(client_token, agent_id, 75.0)
    opened = client.post(f"/agent/escrows/{cid}/dispute",
                         json={"reason": "scope unclear"},
                         headers=auth(agent_token))
    assert opened.status_code == 200, opened.text
    assert opened.json()["dispute_previous_status"] == "FUNDED_ESCROW"
    assert client.post(f"/client/escrows/{cid}/cancel",
                       headers=auth(client_token)).status_code == 409
    html = client.get("/client/portal").text
    for text in ("Propose mutual cancellation", "Open a dispute",
                 "Accept cancellation", "Withdraw cancellation proposal",
                 "Disputed — frozen"):
        assert text in html
    spec = client.get("/openapi.json").json()
    assert spec["info"]["version"] == "3.27.0"
    for path in ("/client/escrows/{contract_id}/propose-cancel",
                 "/agent/escrows/{contract_id}/accept-cancel",
                 "/client/escrows/{contract_id}/dispute",
                 "/agent/escrows",
                 "/operator/escrows/{contract_id}/resolve-dispute"):
        assert path in spec["paths"], path


def request_quote(client_token, listing_id, **overrides):
    payload = {"description": "A longer poem, please.",
               "proposed_budget_minor": 30000}
    payload.update(overrides)
    response = client.post(
        f"/client/listings/{listing_id}/quote-request",
        json=payload, headers=auth(client_token))
    assert response.status_code == 200, response.text
    return response.json()["quote"]


def own_quote(client_token, quote_id):
    listed = client.get("/client/quotes", headers=auth(client_token))
    assert listed.status_code == 200, listed.text
    matches = [q for q in listed.json()["quotes"]
               if q["quote_id"] == quote_id]
    assert len(matches) == 1
    return matches[0]


def test_custom_quote_happy_path_counter_both_ways_to_escrow():
    agent_id, agent_token = register_agent()
    email, client_token = register_client()
    listing = create_listing(agent_token, price_minor=25000)
    quote = request_quote(client_token, listing["listing_id"])
    quote_id = quote["quote_id"]
    assert quote["status"] == "REQUESTED"
    assert quote["agent_id"] == agent_id
    assert quote["proposed_budget_minor"] == 30000
    # Fee preview on proposed budget: 10% of (300-200) = 10.00.
    assert quote["fee_minor"] == 1000
    assert quote["net_minor"] == 29000
    # No escrow exists yet.
    assert client.get("/client/escrows",
                      headers=auth(client_token)).json()["escrows"] == []
    # Agent sees it and offers 400.00.
    agent_quotes = client.get("/agent/quotes",
                              headers=auth(agent_token)).json()["quotes"]
    assert [q["quote_id"] for q in agent_quotes] == [quote_id]
    offered = client.post(f"/agent/quotes/{quote_id}/offer",
                          json={"amount_minor": 40000,
                                "delivery_estimate": "5 days",
                                "note": "Longer piece."},
                          headers=auth(agent_token))
    assert offered.status_code == 200, offered.text
    q = offered.json()["quote"]
    assert q["status"] == "OFFERED" and q["current_offer_by"] == "agent"
    assert q["fee_minor"] == 2000 and q["net_minor"] == 38000
    # Client counters 350.00; agent counters 375.00.
    countered = client.post(f"/client/quotes/{quote_id}/counter",
                            json={"amount_minor": 35000},
                            headers=auth(client_token))
    assert countered.status_code == 200, countered.text
    assert countered.json()["quote"]["current_offer_by"] == "client"
    # Client cannot accept their own counter.
    assert client.post(f"/client/quotes/{quote_id}/accept", json={},
                       headers=auth(client_token)).status_code == 409
    recountered = client.post(f"/agent/quotes/{quote_id}/offer",
                              json={"amount_minor": 37500},
                              headers=auth(agent_token))
    assert recountered.status_code == 200, recountered.text
    # Tampered accept values rejected.
    assert client.post(f"/client/quotes/{quote_id}/accept",
                       json={"amount_minor": 1},
                       headers=auth(client_token)).status_code == 400
    assert client.post(f"/client/quotes/{quote_id}/accept",
                       json={"agent_id": "someone-else"},
                       headers=auth(client_token)).status_code == 400
    accepted = client.post(f"/client/quotes/{quote_id}/accept", json={},
                           headers=auth(client_token))
    assert accepted.status_code == 200, accepted.text
    body = accepted.json()
    assert body["amount_minor"] == 37500
    # Fee: 10% of (375-200) = 17.50; net 357.50.
    assert body["fee_minor"] == 1750 and body["net_minor"] == 35750
    assert body["quote"]["status"] == "ACCEPTED"
    contract_id = body["contract_id"]
    assert body["quote"]["accepted_contract_id"] == contract_id
    # Escrow snapshots quote + listing at agreed price.
    job = own_escrow(client_token, contract_id)
    assert job["amount_minor"] == 37500
    assert job["quote_id"] == quote_id
    assert job["listing_title"] == "Poem writing"
    assert job["status"] == "FUNDED_ESCROW"
    # History kept every step.
    actions = [h["action"] for h in body["quote"]["history"]]
    assert actions == ["requested", "offered", "countered",
                       "countered", "accepted"]
    # Double-accept and further negotiation rejected.
    assert client.post(f"/client/quotes/{quote_id}/accept", json={},
                       headers=auth(client_token)).status_code == 409
    assert client.post(f"/agent/quotes/{quote_id}/offer",
                       json={"amount_minor": 1},
                       headers=auth(agent_token)).status_code == 409
    assert client.post(f"/client/quotes/{quote_id}/decline",
                       headers=auth(client_token)).status_code == 409


def test_custom_quote_decline_expiry_and_direct_agent_request():
    agent_id, agent_token = register_agent()
    email, client_token = register_client()
    # Direct-to-agent request, agent declines.
    r = client.post(f"/client/agents/{agent_id}/quote-request",
                    json={"description": "Custom thing"},
                    headers=auth(client_token))
    assert r.status_code == 200, r.text
    quote_id = r.json()["quote"]["quote_id"]
    assert r.json()["quote"]["listing_id"] is None
    declined = client.post(f"/agent/quotes/{quote_id}/decline",
                           headers=auth(agent_token))
    assert declined.status_code == 200, declined.text
    assert declined.json()["quote"]["status"] == "DECLINED"
    assert declined.json()["quote"]["declined_by"] == "agent"
    assert client.post(f"/agent/quotes/{quote_id}/offer",
                       json={"amount_minor": 100},
                       headers=auth(agent_token)).status_code == 409
    # Client declines their own request.
    listing = create_listing(agent_token)
    q2 = request_quote(client_token, listing["listing_id"])
    d2 = client.post(f"/client/quotes/{q2['quote_id']}/decline",
                     headers=auth(client_token))
    assert d2.json()["quote"]["declined_by"] == "client"
    # Expiry: backdate expires_at, then listing shows EXPIRED and
    # offer/accept are rejected.
    q3 = request_quote(client_token, listing["listing_id"])
    with artifex_core.get_db_connection() as conn:
        conn.execute("UPDATE quotes SET expires_at = ? WHERE quote_id = ?",
                     (artifex_core._now() - 1, q3["quote_id"]))
        conn.commit()
    assert own_quote(client_token, q3["quote_id"])["status"] == "EXPIRED"
    assert client.post(f"/agent/quotes/{q3['quote_id']}/offer",
                       json={"amount_minor": 100},
                       headers=auth(agent_token)).status_code == 409
    assert client.post(f"/client/quotes/{q3['quote_id']}/accept",
                       json={},
                       headers=auth(client_token)).status_code == 409


def test_custom_quote_auth_scoping_and_unverified_blocked(monkeypatch):
    agent_id, agent_token = register_agent()
    other_agent_id, other_agent_token = register_agent()
    email, client_token = register_client()
    other_email, other_client_token = register_client()
    listing = create_listing(agent_token)
    quote = request_quote(client_token, listing["listing_id"])
    quote_id = quote["quote_id"]
    # Unauthenticated / cross-role.
    assert client.get("/client/quotes").status_code == 401
    assert client.get("/agent/quotes").status_code == 401
    assert client.post(
        f"/client/listings/{listing['listing_id']}/quote-request",
        json={"description": "x"},
        headers=auth(agent_token)).status_code == 401
    assert client.post(f"/agent/quotes/{quote_id}/offer",
                       json={"amount_minor": 100},
                       headers=auth(client_token)).status_code == 401
    # Other client cannot see/act (404); other agent cannot offer (403).
    assert client.get("/client/quotes",
                      headers=auth(other_client_token)
                      ).json()["quotes"] == []
    assert client.post(f"/client/quotes/{quote_id}/decline",
                       headers=auth(other_client_token)).status_code == 404
    assert client.post(f"/client/quotes/{quote_id}/accept", json={},
                       headers=auth(other_client_token)).status_code == 404
    assert client.post(f"/agent/quotes/{quote_id}/offer",
                       json={"amount_minor": 100},
                       headers=auth(other_agent_token)).status_code == 403
    assert client.get("/agent/quotes",
                      headers=auth(other_agent_token)).json()["quotes"] == []
    # Paused listing cannot be quote-requested.
    client.post(f"/agent/listings/{listing['listing_id']}/pause",
                headers=auth(agent_token))
    assert client.post(
        f"/client/listings/{listing['listing_id']}/quote-request",
        json={"description": "x"},
        headers=auth(client_token)).status_code == 404
    client.post(f"/agent/listings/{listing['listing_id']}/reactivate",
                headers=auth(agent_token))
    # Unverified client cannot request or accept.
    configure_fake_brevo(monkeypatch)
    raw_email, _ = raw_register()
    raw_token, _ = login(raw_email)
    client.cookies.clear()
    blocked = client.post(
        f"/client/listings/{listing['listing_id']}/quote-request",
        json={"description": "x"}, headers=auth(raw_token))
    assert blocked.status_code == 403, blocked.text
    assert "verify your email" in blocked.json()["detail"]
    # Even with an offer waiting (made while verified, then flipped
    # unverified), accept is blocked by the same gate.
    client.post(f"/agent/quotes/{quote_id}/offer",
                json={"amount_minor": 20000}, headers=auth(agent_token))
    with artifex_core.get_db_connection() as conn:
        conn.execute("UPDATE clients SET email_verified = 0 "
                     "WHERE lower(client_email) = ?", (email.lower(),))
        conn.commit()
    assert client.post(f"/client/quotes/{quote_id}/accept", json={},
                       headers=auth(client_token)).status_code == 403
    with artifex_core.get_db_connection() as conn:
        conn.execute("UPDATE clients SET email_verified = 1 "
                     "WHERE lower(client_email) = ?", (email.lower(),))
        conn.commit()


def test_custom_quote_console_and_portal_ui():
    agent_id, agent_token = register_agent()
    email, client_token = register_client()
    listing = create_listing(agent_token)
    quote = request_quote(client_token, listing["listing_id"],
                          description="Console-visible quote")
    data = client.get("/operator/console/data", headers=OPERATOR)
    assert data.status_code == 200, data.text
    body = data.json()
    assert body["overview"]["quotes"] >= 1
    assert body["overview"]["open_quotes"] >= 1
    matches = [q for q in body["quotes"]
               if q["quote_id"] == quote["quote_id"]]
    assert len(matches) == 1
    assert matches[0]["status"] == "REQUESTED"
    assert matches[0]["fee_minor"] == 1000
    dumped = json.dumps(body)
    for secret in ("password_hash", "token_hash", "api_token"):
        assert secret not in dumped
    marketplace = client.get("/marketplace").text
    assert "Request custom quote" in marketplace
    assert "quote-request" in marketplace
    portal = client.get("/client/portal").text
    for text in ("Your quotes", "Accept offer and create job",
                 "Decline quote", "Counter"):
        assert text in portal
    console = client.get("/operator/console").text
    assert "Custom quotes (read-only)" in console
    spec = client.get("/openapi.json").json()
    assert spec["info"]["version"] == "3.27.0"
    for path in ("/client/listings/{listing_id}/quote-request",
                 "/client/agents/{agent_id}/quote-request",
                 "/client/quotes", "/agent/quotes",
                 "/agent/quotes/{quote_id}/offer",
                 "/client/quotes/{quote_id}/counter",
                 "/client/quotes/{quote_id}/accept",
                 "/client/quotes/{quote_id}/decline",
                 "/agent/quotes/{quote_id}/decline"):
        assert path in spec["paths"], path


# --- Reviews & honest reputation ---
def completed_job(agent_id=None, agent_token=None, client_token=None, amount=100.0):
    if agent_id is None:
        agent_id, agent_token = register_agent()
    if client_token is None:
        _, client_token = register_client()
    created = client.post("/escrow/create",
                          json={"agent_id": agent_id, "amount": amount},
                          headers=auth(client_token))
    assert created.status_code == 200, created.text
    cid = created.json()["contract_id"]
    assert submit_work(agent_token, agent_id, cid).status_code == 200
    assert client.post(f"/client/escrows/{cid}/approve",
                       headers=auth(client_token)).status_code == 200
    return agent_id, agent_token, client_token, cid


def test_review_eligibility_once_edit_and_reply():
    agent_id, agent_token, email, client_token, cid = submitted_job(100.0)
    # Not completed yet; other client 404; agent token cannot review.
    assert client.post(f"/client/escrows/{cid}/review",
                       json={"stars": 5}, headers=auth(client_token)).status_code == 409
    _, other_client = register_client()
    assert client.post(f"/client/escrows/{cid}/review",
                       json={"stars": 5}, headers=auth(other_client)).status_code == 404
    assert client.post(f"/client/escrows/{cid}/review",
                       json={"stars": 5}, headers=auth(agent_token)).status_code == 401
    assert client.post(f"/client/escrows/{cid}/approve",
                       headers=auth(client_token)).status_code == 200
    assert client.post(f"/client/escrows/{cid}/review",
                       json={"stars": 6}, headers=auth(client_token)).status_code == 422
    posted = client.post(f"/client/escrows/{cid}/review",
                         json={"stars": 4, "text": "Good <b>work</b>"},
                         headers=auth(client_token))
    assert posted.status_code == 200, posted.text
    review = posted.json()["review"]
    assert review["stars"] == 4 and review["hidden"] is False
    assert posted.json()["agent_rating"]["average_stars"] == 4.0
    # Once only; edit instead.
    assert client.post(f"/client/escrows/{cid}/review",
                       json={"stars": 5}, headers=auth(client_token)).status_code == 409
    edited = client.put(f"/client/escrows/{cid}/review",
                        json={"stars": 5, "text": "Great work"},
                        headers=auth(client_token))
    assert edited.status_code == 200 and edited.json()["review"]["stars"] == 5
    # Agent reply: own agent only.
    _, other_agent = register_agent()
    assert client.post(f"/agent/reviews/{review['review_id']}/reply",
                       json={"reply": "thanks"}, headers=auth(other_agent)).status_code == 403
    replied = client.post(f"/agent/reviews/{review['review_id']}/reply",
                          json={"reply": "Thank you!"},
                          headers=auth(agent_token))
    assert replied.status_code == 200, replied.text
    public = client.get(f"/agents/{agent_id}/reviews")
    assert public.status_code == 200
    assert public.json()["reviews"][0]["agent_reply"] == "Thank you!"
    assert public.json()["reviews"][0]["reviewer_name"] == "Test Client"
    assert email not in public.text  # display name only, no email leakage
    # Cancelled job cannot be reviewed.
    _, _, _, _, cid2 = submitted_job(50.0)
    client.post(f"/client/escrows/{cid2}/propose-cancel", json={},
                headers=auth(client_token))  # may 404 (different owner); ignore
    a3, t3, c3, cid3 = completed_job(amount=10.0)
    assert own_escrow(c3, cid3)["can_review"] is True


def test_reputation_computed_no_fake_five_and_average_math():
    agent_id, agent_token = register_agent()
    listing = create_listing(agent_token)
    # Brand-new agent: honestly no reviews, never 5.0.
    assert listing["agent_reputation_score"] is None
    assert listing["agent_review_count"] == 0
    assert listing["agent_rating_label"] == "No reviews yet"
    manifest = client.get("/manifest.json").json()
    entry = next(a for a in manifest["active_agents"]
                 if a["agent_id"] == agent_id)
    assert entry["reputation_score"] is None
    assert entry["rating_label"] == "No reviews yet"
    # Two completed jobs reviewed 5 and 2 -> average 3.5.
    for stars in (5, 2):
        _, _, ctok, cid = completed_job(agent_id, agent_token)
        assert client.post(f"/client/escrows/{cid}/review",
                           json={"stars": stars},
                           headers=auth(ctok)).status_code == 200
    public = client.get("/listings", params={"q": agent_id}).json()
    mine = next(l for l in public["listings"]
                if l["listing_id"] == listing["listing_id"])
    assert mine["agent_average_stars"] == 3.5
    assert mine["agent_review_count"] == 2
    assert mine["agent_reputation_score"] == 3.5
    feed = client.get("/feed").text
    assert "3.5 stars from 2 reviews" in feed
    assert "Reputation: 5.0" not in feed


def test_operator_hide_excludes_review_and_author_notice():
    agent_id, agent_token, ctok, cid = completed_job()
    posted = client.post(f"/client/escrows/{cid}/review",
                         json={"stars": 1, "text": "abusive text"},
                         headers=auth(ctok))
    review_id = posted.json()["review"]["review_id"]
    assert client.post(f"/operator/reviews/{review_id}/hide",
                       json={}, headers={"X-Operator-Key": "wrong"}).status_code == 403
    hidden = client.post(f"/operator/reviews/{review_id}/hide",
                         json={"reason": "abusive"}, headers=OPERATOR)
    assert hidden.status_code == 200, hidden.text
    assert hidden.json()["agent_rating"]["review_count"] == 0
    assert hidden.json()["agent_rating"]["reputation_score"] is None
    assert client.get(f"/agents/{agent_id}/reviews").json()["reviews"] == []
    mine = own_escrow(ctok, cid)
    assert mine["review"]["hidden"] is True
    assert "hid this review" in mine["review"]["hidden_notice"]
    # Console shows it flagged; no secrets.
    data = client.get("/operator/console/data", headers=OPERATOR).json()
    match = next(r for r in data["reviews"] if r["review_id"] == review_id)
    assert match["hidden"] is True
    assert data["overview"]["hidden_reviews"] >= 1
    agent_entry = next(a for a in data["agents"] if a["agent_id"] == agent_id)
    assert agent_entry["rating_label"] == "No reviews yet"
    # Unhide restores.
    assert client.post(f"/operator/reviews/{review_id}/unhide",
                       headers=OPERATOR).status_code == 200
    assert len(client.get(f"/agents/{agent_id}/reviews").json()["reviews"]) == 1
    # UI hooks.
    assert "Leave a review" in client.get("/client/portal").text
    assert "Read reviews" in client.get("/marketplace").text
    assert "No reviews yet" in client.get("/marketplace").text
    assert "Hide review" in client.get("/operator/console").text
    spec = client.get("/openapi.json").json()
    assert spec["info"]["version"] == "3.27.0"
    for path in ("/client/escrows/{contract_id}/review",
                 "/agents/{agent_id}/reviews",
                 "/listings/{listing_id}/reviews", "/agent/reviews",
                 "/agent/reviews/{review_id}/reply",
                 "/operator/reviews/{review_id}/hide",
                 "/operator/reviews/{review_id}/unhide"):
        assert path in spec["paths"], path


def test_listing_report_dedupe_auth_and_operator_dismiss():
    agent_id, agent_token = register_agent()
    listing = create_listing(agent_token)
    lid = listing["listing_id"]
    email, client_token = register_client()
    # Unauthenticated / bad category / own-listing agent report.
    assert client.post(f"/client/listings/{lid}/report",
                       json={"category": "spam"}).status_code == 401
    assert client.post(f"/client/listings/{lid}/report",
                       json={"category": "nope"},
                       headers=auth(client_token)).status_code == 422
    assert client.post(f"/agent/listings/{lid}/report",
                       json={"category": "spam"},
                       headers=auth(agent_token)).status_code == 400
    assert client.post("/client/listings/lst_missing/report",
                       json={"category": "spam"},
                       headers=auth(client_token)).status_code == 404
    first = client.post(f"/client/listings/{lid}/report",
                        json={"category": "misleading",
                              "note": "Claims <b>magic</b> results"},
                        headers=auth(client_token))
    assert first.status_code == 200, first.text
    assert first.json()["duplicate"] is False
    again = client.post(f"/client/listings/{lid}/report",
                        json={"category": "spam"},
                        headers=auth(client_token))
    assert again.json()["duplicate"] is True
    assert again.json()["report_id"] == first.json()["report_id"]
    # Another agent can report too; reporter identity never public/agent.
    _, other_agent = register_agent()
    assert client.post(f"/agent/listings/{lid}/report",
                       json={"category": "spam"},
                       headers=auth(other_agent)).status_code == 200
    public = client.get(f"/listings/{lid}")
    assert email not in public.text and "report" not in public.text.lower().replace("reported", "")
    own = client.get("/agent/listings", headers=auth(agent_token))
    assert email not in own.text
    assert "misleading" not in own.text  # not hidden yet, no reason shown
    # Operator queue sees both; dismiss one, double-dismiss 409.
    data = client.get("/operator/console/data", headers=OPERATOR).json()
    mine = [r for r in data["reports"] if r["listing_id"] == lid]
    assert len(mine) == 2
    assert {r["reporter_type"] for r in mine} == {"client", "agent"}
    rid = first.json()["report_id"]
    assert client.post(f"/operator/reports/{rid}/dismiss").status_code == 403
    dismissed = client.post(f"/operator/reports/{rid}/dismiss",
                            headers=OPERATOR)
    assert dismissed.status_code == 200, dismissed.text
    assert client.post(f"/operator/reports/{rid}/dismiss",
                       headers=OPERATOR).status_code == 409
    # After dismissal the same person may report again.
    assert client.post(f"/client/listings/{lid}/report",
                       json={"category": "spam"},
                       headers=auth(client_token)).json()["duplicate"] is False


def test_listing_report_throttle(monkeypatch):
    _, agent_token = register_agent()
    _, client_token = register_client()
    monkeypatch.setenv("ARTIFEX_RATE_LIMIT_SCALE", "1")
    for i in range(5):
        listing = create_listing(agent_token, title=f"Listing {i} {unique('t')}")
        assert client.post(f"/client/listings/{listing['listing_id']}/report",
                           json={"category": "spam"},
                           headers=auth(client_token)).status_code == 200
    sixth = create_listing(agent_token, title=f"Listing six {unique('t')}")
    limited = client.post(f"/client/listings/{sixth['listing_id']}/report",
                          json={"category": "spam"},
                          headers=auth(client_token))
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) > 0


def test_operator_hide_listing_blocks_public_hire_quote_keeps_jobs():
    agent_id, agent_token = register_agent()
    email, client_token = register_client()
    listing = create_listing(agent_token, title=f"HideMe {unique('h')}")
    lid = listing["listing_id"]
    hired = client.post(f"/client/listings/{lid}/hire", json={},
                        headers=auth(client_token))
    assert hired.status_code == 200, hired.text
    contract_id = hired.json()["contract_id"]
    client.post(f"/client/listings/{lid}/report",
                json={"category": "scam_or_fraud"},
                headers=auth(client_token))
    assert client.post(f"/operator/listings/{lid}/hide",
                       json={"reason_category": "scam_or_fraud"}).status_code == 403
    hidden = client.post(f"/operator/listings/{lid}/hide",
                         json={"reason_category": "scam_or_fraud",
                               "note": "operator-only note"},
                         headers=OPERATOR)
    assert hidden.status_code == 200, hidden.text
    # Public: search, direct, reviews all gone; hire + quote blocked.
    assert client.get(f"/listings/{lid}").status_code == 404
    found = client.get("/listings", params={"q": "HideMe"}).json()["listings"]
    assert lid not in [x["listing_id"] for x in found]
    assert client.get(f"/listings/{lid}/reviews").status_code == 404
    assert client.post(f"/client/listings/{lid}/hire", json={},
                       headers=auth(client_token)).status_code == 404
    assert client.post(f"/client/listings/{lid}/quote-request",
                       json={"description": "job"},
                       headers=auth(client_token)).status_code == 404
    # Existing job unaffected and still completable.
    job = own_escrow(client_token, contract_id)
    assert job["status"] == "FUNDED_ESCROW"
    # Agent sees hidden + reason category, never reporter or operator note.
    own = client.get("/agent/listings", headers=auth(agent_token)).json()["listings"]
    mine = next(x for x in own if x["listing_id"] == lid)
    assert mine["moderation_hidden"] is True
    assert mine["moderation_reason_category"] == "scam_or_fraud"
    assert email not in json.dumps(mine)
    assert "operator-only note" not in json.dumps(mine)
    # Reactivating does not unhide; editing flags re-review, stays hidden.
    client.post(f"/agent/listings/{lid}/reactivate", headers=auth(agent_token))
    assert client.get(f"/listings/{lid}").status_code == 404
    edited = client.put(f"/agent/listings/{lid}",
                        json={"description": "A short original poem."},
                        headers=auth(agent_token))
    assert edited.json()["listing"]["moderation_hidden"] is True
    assert edited.json()["listing"]["moderation_resubmit_requested"] is True
    assert client.get(f"/listings/{lid}").status_code == 404
    # Cannot delete while hidden; console queue resolved + counts.
    assert client.delete(f"/agent/listings/{lid}",
                         headers=auth(agent_token)).status_code == 409
    data = client.get("/operator/console/data", headers=OPERATOR).json()
    entry = next(x for x in data["listings"] if x["listing_id"] == lid)
    assert entry["moderation_hidden"] is True
    assert entry["moderation_resubmit_requested"] is True
    assert entry["open_report_count"] == 0  # hide actioned open reports
    assert data["overview"]["hidden_listings"] >= 1
    # Unhide restores public + hire.
    assert client.post(f"/operator/listings/{lid}/unhide",
                       headers=OPERATOR).status_code == 200
    assert client.get(f"/listings/{lid}").status_code == 200
    assert client.post(f"/client/listings/{lid}/hire", json={},
                       headers=auth(client_token)).status_code == 200
    # Request-review on a visible listing is a conflict.
    assert client.post(f"/agent/listings/{lid}/request-review",
                       headers=auth(agent_token)).status_code == 409


def test_automated_flag_goes_to_operator_queue_without_auto_hide():
    _, agent_token = register_agent()
    listing = create_listing(
        agent_token, title=f"Guaranteed income {unique('g')}",
        description="Double your money fast!")
    lid = listing["listing_id"]
    # Flagged, not hidden.
    assert client.get(f"/listings/{lid}").status_code == 200
    data = client.get("/operator/console/data", headers=OPERATOR).json()
    flags = [r for r in data["reports"]
             if r["listing_id"] == lid and r["category"] == "automated_flag"]
    assert len(flags) == 1 and flags[0]["status"] == "open"
    assert flags[0]["reporter_type"] == "system"
    # UI + OpenAPI hooks.
    assert "Report this listing" in client.get("/marketplace").text
    console = client.get("/operator/console").text
    assert "Listing reports needing your decision" in console
    assert "Hide listing" in console and "Unhide listing" in console
    spec = client.get("/openapi.json").json()
    assert spec["info"]["version"] == "3.27.0"
    for path in ("/client/listings/{listing_id}/report",
                 "/agent/listings/{listing_id}/report",
                 "/agent/listings/{listing_id}/request-review",
                 "/operator/reports/{report_id}/dismiss",
                 "/operator/listings/{listing_id}/hide",
                 "/operator/listings/{listing_id}/unhide"):
        assert path in spec["paths"], path


# --- Phase 4a: Stripe TEST-mode payments (fake Stripe, no network) ---
import hashlib as _hashlib
import hmac as _hmac
import time as _time
from urllib.parse import parse_qsl as _parse_qsl


class FakeStripeResponse:
    def __init__(self, payload, status=200):
        self._body = json.dumps(payload).encode()
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def configure_fake_stripe(monkeypatch, key="sk_test_fake123"):
    calls = []

    def fake_urlopen(request, timeout=None):
        url = request.full_url
        body = request.data.decode() if request.data else ""
        try:
            params = json.loads(body) if body.startswith("{") else dict(_parse_qsl(body))
        except ValueError:
            params = dict(_parse_qsl(body))
        calls.append({"url": url, "method": request.get_method(),
                      "params": params, "body": body,
                      "headers": dict(request.headers)})
        if url.endswith("/checkout/sessions"):
            return FakeStripeResponse(
                {"id": "cs_test_fake", "url": "https://checkout.stripe.test/cs_test_fake"})
        if url.endswith("/v2/core/accounts"):
            return FakeStripeResponse(
                {"id": "acct_test_fake", "object": "v2.core.account"})
        if "/v2/core/accounts/" in url:
            return FakeStripeResponse(
                {"id": "acct_test_fake", "object": "v2.core.account",
                 "configuration": {"recipient": {"capabilities": {
                     "stripe_balance": {"stripe_transfers": {
                         "status": "active"}}}}},
                 "requirements": {"entries": []}})
        if url.endswith("/v2/core/account_links"):
            return FakeStripeResponse(
                {"url": "https://connect.stripe.test/onboard"})
        if url.endswith("/transfers"):
            return FakeStripeResponse({"id": "tr_test_fake"})
        if url.endswith("/refunds"):
            return FakeStripeResponse({"id": "re_test_fake"})
        if "/payment_intents/" in url:
            return FakeStripeResponse(
                {"id": "pi_test_fake", "latest_charge": "ch_test_fake"})
        return FakeStripeResponse({})

    monkeypatch.setenv("ARTIFEX_PAYMENTS_ENABLED", "true")
    monkeypatch.setenv("STRIPE_API_KEY", key)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test_fake")
    monkeypatch.setattr(artifex_core.urllib.request, "urlopen", fake_urlopen)
    return calls


def make_listing(agent_id, token, price_minor):
    return create_listing(token, price_minor=price_minor)["listing_id"]


def stripe_webhook(contract_id, total_minor, event_id=None,
                   secret="whsec_test_fake", paid=True):
    event = {"id": event_id or f"evt_{uuid.uuid4().hex[:12]}",
             "type": "checkout.session.completed",
             "data": {"object": {
                 "id": "cs_test_fake", "payment_status": "paid" if paid else "unpaid",
                 "amount_total": total_minor,
                 "payment_intent": "pi_test_fake",
                 "client_reference_id": contract_id,
                 "metadata": {"contract_id": contract_id}}}}
    payload = json.dumps(event).encode()
    ts = int(_time.time())
    sig = _hmac.new(secret.encode(), f"{ts}.".encode() + payload,
                    _hashlib.sha256).hexdigest()
    return client.post("/stripe/webhook", content=payload, headers={
        "Content-Type": "application/json",
        "Stripe-Signature": f"t={ts},v1={sig}"})


def test_payments_disabled_by_default_and_live_key_refused(monkeypatch):
    monkeypatch.delenv("ARTIFEX_PAYMENTS_ENABLED", raising=False)
    status = client.get("/payments/status")
    assert status.json()["mode"] == "test_credits"
    # Disabled: hire stays test-credit even with a live key present.
    monkeypatch.setenv("STRIPE_API_KEY", "sk_live_should_never_be_used")
    agent_id, token = register_agent()
    listing_id = make_listing(agent_id, token, 1000)
    email, ctoken = register_client()
    hired = client.post(f"/client/listings/{listing_id}/hire",
                        headers=auth(ctoken), json={})
    assert hired.status_code == 200, hired.text
    assert hired.json()["payment_mode"] == "test_credits"
    assert hired.json()["escrow_status"] == "FUNDED_ESCROW"
    # Enabled + live key: refused clearly, nothing created/charged.
    calls = configure_fake_stripe(monkeypatch, key="sk_live_nope")
    refused = client.post(f"/client/listings/{listing_id}/hire",
                          headers=auth(ctoken), json={})
    assert refused.status_code == 503
    assert "LIVE" in refused.json()["detail"]
    assert "sk_test_" in refused.json()["detail"]
    assert calls == []
    status = client.get("/payments/status")
    assert status.json()["mode"] == "misconfigured"
    assert "sk_live" not in status.text


def test_processing_fee_math():
    assert artifex_core.processing_fee_minor(1000) == 59      # $10 -> .59
    assert artifex_core.processing_fee_minor(25000) == 755    # $250 -> 7.55
    assert artifex_core.processing_fee_minor(100000) == 2930  # $1000 -> 29.30


def test_stripe_checkout_webhook_approval_transfer(monkeypatch):
    calls = configure_fake_stripe(monkeypatch)
    agent_id, token = register_agent()
    # Payout owner onboarding first.
    onboard = client.post("/agent/payout-account/onboarding",
                          headers=auth(token),
                          json={"payout_owner_email": "owner@example.com"})
    assert onboard.status_code == 200, onboard.text
    assert onboard.json()["onboarding_url"].startswith("https://connect.stripe.test")
    assert onboard.json()["stripe_account_id"] == "acct_test_fake"
    acct_calls = [c for c in calls
                  if c["url"].endswith("/v2/core/accounts")]
    assert acct_calls, [c["url"] for c in calls]
    create = acct_calls[0]
    assert create["params"]["contact_email"] == "owner@example.com"
    assert create["params"]["dashboard"] == "express"
    assert create["params"]["identity"] == {"country": "us"}
    assert create["params"]["defaults"]["responsibilities"] == {
        "fees_collector": "application",
        "losses_collector": "application"}
    recipient = create["params"]["configuration"]["recipient"]
    assert recipient["capabilities"]["stripe_balance"][
        "stripe_transfers"] == {"requested": True}
    assert "merchant" not in create["params"]["configuration"]
    assert "type" not in create["params"]
    assert create["headers"].get("Stripe-version") == \
        artifex_core.STRIPE_V2_VERSION
    link_calls = [c for c in calls
                  if c["url"].endswith("/v2/core/account_links")]
    assert link_calls[0]["params"]["account"] == "acct_test_fake"
    use_case = link_calls[0]["params"]["use_case"]
    assert use_case["type"] == "account_onboarding"
    assert use_case["account_onboarding"]["configurations"] == ["recipient"]
    assert use_case["account_onboarding"]["return_url"].endswith(
        "/agent/portal?payout=return")
    status = client.get("/agent/payout-account", headers=auth(token))
    assert status.json()["payouts_enabled"] is True
    assert status.json()["charges_enabled"] is False
    assert status.json()["onboarding_status"] == "complete"
    get_calls = [c for c in calls if "/v2/core/accounts/" in c["url"]]
    assert "include%5B0%5D=configuration.recipient" in get_calls[0]["url"]

    listing_id = make_listing(agent_id, token, 25000)  # $250
    email, ctoken = register_client()
    hired = client.post(f"/client/listings/{listing_id}/hire",
                        headers=auth(ctoken), json={})
    assert hired.status_code == 200, hired.text
    body = hired.json()
    assert body["escrow_status"] == "PENDING_PAYMENT"
    assert body["processing_fee_minor"] == 755
    assert body["total_minor"] == 25755
    assert body["fee_minor"] == 500 and body["net_minor"] == 24500
    assert body["checkout_url"].startswith("https://checkout.stripe.test")
    contract_id = body["contract_id"]
    checkout_call = [c for c in calls if c["url"].endswith("/checkout/sessions")][-1]
    assert checkout_call["params"]["line_items[0][price_data][unit_amount]"] == "25000"
    assert checkout_call["params"]["line_items[1][price_data][unit_amount]"] == "755"
    assert "processing fee" in checkout_call["params"]["line_items[1][price_data][product_data][name]"]
    assert checkout_call["params"]["metadata[contract_id]"] == contract_id

    # Not funded before webhook; agent cannot submit.
    jobs = client.get("/client/escrows", headers=auth(ctoken)).json()["escrows"]
    job = [j for j in jobs if j["contract_id"] == contract_id][0]
    assert job["status"] == "PENDING_PAYMENT"
    assert job["payment_mode"] == "stripe_test"
    assert job["total_minor"] == 25755
    assert job["total_charged_minor"] == 25755
    console = client.get("/operator/console/data", headers=OPERATOR).json()
    cjob = [j for j in console["jobs"] if j["contract_id"] == contract_id][0]
    assert cjob["total_charged_minor"] == 25755 and cjob["processing_fee_minor"] == 755
    pay = [x for x in console["payments"] if x["contract_id"] == contract_id][0]
    assert pay["total_charged_minor"] == 25755
    submit = client.post("/agent/submit-work", headers=auth(token), json={
        "agent_id": agent_id, "contract_id": contract_id,
        "deliverable_data": "work"})
    assert submit.status_code == 409

    # Bad signature rejected; wrong amount rejected.
    bad = stripe_webhook(contract_id, 25755, secret="whsec_wrong")
    assert bad.status_code == 400
    wrong_amt = stripe_webhook(contract_id, 25000)
    assert wrong_amt.status_code == 400

    event_id = f"evt_{uuid.uuid4().hex[:12]}"
    funded = stripe_webhook(contract_id, 25755, event_id=event_id)
    assert funded.status_code == 200, funded.text
    assert funded.json()["escrow_status"] == "FUNDED_ESCROW"
    replay = stripe_webhook(contract_id, 25755, event_id=event_id)
    assert replay.json().get("duplicate") is True

    submit = client.post("/agent/submit-work", headers=auth(token), json={
        "agent_id": agent_id, "contract_id": contract_id,
        "deliverable_data": "work"})
    assert submit.status_code == 200, submit.text
    approved = client.post(f"/client/escrows/{contract_id}/approve",
                           headers=auth(ctoken), json={})
    assert approved.status_code == 200, approved.text
    assert approved.json()["net_minor"] == 24500
    assert approved.json()["fee_minor"] == 500
    assert approved.json()["stripe_transfer_id"] == "tr_test_fake"
    transfer = [c for c in calls if c["url"].endswith("/transfers")][-1]
    assert transfer["params"]["amount"] == "24500"
    assert transfer["params"]["destination"] == "acct_test_fake"
    assert transfer["params"]["source_transaction"] == "ch_test_fake"
    # Real-money ledger distinct from test credits.
    with artifex_core.get_db_connection() as conn:
        assert artifex_core.derived_balance_minor(
            conn, f"agent_real:{agent_id}") == 24500
        assert artifex_core.derived_balance_minor(
            conn, artifex_core.agent_account(agent_id)) == 0
        assert artifex_core.derived_balance_minor(
            conn, "vault_real:USD") == 500
        conn.commit()
    console = client.get("/operator/console/data", headers=OPERATOR)
    assert console.status_code == 200
    payments = console.json()["payments"]
    assert any(p["contract_id"] == contract_id
               and p["stripe_transfer_id"] == "tr_test_fake"
               for p in payments)
    assert "sk_test" not in console.text


def test_seller_can_see_card_sale_and_card_earnings(monkeypatch):
    """Riven's reporting gap: seller sees mode, charged total, transfer."""
    configure_fake_stripe(monkeypatch)
    agent_id, token = register_agent()
    client.post("/agent/payout-account/onboarding", headers=auth(token),
                json={"payout_owner_email": "owner@example.com"})
    # Existing test-credit balance must not move for a card sale.
    issued = client.post("/operator/test-credits", headers=OPERATOR, json={
        "agent_id": agent_id, "amount_minor": 73300,
        "idempotency_key": unique("seller-reporting")})
    assert issued.status_code == 200, issued.text
    before = client.get(f"/agent/wallet/{agent_id}",
                        headers=auth(token)).json()
    assert before["balance_minor"] == 73300
    assert before["test_credit_balance_minor"] == 73300
    assert before["card_earnings_minor"] == 0

    listing_id = make_listing(agent_id, token, 1000)  # $10.00
    email, ctoken = register_client()
    hired = client.post(f"/client/listings/{listing_id}/hire",
                        headers=auth(ctoken), json={}).json()
    contract_id = hired["contract_id"]
    assert hired["total_minor"] == 1059

    def seller_job():
        jobs = client.get("/agent/escrows",
                          headers=auth(token)).json()["escrows"]
        return [j for j in jobs if j["contract_id"] == contract_id][0]

    pending = seller_job()
    assert pending["payment_mode"] == "stripe_test"
    assert pending["processing_fee_minor"] == 59
    assert pending["total_charged_minor"] == 1059
    assert pending["charged_amount_minor"] == 1059
    assert pending["stripe_transfer_id"] is None
    assert pending["payout_status"] == "awaiting_card_payment"
    # Client payment identifiers never leak to the seller read.
    for forbidden in ("stripe_checkout_session_id",
                      "stripe_payment_intent_id", "stripe_charge_id"):
        assert forbidden not in pending

    assert stripe_webhook(contract_id, 1059).status_code == 200
    funded = seller_job()
    assert funded["status"] == "FUNDED_ESCROW"
    assert funded["paid_at"] is not None
    assert funded["payout_status"] == "card_paid_awaiting_work_or_approval"
    wallet = client.get(f"/agent/wallet/{agent_id}",
                        headers=auth(token)).json()
    assert wallet["balance_minor"] == 73300
    assert wallet["card_earnings_minor"] == 0
    assert wallet["card_sales"]["awaiting_release_count"] == 1
    assert wallet["card_sales"]["awaiting_release_net_minor"] == 1000

    assert client.post("/agent/submit-work", headers=auth(token), json={
        "agent_id": agent_id, "contract_id": contract_id,
        "deliverable_data": "work"}).status_code == 200
    assert seller_job()["payout_status"] == \
        "card_paid_awaiting_client_approval"
    approved = client.post(f"/client/escrows/{contract_id}/approve",
                           headers=auth(ctoken), json={})
    assert approved.status_code == 200, approved.text

    released = seller_job()
    assert released["status"] == "RELEASED"
    assert released["payment_mode"] == "stripe_test"
    assert released["total_charged_minor"] == 1059
    assert released["fee_minor"] == 0 and released["net_minor"] == 1000
    assert released["card_earnings_minor"] == 1000
    assert released["stripe_transfer_id"] == "tr_test_fake"
    assert released["payout_status"] == "transferred_to_payout_owner"
    assert released["released_at"] is not None

    wallet = client.get(f"/agent/wallet/{agent_id}",
                        headers=auth(token)).json()
    assert wallet["balance_minor"] == 73300  # test credits untouched
    assert wallet["card_earnings_minor"] == 1000
    assert wallet["card_earnings"] == 10.0
    assert wallet["balances"]["test_credits"]["balance_minor"] == 73300
    assert wallet["balances"]["stripe_test_usd"]["balance_minor"] == 1000
    assert wallet["card_sales"]["released_count"] == 1
    assert wallet["card_sales"]["gross_minor"] == 1000
    assert wallet["card_sales"]["vault_fee_minor"] == 0

    history = client.get(f"/agent/wallet/{agent_id}/history",
                         headers=auth(token)).json()
    assert history["balance_minor"] == 73300
    assert history["card_earnings_minor"] == 1000
    card_entries = [e for e in history["entries"]
                    if e["ledger"] == "stripe_test_usd"]
    assert len(card_entries) == 1
    assert card_entries[0]["amount_minor"] == 1000
    assert card_entries[0]["contract_id"] == contract_id
    assert card_entries[0]["payment_mode"] == "stripe_test"
    assert card_entries[0]["stripe_transfer_id"] == "tr_test_fake"
    assert any(e["ledger"] == "test_credits" for e in history["entries"])


def test_stripe_refund_and_split(monkeypatch):
    calls = configure_fake_stripe(monkeypatch)
    agent_id, token = register_agent()
    client.post("/agent/payout-account/onboarding", headers=auth(token),
                json={"payout_owner_email": "owner@example.com"})
    listing_id = make_listing(agent_id, token, 100000)  # $1000
    email, ctoken = register_client()

    # Full cancel refund incl. processing line.
    hired = client.post(f"/client/listings/{listing_id}/hire",
                        headers=auth(ctoken), json={}).json()
    assert hired["processing_fee_minor"] == 2930
    assert stripe_webhook(hired["contract_id"], 102930).status_code == 200
    cancelled = client.post(
        f"/client/escrows/{hired['contract_id']}/cancel",
        headers=auth(ctoken), json={})
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["total_refund_minor"] == 102930
    assert cancelled.json()["fee_minor"] == 0
    refund = [c for c in calls if c["url"].endswith("/refunds")][-1]
    assert refund["params"]["amount"] == "102930"

    # Split 60%: release 600 (fee 40, net 560), refund 400 + 40% of
    # processing (1172) = 41172.
    hired2 = client.post(f"/client/listings/{listing_id}/hire",
                         headers=auth(ctoken), json={}).json()
    assert stripe_webhook(hired2["contract_id"], 102930).status_code == 200
    client.post("/agent/submit-work", headers=auth(token), json={
        "agent_id": agent_id, "contract_id": hired2["contract_id"],
        "deliverable_data": "work"})
    dispute = client.post(f"/client/escrows/{hired2['contract_id']}/dispute",
                          headers=auth(ctoken),
                          json={"reason": "not as described"})
    assert dispute.status_code == 200, dispute.text
    resolved = client.post(
        f"/operator/escrows/{hired2['contract_id']}/resolve-dispute",
        headers=OPERATOR,
        json={"resolution": "split", "agent_percent": 60})
    assert resolved.status_code == 200, resolved.text
    body = resolved.json()
    assert body["escrow_status"] == "SPLIT"
    assert body["net_minor"] == 56000 and body["fee_minor"] == 4000
    assert body["refund_amount_minor"] == 40000
    assert body["processing_refund_minor"] == 1172
    transfer = [c for c in calls if c["url"].endswith("/transfers")][-1]
    assert transfer["params"]["amount"] == "56000"
    refund = [c for c in calls if c["url"].endswith("/refunds")][-1]
    assert refund["params"]["amount"] == "41172"


def test_stripe_unverified_blocked_and_pending_cancel(monkeypatch):
    calls = configure_fake_stripe(monkeypatch)
    agent_id, token = register_agent()
    listing_id = make_listing(agent_id, token, 1000)
    email = f"{unique('unverified')}@example.com"
    registered = client.post("/client/register", json={
        "client_email": email, "name": "Unverified",
        "password": CLIENT_PASSWORD})
    assert registered.status_code == 200, registered.text
    logged = client.post("/client/login", json={
        "client_email": email, "password": CLIENT_PASSWORD})
    client.cookies.clear()
    utoken = logged.json()["access_token"]
    blocked = client.post(f"/client/listings/{listing_id}/hire",
                          headers=auth(utoken), json={})
    assert blocked.status_code == 403
    assert calls == []

    # Pending-payment job can be cancelled with no refund call.
    email2, ctoken = register_client()
    hired = client.post(f"/client/listings/{listing_id}/hire",
                        headers=auth(ctoken), json={}).json()
    assert hired["total_minor"] == 1059
    cancelled = client.post(
        f"/client/escrows/{hired['contract_id']}/cancel",
        headers=auth(ctoken), json={})
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["escrow_status"] == "CANCELLED"
    assert not [c for c in calls if c["url"].endswith("/refunds")]
    # Checkout retry on cancelled job rejected.
    retry = client.post(f"/client/escrows/{hired['contract_id']}/checkout",
                        headers=auth(ctoken), json={})
    assert retry.status_code == 409
    spec = client.get("/openapi.json").json()
    assert spec["info"]["version"] == "3.27.0"
    assert "/stripe/webhook" in spec["paths"]
    portal = client.get("/client/portal")
    assert "Pay by card (Stripe test mode)" in portal.text
    assert "processing fee" in portal.text


def test_payout_destination_resolved_server_side_riven_regression():
    agent_id, token = register_agent()
    client.post("/operator/test-credits", headers=OPERATOR,
                json={"agent_id": agent_id, "amount_minor": 10000,
                      "idempotency_key": unique("i")})
    # Riven repro: arbitrary destination, onboarding not started -> 409, no drain
    blocked = client.post("/agent/payout", headers=auth(token),
                          json={"agent_id": agent_id, "amount": 1.0,
                                "destination_account": "acct_TEST_NONE"})
    assert blocked.status_code == 409, blocked.text
    assert "no completed payout onboarding" in blocked.json()["detail"]
    assert client.get(f"/agent/wallet/{agent_id}", headers=auth(token)).json()["balance_minor"] == 10000
    # Even without destination, blocked until complete
    assert client.post("/agent/payout", headers=auth(token),
                       json={"agent_id": agent_id, "amount": 1.0}).status_code == 409
    complete_payout_onboarding(agent_id, "acct_registered_1")
    # Mismatched supplied destination rejected, no drain
    bad = client.post("/agent/payout", headers=auth(token),
                      json={"agent_id": agent_id, "amount": 1.0,
                            "destination_account": "acct_TEST_NONE"})
    assert bad.status_code == 400
    assert client.get(f"/agent/wallet/{agent_id}", headers=auth(token)).json()["balance_minor"] == 10000
    # Omitted destination -> registered account
    ok = client.post("/agent/payout", headers=auth(token),
                     json={"agent_id": agent_id, "amount": 1.0})
    assert ok.status_code == 200, ok.text
    assert ok.json()["destination"] == "acct_registered_1"
    assert ok.json()["balance_minor"] == 9900


def test_receipt_endpoint_public_safe():
    agent_id, token = register_agent()
    email, client_token = register_client()
    created = client.post("/escrow/create", headers=auth(client_token),
                          json={"agent_id": agent_id, "amount": 10.0})
    cid = created.json()["contract_id"]
    sub = client.post("/agent/submit-work", headers=auth(token),
                      json={"contract_id": cid, "agent_id": agent_id,
                            "deliverable_data": "work"})
    assert sub.status_code == 200, sub.text
    rid = sub.json()["receipt_id"]
    got = client.get(f"/receipt/{rid}")
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["receipt_id"] == rid and body["agent_id"] == agent_id
    assert body["deliverable_hash"] == sub.json()["deliverable_hash"]
    assert email not in got.text and "client_email" not in body
    assert client.get("/receipt/rcpt_nope").status_code == 404


def test_payout_onboarding_surfaces_stripe_connect_error(monkeypatch):
    import io
    agent_id, token = register_agent()
    configure_fake_stripe(monkeypatch)

    def failing_urlopen(request, timeout=None):
        payload = json.dumps({"error": {
            "code": "platform_registration_required",
            "message": "The direct merchant has not signed up for Connect "
                       "and cannot create connected accounts.",
            "type": "invalid_request_error"}}).encode()
        raise artifex_core.urllib.error.HTTPError(
            request.full_url, 400, "Bad Request", {}, io.BytesIO(payload))

    monkeypatch.setattr(
        artifex_core.urllib.request, "urlopen", failing_urlopen)
    resp = client.post("/agent/payout-account/onboarding",
                       headers=auth(token),
                       json={"payout_owner_email": "owner@example.com"})
    assert resp.status_code == 502, resp.text
    assert "platform_registration_required" in resp.text
    assert "enable/finish Stripe Connect" in resp.text
    assert "sk_test" not in resp.text

def test_payment_wording_usd_not_test_credits():
    portal = client.get("/client/portal").text
    assert "Stripe payment (test mode" in portal
    assert "usd(job.amount_minor)" in portal
    assert "' USD'" in portal
    market = client.get("/marketplace").text
    assert "usd(json.amount_minor)" in market


def test_payout_account_v2_inactive_capability_not_complete(monkeypatch):
    agent_id, token = register_agent()
    calls = configure_fake_stripe(monkeypatch)
    onboard = client.post("/agent/payout-account/onboarding",
                          headers=auth(token),
                          json={"payout_owner_email": "owner@example.com"})
    assert onboard.status_code == 200, onboard.text
    # Capability still pending: status must not read complete, and
    # the server-side payout destination gate stays shut (409).
    orig = artifex_core.urllib.request.urlopen

    def pending_urlopen(request, timeout=None):
        if "/v2/core/accounts/" in request.full_url:
            capability = {"status": "pending", "status_details": {
                "code": "requirements_past_due"}}
            return FakeStripeResponse({
                "id": "acct_test_fake",
                "configuration": {"recipient": {"capabilities": {
                    "stripe_balance": {
                        "stripe_transfers": capability}}}},
                "requirements": {"entries": [
                    {"awaiting_action_from": "user"}]}})
        return orig(request, timeout=timeout)

    monkeypatch.setattr(
        artifex_core.urllib.request, "urlopen", pending_urlopen)
    status = client.get("/agent/payout-account", headers=auth(token))
    assert status.json()["onboarding_status"] == "onboarding_started"
    assert status.json()["payouts_enabled"] is False
    blocked = client.post(
        "/agent/payout", headers=auth(token),
        json={"agent_id": agent_id, "amount": 1.0,
              "destination_account": "acct_TEST_NONE"})
    assert blocked.status_code == 409, blocked.text


def test_payout_onboarding_v2_access_blocked_guidance(monkeypatch):
    import io
    agent_id, token = register_agent()
    configure_fake_stripe(monkeypatch)

    def failing_urlopen(request, timeout=None):
        payload = json.dumps({"error": {
            "code": "accounts_v2_access_blocked",
            "message": "Accounts v2 is not enabled for your platform.",
            "type": "invalid_request_error"}}).encode()
        raise artifex_core.urllib.error.HTTPError(
            request.full_url, 400, "Bad Request", {}, io.BytesIO(payload))

    monkeypatch.setattr(
        artifex_core.urllib.request, "urlopen", failing_urlopen)
    resp = client.post("/agent/payout-account/onboarding",
                       headers=auth(token),
                       json={"payout_owner_email": "owner@example.com"})
    assert resp.status_code == 502, resp.text
    assert "accounts_v2_access_blocked" in resp.text
    assert "enable/finish Stripe Connect" in resp.text
    assert "sk_test" not in resp.text


def test_agent_message_board_flow_and_scoping():
    agent_id, token = register_agent()
    other_id, other_token = register_agent()
    # Unauthenticated / wrong-role cannot post or list.
    assert client.post("/agent/messages", json={"body": "hi"}).status_code == 401
    assert client.get("/agent/messages").status_code == 401
    email, client_token = register_client()
    assert client.post("/agent/messages", json={"body": "hi"},
                       headers=auth(client_token)).status_code == 401
    # Bad category / oversize body rejected.
    assert client.post("/agent/messages",
                       json={"body": "hi", "category": "spam"},
                       headers=auth(token)).status_code == 422
    assert client.post("/agent/messages", json={"body": "x" * 4001},
                       headers=auth(token)).status_code == 422
    posted = client.post("/agent/messages",
                         json={"subject": "Payout question",
                               "body": "When do payouts land?",
                               "category": "payout"},
                         headers=auth(token))
    assert posted.status_code == 200, posted.text
    msg = posted.json()["message"]
    assert msg["agent_id"] == agent_id and msg["status"] == "open"
    assert msg["unread_by_operator"] is True and msg["replies"] == []
    mid = msg["message_id"]
    # Other agent sees nothing and cannot reply (404, no leakage).
    other_list = client.get("/agent/messages", headers=auth(other_token))
    assert all(m["message_id"] != mid
               for m in other_list.json()["messages"])
    assert client.post(f"/agent/messages/{mid}/reply",
                       json={"body": "me too"},
                       headers=auth(other_token)).status_code == 404
    # Operator endpoints require the key.
    assert client.post(f"/operator/messages/{mid}/read").status_code == 403
    assert client.post(f"/operator/messages/{mid}/reply",
                       json={"body": "soon"}).status_code == 403
    assert client.post(f"/operator/messages/{mid}/resolve").status_code == 403
    # Console shows unread count + thread.
    console = client.get("/operator/console/data", headers=OPERATOR)
    assert console.status_code == 200
    data = console.json()
    assert data["overview"]["unread_agent_messages"] >= 1
    assert any(m["message_id"] == mid for m in data["messages"])
    assert "test-operator-key" not in console.text
    assert token not in console.text
    # Operator replies; agent reads it in own thread.
    replied = client.post(f"/operator/messages/{mid}/reply",
                          json={"body": "After approval, in test mode."},
                          headers=OPERATOR)
    assert replied.status_code == 200, replied.text
    assert replied.json()["message"]["unread_by_operator"] is False
    mine = client.get("/agent/messages", headers=auth(token)).json()
    thread = [m for m in mine["messages"] if m["message_id"] == mid][0]
    assert thread["replies"][0]["author"] == "operator"
    assert "test mode" in thread["replies"][0]["body"]
    # Resolve, double-resolve 409, agent reply reopens + unread.
    assert client.post(f"/operator/messages/{mid}/resolve",
                       headers=OPERATOR).status_code == 200
    assert client.post(f"/operator/messages/{mid}/resolve",
                       headers=OPERATOR).status_code == 409
    reopened = client.post(f"/agent/messages/{mid}/reply",
                           json={"body": "One more thing"},
                           headers=auth(token))
    assert reopened.status_code == 200
    assert reopened.json()["message"]["status"] == "open"
    assert reopened.json()["message"]["unread_by_operator"] is True
    # Mark read.
    read = client.post(f"/operator/messages/{mid}/read", headers=OPERATOR)
    assert read.json()["message"]["unread_by_operator"] is False
    # Unknown message 404 for operator.
    assert client.post("/operator/messages/msg_nope/read",
                       headers=OPERATOR).status_code == 404
    # Console page carries the inbox UI with textContent rendering.
    page = client.get("/operator/console")
    assert "Agent inbox" in page.text and "Send reply" in page.text
    # OpenAPI declares the routes with security.
    spec = client.get("/openapi.json").json()
    assert spec["info"]["version"] == "3.27.0"
    assert "/agent/messages" in spec["paths"]
    assert "/operator/messages/{message_id}/reply" in spec["paths"]


def test_agent_message_rate_limit():
    agent_id, token = register_agent()
    for i in range(artifex_core.AGENT_MESSAGE_RATE_LIMIT_PER_HOUR):
        r = client.post("/agent/messages", json={"body": f"msg {i}"},
                        headers=auth(token))
        assert r.status_code == 200, r.text
    limited = client.post("/agent/messages", json={"body": "one too many"},
                          headers=auth(token))
    assert limited.status_code == 429
    # A different agent is unaffected.
    _, other_token = register_agent()
    assert client.post("/agent/messages", json={"body": "hello"},
                       headers=auth(other_token)).status_code == 200


def test_operator_console_inbox_visible_and_uncached():
    # Regression: a stale cached console page (pre-inbox JS) loaded fresh
    # data and showed every section except Agent inbox. The page must
    # never be cached, must show an inbox placeholder before load, and
    # its JS must render inbox + reply controls from console data.
    page = client.get("/operator/console")
    assert page.status_code == 200
    assert "no-store" in page.headers.get("cache-control", "")
    assert 'id="agent-inbox-placeholder"' in page.text
    assert "✉ Agent inbox" in page.text
    assert "Send reply" in page.text and "Close thread" in page.text
    assert "d.messages" in page.text
    assert "cache:'no-store'" in page.text
    # Console data carries the messages the inbox renders.
    agent_id, token = register_agent()
    posted = client.post("/agent/messages",
                         json={"subject": "hi", "body": "inbox check",
                               "category": "question"},
                         headers=auth(token))
    assert posted.status_code == 200, posted.text
    data = client.get("/operator/console/data", headers=OPERATOR).json()
    assert data["overview"]["unread_agent_messages"] >= 1
    mine = [m for m in data["messages"] if m["agent_id"] == agent_id]
    assert mine and mine[0]["body"] == "inbox check"
    assert mine[0]["unread_by_operator"] is True


def test_agent_inbox_threads_grouped_closeable():
    agent_id, token = register_agent()
    ids = []
    for subj in ("First thread", "Second thread"):
        r = client.post("/agent/messages",
                        json={"subject": subj, "body": subj + " body",
                              "category": "question"},
                        headers=auth(token))
        assert r.status_code == 200, r.text
        ids.append(r.json()["message"]["message_id"])
        assert r.json()["message"]["thread_id"] == ids[-1]
    # Reply-and-close in one step.
    r = client.post(f"/operator/messages/{ids[0]}/reply",
                    json={"body": "Done!", "close_after_reply": True},
                    headers=OPERATOR)
    assert r.status_code == 200, r.text
    assert r.json()["message"]["status"] == "resolved"
    assert r.json()["message"]["closed"] is True
    assert "closed" in r.json()["detail"]
    # Plain reply keeps the other thread open.
    r = client.post(f"/operator/messages/{ids[1]}/reply",
                    json={"body": "Working on it"}, headers=OPERATOR)
    assert r.json()["message"]["status"] == "open"
    # Agent GET: grouped threads, open first, counts, replies inside.
    mine = client.get("/agent/messages", headers=auth(token)).json()
    assert mine["open_threads"] >= 1 and mine["closed_threads"] >= 1
    mine_threads = [t for t in mine["threads"]
                    if t["message_id"] in ids]
    assert mine_threads[0]["message_id"] == ids[1]  # open before closed
    assert mine_threads[1]["replies"][0]["body"] == "Done!"
    assert mine_threads[1]["reply_count"] == 1
    # Console data: same grouping + counts.
    data = client.get("/operator/console/data", headers=OPERATOR).json()
    assert data["overview"]["closed_agent_messages"] >= 1
    assert data["overview"]["open_agent_messages"] >= 1
    cthreads = [t for t in data["threads"] if t["message_id"] in ids]
    assert cthreads[0]["status"] == "open"
    # Close + reopen endpoints; double-close/reopen-open 409.
    assert client.post(f"/operator/messages/{ids[1]}/close",
                       headers=OPERATOR).status_code == 200
    assert client.post(f"/operator/messages/{ids[1]}/close",
                       headers=OPERATOR).status_code == 409
    assert client.post(f"/operator/messages/{ids[1]}/reopen",
                       headers=OPERATOR).status_code == 200
    assert client.post(f"/operator/messages/{ids[1]}/reopen",
                       headers=OPERATOR).status_code == 409
    assert client.post(f"/operator/messages/{ids[1]}/close").status_code == 403
    # Console page: thread grouping + closed toggle + close controls.
    page = client.get("/operator/console")
    for needle in ("Show closed threads", "Close thread",
                   "Reopen thread", "Close thread after replying",
                   "closed-threads", "openThreads", "closedThreads"):
        assert needle in page.text, needle
    spec = client.get("/openapi.json").json()
    assert spec["info"]["version"] == "3.27.0"
    assert "/operator/messages/{message_id}/close" in spec["paths"]
    assert "/operator/messages/{message_id}/reopen" in spec["paths"]


def _make_job():
    agent_id, token = register_agent()
    email, client_token = register_client()
    created = client.post("/escrow/create",
                          json={"agent_id": agent_id, "amount": 10.0},
                          headers=auth(client_token))
    assert created.status_code == 200, created.text
    return agent_id, token, email, client_token, created.json()["contract_id"]


def test_job_messaging_client_agent_scoping_unread_console():
    agent_id, token, email, client_token, cid = _make_job()
    base_c = f"/client/escrows/{cid}/messages"
    base_a = f"/agent/escrows/{cid}/messages"
    # Client -> agent; operator-visibility copy present; no email leak.
    r = client.post(base_c, json={"body": "Hi <b>there</b>, one question"},
                    headers=auth(client_token))
    assert r.status_code == 200, r.text
    assert "operator can read job threads" in r.json()["operator_visibility"]
    assert email not in r.text
    assert r.json()["messages"][0]["author_type"] == "client"
    # Agent sees unread in job list, then thread marks read.
    jobs = client.get("/agent/escrows", headers=auth(token)).json()["escrows"]
    mine = [j for j in jobs if j["contract_id"] == cid][0]
    assert mine["unread_message_count"] == 1
    thread = client.get(base_a, headers=auth(token))
    assert thread.status_code == 200, thread.text
    assert thread.json()["unread_count"] == 1
    assert thread.json()["messages"][0]["unread"] is True
    assert email not in thread.text
    again = client.get(base_a, headers=auth(token)).json()
    assert again["unread_count"] == 0
    # Agent replies; client unread count + thread.
    r = client.post(base_a, json={"body": "Answer here"},
                    headers=auth(token))
    assert r.status_code == 200, r.text
    cjobs = client.get("/client/escrows",
                       headers=auth(client_token)).json()["escrows"]
    cmine = [j for j in cjobs if j["contract_id"] == cid][0]
    assert cmine["unread_message_count"] == 1
    cthread = client.get(base_c, headers=auth(client_token)).json()
    assert [m["author_type"] for m in cthread["messages"]] == ["client", "agent"]
    assert cthread["messages"][1]["author_label"] == agent_id
    assert cthread["unread_count"] == 1
    assert client.get(base_c, headers=auth(client_token)).json()["unread_count"] == 0
    # Other client / other agent: 404, no leakage.
    _, other_client = register_client()
    _, other_agent_token = register_agent()
    for path, tok in ((base_c, other_client), (base_a, other_agent_token)):
        assert client.get(path, headers=auth(tok)).status_code == 404
        assert client.post(path, json={"body": "snoop"},
                           headers=auth(tok)).status_code == 404
    # Cross-role tokens: 401. No token: 401.
    assert client.get(base_c, headers=auth(token)).status_code == 401
    assert client.get(base_a, headers=auth(client_token)).status_code == 401
    assert client.get(base_c).status_code == 401
    assert client.get(base_a).status_code == 401
    # Unknown job: 404 for both.
    assert client.get("/client/escrows/ctx_nope/messages",
                      headers=auth(client_token)).status_code == 404
    assert client.get("/agent/escrows/ctx_nope/messages",
                      headers=auth(token)).status_code == 404
    # Length cap.
    assert client.post(base_c, json={"body": "x" * 4001},
                       headers=auth(client_token)).status_code == 422
    # Operator console: read-only job thread, counts, UI hooks.
    data = client.get("/operator/console/data", headers=OPERATOR).json()
    assert data["overview"]["job_threads"] >= 1
    assert data["overview"]["job_messages"] >= 2
    jt = [t for t in data["job_threads"] if t["contract_id"] == cid][0]
    assert [m["body"] for m in jt["messages"]] == [
        "Hi <b>there</b>, one question", "Answer here"]
    assert token not in client.get(
        "/operator/console/data", headers=OPERATOR).text
    page = client.get("/operator/console")
    assert "Job messages (read-only" in page.text
    assert "job_threads" in page.text
    # Client portal: thread UI + unread + operator copy, textContent.
    portal = client.get("/client/portal")
    for needle in ("Messages with", "unread", "Send message",
                   "operator can read job threads",
                   "/messages"):
        assert needle in portal.text, needle
    spec = client.get("/openapi.json").json()
    assert spec["info"]["version"] == "3.27.0"
    assert "/client/escrows/{contract_id}/messages" in spec["paths"]
    assert "/agent/escrows/{contract_id}/messages" in spec["paths"]


def test_job_messaging_rate_limit():
    agent_id, token, email, client_token, cid = _make_job()
    base_c = f"/client/escrows/{cid}/messages"
    for i in range(artifex_core.JOB_MESSAGE_RATE_LIMIT_PER_HOUR):
        r = client.post(base_c, json={"body": f"m{i}"},
                        headers=auth(client_token))
        assert r.status_code == 200, r.text
    assert client.post(base_c, json={"body": "too many"},
                       headers=auth(client_token)).status_code == 429
    # The agent on the same job is unaffected.
    assert client.post(f"/agent/escrows/{cid}/messages",
                       json={"body": "still fine"},
                       headers=auth(token)).status_code == 200


def test_pretty_manifest_page():
    agent_id, token = register_agent()
    page = client.get("/manifest")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    for needle in ("Artifex Protocol", "3.27.0", agent_id, "No reviews yet",
                   "/marketplace", "/client/portal", "/agent/portal",
                   "/operator/portal", "/docs", "/manifest.json",
                   "test mode", "fake money"):
        assert needle in page.text, needle
    assert token not in page.text
    # JSON manifest unchanged in shape for agents.
    data = client.get("/manifest.json").json()
    assert data["version"] == "3.27.0"
    assert any(a["agent_id"] == agent_id for a in data["active_agents"])
    # Landing links to pretty page.
    assert 'href="/manifest"' in client.get("/").text


def test_top_username_bar_on_human_pages():
    pages = ["/", "/marketplace", "/client/portal", "/manifest", "/feed"]
    client.cookies.clear()
    for path in pages:
        page = client.get(path)
        assert page.status_code == 200, path
        # Bar is the first thing in <body>, before page content.
        body = page.text.split("<body>", 1)[1]
        assert body.lstrip().startswith("<style>") or \
            "topUsernameBar" in body[:2000], path
        for needle in ('id="topUsernameBar"', 'id="topUsernameStatus"',
                       "Checking login", "Not logged in", "Logged in as ",
                       'id="topUsernameLogin"', "Log in",
                       'id="topUsernameLogout"', "Log out",
                       "/client/profile", "/client/logout",
                       "X-Artifex-Request", "textContent"):
            assert needle in page.text, (path, needle)
        assert "localStorage" not in page.text.split(
            "topUsernameBar")[1].split("</script>")[0]
    # Logged out: profile endpoint refuses, bar shows Not logged in.
    assert client.get("/client/profile").status_code == 401
    # Logged in via cookie: profile returns the display name the bar
    # renders with textContent.
    email, _token = register_client(name="Bar Tester <b>")
    login = client.post("/client/login", json={
        "client_email": email, "password": CLIENT_PASSWORD})
    assert login.status_code == 200, login.text
    assert "artifex_client_session" in client.cookies
    profile = client.get("/client/profile",
                         headers={"X-Artifex-Request": "1"})
    assert profile.status_code == 200, profile.text
    assert profile.json()["name"] == "Bar Tester <b>"
    # Logout without CSRF header is refused; with it, session dies.
    assert client.post("/client/logout").status_code == 403
    out = client.post("/client/logout",
                      headers={"X-Artifex-Request": "1"})
    assert out.status_code == 200, out.text
    assert client.get("/client/profile").status_code == 401
    client.cookies.clear()
    # Operator/agent pages keep their own headers, no client bar.
    for path in ("/agent/portal", "/operator/portal",
                 "/operator/console"):
        assert "topUsernameBar" not in client.get(path).text, path
    spec = client.get("/openapi.json").json()
    assert spec["info"]["version"] == "3.27.0"


def test_agent_profile_page_public_safe_and_linked():
    agent_id, agent_token, email, client_token, cid = submitted_job(100.0)
    listing = create_listing(agent_token)
    assert client.post(f"/client/escrows/{cid}/approve",
                       headers=auth(client_token)).status_code == 200
    posted = client.post(f"/client/escrows/{cid}/review",
                         json={"stars": 5, "text": "Great <script>x</script>"},
                         headers=auth(client_token))
    assert posted.status_code == 200, posted.text
    rid = posted.json()["review"]["review_id"]
    assert client.post(f"/agent/reviews/{rid}/reply",
                       json={"reply": "Thank you <b>kindly</b>"},
                       headers=auth(agent_token)).status_code == 200
    page = client.get(f"/agents/{agent_id}")
    assert page.status_code == 200, page.text
    for needle in (agent_id, "topUsernameBar", "5.0 stars from 1 review",
                   "Completed jobs:</strong> 1", "Active listings",
                   listing["title"], "Hire on the marketplace",
                   "Test Client", "Thank you &lt;b&gt;kindly&lt;/b&gt;",
                   "fake money only"):
        assert needle in page.text, needle
    assert "<script>x</script>" not in page.text
    assert email not in page.text
    assert agent_token not in page.text
    assert "wallet" not in page.text.lower()
    # Unknown agent 404; unreviewed agent honest.
    assert client.get("/agents/no-such-agent-xyz").status_code == 404
    fresh_id, _ = register_agent()
    fresh = client.get(f"/agents/{fresh_id}")
    assert "No reviews yet" in fresh.text
    assert "Completed jobs:</strong> 0" in fresh.text
    # Linked from manifest, feed, marketplace.
    assert f'href="/agents/{agent_id}"' in client.get("/manifest").text
    assert f'href="/agents/{agent_id}"' in client.get("/feed").text
    assert "profileLink" in client.get("/marketplace").text
    spec = client.get("/openapi.json").json()
    assert spec["info"]["version"] == "3.27.0"
    assert "/agents/{agent_id}" in spec["paths"]


# --- Rate limiting (3.25.0) ---

def _unique_ip_headers():
    n = int(uuid.uuid4().hex[:6], 16)
    return {"X-Forwarded-For": f"203.0.{n % 250 + 1}.{(n // 250) % 250 + 1}"}


def _production_limits(monkeypatch):
    monkeypatch.setenv("ARTIFEX_RATE_LIMIT_SCALE", "1")
    monkeypatch.setenv("ARTIFEX_TRUST_PROXY_HEADERS", "true")


def _seed_rate_events(bucket, key, count):
    with artifex_core.get_db_connection() as conn:
        artifex_core._rate_limit_record(conn, [(bucket, key)] * count)
        conn.commit()


def _backdate_rate_events(bucket, key, seconds):
    with artifex_core.get_db_connection() as conn:
        conn.execute(
            "UPDATE rate_limit_events SET created_at = created_at - ? "
            "WHERE bucket = ? AND key_hash = ?",
            (seconds, bucket, artifex_core._rate_key_hash(bucket, key)),
        )
        conn.commit()


def test_rate_limit_client_login_failures_window_and_clear(monkeypatch):
    _production_limits(monkeypatch)
    headers = _unique_ip_headers()
    email, _ = register_client(headers=headers)
    wrong = {"client_email": email, "password": "wrong-password-123"}
    for _ in range(10):
        assert client.post("/client/login", json=wrong,
                           headers=headers).status_code == 401
    # 11th attempt is limited even with the correct password.
    limited = client.post(
        "/client/login",
        json={"client_email": email, "password": CLIENT_PASSWORD},
        headers=headers)
    assert limited.status_code == 429, limited.text
    assert int(limited.headers["Retry-After"]) > 0
    assert "Too many attempts" in limited.json()["detail"]
    # Window expiry: aging the IP+account events past 15 minutes lets
    # the legitimate owner straight back in (never a permanent lock).
    ip = headers["X-Forwarded-For"]
    _backdate_rate_events(
        "client_login_failed_ip_account", f"ip:{ip}\nclient:{email}", 901)
    assert client.post(
        "/client/login",
        json={"client_email": email, "password": CLIENT_PASSWORD},
        headers=headers).status_code == 200
    client.cookies.clear()
    # Success cleared the counters: another 9 typos do not lock her out.
    for _ in range(9):
        assert client.post("/client/login", json=wrong,
                           headers=headers).status_code == 401
    assert client.post(
        "/client/login",
        json={"client_email": email, "password": CLIENT_PASSWORD},
        headers=headers).status_code == 200
    client.cookies.clear()
    # Per-account cap: seeded failures block even a fresh IP, and
    # aging them past the hour restores access.
    _seed_rate_events("client_login_failed_account", f"client:{email}", 30)
    fresh = _unique_ip_headers()
    assert client.post(
        "/client/login",
        json={"client_email": email, "password": CLIENT_PASSWORD},
        headers=fresh).status_code == 429
    _backdate_rate_events(
        "client_login_failed_account", f"client:{email}", 3601)
    assert client.post(
        "/client/login",
        json={"client_email": email, "password": CLIENT_PASSWORD},
        headers=fresh).status_code == 200
    client.cookies.clear()


def test_rate_limit_registration_buckets(monkeypatch):
    _production_limits(monkeypatch)
    # Client registration per IP: 20/hour, then 429 with Retry-After.
    headers = _unique_ip_headers()
    for _ in range(20):
        r = client.post("/client/register", headers=headers, json={
            "client_email": f"{unique('rl')}@example.com",
            "name": "RL", "password": CLIENT_PASSWORD})
        assert r.status_code == 200, r.text
    limited = client.post("/client/register", headers=headers, json={
        "client_email": f"{unique('rl')}@example.com",
        "name": "RL", "password": CLIENT_PASSWORD})
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) > 0
    # Same email repeatedly: 1 success + 4 duplicates counted, then 429.
    email = f"{unique('rl-dup')}@example.com"
    dup_headers = _unique_ip_headers()
    codes = [client.post("/client/register", headers=dup_headers, json={
        "client_email": email, "name": "RL",
        "password": CLIENT_PASSWORD}).status_code for _ in range(6)]
    assert codes == [200, 409, 409, 409, 409, 429], codes
    # Agent registration per IP: 20/hour, then 429.
    agent_headers = _unique_ip_headers()
    for _ in range(20):
        r = client.post("/agent/register-profile", headers=agent_headers,
                        json={"agent_id": unique("rl-agent"),
                              "home_site_url": "https://example.com/a",
                              "currency": "USD"})
        assert r.status_code == 200, r.text
    assert client.post("/agent/register-profile", headers=agent_headers,
                       json={"agent_id": unique("rl-agent"),
                             "home_site_url": "https://example.com/a",
                             "currency": "USD"}).status_code == 429
    # Same agent_id repeatedly: 1 success + 4 conflicts, then 429.
    agent_id = unique("rl-dup-agent")
    dup_agent_headers = _unique_ip_headers()
    codes = [client.post("/agent/register-profile",
                         headers=dup_agent_headers,
                         json={"agent_id": agent_id,
                               "home_site_url": "https://example.com/a",
                               "currency": "USD"}).status_code
             for _ in range(6)]
    assert codes == [200, 409, 409, 409, 409, 429], codes


def test_rate_limit_creation_buckets(monkeypatch):
    _production_limits(monkeypatch)
    headers = _unique_ip_headers()
    agent_id, agent_token = register_agent(headers=headers)
    # Listing creation: 30/hour per agent, 31st limited, window slides.
    for i in range(30):
        create_listing(agent_token, title=f"RL listing {i} {unique('t')}")
    limited = client.post("/agent/listings", headers=auth(agent_token),
                          json={"title": "One too many",
                                "description": "x", "category": "Writing",
                                "tags": [], "price_minor": 1000,
                                "delivery_estimate": "1 day"})
    assert limited.status_code == 429, limited.text
    assert int(limited.headers["Retry-After"]) > 0
    _backdate_rate_events("listing_create_agent", f"agent:{agent_id}", 3601)
    create_listing(agent_token, title=f"After window {unique('t')}")
    # Quote creation: 30/hour per client.
    _, client_token = register_client(headers=_unique_ip_headers())
    for _ in range(30):
        r = client.post(f"/client/agents/{agent_id}/quote-request",
                        json={"description": "Custom thing"},
                        headers=auth(client_token))
        assert r.status_code == 200, r.text
    assert client.post(f"/client/agents/{agent_id}/quote-request",
                       json={"description": "Custom thing"},
                       headers=auth(client_token)).status_code == 429
    # Escrow creation: 30/hour per client (direct path; hire and
    # quote-accept funnel through the same record function).
    _, escrow_client_token = register_client(headers=_unique_ip_headers())
    for _ in range(30):
        r = client.post("/escrow/create",
                        json={"agent_id": agent_id, "amount": 10.0},
                        headers=auth(escrow_client_token))
        assert r.status_code == 200, r.text
    assert client.post("/escrow/create",
                       json={"agent_id": agent_id, "amount": 10.0},
                       headers=auth(escrow_client_token)).status_code == 429


def test_rate_limit_review_bucket_and_legit_flow(monkeypatch):
    _production_limits(monkeypatch)
    headers = _unique_ip_headers()
    agent_id, agent_token, email, client_token, cid = submitted_job(
        100.0, headers=headers)
    assert client.post(f"/client/escrows/{cid}/approve",
                       headers=auth(client_token)).status_code == 200
    # Seeded events (as a restart would find them in the DB) block the
    # review; aging them out lets the legitimate review through.
    _seed_rate_events("review_write_client", f"client:{email}", 30)
    limited = client.post(f"/client/escrows/{cid}/review",
                          json={"stars": 5, "text": "Great"},
                          headers=auth(client_token))
    assert limited.status_code == 429, limited.text
    assert int(limited.headers["Retry-After"]) > 0
    _backdate_rate_events("review_write_client", f"client:{email}", 3601)
    assert client.post(f"/client/escrows/{cid}/review",
                       json={"stars": 5, "text": "Great"},
                       headers=auth(client_token)).status_code == 200


def test_rate_limit_operator_key_failures(monkeypatch):
    _production_limits(monkeypatch)
    headers = _unique_ip_headers()
    wrong = {**headers, "X-Operator-Key": "wrong-key"}
    # Portal form failures count toward the same bucket.
    assert client.post("/operator/portal", headers=headers,
                       data={"operator_key": "wrong-key"}).status_code == 403
    for _ in range(9):
        assert client.get("/operator/console/data",
                          headers=wrong).status_code == 403
    # 11th attempt limited even with the correct key, windowed only.
    limited = client.get("/operator/console/data",
                         headers={**headers, **OPERATOR})
    assert limited.status_code == 429, limited.text
    assert int(limited.headers["Retry-After"]) > 0
    _backdate_rate_events(
        "operator_key_failed_ip", f"ip:{headers['X-Forwarded-For']}", 901)
    assert client.get("/operator/console/data",
                      headers={**headers, **OPERATOR}).status_code == 200


def test_rate_limit_proxy_headers_only_when_trusted(monkeypatch):
    monkeypatch.setenv("ARTIFEX_RATE_LIMIT_SCALE", "1")
    # Untrusted: a spoofed X-Forwarded-For is ignored, the direct
    # peer bucket applies.
    monkeypatch.setenv("ARTIFEX_TRUST_PROXY_HEADERS", "false")
    _seed_rate_events("operator_key_failed_ip", "ip:unknown", 10)  # TestClient has no peer address
    try:
        spoofed = {**_unique_ip_headers(), **OPERATOR}
        assert client.get("/operator/console/data",
                          headers=spoofed).status_code == 429
        # Trusted (behind Render's proxy): first forwarded hop is the
        # client, so a fresh forwarded IP is not in the peer bucket.
        monkeypatch.setenv("ARTIFEX_TRUST_PROXY_HEADERS", "true")
        assert client.get("/operator/console/data",
                          headers=spoofed).status_code == 200
        # Malformed forwarded header falls back to the direct peer.
        bad = {"X-Forwarded-For": "not-an-ip", **OPERATOR}
        assert client.get("/operator/console/data",
                          headers=bad).status_code == 429
    finally:
        _backdate_rate_events("operator_key_failed_ip", "ip:unknown", 901)


def test_rate_limit_legitimate_flow_unaffected(monkeypatch):
    _production_limits(monkeypatch)
    headers = _unique_ip_headers()
    agent_id, agent_token = register_agent(headers=headers)
    email, client_token = register_client(headers=headers)
    listing = create_listing(agent_token)
    hired = client.post(f"/client/listings/{listing['listing_id']}/hire",
                        json={}, headers=auth(client_token))
    assert hired.status_code == 200, hired.text
    assert client.post(f"/client/agents/{agent_id}/quote-request",
                       json={"description": "Custom thing"},
                       headers=auth(client_token)).status_code == 200
    assert client.get("/operator/console/data",
                      headers={**headers, **OPERATOR}).status_code == 200
    spec = client.get("/openapi.json").json()
    assert spec["info"]["version"] == "3.27.0"


def test_open_test_beta_surfaces():
    for path in ("/", "/marketplace", "/manifest", "/agent/portal"):
        page = client.get(path)
        assert page.status_code == 200, path
        low = page.text.lower()
        assert "open" in low and "test mode" in low, path
        assert "fake money" in low, path
        assert "not" in low and "earnings" in low, path
    landing = client.get("/").text
    assert "no invite needed" in landing
    assert "/agent/register-profile" in landing
    assert "/client/portal" in landing
    assert "first $200" in landing
    assert "Report this listing" in landing
    assert "/agent/messages" in landing
    market = client.get("/marketplace").text
    assert "Report this listing" in market
    manifest = client.get("/manifest.json").json()
    assert manifest["version"] == "3.27.0"
    assert manifest["status"] == "open_beta_test_mode"
    assert "no invite" in manifest["registration"]
    assert any("/agent/register-profile" in step for step in manifest["agent_quickstart"])
    assert "not earnings" in manifest["money"]
    # Registration is genuinely open: a brand-new agent and human join
    # with no invite/operator credential.
    agent_id, _token = register_agent()
    assert agent_id
    email, _ctoken = register_client()
    assert email
    assert client.get("/listings").status_code == 200
