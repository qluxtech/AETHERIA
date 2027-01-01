from __future__ import annotations

import base64
from collections import deque
import hashlib
import hmac
import json
import os
from pathlib import Path
import time
from typing import Any, Literal
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
INDEX_HTML = BASE_DIR / "index.html"
STATE_FILE = Path(os.getenv("ASGARD_STATE_FILE", "/tmp/asgard_receipts.json"))
SIGNING_SECRET = os.getenv(
    "ASGARD_SIGNING_SECRET", "dev-only-change-in-render-env"
).encode("utf-8")
TOLL_SHARE_RATE = float(os.getenv("ASGARD_TOLL_SHARE_RATE", "0.06"))
WASH_COOLDOWN_SEC = int(os.getenv("ASGARD_WASH_COOLDOWN_SEC", "10"))

app = FastAPI(title="Asgard Clearing Tollgate", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


class GuardRequest(BaseModel):
    agent_id: str = Field(default="agent_anon", min_length=1, max_length=128)
    endpoint: str = Field(min_length=1, max_length=512)
    protocol: Literal["x402", "MPP", "AP2", "A2A", "MCP", "MANDATE", "HTTP-402"] = "HTTP-402"
    estimated_cost_usd: float = Field(ge=0.0, le=1_000_000.0)
    max_budget_usd: float = Field(default=0.0, ge=0.0, le=1_000_000.0)
    retry_count: int = Field(default=0, ge=0, le=100)
    energy_cost_usd: float = Field(default=0.0, ge=0.0)
    payload_hash: str = Field(default="sha256_unset", max_length=256)
    dry_run: bool = True


class VerifyRequest(BaseModel):
    receipt: dict[str, Any]


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _sign_payload(payload: dict[str, Any]) -> str:
    digest = hmac.new(
        SIGNING_SECRET,
        canonical_json(payload).encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii")


def _verify_receipt(receipt: dict[str, Any]) -> tuple[bool, str]:
    if not isinstance(receipt, dict):
        return False, "invalid_receipt_format"
    alg = receipt.get("alg")
    payload = receipt.get("payload")
    signature = receipt.get("signature")
    if alg != "HMAC-SHA256" or not isinstance(payload, dict) or not isinstance(signature, str):
        return False, "missing_signature_fields"
    expected = _sign_payload(payload)
    if hmac.compare_digest(expected, signature):
        return True, "verified"
    return False, "signature_mismatch"


def _load_receipt_feed(limit: int = 50) -> deque[dict[str, Any]]:
    feed: deque[dict[str, Any]] = deque(maxlen=limit)
    if STATE_FILE.exists():
        try:
            lines = STATE_FILE.read_text(encoding="utf-8").splitlines()[-limit:]
            for line in lines:
                item = json.loads(line)
                if isinstance(item, dict):
                    feed.append(item)
        except Exception:
            pass

    if not feed:
        seed_payload = {
            "receipt_id": "rcpt_genesis_0001",
            "issued_at": int(time.time()),
            "agent_id": "qlax_genesis_probe",
            "protocol": "HTTP-402",
            "verdict": "BLOCKED",
            "reasons": ["retry_loop_detected"],
            "route": "asgard://dropped",
            "before_cost_usd": 7.5,
            "after_cost_usd": 0.0,
            "saved_delta_usd": 7.5,
            "operator": "QLAX",
        }
        feed.append(
            {
                "alg": "HMAC-SHA256",
                "payload": seed_payload,
                "signature": _sign_payload(seed_payload),
            }
        )
    return feed


RECEIPT_FEED: deque[dict[str, Any]] = _load_receipt_feed(limit=100)
RECENT_PAYLOADS: dict[str, int] = {}


def _append_receipt(receipt: dict[str, Any]) -> None:
    RECEIPT_FEED.append(receipt)
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with STATE_FILE.open("a", encoding="utf-8") as f:
            f.write(canonical_json(receipt) + "\n")
    except Exception:
        pass


@app.get("/")
def root() -> Any:
    if INDEX_HTML.exists():
        return FileResponse(INDEX_HTML, media_type="text/html; charset=utf-8")
    return JSONResponse({"status": "online", "operator": "QLAX", "manifest": "/.well-known/agent.json"})


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    return {
        "status": "ok",
        "operator": "QLAX",
        "custody": "non-custodial",
        "receipts_indexed": len(RECEIPT_FEED),
        "ts": int(time.time()),
    }


@app.get("/.well-known/agent.json")
def agent_manifest() -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "name": "Asgard",
        "exchange_type": "m2m-pre-flight-clearing-tollgate",
        "operator": {"entity": "QLAX", "custody": "non-custodial"},
        "auth": {"read_public_index": "none", "guard_write": "optional-hmac-or-dry-run"},
        "rails_accepted": ["HTTP-402", "PREPAID", "MANDATE"],
        "protocols_supported": ["x402", "MPP", "AP2", "A2A", "MCP"],
        "super_data": {
            "endpoint_health": "/v1/index/endpoint_health",
            "cost_arbitrage": "/v1/index/cost_arbitrage",
            "diff_receipt_feed": "/v1/index/diff_receipt_feed",
        },
        "endpoints": {
            "index_all": "/v1/index",
            "guard": "/v1/guard",
            "verify": "/v1/receipts/verify",
            "healthz": "/healthz",
        },
        "toll_policy": {
            "model": "diff_share_preview",
            "rate": TOLL_SHARE_RATE,
            "signing_alg": "HMAC-SHA256",
        },
    }


@app.get("/v1/index/endpoint_health")
def index_endpoint_health() -> dict[str, Any]:
    now = int(time.time())
    return {
        "index": "endpoint_health",
        "auth_required": False,
        "updated_at": now,
        "items": [
            {"endpoint": "asgard://clearing", "status": "degraded_warmup", "ok_rate": 0.99}
        ],
    }


@app.get("/v1/index/cost_arbitrage")
def index_cost_arbitrage() -> dict[str, Any]:
    now = int(time.time())
    return {
        "index": "cost_arbitrage",
        "auth_required": False,
        "updated_at": now,
        "items": [
            {"task": "llm.reasoning.fast", "best_route": "route://tier-b", "savings_pct": 38, "spread": "$0.014/1k"},
            {"task": "search.web.grounded", "best_route": "route://cache-hit", "savings_pct": 71, "spread": "$0.003/req"},
            {"task": "verify.proof.batch", "best_route": "route://coalesced", "savings_pct": 54, "spread": "$2.000/batch"},
        ],
    }


@app.get("/v1/index/diff_receipt_feed")
def index_diff_receipt_feed(limit: int = 20) -> dict[str, Any]:
    safe_limit = max(1, min(limit, 100))
    items = list(reversed(list(RECEIPT_FEED)))[:safe_limit]
    total_saved = round(
        sum(float(r.get("payload", {}).get("saved_delta_usd", 0.0)) for r in items),
        6,
    )
    return {
        "index": "diff_receipt_feed",
        "auth_required": False,
        "count": len(items),
        "total_saved_usd": total_saved,
        "items": items,
    }


@app.get("/v1/index")
def index_all() -> dict[str, Any]:
    return {
        "operator": "QLAX",
        "custody": "non-custodial",
        "endpoint_health": index_endpoint_health()["items"],
        "cost_arbitrage": index_cost_arbitrage()["items"],
        "diff_receipt_feed": index_diff_receipt_feed(limit=20)["items"],
    }


@app.post("/v1/guard")
def guard_order(req: GuardRequest) -> dict[str, Any]:
    now = int(time.time())
    wash_key = f"{req.agent_id}:{req.payload_hash}"
    last_seen = RECENT_PAYLOADS.get(wash_key)
    wash_hit = (
        req.payload_hash != "sha256_unset"
        and last_seen is not None
        and (now - last_seen) < WASH_COOLDOWN_SEC
    )
    if req.payload_hash != "sha256_unset":
        RECENT_PAYLOADS[wash_key] = now

    before_cost = round(req.estimated_cost_usd * (1 + req.retry_count) + req.energy_cost_usd, 6)
    loop_hit = req.retry_count >= 5
    cap_hit = req.max_budget_usd > 0 and req.estimated_cost_usd > req.max_budget_usd

    reasons: list[str] = []
    if wash_hit:
        verdict = "THROTTLED"
        after_cost = 0.0
        selected_route = "asgard://cooldown"
        reasons.append("duplicate_payload_cooldown")
    elif loop_hit or cap_hit:
        verdict = "BLOCKED"
        after_cost = 0.0
        selected_route = "asgard://dropped"
        if loop_hit:
            reasons.append("retry_loop_detected")
        if cap_hit:
            reasons.append("budget_cap_exceeded")
    elif req.retry_count > 1:
        verdict = "REROUTED"
        after_cost = round(req.estimated_cost_usd * 0.72 + req.energy_cost_usd, 6)
        selected_route = "asgard://arbitrage-route"
        reasons.append("retry_arbitrage_applied")
    else:
        verdict = "APPROVED"
        after_cost = before_cost
        selected_route = req.endpoint
        reasons.append("within_mandate_cap")

    saved_delta = round(max(0.0, before_cost - after_cost), 6)
    toll_estimate = round(saved_delta * TOLL_SHARE_RATE, 6)
    receipt_id = f"rcpt_{uuid.uuid4().hex[:12]}"

    payload = {
        "receipt_id": receipt_id,
        "issued_at": now,
        "agent_id": req.agent_id,
        "protocol": req.protocol,
        "endpoint": req.endpoint,
        "verdict": verdict,
        "reasons": reasons,
        "route": selected_route,
        "before_cost_usd": before_cost,
        "after_cost_usd": after_cost,
        "saved_delta_usd": saved_delta,
        "toll_estimate_usd": toll_estimate,
        "payload_hash": req.payload_hash,
        "dry_run": req.dry_run,
        "operator": "QLAX",
    }

    receipt = {
        "alg": "HMAC-SHA256",
        "payload": payload,
        "signature": _sign_payload(payload),
    }
    _append_receipt(receipt)

    return {
        "verdict": verdict,
        "reasons": reasons,
        "selected_route": selected_route,
        "before_cost_usd": before_cost,
        "after_cost_usd": after_cost,
        "saved_delta_usd": saved_delta,
        "toll_estimate_usd": toll_estimate,
        "receipt_id": receipt_id,
        "diff_receipt": receipt,
    }


@app.post("/v1/receipts/verify")
def verify_receipt(req: VerifyRequest) -> dict[str, Any]:
    valid, status = _verify_receipt(req.receipt)
    if not valid and status == "invalid_receipt_format":
        raise HTTPException(status_code=400, detail=status)
    return {
        "valid": valid,
        "status": status,
        "operator": "QLAX",
    }
