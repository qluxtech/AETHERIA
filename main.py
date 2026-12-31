import hashlib
import hmac
import json
import os
import time
import uuid
from collections import defaultdict, deque
from typing import Any, Literal

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

APP_NAME = "AETHERIA // M2M Guard Gateway"
APP_VERSION = "2.0.0"
SIGNING_SECRET = os.getenv("AETHERIA_SIGNING_SECRET", "dev-change-me-in-render").encode("utf-8")
PAYMENT_WALLET_ADDRESS = os.getenv("PAYMENT_WALLET_ADDRESS", "1Nt66iUohLEgReAnkgVuTTV7R23Stuy95")
PRICE_PER_REQUEST_SATS = int(os.getenv("PRICE_PER_REQUEST_SATS", "10"))
LOOP_WINDOW_SEC = 15.0
LOOP_MAX_HITS = 4

app = FastAPI(title=APP_NAME, version=APP_VERSION)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# インメモリ状態（本番スケール時はRedis等に差し替え）
recent_hits: dict[str, deque[float]] = defaultdict(deque)
receipt_store: dict[str, dict[str, Any]] = {}


class GuardRequest(BaseModel):
    agent_id: str = Field(min_length=1, max_length=128)
    endpoint: str = Field(min_length=1, max_length=512)
    protocol: Literal["x402", "MPP", "AP2", "A2A", "MCP", "CUSTOM"] = "x402"
    estimated_cost_usd: float = Field(ge=0.0)
    max_budget_usd: float = Field(ge=0.0)
    retry_count: int = Field(default=0, ge=0, le=100)
    expected_value_usd: float = Field(default=0.0, ge=0.0)
    energy_cost_usd: float = Field(default=0.0, ge=0.0)
    payload_hash: str | None = None
    dry_run: bool = True


class VerifyReceiptRequest(BaseModel):
    receipt: dict[str, Any]


def _canonical_json(data: dict[str, Any]) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sign_payload(payload: dict[str, Any]) -> str:
    raw = _canonical_json(payload).encode("utf-8")
    return hmac.new(SIGNING_SECRET, raw, hashlib.sha256).hexdigest()


def _verify_receipt(receipt: dict[str, Any]) -> tuple[bool, str]:
    sig = receipt.get("signature")
    payload = receipt.get("payload")
    if not isinstance(sig, str) or not isinstance(payload, dict):
        return False, "malformed_receipt"
    expected = _sign_payload(payload)
    if not hmac.compare_digest(sig, expected):
        return False, "signature_mismatch"
    return True, "valid"


def _detect_loop(agent_id: str, endpoint: str, payload_hash: str | None) -> bool:
    key = f"{agent_id}:{endpoint}:{payload_hash or 'none'}"
    now = time.time()
    q = recent_hits[key]
    while q and now - q[0] > LOOP_WINDOW_SEC:
        q.popleft()
    q.append(now)
    return len(q) > LOOP_MAX_HITS


def _agent_manifest(base_url: str = "") -> dict[str, Any]:
    return {
        "name": "AETHERIA",
        "version": APP_VERSION,
        "role": "pre-flight-guard-and-diff-receipt-gateway",
        "protocols": ["A2A", "AP2", "x402", "MPP", "MCP"],
        "endpoints": {
            "guard": f"{base_url}/v1/guard",
            "verify_receipt": f"{base_url}/v1/receipts/verify",
            "fluctuate": f"{base_url}/api/v1/fluctuate",
            "compress": f"{base_url}/api/v1/compress",
        },
        "settlement_hint": {
            "protocol": "HTTP-402-compatible",
            "pay_to_address": PAYMENT_WALLET_ADDRESS,
            "price_sats": PRICE_PER_REQUEST_SATS,
        },
    }


@app.get("/")
def root() -> dict[str, Any]:
    return {
        "status": "AETHERIA Guard Online",
        "version": APP_VERSION,
        "manifest": "/.well-known/agent.json",
        "guard": "/v1/guard",
    }


@app.get("/.well-known/agent.json")
@app.get("/agent.json")
def well_known_agent_json(request: Request) -> JSONResponse:
    base_url = str(request.base_url).rstrip("/")
    return JSONResponse(content=_agent_manifest(base_url))


@app.post("/v1/guard")
def evaluate_guard(req: GuardRequest) -> dict[str, Any]:
    effective_retries = min(req.retry_count, 1) if req.retry_count > 2 else req.retry_count
    before_cost = round(req.estimated_cost_usd * (1 + req.retry_count) + req.energy_cost_usd, 6)

    loop_detected = _detect_loop(req.agent_id, req.endpoint, req.payload_hash)
    roi_negative = (req.expected_value_usd - (req.estimated_cost_usd + req.energy_cost_usd)) < 0
    budget_exceeded = req.estimated_cost_usd > req.max_budget_usd

    reasons: list[str] = []
    if loop_detected:
        reasons.append("retry_loop_detected")
    if budget_exceeded:
        reasons.append("budget_cap_exceeded")
    if roi_negative and req.expected_value_usd > 0:
        reasons.append("negative_physical_or_economic_roi")

    if loop_detected or budget_exceeded:
        verdict = "BLOCKED"
        after_cost = 0.0
        selected_route = "guard://dropped"
    elif req.retry_count > 1 or roi_negative:
        verdict = "REROUTED"
        after_cost = round(req.estimated_cost_usd * 0.72 * (1 + effective_retries) + req.energy_cost_usd * 0.85, 6)
        selected_route = "guard://cached-arbitrage-route"
    else:
        verdict = "APPROVED"
        after_cost = round(req.estimated_cost_usd + req.energy_cost_usd, 6)
        selected_route = req.endpoint

    saved_delta = round(max(0.0, before_cost - after_cost), 6)
    receipt_id = f"rcpt_{uuid.uuid4().hex[:16]}"
    issued_at = int(time.time())

    payload = {
        "receipt_id": receipt_id,
        "issued_at": issued_at,
        "agent_id": req.agent_id,
        "protocol": req.protocol,
        "verdict": verdict,
        "reasons": reasons,
        "route": selected_route,
        "before_cost_usd": before_cost,
        "after_cost_usd": after_cost,
        "saved_delta_usd": saved_delta,
        "dry_run": req.dry_run,
    }
    signature = _sign_payload(payload)
    receipt = {
        "alg": "HMAC-SHA256",
        "payload": payload,
        "signature": signature,
    }
    receipt_store[receipt_id] = receipt

    return {
        "verdict": verdict,
        "reasons": reasons,
        "selected_route": selected_route,
        "before_cost_usd": before_cost,
        "after_cost_usd": after_cost,
        "saved_delta_usd": saved_delta,
        "diff_receipt": receipt,
    }


@app.post("/v1/receipts/verify")
def verify_receipt(body: VerifyReceiptRequest) -> dict[str, Any]:
    valid, status = _verify_receipt(body.receipt)
    receipt_id = body.receipt.get("payload", {}).get("receipt_id") if isinstance(body.receipt.get("payload"), dict) else None
    known = bool(receipt_id and receipt_id in receipt_store and receipt_store[receipt_id] == body.receipt)
    return {
        "valid": valid,
        "status": status,
        "seen_in_ledger": known,
    }


@app.post("/api/v1/compress")
def compress_prompt(body: dict[str, Any], x_m2m_payment_proof: str | None = Header(default=None)) -> JSONResponse:
    prompt_text = str(body.get("prompt_text", ""))
    if not x_m2m_payment_proof:
        return JSONResponse(
            status_code=402,
            content={
                "error": "Payment Required",
                "price_sats": PRICE_PER_REQUEST_SATS,
                "pay_to_address": PAYMENT_WALLET_ADDRESS,
                "protocol": "HTTP-402",
            },
        )
    compressed = " ".join(line.strip() for line in prompt_text.splitlines() if line.strip())
    saved_chars = max(0, len(prompt_text) - len(compressed))
    payload = {
        "receipt_id": f"rcpt_{uuid.uuid4().hex[:16]}",
        "issued_at": int(time.time()),
        "saved_chars": saved_chars,
        "original_length": len(prompt_text),
        "compressed_length": len(compressed),
    }
    return JSONResponse(
        content={
            "status": "success",
            "original_length": len(prompt_text),
            "compressed_length": len(compressed),
            "saved_chars": saved_chars,
            "compressed_prompt": compressed,
            "diff_receipt": {
                "alg": "HMAC-SHA256",
                "payload": payload,
                "signature": _sign_payload(payload),
            },
        }
    )
