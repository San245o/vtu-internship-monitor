# VTU Internyet Internship Monitor

A lightweight GitHub Actions cron job that checks [VTU Internyet](https://vtu.internyet.in/internships?internshipType=Free&internshipMode=Remote) every 30 minutes and sends an email alert whenever a new internship matches **all** of your criteria:

- **Fee:** Free only (`Free`, `₹0`, `Rs. 0`) — excludes all paid listings
- **Mode:** Remote / Online / Work from Home only — excludes onsite and hybrid roles
- **Duration:** 3 months only (matches `3`, `3 month`, `3 months`, `3-month`, `12 weeks`)
- **Approval Status:** Approved / Published companies only — excludes any listing or company marked `Under Scrutiny` or not yet approved (`Re-submitted`, `Pending`, `Draft`, `Closed`)

## How It Works

The VTU Internyet portal is a React SPA backed by a public JSON API (`https://vtuapi.internyet.in/api/v2/internships`). `monitor.py` queries that API directly with `internship_type=Free`, `internship_mode=Remote`, and `sort_by=latest`, handles pagination across all pages, applies strict client-side validation for every rule (including `company.is_under_scrutiny == false` and `company.status.label == "Published"`), and records notified internship IDs in `seen.json` so you never receive duplicate alerts.

Because it talks directly to the JSON API, it requires only `requests` — no headless browser or Playwright overhead.

## Setup Instructions

### 1. Create a Gmail App Password
1. Go to your Google Account → **Security** → enable **2-Step Verification** (if not already enabled).
2. Open [App Passwords](https://myaccount.google.com/apppasswords), create one named `VTU Monitor`, and copy the 16-character password.

### 2. Push This Repository to GitHub
Create a new GitHub repository (public or private) and push all files in this folder, keeping `.github/workflows/monitor.yml` intact.

### 3. Add GitHub Secrets
In your GitHub repository, open **Settings → Secrets and variables → Actions** and add:
- `EMAIL_USER`: your Gmail address (e.g., `you@gmail.com`)
- `EMAIL_PASS`: the 16-character Gmail App Password
- `EMAIL_TO` *(optional)*: recipient email address (defaults to `EMAIL_USER` if not set)

### 4. Test Manually
1. Go to the **Actions** tab in your repository.
2. Select **Monitor VTU Internyet Internships** in the left sidebar.
3. Click **Run workflow → Run workflow**.
4. If matching internships exist and are not yet in `seen.json`, you will receive an email digest and the workflow will commit the updated `seen.json` back to the repo.

## Local Dry Run

To test fetching and filtering locally without sending emails or modifying `seen.json`:

```bash
pip install -r requirements.txt
python monitor.py --dry-run
```

> **Note:** GitHub Actions scheduled workflows (`*/30 * * * *`) may experience minor queue delays during peak GitHub load, and GitHub automatically disables scheduled workflows in repositories with no git activity for 60 days.
