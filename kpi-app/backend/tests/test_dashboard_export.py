"""The Dashboard's period, as a workbook.

The thing worth holding still is that the file covers exactly what the page
covers. An export that quietly spans something else is worse than none,
because somebody will put it in a deck — so the checks are that the filters
and the dates reach every sheet, and that created and closed stay apart.

    python test_dashboard_export.py        # expects the app on :8822
"""
import io
import json
import pathlib
import sys
import urllib.parse
import urllib.request

import openpyxl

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
sid = json.loads(urllib.request.urlopen(urllib.request.Request(
    f"{BASE}/api/upload-json", data=json.dumps({"rows": rows}).encode(),
    headers={"Content-Type": "application/json"})).read())["session_id"]


def book(**params):
    q = urllib.parse.urlencode({k: v for k, v in params.items() if v})
    raw = urllib.request.urlopen(
        f"{BASE}/api/sessions/{sid}/dashboard-export?{q}", timeout=180).read()
    return openpyxl.load_workbook(io.BytesIO(raw), read_only=True), len(raw)


def table(wb, name):
    it = wb[name].iter_rows(values_only=True)
    hdr = list(next(it))
    return hdr, [dict(zip(hdr, r)) for r in it if any(v is not None for v in r)]


def summary(wb):
    return {r[0]: r[1] for r in wb["Summary"].iter_rows(values_only=True) if r[0]}


SHEETS = ["Summary", "By area", "By frontline", "By service", "By specialist",
          "By requester", "By state", "By month", "By week", "Frontline x service",
          "Specialist x service", "SLA", "Turnaround", "Ageing of open work",
          "Estimated effort", "Tickets"]

print("A period")
wb, size = book(date_from="2026-01-01", date_to="2026-06-30")
s = summary(wb)
print(f"   {size} bytes · created {s['Requests created in period']}, "
      f"closed {s['Requests closed in period']}")
check("every sheet is there", wb.sheetnames == SHEETS, str(wb.sheetnames))
check("the period is stated on the file itself",
      s["Period"] == "2026-01-01 to 2026-06-30", str(s["Period"]))
check("and when it was built, so nobody quotes a stale one", "Built" in s)

print("\nCreated and closed are counted apart, never added")
# A ticket raised inside the window and closed after it is one of each. One
# "requests" column would hide which, so there are two.
_, areas = table(wb, "By area")
check("the created column adds to the headline",
      sum(a["Created"] for a in areas) == s["Requests created in period"],
      f"{sum(a['Created'] for a in areas)} vs {s['Requests created in period']}")
check("and the closed column adds to its own",
      sum(a["Closed in period"] for a in areas) == s["Requests closed in period"],
      f"{sum(a['Closed in period'] for a in areas)} vs {s['Requests closed in period']}")
check("they are not the same number", s["Requests created in period"]
      != s["Requests closed in period"],
      f"{s['Requests created in period']} / {s['Requests closed in period']}")
check("net change is one less the other",
      s["Net change"] == s["Requests created in period"] - s["Requests closed in period"],
      str(s["Net change"]))

print("\nEvery breakdown covers the same tickets")
for name, key in (("By frontline", "Frontline"), ("By service", "Service"),
                  ("By specialist", "Specialist"), ("By requester", "Requester")):
    _, t = table(wb, name)
    total = sum(r["Created"] for r in t)
    check(f"{name} adds up", total == s["Requests created in period"],
          f"{total} vs {s['Requests created in period']}")

print("\nThe dates and the filters reach the file")
narrow, _ = book(date_from="2026-01-01", date_to="2026-03-31")
wide, _ = book(date_from="2026-01-01", date_to="2026-12-31")
check("a shorter period carries fewer requests",
      summary(narrow)["Requests created in period"]
      < summary(wide)["Requests created in period"],
      f"{summary(narrow)['Requests created in period']} < "
      f"{summary(wide)['Requests created in period']}")

one, _ = book(date_from="2026-01-01", date_to="2026-12-31", area="EUR")
_, one_areas = table(one, "By area")
check("an area filter reaches every sheet, not just the summary",
      [a["Area"] for a in one_areas] == ["EUR"], str([a["Area"] for a in one_areas]))
check("and is written down on the summary, so the file says what it covers",
      "EUR" in str(summary(one)["Filters applied"]), str(summary(one)["Filters applied"]))
_, one_tickets = table(one, "Tickets")
check("down to the ticket list", {t["Area"] for t in one_tickets} == {"EUR"},
      str({t["Area"] for t in one_tickets}))

print("\nA period with nothing in it")
# An ordinary thing for somebody to pick, and it used to take the whole export
# down with a KeyError on a column that was never created.
empty, _ = book(date_from="2020-01-01", date_to="2020-01-31")
check("it still builds", empty.sheetnames == SHEETS, str(len(empty.sheetnames)))
check("and says nothing happened rather than reading as nought activity",
      summary(empty)["Requests created in period"] == 0,
      str(summary(empty)["Requests created in period"]))
headerless = [n for n in empty.sheetnames
              if empty[n].max_column <= 1 and empty[n].max_row <= 1]
check("no sheet opens blank, without even its headers", not headerless, str(headerless))

print("\nThe sheets that answer something the breakdowns do not")
_, sla = table(wb, "SLA")
check("SLA is per service, with what was met and what was not",
      sla and all({"With an SLA", "Met", "Breached", "Met %"} <= set(r) for r in sla),
      str(sla[:1]))
check("met and breached account for everything with an SLA",
      all(r["Met"] + r["Breached"] == r["With an SLA"] for r in sla))
_, ageing = table(wb, "Ageing of open work")
check("the ageing bands are always listed, zero-filled",
      [r["Age"] for r in ageing] == ["0–7 days", "8–30 days", "31–90 days", "Over 90 days"],
      str([r["Age"] for r in ageing]))
_, effort = table(wb, "Estimated effort")
check("effort is given per service and per specialist",
      {r["Grouped by"] for r in effort} == {"Service", "Specialist"},
      str({r["Grouped by"] for r in effort}))
check("and days are hours over an eight-hour day",
      all(abs(r["Estimated days"] - r["Estimated hours"] / 8) < 0.1 for r in effort))

print("\nNo dates at all means everything")
every, _ = book()
check("the whole estate comes through",
      summary(every)["Requests created in period"] == len(rows),
      f"{summary(every)['Requests created in period']} vs {len(rows)}")
_, all_tickets = table(every, "Tickets")
check("and the ticket list is the estate", len(all_tickets) == len(rows),
      f"{len(all_tickets)} vs {len(rows)}")

print(f"\n{ok} checks passed" + (f", {len(bad)} FAILED: {bad}" if bad else ""))
sys.exit(1 if bad else 0)
