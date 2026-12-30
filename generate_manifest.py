from __future__ import annotations

import argparse
import json
from pathlib import Path

from config import APP_BUILD_DATE, APP_CHANGELOG, APP_VERSION
from updater import build_version_manifest


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate version.json manifest alongside dist/SelectionTranslator.exe for colleague auto-updates."
    )
    parser.add_argument(
        "--exe",
        default=str(Path(__file__).resolve().parent / "dist" / "SelectionTranslator.exe"),
        help="Path to the built SelectionTranslator.exe",
    )
    parser.add_argument(
        "--out",
        default="",
        help="Output path for version.json (defaults to <exe_dir>/version.json)",
    )
    parser.add_argument(
        "--download-url",
        default="",
        help="Override download_url (defaults to exe filename, e.g. SelectionTranslator.exe)",
    )
    parser.add_argument(
        "--notes",
        default="",
        help="Release notes text (defaults to APP_CHANGELOG in config.py)",
    )
    args = parser.parse_args()

    exe_path = Path(args.exe).resolve()
    out_path = Path(args.out).resolve() if args.out else exe_path.with_name("version.json")

    manifest = build_version_manifest(
        exe_path=exe_path,
        version=APP_VERSION,
        notes=args.notes or APP_CHANGELOG,
        download_url=args.download_url or exe_path.name,
        published_at=APP_BUILD_DATE,
    )
    out_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Generated manifest: {out_path}")
    print(f"  version : v{manifest['version']}")
    print(f"  file    : {manifest['download_url']} ({manifest['file_size']} bytes)")
    print(f"  sha256  : {manifest['sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
