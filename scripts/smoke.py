"""Check a running stack through the dashboard, as a browser would use it.

    python scripts/smoke.py http://127.0.0.1:3010
"""
import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/")


def call(method, path, body=None, cookie=None, **headers):
    request = urllib.request.Request(
        BASE + path, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Origin": BASE,
                 **({"Cookie": cookie} if cookie else {}), **headers})
    try:
        with urllib.request.urlopen(request, timeout=60) as r:
            return r.status, json.loads(r.read() or b"null"), r.headers
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"null"), error.headers


def sign_in(subject):
    status, _, headers = call("POST", "/session", {"subject": subject})
    assert status == 200, f"sign-in failed: {status}"
    cookie = headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "samesite=strict" in cookie.lower(), cookie
    return cookie.split(";")[0]


def main():
    checks = []

    def expect(name, ok):
        checks.append(ok)
        print("ok  " if ok else "FAIL", name)

    question = {"prompt": "What happens to people with a very poor credit rating?",
                "domain": "underwriting"}
    expect("signed out: 401", call("GET", "/api/me")[0] == 401)
    olivia, ana, omar = sign_in("olivia"), sign_in("ana"), sign_in("omar")
    status, r, _ = call("POST", "/api/ai/complete", question, olivia)
    expect("answer with evidence", status == 200 and r["citations"][0]["doc_id"] == "policy-002")
    expect("found by persistent hybrid retrieval",
           call("GET", "/api/me", cookie=olivia)[1]["retrieval"] == "postgres"
           and r["citations"][0]["retrieval"]["dense_rank"] is not None)
    expect("other company gets its own evidence",
           "580" in call("POST", "/api/ai/complete", question, omar)[1]["output"])
    expect("operator may not read the ledger", call("GET", "/api/ledger", cookie=olivia)[0] == 403)
    expect("ledger verifies", call("GET", "/api/ledger/verify", cookie=ana)[1]["valid"])
    expect("other API paths are not proxied", call("GET", "/api/metrics", cookie=ana)[0] == 404
           and call("POST", "/api/demo/token", {"subject": "ana"}, ana)[0] == 404
           and call("GET", "/api/me/%2e%2e/demo/people", cookie=ana)[0] == 404)
    expect("cross-site requests are refused",
           call("POST", "/api/ai/complete", question, olivia, Origin="https://evil.example")[0]
           == 403)
    return 0 if all(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
