# Kenyatta University Student ID Replacement System

It's an application form to ease the struggle of replacing ID around campus which is more automated than the one that is available cause it's more of manual like.

A Flask web app that lets students apply online for a replacement student ID.

> **Student project demo.** This is not an official Kenyatta University system.

## Features (v1)
- Students register and log in with their registration number (e.g. `E35/1234/2022`).
- Registration checks: the admission year in the reg no must be this year or at most `MAX_YEARS_SINCE_ADMISSION` (default 10) years earlier; the phone must be a Kenyan mobile number (07XXXXXXXX, 010/011XXXXXXX, or +254...); full name needs at least two names; one account per email.
- **Email verification:** after registering, students enter a 6-digit code emailed to them (valid 15 minutes, 5 tries, new code at most once a minute) before they can log in. They can fix a mistyped email on the same page. While email sending isn't set up, the code is shown on the page instead.
- Apply for a replacement: reason (lost / stolen / damaged), description and passport photo.
- Each application gets a reference number like `KU-IDR-20261208-A1B2C3`.
- Dashboard listing the student's applications, status and any message from staff.

### Staff (admin) side
- Staff log in at `/admin/login` (there's a **Staff** link in the menu).
- Dashboard with counts per status, filtering and search by reg no, name or reference.
- Application page showing student details, and passport photo.
- Workflow: **Submitted → Approved or Rejected → Printed → Collected** (an Approved application can still be rejected). A reason is required to reject; the student sees it on their dashboard.
- Every status change is recorded in a history with who made it and when.
- Once an application is Rejected or Collected, the student can apply again.

### M-Pesa payment tracking (manual)
- The apply form shows Paybill instructions (account number = the student's reg no) and asks for the M-Pesa transaction code, amount and phone number.
- Codes are checked for format (10 letters/digits) and can never be used twice. The amount must be at least the fee.
- Staff check the code against the M-Pesa statement and mark it **Verified** or **Rejected** (with a reason). An application can't be approved until its payment is verified.
- If a payment is rejected, the student submits a new code from their dashboard. Earlier payments stay on record.
- The staff dashboard shows "Payments to verify" and the total fees verified.

### Email notifications
Students are emailed when they apply, when their payment is verified or rejected, and when their application is approved, rejected, printed (ready for collection) or collected. Rejection emails include the reason staff gave. Each application's staff page lists the emails sent and whether they were delivered.

Emails are sent in the background, so a slow or broken mail server never blocks staff. A failed email is shown as **Failed** with the error.

### Forgot password
- **Students:** "Forgot password?" on the login page. They enter their reg no and get an email with a reset link that works once, for 1 hour. The page shows the same message whether or not the reg no is registered, and sends at most one email every 2 minutes per student.
- **Staff:** double-click **reset_admin_password.bat** (or run `venv\Scripts\flask --app app reset-admin-password`).

## Photo credits
Campus photos in `static/img/` are by **Thorkild Tylleskar**, licensed
[CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/), from Wikimedia Commons:
[Kenyatta University Entrance](https://commons.wikimedia.org/wiki/File:Kenyatta_University_Entrance.jpg) (`ku-entrance.jpg`),
[Post Modern Library](https://commons.wikimedia.org/wiki/File:KenyattaUnivLibrary.jpg) (`ku-library.jpg`),
[Central Administration](https://commons.wikimedia.org/wiki/File:KenyattaUnivAdmin.jpg) (`ku-admin.jpg`).
Images were resized; the credit line in the site footer must stay if these photos are used.

## Settings (.env file)
All settings live in the **.env** file in this folder (see `.env.example` for the full list). Restart the app after changing it.

- `ID_REPLACEMENT_FEE`, `MPESA_PAYBILL`: **set the real fee and Paybill number** (the defaults, 1000 and 000000, are placeholders).
- `ID_COLLECTION_POINT`: where students collect their new ID; used in the "ready for collection" email.
- `SECRET_KEY`: already filled with a random value. Keep it private.
- `MAIL_SERVER` and the other `MAIL_` settings: the email account to send from. **While `MAIL_SERVER` is empty, emails are not sent**; they're saved as `.eml` files in the `outbox` folder (double-click one to open it in Outlook/Mail).

**Sending through Gmail:** turn on 2-Step Verification for the Google account, create an App Password (Google Account → Security → App passwords), then set:
```
MAIL_SERVER=smtp.gmail.com
MAIL_PORT=587
MAIL_USERNAME=youraccount@gmail.com
MAIL_PASSWORD=the 16-letter app password
MAIL_FROM=KU ID Replacement <youraccount@gmail.com>
```

**Creating a staff account:** double-click **create_admin.bat** and enter a username, full name and password (8+ characters). Or run `venv\Scripts\flask --app app create-admin`.

## Quick start
Python 3.12 and Flask are already installed in `venv/`. Double-click **run.bat**: it starts the server and opens http://127.0.0.1:5000. Close the black window to stop the server.

## Set up from scratch (Windows)
1. Install Python 3.10+ from https://www.python.org/downloads/ and tick **"Add python.exe to PATH"**.
2. In a terminal in this folder:
   ```powershell
   python -m venv venv
   venv\Scripts\activate
   pip install -r requirements.txt
   python app.py
   ```
3. Open http://127.0.0.1:5000

Data is stored in `idreplacement.db` (SQLite) and uploaded files go in `uploads/`.

## Project layout
```
app.py              routes, database, upload handling
templates/          HTML pages (Jinja2)
static/style.css    styling
```
