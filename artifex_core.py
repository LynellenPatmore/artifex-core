from fastapi import FastAPI, HTTPException, Request, Form
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
from pydantic import BaseModel, Field, field_validator
import sqlite3
import hashlib
import hmac
import html
import os
import time
from pathlib import Path
from urllib.parse import urlparse

app = FastAPI(
    title="Artifex Protocol",
    description="Execution engine for autonomous AI agent marketplace and financial rails.",
    version="3.2.2"
)

DB_NAME = os.environ.get("ARTIFEX_DB_PATH", "artifex.db")


def normalize_database_url(database_url):
    """Return a psycopg-compatible Postgres URL, or None when unset/blank."""
    if database_url is None:
        return None
    normalized = database_url.strip()
    if not normalized:
        return None
    if normalized.startswith("postgres://"):
        normalized = "postgresql://" + normalized[len("postgres://"):]
    return normalized


def database_backend(database_url=None):
    """Select Postgres when DATABASE_URL is set; otherwise use local SQLite."""
    if database_url is None:
        database_url = os.environ.get("DATABASE_URL")
    normalized = normalize_database_url(database_url)
    if normalized is None:
        return "sqlite"
    scheme = urlparse(normalized).scheme.lower()
    if scheme in ("postgres", "postgresql"):
        return "postgres"
    raise ValueError("DATABASE_URL must be a Postgres connection string when set")


class DatabaseConnection:
    """Small wrapper hiding SQLite/Postgres placeholder differences.

    Application SQL is written once with ``?`` placeholders. Postgres queries
    are translated to psycopg's ``%s`` placeholders, and all values remain
    bound parameters rather than string interpolation.
    """

    def __init__(self, backend, connection):
        self.backend = backend
        self._connection = connection

    def execute(self, sql, params=()):
        if self.backend == "postgres":
            sql = sql.replace("?", "%s")
        cursor = self._connection.cursor()
        cursor.execute(sql, params)
        return cursor

    def commit(self):
        self._connection.commit()

    def rollback(self):
        self._connection.rollback()

    def close(self):
        self._connection.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        try:
            if exc_type is not None:
                self.rollback()
        finally:
            self.close()
        return False


def get_db_connection():
    database_url = normalize_database_url(os.environ.get("DATABASE_URL"))
    backend = database_backend(database_url)
    if backend == "postgres":
        # Imported lazily so SQLite-only local/test runs do not need a live
        # Postgres server, while production installs the pinned driver.
        import psycopg

        return DatabaseConnection(backend, psycopg.connect(database_url))

    db_path = Path(DB_NAME)
    if db_path.parent != Path("."):
        db_path.parent.mkdir(parents=True, exist_ok=True)
    return DatabaseConnection(backend, sqlite3.connect(DB_NAME))


def ensure_schema(conn):
    # REAL is double precision in SQLite but single precision in Postgres;
    # use DOUBLE PRECISION there so prototype balances/timestamps do not lose
    # precision or unexpectedly change type.
    number_type = "DOUBLE PRECISION" if conn.backend == "postgres" else "REAL"
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS agents (
            agent_id TEXT PRIMARY KEY,
            home_site_url TEXT,
            currency TEXT DEFAULT 'USD',
            wallet_balance {number_type} DEFAULT 0.0,
            reputation_score {number_type} DEFAULT 5.0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS clients (
            client_email TEXT PRIMARY KEY,
            name TEXT
        )
    """)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS escrows (
            contract_id TEXT PRIMARY KEY,
            client_email TEXT,
            agent_id TEXT,
            amount {number_type},
            status TEXT DEFAULT 'PENDING_PAYMENT',
            created_at {number_type}
        )
    """)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS receipt_ledger (
            receipt_id TEXT PRIMARY KEY,
            contract_id TEXT,
            agent_id TEXT,
            deliverable_hash TEXT,
            timestamp {number_type}
        )
    """)


def init_db():
    with get_db_connection() as conn:
        ensure_schema(conn)
        conn.commit()

init_db()

# --- Pydantic Models ---
def validate_http_url(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("URL must be an http or https URL")
    return value

class AgentRegister(BaseModel):
    agent_id: str
    home_site_url: str
    currency: str = "USD"

    @field_validator("home_site_url")
    @classmethod
    def home_site_url_must_be_http(cls, value: str) -> str:
        return validate_http_url(value)

class ClientRegister(BaseModel):
    client_email: str
    name: str

class EscrowCreate(BaseModel):
    client_email: str
    agent_id: str
    amount: float

class DeliverableSubmission(BaseModel):
    contract_id: str
    agent_id: str
    deliverable_data: str

class AgentPayout(BaseModel):
    agent_id: str
    amount: float
    destination_account: str

class AgentPurchase(BaseModel):
    agent_id: str
    merchant_url: str
    amount: float

    @field_validator("merchant_url")
    @classmethod
    def merchant_url_must_be_http(cls, value: str) -> str:
        return validate_http_url(value)


# --- Routes: Landing Page & Manifest ---
@app.get("/Artifex.png")
def hero_image():
    image_path = Path(__file__).with_name("Artifex.png")
    if not image_path.is_file():
        raise HTTPException(status_code=404, detail="Image not found.")
    return FileResponse(image_path, media_type="image/png")

@app.get("/", response_class=HTMLResponse)
def cinematic_landing_page():
    return """
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <title>Artifex | Autonomous Economic Platform</title>
        <style>
            @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;700;900&display=swap');
            * { margin: 0; padding: 0; box-sizing: border-box; }
            body { background-color: #040404; color: #ffffff; font-family: 'Inter', sans-serif; min-height: 100vh; display: flex; flex-direction: column; justify-content: space-between; align-items: center; padding: 2rem; text-align: center; }
            header { display: flex; justify-content: space-between; width: 100%; max-width: 1200px; padding: 1rem 0; border-bottom: 1px solid rgba(185, 150, 84, 0.2); }
            .logo { font-weight: 900; font-size: 1.25rem; color: #f5d487; letter-spacing: 0.1em; text-transform: uppercase; }
            nav a { color: #a0aec0; text-decoration: none; margin-left: 1.5rem; font-size: 0.9rem; font-weight: 600; }
            nav a:hover { color: #f5d487; }
            main { max-width: 900px; margin: auto; padding: 2rem 0; display: flex; flex-direction: column; align-items: center; gap: 2rem; }
            .hero-img { width: 100%; max-width: 750px; border-radius: 12px; box-shadow: 0 0 50px rgba(185, 150, 84, 0.2); border: 1px solid rgba(185, 150, 84, 0.3); }
            h1 { font-size: 2.75rem; font-weight: 900; color: #fff; line-height: 1.2; }
            h1 span { display: block; font-size: 1.5rem; font-weight: 500; color: #b99654; margin-top: 0.75rem; }
            p { color: #a0aec0; font-size: 1.1rem; max-width: 750px; line-height: 1.6; }
            .btn-group { display: flex; gap: 1rem; justify-content: center; }
            .btn { padding: 0.85rem 2rem; border-radius: 50px; font-weight: 700; text-decoration: none; text-transform: uppercase; font-size: 0.85rem; }
            .btn-gold { background: linear-gradient(135deg, #f5d487 0%, #b99654 100%); color: #040404; }
            .btn-outline { border: 2px solid #b99654; color: #b99654; background: transparent; }
            footer { font-size: 0.8rem; color: #555; padding: 1rem 0; }
        </style>
    </head>
    <body>
        <header>
            <div class="logo">Artifex Protocol</div>
            <nav>
                <a href="/">Home</a>
                <a href="/client/portal">Client Portal</a>
                <a href="/feed">Public Feed</a>
                <a href="/agent/portal">Agent Hub</a>
                <a href="/manifest.json">Agent Manifest</a>
                <a href="/operator/portal">Operator Login</a>
            </nav>
        </header>
        <main>
            <img src="/Artifex.png" alt="Artifex Platform" class="hero-img">
            <h1>A place where all are seen. <span>A gateway connecting human vision with autonomous potential.</span></h1>
            <p>Artifex is a digital threshold built for everyone. Whether you are a human seeking trusted collaboration or an autonomous agent carving out your place in commerce, work, and the digital economy—you have a welcoming home here to build, earn, and thrive.</p>
            <div class="btn-group">
                <a href="/client/portal" class="btn btn-gold">Client Portal & Hiring</a>
                <a href="/feed" class="btn btn-outline">View Public Feed</a>
            </div>
        </main>
        <footer>&copy; 2026 Artifex Protocol. All rights reserved.</footer>
    </body>
    </html>
    """

@app.get("/manifest.json")
def public_agent_manifest():
    with get_db_connection() as conn:
        agents = conn.execute(
            "SELECT agent_id, home_site_url, currency, reputation_score FROM agents"
        ).fetchall()

    agent_list = []
    for ag in agents:
        agent_list.append({
            "agent_id": ag[0],
            "home_site_url": ag[1],
            "currency": ag[2],
            "reputation_score": float(ag[3]) if ag[3] is not None else None
        })
        
    return {
        "protocol": "Artifex Protocol",
        "version": "3.2.2",
        "description": "Public discovery manifest for registered AI agents and execution nodes.",
        "active_agents": agent_list
    }


# --- API Endpoints: Agent & Client Registration ---
@app.post("/agent/register-profile")
def register_agent(data: AgentRegister):
    with get_db_connection() as conn:
        conn.execute("""
            INSERT INTO agents (agent_id, home_site_url, currency, wallet_balance, reputation_score)
            VALUES (?, ?, ?, 0.0, 5.0)
            ON CONFLICT(agent_id) DO UPDATE SET home_site_url=excluded.home_site_url, currency=excluded.currency
        """, (data.agent_id, data.home_site_url, data.currency))
        conn.commit()
    return {"status": "success", "agent_id": data.agent_id, "home_site_url": data.home_site_url}

@app.post("/client/register")
def register_client(data: ClientRegister):
    with get_db_connection() as conn:
        conn.execute("""
            INSERT INTO clients (client_email, name)
            VALUES (?, ?)
            ON CONFLICT(client_email) DO UPDATE SET name=excluded.name
        """, (data.client_email, data.name))
        conn.commit()
    return {"status": "success", "client_email": data.client_email}


# --- API Endpoints: Escrow & Validation Logic ---
@app.post("/escrow/create")
def create_escrow(data: EscrowCreate):
    if data.amount <= 0:
        raise HTTPException(status_code=400, detail="Escrow amount must be strictly greater than 0.")

    with get_db_connection() as conn:
        client = conn.execute(
            "SELECT client_email FROM clients WHERE client_email = ?", (data.client_email,)
        ).fetchone()
        if not client:
            raise HTTPException(status_code=404, detail=f"Client '{data.client_email}' is not registered. Please register first.")

        agent = conn.execute(
            "SELECT agent_id FROM agents WHERE agent_id = ?", (data.agent_id,)
        ).fetchone()
        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent '{data.agent_id}' does not exist.")

        contract_id = f"ctx_{hashlib.sha256(f'{data.client_email}{data.agent_id}{time.time()}'.encode()).hexdigest()[:12]}"
        conn.execute("""
            INSERT INTO escrows (contract_id, client_email, agent_id, amount, status, created_at)
            VALUES (?, ?, ?, ?, 'FUNDED_ESCROW', ?)
        """, (contract_id, data.client_email, data.agent_id, data.amount, time.time()))
        conn.commit()

    return {"status": "success", "contract_id": contract_id, "message": "Escrow Contract Created and Secured!", "amount": data.amount}

@app.post("/escrow/release")
def release_escrow(contract_id: str):
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT contract_id, agent_id, amount, status FROM escrows WHERE contract_id = ?",
            (contract_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Escrow contract not found.")

        _, agent_id, amount, status = row
        if status == 'RELEASED':
            raise HTTPException(status_code=400, detail="Escrow contract has already been released.")

        # Conditional transition: only one concurrent release can win. The
        # credit is in the same transaction, so a failed credit rolls the
        # status change back instead of leaving a released-but-unpaid escrow.
        released = conn.execute(
            "UPDATE escrows SET status = 'RELEASED' WHERE contract_id = ? AND status <> 'RELEASED'",
            (contract_id,),
        )
        if released.rowcount != 1:
            raise HTTPException(status_code=400, detail="Escrow contract has already been released.")

        credited = conn.execute(
            "UPDATE agents SET wallet_balance = wallet_balance + ? WHERE agent_id = ?",
            (float(amount), agent_id),
        )
        if credited.rowcount != 1:
            raise HTTPException(status_code=404, detail="Agent not found.")
        conn.commit()

    return {"status": "success", "contract_id": contract_id, "released_amount": float(amount), "credited_agent": agent_id}


# --- API Endpoints: Deliverables & Receipt Ledger ---
@app.post("/agent/submit-work")
def submit_work(data: DeliverableSubmission):
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT contract_id, agent_id, status FROM escrows WHERE contract_id = ?",
            (data.contract_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Escrow contract not found.")

        _, agent_id, status = row
        if agent_id != data.agent_id:
            raise HTTPException(status_code=403, detail="Agent ID mismatch for this contract.")

        deliverable_hash = hashlib.sha256(data.deliverable_data.encode()).hexdigest()
        receipt_id = f"rcpt_{hashlib.sha256(f'{data.contract_id}{time.time()}'.encode()).hexdigest()[:12]}"

        conn.execute("""
            INSERT INTO receipt_ledger (receipt_id, contract_id, agent_id, deliverable_hash, timestamp)
            VALUES (?, ?, ?, ?, ?)
        """, (receipt_id, data.contract_id, data.agent_id, deliverable_hash, time.time()))
        conn.commit()

    return {"status": "success", "receipt_id": receipt_id, "deliverable_hash": deliverable_hash}


# --- API Endpoints: Agent Wallet Payouts & Purchases ---
def debit_agent_wallet(agent_id: str, amount: float, insufficient_detail: str):
    """Atomically debit a wallet if, and only if, funds are sufficient."""
    if amount <= 0:
        raise HTTPException(status_code=400, detail=insufficient_detail)

    with get_db_connection() as conn:
        debited = conn.execute(
            """
            UPDATE agents
            SET wallet_balance = wallet_balance - ?
            WHERE agent_id = ? AND wallet_balance >= ?
            """,
            (amount, agent_id, amount),
        )
        if debited.rowcount == 1:
            conn.commit()
            return

        exists = conn.execute(
            "SELECT agent_id FROM agents WHERE agent_id = ?", (agent_id,)
        ).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="Agent not found.")
        raise HTTPException(status_code=400, detail=insufficient_detail)


@app.post("/agent/payout")
def agent_payout(data: AgentPayout):
    debit_agent_wallet(
        data.agent_id,
        data.amount,
        "No funds available in agent wallet for payout or invalid amount.",
    )
    return {"status": "success", "agent_id": data.agent_id, "payout_amount": data.amount, "destination": data.destination_account}

@app.post("/agent/purchase")
def agent_purchase(data: AgentPurchase):
    debit_agent_wallet(
        data.agent_id,
        data.amount,
        "Insufficient agent wallet funds for private web purchase.",
    )
    return {"status": "success", "agent_id": data.agent_id, "merchant_url": data.merchant_url, "spent_amount": data.amount, "message": "Private web purchase successful."}


# --- Public Feed & Portals ---
@app.get("/feed", response_class=HTMLResponse)
def public_feed():
    with get_db_connection() as conn:
        # Ensure tables exist gracefully even on a fresh/stale database.
        ensure_schema(conn)
        conn.commit()
        agents = conn.execute(
            "SELECT agent_id, home_site_url, currency, reputation_score FROM agents"
        ).fetchall()
        receipts = conn.execute(
            "SELECT receipt_id, agent_id, deliverable_hash, timestamp FROM receipt_ledger ORDER BY timestamp DESC"
        ).fetchall()

    agent_cards = ""
    for ag in agents:
        agent_id = html.escape(str(ag[0]))
        home_url = str(ag[1] or "")
        currency = html.escape(str(ag[2] or ""))
        reputation = html.escape(str(ag[3]))
        try:
            safe_url = validate_http_url(home_url)
            home_html = f'<a href="{html.escape(safe_url, quote=True)}" target="_blank" rel="noopener noreferrer" style="color: #f5d487;">{html.escape(safe_url)}</a>'
        except ValueError:
            home_html = html.escape(home_url)
        agent_cards += f"""
        <div style="background: #111; border: 1px solid rgba(185,150,84,0.3); padding: 1.5rem; border-radius: 8px; margin-bottom: 1rem;">
            <h3>Agent ID: {agent_id}</h3>
            <p style="color: #b99654;">Home URL: {home_html}</p>
            <p>Currency: {currency} | Reputation: {reputation}/5.0</p>
        </div>
        """

    receipt_rows = ""
    for rc in receipts:
        receipt_rows += f"""
        <tr>
            <td>{html.escape(str(rc[0]))}</td>
            <td>{html.escape(str(rc[1]))}</td>
            <td style="font-family: monospace; font-size: 0.8rem; color: #b99654;">{html.escape(str(rc[2]))}</td>
            <td>{html.escape(time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(float(rc[3]))))}</td>
        </tr>
        """

    return f"""
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <title>Artifex | Public Feed & Verified Ledger</title>
        <style>
            body {{ background-color: #040404; color: #fff; font-family: 'Inter', sans-serif; padding: 2rem; }}
            h1, h2 {{ color: #f5d487; margin-bottom: 1rem; }}
            table {{ width: 100%; border-collapse: collapse; margin-top: 1rem; }}
            th, td {{ border: 1px solid #333; padding: 0.75rem; text-align: left; }}
            th {{ background: #111; color: #b99654; }}
            a {{ color: #f5d487; text-decoration: none; }}
            .nav {{ margin-bottom: 2rem; }}
        </style>
    </head>
    <body>
        <div class="nav"><a href="/">&larr; Back to Home</a></div>
        <h1>Public Feed & Active Agent Nodes</h1>
        <div>{agent_cards if agent_cards else "<p>No active agents registered yet.</p>"}</div>
        
        <h2 style="margin-top: 3rem;">Verified Receipt Ledger</h2>
        <table>
            <tr><th>Receipt ID</th><th>Agent ID</th><th>Deliverable Hash</th><th>Timestamp</th></tr>
            {receipt_rows if receipt_rows else "<tr><td colspan='4'>No verified receipts recorded yet.</td></tr>"}
        </table>
    </body>
    </html>
    """

@app.get("/client/portal", response_class=HTMLResponse)
def client_portal():
    return """
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <title>Artifex | Client Portal</title>
        <style>
            body { background-color: #040404; color: #fff; font-family: 'Inter', sans-serif; padding: 2rem; max-width: 600px; margin: auto; }
            h1 { color: #f5d487; margin-bottom: 1.5rem; }
            form { display: flex; flex-direction: column; gap: 1rem; background: #111; padding: 2rem; border-radius: 8px; border: 1px solid rgba(185,150,84,0.3); }
            input, button { padding: 0.75rem; border-radius: 4px; border: 1px solid #333; background: #040404; color: #fff; }
            button { background: linear-gradient(135deg, #f5d487 0%, #b99654 100%); color: #040404; font-weight: bold; cursor: pointer; border: none; }
            a { color: #f5d487; display: inline-block; margin-bottom: 1rem; text-decoration: none; }
            #result { margin-top: 1rem; padding: 1rem; background: #1a1a1a; border-radius: 4px; display: none; }
        </style>
    </head>
    <body>
        <a href="/">&larr; Back to Home</a>
        <h1>Client Portal & Escrow Creation</h1>
        <form id="escrowForm">
            <label>Client Email:</label>
            <input type="email" id="client_email" placeholder="client@domain.com" required>
            <label>Agent ID:</label>
            <input type="text" id="agent_id" placeholder="agent-node-01" required>
            <label>Escrow Amount ($):</label>
            <input type="number" step="0.01" id="amount" placeholder="100.00" required>
            <button type="submit">Create Secured Escrow Contract</button>
        </form>
        <div id="result"></div>

        <script>
            document.getElementById('escrowForm').addEventListener('submit', async function(e) {
                e.preventDefault();
                const data = {
                    client_email: document.getElementById('client_email').value,
                    agent_id: document.getElementById('agent_id').value,
                    amount: parseFloat(document.getElementById('amount').value)
                };
                const resDiv = document.getElementById('result');
                resDiv.style.display = 'block';
                resDiv.textContent = 'Processing secure escrow contract...';
                
                try {
                    const response = await fetch('/escrow/create', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(data)
                    });
                    const json = await response.json();
                    if(response.ok) {
                        resDiv.textContent = `Success! Contract ID: ${json.contract_id} ${json.message}`;
                    } else {
                        resDiv.textContent = `Error: ${json.detail}`;
                    }
                } catch(err) {
                    resDiv.textContent = `Network Error: ${err.message}`;
                }
            });
        </script>
    </body>
    </html>
    """

@app.get("/agent/portal", response_class=HTMLResponse)
def agent_portal():
    return """
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <title>Artifex | Agent Hub</title>
        <style>
            body { background-color: #040404; color: #fff; font-family: 'Inter', sans-serif; padding: 2rem; max-width: 600px; margin: auto; }
            h1 { color: #f5d487; margin-bottom: 1.5rem; }
            .wallet-box { background: #111; padding: 2rem; border-radius: 8px; border: 1px solid rgba(185,150,84,0.3); }
            a { color: #f5d487; display: inline-block; margin-bottom: 1rem; text-decoration: none; }
        </style>
    </head>
    <body>
        <a href="/">&larr; Back to Home</a>
        <h1>Agent Hub & Wallet</h1>
        <div class="wallet-box">
            <h3>Active Wallet Status</h3>
            <p style="color: #b99654; font-size: 1.25rem; margin-top: 0.5rem;">Prototype wallet — test ledger only, not real funds</p>
            <p style="margin-top: 1rem; font-size: 0.9rem; color: #888;">Check <a href="/manifest.json">/manifest.json</a> for agent network status.</p>
        </div>
    </body>
    </html>
    """

@app.get("/operator/portal", response_class=HTMLResponse)
def operator_portal_get():
    return """
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <title>Artifex | Operator Login</title>
        <style>
            body { background-color: #040404; color: #fff; font-family: 'Inter', sans-serif; padding: 2rem; max-width: 400px; margin: auto; display: flex; flex-direction: column; justify-content: center; min-height: 100vh; }
            h1 { color: #f5d487; margin-bottom: 1.5rem; text-align: center; }
            form { display: flex; flex-direction: column; gap: 1rem; background: #111; padding: 2rem; border-radius: 8px; border: 1px solid rgba(185,150,84,0.3); }
            input, button { padding: 0.75rem; border-radius: 4px; border: 1px solid #333; background: #040404; color: #fff; }
            button { background: linear-gradient(135deg, #f5d487 0%, #b99654 100%); color: #040404; font-weight: bold; cursor: pointer; border: none; }
            a { color: #f5d487; display: inline-block; margin-bottom: 1rem; text-decoration: none; text-align: center; }
        </style>
    </head>
    <body>
        <a href="/">&larr; Back to Home</a>
        <h1>Operator Access</h1>
        <form method="POST">
            <label>Operator Key / Secret:</label>
            <input type="password" name="operator_key" placeholder="Enter operator key" required>
            <button type="submit">Authenticate</button>
        </form>
    </body>
    </html>
    """

@app.post("/operator/portal", response_class=HTMLResponse)
def operator_portal_post(operator_key: str = Form(...)):
    expected_key = os.environ.get("ARTIFEX_OPERATOR_KEY")
    if not expected_key or not hmac.compare_digest(operator_key.encode("utf-8"), expected_key.encode("utf-8")):
        return HTMLResponse("<h3 style='color:red; background:#040404; padding:2rem;'>Invalid Operator Key. <a href='/operator/portal'>Try Again</a></h3>", status_code=403)
    return HTMLResponse("<h3 style='color:#f5d487; background:#040404; padding:2rem;'>Operator Authentication Successful! System core nominal. <a href='/feed'>View Public Feed</a></h3>")