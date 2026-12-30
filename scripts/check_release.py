"""Check the component versions and, for a release tag, its documentation."""
import argparse
import json
import re
import runpy
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", help="Actual or proposed Git tag, such as v1.2.0")
    tag = parser.parse_args().tag
    backend = runpy.run_path(str(ROOT / "backend/app/__init__.py"))["__version__"]
    frontend = json.loads((ROOT / "frontend/package.json").read_text())["version"]
    if backend != frontend:
        raise SystemExit(f"Version mismatch: backend {backend}, frontend {frontend}")

    if tag:
        if tag != f"v{backend}":
            raise SystemExit(f"Tag {tag} does not match component version {backend}")
        if not (ROOT / "docs" / f"RELEASE_NOTES_{tag}.md").is_file():
            raise SystemExit(f"Missing release notes for {tag}")
        heading = rf"^## \[{re.escape(backend)}\] - \d{{4}}-\d{{2}}-\d{{2}}$"
        if not re.search(heading, (ROOT / "CHANGELOG.md").read_text(), re.MULTILINE):
            raise SystemExit(f"Missing dated changelog entry for {tag}")
    print(f"Component versions agree at {backend}." if not tag else f"Release metadata matches {tag}.")


if __name__ == "__main__":
    main()
