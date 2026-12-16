"""A reach question cannot be asked of a population narrowed to the answer.

Filtering to WCM left only WCM users in the denominator, so WCM's reach read
100% and every breakdown row collapsed to 100% too — the service list was taken
from the filtered rows and had one service in it. These check that the reach and
utility figures are identical with and without a service filter, while the
volume figures still respond to it.
"""
import json
import pathlib
import sys
import urllib.parse
import urllib.request

# The fixture lives beside this file. It used to be loaded from a
# scratch directory outside the repo, which worked until the container
# was recycled and took it with it.
sys.path.insert(0, str(pathlib.Path(__file__).parent))
import fixture_tickets as ua_fixture  # noqa: E402

BASE = "http://127.0.0.1:8822"
WCM = "Website Content Management"

rows = ua_fixture.build()
req = urllib.request.Request(f"{BASE}/api/upload-json",
                             data=json.dumps({"rows": rows}).encode(),
                             headers={"Content-Type": "application/json"})
sid = json.loads(urllib.request.urlopen(req).read())["session_id"]


def metrics(**p):
    q = urllib.parse.urlencode({k: v for k, v in p.items() if v})
    return json.loads(urllib.request.urlopen(
        f"{BASE}/api/sessions/{sid}/user-metrics{'?' + q if q else ''}").read())


base = metrics()
filt = metrics(sub_category=WCM)

print("TEST 1 — service reach is unchanged by the service filter")
b = {r["short"]: (r["users"]["used"], r["users"]["total"], r["users"]["rate_pct"])
     for r in base["service_utility"]}
f = {r["short"]: (r["users"]["used"], r["users"]["total"], r["users"]["rate_pct"])
     for r in filt["service_utility"]}
for k in b:
    print(f"  {k:<4} unfiltered {b[k][0]:>3}/{b[k][1]:<3} = {b[k][2]}%    "
          f"WCM filter {f[k][0]:>3}/{f[k][1]:<3} = {f[k][2]}%")
assert b == f, "reach moved when the service filter was applied"

print("\nTEST 2 — the breakdown rate now follows the service filter, and should")
# It used to be held clear of the filter because the old rate — the average
# across services of a group's take-up — collapsed to 100% everywhere once
# only one service was left. The rate is now share of the requests in view,
# which stays meaningful under the filter: each area's share of WCM. So the
# figures are expected to MOVE, and what has to hold is that they still split
# one whole between them.
bu = {r["name"]: r["utility_pct"] for r in base["activity_groups"]["by_area"]}
fu = {r["name"]: r["utility_pct"] for r in filt["activity_groups"]["by_area"]}
print("  unfiltered:", bu)
print("  WCM filter:", fu)
assert bu != fu, "the rate ignored the service filter — it is a share of what is in view"
for label, table in (("unfiltered", bu), ("WCM filter", fu)):
    total = sum(v for v in table.values() if v is not None)
    print(f"  {label} sums to {round(total)}%")
    assert 98 <= total <= 102, f"{label}: the shares do not add up to a whole"
assert not all(v == 100 for v in fu.values()), "every row is 100% — the old bug"

print("\nTEST 3 — per-frontline service breadth is unchanged")
bf = {r["frontline"]: r["average_pct"] for r in base["fl_utility"]["rows"]}
ff = {r["frontline"]: r["average_pct"] for r in filt["fl_utility"]["rows"]}
assert bf == ff, "frontline breadth moved under the service filter"
print(f"  {len(bf)} frontlines, identical both ways")

print("\nTEST 4 — volume still responds to the filter")
print(f"  requests  unfiltered {base['volume']['total_requests']:>4}  "
      f"WCM {filt['volume']['total_requests']:>4}")
print(f"  heat map cells  unfiltered {len(base['service_adoption']['grid'])}  "
      f"WCM {len(filt['service_adoption']['grid'])}")
assert filt["volume"]["total_requests"] < base["volume"]["total_requests"]
assert len(filt["service_adoption"]["services"]) == 1, \
    "the heat map should narrow to the chosen service"
assert filt["reach_ignores_service_filter"] is True
assert base["reach_ignores_service_filter"] is False

print("\nTEST 5 — one baseline, cited the same everywhere")
# The reported fault: the table read 18 of 19 frontlines while the card above
# it read 15, because the card counted the frontlines using the chosen service
# and called that the estate. Every total on the page is the same population
# under every filter — what the filters change is what is counted, not who is
# counted, except the period, area, frontline and specialist, which do narrow
# the population and must narrow every citation of it together.
for label, params in (("no filter", {}),
                      ("a period", {"date_from": "2026-01-01", "date_to": "2026-12-31"}),
                      ("an area", {"area": "EUR"}),
                      ("a service", {"sub_category": WCM}),
                      ("a service inside a period",
                       {"sub_category": WCM, "date_from": "2026-01-01",
                        "date_to": "2026-12-31"})):
    d = metrics(**params)
    su = d["service_utility"]
    fl_totals = {r["frontlines"]["total"] for r in su} | {
        k["frontlines"]["total"] for r in su for k in r["sub_services"]}
    user_totals = {r["users"]["total"] for r in su} | {
        k["users"]["total"] for r in su for k in r["sub_services"]}
    card_fl, card_users = d["reach"]["frontlines"], d["total_users"]
    print(f"  {label:<26} frontlines card {card_fl:>3}  table {sorted(fl_totals)}"
          f"   users card {card_users:>3}  table {sorted(user_totals)}")
    assert fl_totals == {card_fl}, (label, "frontline totals disagree", fl_totals, card_fl)
    assert user_totals == {card_users}, (label, "user totals disagree", user_totals, card_users)
    # And the list behind the card is as long as the card says it is, so
    # clicking it cannot show a different estate from the one it counted.
    assert len(d["reach"]["frontline_list"]) == card_fl, label
    assert len(d["user_list"]) == card_users, label
    # Each service row splits that baseline and nothing else: used, plus those
    # that never asked, plus those that asked but stayed below the bar.
    for r in su:
        f, u = r["frontlines"], r["users"]
        assert f["used"] + len(f["not_used"]) + len(f["below_threshold"]) == f["total"], \
            (label, r["short"], "frontline rows do not partition the baseline")
        assert u["used"] + len(u["not_used"]) == u["total"], \
            (label, r["short"], "user rows do not partition the baseline")
        assert f["active"] + f["regular"] + f["dormant"] == f["used"], (label, r["short"])
        assert u["active"] + u["regular"] + u["dormant"] == u["used"], (label, r["short"])

print("\nALL CHECKS PASSED")
