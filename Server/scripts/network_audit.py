import argparse
import asyncio
import socket

import httpx


def is_tcp_port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex((host, port)) == 0


async def run_network_audit(host: str, api_port: int, model_port: int) -> None:
    base_url = f"http://{host}:{api_port}"
    model_url = f"http://{host}:{model_port}"
    bad_headers = {"X-Internal-Token": "invalid-audit-token"}
    checks: list[tuple[str, bool, str]] = []

    # 1. Host port exposure audit
    api_open = is_tcp_port_open(host, api_port)
    checks.append((f"Public API port {api_port} reachable", api_open, f"open={api_open}"))

    redis_open = is_tcp_port_open(host, 6379)
    checks.append(("Redis port 6379 isolated from host", not redis_open, f"open={redis_open}"))

    # 2. Server internal endpoints authentication audit
    async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
        for method, path in (
            ("POST", "/recognize"),
            ("GET", "/faces/templates"),
            ("POST", "/internal/broadcast"),
        ):
            res = await client.request(method, path, headers=bad_headers)
            passed = res.status_code == 401
            checks.append(
                (f"API auth enforced on {method} {path}", passed, f"HTTP {res.status_code}")
            )

        # 3. Path traversal / database file exposure check
        traversal_res = await client.get("/images/../../database.db")
        traversal_blocked = traversal_res.status_code in (400, 404)
        checks.append(
            (
                "Path traversal blocked on /images",
                traversal_blocked,
                f"HTTP {traversal_res.status_code}",
            )
        )

    # 4. ML Model service isolation or distributed auth audit
    model_open = is_tcp_port_open(host, model_port)
    if not model_open:
        checks.append((f"ML Model port {model_port} isolated (single-node)", True, "open=False"))
    else:
        async with httpx.AsyncClient(base_url=model_url, timeout=5.0) as model_client:
            for path in ("/identify", "/encode", "/sync"):
                res = await model_client.post(path, headers=bad_headers)
                passed = res.status_code == 401
                checks.append(
                    (
                        f"Model auth enforced on POST {path}",
                        passed,
                        f"HTTP {res.status_code}",
                    )
                )

    print("\n=== SECURITY & NETWORK ISOLATION AUDIT ===")
    failures = 0
    for name, passed, detail in checks:
        status = "PASS" if passed else "FAIL"
        if not passed:
            failures += 1
        print(f"[{status}] {name:<46} ({detail})")

    if failures:
        raise SystemExit(f"\nAudit failed: {failures} check(s) did not pass.")
    print("\nAll security & network isolation checks passed.")


def main() -> None:
    parser = argparse.ArgumentParser(description="SmartCam Network & Security Audit")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--api-port", type=int, default=8000)
    parser.add_argument("--model-port", type=int, default=8001)
    args = parser.parse_args()

    asyncio.run(run_network_audit(args.host, args.api_port, args.model_port))


if __name__ == "__main__":
    main()
