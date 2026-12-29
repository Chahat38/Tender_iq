#!/usr/bin/env python3
"""Real-data RAG checks for World Bank notice evidence.

Runs the question set from the World Bank RAG requirements against stored
notices using the real chat provider. By default it copies the database to a
temporary file so the test chat history does not modify the source database.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from analysis.pipeline import tender_chat  # noqa: E402
from storage import Storage  # noqa: E402

QUESTIONS = [
    "What is this procurement about?",
    "Which organization is procuring it?",
    "What is the procurement method?",
    "What are the eligibility requirements?",
    "What is the submission deadline?",
    "What documents are available?",
    "Summarize the complete notice.",
]


def _pick_notices(storage: Storage) -> list[dict]:
    rows = storage.conn.execute(
        "SELECT id, external_id, title, deadline, source_url "
        "FROM opportunities WHERE source_name LIKE 'World Bank%' ORDER BY id"
    ).fetchall()
    with_deadline = next((r for r in rows if r["deadline"]), None)
    without_deadline = next((r for r in rows if not r["deadline"]), None)
    with_web = None
    for row in rows:
        chunks = storage.get_tender_document_chunks(int(row["id"]))
        if any(c.get("source_type") == "world_bank_web" for c in chunks):
            with_web = row
            break
    picked = []
    if with_deadline:
        picked.append(("with_deadline", dict(with_deadline)))
    if without_deadline:
        picked.append(("without_deadline", dict(without_deadline)))
    if with_web and (not without_deadline or with_web["id"] != without_deadline["id"]):
        picked.append(("with_web_evidence", dict(with_web)))
    return picked


def _ask(storage: Storage, opportunity_id: int, question: str) -> dict:
    result = tender_chat(
        storage,
        opportunity_id,
        question,
        user_id="real-rag-check",
    )
    answer = str(result.get("answer") or "")
    if "429 Too Many Requests" in answer:
        time.sleep(20)
        result = tender_chat(
            storage,
            opportunity_id,
            question,
            user_id="real-rag-check",
        )
    return result


def run(db_path: str, *, use_temp: bool = True, limit: int | None = None) -> dict:
    source = Path(db_path)
    temp_dir = None
    target = source
    if use_temp:
        temp_dir = tempfile.mkdtemp(prefix="wb-rag-")
        target = Path(temp_dir) / "test.db"
        shutil.copy2(source, target)
    storage = Storage(target, check_same_thread=False)
    report = {"db": str(source), "tested_db": str(target), "notices": []}
    try:
        picked = _pick_notices(storage)
        if limit is not None:
            picked = picked[:limit]
        for label, notice in picked:
            chunks = storage.get_tender_document_chunks(int(notice["id"]))
            entry = {
                "label": label,
                "opportunity_id": notice["id"],
                "external_id": notice["external_id"],
                "title": notice["title"],
                "deadline": notice["deadline"],
                "source_url": notice["source_url"],
                "chunks": len(chunks),
                "source_types": sorted(
                    {str(c.get("source_type")) for c in chunks}
                ),
                "attachments": len(storage.get_documents(int(notice["id"]))),
                "questions": [],
            }
            for question in QUESTIONS:
                result = _ask(storage, int(notice["id"]), question)
                time.sleep(3)
                citations = result.get("citations") or []
                entry["questions"].append(
                    {
                        "question": question,
                        "answer": result.get("answer"),
                        "provider": result.get("provider"),
                        "model": result.get("model"),
                        "verified_citations": sum(
                            1 for c in citations if c.get("verified")
                        ),
                        "citations": [
                            {
                                "document": c.get("document"),
                                "page": c.get("page"),
                                "source_url": c.get("source_url"),
                                "official_source_url": c.get(
                                    "official_source_url"
                                ),
                                "source_type": c.get("source_type"),
                                "field_name": c.get("field_name"),
                                "notice_reference": c.get(
                                    "notice_reference"
                                ),
                                "quote": c.get("quote"),
                                "verified": c.get("verified"),
                            }
                            for c in citations
                        ],
                    }
                )
            report["notices"].append(entry)
    finally:
        storage.close()
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)
    return report


def _summary(report: dict) -> dict:
    passed = 0
    total = 0
    for notice in report["notices"]:
        for item in notice["questions"]:
            total += 1
            ok = bool(item["verified_citations"]) and bool(
                item["answer"]
                and "Not found in accessible source documents."
                != item["answer"]
            )
            item["pass"] = ok
            if ok:
                passed += 1
    return {
        "notices_tested": len(report["notices"]),
        "questions_total": total,
        "questions_with_verified_evidence": passed,
        "all_passed": passed == total and total > 0,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="collector/demo/db.tenderscout")
    parser.add_argument("--in-place", action="store_true")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args()
    report = run(args.db, use_temp=not args.in_place, limit=args.limit)
    report["summary"] = _summary(report)
    print(json.dumps(report["summary"], indent=2))
    for notice in report["notices"]:
        print(
            f"\n[{notice['label']}] {notice['external_id']} "
            f"{notice['title'][:80]} deadline={notice['deadline']} "
            f"chunks={notice['chunks']} types={notice['source_types']}"
        )
        for item in notice["questions"]:
            print(
                f"  {'PASS' if item['pass'] else 'FAIL'} | "
                f"{item['question']} -> {str(item['answer'])[:160]}"
            )
            if item["citations"]:
                c = item["citations"][0]
                print(
                    f"         cite: {c.get('source_url')} "
                    f"verified={c.get('verified')} field={c.get('field_name')}"
                )
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    return 0 if report["summary"]["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
