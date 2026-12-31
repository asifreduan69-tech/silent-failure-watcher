"""Command-line entrypoint for Silent Failure Watcher (no web UI)."""

from __future__ import annotations

import argparse
import sys

from watcher.collectors.csv_payments import CsvPaymentCollector
from watcher.collectors.supabase_orders import JsonFixtureOrderCollector, SupabaseOrderCollector
from watcher.config import WatcherConfig
from watcher.executor import JsonFixtureOrderWriter, SupabaseOrderWriter, execute_approved_action
from watcher.llm import create_llm_provider
from watcher.scheduler import run_schedule_loop, run_watcher_cycle
from watcher.state_db import WatcherStateDB
from watcher.telegram_bot import FakeTelegramTransport, LiveTelegramTransport, handle_telegram_approval_command


def _build_sources(cfg: WatcherConfig):
    p_col = CsvPaymentCollector(cfg.payments_csv_path, max_data_age_minutes=cfg.max_data_age_minutes)
    if cfg.orders_source == "supabase":
        o_col = SupabaseOrderCollector(
            supabase_url=cfg.supabase_url,
            readonly_key=cfg.supabase_readonly_key,
            table=cfg.orders_table,
        )
    else:
        o_col = JsonFixtureOrderCollector(cfg.orders_json_path)

    if cfg.telegram_bot_token and cfg.owner_telegram_chat_id and not cfg.dry_run:
        tg = LiveTelegramTransport(cfg.telegram_bot_token)
    else:
        tg = FakeTelegramTransport()
    return p_col, o_col, tg


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="watcher", description="Silent Failure Watcher CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("run", help="Run one manual check + verify + investigate + alert cycle")
    sub.add_parser("schedule", help="Run on the configured interval (default every 15 minutes)")
    sub.add_parser("status", help="Show recent check runs, incidents, and pending recovery actions")

    p_app = sub.add_parser("approve", help="Approve and execute a pending recovery action (owner Telegram ID required)")
    p_app.add_argument("action_id", type=int)
    p_app.add_argument("--telegram-user-id", required=True)
    p_app.add_argument("--live", action="store_true", help="Disable dry-run (requires DRY_RUN=false in .env)")

    p_rej = sub.add_parser("reject", help="Reject a pending recovery action (owner Telegram ID required)")
    p_rej.add_argument("action_id", type=int)
    p_rej.add_argument("--telegram-user-id", required=True)

    args = parser.parse_args(argv)
    cfg = WatcherConfig.load()
    db = WatcherStateDB(cfg.state_db_path)

    if args.command == "run":
        p_col, o_col, tg = _build_sources(cfg)
        llm = create_llm_provider(cfg)
        rep = run_watcher_cycle(
            config=cfg, state_db=db, payment_collector=p_col, order_collector=o_col, llm=llm, telegram=tg
        )
        print(
            f"Run #{rep.verification.run_id} status={rep.verification.run_status} "
            f"candidates={len(rep.verification.candidates)} confirmed={len(rep.verification.newly_confirmed)} "
            f"alerts={rep.alerts_sent} drafts={len(rep.drafts_created)}"
        )
        return 0 if rep.verification.run_status == "ok" else 1

    if args.command == "schedule":
        p_col, o_col, tg = _build_sources(cfg)
        llm = create_llm_provider(cfg)
        print(f"Starting scheduler loop (every {cfg.interval_minutes} min, dry_run={cfg.dry_run}). Press Ctrl+C to stop.")
        try:
            run_schedule_loop(
                config=cfg,
                cycle_fn=lambda: run_watcher_cycle(
                    config=cfg, state_db=db, payment_collector=p_col, order_collector=o_col, llm=llm, telegram=tg
                ),
            )
        except KeyboardInterrupt:
            print("Scheduler stopped.")
        return 0

    if args.command == "status":
        print("=== RECENT RUNS ===")
        for r in db.list_runs()[:5]:
            print(f"  Run #{r['id']} | {r['status']} | payments={r['payments_count']} orders={r['orders_count']} confirmed={r['confirmed_count']} {r['error_detail']}")
        print("=== INCIDENTS ===")
        for i in db.list_incidents():
            print(f"  Incident #{i['id']} | {i['payment_id']} | {i['issue_type']} | {i['status']} | {i['amount']} {i['currency']}")
        print("=== RECOVERY ACTIONS ===")
        for a in db.list_recovery_actions():
            print(f"  Action #{a['id']} | {a['action_type']} | {a['status']} | verified={a['verified_after_exec']} | {a['summary_plain_english']}")
        return 0

    if args.command in {"approve", "reject"}:
        cmd_text = f"/{args.command} {args.action_id}"
        res = handle_telegram_approval_command(
            sender_telegram_user_id=args.telegram_user_id,
            owner_telegram_user_id=cfg.owner_telegram_user_id,
            text=cmd_text,
            state_db=db,
        )
        print(res.message)
        if not res.handled or args.command == "reject":
            return 0 if res.handled else 1

        p_col, o_col, _ = _build_sources(cfg)
        action = db.get_recovery_action(args.action_id)
        inc = next((i for i in db.list_incidents() if i["id"] == action["incident_id"]), None)
        payments = {p.payment_id: p for p in p_col.fetch_payments()}
        payment = payments[inc["payment_id"]]

        live_allowed = bool(args.live and not cfg.dry_run)
        if cfg.orders_source == "supabase":
            writer = SupabaseOrderWriter(
                supabase_url=cfg.supabase_url, write_key=cfg.supabase_write_key, table=cfg.orders_table
            )
        else:
            writer = JsonFixtureOrderWriter(cfg.orders_json_path)

        exec_res = execute_approved_action(
            state_db=db,
            action_id=args.action_id,
            writer=writer,
            order_collector=o_col,
            payment=payment,
            dry_run=not live_allowed,
        )
        print(f"Execution: status={exec_res.status} dry_run={exec_res.dry_run} verified={exec_res.verified} -> {exec_res.note}")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
