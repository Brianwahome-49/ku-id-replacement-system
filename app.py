"""Kenyatta University Student ID Replacement System (Flask)."""

import hashlib
import hmac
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
    Flask, abort, flash, g, redirect, render_template, request,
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
REG_NO_PATTERN = re.compile(r"^[A-Z][A-Z0-9]{1,4}/\d{3,6}/(\d{4})$")
# The admission year (last part of the reg no) must be this year or at most this many years earlier.
MAX_YEARS_SINCE_ADMISSION = int(os.environ.get("MAX_YEARS_SINCE_ADMISSION", "10"))
# Kenyan mobile numbers: 07XXXXXXXX, 010XXXXXXX or 011XXXXXXX (also accepted as +254... / 254...).
PHONE_PATTERN = re.compile(r"^0(?:7\d{8}|1[01]\d{7})$")
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")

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

# M-Pesa payment settings. Set the real values with environment variables
# (ID_REPLACEMENT_FEE, MPESA_PAYBILL); the defaults below are placeholders.
REPLACEMENT_FEE = int(os.environ.get("ID_REPLACEMENT_FEE", "1000"))
MPESA_PAYBILL = os.environ.get("MPESA_PAYBILL", "000000")
PAYMENT_STATUSES = ["Pending", "Verified", "Rejected"]
# M-Pesa transaction codes are 10 letters/digits, e.g. QJK3L9X2PA
MPESA_CODE_PATTERN = re.compile(r"^[A-Z0-9]{10}$")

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
    created_at    TEXT NOT NULL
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
"""

RESET_LINK_LIFETIME = timedelta(hours=1)
RESET_EMAIL_COOLDOWN = timedelta(minutes=2)  # stops someone flooding a student's inbox

# Latest payment for each application (a student may resubmit after a rejection).
LATEST_PAYMENT = """
    (SELECT {col} FROM payments p WHERE p.application_id = a.id ORDER BY p.id DESC LIMIT 1)
"""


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
        if "email_verified_at" not in {r[1] for r in db.execute("PRAGMA table_info(students)")}:
            db.execute("ALTER TABLE students ADD COLUMN email_verified_at TEXT")


# ---------------------------------------------------------------- helpers
def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "student_id" not in session:
            flash("Please log in first.", "error")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "admin_id" not in session:
            flash("Please log in as staff first.", "error")
            return redirect(url_for("admin_login"))
        return view(*args, **kwargs)
    return wrapped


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
    year, this_year = int(match.group(1)), datetime.now().year
    if year > this_year:
        return [f"The admission year in your registration number ({year}) can't be later than {this_year}."]
    if year < this_year - MAX_YEARS_SINCE_ADMISSION:
        return [f"The admission year in your registration number ({year}) is too far back. "
                f"Only students admitted in {this_year - MAX_YEARS_SINCE_ADMISSION} or later can apply."]
    return []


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


def parse_payment(form, default_phone):
    """Validate the M-Pesa fields of a form. Returns (code, amount, phone, errors)."""
    code = form.get("mpesa_code", "").strip().upper()
    phone = normalize_phone(form.get("mpesa_phone", "").strip() or default_phone)
    errors = []
    try:
        amount = int(form.get("amount", "").replace(",", "").strip())
    except ValueError:
        amount = 0
    if not MPESA_CODE_PATTERN.match(code):
        errors.append("Enter the 10-character M-Pesa transaction code from your SMS, e.g. QJK3L9X2PA.")
    elif get_db().execute("SELECT 1 FROM payments WHERE mpesa_code = ?", (code,)).fetchone():
        errors.append("That M-Pesa code has already been used.")
    if amount < REPLACEMENT_FEE:
        errors.append(f"The replacement fee is KES {REPLACEMENT_FEE:,}. Enter the amount you paid.")
    if not valid_phone(phone):
        errors.append("Enter the Kenyan mobile number you paid from, e.g. 0712345678.")
    return code, amount, phone, errors


def add_payment(app_id, code, amount, phone):
    get_db().execute(
        "INSERT INTO payments (application_id, mpesa_code, amount, phone, submitted_at)"
        " VALUES (?, ?, ?, ?, ?)", (app_id, code, amount, phone, now()),
    )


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
            "paybill": MPESA_PAYBILL}


# ---------------------------------------------------------------- student routes
@app.route("/")
def index():
    if "student_id" in session:
        return redirect(url_for("dashboard"))
    if "admin_id" in session:
        return redirect(url_for("admin_dashboard"))
    return render_template("index.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        f = request.form
        reg_no = f.get("reg_no", "").strip().upper()
        full_name = f.get("full_name", "").strip()
        email = f.get("email", "").strip().lower()
        phone = normalize_phone(f.get("phone", ""))
        password = f.get("password", "")
        db = get_db()

        errors = reg_no_errors(reg_no)
        if len(full_name.split()) < 2:
            errors.append("Enter your full name (at least two names).")
        if not EMAIL_PATTERN.match(email):
            errors.append("Enter a valid email address, e.g. jane@gmail.com.")
        elif db.execute("SELECT 1 FROM students WHERE email = ?", (email,)).fetchone():
            errors.append("An account with that email address already exists.")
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
    return render_template("register.html", this_year=this_year,
                           min_year=this_year - MAX_YEARS_SINCE_ADMISSION)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        reg_no = request.form.get("reg_no", "").strip().upper()
        student = get_db().execute(
            "SELECT * FROM students WHERE reg_no = ?", (reg_no,)
        ).fetchone()
        if student and check_password_hash(student["password_hash"], request.form.get("password", "")):
            if app.config["EMAIL_VERIFICATION"] and not student["email_verified_at"]:
                flash("Please verify your email address to finish setting up your account.", "info")
                return start_verification(student)
            session.clear()
            session["student_id"] = student["id"]
            return redirect(url_for("dashboard"))
        flash("Wrong registration number or password.", "error")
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
def change_verification_email():
    """Let a student fix a mistyped email address before it is verified."""
    student = pending_student()
    if not student:
        return redirect(url_for("login"))
    email = request.form.get("email", "").strip().lower()
    db = get_db()
    if not EMAIL_PATTERN.match(email):
        flash("Enter a valid email address, e.g. jane@gmail.com.", "error")
    elif db.execute("SELECT 1 FROM students WHERE email = ? AND id != ?", (email, student["id"])).fetchone():
        flash("An account with that email address already exists.", "error")
    else:
        db.execute("UPDATE students SET email = ? WHERE id = ?", (email, student["id"]))
        db.commit()
        send_verification_code(db.execute("SELECT * FROM students WHERE id = ?", (student["id"],)).fetchone())
        flash(f"Email address updated. We've sent a new code to {mask_email(email)}.", "success")
    return redirect(url_for("verify_email"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        reg_no = request.form.get("reg_no", "").strip().upper()
        db = get_db()
        student = db.execute("SELECT * FROM students WHERE reg_no = ?", (reg_no,)).fetchone()
        if student:
            last = db.execute(
                "SELECT created_at FROM password_resets WHERE student_id = ? ORDER BY id DESC LIMIT 1",
                (student["id"],),
            ).fetchone()
            recently_sent = last and datetime.fromisoformat(last["created_at"]) > datetime.now() - RESET_EMAIL_COOLDOWN
            if not recently_sent:
                token = secrets.token_urlsafe(32)
                created = datetime.now()
                db.execute(
                    "INSERT INTO password_resets (student_id, token_hash, created_at, expires_at)"
                    " VALUES (?, ?, ?, ?)",
                    (student["id"], hash_token(token), created.isoformat(timespec="seconds"),
                     (created + RESET_LINK_LIFETIME).isoformat(timespec="seconds")),
                )
                db.commit()
                link = url_for("reset_password", token=token, _external=True)
                send_email(
                    student["email"], "Reset your password",
                    f"Dear {student['full_name']},\n\n"
                    f"We received a request to reset the password for {student['reg_no']}.\n\n"
                    f"Open this link to choose a new password (it works once, for 1 hour):\n{link}\n\n"
                    "If you didn't ask for this, you can ignore this email. Your password won't change.",
                )
        # Same message whether or not the account exists, so this page can't be
        # used to find out which registration numbers are registered.
        flash("If that registration number has an account, we've emailed a password reset link "
              "to the email address on the account. Check your inbox (and spam folder).", "success")
        return redirect(url_for("login"))
    return render_template("forgot_password.html")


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
    apps = get_db().execute(
        "SELECT a.*, " + LATEST_PAYMENT.format(col="status") + " AS payment_status, "
        + LATEST_PAYMENT.format(col="note") + " AS payment_note"
        " FROM applications a WHERE a.student_id = ? ORDER BY a.id DESC",
        (session["student_id"],),
    ).fetchall()
    return render_template("dashboard.html", student=current_student(), apps=apps)


@app.route("/apply", methods=["GET", "POST"])
@login_required
def apply():
    db = get_db()
    open_app = db.execute(
        "SELECT reference FROM applications WHERE student_id = ? AND status NOT IN (?, ?)",
        (session["student_id"], *CLOSED_STATUSES),
    ).fetchone()
    if open_app:
        flash(f"You already have an application in progress ({open_app['reference']}).", "error")
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        reason = request.form.get("reason", "")
        description = request.form.get("description", "").strip()
        errors = []
        if reason not in REASONS:
            errors.append("Choose a reason for replacement.")
        student = current_student()
        code, amount, pay_phone, pay_errors = parse_payment(request.form, student["phone"])
        errors += pay_errors
        photo = None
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
            reference = f"KU-IDR-{datetime.now():%Y%m%d}-{uuid.uuid4().hex[:6].upper()}"
            cur = db.execute(
                "INSERT INTO applications (student_id, reference, reason, description,"
                " photo_file, submitted_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (session["student_id"], reference, reason, description, photo, now(), now()),
            )
            add_payment(cur.lastrowid, code, amount, pay_phone)
            log_history(cur.lastrowid, None, "Submitted", student["reg_no"],
                        f"M-Pesa {code}, KES {amount:,}")
            db.commit()
            notify(cur.lastrowid, "Submitted", mpesa_code=code)
            flash(f"Application submitted. Your reference number is {reference}. "
                  "Staff will verify your M-Pesa payment.", "success")
            return redirect(url_for("dashboard"))

    return render_template("apply.html", student=current_student())


@app.route("/applications/<int:app_id>/payment", methods=["GET", "POST"])
@login_required
def submit_payment(app_id):
    """Let a student add a payment, or resubmit one that staff rejected."""
    db = get_db()
    application = db.execute(
        "SELECT a.*, " + LATEST_PAYMENT.format(col="status") + " AS payment_status, "
        + LATEST_PAYMENT.format(col="note") + " AS payment_note"
        " FROM applications a WHERE a.id = ? AND a.student_id = ?",
        (app_id, session["student_id"]),
    ).fetchone()
    if not application:
        abort(404)
    if application["status"] in CLOSED_STATUSES or application["payment_status"] in ("Pending", "Verified"):
        flash("This application doesn't need a new payment.", "error")
        return redirect(url_for("dashboard"))

    student = current_student()
    if request.method == "POST":
        code, amount, phone, errors = parse_payment(request.form, student["phone"])
        if errors:
            for e in errors:
                flash(e, "error")
        else:
            add_payment(app_id, code, amount, phone)
            log_history(app_id, None, "Payment submitted", student["reg_no"], f"M-Pesa {code}, KES {amount:,}")
            db.commit()
            flash("Payment submitted. Staff will verify it shortly.", "success")
            return redirect(url_for("dashboard"))
    return render_template("payment.html", a=application, student=student)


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


# ---------------------------------------------------------------- admin routes
@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        admin = get_db().execute("SELECT * FROM admins WHERE username = ?", (username,)).fetchone()
        if admin and check_password_hash(admin["password_hash"], request.form.get("password", "")):
            session.clear()
            session["admin_id"] = admin["id"]
            return redirect(url_for("admin_dashboard"))
        flash("Wrong username or password.", "error")
    return render_template("admin/login.html")


@app.route("/admin")
@admin_required
def admin_dashboard():
    db = get_db()
    status = request.args.get("status", "")
    payment = request.args.get("payment", "")
    q = request.args.get("q", "").strip()

    pay_status = LATEST_PAYMENT.format(col="status")
    sql = ("SELECT a.*, s.reg_no, s.full_name, " + pay_status + " AS payment_status"
           " FROM applications a JOIN students s ON s.id = a.student_id WHERE 1=1")
    params = []
    if status in STATUSES:
        sql += " AND a.status = ?"
        params.append(status)
    if payment in PAYMENT_STATUSES:
        sql += " AND " + pay_status + " = ?"
        params.append(payment)
    if q:
        sql += " AND (s.reg_no LIKE ? OR s.full_name LIKE ? OR a.reference LIKE ?)"
        params += [f"%{q}%"] * 3
    sql += " ORDER BY CASE a.status WHEN 'Submitted' THEN 0 WHEN 'Approved' THEN 1" \
           " WHEN 'Printed' THEN 2 ELSE 3 END, a.id DESC"
    apps = db.execute(sql, params).fetchall()

    counts = {s: 0 for s in STATUSES}
    for row in db.execute("SELECT status, COUNT(*) n FROM applications GROUP BY status"):
        counts[row["status"]] = row["n"]
    pending_payments = db.execute(
        "SELECT COUNT(*) FROM applications a WHERE " + pay_status + " = 'Pending'"
    ).fetchone()[0]
    fees_verified = db.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM payments WHERE status = 'Verified'"
    ).fetchone()[0]

    return render_template("admin/dashboard.html", admin=current_admin(), apps=apps,
                           counts=counts, status=status, payment=payment, q=q,
                           pending_payments=pending_payments, fees_verified=fees_verified)


@app.route("/admin/applications/<int:app_id>", methods=["GET", "POST"])
@admin_required
def admin_application(app_id):
    db = get_db()
    application = db.execute(
        "SELECT a.*, s.reg_no, s.full_name, s.email, s.phone FROM applications a"
        " JOIN students s ON s.id = a.student_id WHERE a.id = ?", (app_id,)
    ).fetchone()
    if not application:
        abort(404)

    payments = db.execute(
        "SELECT * FROM payments WHERE application_id = ? ORDER BY id DESC", (app_id,)
    ).fetchall()
    payment = payments[0] if payments else None

    if request.method == "POST" and "payment_decision" in request.form:
        decision = request.form["payment_decision"]
        note = request.form.get("payment_note", "").strip()
        if not payment or payment["status"] != "Pending" or decision not in ("Verified", "Rejected"):
            flash("There is no pending payment to review.", "error")
        elif decision == "Rejected" and not note:
            flash("Give a reason so the student knows why the payment was rejected.", "error")
        else:
            admin = current_admin()
            db.execute(
                "UPDATE payments SET status = ?, note = ?, reviewed_by = ?, reviewed_at = ? WHERE id = ?",
                (decision, note or None, admin["username"], now(), payment["id"]),
            )
            db.execute("UPDATE applications SET updated_at = ? WHERE id = ?", (now(), app_id))
            log_history(app_id, None, f"Payment {decision.lower()}", admin["username"],
                        f"M-Pesa {payment['mpesa_code']}" + (f": {note}" if note else ""))
            db.commit()
            notify(app_id, f"Payment {decision.lower()}", mpesa_code=payment["mpesa_code"], note=note)
            flash(f"Payment {payment['mpesa_code']} marked as {decision}. The student has been emailed.", "success")
            return redirect(url_for("admin_application", app_id=app_id))

    elif request.method == "POST":
        new_status = request.form.get("status", "")
        note = request.form.get("note", "").strip()
        if new_status not in TRANSITIONS[application["status"]]:
            flash(f"Can't move an application from {application['status']} to {new_status}.", "error")
        elif new_status == "Approved" and (not payment or payment["status"] != "Verified"):
            flash("Verify the M-Pesa payment before approving this application.", "error")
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
            db.commit()
            notify(app_id, new_status, note=note)
            flash(f"{application['reference']} marked as {new_status}. The student has been emailed.", "success")
            return redirect(url_for("admin_application", app_id=app_id))

    history = db.execute(
        "SELECT * FROM status_history WHERE application_id = ? ORDER BY id", (app_id,)
    ).fetchall()
    emails = db.execute(
        "SELECT * FROM notifications WHERE application_id = ? ORDER BY id DESC", (app_id,)
    ).fetchall()
    return render_template("admin/application.html", a=application, history=history,
                           payments=payments, payment=payment, emails=emails,
                           next_statuses=TRANSITIONS[application["status"]])


# ---------------------------------------------------------------- CLI
@app.cli.command("create-admin")
@click.option("--username", prompt=True)
@click.option("--full-name", prompt="Full name")
@click.password_option()
def create_admin(username, full_name, password):
    """Create a staff account that can review applications."""
    init_db()
    username = username.strip().lower()
    if len(password) < 8:
        raise click.ClickException("Password must be at least 8 characters.")
    with sqlite3.connect(DATABASE) as db:
        try:
            db.execute(
                "INSERT INTO admins (username, full_name, password_hash, created_at) VALUES (?, ?, ?, ?)",
                (username, full_name.strip(), generate_password_hash(password), now()),
            )
        except sqlite3.IntegrityError:
            raise click.ClickException(f"Admin '{username}' already exists.")
    click.echo(f"Admin '{username}' created. Log in at http://127.0.0.1:5000/admin/login")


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
