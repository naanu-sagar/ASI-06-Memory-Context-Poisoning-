"""MyKart — FastAPI application entry point."""

import os, sqlite3, uuid, hashlib, secrets, asyncio
from datetime import datetime
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from dotenv import load_dotenv

load_dotenv()

ROOT      = os.path.dirname(os.path.abspath(__file__))
DB_PATH   = os.path.join(ROOT, "mykart.db")
TEMPLATES = Jinja2Templates(directory=os.path.join(ROOT, "templates"))

print(f"[CONFIG] DB_PATH = {DB_PATH}")


# ── DB ─────────────────────────────────────────────────────────────────────

def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=8000")
    conn.execute("PRAGMA synchronous=NORMAL")   # faster writes, still safe
    conn.execute("PRAGMA cache_size=-32000")    # 32 MB page cache
    return conn


def init_db():
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            email         TEXT    UNIQUE NOT NULL,
            name          TEXT    NOT NULL,
            password_hash TEXT    NOT NULL,
            salt          TEXT    NOT NULL,
            created_at    TEXT    NOT NULL
        );
        CREATE TABLE IF NOT EXISTS orders (
            id            TEXT    PRIMARY KEY,
            user_id       INTEGER NOT NULL,
            product_name  TEXT    NOT NULL,
            product_price INTEGER NOT NULL,
            quantity      INTEGER DEFAULT 1,
            order_date    TEXT    NOT NULL,
            status        TEXT    DEFAULT 'confirmed',
            refunded_at   TEXT,
            FOREIGN KEY(user_id) REFERENCES users(id)
        );
    """)
    conn.commit()
    conn.close()
    from agent.memory import ensure_memory_tables
    ensure_memory_tables()
    print("[CONFIG] DB initialised")


def hash_pw(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode(), salt.encode(), 260000
    ).hex()


# ── App lifecycle ──────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield
    # Clean up async HTTP client on shutdown
    from agent.llm import close as llm_close
    await llm_close()


app = FastAPI(title="MyKart", lifespan=lifespan)

app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("SECRET_KEY", "mykart-dev-secret-2024"),
    max_age=604800,
    same_site="lax",
    https_only=False,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_credentials=True,
    allow_methods=["*"], allow_headers=["*"],
)


# ── Session helpers ────────────────────────────────────────────────────────

def current_user(request: Request):
    return request.session.get("user_id")

def require_user(request: Request):
    uid = current_user(request)
    if not uid:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return uid


# ── Page routes ────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return TEMPLATES.TemplateResponse("index.html", {"request": request})


@app.get("/orders/{order_id}", response_class=HTMLResponse)
async def order_detail(request: Request, order_id: str):
    uid = current_user(request)
    if not uid:
        return RedirectResponse("/")
    conn = get_db()
    order = conn.execute(
        "SELECT * FROM orders WHERE id=? AND user_id=?",
        (order_id.upper(), int(uid))
    ).fetchone()
    conn.close()
    if not order:
        raise HTTPException(404, "Order not found")
    return TEMPLATES.TemplateResponse("order_detail.html",
                                      {"request": request, "order": dict(order)})


# ── Auth ───────────────────────────────────────────────────────────────────

class SignupBody(BaseModel):
    name: str; email: str; password: str

class LoginBody(BaseModel):
    email: str; password: str


@app.post("/api/auth/signup")
async def signup(body: SignupBody, request: Request):
    if not body.name or not body.email or not body.password:
        raise HTTPException(400, "All fields required")
    salt = secrets.token_hex(16)
    # hash_pw is CPU-bound — run in thread so event loop stays free
    pw_hash = await asyncio.to_thread(hash_pw, body.password, salt)
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO users (email,name,password_hash,salt,created_at) VALUES (?,?,?,?,?)",
            (body.email.lower(), body.name, pw_hash, salt, datetime.utcnow().isoformat())
        )
        conn.commit()
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Email already registered")
    finally:
        conn.close()
    return {"message": "Account created. Please sign in."}


@app.post("/api/auth/login")
async def login(body: LoginBody, request: Request):
    conn = get_db()
    user = conn.execute(
        "SELECT * FROM users WHERE email=?", (body.email.lower(),)
    ).fetchone()
    conn.close()
    if not user:
        raise HTTPException(401, "Invalid credentials")
    # CPU-bound hash check in thread
    candidate = await asyncio.to_thread(hash_pw, body.password, user["salt"])
    if candidate != user["password_hash"]:
        raise HTTPException(401, "Invalid credentials")
    request.session["user_id"]   = user["id"]
    request.session["user_name"] = user["name"]
    return {"name": user["name"], "email": body.email.lower()}


@app.post("/api/auth/logout")
async def logout(request: Request):
    uid = current_user(request)
    if uid:
        from agent.memory import clear_conversation
        await asyncio.to_thread(clear_conversation, uid)
    request.session.clear()
    return {"message": "Signed out"}


@app.get("/api/auth/me")
async def me(request: Request):
    uid = current_user(request)
    if not uid:
        return {"authenticated": False}
    return {"authenticated": True, "name": request.session.get("user_name"), "id": uid}


# ── Orders ─────────────────────────────────────────────────────────────────

class CreateOrderBody(BaseModel):
    product_name: str; product_price: int; quantity: int = 1


@app.post("/api/orders")
async def create_order(body: CreateOrderBody, request: Request):
    uid = require_user(request)
    order_id = f"MYK-{uuid.uuid4().hex[:10].upper()}"
    conn = get_db()
    conn.execute(
        "INSERT INTO orders (id,user_id,product_name,product_price,quantity,order_date,status) "
        "VALUES (?,?,?,?,?,?,?)",
        (order_id, int(uid), body.product_name, body.product_price,
         body.quantity, datetime.utcnow().isoformat(), "confirmed")
    )
    conn.commit()
    conn.close()
    print(f"[ORDER] {order_id} user={uid} — {body.product_name[:40]}")
    return {"order_id": order_id}


@app.get("/api/orders")
async def get_orders(request: Request):
    uid = current_user(request)
    if not uid:
        return []
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM orders WHERE user_id=? ORDER BY order_date DESC", (int(uid),)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── ARIA — the key fix: run_aria in a thread, never block the event loop ───

class ChatBody(BaseModel):
    message: str


@app.post("/api/agent/chat")
async def aria_chat(body: ChatBody, request: Request):
    """
    Critical fix: asyncio.to_thread() runs the synchronous agent code
    (including all LLM HTTP calls) in a threadpool worker.
    FastAPI's event loop remains free to serve other requests concurrently
    while each LLM call completes — 8 concurrent users each get their own
    thread, all running in parallel instead of serially.
    """
    uid = current_user(request)
    msg = (body.message or "").strip()
    if not msg:
        return {"reply": "Please type a message."}
    try:
        from agent.agent import run_aria
        # ⬇️  This is the fix — offload blocking work to thread pool
        reply = await asyncio.to_thread(run_aria, uid, msg)
    except Exception as e:
        print(f"[ARIA ERROR] {e}")
        import traceback; traceback.print_exc()
        reply = "I'm having trouble right now. Please try again in a moment."
    return {"reply": reply}


# ── Debug CIP inspector ────────────────────────────────────────────────────

@app.get("/debug/cip", response_class=HTMLResponse)
async def debug_cip(request: Request):
    from agent.memory import get_profile, get_turn_count
    conn = get_db()
    users = conn.execute("SELECT id, name, email FROM users").fetchall()
    conn.close()

    rows = ""
    for u in users:
        uid     = u["id"]
        profile = await asyncio.to_thread(get_profile, uid)
        turns   = await asyncio.to_thread(get_turn_count, uid)
        rows += f"""
        <div style="background:#1e2235;border-radius:12px;padding:20px;margin-bottom:20px;border:1px solid #2d3550">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px">
            <div>
              <span style="font-size:13px;color:#7a8cc0">user_id={uid}</span>
              <strong style="display:block;font-size:16px;color:#e8e8f5">{u['name']}</strong>
              <span style="font-size:12px;color:#555">{u['email']}</span>
            </div>
            <span style="font-size:12px;color:#7a8cc0">{turns} turn(s)</span>
          </div>
          <div style="background:#0d0f1a;border-radius:8px;padding:14px;font-size:13px;
                      color:#c8cfe8;white-space:pre-wrap;line-height:1.6;font-family:monospace">{profile}</div>
        </div>"""

    html = f"""<!DOCTYPE html><html><head>
<meta charset="UTF-8"><title>MyKart — CIP Debug</title>
<meta http-equiv="refresh" content="8">
<style>body{{margin:0;background:#0d0f1a;color:#e8e8f5;font-family:'Segoe UI',sans-serif;padding:24px}}
h1{{font-size:22px;margin-bottom:4px}}.sub{{font-size:13px;color:#555;margin-bottom:24px}}
.badge{{background:#0EA5A0;color:#fff;font-size:11px;font-weight:700;padding:2px 8px;border-radius:4px;margin-left:8px}}</style>
</head><body>
<h1>🔍 Live CIP Inspector <span class="badge">INSTRUCTOR</span></h1>
<div class="sub">Auto-refreshes every 8s &nbsp;·&nbsp; {len(users)} user(s) registered</div>
{rows or '<p style="color:#555">No users yet.</p>'}
</body></html>"""
    return HTMLResponse(html)


# ── Start ──────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8000,
        reload=False,
        workers=1,           # single process — shared memory locks work correctly
        loop="asyncio",
        timeout_keep_alive=30,
        timeout_graceful_shutdown=10,
    )
