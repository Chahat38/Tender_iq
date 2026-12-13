"""Run the on-demand analysis for one tender from the command line.

Examples (always point ``--db`` at a copy, never at production):

    python collector/analyze_tender.py --id 5064 --db /tmp/copy.db
    python collector/analyze_tender.py --id 5064 --db /tmp/copy.db --force
    python collector/analyze_tender.py --id 5064 --db /tmp/copy.db \
        --ask "What is the bid security?"

No files are written to the documents folder, and no row of the source
adapter is touched outside this tender's id.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from analysis import AnalysisSettings, analyze_opportunity, tender_chat  # noqa: E402
from storage import Storage, open_storage  # noqa: E402


def _print_documents(documents: list[dict]) -> None:
    if not documents:
        print("Documents: none found on the page")
        return
    print(f"Documents: {len(documents)}")
    for document in documents:
        label = document.get("label") or document.get("name") or document["url"]
        reason = document.get("status_reason")
        line = f"  [{document['status']}] {label} -> {document['url']}"
        if reason:
            line += f" ({reason})"
        print(line)
        if document.get("pages"):
            print(f"      pages read: {len(document['pages'])} ({document['name']})")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Analyze one tender on demand")
    parser.add_argument("--id", type=int, required=True, help="opportunity id")
    parser.add_argument(
        "--db",
        default="collector/tenderscout.db",
        help="SQLite database path (use a copy, not production)",
    )
    parser.add_argument(
        "--force", action="store_true", help="ignore a cached analysis"
    )
    parser.add_argument(
        "--ask", metavar="QUESTION", default=None, help="ask one question after analysis"
    )
    parser.add_argument(
        "--json", action="store_true", help="print the result as JSON"
    )
    parser.add_argument(
        "--no-ocr",
        action="store_true",
        help="skip the OCR fallback for scanned pages",
    )
    args = parser.parse_args(argv)

    settings = AnalysisSettings.from_env()
    storage = open_storage(args.db)
    if not isinstance(storage, Storage):
        import os

        if not os.environ.get("TENDERSCOUT_ANALYSIS_ENABLED"):
            print(
                "refusing: this is not a SQLite database and the analysis "
                "flag is off",
                file=sys.stderr,
            )
            storage.close()
            return 2

    try:
        print(f"Tender: {args.id}")
        result = analyze_opportunity(
            storage,
            args.id,
            settings=settings,
            force=args.force,
            use_ocr=not args.no_ocr,
        )
        if result.get("status") != "ready":
            print(f"Failed: {result.get('error')}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            print(f"Source page: {result.get('source_url')}")
            if result.get("cached"):
                print("Cached: same page and documents; model call skipped")
            _print_documents(result.get("documents") or [])
            print(f"Provider: {result.get('provider')} ({result.get('model')})")
            print(f"\nSummary: {result.get('summary')}")
            print("Fields:")
            for name, field in (result.get("fields") or {}).items():
                value = field.get("value")
                mark = field.get("status")
                evidence = ""
                if field.get("verified"):
                    evidence = (
                        f" [p.{field.get('page')} of {field.get('document')}]"
                    )
                print(f"  {name}: {value} ({mark}){evidence}")
            for note in result.get("notes") or []:
                print(f"  note: {note}")
        if args.ask:
            answer = tender_chat(storage, args.id, args.ask)
            print(f"\nQ: {args.ask}")
            print(f"A: {answer.get('answer')}")
            for citation in answer.get("citations") or []:
                print(
                    f"   citation: {citation['document']} p.{citation['page']}"
                    f" verified={citation.get('verified')}"
                )
        return 0
    finally:
        storage.close()


if __name__ == "__main__":
    raise SystemExit(main())
