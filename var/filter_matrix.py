"""Exhaustive read-only filter matrix against a running TenderScout API.

Checks that every filter the UI offers narrows rows correctly, that
combinations are subsets, and that each cascading facet option has at
least one matching tender. Exits non-zero on the first failure.
"""

import json
import sys
import urllib.parse
import urllib.request
from datetime import datetime

BASE = "http://127.0.0.1:8017"


def get(path, params=None):
    query = ""
    if params:
        pairs = []
        for key, value in params:
            if isinstance(value, bool):
                value = "true" if value else "false"
            pairs.append((key, str(value)))
        query = "?" + urllib.parse.urlencode(pairs)
    with urllib.request.urlopen(BASE + path + query) as response:
        return json.load(response)


def rows(**kwargs):
    pairs = [(key, value) for key, value in kwargs.items() if value is not None]
    page = get("/opportunities", pairs + [("limit", 100)])
    return page


failures = []


def check(name, condition, detail=""):
    status = "ok" if condition else "FAIL"
    print(f"  [{status}] {name}" + (f" — {detail}" if detail and not condition else ""))
    if not condition:
        failures.append(name)


baseline = rows()
base_total = baseline["total"]
print(f"baseline live total = {base_total}")
check("baseline has rows", base_total > 0)

# --- one filter at a time, row-level --------------------------------
province = "Punjab"
page = rows(province=province)
check(
    f"province={province}",
    page["total"] > 0
    and all((r["province"] or "").lower() == province.lower() for r in page["opportunities"]),
    f"total={page['total']}",
)
check("province narrows", page["total"] < base_total, f"{page['total']} < {base_total}")

sector = "it & telecom"
page = rows(sector=sector)
check(
    f"sector={sector}",
    page["total"] > 0
    and all((r["sector"] or "").lower() == sector for r in page["opportunities"]),
    f"total={page['total']}",
)

category = "equipment & it infrastructure"
page = rows(category=category)
check(
    f"category={category}",
    page["total"] > 0
    and all((r["category"] or "").lower() == category for r in page["opportunities"]),
    f"total={page['total']}",
)

department = "information technology"
page = rows(department=department)
check(
    f"department={department}",
    page["total"] >= 1
    and all((r["department"] or "").lower() == department for r in page["opportunities"]),
    f"total={page['total']}",
)

page = rows(procurement_type="goods")
check(
    "procurement_type=goods",
    page["total"] > 0
    and all((r["procurement_type"] or "").lower() == "goods" for r in page["opportunities"]),
    f"total={page['total']}",
)

page = rows(location="Lahore")
check(
    "location=Lahore",
    page["total"] > 0
    and all(
        "lahore"
        in " ".join(
            filter(
                None,
                [
                    r["location"],
                    r["organization"],
                    r["title"],
                    r["description"],
                ],
            )
        ).lower()
        for r in page["opportunities"]
    ),
    f"total={page['total']}",
)

# --- sources ---------------------------------------------------------
sources = get("/sources")
check("13 sources listed", len(sources) == 13, f"got {len(sources)}")
check(
    "every source reports source_kind",
    all(s.get("source_kind") in ("government", "corporate") for s in sources),
    str([(s["name"], s.get("source_kind")) for s in sources if not s.get("source_kind")]),
)
ppra = next(s for s in sources if s["name"] == "PPRA EPMS")
page = rows(source_id=ppra["id"])
check(
    f"source_id={ppra['id']} (PPRA EPMS)",
    page["total"] > 0
    and all(r["source_id"] == ppra["id"] for r in page["opportunities"]),
    f"total={page['total']}",
)

# repeated source_id: two ids -> union of both single-id totals
other = sources[1]
single_a = rows(source_id=ppra["id"])["total"]
single_b = rows(source_id=other["id"])["total"]
pair = get(
    "/opportunities",
    [("source_id", ppra["id"]), ("source_id", other["id"]), ("limit", 100)],
)
check(
    "repeated source_id unions two portals",
    pair["total"] >= max(single_a, single_b)
    and all(r["source_id"] in (ppra["id"], other["id"]) for r in pair["opportunities"]),
    f"pair={pair['total']} a={single_a} b={single_b}",
)

# kind filter
corporate_ids = {s["id"] for s in sources if s["source_kind"] == "corporate"}
page = rows(source_kind="government")
check(
    "source_kind=government excludes corporate",
    page["total"] > 0
    and all(r["source_id"] not in corporate_ids for r in page["opportunities"]),
    f"total={page['total']}",
)
page = rows(source_kind="corporate")
check(
    "source_kind=corporate only corporate",
    all(r["source_id"] in corporate_ids for r in page["opportunities"]),
    f"total={page['total']}",
)

# source_id + kind that disagree -> empty, never "ignore the filter"
pia = next(s for s in sources if s["name"] == "PIA Tenders")
page = rows(source_id=pia["id"], source_kind="government")
check("source_id=corporate + kind=government is empty", page["total"] == 0, str(page["total"]))
page = rows(source_id=ppra["id"], source_kind="government")
check("source_id=government + kind=government keeps rows", page["total"] > 0, str(page["total"]))

# --- deadline window ------------------------------------------------
page = rows(deadline_from="2026-12-01", deadline_to="2027-06-30")
check(
    "deadline window",
    page["total"] > 0
    and all(
        r["deadline"] is not None and "2026-12-01" <= r["deadline"][:10] <= "2027-06-30"
        for r in page["opportunities"]
    ),
    f"total={page['total']}",
)
page = rows(deadline_from="2027-01-01", deadline_to="2027-12-31")
check(
    "deadline window 2027",
    all(r["deadline"] and "2027-01-01" <= r["deadline"][:10] <= "2027-12-31" for r in page["opportunities"]),
    f"total={page['total']}",
)

# --- sort -----------------------------------------------------------
closing = rows(sort="closing")
deadlines = [r["deadline"] for r in closing["opportunities"]]
dated = [d for d in deadlines if d]
check(
    "sort=closing is ascending with undated last",
    dated == sorted(dated) and all(d is None for d in deadlines[len(dated):]),
    str(deadlines[:5]),
)

# --- mirrors --------------------------------------------------------
plain = rows()
mirrors = rows(include_duplicates=True)
check(
    "include_duplicates widens (or equals) the list",
    mirrors["total"] >= plain["total"],
    f"{mirrors['total']} vs {plain['total']}",
)

# --- combinations are subsets --------------------------------------
combo = rows(province="Punjab", sector=sector, procurement_type="goods")
single_prov = rows(province="Punjab")["total"]
single_sec = rows(sector=sector)["total"]
single_type = rows(procurement_type="goods")["total"]
check(
    "combo total <= each single filter",
    combo["total"] <= min(single_prov, single_sec, single_type),
    f"combo={combo['total']} prov={single_prov} sec={single_sec} type={single_type}",
)
check(
    "combo rows satisfy every filter",
    all(
        (r["province"] or "").lower() == "punjab"
        and (r["sector"] or "").lower() == sector
        and (r["procurement_type"] or "").lower() == "goods"
        for r in combo["opportunities"]
    ),
)
check("combo has rows", combo["total"] > 0, str(combo["total"]))

combo2 = rows(province="Punjab", location="Lahore", sector=sector)
check(
    "province + city + sector rows satisfy all three",
    all(
        (r["province"] or "").lower() == "punjab"
        and "lahore"
        in " ".join(filter(None, [r["location"], r["organization"], r["title"], r["description"]])).lower()
        and (r["sector"] or "").lower() == sector
        for r in combo2["opportunities"]
    ),
    f"total={combo2['total']}",
)

# --- cascading facets: every offered option has a row --------------
facets = get("/facets", [("province", "Punjab")])
check("facets narrow provinces with a province active", "Punjab" in facets["provinces"], str(facets["provinces"]))
for value in facets["categories"]:
    sub = get("/opportunities", [("province", "Punjab"), ("category", value), ("limit", 1)])
    if sub["total"] == 0:
        check(f"facet category '{value}' has rows", False, "0 rows")
check("every offered category has rows under province=Punjab", not any(f.startswith("facet category") for f in failures))

facets = get("/facets", [("source_kind", "government")])
for value in facets["departments"]:
    sub = get(
        "/opportunities",
        [("source_kind", "government"), ("department", value), ("limit", 1)],
    )
    if sub["total"] == 0:
        check(f"facet department '{value}' has rows", False, "0 rows")

facets = get("/facets", [("source_id", ppra["id"])])
check("facets accept source_id", isinstance(facets["categories"], list))

# every category offered for a combo must yield a row with that combo
facets = get("/facets", [("province", "Punjab"), ("procurement_type", "goods")])
for value in facets["categories"]:
    sub = get(
        "/opportunities",
        [("province", "Punjab"), ("procurement_type", "goods"), ("category", value), ("limit", 1)],
    )
    if sub["total"] == 0:
        check(f"combo facet category '{value}' has rows", False, "0 rows")

print()
if failures:
    print(f"FAILED ({len(failures)}): {failures}")
    sys.exit(1)
print("ALL FILTER MATRIX CHECKS PASSED")
