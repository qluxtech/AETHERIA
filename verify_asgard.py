import json
import urllib.error
import urllib.request

BASE = "https://aelia-y75i.onrender.com"


def req(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    r = urllib.request.Request(f"{BASE}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        return e.code, {"raw_error": body}


def main() -> None:
    # 1. Agent discovery
    st, manifest = req("GET", "/.well-known/agent.json")
    print(f"[1] agent.json -> {st} (operator={manifest.get('operator', {}).get('entity')})")

    endpoints = manifest.get("endpoints", {})
    guard_path = endpoints.get("guard", "/v1/guard")
    verify_path = endpoints.get("verify", "/v1/receipts/verify")

    # 2. Pre-flight clearing
    st, guard = req(
        "POST",
        guard_path,
        {
            "agent_id": "ext_agent_01",
            "endpoint": "https://api.example.com/v1/compute",
            "protocol": "HTTP-402",
            "estimated_cost_usd": 1.5,
            "max_budget_usd": 2.0,
            "retry_count": 4,
            "dry_run": True,
        },
    )
    print(f"[2] guard -> {st} verdict={guard.get('verdict')} receipt_id={guard.get('receipt_id')}")

    receipt = guard.get("diff_receipt")
    if not receipt:
        print("diff_receipt missing:", json.dumps(guard, ensure_ascii=False, indent=2))
        return

    # 3. Cryptographic receipt verification
    st, verified = req("POST", verify_path, {"receipt": receipt})
    print(f"[3] verify (clean) -> {st}", json.dumps(verified, ensure_ascii=False))

    # 4. Tamper test (must fail signature check)
    tampered = json.loads(json.dumps(receipt))
    if isinstance(tampered, dict):
        for key in ("net_savings_usd", "saved_usd", "estimated_cost_usd"):
            if key in tampered and isinstance(tampered[key], (int, float)):
                tampered[key] = float(tampered[key]) + 999.0
                break
        else:
            tampered["_tampered"] = True

    st, tampered_res = req("POST", verify_path, {"receipt": tampered})
    print(f"[4] verify (tampered) -> {st}", json.dumps(tampered_res, ensure_ascii=False))


if __name__ == "__main__":
    main()
