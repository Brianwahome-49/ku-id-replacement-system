# Kenyatta University Student ID Replacement System

It's an application form to ease the struggle of replacing ID around campus which is more automated than the one that is available cause it's more of manual like.

A Flask web app that lets students apply online for a replacement student ID.

> **Student project demo.** This is not an official Kenyatta University system.

## Features (v1)
- Students register and log in with their registration number (e.g. `E35/1234/2022`) or their university email.
- **University email:** every student's email is made from their reg no: the middle part, a dot, the admission year, then `@students.ku.ac.ke`. So `E35/1234/2022` gets `1234.2022@students.ku.ac.ke`. Students don't type an email; the register page shows it as they type the reg no. Accounts created before this rule are moved to their university email when the app starts. Change the domain with `STUDENT_EMAIL_DOMAIN`.
- Registration checks: the admission year in the reg no must be this year or at most `MAX_YEARS_SINCE_ADMISSION` (default 10) years earlier; the phone must be a Kenyan mobile number (07XXXXXXXX, 010/011XXXXXXX, or +254...); full name needs at least two names; one account per university email.
- **Email verification:** after registering, students enter a 6-digit code emailed to them (valid 15 minutes, 5 tries, new code at most once a minute) before they can log in. If they typed the wrong reg no, they can correct it on the same page, which also corrects the email. While email sending isn't set up, the code is shown on the page instead.
- Apply for a replacement: reason (lost / stolen / damaged), description and passport photo.
- Each application gets a reference number like `KU-IDR-20261208-A1B2C3`.
- Dashboard listing the student's applications, status and any message from staff.

### Staff logins and roles
- Staff log in at `/admin/login` (there's a **Staff** link in the menu). Each login has a role:
  - **registry**: reviews and processes applications;
  - **finance**: the finance office, which loads fee balances and confirms bank payments;
  - **admin**: everything, plus adding and removing staff logins at **Staff**.
- Applications dashboard with counts per status, "Paid, ready to review" and "Waiting for fee payment", and search by reg no, name or reference.
- Workflow: **Submitted → Approved or Rejected → Printed → Collected** (an Approved application can still be rejected). A reason is required to reject; the student sees it on their dashboard. An application can't be approved until its fee is paid.
- Every change is recorded in a history with who made it and when.
- Once an application is Rejected or Collected, the student can apply again.

### Paying the fee through the university fee account (no M-Pesa)
Each student has a fee balance, loaded by the finance office. **Positive means the student owes the university; negative means credit.**
- **The finance office loads balances** by uploading a CSV exported from the university fee system (`reg_no,balance,name`; a template can be downloaded from the Fee accounts page), or by setting one student's balance by hand. A student whose balance hasn't been loaded can't apply yet.
- **When a student applies**, the replacement fee is added to their fee account:
  - **with credit** (negative balance), the fee is taken from the credit. If the credit covers it, the fee is paid at once and the application goes straight to the registry;
  - **with a positive balance** (or not enough credit), the fee is added to what they owe and **only the ID fee is demanded** (not older arrears). The apply page shows the calculation before they submit.
- **Paying:** the dashboard shows the amount due and two ways to pay: **eCitizen** (the government payment portal; `ECITIZEN_SERVICE` in .env says what to open there) and the university bank accounts (`KU_BANK_ACCOUNTS`). After paying, the student clicks **I've paid** and chooses eCitizen or the bank, then enters the eCitizen receipt number or bank reference, amount and date. eCitizen payments are matched by hand from the eCitizen statement; a fully automatic eCitizen (Pesaflow) link would need API keys issued to the university.
- **Finance confirms** each reported payment against the bank statement (entering the amount that actually arrived) or rejects it with a reason. Finance can also record a bank payment or an adjustment directly on a student's fee account. Once the payments cover the fee, or the account is no longer in debt, the fee is marked **Paid** and the student is emailed.
- If the registry **rejects** an application, the fee is taken back off the fee account (anything the student paid stays as credit).
- Every balance change is kept in a ledger on the fee account page: what changed, by whom, and the balance after.

### Email notifications
Students are emailed when they apply (with what to pay and where), when the finance office confirms or can't match their payment, when the fee is paid, and when their application is approved, rejected, printed (ready for collection) or collected. Rejection emails include the reason staff gave. Each application's staff page lists the emails sent and whether they were delivered.

Emails are sent in the background, so a slow or broken mail server never blocks staff. A failed email is shown as **Failed** with the error.

### Forgot password
- **Students:** "Forgot password?" on the login page. They enter their reg no or university email and get an email at their university email with a reset link that works once, for 1 hour. The page shows the same message whether or not the reg no is registered, and sends at most one email every 2 minutes per student.
- **Staff helping a student:** on an application's page, **Email the student a password reset link**. While email sending isn't set up, the link is shown to the staff member instead, to hand over after checking the student's ID.
- **Staff's own password:** double-click **reset_admin_password.bat** (or run `venv\Scripts\flask --app app reset-admin-password`).

## Photo credits
Campus photos in `static/img/` are by **Thorkild Tylleskar**, licensed
[CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/), from Wikimedia Commons:
[Kenyatta University Entrance](https://commons.wikimedia.org/wiki/File:Kenyatta_University_Entrance.jpg) (`ku-entrance.jpg`),
[Post Modern Library](https://commons.wikimedia.org/wiki/File:KenyattaUnivLibrary.jpg) (`ku-library.jpg`),
[Central Administration](https://commons.wikimedia.org/wiki/File:KenyattaUnivAdmin.jpg) (`ku-admin.jpg`).
Images were resized; the credit line in the site footer must stay if these photos are used.

## Settings (.env file)
All settings live in the **.env** file in this folder (see `.env.example` for the full list). Restart the app after changing it.

- `ID_REPLACEMENT_FEE`: **set the real fee** (the default, 1000, is a placeholder).
- `ECITIZEN_ENABLED`, `ECITIZEN_URL`, `ECITIZEN_SERVICE`: the eCitizen option (on by default). **Set `ECITIZEN_SERVICE`** to what students should open on eCitizen; until then the site shows example text. Set `ECITIZEN_ENABLED=0` to hide eCitizen.
- `KU_BANK_ACCOUNTS`: **the university bank accounts students pay into**, as `Bank|Branch|Account name|Account number`, separated by `;` for more than one. Until it is set, the site shows an obviously fake example account and warns students not to pay into it.
- `ID_COLLECTION_POINT`: where students collect their new ID; used in the "ready for collection" email.
- `SECRET_KEY`: already filled with a random value. Keep it private.
- `MAIL_SERVER` and the other `MAIL_` settings: the email account to send from. **While `MAIL_SERVER` is empty, emails are not sent**; they're saved as `.eml` files in the `outbox` folder (double-click one to open it in Outlook/Mail).

### Sending email through Gmail (App Password)
Gmail won't accept the account's normal password from an app. You need an **App Password**.

1. **Create the App Password**
   1. Sign in to the Gmail account the site will send from. A separate account just for this project is best.
   2. Open https://myaccount.google.com/security and turn on **2-Step Verification**. App Passwords only appear when it's on.
   3. Open https://myaccount.google.com/apppasswords (or search "App passwords" in your Google Account).
   4. Enter a name such as `KU ID system` and click **Create**.
   5. Copy the 16-letter password Google shows (e.g. `abcd efgh ijkl mnop`). It's shown only once.
2. **Put it in `.env`** (in the project folder, and on the live server if there is one):
   ```
   MAIL_SERVER=smtp.gmail.com
   MAIL_PORT=587
   MAIL_USERNAME=youraccount@gmail.com
   MAIL_PASSWORD=abcdefghijklmnop
   MAIL_FROM=KU ID Replacement <youraccount@gmail.com>
   ```
   Type the App Password **without spaces**. `MAIL_USERNAME` must be the same Gmail account that created it.
   - **On PythonAnywhere:** open the **Files** tab, edit `ku-id-replacement/.env`, click **Save**, then on the **Web** tab click **Reload**.
3. **Test it**
   - On your computer: `venv\Scripts\flask --app app send-test-email` sends one test email.
   - On the live site: use **Forgot password?** with a registered reg no. The email goes to that student's university address, so test with one whose inbox you can open.

**If it doesn't work**
- **"Bad credentials"** (on the email list of an application, or in the server error log): the App Password was mistyped or has spaces, or `MAIL_USERNAME` is a different account.
- **No App Passwords page:** 2-Step Verification is off. Some school or work Google accounts don't allow App Passwords at all.
- **Emails land in spam:** mark one as "Not spam"; Gmail learns quickly.

**Keep it secret.** The App Password lets anyone send email as that account. It goes only in `.env`, which is never pushed to GitHub. Don't paste it into chats or documents. If it leaks, delete it on the App Passwords page and create a new one.

**Creating a staff login:** log in as an admin and use the **Staff** page. Or double-click **create_admin.bat** and enter a role (admin, registry or finance), username, full name and password (8+ characters), or run `venv\Scripts\flask --app app create-admin --role finance`.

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
