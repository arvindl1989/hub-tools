"""The email tracker shows everything still in the pipeline.

Reported: a specialist with nine tickets in her pipeline, one of which showed.
The tracker kept a list of the six states somebody could think of and dropped
the rest without a word, while the rest of the app names the three that are
finished and treats everything else as live. ServiceNow has more than six
states and does not promise the capitalisation either.

Needs no server: the page is served from disk with its data source stubbed,
so the test asserts on what the tracker renders from rows it was handed.

    python test_email_tracker_states.py
"""
import json
import pathlib
import re
import sys

from playwright.sync_api import sync_playwright

PAGE = pathlib.Path(__file__).resolve().parents[2] / "web" / "email" / "index.html"
html = PAGE.read_text()
ok, bad = 0, []


def check(name, cond, detail=""):
    global ok
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))
    if cond:
        ok += 1
    else:
        bad.append(name)


WHO = "Akshayaa Rajeswari AS"


def ticket(n, state, who=WHO):
    return {"Number": f"PC90{n:04d}", "Short description": f"email job {n}",
            "Requested by": "Someone", "Assigned to": who, "Team": "EEM",
            "Area": "EUR", "State": state, "Sub-Category": "Email – Local",
            "Created": "2026-11-02 09:00:00", "Preferred Live Date": "2026-11-20"}


# Her nine: one in a state the old list knew, eight in states it did not —
# including the same state in different capitalisation, which is the quietest
# way for a row to disappear.
PIPELINE = ["Work in progress", "Work In Progress", "Open ", "New", "Awaiting info",
            "Pending", "Scheduled", "In Review", "awaiting approval"]
# And work that genuinely should not be in a pipeline view.
FINISHED = ["Closed Completed", "Closed Rejected", "Confirmation Completed",
            "Cancelled", "Duplicate"]

ROWS = ([ticket(i, st) for i, st in enumerate(PIPELINE)]
        + [ticket(100 + i, st) for i, st in enumerate(FINISHED)]
        + [ticket(200 + i, "Work in progress", who="Someone Else") for i in range(3)])

with sync_playwright() as pw:
    b = pw.chromium.launch(executable_path="/opt/pw-browsers/chromium")
    page = b.new_page(viewport={"width": 1500, "height": 1000})
    errs = []
    page.on("pageerror", lambda e: errs.append(str(e)[:200]))
    page.on("dialog", lambda d: d.accept())
    page.route("https://fonts.googleapis.com/**", lambda r: r.abort())
    page.route("https://cdnjs.cloudflare.com/**", lambda r: r.abort())
    page.route("https://cdn.jsdelivr.net/**", lambda r: r.abort())
    # Whatever URL the page asks its Apps Script for, hand it these rows.
    page.route(re.compile(r"script\.google\.com|/exec|/api/tickets"),
               lambda route: route.fulfill(status=200, content_type="application/json",
                                           body=json.dumps(ROWS)))
    page.route("**/email/test.html", lambda route: route.fulfill(
        status=200, content_type="text/html", body=html))
    page.add_init_script("sessionStorage.setItem('aegis_auth','true')")
    page.goto("https://example.invalid/email/test.html", wait_until="domcontentloaded")
    page.wait_for_timeout(2500)

    loaded = page.evaluate("() => (typeof allTickets === 'undefined') ? null : allTickets.length")
    if loaded is None:
        # The page is a module, so drive it through the DOM instead.
        shown = page.locator(".trow, .ticket-row, [class*='trow']").count()
        print(f"   rendered rows: {shown}")
        check("every pipeline ticket is rendered, none dropped for its state",
              shown >= len(PIPELINE) + 3, f"{shown} rows for {len(PIPELINE) + 3} live tickets")
    else:
        print(f"   loaded {loaded} of {len(ROWS)} rows")
        check("every pipeline ticket survives the load",
              loaded == len(PIPELINE) + 3, f"{loaded} vs {len(PIPELINE) + 3}")

    body = page.inner_text("body")
    # Her nine, by ticket number, must all be on the page somewhere.
    missing = [f"PC90{i:04d}" for i in range(len(PIPELINE))
               if f"PC90{i:04d}" not in body]
    check("all nine of hers are on the page", not missing, f"missing {missing}")
    present_finished = [f"PC90{100 + i:04d}" for i in range(len(FINISHED))
                        if f"PC90{100 + i:04d}" in body]
    check("and the finished ones are not", not present_finished, str(present_finished))

    check("the page says what it left out, rather than dropping it silently",
          "not shown" in body, [l for l in body.splitlines() if "not shown" in l][:1])

    check("nothing threw", not errs, "; ".join(errs[:2]))
    page.screenshot(path="/tmp/email-tracker.png", full_page=True)
    b.close()

print(f"\n{ok} checks passed" + (f", {len(bad)} FAILED: {bad}" if bad else ""))
sys.exit(1 if bad else 0)
