"""Command-line entry point for env0-org-migrator.

v1 exposes a single ``export`` command. ``plan`` and ``apply`` (recreate in a
target org) are intended follow-ups.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from . import __version__
from .client import DEFAULT_BASE_URL, Env0ApiError, Env0Client
from .export import export_org, render_summary


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="env0-migrate",
        description="Migrate resources between env0 organizations (v1: export only).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subparsers = parser.add_subparsers(dest="command", required=True)

    export_parser = subparsers.add_parser(
        "export",
        help="Export a source org's projects, environments and their variables to a manifest.",
    )
    export_parser.add_argument(
        "--org-id",
        default=os.environ.get("ENV0_ORG_ID"),
        help="Source organization id (or set ENV0_ORG_ID).",
    )
    export_parser.add_argument(
        "--api-key",
        default=os.environ.get("ENV0_API_KEY"),
        help="API key as 'keyId:keySecret'. Prefer ENV0_API_KEY env var to keep it out of shell history.",
    )
    export_parser.add_argument(
        "--api-url",
        default=os.environ.get("ENV0_API_URL", DEFAULT_BASE_URL),
        help=f"API base URL (default: {DEFAULT_BASE_URL}).",
    )
    export_parser.add_argument(
        "--out",
        help="Output directory (default: ./export-<orgId>).",
    )
    export_parser.add_argument(
        "--include-archived",
        action="store_true",
        help="Include archived projects and environments.",
    )
    export_parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Verbose progress logging to stderr.",
    )
    export_parser.set_defaults(func=_cmd_export)
    return parser


def _cmd_export(args: argparse.Namespace) -> int:
    if not args.api_key:
        print("error: no API key. Pass --api-key or set ENV0_API_KEY.", file=sys.stderr)
        return 2
    if not args.org_id:
        print("error: no org id. Pass --org-id or set ENV0_ORG_ID.", file=sys.stderr)
        return 2

    try:
        client = Env0Client(args.api_key, base_url=args.api_url)
    except ValueError as err:
        print(f"error: {err}", file=sys.stderr)
        return 2

    out_dir = Path(args.out) if args.out else Path(f"export-{args.org_id}")
    out_dir.mkdir(parents=True, exist_ok=True)

    logging.info("Exporting organization %s from %s", args.org_id, args.api_url)
    try:
        manifest = export_org(client, args.org_id, include_archived=args.include_archived)
    except Env0ApiError as err:
        # Only reached for a failure the export layer didn't guard (e.g. the org read itself).
        print(f"error: API request failed: {err}", file=sys.stderr)
        if err.status in (401, 403):
            print(
                "hint: verify the API key is an org-admin key for this org and the org id is correct.",
                file=sys.stderr,
            )
        return 1

    manifest_path = out_dir / "manifest.json"
    summary_path = out_dir / "SUMMARY.md"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=False), encoding="utf-8")
    summary_path.write_text(render_summary(manifest), encoding="utf-8")

    meta = manifest["meta"]
    print(f"Exported org {meta['sourceOrganization'].get('name') or args.org_id}:")
    print(f"  projects:     {len(manifest['projects'])}")
    print(f"  environments: {len(manifest['environments'])}")
    print(f"  secrets to re-enter: {len(manifest['secretsToReEnter'])}")
    if manifest["warnings"]:
        print(f"  warnings:     {len(manifest['warnings'])} (see SUMMARY.md)")
    print(f"\nWrote:\n  {manifest_path}\n  {summary_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if getattr(args, "verbose", False) else logging.INFO,
        format="%(levelname)s %(message)s",
        stream=sys.stderr,
    )
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
