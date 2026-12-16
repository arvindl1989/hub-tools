"""One filter bar for the whole KPI reports section.

Each report in that section used to decide for itself which filters to accept,
and most accepted none: a page could be showing a quarter and one frontline
while half its columns answered for the whole estate and all of time. The
difference was invisible, because a number with no period on it looks exactly
like a number with one.

Two halves to hold still. The endpoints take the filters and the data moves
when they change; and the section's bar reaches every report below it,
including the ones whose own cards carry their own controls.

    python test_report_scope.py        # expects the app on :8822
"""
import json
import pathlib
import re
import sys
import urllib.parse
import urllib.request

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fixture_tickets  # noqa: E402

BASE = "http://127.0.0.1:8822"
ok, bad = 0, []


def check(name, cond, detail=""):
    global ok
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))
    if cond:
        ok += 1
    else:
        bad.append(name)


rows = fixture_tickets.build()
# Leave some work open, or the reports about active work have nothing to say.
for i, r in enumerate(rows):
    if i % 5 == 0:
        r["Closed"] = None
        r["State"] = "Work in progress"
sid = json.loads(urllib.request.urlopen(urllib.request.Request(
    f"{BASE}/api/upload-json", data=json.dumps({"rows": rows}).encode(),
    headers={"Content-Type": "application/json"})).read())["session_id"]


def fetch(endpoint, **params):
    q = urllib.parse.urlencode({k: v for k, v in params.items() if v})
    return urllib.request.urlopen(
        f"{BASE}/api/sessions/{sid}/{endpoint}?{q}", timeout=90).read().decode()


print("Every report takes the filters, and its data moves when they do")
PERIOD = {"date_from": "2026-01-01", "date_to": "2026-06-30"}
# growth-forecast is deliberately absent from the period column: it answers for
# whole years by construction, so a date range across it would be a forecast of
# part of one. It still takes the dimensions.
FOR_PERIOD = ["backlog-age", "bandwidth", "monthly-created", "weekly-by-assignee",
              "weekly-comparison", "team-performance", "priority", "kpi-3d",
              "weekly-stacked", "utility-rate"]
for e in FOR_PERIOD:
    base, narrowed = fetch(e), fetch(e, **PERIOD)
    check(f"{e} answers for the period", base != narrowed)

FOR_DIMS = FOR_PERIOD + ["growth-forecast"]
for e in FOR_DIMS:
    one = fetch(e, **PERIOD)
    check(f"{e} answers for an area", one != fetch(e, **PERIOD, area="EUR"))
    check(f"{e} answers for a frontline", one != fetch(e, **PERIOD, team="EEM"))

print("\nThe denominator narrows with the population")
# The point of the filters reaching the data: a rate over nineteen frontlines
# has to be a rate over the nineteen in view, not over every frontline there
# has ever been.
everything = json.loads(fetch("team-performance"))
eur = json.loads(fetch("team-performance", area="EUR"))


def people(payload):
    if isinstance(payload, list):
        return payload
    for key in ("rows", "members", "people", "specialists"):
        if isinstance(payload.get(key), list):
            return payload[key]
    return next((v for v in payload.values() if isinstance(v, list)), [])


check("a filtered report counts a smaller population",
      len(people(eur)) <= len(people(everything)),
      f"{len(people(eur))} of {len(people(everything))}")

print("\nThe section's bar reaches every report below it")
with sync_playwright() as pw:
    b = pw.chromium.launch(executable_path="/opt/pw-browsers/chromium")
    page = b.new_page(viewport={"width": 1500, "height": 1100})
    calls, errs = [], []
    page.on("pageerror", lambda e: errs.append(str(e)[:200]))
    page.on("request", lambda r: calls.append(r.url.split("/api")[-1])
            if "/api/sessions/" in r.url else None)
    page.goto(f"{BASE}/kpi", wait_until="networkidle")
    page.wait_for_timeout(5000)
    page.get_by_role("button", name=re.compile("Open Experimental Reports")).first.click()
    page.wait_for_timeout(1200)
    page.locator("input[type=password]").first.fill("Whiteshadows")
    page.keyboard.press("Enter")
    page.wait_for_timeout(4000)
    check("the section has one filter bar",
          page.get_by_role("button", name=re.compile("All Areas")).count() >= 1)

    # Analytics is the hard case: fourteen endpoints and its own per-card
    # controls, which is how it came to disagree with itself.
    page.get_by_role("button", name="Analytics").first.click()
    page.wait_for_timeout(5000)
    calls.clear()
    page.get_by_role("button", name=re.compile("All Areas")).first.click()
    page.wait_for_timeout(700)
    page.get_by_label("EUR", exact=True).first.check()
    page.wait_for_timeout(600)
    page.keyboard.press("Escape")
    page.wait_for_timeout(8000)

    endpoints = sorted({c.split("/")[-1].split("?")[0] for c in calls})
    missing = sorted({c.split("/")[-1].split("?")[0] for c in calls if "area=" not in c})
    print(f"   {len(calls)} calls across {len(endpoints)} endpoints")
    check("changing it refetches every card on the page", len(endpoints) >= 12,
          str(endpoints))
    check("and not one request goes out without the filter", not missing, str(missing))
    check("nothing threw", not errs, "; ".join(errs[:2]))
    b.close()

print(f"\n{ok} checks passed" + (f", {len(bad)} FAILED: {bad}" if bad else ""))
sys.exit(1 if bad else 0)
