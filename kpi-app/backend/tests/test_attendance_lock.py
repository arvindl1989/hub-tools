"""Closed periods on the attendance calendar.

December 2026 from the 18th is signed off and must not move. A lock that only
lives in the click handler is not a lock: a selection made before the period
closed, carried over from another month, or built by the repeat-weekly tool
never passes through that handler at all. So the test drives each write path
and asserts on what the page TRIED to write.

Needs no server. The page is served from disk with its Firebase imports
swapped for a recorder, so nothing here can reach the live shared database.

    python test_attendance_lock.py
"""
import pathlib
import re
import sys

from playwright.sync_api import sync_playwright

PAGE = pathlib.Path(__file__).resolve().parents[2] / "web" / "attendance" / "index.html"
html = PAGE.read_text()

stub = "/stub/firebase.js"
html = re.sub(r'from "https://www\.gstatic\.com/firebasejs/[^"]+"', f'from "{stub}"', html)
html = html.replace("window.location.replace('../login.html');", "void 0;")

STUB = """
export function initializeApp() { return {} }
export function getDatabase() { return {} }
export function ref(_db, path) { return { path } }
export function set(r, value) { (window.__writes ||= []).push([r.path, value]) }
export function remove(r) { (window.__writes ||= []).push([r.path, null]) }
export function push(r, value) { (window.__pushes ||= []).push([r.path, value]) }
export function onValue(r, cb) {
  const seed = (window.__seed || {})[r.path] || null
  cb({ val: () => seed, exists: () => !!seed, forEach: () => {} })
}
"""

LOCKED = [f"2026-12-{d:02d}" for d in range(18, 32)]
ok, failed = 0, []


def check(name, cond, detail=""):
    global ok
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))
    if cond:
        ok += 1
    else:
        failed.append(name)


def touched(page):
    """Every dated path the page tried to write or delete."""
    return [p for p, _ in page.evaluate("() => window.__writes || []")]


with sync_playwright() as p:
    b = p.chromium.launch(executable_path="/opt/pw-browsers/chromium")
    page = b.new_page(viewport={"width": 1400, "height": 1000})
    errs = []
    page.on("pageerror", lambda e: errs.append(str(e)[:200]))
    page.on("dialog", lambda d: d.accept())
    page.route("**/stub/firebase.js", lambda route: route.fulfill(
        status=200, content_type="application/javascript", body=STUB))
    page.route("https://fonts.googleapis.com/**", lambda r: r.abort())
    page.route("https://cdnjs.cloudflare.com/**", lambda r: r.abort())
    page.route("**/attendance/test.html", lambda route: route.fulfill(
        status=200, content_type="text/html", body=html))
    page.add_init_script("sessionStorage.setItem('aegis_auth','true')")
    # Something already recorded inside the closed period, so the test can
    # tell "refused to change it" from "there was nothing there".
    page.add_init_script("""window.__seed = {
      attendance: { '2026-12-21': { 'Ajith A': { status: 'wfh' } } },
      // Every closed period comes from the database now — nothing is in the
      // file. These are the two the calendar has to honour.
      lockedPeriods: {
        T1: { from: '2026-12-01', to: '2026-12-04', why: 'first week signed off' },
        T2: { from: '2026-12-18', to: '2026-12-31', why: 'December 2026 closed' }
      }
    }""")
    page.goto("https://example.invalid/attendance/test.html",
              wait_until="domcontentloaded")
    page.wait_for_timeout(1400)
    check("the page came up", page.locator("#calendar-grid").count() == 1)

    print("\nDecember 2026, as it renders")
    page.click("#nextMonth") if False else None
    page.evaluate("""() => {
      document.getElementById('monthYearDisplay');
    }""")
    # Walk the month picker to December 2026 rather than poking at the
    # module's variables, which are not on window.
    for _ in range(36):
        label = page.inner_text("#monthYearDisplay")
        if label.strip() == "December 2026":
            break
        page.click("#nextMonth" if "2026" not in label or "December" not in label else "#prevMonth")
        page.wait_for_timeout(60)
    page.wait_for_timeout(500)
    check("the calendar is on December 2026",
          page.inner_text("#monthYearDisplay").strip() == "December 2026",
          page.inner_text("#monthYearDisplay"))

    locked = page.locator(".locked-cell")
    nums = sorted(int(locked.nth(i).locator(".date-num").inner_text())
                  for i in range(locked.count()))
    print(f"   locked days: {nums}")
    # Every day in the span, weekends and Christmas included: they were
    # uneditable already, but the fortnight has to read as one closed block.
    check("the 18th to the 31st are all marked closed",
          set(range(18, 32)) <= set(nums), str(nums))
    check("each one says why",
          "cannot be edited" in (locked.first.get_attribute("title") or ""),
          locked.first.get_attribute("title"))
    check("a locked day still shows who was where",
          locked.nth(3).locator(".status-row").count() > 0)

    print("\nClicking one does nothing")
    page.evaluate("() => { window.__writes = [] }")
    locked.nth(3).click(force=True)
    page.wait_for_timeout(300)
    check("no day is selected", page.locator(".day-cell.selected").count() == 0)
    check("and nothing was written", touched(page) == [], str(touched(page)))

    print("\nAn open day in the same month still works")
    # A working day, not merely an unlocked one. Weekends carry no class of
    # their own, so :not(.locked-cell) alone picks up the 5th — a Saturday,
    # which takes no click because it never had one.
    open_cell = page.locator(".day-cell.day:not(.locked-cell):not(.holiday-cell)").filter(
        has=page.locator(".status-rows")).first
    print("   first open working day:", open_cell.inner_text().split(chr(10))[0])
    open_cell.click()
    page.wait_for_timeout(300)
    check("it selects", page.locator(".day-cell.selected").count() == 1)
    page.select_option("#employeeSelect", "Ajith A")
    page.select_option("#statusSelect", "wfh")
    page.evaluate("() => { window.__writes = [] }")
    page.click("#applyStatusBtn")
    page.wait_for_timeout(400)
    wrote = touched(page)
    check("and applying a status writes it", any("attendance/2026-12-" in w for w in wrote),
          str(wrote[:2]))
    check("to an open day, not a closed one",
          not any(any(d in w for d in LOCKED) for w in wrote), str(wrote))

    print("\nThe repeat tool skips the closed days")
    page.click("#toggleRepeatBtn")
    page.wait_for_timeout(300)
    page.click("#repeatModeRange")
    page.wait_for_timeout(200)
    page.fill("#repeatFrom", "2026-12-01")
    page.fill("#repeatTo", "2026-12-31")
    for label in ("Mon", "Tue", "Wed", "Thu", "Fri"):
        page.click(f"#repeatDays button:text-is('{label}')")
    page.wait_for_timeout(400)
    page.evaluate("() => { window.__writes = [] }")
    page.click("#repeatApplyBtn")
    page.wait_for_timeout(600)
    wrote = touched(page)
    hit_locked = [w for w in wrote if any(d in w for d in LOCKED)]
    print(f"   wrote {len(wrote)} days, {len(hit_locked)} of them closed")
    check("it wrote the open half of the month", len(wrote) > 0, str(len(wrote)))
    check("and not one closed day", hit_locked == [], str(hit_locked))

    print("\nA period closed from the panel is honoured like the built-in one")
    first_week = sorted(n for n in nums if n <= 4)
    check("its days are locked too", first_week == [1, 2, 3, 4], str(first_week))
    # Clear what the previous step selected, or "nothing is selected" is
    # measuring that step rather than this one.
    page.click("#clearBtn")
    page.wait_for_timeout(300)
    second = page.locator(".locked-cell").filter(
        has=page.locator(".date-num", has_text="2")).first
    page.evaluate("() => { window.__writes = [] }")
    second.click(force=True)
    page.wait_for_timeout(400)
    check("and clicking one still does nothing",
          page.locator(".day-cell.selected").count() == 0 and touched(page) == [],
          f"{page.locator('.day-cell.selected').count()} selected, {touched(page)}")

    print("\nThe panel is behind the password")
    page.click("#toggleLockBtn")
    page.wait_for_timeout(400)
    check("it asks before it opens",
          page.is_visible("#lockGate") and not page.is_visible("#lockEditor"))

    page.fill("#lockPassword", "nope")
    page.click("#lockUnlockBtn")
    page.wait_for_timeout(300)
    check("a wrong password opens nothing",
          not page.is_visible("#lockEditor")
          and "Not that one" in page.inner_text("#lockGateMsg"),
          page.inner_text("#lockGateMsg"))

    page.fill("#lockPassword", "Whiteshadows")
    page.click("#lockUnlockBtn")
    page.wait_for_timeout(500)
    check("the right one does", page.is_visible("#lockEditor"))
    listed = page.inner_text("#lockList")
    check("both closed periods are listed", "2026-12-18" in listed and "2026-12-01" in listed,
          listed.replace("\n", " | ")[:110])
    check("and every one of them can be reopened, none being fixed in the file",
          page.locator("#lockList [data-unlock]").count() == 2,
          str(page.locator("#lockList [data-unlock]").count()))
    check("so nothing reads as built in", "built in" not in listed, listed[:90])

    print("\nClosing another period")
    page.evaluate("() => { window.__writes = [] }")
    page.fill("#lockFrom", "2026-11-24")
    page.fill("#lockTo", "2026-11-28")
    page.fill("#lockWhy", "November signed off")
    page.click("#lockAddBtn")
    page.wait_for_timeout(900)
    wrote = touched(page)
    check("it is written where everyone reads it, not to this browser",
          any(w.startswith("lockedPeriods/") for w in wrote), str(wrote))
    written = page.evaluate("() => (window.__writes || []).filter(w => "
                            "String(w[0]).startsWith('lockedPeriods/')).map(w => w[1])")
    check("with the dates and the reason it was given",
          written and written[0]["from"] == "2026-11-24"
          and written[0]["to"] == "2026-11-28"
          and "November" in written[0]["why"], str(written))
    check("and the activity log says who closed what",
          any("Locked 2026-11-24" in (v.get("details") or "")
              for _, v in page.evaluate("() => window.__pushes || []")),
          str(page.evaluate("() => (window.__pushes || []).map(p => p[1].details)")[-1:]))

    print("\nWith nothing closed — the state this ships in")
    # A second page, seeded with no periods at all. This is what the calendar
    # looks like the moment the built-in fortnight comes out, and it is the
    # one state a lock feature must not get wrong: everything open, and the
    # panel saying so rather than looking broken.
    fresh = b.new_page(viewport={"width": 1400, "height": 1000})
    fresh.on("dialog", lambda d: d.accept())
    fresh.route("**/stub/firebase.js", lambda route: route.fulfill(
        status=200, content_type="application/javascript", body=STUB))
    fresh.route("https://fonts.googleapis.com/**", lambda r: r.abort())
    fresh.route("https://cdnjs.cloudflare.com/**", lambda r: r.abort())
    fresh.route("**/attendance/test.html", lambda route: route.fulfill(
        status=200, content_type="text/html", body=html))
    fresh.add_init_script("sessionStorage.setItem('aegis_auth','true')")
    fresh.goto("https://example.invalid/attendance/test.html",
               wait_until="domcontentloaded")
    fresh.wait_for_timeout(1400)
    for _ in range(36):
        if fresh.inner_text("#monthYearDisplay").strip() == "December 2026":
            break
        fresh.click("#nextMonth")
        fresh.wait_for_timeout(60)
    fresh.wait_for_timeout(400)
    check("December 2026 is entirely open", fresh.locator(".locked-cell").count() == 0,
          str(fresh.locator(".locked-cell").count()))
    fresh.click("#toggleLockBtn")
    fresh.fill("#lockPassword", "Whiteshadows")
    fresh.click("#lockUnlockBtn")
    fresh.wait_for_timeout(500)
    check("and the panel says so rather than showing an empty box",
          "None yet" in fresh.inner_text("#lockList"), fresh.inner_text("#lockList")[:70])
    fresh.close()

    check("nothing threw", not errs, "; ".join(errs[:2]))
    page.screenshot(path="/tmp/attendance-lock.png", full_page=True)
    b.close()

print(f"\n{ok} checks passed" + (f", {len(failed)} FAILED: {failed}" if failed else ""))
sys.exit(1 if failed else 0)
