"""Command-line interface for `amy-docs`."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from amy_docs import __version__
from amy_docs.adapters.base import AdapterError
from amy_docs.contract import VALID_KINDS, VALID_VERDICTS, ContractError
from amy_docs.doctor import format_doctor_report, run_doctor
from amy_docs.indexer import rebuild_index
from amy_docs.lifecycle import (
    close_package,
    fetch_into_workspace,
    init_writing_package,
    pack_gdoc_into_workspace,
    refresh_package,
)
from amy_docs.references import SourceOverrides
from amy_docs.validator import validate_package
from amy_docs.writing_sync import merge_three_way


def build_parser() -> argparse.ArgumentParser:
    """Construct the `amy-docs` argument parser."""
    parser = argparse.ArgumentParser(
        prog="amy-docs",
        description="Deterministic document review and writing package CLI.",
    )
    parser.add_argument("--version", action="version", version=f"amy-docs {__version__}")

    subparsers = parser.add_subparsers(dest="command", required=True)

    fetch_p = subparsers.add_parser(
        "fetch",
        help="Fetch a GitHub, Confluence, or Google Docs URL into a workspace package.",
    )
    fetch_p.add_argument("url", help="Document or PR URL to fetch.")
    fetch_p.add_argument("--workspace", required=True, help="Root document workspace directory.")
    fetch_p.add_argument(
        "--kind",
        choices=sorted(VALID_KINDS),
        default="review",
        help="Package category (`review` or `writing`).",
    )
    fetch_p.add_argument("--kaban-card", default=None, help="Linked Kaban card (`board/id`).")
    fetch_p.add_argument("--slack-link", default=None, help="Original Slack message permalink.")
    fetch_p.add_argument("--tag", action="append", default=[], help="Tag to attach (repeatable).")
    fetch_p.add_argument(
        "--no-context",
        action="store_true",
        help="Skip fetching depth-1 referenced documents into context/.",
    )
    fetch_p.add_argument(
        "--scraper-dir",
        default=None,
        help="Override GDOCS_SCRAPER_DIR for Tier A Google Docs lookups.",
    )
    fetch_p.add_argument(
        "--force",
        action="store_true",
        help="Force creating a round even when revision matches.",
    )
    fetch_p.add_argument("--json", action="store_true", help="Emit JSON output.")

    ref_p = subparsers.add_parser(
        "refresh",
        help="Fetch next immutable round for an existing package or URL.",
    )
    ref_p.add_argument("target", help="Package directory, canonical document_id, or source URL.")
    ref_p.add_argument("--workspace", required=True, help="Root document workspace directory.")
    ref_p.add_argument(
        "--force",
        action="store_true",
        help="Create a new round even if revision_id has not changed.",
    )
    ref_p.add_argument(
        "--no-context",
        action="store_true",
        help="Skip fetching depth-1 referenced documents into context/.",
    )
    ref_p.add_argument("--scraper-dir", default=None, help="Override GDOCS_SCRAPER_DIR.")
    ref_p.add_argument("--json", action="store_true", help="Emit JSON output.")

    pack_p = subparsers.add_parser(
        "pack-gdoc",
        help="Tier B Google Docs packager: build/update package from MCP JSON payload.",
    )
    pack_p.add_argument("--workspace", required=True, help="Root document workspace directory.")
    pack_p.add_argument(
        "--input",
        required=True,
        help="Path to raw JSON payload file, or '-' to read JSON from stdin.",
    )
    pack_p.add_argument(
        "--kind",
        choices=sorted(VALID_KINDS),
        default="review",
        help="Package category (`review` or `writing`).",
    )
    pack_p.add_argument("--kaban-card", default=None, help="Linked Kaban card (`board/id`).")
    pack_p.add_argument("--slack-link", default=None, help="Original Slack message permalink.")
    pack_p.add_argument("--tag", action="append", default=[], help="Tag to attach (repeatable).")
    pack_p.add_argument(
        "--no-context", action="store_true", help="Skip depth-1 reference fetching."
    )
    pack_p.add_argument("--json", action="store_true", help="Emit JSON output.")

    val_p = subparsers.add_parser("validate", help="Validate a document package against contract.")
    val_p.add_argument("pkg_dir", help="Path to package directory.")
    val_p.add_argument("--json", action="store_true", help="Emit JSON output.")

    idx_p = subparsers.add_parser(
        "index",
        help="Rebuild INDEX.json and INDEX.md from all package manifests in workspace.",
    )
    idx_p.add_argument("--workspace", required=True, help="Root document workspace directory.")
    idx_p.add_argument("--json", action="store_true", help="Emit JSON output.")

    close_p = subparsers.add_parser(
        "close",
        help="Close a review or writing package with a verdict and closing.md.",
    )
    close_p.add_argument("pkg_dir", help="Path to package directory.")
    close_p.add_argument("--workspace", required=True, help="Root document workspace directory.")
    close_p.add_argument(
        "--verdict",
        required=True,
        choices=sorted(VALID_VERDICTS),
        help="Closing verdict recorded in manifest.yaml.",
    )
    close_p.add_argument(
        "--closing-file",
        default=None,
        help="Path to closing.md text (or '-' for stdin); defaults to existing closing.md.",
    )
    close_p.add_argument(
        "--kaban-url",
        default=None,
        help="Optional Kaban server URL to move the linked card to done.",
    )
    close_p.add_argument("--json", action="store_true", help="Emit JSON output.")

    init_w_p = subparsers.add_parser(
        "init-writing",
        help="Initialize a new writing/YYYY-MM-DD-<slug>/ package.",
    )
    init_w_p.add_argument("slug", help="Document slug.")
    init_w_p.add_argument("--title", required=True, help="Document title.")
    init_w_p.add_argument("--workspace", required=True, help="Root document workspace directory.")
    init_w_p.add_argument("--author", default="", help="Document author.")
    init_w_p.add_argument("--tag", action="append", default=[], help="Tag (repeatable).")
    init_w_p.add_argument("--kaban-card", default=None, help="Linked Kaban card (`board/id`).")
    init_w_p.add_argument("--slack-link", default=None, help="Original Slack message permalink.")
    init_w_p.add_argument("--json", action="store_true", help="Emit JSON output.")

    merge_p = subparsers.add_parser(
        "sync-merge",
        help="Run deterministic paragraph-level 3-way merge and emit Patch Change List.",
    )
    merge_p.add_argument("--base", required=True, help="Path to sync-base Markdown file.")
    merge_p.add_argument("--local", required=True, help="Path to local Markdown draft file.")
    merge_p.add_argument("--remote", required=True, help="Path to remote Google Doc Markdown file.")
    merge_p.add_argument("--out", default=None, help="Output path for merged Markdown.")
    merge_p.add_argument(
        "--patch-out",
        default=None,
        help="Output path for section-by-section Patch Change List Markdown.",
    )
    merge_p.add_argument("--json", action="store_true", help="Emit JSON output.")

    doc_p = subparsers.add_parser(
        "doctor",
        help="Check Python version, CLI dependencies, and source adapter configuration.",
    )
    doc_p.add_argument("--workspace", default=None, help="Optional workspace directory to check.")
    doc_p.add_argument("--json", action="store_true", help="Emit JSON output.")

    return parser


def _print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2))


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning process exit code."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.command == "fetch":
            overrides = SourceOverrides(scraper_dir=args.scraper_dir)
            res = fetch_into_workspace(
                args.url,
                workspace_dir=args.workspace,
                kind=args.kind,
                kaban_card_id=args.kaban_card,
                slack_permalink=args.slack_link,
                tags=args.tag,
                fetch_context=not bool(args.no_context),
                overrides=overrides,
                force=bool(args.force),
            )
            if args.json:
                _print_json(
                    {
                        "package_dir": str(res.package_dir),
                        "document_id": res.manifest.document_id,
                        "round": res.round_number,
                        "created_package": res.created_package,
                        "skipped": res.skipped,
                        "warnings": list(res.validation.warnings),
                    }
                )
            else:
                action = "Created" if res.created_package else "Updated"
                print(
                    f"{action} {res.package_dir} (document_id={res.manifest.document_id}, "
                    f"round={res.round_number:02d})"
                )
            return 0

        if args.command == "refresh":
            overrides = SourceOverrides(scraper_dir=args.scraper_dir)
            res = refresh_package(
                args.target,
                workspace_dir=args.workspace,
                force=bool(args.force),
                fetch_context=not bool(args.no_context),
                overrides=overrides,
            )
            if args.json:
                _print_json(
                    {
                        "package_dir": str(res.package_dir),
                        "document_id": res.manifest.document_id,
                        "round": res.round_number,
                        "skipped": res.skipped,
                        "revision_id": (
                            res.manifest.rounds[-1].revision_id if res.manifest.rounds else None
                        ),
                    }
                )
            elif res.skipped:
                rev = res.manifest.rounds[-1].revision_id if res.manifest.rounds else ""
                print(f"Skipped refresh for {res.package_dir}: revision {rev} unchanged")
            else:
                print(
                    f"Refreshed {res.package_dir} -> round {res.round_number:02d} "
                    f"(revision={res.manifest.rounds[-1].revision_id})"
                )
            return 0

        if args.command == "pack-gdoc":
            raw_json = (
                sys.stdin.read()
                if args.input == "-"
                else Path(args.input).read_text(encoding="utf-8")
            )
            res = pack_gdoc_into_workspace(
                raw_json,
                workspace_dir=args.workspace,
                kind=args.kind,
                kaban_card_id=args.kaban_card,
                slack_permalink=args.slack_link,
                tags=args.tag,
                fetch_context=not bool(args.no_context),
            )
            if args.json:
                _print_json(
                    {
                        "package_dir": str(res.package_dir),
                        "document_id": res.manifest.document_id,
                        "round": res.round_number,
                        "created_package": res.created_package,
                        "current_tab": res.manifest.current_tab,
                    }
                )
            else:
                print(
                    f"Packed {res.manifest.document_id} -> {res.package_dir} "
                    f"(round={res.round_number:02d})"
                )
            return 0

        if args.command == "validate":
            v_res = validate_package(args.pkg_dir)
            if args.json:
                _print_json(
                    {
                        "ok": v_res.ok,
                        "package_dir": str(v_res.package_dir),
                        "errors": list(v_res.errors),
                        "warnings": list(v_res.warnings),
                    }
                )
            else:
                if v_res.ok:
                    print(f"OK: {v_res.package_dir} is valid")
                else:
                    print(f"INVALID: {v_res.package_dir}", file=sys.stderr)
                    for err in v_res.errors:
                        print(f"  ERROR: {err}", file=sys.stderr)
                for warn in v_res.warnings:
                    print(f"  WARN: {warn}")
            return 0 if v_res.ok else 1

        if args.command == "index":
            snap = rebuild_index(args.workspace)
            if args.json:
                _print_json(snap.to_json_dict())
            else:
                print(
                    f"Indexed {len(snap.entries)} package(s) -> "
                    f"{Path(args.workspace) / 'INDEX.json'} and INDEX.md"
                )
            return 0

        if args.command == "close":
            closing_text: str | None = None
            closing_file: Path | None = None
            if args.closing_file == "-":
                closing_text = sys.stdin.read()
            elif args.closing_file is not None:
                closing_file = Path(args.closing_file)

            c_res = close_package(
                args.pkg_dir,
                workspace_dir=args.workspace,
                verdict=args.verdict,
                closing_text=closing_text,
                closing_file=closing_file,
                kaban_url=args.kaban_url,
            )
            if args.json:
                _print_json(
                    {
                        "package_dir": str(c_res.package_dir),
                        "document_id": c_res.manifest.document_id,
                        "state": c_res.manifest.state,
                        "verdict": c_res.manifest.verdict,
                        "kaban_moved": c_res.kaban_moved,
                        "kaban_warning": c_res.kaban_warning,
                    }
                )
            else:
                print(
                    f"Closed {c_res.package_dir} (verdict={c_res.manifest.verdict}, "
                    f"kaban_moved={c_res.kaban_moved})"
                )
                if c_res.kaban_warning:
                    print(f"  WARN: {c_res.kaban_warning}", file=sys.stderr)
            return 0

        if args.command == "init-writing":
            pkg_dir, manifest, _, _ = init_writing_package(
                args.slug,
                title=args.title,
                workspace_dir=args.workspace,
                author=args.author,
                tags=args.tag,
                kaban_card_id=args.kaban_card,
                slack_permalink=args.slack_link,
            )
            if args.json:
                _print_json(
                    {
                        "package_dir": str(pkg_dir),
                        "document_id": manifest.document_id,
                        "kind": manifest.kind,
                        "state": manifest.state,
                    }
                )
            else:
                print(f"Initialized writing package: {pkg_dir} ({manifest.document_id})")
            return 0

        if args.command == "sync-merge":
            base_txt = Path(args.base).read_text(encoding="utf-8")
            local_txt = Path(args.local).read_text(encoding="utf-8")
            remote_txt = Path(args.remote).read_text(encoding="utf-8")
            m_res = merge_three_way(base_txt, local_txt, remote_txt)
            if args.out:
                Path(args.out).write_text(m_res.merged_markdown, encoding="utf-8")
            if args.patch_out:
                Path(args.patch_out).write_text(m_res.patch_markdown, encoding="utf-8")
            if args.json:
                _print_json(
                    {
                        "auto_merged": m_res.auto_merged,
                        "conflicts": m_res.conflicts,
                        "patch_count": len(m_res.patch_items),
                        "out": args.out,
                        "patch_out": args.patch_out,
                        "merged_markdown": m_res.merged_markdown if not args.out else None,
                        "patch_markdown": m_res.patch_markdown if not args.patch_out else None,
                    }
                )
            else:
                print(
                    f"3-way merge complete: auto_merged={m_res.auto_merged}, "
                    f"conflicts={m_res.conflicts}, patch_items={len(m_res.patch_items)}"
                )
                if not args.out:
                    print("\n--- MERGED MARKDOWN ---\n")
                    print(m_res.merged_markdown, end="")
                if not args.patch_out:
                    print("\n--- PATCH CHANGE LIST ---\n")
                    print(m_res.patch_markdown, end="")
            return 0

        if args.command == "doctor":
            report = run_doctor(workspace_dir=args.workspace)
            if args.json:
                _print_json(report.to_dict())
            else:
                print(format_doctor_report(report), end="")
            return 0 if report.ok else 1

    except (AdapterError, ContractError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    parser.error(f"unknown command: {args.command}")
    return 2
