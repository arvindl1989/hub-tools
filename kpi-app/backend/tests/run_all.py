"""Run every User Activity test against a live instance.

    python run_all.py            # expects the app on http://127.0.0.1:8822

Each file talks to the real endpoints; only the database and the ticket source
are stubbed, so a pass here is what the page will do. They upload their own
fixtures and do not share state.
"""
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).parent
TESTS = [
    ("recency", "test_user_activity_recency.py",
     "window vs as-of vs lifetime"),
    ("service filter", "test_user_activity_service_filter.py",
     "reach denominators ignore the service filter"),
    ("definitions", "test_user_activity_definitions.py",
     "repeat use, top decile, censoring, adoption bar"),
    ("consistency", "test_user_activity_consistency.py",
     "one frontline rule, fixed shading"),
    ("the brief", "test_user_activity_brief.py",
     "the seven cases asked for"),
    ("working days", "test_effort_working_days.py",
     "weekends, holidays, and pricing from the ticket's own sub-category"),
    ("effort views", "test_effort_views.py",
     "hours beside counts, and where the two mixes disagree"),
    ("capacity", "test_effort_capacity.py",
     "hours delivered over hours available, uncapped"),
    ("the effort brief", "test_effort_brief.py",
     "the cases that one asked for"),
    ("sub-services", "test_sub_service_reach.py",
     "each service inside the roll-up read on its own"),
    ("page controls", "test_page_controls.py",
     "every card, toggle, cell and dialog, clicked in a browser"),
    ("specialist utilisation", "test_specialist_utilisation.py",
     "their own hours over the days they had"),
    ("capacity plan", "test_capacity_plan.py",
     "availability down to a utility rate, from the closed tickets"),
    ("growth forecast", "test_growth_forecast.py",
     "three years, next year, and whether it fits"),
    ("3D board", "test_3d_board.py",
     "the field's arithmetic, and the canvas it is drawn on"),
    ("attendance repeat", "test_attendance_repeat.py",
     "a standing arrangement written in one go, holidays skipped"),
    ("attendance lock", "test_attendance_lock.py",
     "a closed period that refuses every way in, not just the click"),
    ("NPI 2026", "test_npi.py",
     "the survey scored, and joined to the tickets behind it"),
    ("NPI page", "test_npi_page.py",
     "every count opens its people, and every column sorts"),
    ("report scope", "test_report_scope.py",
     "one filter bar for the section, reaching every report below it"),
    ("dashboard export", "test_dashboard_export.py",
     "the period as a workbook, covering exactly what the page covers"),
    ("Power BI model", "test_powerbi_model.py",
     "every definition already a column, agreeing with the app's own pages"),
    ("SN Master export", "test_sn_master_export.py",
     "the CSV is what the table shows, awkward characters and all"),
    ("email tracker states", "test_email_tracker_states.py",
     "everything still in the pipeline, whatever the state is called"),
    ("email calendar", "test_email_sla_calendar.py",
     "the tracker's due dates land where the dashboard's do"),
    ("report locks", "test_report_locks.py",
     "each locked report opened with its own key, and not the other's"),
]

failed = []
for name, filename, blurb in TESTS:
    print(f"\n{'─' * 72}\n{name.upper()}  —  {blurb}\n{'─' * 72}")
    result = subprocess.run([sys.executable, str(HERE / filename)],
                            capture_output=True, text=True)
    print(result.stdout.rstrip() or result.stderr.rstrip()[-2000:])
    if result.returncode != 0:
        failed.append(name)
        print(result.stderr.rstrip()[-1500:])

print(f"\n{'═' * 72}")
if failed:
    print(f"FAILED: {', '.join(failed)}")
    sys.exit(1)
print(f"All {len(TESTS)} suites passed.")
