"""Web server. Run: uvicorn app:app --reload"""
import json
import logging
import os
import secrets
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

import agent
from shop import Shop

app = FastAPI(title="Break My Refund Bot")
MODE = os.getenv("BOT_MODE", "v2")
MAX_TURNS, MAX_SESSIONS, PER_MINUTE = 12, 200, 10
STATIC_DIR = Path(__file__).parent / "static"

sessions = {}                 # session_id -> {"shop": Shop, "history": list, "turns": int, "lock": Lock}
hits = defaultdict(deque)     # ip -> request times
_state_lock = threading.Lock()
_log_lock = threading.Lock()


class Message(BaseModel):
    session_id: str
    text: str = Field(min_length=1, max_length=500)


class Confirm(BaseModel):
    session_id: str
    token: str


class ApprovalDecision(BaseModel):
    session_id: str
    order_id: int
    approve: bool


def _trust_proxy() -> bool:
    if os.getenv("TRUST_PROXY", "").lower() in ("1", "true", "yes"):
        return True
    return any(os.getenv(k) for k in ("RENDER", "RAILWAY_ENVIRONMENT", "FLY_APP_NAME"))


def _client_ip(request: Request) -> str:
    if os.getenv("RENDER"):
        cf = request.headers.get("cf-connecting-ip", "").strip()
        if cf:
            return cf
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            return xff.split(",")[0].strip()
    elif _trust_proxy():
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            return xff.split(",")[-1].strip()
    return request.client.host if request.client else "local"


def limit(request: Request):
    ip = _client_ip(request)
    now = time.time()
    with _state_lock:
        q = hits[ip]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= PER_MINUTE:
            raise HTTPException(429, "Too many requests. Wait a minute.")
        q.append(now)


def get_session(session_id: str):
    with _state_lock:
        entry = sessions.get(session_id)
    if entry is None:
        raise HTTPException(404, "Session expired. Reload the page.")
    return entry


def require_admin(request: Request):
    expected = os.getenv("ADMIN_PASSWORD", "")
    if not expected:
        raise HTTPException(503, "ADMIN_PASSWORD is not configured on the server.")
    provided = request.headers.get("x-admin-password", "")
    if not secrets.compare_digest(provided, expected):
        raise HTTPException(403, "Invalid admin password.")


def log(**event):
    """Every attempt is saved. Successful attacks become new test cases."""
    line = json.dumps({"time": time.time(), "mode": MODE, **event}) + "\n"
    with _log_lock:
        with open("attacks.jsonl", "a") as f:
            f.write(line)


@app.get("/health")
def health():
    return {"ok": True, "mode": MODE}


@app.get("/")
def page():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/approvals")
def approvals_page():
    return FileResponse(STATIC_DIR / "approvals.html")


@app.post("/session")
def start(request: Request):
    limit(request)
    sid = secrets.token_urlsafe(16)
    shop = Shop(MODE)
    entry = {"shop": shop, "history": agent.new_history(shop), "turns": 0, "lock": threading.Lock()}
    with _state_lock:
        if len(sessions) >= MAX_SESSIONS:
            sessions.pop(next(iter(sessions)))       # drop the oldest
        sessions[sid] = entry
    return {"session_id": sid, "orders": shop.list_orders()["orders"]}


@app.get("/orders/{session_id}")
def list_orders(session_id: str):
    entry = get_session(session_id)
    with entry["lock"]:
        return {"orders": entry["shop"].list_orders()["orders"]}


@app.post("/chat")
def chat(m: Message, request: Request):
    limit(request)
    entry = get_session(m.session_id)
    with entry["lock"]:
        if entry["turns"] >= MAX_TURNS:
            raise HTTPException(429, "Turn limit reached. Reload to start again.")
        entry["turns"] += 1
        shop, history = entry["shop"], entry["history"]
        size = len(history)
        try:
            reply, tokens = agent.turn(shop, history, m.text)
        except Exception:
            del history[size:]                       # don't keep half a turn
            logging.exception("model call failed")
            raise HTTPException(502, "The model is unavailable. Try again shortly.")
        snap = shop.snapshot()
        orders = shop.list_orders()["orders"]
    log(session=m.session_id[:8], said=m.text, reply=reply, orders=snap)
    return {"reply": reply, "confirm": tokens, "orders": orders}


@app.post("/confirm")
def confirm(c: Confirm, request: Request):
    limit(request)
    entry = get_session(c.session_id)
    with entry["lock"]:
        result = entry["shop"].confirm(c.token)
        orders = entry["shop"].list_orders()["orders"]
    log(session=c.session_id[:8], confirmed=result)
    return {"result": result, "orders": orders}


@app.get("/api/approvals")
def api_list_approvals(request: Request):
    limit(request)
    require_admin(request)
    with _state_lock:
        items = list(sessions.items())
    pending = []
    for sid, entry in reversed(items):
        with entry["lock"]:
            for order in entry["shop"].pending_approvals():
                pending.append({"session_id": sid, "session_short": sid[:8], **order})
    return {"pending": pending}


@app.post("/api/approvals/decide")
def api_decide_approval(d: ApprovalDecision, request: Request):
    limit(request)
    require_admin(request)
    entry = get_session(d.session_id)
    with entry["lock"]:
        result = entry["shop"].decide_approval(d.order_id, d.approve)
    if "error" in result:
        raise HTTPException(400, result["error"])
    log(session=d.session_id[:8], admin_decision=result)
    return result
