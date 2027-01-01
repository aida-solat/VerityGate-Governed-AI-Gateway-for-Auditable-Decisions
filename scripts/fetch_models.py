"""Download the pinned local retrieval models into .models/ (about 225 MB).

    python scripts/fetch_models.py [--dest DIR]

Files come from Hugging Face at a fixed commit and are checked against the
SHA-256 in backend/app/rag/models.json before they are put in place. The API
checks them again when it loads them, and never downloads anything itself.
"""
import argparse
import hashlib
import json
import os
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = json.loads((ROOT / "backend/app/rag/models.json").read_text())


def sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, default=ROOT / ".models")
    dest = parser.parse_args().dest
    for model in MANIFEST.values():
        folder = dest / model["directory"]
        folder.mkdir(parents=True, exist_ok=True)
        for remote, expected in model["files"].items():
            target = folder / Path(remote).name
            if target.exists() and sha256(target) == expected:
                print(f"ok        {target}")
                continue
            url = f"https://huggingface.co/{model['id']}/resolve/{model['revision']}/{remote}"
            partial = target.with_suffix(target.suffix + ".part")
            print(f"download  {url}", flush=True)
            urllib.request.urlretrieve(url, partial)
            actual = sha256(partial)
            if actual != expected:
                partial.unlink()
                raise SystemExit(f"checksum mismatch for {remote}: {actual}")
            os.replace(partial, target)
            print(f"verified  {target}")


if __name__ == "__main__":
    main()
