import hashlib
import hmac
import json
import os
import sqlite3
import time
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

DB_PATH = os.getenv("QLUX_DB_PATH", "/tmp/qlux_clearing.db")
SIGNING_SECRET = os.getenv("QLUX_SIGNING_SECRET", "dev-secret-change-in-prod").encode("utf-8")
MAX_AMOUNT_DEFAULT = float(os.getenv("QLUX_MAX_AMOUNT", "1000.0"))
ALLOWED_ORIGINS = [
    o.strip()
    for o in os.getenv("QLUX_CORS_ORIGINS", "*").split(",")
    if o.strip()
]

app = FastAPI(title="QLUX SYSTEMS Clearing API", version="1.2.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


def _get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _init_db() -> None:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with _get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS guard_decisions (
                idempotency_key TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                action TEXT NOT NULL,
                amount REAL NOT NULL,
                request_hash TEXT NOT NULL,
                decision TEXT NOT NULL,
                reason TEXT NOT NULL,
                receipt_id TEXT NOT NULL,
                receipt_payload_json TEXT NOT NULL,
                signature TEXT NOT NULL,
                created_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS receipts (
                receipt_id TEXT PRIMARY KEY,
                payload_hash TEXT NOT NULL,
                signature TEXT NOT NULL,
                created_at INTEGER NOT NULL
            )
            """
        )
        conn.commit()


@app.on_event("startup")
def on_startup() -> None:
    _init_db()


def _canonical_json(data: dict[str, Any]) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sign_payload(payload_json: str) -> str:
    return hmac.new(SIGNING_SECRET, payload_json.encode("utf-8"), hashlib.sha256).hexdigest()


def _compute_payload_hash(agent_id: str, action: str, amount: float, idempotency_key: str) -> str:
    raw = _canonical_json(
        {
            "agent_id": agent_id,
            "action": action,
            "amount": amount,
            "idempotency_key": idempotency_key,
        }
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class GuardRequest(BaseModel):
    agent_id: str = Field(..., min_length=1)
    action: str = Field(..., min_length=1)
    amount: float = Field(..., ge=0)
    idempotency_key: str = Field(..., min_length=1)
    max_amount: float | None = Field(default=None, gt=0)


class ReceiptVerifyRequest(BaseModel):
    receipt_id: str = Field(..., min_length=1)
    payload_hash: str = Field(..., min_length=1)
    signature: str | None = Field(default=None)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "qlux-systems"}


@app.get("/.well-known/agent.json")
def agent_manifest() -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "system": "QLUX SYSTEMS",
        "mode": "autonomous-clearing-os",
        "thesis": "Verify before you settle.",
        "custody": "non-custodial",
        "gates": ["pre-execution-gate", "verify-then-pay", "multi-rail-netting"],
        "endpoints": {
            "manifest": "/.well-known/agent.json",
            "guard": "/v1/guard",
            "receipts_verify": "/v1/receipts/verify",
            "health": "/health",
        },
    }


@app.post("/v1/guard")
def guard(req: GuardRequest) -> dict[str, Any]:
    _init_db()
    limit = req.max_amount if req.max_amount is not None else MAX_AMOUNT_DEFAULT
    req_hash = _compute_payload_hash(req.agent_id, req.action, req.amount, req.idempotency_key)
    now = int(time.time())

    with _get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM guard_decisions WHERE idempotency_key = ?",
            (req.idempotency_key,),
        ).fetchone()

        if row is not None:
            return {
                "decision": "BLOCKED",
                "status": "DUPLICATE",
                "idempotency_key": req.idempotency_key,
                "reason": "duplicate_idempotency_key",
                "original_decision": row["decision"],
                "receipt_id": row["receipt_id"],
                "signature": row["signature"],
            }

        if req.amount > limit:
            decision = "BLOCKED"
            reason = "exceeds_limit"
        else:
            decision = "ALLOW"
            reason = "within_guard_limit"

        receipt_id = f"rcpt_{hashlib.sha256(f'{req.idempotency_key}:{now}'.encode()).hexdigest()[:16]}"
        receipt_payload = {
            "receipt_id": receipt_id,
            "idempotency_key": req.idempotency_key,
            "agent_id": req.agent_id,
            "action": req.action,
            "amount": req.amount,
            "payload_hash": req_hash,
            "decision": decision,
            "reason": reason,
            "issued_at": now,
        }
        payload_json = _canonical_json(receipt_payload)
        signature = _sign_payload(payload_json)

        conn.execute(
            """
            INSERT INTO guard_decisions (
                idempotency_key, agent_id, action, amount, request_hash,
                decision, reason, receipt_id, receipt_payload_json, signature, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                req.idempotency_key,
                req.agent_id,
                req.action,
                req.amount,
                req_hash,
                decision,
                reason,
                receipt_id,
                payload_json,
                signature,
                now,
            ),
        )
        conn.execute(
            """
            INSERT INTO receipts (receipt_id, payload_hash, signature, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (receipt_id, req_hash, signature, now),
        )
        conn.commit()

    return {
        "decision": decision,
        "idempotency_key": req.idempotency_key,
        "reason": reason,
        "receipt_id": receipt_id,
        "payload_hash": req_hash,
        "signature": signature,
    }


@app.post("/v1/receipts/verify")
def verify_receipt(req: ReceiptVerifyRequest) -> dict[str, Any]:
    _init_db()
    with _get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM guard_decisions WHERE receipt_id = ?",
            (req.receipt_id,),
        ).fetchone()

    if row is None:
        raise HTTPException(status_code=404, detail="receipt_not_found")

    expected_sig = _sign_payload(row["receipt_payload_json"])
    sig_valid = hmac.compare_digest(expected_sig, row["signature"])
    hash_valid = hmac.compare_digest(row["request_hash"], req.payload_hash)
    caller_sig_valid = (
        True if req.signature is None else hmac.compare_digest(expected_sig, req.signature)
    )

    verified = sig_valid and hash_valid and caller_sig_valid
    return {
        "receipt_id": req.receipt_id,
        "verified": verified,
        "mode": "hmac-sha256-sqlite",
        "hash_match": hash_valid,
        "signature_match": sig_valid and caller_sig_valid,
    }
