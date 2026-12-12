"""Measure the subject classifier against labelled tenders.

Usage::

    python scripts/eval_sector.py labelled_sample_200.csv
    python scripts/eval_sector.py --demo

The CSV needs ``title`` and ``label`` columns (``description`` is
optional). ``--demo`` uses the 60-title table from the unit tests, which
is labelled by the developer, not by the product owner - it proves the
rules run, not that they meet the 95%/90% target.

Prints overall accuracy, per-industry precision/recall, the confusion
matrix, every false positive and every miss.
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "collector"))

from taxonomy import classify_sector  # noqa: E402

DEMO_ROWS: list[tuple[str, str]] = [
    ("Supply of laptop computers for district offices", "IT & Telecom"),
    ("Procurement of servers and storage arrays", "IT & Telecom"),
    ("Installation of network switches and routers", "IT & Telecom"),
    ("Enterprise resource planning software licences", "IT & Telecom"),
    ("Development of a web portal for complaints", "IT & Telecom"),
    ("Mobile app development for citizen services", "IT & Telecom"),
    ("CCTV and access control system for the campus", "IT & Telecom"),
    ("Fibre optic cable laying between offices", "IT & Telecom"),
    ("Cloud hosting and managed database services", "IT & Telecom"),
    ("Cybersecurity audit and penetration testing", "IT & Telecom"),
    ("Supply of desktop workstations and monitors", "IT & Telecom"),
    ("Annual maintenance of printers and scanners", "IT & Telecom"),
    ("Data centre cooling and rack infrastructure", "IT & Telecom"),
    ("Video conferencing equipment and installation", "IT & Telecom"),
    ("SMS gateway and bulk messaging platform", "IT & Telecom"),
    ("Website redesign and content management system", "IT & Telecom"),
    ("IT consultancy for digital transformation", "IT & Telecom"),
    ("Supply of uninterruptible power supply for the server room", "IT & Telecom"),
    ("Biometric attendance system with software", "IT & Telecom"),
    ("Geographic information system and dashboards", "IT & Telecom"),
    ("Provision of broadband internet service", "IT & Telecom"),
    ("Supply of satellite communication terminals", "IT & Telecom"),
    ("Network firewall and intrusion prevention", "IT & Telecom"),
    ("Digitisation of land records and data entry", "IT & Telecom"),
    ("Helpdesk and IT support services", "IT & Telecom"),
    ("Supply of tablets for field health workers", "IT & Telecom"),
    ("Software development for hospital records", "IT & Telecom"),
    ("Telecom exchange equipment upgrade", "IT & Telecom"),
    ("Procurement of computer hardware for schools", "IT & Telecom"),
    ("Electronic security system for the airport", "IT & Telecom"),
    ("Supply of vehicle tyres for the transport pool", "Transport & Vehicles"),
    ("Repair and maintenance of buses", "Transport & Vehicles"),
    ("Construction of a boundary wall", "Construction & Works"),
    ("Civil works for the new office building", "Construction & Works"),
    ("Road rehabilitation in the district", "Construction & Works"),
    ("Network of roads in the industrial area", "Construction & Works"),
    ("Supply of office furniture and chairs", "Office Supplies & Furniture"),
    ("Procurement of stationery and printing paper", "Office Supplies & Furniture"),
    ("Printer toner cartridges supply", "Office Supplies & Furniture"),
    ("Computer stationery and continuous paper", "Office Supplies & Furniture"),
    ("Supply of diesel generators", "Energy & Power"),
    ("Electrical works and street lights", "Energy & Power"),
    ("Solar power plant installation", "Energy & Power"),
    ("Supply of medicines for hospitals", "Health & Medical"),
    ("Laboratory equipment for the diagnostic centre", "Health & Medical"),
    ("Advocacy and communication campaign", "Media & Advertising"),
    ("Media buying and advertisement campaign", "Media & Advertising"),
    ("Irrigation canal lining", "Water & Sanitation"),
    ("Water supply scheme for the village", "Water & Sanitation"),
    ("Sewerage and drainage improvement", "Water & Sanitation"),
    ("Supply of school textbooks", "Education & Training"),
    ("Fertilizer and seed procurement", "Agriculture & Livestock"),
    ("Uniform cloth for police constables", "Textiles & Uniforms"),
    ("Catering services for the training centre", "Food & Catering"),
    ("Rental of office accommodation", "Real Estate & Facilities"),
    ("Insurance services for the fleet", "Financial Services"),
    ("Mining lease survey and geological study", "Mining & Minerals"),
    ("Hardware material for general maintenance", "Other"),
    ("Supply of ambulances", "Transport & Vehicles"),
    ("Wheat procurement for the food department", "Food & Catering"),
]


def load_rows(path: str) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    with open(path, newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            title = (row.get("title") or "").strip()
            label = (row.get("label") or "").strip()
            if title and label:
                rows.append((title, row.get("description") or "", label))
    return rows


def evaluate(rows: list[tuple[str, str, str]]) -> int:
    confusion: dict[str, Counter[str]] = defaultdict(Counter)
    false_positives: list[tuple[str, str, str]] = []
    misses: list[tuple[str, str, str]] = []
    correct = 0
    for title, description, expected in rows:
        predicted = classify_sector(
            title=title, description=description or None
        ).label
        confusion[expected][predicted] += 1
        if predicted == expected:
            correct += 1
        else:
            misses.append((title, expected, predicted))
            false_positives.append((title, predicted, expected))

    total = len(rows)
    print(f"Rows: {total}  correct: {correct}  accuracy: {correct / total:.1%}")
    print("\nPer industry (precision / recall / support):")
    labels = sorted(confusion)
    for label in labels:
        true_positive = confusion[label][label]
        predicted_total = sum(
            confusion[other][label] for other in confusion
        )
        support = sum(confusion[label].values())
        precision = true_positive / predicted_total if predicted_total else 0.0
        recall = true_positive / support if support else 0.0
        print(
            f"  {label:<38} {precision:6.1%}  {recall:6.1%}  {support:4d}"
        )

    print("\nConfusion matrix (rows = expected, columns = predicted):")
    predicted_labels = sorted({p for counter in confusion.values() for p in counter})
    print("  " + " " * 34 + "  ".join(f"{p[:10]:>10}" for p in predicted_labels))
    for expected in labels:
        cells = "  ".join(
            f"{confusion[expected][p]:>10}" for p in predicted_labels
        )
        print(f"  {expected:<34}{cells}")

    if misses:
        print("\nMisses and false positives:")
        for title, expected, predicted in misses:
            print(f"  expected {expected!r}, got {predicted!r}: {title}")
    else:
        print("\nNo misses.")
    return 0 if correct == total else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_path", nargs="?", help="labelled CSV file")
    parser.add_argument(
        "--demo",
        action="store_true",
        help="use the built-in 60-title developer-labelled table",
    )
    args = parser.parse_args(argv)
    if args.demo:
        rows = [(title, "", label) for title, label in DEMO_ROWS]
    elif args.csv_path:
        rows = load_rows(args.csv_path)
    else:
        parser.error("give a CSV path or --demo")
    if not rows:
        print("No labelled rows found.")
        return 2
    return evaluate(rows)


if __name__ == "__main__":
    raise SystemExit(main())
