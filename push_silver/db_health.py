"""Read-only health check of the push database: what is running, what it waits on, and what slows the push tables.

Run it through ../logs/manual/with_env.py for prod while a push is running. It only reads (the session is set to
read only) and prints no credentials.

    python db_health.py            # everything
    python db_health.py --watch 10 # sessions only, every 10 s (Ctrl+C stops this script, not the push)
"""
import argparse
import time

from sqlalchemy import text

from dhms_push import config

TABLES = ["master_roughness_parent", "master_rutting_parent", "master_cracking_as_per_ca", "master_ravelling",
          "master_pothole", "geometry_parent", "master_roughness_as_per_ca", "master_roughness_child_10m",
          "master_rutting_as_per_ca", "master_rutting_child_10m", "master_cracking_child_10m",
          "master_ravelling_10m", "geometry_child"]

SETTINGS = ["server_version", "max_connections", "shared_buffers", "work_mem", "maintenance_work_mem",
            "effective_io_concurrency", "synchronous_commit", "max_wal_size", "checkpoint_timeout",
            "autovacuum", "statement_timeout", "idle_in_transaction_session_timeout"]


def show(conn, title, sql, params=None):
    print(f"\n=== {title}")
    try:
        res = conn.execute(text(sql), params or {})
    except Exception as e:                                   # view missing on this version / no permission
        conn.rollback()
        conn.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))
        print(f"  (skipped: {str(e).splitlines()[0][:150]})")
        return
    cols = list(res.keys())
    rows = [[("" if v is None else str(v)) for v in r] for r in res]
    if not rows:
        print("  (none)")
        return
    w = [min(60, max(len(c), *(len(r[i]) for r in rows))) for i, c in enumerate(cols)]
    print("  " + " | ".join(c.ljust(w[i]) for i, c in enumerate(cols)))
    for r in rows:
        print("  " + " | ".join(v[:60].ljust(w[i]) for i, v in enumerate(r)))


SESSIONS = """
SELECT pid, usename AS usr, application_name AS app, client_addr AS client, state,
       wait_event_type AS wait_type, wait_event AS wait,
       date_trunc('second', now() - xact_start) AS in_xact,
       date_trunc('second', now() - query_start) AS in_query,
       pg_blocking_pids(pid) AS blocked_by,
       left(regexp_replace(query, '\\s+', ' ', 'g'), 60) AS query
FROM pg_stat_activity
WHERE datname = current_database() AND pid <> pg_backend_pid() AND state <> 'idle'
ORDER BY xact_start NULLS LAST"""


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--watch", type=int, default=0, help="only the sessions, every N seconds")
    a = ap.parse_args()

    db = config.load_db_settings()
    engine = config.get_engine(db)
    print(f"database {db.name} | schema {db.schema} | host {db.host}")
    with engine.connect() as conn:
        conn.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))
        if a.watch:
            while True:
                show(conn, time.strftime("%H:%M:%S") + " active sessions", SESSIONS)
                conn.rollback()
                time.sleep(a.watch)

        show(conn, "Active sessions (wait = what each one waits on; blocked_by = pids holding its locks)", SESSIONS)
        show(conn, "Sessions per state",
             "SELECT state, count(*) FROM pg_stat_activity WHERE datname = current_database() GROUP BY 1 ORDER BY 2 DESC")
        show(conn, "Settings", "SELECT name, setting, unit FROM pg_settings WHERE name = ANY(:n) ORDER BY name",
             {"n": SETTINGS})
        show(conn, "Push tables: rows, dead rows, scans, vacuum, size", """
SELECT relname AS table, n_live_tup AS live, n_dead_tup AS dead, seq_scan, idx_scan,
       date_trunc('minute', greatest(last_vacuum, last_autovacuum)) AS vacuumed,
       date_trunc('minute', greatest(last_analyze, last_autoanalyze)) AS analyzed,
       pg_size_pretty(pg_total_relation_size(relid)) AS size
FROM pg_stat_user_tables WHERE schemaname = :s AND relname = ANY(:t) ORDER BY n_live_tup DESC""",
             {"s": db.schema, "t": TABLES})
        show(conn, "Indexes on the push tables (each one is updated on every insert)", """
SELECT tablename AS table, indexname AS index, substring(indexdef from 'USING .*') AS def
FROM pg_indexes WHERE schemaname = :s AND tablename = ANY(:t) ORDER BY 1, 2""", {"s": db.schema, "t": TABLES})
        show(conn, "Triggers on the push tables (user triggers run per inserted row)", """
SELECT c.relname AS table, t.tgname AS trigger, t.tgenabled AS enabled
FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE NOT t.tgisinternal AND n.nspname = :s AND c.relname = ANY(:t) ORDER BY 1, 2""",
             {"s": db.schema, "t": TABLES})
        show(conn, "Foreign keys of the push tables (checked per inserted row)", """
SELECT conrelid::regclass AS table, conname AS fk, confrelid::regclass AS refers_to
FROM pg_constraint WHERE contype = 'f' AND connamespace = CAST(:s AS regnamespace)
  AND (conrelid::regclass::text = ANY(:t) OR confrelid::regclass::text = ANY(:t)) ORDER BY 1, 2""",
             {"s": db.schema, "t": TABLES})
        show(conn, "Checkpoints (many requested = WAL fills up during big writes)",
             "SELECT checkpoints_timed, checkpoints_req, buffers_checkpoint, buffers_backend, stats_reset "
             "FROM pg_stat_bgwriter")
        show(conn, "Checkpoints (PostgreSQL 17+)",
             "SELECT num_timed, num_requested, buffers_written, stats_reset FROM pg_stat_checkpointer")
        show(conn, "Lock waits right now", """
SELECT l.pid, l.locktype, l.relation::regclass AS relation, l.mode, l.granted
FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
WHERE a.datname = current_database() AND NOT l.granted""")


if __name__ == "__main__":
    main()
