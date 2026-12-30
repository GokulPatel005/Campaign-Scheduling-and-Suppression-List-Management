import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from flask import Flask, jsonify, render_template, request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "campaign_scheduler.db")

SLOT_TIMES = {
    "morning": (9, 0),
    "afternoon": (13, 30),
    "evening": (18, 30),
}

app = Flask(__name__)


def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active', -- active | unsubscribed | replied | bounced
            updated_at TEXT NOT NULL
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS suppression_list (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            reason TEXT NOT NULL DEFAULT 'do_not_contact',
            added_at TEXT NOT NULL
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS campaigns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            subject TEXT NOT NULL,
            body TEXT NOT NULL,
            slot_type TEXT NOT NULL, -- morning | afternoon | evening | custom
            scheduled_for TEXT NOT NULL, -- ISO format YYYY-MM-DDTHH:MM
            status TEXT NOT NULL DEFAULT 'scheduled', -- scheduled | processing | completed
            created_at TEXT NOT NULL
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS campaign_deliveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id INTEGER NOT NULL,
            lead_id INTEGER NOT NULL,
            email TEXT NOT NULL,
            delivery_status TEXT NOT NULL DEFAULT 'pending', -- pending | sent | skipped
            skip_reason TEXT,
            processed_at TEXT,
            FOREIGN KEY (campaign_id) REFERENCES campaigns(id),
            FOREIGN KEY (lead_id) REFERENCES leads(id)
        )
    """)

    # Seed sample leads if table is empty
    cur.execute("SELECT COUNT(*) AS cnt FROM leads")
    if cur.fetchone()["cnt"] == 0:
        now = datetime.now().isoformat(timespec="seconds")
        sample_leads = [
            ("alice@example.com", "Alice", "active", now),
            ("bob@example.com", "Bob", "active", now),
            ("charlie@example.com", "Charlie", "unsubscribed", now),
            ("diana@example.com", "Diana", "active", now),
        ]
        cur.executemany(
            "INSERT OR IGNORE INTO leads (email, name, status, updated_at) VALUES (?, ?, ?, ?)",
            sample_leads,
        )
        cur.execute(
            "INSERT OR IGNORE INTO suppression_list (email, reason, added_at) VALUES (?, ?, ?)",
            ("diana@example.com", "do_not_contact", now),
        )

    conn.commit()
    conn.close()


def resolve_schedule_datetime(slot_type: str, date_str: str | None, custom_datetime: str | None) -> str:
    if slot_type == "custom":
        if not custom_datetime:
            raise ValueError("Custom date and time is required for 'custom' slot.")
        dt = datetime.fromisoformat(custom_datetime)
        return dt.strftime("%Y-%m-%dT%H:%M")

    if slot_type not in SLOT_TIMES:
        raise ValueError("Invalid slot_type. Use morning, afternoon, evening, or custom.")

    if date_str:
        base_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    else:
        base_date = datetime.now().date()

    hour, minute = SLOT_TIMES[slot_type]
    dt = datetime(base_date.year, base_date.month, base_date.day, hour, minute)
    return dt.strftime("%Y-%m-%dT%H:%M")


def check_lead_eligibility(conn, email: str) -> tuple[bool, str | None]:
    """Re-checked right before sending each email."""
    email_norm = email.strip().lower()

    suppressed = conn.execute(
        "SELECT reason FROM suppression_list WHERE lower(email) = ?",
        (email_norm,),
    ).fetchone()
    if suppressed:
        return False, f"On suppression list ({suppressed['reason']})"

    lead = conn.execute(
        "SELECT status FROM leads WHERE lower(email) = ?",
        (email_norm,),
    ).fetchone()
    if not lead:
        return False, "Lead not found"

    if lead["status"] in ("unsubscribed", "replied", "bounced"):
        return False, f"Lead status is '{lead['status']}'"

    return True, None


def dispatch_due_emails(force_all_scheduled: bool = False):
    conn = get_db()
    cur = conn.cursor()
    now_str = datetime.now().strftime("%Y-%m-%dT%H:%M")

    if force_all_scheduled:
        due_campaigns = cur.execute(
            "SELECT * FROM campaigns WHERE status IN ('scheduled', 'processing')"
        ).fetchall()
    else:
        due_campaigns = cur.execute(
            "SELECT * FROM campaigns WHERE status IN ('scheduled', 'processing') AND scheduled_for <= ?",
            (now_str,),
        ).fetchall()

    processed_count = 0

    for camp in due_campaigns:
        cur.execute("UPDATE campaigns SET status = 'processing' WHERE id = ?", (camp["id"],))
        pending_items = cur.execute(
            "SELECT * FROM campaign_deliveries WHERE campaign_id = ? AND delivery_status = 'pending' ORDER BY id ASC",
            (camp["id"],),
        ).fetchall()

        for item in pending_items:
            eligible, reason = check_lead_eligibility(conn, item["email"])
            ts = datetime.now().isoformat(timespec="seconds")

            if eligible:
                # Simulated email send (replace with smtplib/SendGrid/SES in production)
                cur.execute(
                    """
                    UPDATE campaign_deliveries
                    SET delivery_status = 'sent', skip_reason = NULL, processed_at = ?
                    WHERE id = ?
                    """,
                    (ts, item["id"]),
                )
            else:
                cur.execute(
                    """
                    UPDATE campaign_deliveries
                    SET delivery_status = 'skipped', skip_reason = ?, processed_at = ?
                    WHERE id = ?
                    """,
                    (reason, ts, item["id"]),
                )
            processed_count += 1

        remaining = cur.execute(
            "SELECT COUNT(*) AS cnt FROM campaign_deliveries WHERE campaign_id = ? AND delivery_status = 'pending'",
            (camp["id"],),
        ).fetchone()["cnt"]

        if remaining == 0:
            cur.execute("UPDATE campaigns SET status = 'completed' WHERE id = ?", (camp["id"],))

    conn.commit()
    conn.close()
    return processed_count


def background_worker():
    while True:
        try:
            dispatch_due_emails(force_all_scheduled=False)
        except Exception as exc:
            print(f"[Dispatcher Error] {exc}")
        time.sleep(5)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/dashboard", methods=["GET"])
def dashboard():
    conn = get_db()
    leads = [dict(r) for r in conn.execute("SELECT * FROM leads ORDER BY id DESC").fetchall()]
    suppression = [dict(r) for r in conn.execute("SELECT * FROM suppression_list ORDER BY id DESC").fetchall()]
    campaigns = [dict(r) for r in conn.execute("SELECT * FROM campaigns ORDER BY id DESC").fetchall()]
    deliveries = [
        dict(r)
        for r in conn.execute("""
            SELECT d.*, c.name AS campaign_name, c.subject
            FROM campaign_deliveries d
            JOIN campaigns c ON c.id = d.campaign_id
            ORDER BY d.id DESC
        """).fetchall()
    ]
    conn.close()
    return jsonify({
        "leads": leads,
        "suppression": suppression,
        "campaigns": campaigns,
        "deliveries": deliveries,
    })


@app.route("/api/leads", methods=["POST"])
def add_lead():
    data = request.get_json(force=True)
    email = (data.get("email") or "").strip().lower()
    name = (data.get("name") or email.split("@")[0]).strip()
    if not email:
        return jsonify({"error": "Email is required"}), 400

    now = datetime.now().isoformat(timespec="seconds")
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO leads (email, name, status, updated_at) VALUES (?, ?, 'active', ?)",
            (email, name, now),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({"error": "Lead already exists"}), 409
    conn.close()
    return jsonify({"message": "Lead added"}), 201


@app.route("/api/leads/<int:lead_id>/event", methods=["POST"])
def lead_event(lead_id: int):
    data = request.get_json(force=True)
    event = data.get("event")
    if event not in ("active", "unsubscribed", "replied", "bounced"):
        return jsonify({"error": "Invalid event"}), 400

    now = datetime.now().isoformat(timespec="seconds")
    conn = get_db()
    lead = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
    if not lead:
        conn.close()
        return jsonify({"error": "Lead not found"}), 404

    conn.execute(
        "UPDATE leads SET status = ?, updated_at = ? WHERE id = ?",
        (event, now, lead_id),
    )
    if event == "unsubscribed":
        conn.execute(
            "INSERT OR IGNORE INTO suppression_list (email, reason, added_at) VALUES (?, 'unsubscribed', ?)",
            (lead["email"].lower(), now),
        )
    conn.commit()
    conn.close()
    return jsonify({"message": f"Lead marked as {event}"})


@app.route("/api/suppression", methods=["POST"])
def add_suppression():
    data = request.get_json(force=True)
    email = (data.get("email") or "").strip().lower()
    reason = (data.get("reason") or "do_not_contact").strip()
    if not email:
        return jsonify({"error": "Email is required"}), 400

    now = datetime.now().isoformat(timespec="seconds")
    conn = get_db()
    conn.execute(
        """
        INSERT INTO suppression_list (email, reason, added_at) VALUES (?, ?, ?)
        ON CONFLICT(email) DO UPDATE SET reason = excluded.reason, added_at = excluded.added_at
        """,
        (email, reason, now),
    )
    conn.commit()
    conn.close()
    return jsonify({"message": "Added to suppression list"}), 201


@app.route("/api/suppression/<int:supp_id>", methods=["DELETE"])
def remove_suppression(supp_id: int):
    conn = get_db()
    conn.execute("DELETE FROM suppression_list WHERE id = ?", (supp_id,))
    conn.commit()
    conn.close()
    return jsonify({"message": "Removed from suppression list"})


@app.route("/api/campaigns", methods=["POST"])
def create_campaign():
    data = request.get_json(force=True)
    name = (data.get("name") or "").strip()
    subject = (data.get("subject") or "").strip()
    body = (data.get("body") or "").strip()
    slot_type = (data.get("slot_type") or "morning").strip()
    date_str = data.get("date")
    custom_datetime = data.get("custom_datetime")

    if not name or not subject or not body:
        return jsonify({"error": "Name, subject, and body are required"}), 400

    try:
        scheduled_for = resolve_schedule_datetime(slot_type, date_str, custom_datetime)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    now = datetime.now().isoformat(timespec="seconds")
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO campaigns (name, subject, body, slot_type, scheduled_for, status, created_at)
        VALUES (?, ?, ?, ?, ?, 'scheduled', ?)
        """,
        (name, subject, body, slot_type, scheduled_for, now),
    )
    campaign_id = cur.lastrowid

    # Queue all current leads (eligibility is NOT finalized here—it's re-checked at send time)
    leads = cur.execute("SELECT id, email FROM leads").fetchall()
    for lead in leads:
        cur.execute(
            """
            INSERT INTO campaign_deliveries (campaign_id, lead_id, email, delivery_status)
            VALUES (?, ?, ?, 'pending')
            """,
            (campaign_id, lead["id"], lead["email"].lower()),
        )

    conn.commit()
    conn.close()
    return jsonify({"message": "Campaign scheduled", "id": campaign_id, "scheduled_for": scheduled_for}), 201


@app.route("/api/dispatch/run", methods=["POST"])
def run_dispatch_now():
    data = request.get_json(silent=True) or {}
    force_all = bool(data.get("force_all", True))
    count = dispatch_due_emails(force_all_scheduled=force_all)
    return jsonify({"message": f"Processed {count} queued email(s)"})


if __name__ == "__main__":
    init_db()
    worker = threading.Thread(target=background_worker, daemon=True)
    worker.start()
    app.run(host="127.0.0.1", port=5000, debug=False)