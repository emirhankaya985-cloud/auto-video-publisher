"""Store sanitized per-account publication evidence for later review."""
import json
import os
from pathlib import Path


def record(report, *, database_url, run_id, account):
    import psycopg
    from openpyxl import Workbook

    if not run_id.isdecimal() or not account or not isinstance(report, dict):
        raise ValueError("invalid_publication_report_identity")
    posts = report.get("confirmed_new_posts")
    errors = report.get("error_event_count")
    if not isinstance(posts, int) or posts < 0 or not isinstance(errors, int) or errors < 0:
        raise ValueError("invalid_publication_report_counts")
    with psycopg.connect(database_url, connect_timeout=10, sslmode="require") as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS publication_diagnostics (
            run_id BIGINT NOT NULL, account TEXT NOT NULL,
            confirmed_new_posts INTEGER NOT NULL, error_event_count INTEGER NOT NULL,
            planning_blockers JSONB NOT NULL, no_post_signals JSONB NOT NULL,
            step_outcomes JSONB NOT NULL, recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (run_id, account))""")
        conn.execute("""INSERT INTO publication_diagnostics
            (run_id,account,confirmed_new_posts,error_event_count,planning_blockers,no_post_signals,step_outcomes)
            VALUES (%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb)
            ON CONFLICT (run_id,account) DO UPDATE SET
            confirmed_new_posts=EXCLUDED.confirmed_new_posts,
            error_event_count=EXCLUDED.error_event_count,
            planning_blockers=EXCLUDED.planning_blockers,
            no_post_signals=EXCLUDED.no_post_signals,
            step_outcomes=EXCLUDED.step_outcomes,
            recorded_at=now()""", (int(run_id), account, posts, errors,
            json.dumps(report.get("planning_blocker_counts") or {}),
            json.dumps(report.get("no_post_signals") or {}),
            json.dumps(report.get("step_outcomes") or {})))
        rows = conn.execute("""SELECT run_id,account,confirmed_new_posts,error_event_count,
            planning_blockers::text,no_post_signals::text,step_outcomes::text,recorded_at
            FROM publication_diagnostics ORDER BY recorded_at DESC LIMIT 1000""").fetchall()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Yayin Kayitlari"
    sheet.append(("Koşum", "Hesap", "Doğrulanmış gönderi", "Hata sayısı",
                  "Planlama engelleri", "Gönderi çıkmama nedenleri", "Adım sonuçları", "Kayıt zamanı UTC"))
    for row in rows:
        sheet.append((*row[:-1], row[-1].isoformat()))
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    output = Path("link-runtime/publication-diagnostics.xlsx")
    output.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output)


if __name__ == "__main__":
    path = Path("link-runtime/incidents.json")
    url = os.getenv("DASHBOARD_DATABASE_URL")
    if path.exists() and url:
        record(json.loads(path.read_text(encoding="utf-8")),
               database_url=url, run_id=os.environ["GITHUB_RUN_ID"],
               account=os.environ["PUBLISH_ACCOUNT_SCOPE"])
        print("Publication diagnostics saved for account and run.")
    else:
        print("Publication diagnostics unavailable; existing incident artifact retained.")
