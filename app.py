"""Kenyatta University Student ID Replacement System (Flask)."""

import csv
import hashlib
import hmac
import io
import os
import re
import secrets
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta
from functools import wraps

import click
from flask import (
    Flask, Response, abort, flash, g, redirect, render_template, request,
    send_from_directory, session, url_for,
)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

import notifications

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_env_file(path):
    """Read KEY=VALUE settings from a .env file (real environment variables win)."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env_file(os.path.join(BASE_DIR, ".env"))

DATABASE = os.path.join(BASE_DIR, "idreplacement.db")
UPLOAD_FOLDER = os.path.join(BASE_DIR, "uploads")
OUTBOX_FOLDER = os.path.join(BASE_DIR, "outbox")  # emails land here when MAIL_SERVER isn't set
COLLECTION_POINT = os.environ.get("ID_COLLECTION_POINT", "the Student ID office")

PHOTO_EXTENSIONS = {"jpg", "jpeg", "png"}
REASONS = {"lost": "Lost", "stolen": "Stolen", "damaged": "Damaged"}
# KU registration numbers look like E35/1234/2022 or J17S/12345/2021
REG_NO_PATTERN = re.compile(r"^[A-Z][A-Z0-9]{1,4}/(\d{3,6})/(\d{4})$")
# Every student uses their university email: <middle part of reg no>.<year>@students.ku.ac.ke,
# e.g. E35/1234/2022 -> 1234.2022@students.ku.ac.ke
STUDENT_EMAIL_DOMAIN = os.environ.get("STUDENT_EMAIL_DOMAIN", "").strip().lower() or "students.ku.ac.ke"
# The admission year (last part of the reg no) must be this year or at most this many years earlier.
MAX_YEARS_SINCE_ADMISSION = int(os.environ.get("MAX_YEARS_SINCE_ADMISSION", "10"))
# Kenyan mobile numbers: 07XXXXXXXX, 010XXXXXXX or 011XXXXXXX (also accepted as +254... / 254...).
PHONE_PATTERN = re.compile(r"^0(?:7\d{8}|1[01]\d{7})$")

# Email verification codes sent after registering.
VERIFY_CODE_LIFETIME = timedelta(minutes=15)
VERIFY_MAX_ATTEMPTS = 5
VERIFY_RESEND_COOLDOWN = timedelta(seconds=60)

# Workflow: which statuses an application can move to from each status.
STATUSES = ["Submitted", "Approved", "Rejected", "Printed", "Collected"]
TRANSITIONS = {
    "Submitted": ["Approved", "Rejected"],
    "Approved": ["Printed", "Rejected"],
    "Printed": ["Collected"],
    "Rejected": [],
    "Collected": [],
}
# Statuses that mean the application is finished; a student may then apply again.
CLOSED_STATUSES = ("Rejected", "Collected")

# ---- Fees. The replacement fee is charged to the student's university fee account.
# Fee balances: a POSITIVE balance means the student owes the university; NEGATIVE means credit.
REPLACEMENT_FEE = int(os.environ.get("ID_REPLACEMENT_FEE", "1000"))
# Fee status of an application.
FEE_PAID, FEE_DUE, FEE_REVERSED = "Paid", "Payment due", "Reversed"
FEE_STATUSES = [FEE_PAID, FEE_DUE, FEE_REVERSED]


def parse_bank_accounts(text):
    """KU_BANK_ACCOUNTS=Bank|Branch|Account name|Account number;Bank|Branch|..."""
    accounts = []
    for item in text.split(";"):
        parts = [p.strip() for p in item.split("|")]
        if len(parts) == 4 and all(parts):
            accounts.append(dict(zip(("bank", "branch", "name", "number"), parts)))
    return accounts


# University bank accounts students pay into. The default is a clearly fake example:
# put the real accounts in .env before anyone pays real money.
BANK_ACCOUNTS = parse_bank_accounts(os.environ.get("KU_BANK_ACCOUNTS", ""))
BANK_ACCOUNTS_ARE_EXAMPLE = not BANK_ACCOUNTS
if BANK_ACCOUNTS_ARE_EXAMPLE:
    BANK_ACCOUNTS = parse_bank_accounts("Example Bank|Example branch|Kenyatta University|0000000000")

# eCitizen, the government payment portal. Students pay there and report the eCitizen receipt
# number; finance confirms it against the eCitizen statement (no API keys are needed for this).
ECITIZEN = "eCitizen"
ECITIZEN_ENABLED = os.environ.get("ECITIZEN_ENABLED", "1").strip().lower() not in ("0", "no", "false", "off")
ECITIZEN_URL = os.environ.get("ECITIZEN_URL", "").strip() or "https://www.ecitizen.go.ke"
ECITIZEN_SERVICE_IS_EXAMPLE = not os.environ.get("ECITIZEN_SERVICE", "").strip()
ECITIZEN_SERVICE = os.environ.get("ECITIZEN_SERVICE", "").strip() or "Kenyatta University > Student ID replacement"

# Staff roles: what each kind of staff login can do.
STAFF_ROLES = {
    "admin": "Administrator: applications, fee accounts and staff logins",
    "registry": "Registry: review and process ID applications",
    "finance": "Finance: load fee balances and confirm bank payments",
}
APPLICATION_ROLES = ("admin", "registry")
FINANCE_ROLES = ("admin", "finance")

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY", "dev-change-me"),
    MAX_CONTENT_LENGTH=5 * 1024 * 1024,  # 5 MB per request
    MAIL_ASYNC=True,  # send emails in the background so pages stay fast
    EMAIL_VERIFICATION=True,  # students must confirm their email with a code before logging in
)
# Behind a hosting proxy (PythonAnywhere, Render), use its https address in email links.
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
os.makedirs(UPLOAD_FOLDER, exist_ok=True)


# ---------------------------------------------------------------- database
SCHEMA = """
CREATE TABLE IF NOT EXISTS students (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    reg_no        TEXT UNIQUE NOT NULL,
    full_name     TEXT NOT NULL,
    email         TEXT NOT NULL,
    phone         TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS applications (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id      INTEGER NOT NULL REFERENCES students(id),
    reference       TEXT UNIQUE NOT NULL,
    reason          TEXT NOT NULL,
    description     TEXT,
    photo_file      TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'Submitted',
    submitted_at    TEXT NOT NULL,
    admin_note      TEXT,
    updated_at      TEXT
);
CREATE TABLE IF NOT EXISTS admins (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT UNIQUE NOT NULL,
    full_name     TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'admin'   -- admin, registry or finance
);
CREATE TABLE IF NOT EXISTS status_history (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER NOT NULL REFERENCES applications(id),
    old_status     TEXT,
    new_status     TEXT NOT NULL,
    note           TEXT,
    changed_by     TEXT NOT NULL,
    changed_at     TEXT NOT NULL
);
-- Old M-Pesa payment records from earlier versions. No longer used; kept so old data isn't lost.
CREATE TABLE IF NOT EXISTS payments (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER NOT NULL REFERENCES applications(id),
    mpesa_code     TEXT UNIQUE NOT NULL,
    amount         INTEGER NOT NULL,
    phone          TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'Pending',
    note           TEXT,
    submitted_at   TEXT NOT NULL,
    reviewed_by    TEXT,
    reviewed_at    TEXT
);
CREATE TABLE IF NOT EXISTS notifications (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER REFERENCES applications(id),
    to_email       TEXT NOT NULL,
    subject        TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'Queued',
    error          TEXT,
    created_at     TEXT NOT NULL,
    sent_at        TEXT
);
CREATE TABLE IF NOT EXISTS password_resets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id  INTEGER NOT NULL REFERENCES students(id),
    token_hash  TEXT UNIQUE NOT NULL,   -- only a hash is stored, never the link itself
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    used_at     TEXT
);
CREATE TABLE IF NOT EXISTS email_verifications (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id  INTEGER NOT NULL REFERENCES students(id),
    code_hash   TEXT NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    used_at     TEXT
);
-- Fee balance per registration number, loaded and kept up to date by the finance office.
-- balance > 0: the student owes the university.  balance < 0: the student has credit.
CREATE TABLE IF NOT EXISTS fee_accounts (
    reg_no        TEXT PRIMARY KEY,
    student_name  TEXT,
    balance       INTEGER NOT NULL DEFAULT 0,
    updated_at    TEXT NOT NULL,
    updated_by    TEXT NOT NULL
);
-- Every change to a fee balance, so finance can always see how a balance came about.
CREATE TABLE IF NOT EXISTS fee_transactions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    reg_no         TEXT NOT NULL,
    kind           TEXT NOT NULL,      -- Statement upload, ID replacement fee, Fee reversal, Bank payment, Adjustment
    amount         INTEGER NOT NULL,   -- change to the balance: + charge, - payment or credit
    balance_after  INTEGER NOT NULL,
    reference      TEXT,
    application_id INTEGER,
    created_by     TEXT NOT NULL,
    created_at     TEXT NOT NULL
);
-- "I've paid" notices: a student reports a bank payment; finance confirms it against the bank statement.
CREATE TABLE IF NOT EXISTS payment_notices (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER NOT NULL REFERENCES applications(id),
    reg_no         TEXT NOT NULL,
    bank           TEXT NOT NULL,
    reference      TEXT NOT NULL,
    amount         INTEGER NOT NULL,
    paid_on        TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'Pending',   -- Pending, Confirmed, Rejected
    note           TEXT,
    created_at     TEXT NOT NULL,
    reviewed_by    TEXT,
    reviewed_at    TEXT
);
"""

RESET_LINK_LIFETIME = timedelta(hours=1)
RESET_EMAIL_COOLDOWN = timedelta(minutes=2)  # stops someone flooding a student's inbox

# Latest "I've paid" notice for each application (a student may report again after a rejection).
LATEST_NOTICE = """
    (SELECT {col} FROM payment_notices n WHERE n.application_id = a.id ORDER BY n.id DESC LIMIT 1)
"""
APP_FEE_COLUMNS = (", " + LATEST_NOTICE.format(col="status") + " AS notice_status, "
                   + LATEST_NOTICE.format(col="note") + " AS notice_note, "
                   + "(SELECT balance FROM fee_accounts f WHERE f.reg_no = s.reg_no) AS fee_balance")


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    with sqlite3.connect(DATABASE) as db:
        db.executescript(SCHEMA)
        # Add columns introduced after the first version to existing databases.
        cols = {r[1] for r in db.execute("PRAGMA table_info(applications)")}
        for col in ("admin_note", "updated_at"):
            if col not in cols:
                db.execute(f"ALTER TABLE applications ADD COLUMN {col} TEXT")
        for col, kind in (("fee_status", "TEXT"), ("fee_charged", "INTEGER"), ("fee_outstanding", "INTEGER")):
            if col not in cols:
                db.execute(f"ALTER TABLE applications ADD COLUMN {col} {kind}")
        # Applications from the M-Pesa version: a verified M-Pesa payment counts as paid;
        # any other open application still owes the fee (finance can record a bank payment).
        db.execute(
            "UPDATE applications SET fee_status = ?, fee_charged = ?, fee_outstanding = 0 WHERE fee_status IS NULL"
            " AND EXISTS (SELECT 1 FROM payments p WHERE p.application_id = applications.id AND p.status = 'Verified')",
            (FEE_PAID, REPLACEMENT_FEE))
        db.execute(
            "UPDATE applications SET fee_status = ?, fee_charged = ?, fee_outstanding = ? WHERE fee_status IS NULL"
            " AND status NOT IN (?, ?)", (FEE_DUE, REPLACEMENT_FEE, REPLACEMENT_FEE, *CLOSED_STATUSES))
        if "email_verified_at" not in {r[1] for r in db.execute("PRAGMA table_info(students)")}:
            db.execute("ALTER TABLE students ADD COLUMN email_verified_at TEXT")
        if "role" not in {r[1] for r in db.execute("PRAGMA table_info(admins)")}:
            db.execute("ALTER TABLE admins ADD COLUMN role TEXT NOT NULL DEFAULT 'admin'")
        # Students now use their university email (1234.2022@students.ku.ac.ke); move older accounts over.
        for student_id, reg_no, old_email in db.execute("SELECT id, reg_no, email FROM students").fetchall():
            email = school_email(reg_no)
            if email and email != old_email and not db.execute(
                    "SELECT 1 FROM students WHERE email = ?", (email,)).fetchone():
                db.execute("UPDATE students SET email = ? WHERE id = ?", (email, student_id))


# ---------------------------------------------------------------- helpers
def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "student_id" not in session:
            flash("Please log in first.", "error")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def load_staff_role():
    """Look up the logged-in staff member's role (it can change, or the account can be removed)."""
    row = get_db().execute("SELECT role FROM admins WHERE id = ?", (session["admin_id"],)).fetchone()
    session["staff_role"] = row["role"] if row else None
    return session["staff_role"]


def staff_required(*roles):
    """Allow only logged-in staff whose role is in `roles`."""
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if "admin_id" in session and not load_staff_role():
                session.clear()  # the staff login was removed
            if "admin_id" not in session:
                flash("Please log in as staff first.", "error")
                return redirect(url_for("admin_login"))
            if session.get("staff_role") not in roles:
                flash("Your staff account doesn't have access to that page.", "error")
                return redirect(url_for("staff_home"))
            return view(*args, **kwargs)
        return wrapped
    return decorator


admin_required = staff_required(*APPLICATION_ROLES)   # registry work: applications
finance_required = staff_required(*FINANCE_ROLES)     # finance work: fee accounts


def current_student():
    return get_db().execute(
        "SELECT * FROM students WHERE id = ?", (session["student_id"],)
    ).fetchone()


def current_admin():
    return get_db().execute(
        "SELECT * FROM admins WHERE id = ?", (session["admin_id"],)
    ).fetchone()


def save_upload(file, allowed):
    """Save an uploaded file under a random name. Returns the name or None."""
    if not file or not file.filename:
        return None
    ext = secure_filename(file.filename).rsplit(".", 1)[-1].lower()
    if ext not in allowed:
        raise ValueError(f"File type .{ext} not allowed (use {', '.join(sorted(allowed))}).")
    name = f"{uuid.uuid4().hex}.{ext}"
    file.save(os.path.join(UPLOAD_FOLDER, name))
    return name


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def normalize_phone(phone):
    """Turn '+254 712 345 678', '254712345678' or '0712-345-678' into '0712345678'."""
    phone = re.sub(r"[\s\-()]", "", phone or "")
    if phone.startswith("+254"):
        phone = "0" + phone[4:]
    elif phone.startswith("254") and len(phone) == 12:
        phone = "0" + phone[3:]
    return phone


def valid_phone(phone):
    return bool(PHONE_PATTERN.match(phone))


def reg_no_errors(reg_no):
    """Check the format of a registration number and that its admission year is believable."""
    match = REG_NO_PATTERN.match(reg_no)
    if not match:
        return ["Registration number should look like E35/1234/2022."]
    year, this_year = int(match.group(2)), datetime.now().year
    if year > this_year:
        return [f"The admission year in your registration number ({year}) can't be later than {this_year}."]
    if year < this_year - MAX_YEARS_SINCE_ADMISSION:
        return [f"The admission year in your registration number ({year}) is too far back. "
                f"Only students admitted in {this_year - MAX_YEARS_SINCE_ADMISSION} or later can apply."]
    return []


def school_email(reg_no):
    """The university email for a registration number: E35/1234/2022 -> 1234.2022@students.ku.ac.ke."""
    match = REG_NO_PATTERN.match(reg_no.strip().upper())
    return f"{match.group(1)}.{match.group(2)}@{STUDENT_EMAIL_DOMAIN}" if match else None


def find_student(identifier):
    """Look a student up by registration number or university email address."""
    identifier = identifier.strip()
    db = get_db()
    if "@" in identifier:
        return db.execute("SELECT * FROM students WHERE email = ?", (identifier.lower(),)).fetchone()
    return db.execute("SELECT * FROM students WHERE reg_no = ?", (identifier.upper(),)).fetchone()


def mask_email(email):
    """jane.wanjiru@example.com -> ja********@example.com"""
    name, _, domain = email.partition("@")
    return name[:2] + "*" * max(len(name) - 2, 1) + "@" + domain


def verification_hash(student_id, code):
    return hmac.new(app.config["SECRET_KEY"].encode(), f"{student_id}:{code}".encode(), "sha256").hexdigest()


def latest_verification(student_id):
    return get_db().execute(
        "SELECT * FROM email_verifications WHERE student_id = ? AND used_at IS NULL ORDER BY id DESC LIMIT 1",
        (student_id,),
    ).fetchone()


def send_verification_code(student):
    """Email a new 6-digit code to the student, cancelling any earlier code."""
    db = get_db()
    code = f"{secrets.randbelow(10**6):06d}"
    created = datetime.now()
    db.execute("UPDATE email_verifications SET used_at = ? WHERE student_id = ? AND used_at IS NULL",
               (now(), student["id"]))
    db.execute(
        "INSERT INTO email_verifications (student_id, code_hash, created_at, expires_at) VALUES (?, ?, ?, ?)",
        (student["id"], verification_hash(student["id"], code), created.isoformat(timespec="seconds"),
         (created + VERIFY_CODE_LIFETIME).isoformat(timespec="seconds")),
    )
    db.commit()
    send_email(
        student["email"], f"Your verification code: {code}",
        f"Dear {student['full_name']},\n\n"
        f"Your verification code is: {code}\n\n"
        f"Enter it on the verification page to finish setting up your account for {student['reg_no']}. "
        f"The code expires in {int(VERIFY_CODE_LIFETIME.total_seconds() // 60)} minutes.\n\n"
        "If you didn't create this account, you can ignore this email.",
    )
    if not notifications.mail_configured():
        # No email account is set up on this server, so nobody would receive the code.
        flash(f"Email sending isn't set up on this server yet, so here is your code: {code}", "info")


def start_verification(student):
    """Send the student to the verification page, emailing a code if they don't have a live one."""
    messages = session.get("_flashes")  # keep messages already flashed on this request
    session.clear()
    if messages:
        session["_flashes"] = messages
    session["verify_id"] = student["id"]
    row = latest_verification(student["id"])
    if not row or datetime.fromisoformat(row["expires_at"]) < datetime.now() or row["attempts"] >= VERIFY_MAX_ATTEMPTS:
        send_verification_code(student)
    return redirect(url_for("verify_email"))


# ---------------------------------------------------------------- fee accounts
def parse_amount(text):
    """'1,500' -> 1500, '-2000' -> -2000, '(2,000)' -> -2000 (accounting style). None if invalid."""
    text = (text or "").strip().replace(",", "").replace("KES", "").replace("Ksh", "").strip()
    negative = text.startswith("(") and text.endswith(")")
    text = text.strip("()").strip()
    if not re.fullmatch(r"-?\d+(\.\d{1,2})?", text):
        return None
    value = round(float(text))
    return -value if negative else value


def fee_account(reg_no):
    return get_db().execute("SELECT * FROM fee_accounts WHERE reg_no = ?", (reg_no,)).fetchone()


def post_fee(reg_no, amount, kind, by, reference=None, app_id=None):
    """Change a fee balance and record why. amount > 0 charges the student, < 0 credits them.

    Returns the new balance. The caller commits."""
    db = get_db()
    balance = db.execute("SELECT balance FROM fee_accounts WHERE reg_no = ?", (reg_no,)).fetchone()["balance"] + amount
    db.execute("UPDATE fee_accounts SET balance = ?, updated_at = ?, updated_by = ? WHERE reg_no = ?",
               (balance, now(), by, reg_no))
    db.execute(
        "INSERT INTO fee_transactions (reg_no, kind, amount, balance_after, reference, application_id, created_by, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (reg_no, kind, amount, balance, reference, app_id, by, now()),
    )
    return balance


def set_fee_balance(reg_no, new_balance, kind, by, name=None, reference=None):
    """Create the account if needed and set its balance (e.g. from the finance office's statement).

    Returns (created, change)."""
    db = get_db()
    account = fee_account(reg_no)
    created = account is None
    if created:
        db.execute("INSERT INTO fee_accounts (reg_no, student_name, balance, updated_at, updated_by)"
                   " VALUES (?, ?, 0, ?, ?)", (reg_no, name, now(), by))
        old = 0
    else:
        old = account["balance"]
        if name:
            db.execute("UPDATE fee_accounts SET student_name = ? WHERE reg_no = ?", (name, reg_no))
    change = new_balance - old
    if change or created:
        post_fee(reg_no, change, kind, by, reference)
    return created, change


def fee_preview(balance):
    """What applying would do to a fee account: (credit_used, to_pay, balance_after).

    Credit (a negative balance) pays the fee first. Whatever it doesn't cover is added to the
    balance and must be paid; only the ID fee is demanded, not any older arrears."""
    credit_used = min(REPLACEMENT_FEE, max(0, -balance))
    return credit_used, REPLACEMENT_FEE - credit_used, balance + REPLACEMENT_FEE


def due_application(reg_no):
    """The student's open application that still owes its fee, or None."""
    return get_db().execute(
        "SELECT a.* FROM applications a JOIN students s ON s.id = a.student_id"
        " WHERE s.reg_no = ? AND a.fee_status = ? AND a.status NOT IN (?, ?) ORDER BY a.id LIMIT 1",
        (reg_no, FEE_DUE, *CLOSED_STATUSES),
    ).fetchone()


def settle_fees(reg_no, by, paid=0):
    """Apply a payment of `paid` to the open application's fee, and mark it paid once covered.

    The fee also counts as paid if the fee account is no longer in debt (the balance, which
    includes the fee, is zero or credit). Commits. Returns (application, cleared) or (None, False)."""
    application = due_application(reg_no)
    if not application:
        get_db().commit()
        return None, False
    db = get_db()
    outstanding = max(0, application["fee_outstanding"] - max(paid, 0))
    account = fee_account(reg_no)
    if account and account["balance"] <= 0:
        outstanding = 0
    cleared = outstanding == 0
    db.execute("UPDATE applications SET fee_outstanding = ?, fee_status = ?, updated_at = ? WHERE id = ?",
               (outstanding, FEE_PAID if cleared else FEE_DUE, now(), application["id"]))
    if cleared:
        log_history(application["id"], None, "Fee paid", by,
                    f"Fee account balance KES {account['balance']:,}" if account else None)
    db.commit()
    return db.execute("SELECT * FROM applications WHERE id = ?", (application["id"],)).fetchone(), cleared


def payment_instructions(reg_no, to_pay):
    lines = [f"Please pay KES {to_pay:,}" + (" in one of these ways." if ECITIZEN_ENABLED else
             " into one of the university accounts below.")]
    if ECITIZEN_ENABLED:
        lines += ["", f"On eCitizen ({ECITIZEN_URL}): log in, open {ECITIZEN_SERVICE}, "
                      f"enter your registration number {reg_no} and pay. Keep the eCitizen receipt number.",
                  "", "Or at the bank, using your registration number as the payment reference:"]
    else:
        lines.append(f"Use your registration number {reg_no} as the payment reference:")
    lines += [f"  - {a['bank']}, {a['branch']} branch. Account name: {a['name']}. Account number: {a['number']}"
              for a in BANK_ACCOUNTS]
    lines += ["", "Then log in and click \"I've paid\" with the eCitizen receipt number or the bank's "
                  "transaction reference, so the finance office can match your payment."
              if ECITIZEN_ENABLED else
              "Then log in and click \"I've paid\" with the bank's transaction reference, "
              "so the finance office can match your payment."]
    return "\n".join(lines)


def payment_channels():
    """Where a student can say they paid: eCitizen (if offered) and each bank."""
    return ([ECITIZEN] if ECITIZEN_ENABLED else []) + [a["bank"] for a in BANK_ACCOUNTS]


def describe_balance(balance):
    if balance is None:
        return "Not loaded yet"
    if balance > 0:
        return f"You owe KES {balance:,}"
    if balance < 0:
        return f"Credit of KES {-balance:,}"
    return "KES 0 (fully paid)"


def log_history(app_id, old_status, new_status, by, note=None):
    get_db().execute(
        "INSERT INTO status_history (application_id, old_status, new_status, note, changed_by, changed_at)"
        " VALUES (?, ?, ?, ?, ?, ?)", (app_id, old_status, new_status, note, by, now()),
    )


def notify(app_id, event, **fields):
    """Email the student about an event on their application (see notifications.MESSAGES).

    Call this after db.commit(): it records the email and sends it in the background.
    """
    db = get_db()
    row = db.execute(
        "SELECT a.reference, s.email, s.full_name FROM applications a"
        " JOIN students s ON s.id = a.student_id WHERE a.id = ?", (app_id,)
    ).fetchone()
    subject, body = notifications.MESSAGES[event]
    body = body.format(reference=row["reference"], collection_point=COLLECTION_POINT, **fields)
    send_email(row["email"], f"{subject} - {row['reference']}",
               f"Dear {row['full_name']},\n\n{body}\n\n"
               f"Track your application: {url_for('dashboard', _external=True)}",
               app_id)


def send_email(to, subject, body, app_id=None):
    """Record an email in the notifications table and send it (in the background by default)."""
    db = get_db()
    cur = db.execute(
        "INSERT INTO notifications (application_id, to_email, subject, created_at) VALUES (?, ?, ?, ?)",
        (app_id, to, subject, now()),
    )
    db.commit()
    args = (DATABASE, OUTBOX_FOLDER, cur.lastrowid, notifications.build_message(to, subject, body))
    if app.config["MAIL_ASYNC"]:
        threading.Thread(target=notifications.deliver, args=args, daemon=True).start()
    else:
        notifications.deliver(*args)


@app.context_processor
def template_globals():
    return {"reasons": REASONS, "statuses": STATUSES, "fee": REPLACEMENT_FEE,
            "bank_accounts": BANK_ACCOUNTS, "bank_accounts_are_example": BANK_ACCOUNTS_ARE_EXAMPLE,
            "ecitizen_enabled": ECITIZEN_ENABLED, "ecitizen_url": ECITIZEN_URL, "ECITIZEN": ECITIZEN,
            "ecitizen_service": ECITIZEN_SERVICE, "ecitizen_is_example": ECITIZEN_SERVICE_IS_EXAMPLE,
            "payment_channels": payment_channels(),
            "staff_role": session.get("staff_role"), "describe_balance": describe_balance,
            "FEE_PAID": FEE_PAID, "FEE_DUE": FEE_DUE, "FEE_REVERSED": FEE_REVERSED,
            "can_apps": session.get("staff_role") in APPLICATION_ROLES,
            "can_finance": session.get("staff_role") in FINANCE_ROLES}


# ---------------------------------------------------------------- student routes
@app.route("/")
def index():
    if "student_id" in session:
        return redirect(url_for("dashboard"))
    if "admin_id" in session:
        return redirect(url_for("staff_home"))
    return render_template("index.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        f = request.form
        reg_no = f.get("reg_no", "").strip().upper()
        full_name = f.get("full_name", "").strip()
        email = school_email(reg_no)
        phone = normalize_phone(f.get("phone", ""))
        password = f.get("password", "")
        db = get_db()

        errors = reg_no_errors(reg_no)
        if len(full_name.split()) < 2:
            errors.append("Enter your full name (at least two names).")
        if email and db.execute("SELECT 1 FROM students WHERE email = ? AND reg_no != ?",
                                (email, reg_no)).fetchone():
            errors.append(f"An account already uses the university email {email}. "
                          "Check your registration number, or contact the Student ID office.")
        if not valid_phone(phone):
            errors.append("Enter a valid Kenyan mobile number: 07XXXXXXXX or 01XXXXXXXX.")
        if len(password) < 6:
            errors.append("Password must be at least 6 characters.")
        if password != f.get("confirm", ""):
            errors.append("Passwords do not match.")

        if not errors:
            try:
                cur = db.execute(
                    "INSERT INTO students (reg_no, full_name, email, phone, password_hash, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (reg_no, full_name, email, phone, generate_password_hash(password), now()),
                )
                db.commit()
                if not app.config["EMAIL_VERIFICATION"]:
                    flash("Account created. You can now log in.", "success")
                    return redirect(url_for("login"))
                student = db.execute("SELECT * FROM students WHERE id = ?", (cur.lastrowid,)).fetchone()
                flash(f"Account created. We've emailed a 6-digit code to {mask_email(email)}. "
                      "Enter it below to verify your email.", "success")
                return start_verification(student)
            except sqlite3.IntegrityError:
                errors.append("An account with that registration number already exists.")

        for e in errors:
            flash(e, "error")
    this_year = datetime.now().year
    return render_template("register.html", this_year=this_year, email_domain=STUDENT_EMAIL_DOMAIN,
                           min_year=this_year - MAX_YEARS_SINCE_ADMISSION)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        student = find_student(request.form.get("reg_no", ""))
        if student and check_password_hash(student["password_hash"], request.form.get("password", "")):
            if app.config["EMAIL_VERIFICATION"] and not student["email_verified_at"]:
                flash("Please verify your email address to finish setting up your account.", "info")
                return start_verification(student)
            session.clear()
            session["student_id"] = student["id"]
            return redirect(url_for("dashboard"))
        flash("Wrong registration number or password. "
              "If you've forgotten your password, click \"Forgot password?\" to reset it.", "error")
    return render_template("login.html")


def pending_student():
    """The student who is part-way through email verification, or None."""
    if "verify_id" not in session:
        return None
    return get_db().execute("SELECT * FROM students WHERE id = ?", (session["verify_id"],)).fetchone()


@app.route("/verify-email", methods=["GET", "POST"])
def verify_email():
    student = pending_student()
    if not student:
        return redirect(url_for("login"))

    if request.method == "POST":
        code = re.sub(r"\s", "", request.form.get("code", ""))
        row = latest_verification(student["id"])
        db = get_db()
        if not row or datetime.fromisoformat(row["expires_at"]) < datetime.now():
            flash("That code has expired. Click \"Send a new code\".", "error")
        elif row["attempts"] >= VERIFY_MAX_ATTEMPTS:
            flash("Too many wrong attempts. Click \"Send a new code\".", "error")
        elif not hmac.compare_digest(row["code_hash"], verification_hash(student["id"], code)):
            db.execute("UPDATE email_verifications SET attempts = attempts + 1 WHERE id = ?", (row["id"],))
            db.commit()
            left = VERIFY_MAX_ATTEMPTS - row["attempts"] - 1
            flash(f"That code is wrong. {left} attempt{'s' if left != 1 else ''} left." if left
                  else "That code is wrong. Click \"Send a new code\" to get another.", "error")
        else:
            db.execute("UPDATE email_verifications SET used_at = ? WHERE id = ?", (now(), row["id"]))
            db.execute("UPDATE students SET email_verified_at = ? WHERE id = ?", (now(), student["id"]))
            db.commit()
            session.clear()
            session["student_id"] = student["id"]
            flash("Email verified. Welcome!", "success")
            return redirect(url_for("dashboard"))
    return render_template("verify_email.html", student=student, masked=mask_email(student["email"]))


@app.route("/verify-email/resend", methods=["POST"])
def resend_verification():
    student = pending_student()
    if not student:
        return redirect(url_for("login"))
    row = get_db().execute(
        "SELECT created_at FROM email_verifications WHERE student_id = ? ORDER BY id DESC LIMIT 1",
        (student["id"],),
    ).fetchone()
    if row and datetime.fromisoformat(row["created_at"]) > datetime.now() - VERIFY_RESEND_COOLDOWN:
        flash("Please wait a minute before asking for another code.", "error")
    else:
        send_verification_code(student)
        flash(f"We've sent a new code to {mask_email(student['email'])}.", "success")
    return redirect(url_for("verify_email"))


@app.route("/verify-email/change", methods=["POST"])
def change_verification_reg_no():
    """Let a student fix a mistyped registration number (and so their university email) before verifying."""
    student = pending_student()
    if not student:
        return redirect(url_for("login"))
    reg_no = request.form.get("reg_no", "").strip().upper()
    db = get_db()
    errors = reg_no_errors(reg_no)
    email = school_email(reg_no)
    if errors:
        flash(errors[0], "error")
    elif db.execute("SELECT 1 FROM students WHERE (reg_no = ? OR email = ?) AND id != ?",
                    (reg_no, email, student["id"])).fetchone():
        flash("An account with that registration number already exists.", "error")
    else:
        db.execute("UPDATE students SET reg_no = ?, email = ? WHERE id = ?", (reg_no, email, student["id"]))
        db.commit()
        send_verification_code(db.execute("SELECT * FROM students WHERE id = ?", (student["id"],)).fetchone())
        flash(f"Registration number changed to {reg_no}. We've sent a new code to {email}.", "success")
    return redirect(url_for("verify_email"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def send_reset_link(student, requested_by=None):
    """Email a one-time password reset link and return it, or None if one was sent in the last few minutes."""
    db = get_db()
    last = db.execute(
        "SELECT created_at FROM password_resets WHERE student_id = ? ORDER BY id DESC LIMIT 1",
        (student["id"],),
    ).fetchone()
    if last and datetime.fromisoformat(last["created_at"]) > datetime.now() - RESET_EMAIL_COOLDOWN:
        return None
    token = secrets.token_urlsafe(32)
    created = datetime.now()
    db.execute(
        "INSERT INTO password_resets (student_id, token_hash, created_at, expires_at) VALUES (?, ?, ?, ?)",
        (student["id"], hash_token(token), created.isoformat(timespec="seconds"),
         (created + RESET_LINK_LIFETIME).isoformat(timespec="seconds")),
    )
    db.commit()
    link = url_for("reset_password", token=token, _external=True)
    why = (f"The Student ID office sent you this link to reset the password for {student['reg_no']}."
           if requested_by else f"We received a request to reset the password for {student['reg_no']}.")
    send_email(
        student["email"], "Reset your password",
        f"Dear {student['full_name']},\n\n{why}\n\n"
        f"Open this link to choose a new password (it works once, for 1 hour):\n{link}\n\n"
        "If you didn't ask for this, you can ignore this email. Your password won't change.",
    )
    return link


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        student = find_student(request.form.get("reg_no", ""))
        if student:
            send_reset_link(student)
        # Same message whether or not the account exists, so this page can't be
        # used to find out which registration numbers are registered.
        flash("If that account exists, we've emailed a password reset link to its university email "
              f"(e.g. 1234.2022@{STUDENT_EMAIL_DOMAIN}). Check your inbox and spam folder. "
              "The link works once, for 1 hour.", "success")
        return redirect(url_for("login"))
    return render_template("forgot_password.html", email_domain=STUDENT_EMAIL_DOMAIN)


@app.route("/admin/students/<int:student_id>/reset-password", methods=["POST"])
@admin_required
def staff_send_reset(student_id):
    """Staff send a reset link to a student who can't get into their account."""
    student = get_db().execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    if not student:
        abort(404)
    link = send_reset_link(student, requested_by=current_admin()["username"])
    if link and not notifications.mail_configured():
        # Nobody would receive the email, so give the link to staff to hand over in person
        # (after checking the student's identity).
        flash(f"Email sending isn't set up on this server yet. Check the student's identity, then give "
              f"them this one-time link (valid 1 hour): {link}", "info")
    elif link:
        flash(f"Password reset link emailed to {student['email']}.", "success")
    else:
        flash("A reset link was sent to this student a moment ago. Wait 2 minutes before sending another.", "error")
    app_id = request.form.get("app_id", type=int)
    return redirect(url_for("admin_application", app_id=app_id) if app_id else url_for("admin_dashboard"))


def valid_reset(token):
    """Return the password_resets row for a usable token, or None."""
    row = get_db().execute(
        "SELECT r.*, s.reg_no FROM password_resets r JOIN students s ON s.id = r.student_id"
        " WHERE r.token_hash = ?", (hash_token(token),)
    ).fetchone()
    if not row or row["used_at"] or datetime.fromisoformat(row["expires_at"]) < datetime.now():
        return None
    return row


@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    reset = valid_reset(token)
    if not reset:
        flash("That reset link is invalid or has expired. Please request a new one.", "error")
        return redirect(url_for("forgot_password"))

    if request.method == "POST":
        password = request.form.get("password", "")
        if len(password) < 6:
            flash("Password must be at least 6 characters.", "error")
        elif password != request.form.get("confirm", ""):
            flash("Passwords do not match.", "error")
        else:
            db = get_db()
            # Opening the emailed link also proves the student owns the email address.
            db.execute("UPDATE students SET password_hash = ?, email_verified_at = COALESCE(email_verified_at, ?)"
                       " WHERE id = ?", (generate_password_hash(password), now(), reset["student_id"]))
            # Use up this link and any other unused links for the same student.
            db.execute("UPDATE password_resets SET used_at = ? WHERE student_id = ? AND used_at IS NULL",
                       (now(), reset["student_id"]))
            db.commit()
            session.clear()
            flash("Your password has been changed. You can now log in.", "success")
            return redirect(url_for("login"))
    return render_template("reset_password.html", reg_no=reset["reg_no"])


@app.route("/dashboard")
@login_required
def dashboard():
    student = current_student()
    apps = get_db().execute(
        "SELECT a.*" + APP_FEE_COLUMNS + " FROM applications a JOIN students s ON s.id = a.student_id"
        " WHERE a.student_id = ? ORDER BY a.id DESC", (session["student_id"],),
    ).fetchall()
    return render_template("dashboard.html", student=student, apps=apps,
                           account=fee_account(student["reg_no"]), today=datetime.now().date().isoformat())


@app.route("/apply", methods=["GET", "POST"])
@login_required
def apply():
    db = get_db()
    student = current_student()
    open_app = db.execute(
        "SELECT reference FROM applications WHERE student_id = ? AND status NOT IN (?, ?)",
        (student["id"], *CLOSED_STATUSES),
    ).fetchone()
    if open_app:
        flash(f"You already have an application in progress ({open_app['reference']}).", "error")
        return redirect(url_for("dashboard"))
    account = fee_account(student["reg_no"])

    if request.method == "POST":
        reason = request.form.get("reason", "")
        description = request.form.get("description", "").strip()
        errors = []
        if not account:
            errors.append("Your fee account hasn't been loaded by the finance office yet, so the fee "
                          "can't be charged. Please try again later or contact the finance office.")
        if reason not in REASONS:
            errors.append("Choose a reason for replacement.")
        photo = None
        if not errors:
            try:
                photo = save_upload(request.files.get("photo"), PHOTO_EXTENSIONS)
            except ValueError as e:
                errors.append(str(e))
            else:
                if not photo:
                    errors.append("A passport photo is required.")

        if errors:
            if photo:  # don't leave orphaned files
                os.remove(os.path.join(UPLOAD_FOLDER, photo))
            for e in errors:
                flash(e, "error")
        else:
            credit_used, to_pay, _ = fee_preview(account["balance"])
            fee_status = FEE_PAID if to_pay == 0 else FEE_DUE
            reference = f"KU-IDR-{datetime.now():%Y%m%d}-{uuid.uuid4().hex[:6].upper()}"
            cur = db.execute(
                "INSERT INTO applications (student_id, reference, reason, description, photo_file,"
                " submitted_at, updated_at, fee_status, fee_charged, fee_outstanding)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (student["id"], reference, reason, description, photo, now(), now(),
                 fee_status, REPLACEMENT_FEE, to_pay),
            )
            balance = post_fee(student["reg_no"], REPLACEMENT_FEE, "ID replacement fee", student["reg_no"],
                               reference, cur.lastrowid)
            log_history(cur.lastrowid, None, "Submitted", student["reg_no"],
                        f"Fee KES {REPLACEMENT_FEE:,} charged to fee account; balance now KES {balance:,}")
            if fee_status == FEE_PAID:
                log_history(cur.lastrowid, None, "Fee paid", student["reg_no"],
                            f"Paid from fee account credit of KES {credit_used:,}")
            db.commit()
            if fee_status == FEE_PAID:
                fee_text = (f"The KES {REPLACEMENT_FEE:,} fee was paid from the credit on your fee account. "
                            f"Your fee balance is now {describe_balance(balance)[0].lower()}{describe_balance(balance)[1:]}. "
                            "Your application will now be reviewed by the registry.")
                flash(f"Application submitted. Your reference number is {reference}. The fee was paid "
                      "from your fee account credit.", "success")
            else:
                fee_text = (f"The KES {REPLACEMENT_FEE:,} replacement fee has been added to your fee account"
                            + (f" (KES {credit_used:,} was taken from your credit)" if credit_used else "")
                            + ".\n\n" + payment_instructions(student["reg_no"], to_pay)
                            + "\n\nThe registry will review your application once the fee is paid.")
                flash(f"Application submitted. Your reference number is {reference}. Please pay "
                      f"KES {to_pay:,} " + ("on eCitizen or " if ECITIZEN_ENABLED else "") + "into a university bank account, then click \"I've paid\".", "success")
            notify(cur.lastrowid, "Submitted", fee_text=fee_text)
            return redirect(url_for("dashboard"))

    preview = fee_preview(account["balance"]) if account else None
    return render_template("apply.html", student=student, account=account, preview=preview)


def check_bank_reference(text):
    return re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 /\-]{3,29}", text or "") is not None


@app.route("/applications/<int:app_id>/payment", methods=["GET", "POST"])
@login_required
def report_payment(app_id):
    """The student tells the finance office about a bank payment, so it can be matched to the statement."""
    if request.method == "GET":
        return redirect(url_for("dashboard") + "#pay")
    db = get_db()
    student = current_student()
    application = db.execute(
        "SELECT a.*" + APP_FEE_COLUMNS + " FROM applications a JOIN students s ON s.id = a.student_id"
        " WHERE a.id = ? AND a.student_id = ?", (app_id, student["id"]),
    ).fetchone()
    if not application:
        abort(404)
    if (application["status"] in CLOSED_STATUSES or application["fee_status"] != FEE_DUE
            or application["notice_status"] == "Pending"):
        flash("This application doesn't need a payment report right now.", "error")
        return redirect(url_for("dashboard"))

    f = request.form
    bank = f.get("bank", "").strip()
    bank_ref = f.get("reference", "").strip().upper()
    amount = parse_amount(f.get("amount"))
    paid_on = f.get("paid_on", "").strip()
    errors = []
    if bank not in payment_channels():
        errors.append("Choose how you paid: eCitizen or the bank you paid into." if ECITIZEN_ENABLED
                      else "Choose the bank you paid into.")
    if not check_bank_reference(bank_ref):
        errors.append("Enter the eCitizen receipt number (on your eCitizen receipt or email)." if bank == ECITIZEN
                      else "Enter the transaction reference printed on your bank slip or SMS (4 to 30 letters and numbers).")
    elif db.execute("SELECT 1 FROM payment_notices WHERE bank = ? AND reference = ? AND status != 'Rejected'",
                    (bank, bank_ref)).fetchone():
        errors.append("That payment reference has already been reported.")
    if not amount or amount <= 0:
        errors.append("Enter the amount you paid in KES.")
    try:
        day = datetime.strptime(paid_on, "%Y-%m-%d").date()
        if day > datetime.now().date():
            errors.append("The payment date can't be in the future.")
        elif day < datetime.fromisoformat(application["submitted_at"]).date() - timedelta(days=30):
            errors.append("That payment is too old to be for this application.")
    except ValueError:
        errors.append("Enter the date you paid.")
    if errors:
        for e in errors:
            flash(e, "error")
        return redirect(url_for("dashboard") + "#pay")

    db.execute(
        "INSERT INTO payment_notices (application_id, reg_no, bank, reference, amount, paid_on, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)", (app_id, student["reg_no"], bank, bank_ref, amount, paid_on, now()),
    )
    log_history(app_id, None, "Payment reported", student["reg_no"], f"{bank} {bank_ref}, KES {amount:,}")
    db.commit()
    flash("Thanks. The finance office will check your payment against the bank statement and update "
          "your fee account.", "success")
    return redirect(url_for("dashboard"))


@app.route("/uploads/<name>")
def uploaded_file(name):
    if "admin_id" in session:  # staff can view every upload
        exists = get_db().execute(
            "SELECT 1 FROM applications WHERE photo_file = ?", (name,)
        ).fetchone()
    elif "student_id" in session:  # students only their own
        exists = get_db().execute(
            "SELECT 1 FROM applications WHERE student_id = ? AND photo_file = ?",
            (session["student_id"], name),
        ).fetchone()
    else:
        return redirect(url_for("login"))
    if not exists:
        abort(404)
    return send_from_directory(UPLOAD_FOLDER, name)


# ---------------------------------------------------------------- staff routes
@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        admin = get_db().execute("SELECT * FROM admins WHERE username = ?", (username,)).fetchone()
        if admin and check_password_hash(admin["password_hash"], request.form.get("password", "")):
            session.clear()
            session["admin_id"] = admin["id"]
            session["staff_role"] = admin["role"]
            return redirect(url_for("staff_home"))
        flash("Wrong username or password.", "error")
    return render_template("admin/login.html")


@app.route("/staff")
def staff_home():
    """Send each staff member to the right place for their role."""
    if "admin_id" not in session or not load_staff_role():
        session.clear()
        return redirect(url_for("admin_login"))
    if session["staff_role"] == "finance":
        return redirect(url_for("finance_dashboard"))
    return redirect(url_for("admin_dashboard"))


@app.route("/admin")
@admin_required
def admin_dashboard():
    db = get_db()
    status = request.args.get("status", "")
    fee = request.args.get("fee", "")
    q = request.args.get("q", "").strip()

    sql = ("SELECT a.*, s.reg_no, s.full_name" + APP_FEE_COLUMNS +
           " FROM applications a JOIN students s ON s.id = a.student_id WHERE 1=1")
    params = []
    if status in STATUSES:
        sql += " AND a.status = ?"
        params.append(status)
    if fee in FEE_STATUSES:
        sql += " AND a.fee_status = ?"
        params.append(fee)
    if q:
        sql += " AND (s.reg_no LIKE ? OR s.full_name LIKE ? OR a.reference LIKE ?)"
        params += [f"%{q}%"] * 3
    sql += " ORDER BY CASE a.status WHEN 'Submitted' THEN 0 WHEN 'Approved' THEN 1" \
           " WHEN 'Printed' THEN 2 ELSE 3 END, a.id DESC"
    apps = db.execute(sql, params).fetchall()

    counts = {s: 0 for s in STATUSES}
    for row in db.execute("SELECT status, COUNT(*) n FROM applications GROUP BY status"):
        counts[row["status"]] = row["n"]
    fees_due = db.execute("SELECT COUNT(*) FROM applications WHERE fee_status = ? AND status NOT IN (?, ?)",
                          (FEE_DUE, *CLOSED_STATUSES)).fetchone()[0]
    ready = db.execute("SELECT COUNT(*) FROM applications WHERE fee_status = ? AND status = 'Submitted'",
                       (FEE_PAID,)).fetchone()[0]

    return render_template("admin/dashboard.html", admin=current_admin(), apps=apps,
                           counts=counts, status=status, fee=fee, q=q,
                           fees_due=fees_due, ready=ready, fee_statuses=FEE_STATUSES)


@app.route("/admin/applications/<int:app_id>", methods=["GET", "POST"])
@admin_required
def admin_application(app_id):
    db = get_db()
    query = ("SELECT a.*, s.reg_no, s.full_name, s.email, s.phone" + APP_FEE_COLUMNS +
             " FROM applications a JOIN students s ON s.id = a.student_id WHERE a.id = ?")
    application = db.execute(query, (app_id,)).fetchone()
    if not application:
        abort(404)

    if request.method == "POST":
        new_status = request.form.get("status", "")
        note = request.form.get("note", "").strip()
        if new_status not in TRANSITIONS[application["status"]]:
            flash(f"Can't move an application from {application['status']} to {new_status}.", "error")
        elif new_status == "Approved" and application["fee_status"] != FEE_PAID:
            flash("The replacement fee hasn't been paid yet. The finance office marks it paid once the "
                  "money reaches the university account.", "error")
        elif new_status == "Rejected" and not note:
            flash("Give a reason so the student knows why it was rejected.", "error")
        else:
            admin = current_admin()
            db.execute(
                "UPDATE applications SET status = ?, admin_note = COALESCE(NULLIF(?, ''), admin_note),"
                " updated_at = ? WHERE id = ?",
                (new_status, note, now(), app_id),
            )
            log_history(app_id, application["status"], new_status, admin["username"], note or None)
            fee_text = ""
            if new_status == "Rejected" and application["fee_status"] in (FEE_DUE, FEE_PAID) \
                    and application["fee_charged"] and fee_account(application["reg_no"]):
                # Take the fee back off the student's account; anything they paid stays as credit.
                balance = post_fee(application["reg_no"], -application["fee_charged"], "Fee reversal",
                                   admin["username"], application["reference"], app_id)
                db.execute("UPDATE applications SET fee_status = ?, fee_outstanding = 0 WHERE id = ?",
                           (FEE_REVERSED, app_id))
                log_history(app_id, None, "Fee reversed", admin["username"],
                            f"KES {application['fee_charged']:,} credited back; balance now KES {balance:,}")
                fee_text = (f"The KES {application['fee_charged']:,} replacement fee has been taken off your "
                            f"fee account. Your fee balance is now {describe_balance(balance)}.\n\n")
            db.commit()
            notify(app_id, new_status, note=note, fee_text=fee_text)
            flash(f"{application['reference']} marked as {new_status}. The student has been emailed.", "success")
            return redirect(url_for("admin_application", app_id=app_id))

    history = db.execute(
        "SELECT * FROM status_history WHERE application_id = ? ORDER BY id", (app_id,)
    ).fetchall()
    emails = db.execute(
        "SELECT * FROM notifications WHERE application_id = ? ORDER BY id DESC", (app_id,)
    ).fetchall()
    notices = db.execute(
        "SELECT * FROM payment_notices WHERE application_id = ? ORDER BY id DESC", (app_id,)
    ).fetchall()
    legacy_payments = db.execute(
        "SELECT * FROM payments WHERE application_id = ? ORDER BY id DESC", (app_id,)
    ).fetchall()
    return render_template("admin/application.html", a=application, history=history,
                           notices=notices, legacy_payments=legacy_payments, emails=emails,
                           next_statuses=TRANSITIONS[application["status"]])


@app.route("/admin/staff", methods=["GET", "POST"])
@staff_required("admin")
def manage_staff():
    db = get_db()
    me = current_admin()
    if request.method == "POST":
        action = request.form.get("action")
        if action == "remove":
            staff_id = request.form.get("staff_id", type=int)
            if staff_id == me["id"]:
                flash("You can't remove your own login.", "error")
            else:
                row = db.execute("SELECT username FROM admins WHERE id = ?", (staff_id,)).fetchone()
                if row:
                    db.execute("DELETE FROM admins WHERE id = ?", (staff_id,))
                    db.commit()
                    flash(f"Staff login '{row['username']}' removed.", "success")
        else:
            username = request.form.get("username", "").strip().lower()
            full_name = request.form.get("full_name", "").strip()
            role = request.form.get("role", "")
            password = request.form.get("password", "")
            errors = []
            if not re.fullmatch(r"[a-z0-9._-]{3,30}", username):
                errors.append("Username: 3 to 30 lowercase letters, numbers, dots, dashes or underscores.")
            if len(full_name.split()) < 2:
                errors.append("Enter the staff member's full name.")
            if role not in STAFF_ROLES:
                errors.append("Choose a role.")
            if len(password) < 8:
                errors.append("Password must be at least 8 characters.")
            if not errors:
                try:
                    db.execute("INSERT INTO admins (username, full_name, password_hash, created_at, role)"
                               " VALUES (?, ?, ?, ?, ?)",
                               (username, full_name, generate_password_hash(password), now(), role))
                    db.commit()
                    flash(f"Staff login '{username}' created ({role}).", "success")
                    return redirect(url_for("manage_staff"))
                except sqlite3.IntegrityError:
                    errors.append(f"The username '{username}' is already taken.")
            for e in errors:
                flash(e, "error")
        return redirect(url_for("manage_staff"))
    staff = db.execute("SELECT id, username, full_name, role, created_at FROM admins ORDER BY role, username").fetchall()
    return render_template("admin/staff.html", admin=me, staff=staff, roles=STAFF_ROLES)


# ---------------------------------------------------------------- finance routes
@app.route("/finance")
@finance_required
def finance_dashboard():
    db = get_db()
    q = request.args.get("q", "").strip().upper()
    stats = db.execute(
        "SELECT COUNT(*) accounts, COALESCE(SUM(CASE WHEN balance > 0 THEN balance END), 0) owed,"
        " COALESCE(-SUM(CASE WHEN balance < 0 THEN balance END), 0) credit FROM fee_accounts"
    ).fetchone()
    fees_due = db.execute("SELECT COUNT(*), COALESCE(SUM(fee_outstanding), 0) FROM applications"
                          " WHERE fee_status = ? AND status NOT IN (?, ?)", (FEE_DUE, *CLOSED_STATUSES)).fetchone()
    notices = db.execute(
        "SELECT n.*, a.reference AS app_reference, a.fee_outstanding, a.status AS app_status, s.full_name,"
        " (SELECT balance FROM fee_accounts f WHERE f.reg_no = n.reg_no) AS balance"
        " FROM payment_notices n JOIN applications a ON a.id = n.application_id"
        " JOIN students s ON s.id = a.student_id WHERE n.status = 'Pending' ORDER BY n.id"
    ).fetchall()
    sql = ("SELECT f.*, COALESCE(f.student_name, s.full_name) AS name FROM fee_accounts f"
           " LEFT JOIN students s ON s.reg_no = f.reg_no")
    params = []
    if q:
        sql += " WHERE f.reg_no LIKE ? OR UPPER(COALESCE(f.student_name, s.full_name, '')) LIKE ?"
        params = [f"%{q}%"] * 2
    accounts = db.execute(sql + " ORDER BY f.updated_at DESC LIMIT 50", params).fetchall()
    # Students who are registered but whose fee account hasn't been loaded yet (they can't apply).
    missing = db.execute("SELECT reg_no, full_name FROM students WHERE reg_no NOT IN"
                         " (SELECT reg_no FROM fee_accounts) ORDER BY id DESC LIMIT 20").fetchall()
    return render_template("finance/dashboard.html", admin=current_admin(), stats=stats, fees_due=fees_due,
                           notices=notices, accounts=accounts, missing=missing, q=q)


@app.route("/finance/notices/<int:notice_id>", methods=["POST"])
@finance_required
def review_notice(notice_id):
    db = get_db()
    notice = db.execute("SELECT * FROM payment_notices WHERE id = ?", (notice_id,)).fetchone()
    if not notice or notice["status"] != "Pending":
        flash("That payment report has already been dealt with.", "error")
        return redirect(url_for("finance_dashboard"))
    by = current_admin()["username"]
    decision = request.form.get("decision")
    note = request.form.get("note", "").strip()
    bank_reference = f"{notice['bank']} {notice['reference']}"

    if decision == "reject":
        if not note:
            flash("Give a reason so the student knows why the payment couldn't be matched.", "error")
            return redirect(url_for("finance_dashboard"))
        db.execute("UPDATE payment_notices SET status = 'Rejected', note = ?, reviewed_by = ?, reviewed_at = ?"
                   " WHERE id = ?", (note, by, now(), notice_id))
        log_history(notice["application_id"], None, "Payment not matched", by, f"{bank_reference}: {note}")
        db.commit()
        notify(notice["application_id"], "Payment notice rejected", bank_reference=notice["reference"], note=note)
        flash(f"Payment report {notice['reference']} rejected. The student has been emailed.", "success")
        return redirect(url_for("finance_dashboard"))

    amount = parse_amount(request.form.get("amount") or str(notice["amount"]))
    if not amount or amount <= 0:
        flash("Enter the amount that reached the bank account.", "error")
        return redirect(url_for("finance_dashboard"))
    if not fee_account(notice["reg_no"]):
        set_fee_balance(notice["reg_no"], 0, "Account opened", by)
    db.execute("UPDATE payment_notices SET status = 'Confirmed', amount = ?, note = ?, reviewed_by = ?,"
               " reviewed_at = ? WHERE id = ?", (amount, note or None, by, now(), notice_id))
    balance = post_fee(notice["reg_no"], -amount, "Bank payment", by, bank_reference, notice["application_id"])
    log_history(notice["application_id"], None, "Payment confirmed", by, f"{bank_reference}, KES {amount:,}")
    announce_payment(notice["reg_no"], amount, balance, by)
    flash(f"KES {amount:,} credited to {notice['reg_no']}. Balance now KES {balance:,}.", "success")
    return redirect(url_for("finance_dashboard"))


def announce_payment(reg_no, amount, balance, by):
    """After a payment is credited: settle the open application's fee and email the student."""
    application, cleared = settle_fees(reg_no, by, paid=amount)
    if not application:
        return
    if cleared:
        notify(application["id"], "Fee paid", balance_text=describe_balance(balance))
    else:
        notify(application["id"], "Payment received", amount=f"{amount:,}",
               outstanding=f"{application['fee_outstanding']:,}",
               fee_text=payment_instructions(reg_no, application["fee_outstanding"]))


@app.route("/finance/accounts/<path:reg_no>", methods=["GET", "POST"])
@finance_required
def fee_account_detail(reg_no):
    reg_no = reg_no.strip().upper()
    db = get_db()
    if request.method == "POST":
        if not REG_NO_PATTERN.match(reg_no):
            flash("That isn't a valid registration number.", "error")
            return redirect(url_for("finance_dashboard"))
        by = current_admin()["username"]
        action = request.form.get("action")
        amount = parse_amount(request.form.get("amount"))
        reference = request.form.get("reference", "").strip()
        account = fee_account(reg_no)
        if amount is None:
            flash("Enter an amount in KES, e.g. 1500 or -2000.", "error")
        elif action == "set_balance":
            created, change = set_fee_balance(reg_no, amount, "Balance set", by,
                                              request.form.get("name", "").strip() or None, reference or None)
            announce_payment(reg_no, 0, amount, by)
            flash(("Fee account created" if created else "Balance updated") + f": KES {amount:,}.", "success")
        elif not account:
            flash("Load the student's fee balance first.", "error")
        elif action == "payment":
            if amount <= 0 or not reference:
                flash("Enter the amount received and the bank transaction reference.", "error")
            else:
                balance = post_fee(reg_no, -amount, "Bank payment", by, reference)
                announce_payment(reg_no, amount, balance, by)
                flash(f"Bank payment of KES {amount:,} recorded. Balance now KES {balance:,}.", "success")
        elif action == "adjust":
            if amount == 0 or not reference:
                flash("Enter a non-zero amount and the reason for the adjustment.", "error")
            else:
                balance = post_fee(reg_no, amount, "Adjustment", by, reference)
                announce_payment(reg_no, 0, balance, by)
                flash(f"Adjustment of KES {amount:,} recorded. Balance now KES {balance:,}.", "success")
        return redirect(url_for("fee_account_detail", reg_no=reg_no))

    account = fee_account(reg_no)
    student = db.execute("SELECT * FROM students WHERE reg_no = ?", (reg_no,)).fetchone()
    if not account and not student and not REG_NO_PATTERN.match(reg_no):
        abort(404)
    ledger = db.execute("SELECT * FROM fee_transactions WHERE reg_no = ? ORDER BY id DESC", (reg_no,)).fetchall()
    apps = db.execute(
        "SELECT a.* FROM applications a JOIN students s ON s.id = a.student_id WHERE s.reg_no = ? ORDER BY a.id DESC",
        (reg_no,)).fetchall()
    return render_template("finance/account.html", admin=current_admin(), reg_no=reg_no, account=account,
                           student=student, ledger=ledger, apps=apps)


@app.route("/finance/find")
@finance_required
def find_fee_account():
    reg_no = request.args.get("reg_no", "").strip().upper()
    if not REG_NO_PATTERN.match(reg_no):
        flash("Enter a registration number like J31/1234/2022.", "error")
        return redirect(url_for("finance_dashboard"))
    return redirect(url_for("fee_account_detail", reg_no=reg_no))


CSV_TEMPLATE = "reg_no,balance,name\nJ31/1234/2022,15000,Jane Wanjiku\nC27/5678/2023,-2500,Brian Otieno\n"


@app.route("/finance/template.csv")
@finance_required
def fee_csv_template():
    return Response(CSV_TEMPLATE, mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=fee_balances_template.csv"})


@app.route("/finance/upload", methods=["POST"])
@finance_required
def upload_fee_balances():
    """Load balances exported from the university fee system: reg_no,balance[,name] per line."""
    file = request.files.get("file")
    if not file or not file.filename:
        flash("Choose a CSV file to upload.", "error")
        return redirect(url_for("finance_dashboard"))
    try:
        text = file.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        flash("That file isn't a text CSV. In Excel use File > Save As > CSV UTF-8.", "error")
        return redirect(url_for("finance_dashboard"))
    add_unpaid = request.form.get("add_unpaid") == "1"
    by = current_admin()["username"]
    rows, errors = [], []
    for line_no, row in enumerate(csv.reader(io.StringIO(text)), start=1):
        if not row or not "".join(row).strip():
            continue
        reg_no = row[0].strip().upper()
        if line_no == 1 and reg_no in ("REG_NO", "REG NO", "REGISTRATION NUMBER", "ADMISSION NUMBER"):
            continue
        balance = parse_amount(row[1]) if len(row) > 1 else None
        if not REG_NO_PATTERN.match(reg_no):
            errors.append(f"Line {line_no}: '{row[0].strip()}' isn't a registration number.")
        elif balance is None:
            errors.append(f"Line {line_no}: '{row[1].strip() if len(row) > 1 else ''}' isn't an amount.")
        else:
            rows.append((reg_no, balance, row[2].strip() if len(row) > 2 and row[2].strip() else None))
    if errors:
        for e in errors[:10]:
            flash(e, "error")
        if len(errors) > 10:
            flash(f"...and {len(errors) - 10} more problems.", "error")
        flash("Nothing was loaded. Fix the file and upload it again.", "error")
        return redirect(url_for("finance_dashboard"))

    created = changed = 0
    reference = secure_filename(file.filename)[:60]
    for reg_no, balance, name in rows:
        if add_unpaid:
            unpaid = due_application(reg_no)
            balance += unpaid["fee_outstanding"] if unpaid else 0
        was_created, change = set_fee_balance(reg_no, balance, "Statement upload", by, name, reference)
        created += was_created
        changed += bool(change) and not was_created
        announce_payment(reg_no, 0, balance, by)
    get_db().commit()
    flash(f"Loaded {len(rows)} fee balance{'s' if len(rows) != 1 else ''}: {created} new account"
          f"{'s' if created != 1 else ''}, {changed} changed, {len(rows) - created - changed} unchanged.", "success")
    return redirect(url_for("finance_dashboard"))


# ---------------------------------------------------------------- CLI
@app.cli.command("create-admin")
@click.option("--username", prompt=True)
@click.option("--full-name", prompt="Full name")
@click.option("--role", type=click.Choice(list(STAFF_ROLES)), default="admin", show_default=True,
              help="admin (everything), registry (applications) or finance (fee accounts)")
@click.password_option()
def create_admin(username, full_name, role, password):
    """Create a staff login: admin, registry or finance."""
    init_db()
    username = username.strip().lower()
    if len(password) < 8:
        raise click.ClickException("Password must be at least 8 characters.")
    with sqlite3.connect(DATABASE) as db:
        try:
            db.execute(
                "INSERT INTO admins (username, full_name, password_hash, created_at, role) VALUES (?, ?, ?, ?, ?)",
                (username, full_name.strip(), generate_password_hash(password), now(), role),
            )
        except sqlite3.IntegrityError:
            raise click.ClickException(f"Staff login '{username}' already exists.")
    click.echo(f"Staff login '{username}' ({role}) created. Log in at http://127.0.0.1:5000/admin/login")


@app.cli.command("reset-admin-password")
@click.option("--username", prompt=True)
@click.password_option(prompt="New password")
def reset_admin_password(username, password):
    """Set a new password for a staff account."""
    init_db()
    if len(password) < 8:
        raise click.ClickException("Password must be at least 8 characters.")
    with sqlite3.connect(DATABASE) as db:
        cur = db.execute("UPDATE admins SET password_hash = ? WHERE username = ?",
                         (generate_password_hash(password), username.strip().lower()))
    if cur.rowcount == 0:
        raise click.ClickException(f"No staff account called '{username}'.")
    click.echo(f"Password for '{username.strip().lower()}' has been changed.")


@app.cli.command("send-test-email")
@click.option("--to", prompt="Send a test email to")
def send_test_email(to):
    """Check the email settings in .env by sending one email."""
    init_db()
    server = os.environ.get("MAIL_SERVER", "")
    if not server:
        click.echo("MAIL_SERVER is empty in .env, so the email will be saved to the outbox folder.")
    elif not os.environ.get("MAIL_PASSWORD"):
        raise click.ClickException("MAIL_PASSWORD is empty in .env. Paste your Gmail App Password there first.")
    with sqlite3.connect(DATABASE) as db:
        nid = db.execute(
            "INSERT INTO notifications (to_email, subject, created_at) VALUES (?, ?, ?)",
            (to, "Test email", now()),
        ).lastrowid
    msg = notifications.build_message(
        to, "Test email from the KU ID Replacement System",
        "This is a test. If you can read this, email notifications are working.")
    click.echo(f"Sending through {server or 'the outbox'} as {msg['From']} ...")
    status = notifications.deliver(DATABASE, OUTBOX_FOLDER, nid, msg)
    if status == "Failed":
        with sqlite3.connect(DATABASE) as db:
            error = db.execute("SELECT error FROM notifications WHERE id = ?", (nid,)).fetchone()[0]
        raise click.ClickException(error)
    click.echo(f"{status}. Check the inbox (and spam folder) of {to}.")


@app.errorhandler(413)
def too_large(_e):
    flash("Upload too large. Files must be under 5 MB in total.", "error")
    return redirect(request.url)


init_db()

if __name__ == "__main__":
    app.run(debug=True)
