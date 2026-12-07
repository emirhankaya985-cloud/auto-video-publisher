"""Cumulative publication audit: read publisher evidence, never publish or retry."""
import argparse
import hashlib
import json
import os
from datetime import datetime
from pathlib import Path

HEADERS = ("Koşum", "Deneme", "Hesap", "Platform", "İçerik", "Kayıt türü",
           "Durum", "Gönderi ID", "Doğrulama", "Hata kodu", "Zaman UTC", "Kaynak ID")


def label(value):
    if value is None:
        return ""
    return str(value).replace("\x00", "")[:250] if isinstance(value, (str, int)) else ""


def read(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def collect(root, mode, run, attempt, scope):
    rows = []
    def add(key, account, platform, content, kind, status, post="", verification="",
            error="", stamp="", source=""):
        data = tuple(map(label, (run, attempt, account, platform, content, kind,
                                 status, post, verification, error, stamp, source)))
        event_id = hashlib.sha256(json.dumps([mode, scope, run, attempt, key],
                                             ensure_ascii=False).encode()).hexdigest()
        rows.append((event_id, data))

    if mode == "publisher":
        state = read(root / "state.json", {})
        report = read(root / "operations-report.json", {})
        checks = {r["key"]: r for r in report.get("verification", [])}
        for group, platform in (("entries", ""), ("youtube_entries", "youtube")):
            for key, entry in state.get(group, {}).items():
                if str(entry.get("run_id", "")) != run and str(entry.get("publication_run_id", "")) != run:
                    continue
                failure = entry.get("failure") or {}
                if not isinstance(failure, dict):
                    failure = {}
                check = checks.get(key, {}) if not platform else {}
                add(group + ":" + key, entry.get("route", scope),
                    platform or entry.get("platform"), entry.get("file"), "yayın kaydı",
                    entry.get("status"), entry.get("post_id"),
                    check.get("status") or entry.get("verification_status") or "not_verified",
                    failure.get("reason") or check.get("reason") or "",
                    entry.get("published_at_utc"), entry.get("source_id"))
        journal = root / "errors.jsonl"
        if journal.exists():
            for index, line in enumerate(journal.read_text(encoding="utf-8").splitlines()):
                if not line.strip():
                    continue
                event = json.loads(line)
                if str(event.get("run_id", "")) == run:
                    add("error:" + str(index), event.get("route") or scope, event.get("platform"),
                        event.get("video"), "hata: " + label(event.get("stage")), event.get("outcome"),
                        error=event.get("reason"), stamp=event.get("time_utc"))
    elif mode == "threads":
        history = read(root / "alert-history.json", {})
        for key, entry in history.get("records", {}).items():
            if str(entry.get("intent_run_id", "")) != run:
                continue
            add("threads:" + key, entry.get("route"), "threads", "", "yayın kaydı",
                entry.get("status"), entry.get("post_id"),
                "verified" if entry.get("status") == "verified" else "not_verified",
                entry.get("failure"), source=entry.get("source_id"))
        plan = read(root / "plan.json", {})
        if str(plan.get("run_id", "")) == run:
            for route, status in plan.get("routes", {}).items():
                add("plan:" + route, route, "threads", "", "planlama", status)
    return rows


def historical_rows(state, threads):
    """Retain archived states separately from new per-run observations."""
    result = []
    for group, entries in (("meta", state.get("entries", {})),
                           ("youtube", state.get("youtube_entries", {})),
                           ("threads", threads.get("records", {}))):
        for key, row in entries.items():
            platform = row.get("platform") if group == "meta" else group
            if platform not in ("facebook", "instagram", "youtube", "threads"):
                continue
            post = row.get("post_id")
            if not row.get("route") or not (post or row.get("run_id") or row.get("intent_run_id")):
                continue
            run = row.get("publication_run_id") or row.get("run_id") or row.get("intent_run_id")
            verification = row.get("verification_status") or (
                "archived_verified" if group == "threads" and row.get("status") == "verified"
                else "archived_only")
            failure = row.get("failure")
            if isinstance(failure, dict):
                failure = failure.get("reason")
            values = (run, row.get("attempt"), row.get("route"), platform, row.get("file"),
                      "arşiv kaydı", row.get("status"), post, verification, failure,
                      row.get("published_at_utc"), row.get("source_id"))
            identity = hashlib.sha256(json.dumps(["archive", group, key]).encode()).hexdigest()
            result.append((identity, tuple(map(label, values))))
    return result


def backfill():
    from publication_github_progress import restore_publication_state
    from publisher_alert_history import restore
    from threads_live_publish import NAMES, WORKFLOW
    state, threads, errors = {}, {}, []
    try:
        state = restore_publication_state()
    except Exception:
        errors.append("meta_archive_unavailable")
    try:
        threads = restore(names=NAMES, workflow_path=WORKFLOW)
    except Exception:
        errors.append("threads_archive_unavailable")
    return historical_rows(state, threads), errors


def persist(conn, rows):
    # Serialize initial table creation across independently scheduled jobs.
    conn.execute("SELECT pg_advisory_xact_lock(985120726)")
    conn.execute("""CREATE TABLE IF NOT EXISTS publication_excel_history (
        event_id TEXT PRIMARY KEY, cells JSONB NOT NULL,
        recorded_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
    for event_id, cells in rows:
        conn.execute("""INSERT INTO publication_excel_history(event_id,cells)
            VALUES (%s,%s::jsonb) ON CONFLICT(event_id) DO UPDATE SET cells=EXCLUDED.cells""",
                     (event_id, json.dumps(cells, ensure_ascii=False)))


def export(conn, output):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    book = Workbook(write_only=False)
    sheet = book.active
    sheet.title = "Paylaşım Geçmişi"
    sheet.append(HEADERS)
    def append(values):
        sheet.append([label(v) for v in values])
        for cell in sheet[sheet.max_row]:
            cell.data_type = "s"  # untrusted filenames never become formulas
    for cells, recorded_at in conn.execute(
            "SELECT cells,recorded_at FROM publication_excel_history ORDER BY recorded_at,event_id"):
        values = list(cells)
        if not values[10]:
            values[10] = recorded_at.isoformat()
            values[5] += " (kayıt zamanı)"
        append(values)
    # Buffer's append-only event journal is authoritative for attempts and checks.
    if conn.execute("SELECT to_regclass('buffer_x_events')").fetchone()[0]:
        for event_id, account, source, event, detail, stamp in conn.execute("""
            SELECT e.id,j.channel_key,j.source_id,e.event_type,e.detail_code,e.created_at
            FROM buffer_x_events e LEFT JOIN buffer_x_jobs j ON j.id=e.job_id
            ORDER BY e.created_at,e.id"""):
            append(("", "", account, "x", "", "Buffer olay #" + str(event_id),
                    event, "", detail if event == "status_verified" else "",
                    detail if event != "status_verified" else "", stamp.isoformat(), source))
        current = book.create_sheet("Buffer Güncel Durum")
        current.append(("Hesap", "Kaynak ID", "Durum", "Buffer gönderi ID",
                        "Deneme sayısı", "Son doğrulama UTC", "Hata kodu"))
        for row in conn.execute("""SELECT channel_key,source_id,status,buffer_post_id,
            attempts,last_verified_at,last_error_code FROM buffer_x_jobs ORDER BY id"""):
            current.append([label(v.isoformat() if isinstance(v, datetime) else v) for v in row])
            for cell in current[current.max_row]:
                cell.data_type = "s"
    # Existing dashboard receipts and provider observations include posts created
    # outside the main workflow. Never label an unmatched post as definitely manual.
    observed = book.create_sheet("Gözlenen Gönderiler")
    observed.append(("Hesap", "Platform", "Gönderi ID", "Kanıt türü",
                     "İlk kanıt UTC", "Son kanıt UTC", "İçerik"))
    if conn.execute("SELECT to_regclass('social_accounts')").fetchone()[0]:
        if conn.execute("SELECT to_regclass('publication_events')").fetchone()[0]:
            for row in conn.execute("""SELECT a.account_name,a.platform,p.platform_post_id,
                    'publication_receipt',p.occurred_at,p.occurred_at,p.content_ref
                    FROM publication_events p JOIN social_accounts a ON a.id=p.account_id
                    WHERE p.status='published' AND p.platform_post_id IS NOT NULL
                    ORDER BY p.occurred_at"""):
                observed.append([label(v.isoformat() if isinstance(v, datetime) else v) for v in row])
        if conn.execute("SELECT to_regclass('metric_snapshots')").fetchone()[0]:
            for row in conn.execute("""SELECT a.account_name,a.platform,m.post_id,
                    'provider_observation_origin_unknown',min(m.measured_at),max(m.measured_at),''
                    FROM metric_snapshots m JOIN social_accounts a ON a.id=m.account_id
                    WHERE m.status='ok' AND m.post_id IS NOT NULL AND m.post_id <> ''
                    GROUP BY a.account_name,a.platform,m.post_id ORDER BY min(m.measured_at)"""):
                observed.append([label(v.isoformat() if isinstance(v, datetime) else v) for v in row])
    for row in observed.iter_rows(min_row=2):
        for cell in row:
            cell.data_type = "s"
    for tab in book:
        tab.freeze_panes = "A2"
        tab.auto_filter.ref = tab.dimensions
        for cell in tab[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="214761")
        for i in range(1, tab.max_column + 1):
            tab.column_dimensions[get_column_letter(i)].width = 24
    output.parent.mkdir(parents=True, exist_ok=True)
    book.save(output)


def main():
    import psycopg
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("publisher", "threads", "export", "backfill"))
    args = parser.parse_args()
    run = os.environ["GITHUB_RUN_ID"]
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    scope = os.environ.get("PUBLISH_ACCOUNT_SCOPE", args.mode)
    if not run.isdecimal() or not attempt.isdecimal():
        raise ValueError("invalid_audit_run")
    root = Path("threads-runtime" if args.mode == "threads" else "link-runtime")
    errors = []
    if args.mode == "backfill":
        rows, errors = backfill()
    else:
        rows = collect(root, args.mode, run, attempt, scope)
    with psycopg.connect(os.environ["DASHBOARD_DATABASE_URL"], connect_timeout=10,
                         sslmode="require") as conn:
        persist(conn, rows)
    if args.mode != "publisher":
        with psycopg.connect(os.environ["DASHBOARD_DATABASE_URL"], connect_timeout=10,
                             sslmode="require") as conn:
            export(conn, Path("link-runtime/publication-history.xlsx"))
    print("Publication audit saved:", len(rows))
    if errors:
        print("::warning::Archive coverage incomplete: " + ",".join(errors))
        raise SystemExit(2)


if __name__ == "__main__":
    main()
