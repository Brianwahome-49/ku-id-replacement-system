"""Email notifications for the ID Replacement System.

Settings come from environment variables (or the .env file):
    MAIL_SERVER    e.g. smtp.gmail.com     (leave empty to save emails to the outbox folder instead)
    MAIL_PORT      587 (STARTTLS) or 465 (SSL)
    MAIL_USERNAME  the account to log in with
    MAIL_PASSWORD  its password (for Gmail, an App Password)
    MAIL_FROM      the sender address shown to students (defaults to MAIL_USERNAME)
    MAIL_USE_TLS   set to 0 only for a local relay without encryption
"""

import logging
import os
import smtplib
import sqlite3
from datetime import datetime
from email.message import EmailMessage

log = logging.getLogger(__name__)

SIGNATURE = (
    "\n\nKU Student ID Replacement System (student project demo, not an official university system)\n"
    "This is an automated message. Please do not reply to this email."
)

# What to tell the student for each event. {placeholders} are filled in by the caller.
MESSAGES = {
    "Submitted": (
        "Application received",
        "We have received your application for a replacement student ID.\n\n"
        "Reference number: {reference}\n\n"
        "{fee_text}\n\n"
        "We will email you when the status changes.",
    ),
    "Fee paid": (
        "Replacement fee paid",
        "The replacement fee for your application has been paid in full. "
        "Your fee account balance is now {balance_text}.\n\n"
        "Your application will now be reviewed by the registry.",
    ),
    "Payment received": (
        "Payment received",
        "The finance office has received KES {amount} for your replacement ID fee. "
        "KES {outstanding} is still due.\n\n{fee_text}",
    ),
    "Payment notice rejected": (
        "We couldn't match your payment",
        "The finance office could not match the bank payment you reported "
        "(reference {bank_reference}) to the university's bank statement.\n\n"
        "Reason: {note}\n\n"
        "Please check the details and report the payment again, or contact the finance office.",
    ),
    "Approved": (
        "Application approved",
        "Good news: your application for a replacement student ID has been approved. "
        "Your new ID will now be printed, and we will email you when it is ready for collection.",
    ),
    "Rejected": (
        "Application not approved",
        "Unfortunately your application for a replacement student ID was not approved.\n\n"
        "Reason: {note}\n\n"
        "{fee_text}You can log in and submit a new application.",
    ),
    "Printed": (
        "Your new student ID is ready",
        "Your new student ID has been printed and is ready for collection at {collection_point}.\n\n"
        "Please bring your reference number ({reference}) when you collect it.",
    ),
    "Collected": (
        "Student ID collected",
        "Our records show that you have collected your new student ID. "
        "If you did not collect it, please contact the student ID office immediately.",
    ),
}


def mail_configured():
    """True when emails will really be sent (not just saved to the outbox)."""
    if not os.environ.get("MAIL_SERVER", "").strip():
        return False
    return not os.environ.get("MAIL_USERNAME") or bool(os.environ.get("MAIL_PASSWORD"))


def build_message(to, subject, body):
    msg = EmailMessage()
    msg["From"] = os.environ.get("MAIL_FROM") or os.environ.get("MAIL_USERNAME") or "noreply@localhost"
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body + SIGNATURE)
    return msg


def deliver(database, outbox_dir, notification_id, msg):
    """Send one email (or save it to the outbox) and record the result."""
    server = os.environ.get("MAIL_SERVER", "").strip()
    if server and not mail_configured():
        log.warning("MAIL_PASSWORD is empty in .env; saving email %s to the outbox instead", notification_id)
        server = ""
    try:
        if server:
            port = int(os.environ.get("MAIL_PORT", "587"))
            if port == 465:
                smtp = smtplib.SMTP_SSL(server, port, timeout=30)
            else:
                smtp = smtplib.SMTP(server, port, timeout=30)
                if os.environ.get("MAIL_USE_TLS", "1") != "0":
                    smtp.starttls()
            with smtp:
                if os.environ.get("MAIL_USERNAME"):
                    smtp.login(os.environ["MAIL_USERNAME"], os.environ.get("MAIL_PASSWORD", ""))
                smtp.send_message(msg)
            status, error = "Sent", None
        else:
            os.makedirs(outbox_dir, exist_ok=True)
            with open(os.path.join(outbox_dir, f"{notification_id:05d}.eml"), "wb") as f:
                f.write(bytes(msg))
            status, error = "Saved to outbox", None
    except smtplib.SMTPAuthenticationError as exc:
        log.error("Email %s: mail server rejected the login: %s", notification_id, exc)
        status, error = "Failed", (
            "The mail server rejected the username or password. For Gmail, MAIL_PASSWORD must be "
            "an App Password, not your normal password. " + str(exc)[:150])
    except Exception as exc:  # never let an email problem break the app
        log.exception("Email %s to %s failed", notification_id, msg["To"])
        status, error = "Failed", str(exc)[:300]

    with sqlite3.connect(database, timeout=30) as db:
        db.execute(
            "UPDATE notifications SET status = ?, error = ?, sent_at = ? WHERE id = ?",
            (status, error, datetime.now().strftime("%Y-%m-%d %H:%M"), notification_id),
        )
    return status
