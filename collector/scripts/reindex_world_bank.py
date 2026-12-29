#!/usr/bin/env python3
"""Idempotent RAG re-index for every stored World Bank notice.

Usage (from the repository root):

    python collector/scripts/reindex_world_bank.py \
        --db collector/demo/db.tenderscout

The script reads each notice's stored official API payload (``raw_content``),
normalizes its fields, chunks it with the shared RAG chunker, optionally reads
the official notice webpage content, embeds the chunks when an embedding
provider is configured, and replaces the notice's existing API/web chunks.
Repeated runs update the same rows and never create duplicate chunks.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from analysis.providers import embedding_settings_from_env  # noqa: E402
from analysis.world_bank import (  # noqa: E402
    SOURCE_TYPE_API,
    SOURCE_TYPE_WEB,
    backfill_notice_embeddings,
    index_world_bank_notice,
    world_bank_opportunity_ids,
)
from storage import Storage  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("reindex-world-bank")


def _notice_chunk_count(storage: Storage, opportunity_id: int) -> int:
    rows = storage.get_tender_document_chunks(opportunity_id)
    return sum(
        1
        for row in rows
        if row.get("source_type") in (SOURCE_TYPE_API, SOURCE_TYPE_WEB)
    )


def reindex(
    db_path: str,
    *,
    fetch_web: str = "auto",
    embed: bool = True,
    limit: int | None = None,
    notice_ids: list[int] | None = None,
    embed_workers: int = 4,
) -> dict:
    storage = Storage(db_path, check_same_thread=False)
    report = {
        "db": db_path,
        "notices_indexed": 0,
        "chunks_created": 0,
        "api_chunks": 0,
        "web_chunks": 0,
        "notices_with_usable_evidence": 0,
        "notices_with_web_evidence": 0,
        "notices_with_attachments": 0,
        "embedded_notices": 0,
        "embedding_model": None,
        "notices_with_deadline": 0,
        "notices_without_deadline": 0,
        "failed": [],
        "details": [],
    }
    try:
        ids = notice_ids or world_bank_opportunity_ids(storage)
        if limit is not None:
            ids = ids[: max(0, limit)]
        settings = embedding_settings_from_env() if embed else None
        if embed and settings is None:
            logger.warning(
                "No embedding provider configured; chunks are stored for BM25 retrieval"
            )
        # Store/replace chunks first; embeddings are added in one batched
        # pass below so 430 notices do not make 430 provider requests.
        for opportunity_id in ids:
            opportunity = storage.get_opportunity(opportunity_id)
            if opportunity is None:
                report["failed"].append(
                    {"opportunity_id": opportunity_id, "error": "not found"}
                )
                continue
            document_urls = [
                str(row.get("url"))
                for row in storage.get_documents(opportunity_id)
                if row.get("url")
            ]
            try:
                result = index_world_bank_notice(
                    storage,
                    opportunity,
                    embed=False,
                    embedding_settings=settings,
                    fetch_web=fetch_web,
                    existing_document_urls=document_urls,
                )
            except Exception as exc:  # noqa: BLE001 - report one notice failure
                logger.exception("failed to index opportunity %s", opportunity_id)
                report["failed"].append(
                    {
                        "opportunity_id": opportunity_id,
                        "error": f"{type(exc).__name__}: {exc}"[:300],
                    }
                )
                continue
            report["notices_indexed"] += 1
            report["chunks_created"] += int(result["chunks"])
            report["api_chunks"] += int(result["api_chunks"])
            report["web_chunks"] += int(result["web_chunks"])
            if result["has_api_evidence"] or result["has_web_evidence"]:
                report["notices_with_usable_evidence"] += 1
            if result["has_web_evidence"]:
                report["notices_with_web_evidence"] += 1
            if result["has_attachments"]:
                report["notices_with_attachments"] += 1
            if result["embedded"]:
                report["embedded_notices"] += 1
                report["embedding_model"] = result["embedding_model"]
            if result["deadline"] == (
                "Deadline not specified in the available official notice."
            ):
                report["notices_without_deadline"] += 1
            else:
                report["notices_with_deadline"] += 1
            report["details"].append(result)
        if embed and settings is not None:
            embedded = backfill_notice_embeddings(
                storage,
                opportunity_ids=ids,
                settings=settings,
                workers=embed_workers,
            )
            report["chunks_embedded"] = embedded["embedded"]
            report["embedding_failed_batches"] = embedded["failed_batches"]
            report["embedding_model"] = embedded["model"]
            if embedded["embedded"]:
                report["embedded_notices"] = len(
                    {
                        detail["opportunity_id"]
                        for detail in report["details"]
                        if detail["chunks"]
                    }
                )
        report["notice_chunks_in_db"] = sum(
            _notice_chunk_count(storage, opportunity_id)
            for opportunity_id in ids
        )
    finally:
        storage.close()
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        default="collector/demo/db.tenderscout",
        help="SQLite database path",
    )
    parser.add_argument(
        "--fetch-web",
        choices=("auto", "always", "never"),
        default="auto",
        help="Read the official webpage (always) or only when API text is thin",
    )
    parser.add_argument(
        "--no-embeddings", action="store_true", help="Store chunks without embeddings"
    )
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument(
        "--backfill-only",
        action="store_true",
        help="Only add missing embeddings to stored notice chunks",
    )
    parser.add_argument("--embed-workers", type=int, default=4)
    parser.add_argument(
        "--notice-id",
        action="append",
        type=int,
        default=None,
        help="Index only these opportunity ids (repeatable)",
    )
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args()
    fetch_mode: str | bool = args.fetch_web
    if args.fetch_web == "always":
        fetch_mode = True
    elif args.fetch_web == "never":
        fetch_mode = False
    if args.backfill_only:
        storage = Storage(args.db, check_same_thread=False)
        try:
            report = backfill_notice_embeddings(
                storage,
                opportunity_ids=args.notice_id,
                workers=args.embed_workers,
            )
        finally:
            storage.close()
        print(json.dumps(report, indent=2))
        return 0
    report = reindex(
        args.db,
        fetch_web=fetch_mode,
        embed=not args.no_embeddings,
        limit=args.limit,
        notice_ids=args.notice_id,
        embed_workers=args.embed_workers,
    )
    summary = {k: v for k, v in report.items() if k != "details"}
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
