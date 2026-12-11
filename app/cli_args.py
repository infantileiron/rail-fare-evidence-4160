import argparse
import os

from app.domain.contracts import PROFILE


def parser():
    root = argparse.ArgumentParser(prog="python3 -m app", description=PROFILE["summary"])
    root.add_argument("--db", default=os.environ.get("CATALOG_DB", "data/catalog.sqlite3"),
                      help="SQLite state file")
    root.add_argument("--actor", default="local-operator")
    root.add_argument("--role", choices=("editor", "publisher", "viewer"), default="publisher")
    commands = root.add_subparsers(dest="command", required=True)
    for name, help_text in {
        "seed": "Load the local sample data", "profile": "Print fields and operation names",
        "demo": "Run the sample catalog and query cases", "status": "Check database and active generation",
        "releases": "Inspect release and policy history",
    }.items():
        commands.add_parser(name, help=help_text)
    search = commands.add_parser("search", help="Run a query from JSON")
    search.add_argument("input")
    search.add_argument("--observe", action="store_true")
    preview = commands.add_parser("preview", help="Preview a staged policy on a draft snapshot")
    preview.add_argument("input")
    for name in ("ingest", "stage", "publish", "rollback", "operate"):
        edit = commands.add_parser(name, help="Apply a versioned JSON change")
        edit.add_argument("input")
        edit.add_argument("--key", required=True, help="Retry key, unique per actor")
    responses = commands.add_parser("feedback", help="Record feedback on a visible result")
    responses.add_argument("input")
    metrics = commands.add_parser("measurements", help="Read indicators for a released version")
    metrics.add_argument("generation", type=int)
    changes = commands.add_parser("deltas", help="Page through staged change metadata")
    changes.add_argument("--after", type=int, default=0)
    changes.add_argument("--ceiling", type=int)
    changes.add_argument("--limit", type=int, default=25)
    events = commands.add_parser("audit", help="Read the mutation trail")
    events.add_argument("--after", type=int, default=0)
    handover = commands.add_parser("handover",
                                  help="Show the old/new rebooking-terms rejection handover report")
    handover.add_argument("--no-settle", action="store_true",
                         help="Answer from the immediate snapshot without waiting for in-flight receipts")
    handover.add_argument("--budget-ms", type=float, default=75.0,
                         help="Bounded wait budget for late receipts before the snapshot (default 75)")
    handover.add_argument("--min-ms", type=float, default=40.0,
                         help="Minimum observation window covering a ~15ms in-flight receipt (default 40)")
    handover.add_argument("--quiet-ms", type=float, default=5.0,
                         help="Quiet window after the last observed change (default 5)")
    commands.add_parser("handover-seed",
                        help="Seed the canonical 2001/2000 shift-handover scenario")
    handover_receipt = commands.add_parser("handover-receipt",
                                           help="Record one rejection receipt (idempotent by receipt_id)")
    handover_receipt.add_argument("input")
    handover_receipt.add_argument("--key", help="Optional HTTP-style retry key")
    handover_acceptance = commands.add_parser("handover-acceptance",
                                              help="Register an acceptance with its route sections")
    handover_acceptance.add_argument("input")
    commands.add_parser("handover-demo",
                         help="Run the 15ms late-receipt / four-window p95 self-check")
    serve = commands.add_parser("serve", help="Start the standard-library HTTP service")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", default=8000, type=int)
    serve.add_argument("--seed", action="store_true")
    return root
