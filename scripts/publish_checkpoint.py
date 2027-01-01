"""Sign a checkpoint for a running demo or integration stack.

    python scripts/publish_checkpoint.py --api http://127.0.0.1:8010 [--tenant ID]

Exports the ledger as the synthetic auditor, signs it with a key in
.checkpoints/signer, and copies only the signed checkpoints and the public
trust file to .checkpoints/published, which the API reads. Both directories are
on this machine, so this shows the mechanism: a real signer runs where the
API's administrators have no access.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = [sys.executable, str(ROOT / "checkpointer/vgcheckpoint.py")]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api", required=True)
    parser.add_argument("--tenant", default="acme-lending")
    args = parser.parse_args()
    signer, published = ROOT / ".checkpoints/signer", ROOT / ".checkpoints/published"
    request = urllib.request.Request(
        f"{args.api}/demo/token", data=json.dumps({"subject": "casey"}).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as response:
        token = json.load(response)["access_token"]
    if not (signer / "signing.pem").exists():
        subprocess.run([*TOOL, "keygen", "--dir", signer], check=True)
    log = signer / f"{args.tenant}.events.jsonl"
    subprocess.run([*TOOL, "export", "--url", args.api, "--tenant", args.tenant, "--out", log],
                   check=True, env={**os.environ, "VERITYGATE_TOKEN": token})
    if subprocess.run([*TOOL, "sign", "--dir", signer, "--tenant", args.tenant,
                       "--events", log]).returncode:
        print("If this is a new database, move .checkpoints/signer away first: the signer "
              "refuses to contradict what it signed before.", file=sys.stderr)
        return 1
    published.mkdir(parents=True, exist_ok=True)
    for name in ("trust.json", f"{args.tenant}.checkpoints.jsonl"):
        shutil.copy(signer / name, published / name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
