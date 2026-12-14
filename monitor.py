#!/usr/bin/env python3
"""Monitor VTU Internyet for newly posted Free, Remote, 3-month, approved internships.

Uses the live VTU Internyet JSON API (`https://vtuapi.internyet.in/api/v2/internships`),
filters listings strictly against all criteria, deduplicates via `seen.json`, and
sends formatted email alerts via SMTP (defaults to Gmail).
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import smtplib
import ssl
import sys
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

API_URL = "https://vtuapi.internyet.in/api/v2/internships"
SITE_BASE_URL = "https://vtu.internyet.in/internships"
DEFAULT_SEEN_PATH = Path(__file__).resolve().parent / "seen.json"
MAX_PAGES = 100
REQUEST_TIMEOUT = 20

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("vtu-monitor")

# Matches "3", "3.0", "3 month", "3 months", "3-month", "3 mo", "12 weeks", "12-week", etc.
# Rejects ranges ("3-6 months") or multi-digit numbers ("13 months", "30 days").
THREE_MONTH_PATTERN = re.compile(
    r"^\s*(?:3(?:\.0+)?(?:\s*[-]?\s*(?:months?|mos?|m))?|12(?:\.0+)?\s*[-]?\s*(?:weeks?|wks?|w))\s*$",
    re.IGNORECASE,
)

FREE_FEE_TEXT_PATTERN = re.compile(
    r"^\s*(?:free|(?:₹|rs\.?|inr)?\s*0(?:\.0+)?(?:\s*(?:fees?|/-))?)\s*$",
    re.IGNORECASE,
)

EXCLUDED_STATUS_KEYWORDS = (
    "scrutiny",
    "pending",
    "draft",
    "rejected",
    "closed",
    "re-submitted",
    "resubmitted",
    "unapproved",
    "suspended",
)


def build_session() -> requests.Session:
    """Create an HTTP session with automatic retries for transient failures."""
    session = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=1.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET", "POST"),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(
        {
            "Accept": "application/json",
            "User-Agent": "VTU-Internyet-Monitor/1.0 (+https://github.com/actions)",
        }
    )
    return session


def fetch_all_internships(session: requests.Session) -> list[dict[str, Any]]:
    """Fetch all paginated Free + Remote internship listings from the JSON API."""
    all_items: list[dict[str, Any]] = []
    page = 1

    while page <= MAX_PAGES:
        params = {
            "internship_type": "Free",
            "internship_mode": "Remote",
            "sort_by": "latest",
            "page": page,
        }
        resp = session.get(API_URL, params=params, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        payload = resp.json()

        batch = payload.get("data") or []
        if not isinstance(batch, list):
            logger.warning("Unexpected API response format on page %d.", page)
            break

        all_items.extend(batch)

        pagination = (payload.get("meta") or {}).get("pagination") or {}
        last_page = int(pagination.get("last_page") or page)
        has_more = bool(pagination.get("has_more"))
        logger.info(
            "Fetched page %d/%d (%d items)",
            page,
            last_page,
            len(batch),
        )

        if not has_more or page >= last_page or not batch:
            break
        page += 1

    return all_items


def is_free(item: dict[str, Any]) -> bool:
    """Return True only if the internship is Free (₹0) and not paid."""
    internship_type = str(item.get("type") or "").strip().lower()
    if "paid" in internship_type:
        return False

    raw_fee = item.get("fee")
    if raw_fee is not None and str(raw_fee).strip() != "":
        fee_str = str(raw_fee).strip()
        if not FREE_FEE_TEXT_PATTERN.match(fee_str):
            cleaned_num = re.sub(r"[^\d.]", "", fee_str)
            try:
                if cleaned_num and float(cleaned_num) > 0:
                    return False
            except ValueError:
                return False

    return internship_type == "free"


def is_remote(item: dict[str, Any]) -> bool:
    """Return True only for Remote / Online / Work from Home listings."""
    mode = str(item.get("work_mode") or "").strip().lower()
    if not mode:
        return False

    disallowed = ("onsite", "on-site", "offline", "hybrid", "in-office", "in office")
    if any(word in mode for word in disallowed):
        return False

    allowed = ("remote", "online", "work from home", "wfh")
    return any(word in mode for word in allowed)


def is_three_months(item: dict[str, Any]) -> bool:
    """Return True only if duration is 3 months (or 12 weeks)."""
    raw_duration = item.get("duration")
    if raw_duration is None:
        return False
    return bool(THREE_MONTH_PATTERN.match(str(raw_duration)))


def is_approved(item: dict[str, Any]) -> bool:
    """Return True only if the listing and company are approved and not under scrutiny."""
    company = item.get("company") or {}

    # 1. Explicit scrutiny flag used by the VTU Internyet frontend to disable "Apply Now"
    if company.get("is_under_scrutiny") is True:
        return False
    if item.get("is_under_scrutiny") is True:
        return False

    # 2. Applications must be enabled if the flag is present
    if company.get("is_application_enabled") is False:
        return False

    # 3. Company status check (e.g., reject "Re-submitted", "Pending", "Draft", "Closed")
    company_status = company.get("status")
    if isinstance(company_status, dict):
        label = str(company_status.get("label") or "").strip().lower()
        if label and (
            any(bad in label for bad in EXCLUDED_STATUS_KEYWORDS)
            or label not in ("published", "approved", "active")
        ):
            return False
    elif isinstance(company_status, str) and company_status.strip():
        label = company_status.strip().lower()
        if any(bad in label for bad in EXCLUDED_STATUS_KEYWORDS):
            return False

    # 4. Top-level internship status check (if ever added by the API)
    top_status = item.get("status")
    if isinstance(top_status, dict):
        label = str(top_status.get("label") or "").strip().lower()
        if label and any(bad in label for bad in EXCLUDED_STATUS_KEYWORDS):
            return False
    elif isinstance(top_status, str) and top_status.strip():
        if any(bad in top_status.lower() for bad in EXCLUDED_STATUS_KEYWORDS):
            return False

    # 5. Textual guard for "under scrutiny" anywhere in title or description
    title = str(item.get("title") or "").lower()
    description = str(item.get("description") or "").lower()
    if "under scrutiny" in title or "under scrutiny" in description:
        return False

    return True


def matches_all_criteria(item: dict[str, Any]) -> bool:
    """Verify all 4 filtering criteria."""
    return (
        is_free(item)
        and is_remote(item)
        and is_three_months(item)
        and is_approved(item)
    )


def get_unique_id(item: dict[str, Any]) -> str:
    """Extract a stable string identifier for deduplication."""
    if item.get("id") is not None:
        return str(item["id"])
    if item.get("slug"):
        return str(item["slug"])
    return f"{item.get('title', 'unknown')}::{(item.get('company') or {}).get('name', 'unknown')}"


def build_direct_url(item: dict[str, Any]) -> str:
    """Build the direct public URL for an internship listing."""
    slug = item.get("slug")
    if slug:
        return f"{SITE_BASE_URL}/{slug}"
    return SITE_BASE_URL


def format_duration(raw_duration: Any) -> str:
    """Format raw duration values like '3' or '3 month' cleanly."""
    text = str(raw_duration or "").strip()
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return f"{text} Months"
    return text or "3 Months"


def load_seen_ids(path: Path) -> list[str]:
    """Load previously notified internship IDs from seen.json."""
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [str(x) for x in data]
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Could not read %s (%s); starting with empty list.", path, exc)
    return []


def save_seen_ids(path: Path, seen_ids: list[str]) -> None:
    """Persist seen internship IDs in deterministic JSON format."""
    path.write_text(json.dumps(seen_ids, indent=2) + "\n", encoding="utf-8")


def send_email_alert(
    smtp_host: str,
    smtp_port: int,
    email_user: str,
    email_pass: str,
    email_to: str,
    items: list[dict[str, Any]],
) -> None:
    """Send a single formatted email (plain text + HTML) with all newly matched internships."""
    count = len(items)
    subject = (
        f"[VTU Internyet] {count} New Free Remote 3-Month Internship"
        + ("s" if count != 1 else "")
    )

    plain_lines = [
        f"Found {count} new matching VTU Internyet internship(s) (Free, Remote, 3 Months, Approved):",
        "",
    ]
    html_cards: list[str] = []

    for item in items:
        title = str(item.get("title") or "Untitled Internship").strip()
        company_name = str((item.get("company") or {}).get("name") or "Unknown Company").strip()
        duration = format_duration(item.get("duration"))
        mode = str(item.get("work_mode") or "Remote").strip()
        deadline = str(item.get("deadline") or "Not specified").strip()
        direct_url = build_direct_url(item)

        plain_lines.extend(
            [
                f"- {title} at {company_name}",
                f"  Duration: {duration} | Mode: {mode} | Fee: Free (₹0) | Apply By: {deadline}",
                f"  Link: {direct_url}",
                "",
            ]
        )

        html_cards.append(
            f"""
            <div style="border:1px solid #e5e7eb;border-radius:8px;padding:16px;margin-bottom:14px;background:#ffffff;">
              <h3 style="margin:0 0 6px 0;font-size:16px;">
                <a href="{html.escape(direct_url)}" style="color:#2563eb;text-decoration:none;">
                  {html.escape(title)}
                </a>
              </h3>
              <p style="margin:0 0 8px 0;color:#374151;font-size:14px;">
                <strong>Company:</strong> {html.escape(company_name)}
              </p>
              <p style="margin:0 0 10px 0;color:#4b5563;font-size:13px;">
                <strong>Duration:</strong> {html.escape(duration)} &nbsp;|&nbsp;
                <strong>Mode:</strong> {html.escape(mode)} &nbsp;|&nbsp;
                <strong>Fee:</strong> Free (₹0) &nbsp;|&nbsp;
                <strong>Apply By:</strong> {html.escape(deadline)}
              </p>
              <a href="{html.escape(direct_url)}"
                 style="display:inline-block;padding:8px 14px;background:#2563eb;color:#ffffff;text-decoration:none;border-radius:6px;font-size:13px;">
                View Internship
              </a>
            </div>
            """
        )

    html_body = f"""\
<!DOCTYPE html>
<html>
  <body style="font-family:Arial,sans-serif;background:#f9fafb;padding:20px;color:#111827;">
    <div style="max-width:640px;margin:0 auto;">
      <h2 style="margin-top:0;color:#111827;">VTU Internyet Monitor</h2>
      <p style="color:#4b5563;font-size:14px;">
        Found <strong>{count}</strong> new matching internship{"s" if count != 1 else ""}
        (Free, Remote, 3 Months, Approved):
      </p>
      {"".join(html_cards)}
    </div>
  </body>
</html>
"""

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = email_user
    msg["To"] = email_to
    msg.set_content("\n".join(plain_lines))
    msg.add_alternative(html_body, subtype="html")

    context = ssl.create_default_context()
    if smtp_port == 465:
        with smtplib.SMTP_SSL(smtp_host, smtp_port, context=context, timeout=REQUEST_TIMEOUT) as server:
            server.login(email_user, email_pass)
            server.send_message(msg)
    else:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=REQUEST_TIMEOUT) as server:
            server.starttls(context=context)
            server.login(email_user, email_pass)
            server.send_message(msg)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Monitor VTU Internyet for matching internships.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and filter listings without sending email alerts or modifying seen.json.",
    )
    parser.add_argument(
        "--seen-file",
        type=Path,
        default=DEFAULT_SEEN_PATH,
        help="Path to the seen.json deduplication file.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    email_user = os.environ.get("EMAIL_USER", "").strip()
    email_pass = os.environ.get("EMAIL_PASS", "").strip()
    email_to = os.environ.get("EMAIL_TO", "").strip() or email_user
    smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com"
    smtp_port = int(os.environ.get("SMTP_PORT", "465").strip() or "465")

    if not args.dry_run and (not email_user or not email_pass):
        logger.error("EMAIL_USER and EMAIL_PASS environment variables must be set.")
        return 1

    session = build_session()
    seen_list = load_seen_ids(args.seen_file)
    seen_set = set(seen_list)

    logger.info("Fetching internships from VTU Internyet API...")
    internships = fetch_all_internships(session)
    logger.info("Total Free + Remote listings fetched: %d", len(internships))

    matching = [item for item in internships if matches_all_criteria(item)]
    logger.info("Listings matching ALL criteria (Free, Remote, 3 months, Approved): %d", len(matching))

    new_matches = [item for item in matching if get_unique_id(item) not in seen_set]
    logger.info("New unnotified matches: %d", len(new_matches))

    if not new_matches:
        return 0

    if args.dry_run:
        for item in new_matches:
            print(
                f"[MATCH] ID={get_unique_id(item)} | "
                f"Title={item.get('title')} | "
                f"Company={(item.get('company') or {}).get('name')} | "
                f"Duration={format_duration(item.get('duration'))} | "
                f"Mode={item.get('work_mode')} | "
                f"Fee=Free | "
                f"URL={build_direct_url(item)}"
            )
        return 0

    try:
        send_email_alert(smtp_host, smtp_port, email_user, email_pass, email_to, new_matches)
    except Exception as exc:
        logger.error("Failed to send email alert: %s", exc)
        return 1

    for item in new_matches:
        uid = get_unique_id(item)
        if uid not in seen_set:
            seen_list.append(uid)
            seen_set.add(uid)

    save_seen_ids(args.seen_file, seen_list)
    logger.info("Sent email alert to %s and updated %s with %d internship(s).", email_to, args.seen_file, len(new_matches))

    return 0


if __name__ == "__main__":
    sys.exit(main())
