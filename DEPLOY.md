# Deploying to PythonAnywhere (free)

Your site will be at `https://YOURUSERNAME.pythonanywhere.com`.
Replace `YOURUSERNAME` below with your PythonAnywhere username, and `GITHUB_REPO_URL` with
your repository's address (e.g. `https://github.com/you/ku-id-replacement.git`).

## 1. Create the account
Sign up for a free "Beginner" account at https://www.pythonanywhere.com.

## 2. Get the code
Open **Consoles → Bash** and run:
```bash
git clone GITHUB_REPO_URL ku-id-replacement
cd ku-id-replacement
python3.12 -m venv venv
venv/bin/pip install -r requirements.txt
```

## 3. Create the settings file
Still in the console:
```bash
cp .env.example .env
python3.12 -c "import secrets; print('SECRET_KEY=' + secrets.token_hex(32))"
nano .env
```
In nano, paste the SECRET_KEY line printed above over the empty `SECRET_KEY=` line, and fill in
the Gmail settings (see README.md). Save with **Ctrl+O, Enter**, exit with **Ctrl+X**.

## 4. Create the web app
1. Go to the **Web** tab → **Add a new web app** → **Manual configuration** → **Python 3.12**.
2. Under **Virtualenv**, enter: `/home/YOURUSERNAME/ku-id-replacement/venv`
3. Click the **WSGI configuration file** link, delete everything in it, and paste:
   ```python
   import sys
   path = "/home/YOURUSERNAME/ku-id-replacement"
   if path not in sys.path:
       sys.path.insert(0, path)
   from app import app as application
   ```
   Click **Save**.
4. Under **Static files**, add URL `/static/` → Directory `/home/YOURUSERNAME/ku-id-replacement/static`
5. Turn on **Force HTTPS**.
6. Click the green **Reload** button at the top.

## 5. Create a staff account and test email
Back in the Bash console:
```bash
cd ~/ku-id-replacement
venv/bin/flask --app app create-admin
venv/bin/flask --app app send-test-email
```

Open `https://YOURUSERNAME.pythonanywhere.com`.

## Updating the site later
Push your changes to GitHub, then in a PythonAnywhere Bash console:
```bash
cd ~/ku-id-replacement && git pull
```
and click **Reload** on the Web tab. The database, uploads and `.env` are not in git, so updates never touch them.

## Notes
- Free accounts must click **"Run until 3 months from today"** on the Web tab every 3 months, or the site is switched off.
- If something breaks, the **error log** link on the Web tab shows why.
