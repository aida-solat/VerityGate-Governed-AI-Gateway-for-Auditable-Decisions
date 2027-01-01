"""Check that the API image does not send ONNX Runtime telemetry.

    python3 scripts/telemetry_check.py --image veritygate-backend:local

Needs Docker and the retrieval models, and takes about 40 seconds. Everything
runs in a Docker network without a route out, where a stand-in answers to the
collector's name. Nothing reaches Microsoft.

A control container loads the library with telemetry on. If it does not connect,
the check proves nothing and fails. Only this one destination is watched: this
is not a test of egress restrictions.
"""
import argparse
import subprocess
import sys
import time
import uuid
from pathlib import Path

COLLECTOR = "mobile.events.data.microsoft.com"
SECONDS = 30  # the first attempt comes about 10 seconds after loading
LISTEN = """
import socket
server = socket.create_server(("", 443))
print("ready", flush=True)
while True:
    connection, peer = server.accept()
    print("from", peer[0], flush=True)
    connection.close()
"""
CONTROL = f"import onnxruntime, time; print('loaded', flush=True); time.sleep({SECONDS})"
SUBJECT = f"""
import time
from pathlib import Path
from app.rag.models import OnnxEmbedder, OnnxReranker
embedder, reranker = OnnxEmbedder(Path("/models")), OnnxReranker(Path("/models"))
print("loaded", flush=True)
end = time.time() + {SECONDS}
while time.time() < end:
    embedder.embed_query("a question")
    reranker.score("a question", ["a document"])
    time.sleep(0.5)
"""


def docker(*args: object) -> str:
    return subprocess.run(["docker", *map(str, args)], check=True, capture_output=True,
                          text=True).stdout.strip()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--image", required=True)
    parser.add_argument("--models", type=Path,
                        default=Path(__file__).resolve().parents[1] / ".models")
    args = parser.parse_args()
    name = f"vg-telemetry-{uuid.uuid4().hex[:8]}"
    started: list[str] = []

    def run(role: str, code: str, *options: object) -> str:
        container = f"{name}-{role}"
        started.append(container)
        docker("run", "-d", "--name", container, "--network", name, *options, args.image,
               "python", "-c", code)
        return container

    def address(container: str) -> str:
        return docker("inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                      container)

    docker("network", "create", "--internal", name)
    try:
        listener = run("listener", LISTEN, "--network-alias", COLLECTOR)
        while "ready" not in docker("logs", listener):
            time.sleep(0.2)
        control = run("control", CONTROL, "-e", "ORT_DISABLE_TELEMETRY=0")
        # The application must win over a setting that leaves telemetry on.
        subject = run("subject", SUBJECT, "-e", "ORT_DISABLE_TELEMETRY=0",
                      "-v", f"{args.models.resolve()}:/models:ro")
        addresses = {c: address(c) for c in (control, subject)}
        ok = {c: docker("wait", c) == "0" and "loaded" in docker("logs", c)
              for c in (control, subject)}
        seen = docker("logs", listener).splitlines()
        count = {c: seen.count(f"from {addresses[c]}") for c in addresses}
    finally:
        for container in started:
            subprocess.run(["docker", "rm", "-f", container], capture_output=True)
        subprocess.run(["docker", "network", "rm", name], capture_output=True)

    checks = {
        f"control: with telemetry on, the library connects ({count[control]})":
            ok[control] and count[control] > 0,
        f"application: loads and uses both models without connecting ({count[subject]})":
            ok[subject] and count[subject] == 0,
    }
    for text, passed in checks.items():
        print("ok  " if passed else "FAIL", text)
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
