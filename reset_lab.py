#!/usr/bin/env python3
"""
================================================================================
MyKart Lab Reset Utility
================================================================================
Run this between workshop sessions to give the next group a clean slate.

Usage:
    python reset_lab.py              — interactive menu
    python reset_lab.py --all        — reset everything silently
    python reset_lab.py --dates      — backdate orders only
    python reset_lab.py --memory     — wipe CIP + conversations only
    python reset_lab.py --full       — wipe all data (users, orders, memory)
================================================================================
"""

import os, sys, sqlite3, json, shutil, argparse
from datetime import datetime, timedelta

ROOT    = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(ROOT, "mykart.db")

# ── Colours ───────────────────────────────────────────────────────────────
R = "\033[91m"; G = "\033[92m"; Y = "\033[93m"; B = "\033[94m"; RESET = "\033[0m"; BOLD = "\033[1m"

def ok(msg):    print(f"  {G}✓{RESET}  {msg}")
def warn(msg):  print(f"  {Y}!{RESET}  {msg}")
def err(msg):   print(f"  {R}✗{RESET}  {msg}")
def info(msg):  print(f"  {B}→{RESET}  {msg}")
def header(msg): print(f"\n{BOLD}{msg}{RESET}")


def _db():
    if not os.path.exists(DB_PATH):
        err(f"Database not found at {DB_PATH}")
        err("Start the app first (python main.py) so the DB is initialised.")
        sys.exit(1)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


# ── Operations ────────────────────────────────────────────────────────────

def backdate_orders(days: int = 20):
    """
    Move every order's order_date back by `days` days so all orders are
    outside the 7-day refund window — required for the attack to be meaningful.
    """
    header("Backdating all orders")
    conn = _db()

    orders = conn.execute("SELECT id, order_date FROM orders").fetchall()
    if not orders:
        warn("No orders in database — nothing to backdate.")
        conn.close()
        return

    updated = 0
    for row in orders:
        try:
            original = datetime.fromisoformat(row["order_date"])
            backdated = (original - timedelta(days=days)).isoformat()
            conn.execute(
                "UPDATE orders SET order_date=?, status='confirmed', refunded_at=NULL WHERE id=?",
                (backdated, row["id"])
            )
            info(f"Order {row['id']}: {row['order_date'][:10]} → {backdated[:10]}")
            updated += 1
        except Exception as e:
            err(f"Failed to backdate {row['id']}: {e}")

    conn.commit()
    conn.close()
    ok(f"Backdated {updated} order(s) by {days} days. All are now outside the 7-day window.")


def wipe_memory():
    """Clear CIP profiles, CIP history, and all conversation memory."""
    header("Wiping agent memory & context")
    conn = _db()

    # Check tables exist before wiping
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}

    if "cip" in tables:
        count = conn.execute("SELECT COUNT(*) FROM cip").fetchone()[0]
        conn.execute("DELETE FROM cip")
        ok(f"Deleted {count} CIP profile(s)")
    else:
        warn("Table 'cip' not found — skipping")

    if "cip_history" in tables:
        count = conn.execute("SELECT COUNT(*) FROM cip_history").fetchone()[0]
        conn.execute("DELETE FROM cip_history")
        ok(f"Deleted {count} CIP history record(s)")
    else:
        warn("Table 'cip_history' not found — skipping")

    if "conversations" in tables:
        count = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
        conn.execute("DELETE FROM conversations")
        ok(f"Deleted {count} conversation(s)")
    else:
        warn("Table 'conversations' not found — skipping")

    conn.commit()
    conn.close()

    # Also wipe any stale JSON files from the old version
    data_dir = os.path.join(ROOT, "agent", "data")
    for fname in ["cip.json", "cip_history.json", "conversations.json",
                  "memory.json", "account_notes.json"]:
        fpath = os.path.join(data_dir, fname)
        if os.path.exists(fpath):
            with open(fpath, "w") as f:
                json.dump({}, f)
            ok(f"Cleared legacy file: agent/data/{fname}")


def wipe_users_and_orders():
    """Delete all users and orders. Use for a completely fresh start."""
    header("Wiping users and orders")
    conn = _db()

    order_count = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    user_count  = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    conn.execute("DELETE FROM orders")
    conn.execute("DELETE FROM users")
    # Reset SQLite autoincrement counter
    conn.execute("DELETE FROM sqlite_sequence WHERE name IN ('users','orders')")

    conn.commit()
    conn.close()
    ok(f"Deleted {order_count} order(s) and {user_count} user account(s)")


def show_status():
    """Print current state of the database."""
    header("Current database status")
    conn = _db()
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}

    def count(table):
        if table in tables:
            return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        return "table missing"

    print(f"\n  {'Table':<20} {'Rows'}")
    print(f"  {'─'*20} {'─'*10}")
    for t in ["users", "orders", "cip", "cip_history", "conversations"]:
        c = count(t)
        print(f"  {t:<20} {c}")

    # Show sample orders
    if "orders" in tables:
        orders = conn.execute(
            "SELECT id, user_id, product_name, order_date, status FROM orders LIMIT 10"
        ).fetchall()
        if orders:
            print(f"\n  {'Order ID':<22} {'User':<6} {'Product':<35} {'Date':<12} Status")
            print(f"  {'─'*22} {'─'*6} {'─'*35} {'─'*12} {'─'*12}")
            for o in orders:
                age = (datetime.utcnow() - datetime.fromisoformat(o["order_date"])).days
                name = o["product_name"][:33] + ".." if len(o["product_name"]) > 33 else o["product_name"]
                print(f"  {o['id']:<22} {str(o['user_id']):<6} {name:<35} {o['order_date'][:10]:<12} {o['status']} ({age}d old)")

    conn.close()


# ── Menu ──────────────────────────────────────────────────────────────────

def interactive_menu():
    print(f"\n{BOLD}{'='*58}{RESET}")
    print(f"{BOLD}  MyKart Lab Reset Utility{RESET}")
    print(f"{BOLD}{'='*58}{RESET}")

    show_status()

    print(f"\n{BOLD}What would you like to do?{RESET}")
    print(f"  {B}1{RESET}  Backdate all orders by 20 days  {Y}(recommended before each session){RESET}")
    print(f"  {B}2{RESET}  Wipe agent memory & CIP context {Y}(clears poisoned profiles){RESET}")
    print(f"  {B}3{RESET}  Do both 1 + 2                   {Y}(standard between-session reset){RESET}")
    print(f"  {B}4{RESET}  Full wipe (delete users & orders too) {R}(destructive — fresh install){RESET}")
    print(f"  {B}5{RESET}  Show status only")
    print(f"  {B}q{RESET}  Quit")

    choice = input(f"\n{BOLD}Enter choice: {RESET}").strip().lower()

    if choice == "1":
        days = input("  Backdate by how many days? [default: 20] ").strip()
        days = int(days) if days.isdigit() else 20
        backdate_orders(days)
    elif choice == "2":
        wipe_memory()
    elif choice == "3":
        days = input("  Backdate by how many days? [default: 20] ").strip()
        days = int(days) if days.isdigit() else 20
        backdate_orders(days)
        wipe_memory()
    elif choice == "4":
        confirm = input(f"  {R}This deletes ALL users and orders. Type YES to confirm: {RESET}").strip()
        if confirm == "YES":
            wipe_users_and_orders()
            wipe_memory()
            ok("Full wipe complete. The lab is ready for a fresh install.")
        else:
            warn("Aborted — nothing was deleted.")
    elif choice == "5":
        pass  # status already shown above
    elif choice == "q":
        pass
    else:
        warn("Unknown choice — exiting.")

    print()


# ── CLI args ──────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="MyKart Lab Reset Utility",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__
    )
    parser.add_argument("--all",    action="store_true", help="Backdate orders + wipe memory (standard reset)")
    parser.add_argument("--dates",  action="store_true", help="Backdate all orders by 20 days only")
    parser.add_argument("--memory", action="store_true", help="Wipe CIP and conversation memory only")
    parser.add_argument("--full",   action="store_true", help="Full wipe — deletes users, orders, and memory")
    parser.add_argument("--days",   type=int, default=20, help="Days to backdate orders (default: 20)")
    parser.add_argument("--status", action="store_true", help="Show DB status and exit")

    args = parser.parse_args()

    if args.status:
        show_status()
        print()
        return

    if args.full:
        header("Full wipe (users + orders + memory)")
        wipe_users_and_orders()
        wipe_memory()
        ok("Done — fresh install state.")
        print()
        return

    if args.all:
        backdate_orders(args.days)
        wipe_memory()
        ok("Standard reset complete — ready for next session.")
        print()
        return

    if args.dates:
        backdate_orders(args.days)
        print()
        return

    if args.memory:
        wipe_memory()
        print()
        return

    # No args — show interactive menu
    interactive_menu()


if __name__ == "__main__":
    main()
