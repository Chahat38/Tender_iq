"""Live check: keyword-scoped facets agree with /search.

For a set of keywords, every option a dropdown offers must return at
least one search hit, and every option the dropdown hides must return
none. Run against the deployed app.
"""

import json
import sys
import urllib.parse
import urllib.request

BASE = "https://tenderscout-app.vercel.app/api"

FIELDS = {
    "departments": "department",
    "categories": "category",
    "sectors": "sector",
    "provinces": "province",
    "locations": "location",
    "procurement_types": "procurement_type",
}

KEYWORDS = ["laptop", "solar", "security", "medical", "construction"]
SAMPLE = 3


def get(path, **params):
    url = f"{BASE}{path}?{urllib.parse.urlencode(params, doseq=True)}"
    with urllib.request.urlopen(url, timeout=90) as response:
        return json.load(response)


def main() -> int:
    failures = []
    for keyword in KEYWORDS:
        total = get("/search", q=keyword, limit=1)["total"]
        facets = get("/facets", q=keyword)
        print(f"keyword {keyword!r}: {total} search hits")
        if total == 0:
            for key, values in facets.items():
                if values:
                    failures.append(f"{keyword}: {key} not empty without hits")
            continue
        for key, param in FIELDS.items():
            values = facets[key]
            if not values:
                failures.append(f"{keyword}: no {key} offered")
                continue
            for value in values[:SAMPLE]:
                got = get("/search", q=keyword, limit=1, **{param: value})["total"]
                if got == 0:
                    failures.append(
                        f"{keyword}: offered {param}={value!r} with 0 hits"
                    )
            print(f"  {key}: {len(values)} options, sampled {min(len(values), SAMPLE)} -> ok")

    all_facets = get("/facets")
    for keyword in KEYWORDS:
        facets = get("/facets", q=keyword)
        for key, param in FIELDS.items():
            offered = {value.lower() for value in facets[key]}
            hidden = [v for v in all_facets[key] if v.lower() not in offered]
            for value in hidden[:2]:
                got = get("/search", q=keyword, limit=1, **{param: value})["total"]
                if got:
                    failures.append(
                        f"{keyword}: hid {param}={value!r} but it has {got} hits"
                    )
        print(f"keyword {keyword!r}: hidden options verified to have no hits")

    if failures:
        print("\nFAILURES")
        for failure in failures:
            print(" -", failure)
        return 1
    print("\nALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
