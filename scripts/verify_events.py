import sys
from pathlib import Path
from charlie_work.instrumentation import (
    read_event_log,
    event_counts_by_kind,
    _db_path,
    _get_db,
    close_db,
)

if len(sys.argv) > 1:
    sp = Path(sys.argv[1])
else:
    from charlie_work.global_config import load_layered_config
    from charlie_work.paths import find_repo_root, runtime_paths

    repo_root = find_repo_root()
    config = load_layered_config(repo_root)
    sp = runtime_paths(repo_root, config.runtime.state_dir).state_file

if not sp.exists():
    print(
        f"ERROR: state.json not found at {sp}\n"
        "  refusing to verify -- opening the events database for a "
        "nonexistent state path would silently create an empty one",
        file=sys.stderr,
    )
    sys.exit(1)

expected_db_path = _db_path(sp)
if not expected_db_path.exists():
    print(
        f"ERROR: no events.db found at {expected_db_path}\n"
        f"  (derived from state path {sp})\n"
        "  refusing to verify a freshly-created empty database -- run the "
        "orchestrator at least once against this state path first",
        file=sys.stderr,
    )
    sys.exit(1)

evts = read_event_log(sp)
print("=== Final Verification ===")
print(f"Total events captured: {len(evts)}")
print()

counts = event_counts_by_kind(sp)
print("Event counts by kind:")
for k, v in sorted(counts.items(), key=lambda x: -x[1]):
    print(f"  {k}: {v}")
print()

levels = {}
for e in evts:
    lv = e.get("level", "unknown")
    levels[lv] = levels.get(lv, 0) + 1
print("Event counts by level:")
for lv, cnt in sorted(levels.items()):
    print(f"  {lv}: {cnt}")
print()

cids = set(e.get("correlation_id") for e in evts if e.get("correlation_id"))
print(f"Unique correlation IDs: {len(cids)}")
print()

conn = _get_db(sp)
if conn is None:
    print(
        f"ERROR: could not open events database for {sp}\n"
        f"  expected at: {_db_path(sp)}\n"
        "  (missing, locked by another process, or corrupt)",
        file=sys.stderr,
    )
    sys.exit(1)
cursor = conn.execute("SELECT COUNT(*) FROM loop_passes")
lp_count = cursor.fetchone()[0]
cursor = conn.execute("SELECT * FROM loop_passes ORDER BY started_at DESC LIMIT 5")
rows = cursor.fetchall()
print(f"Loop passes recorded: {lp_count}")
print("Last 5 loop passes:")
for r in rows:
    print(
        f"  cid={r[0]} started={r[1]} completed={r[2]} ok={r[3]} elapsed={r[4]}s errors={r[5]} merges={r[6]} reviews={r[7]}"
    )
    if len(r) > 10:
        print(f"    sink: population={r[8]} arrivals={r[9]} clears={r[10]}")
print()

db_path = expected_db_path
wal_path = db_path.with_name(db_path.name + "-wal")
print(f"DB file: {db_path}")
print(f"DB size: {db_path.stat().st_size} bytes")
print(f"WAL file exists: {wal_path.exists()}")
if wal_path.exists():
    print(f"WAL size: {wal_path.stat().st_size} bytes")
print()

if len(evts) == 0 and lp_count == 0:
    print(
        f"ERROR: {sp} has a pre-existing events.db, but it contains zero "
        "events and zero loop passes\n"
        "  refusing to report PASSED against an all-zero result -- this is "
        "indistinguishable from being pointed at the wrong tree\n"
        "  (if this is genuinely a brand-new instance, run the orchestrator "
        "at least once first, then re-run this script)",
        file=sys.stderr,
    )
    close_db(sp)
    sys.exit(1)

close_db(sp)
print("=== Verification PASSED ===")
