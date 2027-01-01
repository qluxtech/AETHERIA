import hashlib, hmac, json, time
from typing import List, Dict, Any

def canonical_hash(payload: Dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()

def pick_route(routes: List[Dict[str, Any]], fee_bps: int = 150) -> Dict[str, Any]:
    # routes: [{"id": ..., "price": float, "latency_ms": int, "ok_rate": float, "sponsored": bool}]
    def score(r: Dict[str, Any]) -> float:
        reliability = max(r.get("ok_rate", 0.0), 0.01)
        cost = max(r.get("price", 1.0), 1e-6)
        latency = max(r.get("latency_ms", 500), 1)
        return (reliability * 1000.0) / (cost * (1.0 + latency / 200.0))

    best = max(routes, key=score)
    fee = round(best["price"] * (fee_bps / 10_000), 8)
    return {**best, "fee_bps": fee_bps, "gateway_fee": fee}

def sign_receipt(receipt: Dict[str, Any], secret: bytes) -> str:
    body = {k: v for k, v in receipt.items() if k != "signature"}
    return hmac.new(secret, canonical_hash(body).encode(), hashlib.sha256).hexdigest()

def verify_receipt(receipt: Dict[str, Any], secret: bytes) -> bool:
    sig = receipt.get("signature", "")
    expected = sign_receipt(receipt, secret)
    return hmac.compare_digest(sig, expected)
