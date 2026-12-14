#!/usr/bin/env python3
"""
Single-file Azure Automation Python Runbook.
Built to 'design-taste-frontend' standards:
  - Authentic Microsoft application vector marks
  - Daily Activity & Prompt Momentum dual-metric SVG time-series
  - Strict typographic hierarchy and tabular numbers
  - Zero emojis, zero AI slop words, zero external CSS/JS dependencies
Requires Azure Automation System-Assigned Managed Identity with 'Reports.Read.All' (and optionally 'Mail.Send') Graph permissions.
"""

import os
import io
import csv
import sys
import json
import base64
import logging
from datetime import datetime, date, timedelta
from typing import List, Dict, Any, Optional, Tuple
import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

try:
    import automationassets
except ImportError:
    automationassets = None

class _FlushingStreamHandler(logging.StreamHandler):
    def emit(self, record):
        super().emit(record)
        self.flush()


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
    handlers=[_FlushingStreamHandler(sys.stdout)],
    force=True,
)
logger = logging.getLogger("azure_runbook")


def get_automation_var(name: str, fallback: str = "") -> str:
    """Retrieves an Azure Automation asset variable, falling back to environment variables."""
    if automationassets:
        try:
            val = automationassets.get_automation_variable(name)
            if val is not None and str(val).strip():
                clean_val = str(val).strip().strip('"')
                if clean_val:
                    return clean_val
        except Exception as e:
            logger.debug(f"Could not read automation variable '{name}': {e}")

    candidates = [
        name,
        name.replace("CopilotReport-", ""),
        name.replace("CopilotReport-", "").replace("-", "_").upper(),
        name.replace("-", "_").upper(),
    ]
    for key in candidates:
        val = os.getenv(key)
        if val and val.strip():
            return val.strip().strip('"')
    return fallback


# Report identity. Bicep replaces the placeholder per runbook (e.g. 'weekly', 'monthly').
# When unreplaced (local run / legacy runbook), the legacy single-report variables are used.
REPORT_KEY = "__REPORT_KEY__"
if REPORT_KEY.startswith("__"):
    REPORT_KEY = ""


def get_report_var(suffix: str, legacy_name: str, fallback: str = "") -> str:
    """Reads 'CopilotReport-<key>-<suffix>' first, then falls back to the legacy shared variable."""
    if REPORT_KEY and REPORT_KEY != "report":
        val = get_automation_var(f"CopilotReport-{REPORT_KEY}-{suffix}", "")
        if val and val.strip():
            return val.strip()
    return get_automation_var(legacy_name, fallback)


raw_period = get_report_var("Period", "CopilotReport-Period", os.getenv("REPORT_PERIOD", "D28")).strip().upper()
REPORT_PERIOD = "D28" if raw_period in ["D28", "D30", ""] else raw_period

MAIL_SENDER = get_automation_var("CopilotReport-MailSender", os.getenv("MAIL_SENDER", "")).strip()
_recipients_raw = get_report_var("Recipients", "CopilotReport-MailRecipients", os.getenv("MAIL_RECIPIENTS", ""))
MAIL_RECIPIENTS = [e.strip() for e in _recipients_raw.split(",") if e.strip()]

def get_default_subject(period: str = "") -> str:
    """Returns email subject with reporting window and current date (no time component)."""
    labels = {"D7": "Last 7 Days", "D28": "Last 28 Days", "D90": "Last 90 Days", "D180": "Last 180 Days"}
    window = labels.get((period or "").upper(), "")
    middle = f" ({window})" if window else ""
    return f"Microsoft 365 Copilot Adoption & Usage Report{middle} - {datetime.now().strftime('%d %b %Y')}"

IDENTITY_ENDPOINT = os.getenv("IDENTITY_ENDPOINT") or os.getenv("MSI_ENDPOINT")
IDENTITY_HEADER = os.getenv("IDENTITY_HEADER") or os.getenv("MSI_SECRET")


def get_token() -> str:
    """Acquires a Microsoft Graph token strictly via Azure Automation Managed Identity."""
    if not IDENTITY_ENDPOINT or not IDENTITY_HEADER:
        raise RuntimeError(
            "Azure Managed Identity is required: IDENTITY_ENDPOINT / IDENTITY_HEADER environment variables not found. "
            "Ensure that System-Assigned Managed Identity is enabled on this Azure Automation Account."
        )

    logger.info("Acquiring Microsoft Graph token via Azure Automation System-Assigned Managed Identity...")
    headers = {"X-IDENTITY-HEADER": IDENTITY_HEADER, "Metadata": "true"}
    url_bypass = f"{IDENTITY_ENDPOINT}?resource=https://graph.microsoft.com/&api-version=2019-08-01&bypass_cache=true"
    url_std = f"{IDENTITY_ENDPOINT}?resource=https://graph.microsoft.com/&api-version=2019-08-01"

    res = None
    try:
        res = requests.get(url_bypass, headers=headers, timeout=25)
        if res.status_code != 200:
            res = requests.get(url_std, headers=headers, timeout=25)
    except Exception:
        res = requests.get(url_std, headers=headers, timeout=25)

    res.raise_for_status()
    token = res.json().get("access_token")
    if not token:
        raise RuntimeError("Managed Identity endpoint did not return an access_token.")

    try:
        parts = token.split(".")
        if len(parts) >= 2:
            payload = parts[1]
            padded = payload + "=" * (-len(payload) % 4)
            claims = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
            roles = claims.get("roles", [])
            appid = claims.get("appid", "unknown")
            logger.info(f"Managed Identity Token Claims -> AppId: {appid}, Roles: {roles}")
            if "Reports.Read.All" not in roles:
                logger.warning(
                    f"Reports.Read.All permission not found in current token roles ({roles}). "
                    "Azure Managed Identity endpoint may still be returning a cached token. "
                    "Cache TTL usually clears within 30-60 minutes."
                )
    except Exception as parse_err:
        logger.debug(f"Could not parse token claims: {parse_err}")

    return token


PAID_COPILOT_SERVICE_PLANS = {
    "M365_COPILOT_APPS",
    "M365_COPILOT_TEAMS",
    "M365_COPILOT_BUSINESS_CHAT",
    "M365_COPILOT_SHAREPOINT",
    "M365_COPILOT_INTELLIGENT_SEARCH",
    "MICROSOFT_365_COPILOT",
}


def _period_to_days(period: str) -> int:
    mapping = {"D7": 7, "D28": 28, "D30": 28, "D90": 90, "D180": 180}
    clean = (period or "D28").strip().upper()
    if clean in mapping:
        return mapping[clean]
    if clean.startswith("D") and clean[1:].isdigit():
        return int(clean[1:])
    return 28


def _parse_date(date_str: str) -> Optional[date]:
    if not date_str:
        return None
    try:
        return datetime.strptime(date_str.strip()[:10], "%Y-%m-%d").date()
    except Exception:
        return None


def _is_in_period(date_str: str, cutoff_date: date) -> bool:
    dt = _parse_date(date_str)
    return bool(dt and dt >= cutoff_date)


def fetch_report(token: str, period: str = "D28") -> List[Dict[str, Any]]:
    """Fetches ALL pages of Copilot usage user detail report from Graph API v2."""
    if period.upper() in ["D30", ""]:
        period = "D28"
    url = f"https://graph.microsoft.com/beta/reports/getMicrosoft365CopilotUsageUserDetail(period='{period}')"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    logger.info(f"Querying Graph API user details (paginated): {url}")

    raw_records: List[Dict[str, Any]] = []
    pages = 0
    max_pages = 50
    seen_urls = set()
    next_url: Optional[str] = url

    while next_url and pages < max_pages:
        if next_url in seen_urls:
            logger.warning(f"Stopping pagination: repeated @odata.nextLink detected on page {pages + 1}.")
            break
        seen_urls.add(next_url)
        try:
            res = requests.get(next_url, headers=headers, allow_redirects=True, timeout=60)
            res.raise_for_status()
        except requests.exceptions.HTTPError as e:
            err_body = res.text if 'res' in locals() else str(e)
            logger.error(f"Graph API Request Failed (HTTP {res.status_code}): {err_body}")
            if res.status_code == 403:
                logger.error(
                    "403 Forbidden: The Managed Identity is missing 'Reports.Read.All' application permission, "
                    "or the Azure AD token cache has not propagated yet. "
                    "Run: pwsh ./scripts/Grant-GraphPermissions.ps1 -Mi <ManagedIdentityPrincipalId>"
                )
            raise

        content_type = res.headers.get("Content-Type", "")
        raw_text = res.text.strip()
        pages += 1

        if "application/json" in content_type or raw_text.startswith("{") or raw_text.startswith("["):
            data = res.json()
            if isinstance(data, dict):
                page_items = data.get("value", [])
                raw_records.extend(page_items)
                candidate_next = data.get("@odata.nextLink")
                logger.info(f"Usage report page {pages}: {len(page_items)} records (has nextLink={bool(candidate_next)})")
                if not page_items or candidate_next == next_url:
                    next_url = None
                else:
                    next_url = candidate_next
            else:
                raw_records.extend(data)
                next_url = None
        else:
            reader = csv.DictReader(io.StringIO(raw_text))
            raw_records.extend(list(reader))
            next_url = None

    logger.info(f"Fetched {len(raw_records)} raw usage records across {pages} page(s).")

    # Compute period cutoff date from reportRefreshDate (fallback: today UTC)
    ref_dates = [_parse_date(r.get("reportRefreshDate") or r.get("Report Refresh Date") or "") for r in raw_records]
    valid_ref_dates = [d for d in ref_dates if d is not None]
    ref_date = max(valid_ref_dates) if valid_ref_dates else datetime.utcnow().date()
    cutoff_date = ref_date - timedelta(days=_period_to_days(period))
    logger.info(f"Period cutoff date for {period}: {cutoff_date.isoformat()} (ref: {ref_date.isoformat()})")

    return [_normalize_record(r, cutoff_date=cutoff_date) for r in raw_records]


def fetch_licensed_copilot_users(token: str) -> Optional[List[Dict[str, str]]]:
    """
    Returns currently licensed Microsoft 365 Copilot users from Entra ID (/v1.0/subscribedSkus + /v1.0/users).
    Detects any SKU containing paid M365 Copilot service plans (e.g. standalone Copilot, Business Premium + Copilot, E7).
    Returns None if permissions (Organization.Read.All / User.Read.All) are missing so caller can fall back gracefully.
    """
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    try:
        r_sku = requests.get("https://graph.microsoft.com/v1.0/subscribedSkus", headers=headers, timeout=30)
        if r_sku.status_code == 403:
            logger.warning(
                "License filtering skipped: Managed Identity lacks 'Organization.Read.All' (HTTP 403 on /subscribedSkus). "
                "Re-run scripts/Grant-GraphPermissions.ps1 to enable strict licensed-user filtering."
            )
            return None
        r_sku.raise_for_status()
        skus = r_sku.json().get("value", [])
    except Exception as e:
        logger.warning(f"License filtering skipped (could not query /subscribedSkus): {e}")
        return None

    copilot_plan_ids = set()
    copilot_sku_ids = set()
    matched_sku_names = []
    for sku in skus:
        plans = sku.get("servicePlans", [])
        matching_plans = [
            p.get("servicePlanId")
            for p in plans
            if (p.get("servicePlanName") or "").upper() in PAID_COPILOT_SERVICE_PLANS
            and p.get("servicePlanId")
        ]
        if matching_plans:
            copilot_plan_ids.update(matching_plans)
            if sku.get("skuId"):
                copilot_sku_ids.add(sku["skuId"])
            matched_sku_names.append(f"{sku.get('skuPartNumber')} ({sku.get('consumedUnits', 0)})")

    if not copilot_plan_ids and not copilot_sku_ids:
        logger.warning("No paid Microsoft 365 Copilot SKUs found in /subscribedSkus; skipping license filter.")
        return None

    logger.info(f"Detected paid Copilot SKUs: {', '.join(matched_sku_names)}")

    licensed_users: List[Dict[str, str]] = []
    next_url: Optional[str] = (
        "https://graph.microsoft.com/v1.0/users"
        "?$select=id,displayName,userPrincipalName,accountEnabled,assignedLicenses,assignedPlans&$top=999"
    )
    try:
        while next_url:
            r_u = requests.get(next_url, headers=headers, timeout=60)
            if r_u.status_code == 403:
                logger.warning(
                    "License filtering skipped: Managed Identity lacks 'User.Read.All' (HTTP 403 on /users). "
                    "Re-run scripts/Grant-GraphPermissions.ps1 to enable strict licensed-user filtering."
                )
                return None
            r_u.raise_for_status()
            data = r_u.json()
            for u in data.get("value", []):
                has_enabled_plan = any(
                    ap.get("capabilityStatus") == "Enabled" and ap.get("servicePlanId") in copilot_plan_ids
                    for ap in u.get("assignedPlans", [])
                )
                if not has_enabled_plan:
                    # Fallback check on assignedLicenses if assignedPlans is empty
                    for lic in u.get("assignedLicenses", []):
                        if lic.get("skuId") in copilot_sku_ids:
                            disabled = set(lic.get("disabledPlans", []))
                            if not copilot_plan_ids.issubset(disabled):
                                has_enabled_plan = True
                                break
                if has_enabled_plan:
                    upn = (u.get("userPrincipalName") or "").strip()
                    if upn:
                        licensed_users.append({
                            "user_principal_name": upn,
                            "display_name": (u.get("displayName") or upn.split("@")[0]).strip(),
                        })
            next_url = data.get("@odata.nextLink")
    except Exception as e:
        logger.warning(f"License filtering skipped (could not query /users): {e}")
        return None

    logger.info(f"Identified {len(licensed_users)} currently licensed Microsoft 365 Copilot users.")
    return licensed_users


def merge_licensed_with_usage(
    licensed_users: Optional[List[Dict[str, str]]],
    usage_records: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Reconciles Entra ID licensed Copilot users with Graph usage records:
    - Excludes unlicensed / free Copilot Chat / former users.
    - Includes currently licensed users with 0 recorded usage as Inactive.
    """
    if licensed_users is None:
        return usage_records

    usage_by_upn = {
        (r.get("user_principal_name") or "").strip().lower(): r
        for r in usage_records
        if r.get("user_principal_name")
    }

    merged: List[Dict[str, Any]] = []
    matched_count = 0
    zero_usage_added = 0

    for lu in licensed_users:
        key = lu["user_principal_name"].lower()
        if key in usage_by_upn:
            rec = dict(usage_by_upn[key])
            if not rec.get("display_name") or rec["display_name"] == rec["user_principal_name"].split("@")[0]:
                rec["display_name"] = lu["display_name"]
            merged.append(rec)
            matched_count += 1
        else:
            merged.append({
                "user_principal_name": lu["user_principal_name"],
                "display_name": lu["display_name"],
                "last_activity_date": "",
                "is_active": False,
                "apps_used": [],
                "total_active_days": 0,
                "prompts_submitted": 0,
                "app_last_activity": {
                    "Teams": "", "Chat": "", "Word": "", "Excel": "",
                    "PowerPoint": "", "Outlook": "", "OneNote": "", "Loop": "",
                },
            })
            zero_usage_added += 1

    excluded_count = len(usage_records) - matched_count
    logger.info(
        f"License reconciliation complete: {len(merged)} licensed seats "
        f"({matched_count} matched in usage report, {zero_usage_added} licensed with no usage record, "
        f"{excluded_count} unlicensed/former users excluded)."
    )
    return merged


def fetch_trend(token: str, period: str = "D28") -> List[Dict[str, Any]]:
    """Fetches Copilot daily trend from Graph API."""
    if period.upper() in ["D30", ""]:
        period = "D28"
    url = f"https://graph.microsoft.com/beta/reports/getMicrosoft365CopilotUserCountTrend(period='{period}')"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    logger.info(f"Querying Graph API daily trend: {url}")
    try:
        res = requests.get(url, headers=headers, allow_redirects=True, timeout=60)
        res.raise_for_status()
        val = res.json().get("value", [])
        if val:
            adoption = val[0].get("adoptionByDate", [])
            adoption.sort(key=lambda x: x.get("reportDate", ""))
            return adoption
    except Exception as e:
        logger.warning(f"Trend data could not be fetched: {e}")
    return []


def _normalize_record(raw: Dict[str, Any], cutoff_date: Optional[date] = None) -> Dict[str, Any]:
    def get_val(*keys: str) -> Optional[str]:
        for k in keys:
            if k in raw and raw[k] is not None:
                v = str(raw[k]).strip()
                if v != "":
                    return v
            for rk, rv in raw.items():
                if rk.lower().replace(" ", "").replace("_", "") == k.lower().replace(" ", "").replace("_", ""):
                    if rv is not None and str(rv).strip() != "":
                        return str(rv).strip()
        return None

    upn = get_val("userPrincipalName", "User Principal Name", "upn") or "Unknown"
    display_name = get_val("displayName", "Display Name") or upn.split("@")[0]
    last_act = get_val("lastActivityDate", "Last Activity Date") or ""

    period_info = {}
    if "copilotActivityUserDetailsByPeriod" in raw and isinstance(raw["copilotActivityUserDetailsByPeriod"], list):
        if len(raw["copilotActivityUserDetailsByPeriod"]) > 0:
            period_info = raw["copilotActivityUserDetailsByPeriod"][0] or {}

    total_days = int(period_info.get("activeUsageDaysAllApps", 0) or 0)
    prompts = int(period_info.get("promptsSubmittedAllApps", 0) or 0)

    app_last_activity = {
        "Teams": get_val("microsoftTeamsCopilotLastActivityDate", "Teams Copilot Last Activity Date") or "",
        "Chat": get_val("copilotChatLastActivityDate", "copilotChatWorkLastActivityDate") or "",
        "Word": get_val("wordCopilotLastActivityDate", "Word Copilot Last Activity Date") or "",
        "Excel": get_val("excelCopilotLastActivityDate", "Excel Copilot Last Activity Date") or "",
        "PowerPoint": get_val("powerPointCopilotLastActivityDate", "PowerPoint Copilot Last Activity Date") or "",
        "Outlook": get_val("outlookCopilotLastActivityDate", "Outlook Copilot Last Activity Date") or "",
        "OneNote": get_val("oneNoteCopilotLastActivityDate", "OneNote Copilot Last Activity Date") or "",
        "Loop": get_val("loopCopilotLastActivityDate", "Loop Copilot Last Activity Date") or "",
    }
    if cutoff_date is not None:
        apps_used = [app for app, act_date in app_last_activity.items() if _is_in_period(act_date, cutoff_date)]
        is_active = bool(total_days > 0 or prompts > 0 or _is_in_period(last_act, cutoff_date))
    else:
        apps_used = [app for app, act_date in app_last_activity.items() if act_date]
        is_active = bool(total_days > 0 or prompts > 0)

    return {
        "user_principal_name": upn,
        "display_name": display_name,
        "last_activity_date": last_act,
        "is_active": is_active,
        "apps_used": apps_used,
        "total_active_days": total_days,
        "prompts_submitted": prompts,
        "app_last_activity": app_last_activity,
    }


def _is_weekday(date_str: str) -> bool:
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").weekday() < 5
    except Exception:
        return True



def render_trend_table(trend_points: List[Dict[str, Any]], period: str = "D28", total_users: int = 30) -> tuple:
    """
    Renders activity and momentum trend table.
    Returns (section_title, html_table).
    If period is D7 (or <= 7 points), renders a daily progression.
    Otherwise, renders weekly intervals.
    """
    if not trend_points:
        return "", ""
    sorted_points = sorted(trend_points, key=lambda x: x.get("reportDate", ""))
    is_daily = (period.upper() == "D7" or len(sorted_points) <= 7)

    if is_daily:
        section_title = "Daily Activity & Prompt Momentum"
        col_window = "Date"
        col_users = "Daily Active Users"
        col_prompts = "Daily Prompts"
        items = []
        for p in sorted_points:
            d_str = p.get("reportDate", "")
            try:
                dt = datetime.strptime(d_str, "%Y-%m-%d")
                lbl = dt.strftime("%d %b (%a)")
            except Exception:
                lbl = d_str
            items.append({
                "label": lbl,
                "prefix": "",
                "active_users": p.get("anyAppActiveUsers", 0),
                "prompts": p.get("promptsSubmitted", 0),
            })
    else:
        section_title = "Weekly Activity & Prompt Momentum"
        col_window = "Window"
        col_users = "Weekly Active Users"
        col_prompts = "Weekly Prompts"
        items = []
        chunk_size = 7
        for i in range(0, len(sorted_points), chunk_size):
            chunk = sorted_points[i:i+chunk_size]
            if not chunk:
                continue
            start_d = chunk[0].get("reportDate", "")
            end_d = chunk[-1].get("reportDate", "")
            try:
                start_lbl = datetime.strptime(start_d, "%Y-%m-%d").strftime("%d %b")
                end_lbl = datetime.strptime(end_d, "%Y-%m-%d").strftime("%d %b")
                lbl = f"{start_lbl} – {end_lbl}"
            except Exception:
                lbl = f"{start_d} – {end_d}"
            max_active = max((p.get("anyAppActiveUsers", 0) for p in chunk), default=0)
            total_prompts = sum(p.get("promptsSubmitted", 0) for p in chunk)
            items.append({
                "label": lbl,
                "prefix": f"Week {len(items) + 1}",
                "active_users": max_active,
                "prompts": total_prompts,
            })

    max_prompts = max((it["prompts"] for it in items), default=1) or 1
    rows = []
    for it in items:
        u_rate = round((it["active_users"] / total_users * 100), 1) if total_users > 0 else 0
        p_pct = min(max(round((it["prompts"] / max_prompts * 100), 1), 2), 100)
        if it["prefix"]:
            cell_label = f"{it['prefix']} <span style=\"font-size:11px;font-weight:400;color:#64748b;\">({it['label']})</span>"
        else:
            cell_label = f"<span style=\"font-weight:600;color:#0f172a;\">{it['label']}</span>"

        rows.append(f"""
        <tr style="border-bottom:1px solid #f1f5f9;font-size:12px;">
            <td style="padding:10px 10px;font-weight:600;color:#0f172a;width:150px;white-space:nowrap;">
                {cell_label}
            </td>
            <td style="padding:10px 10px;width:160px;">
                <div style="font-size:11px;font-weight:600;color:#0284c7;font-variant-numeric:tabular-nums;margin-bottom:3px;">
                    {it['active_users']} active <span style="color:#94a3b8;font-weight:400;">({u_rate}%)</span>
                </div>
                <div style="background:#f1f5f9;height:4px;border-radius:2px;overflow:hidden;width:100%;">
                    <div style="background:#0284c7;width:{min(max(u_rate, 2), 100)}%;height:4px;border-radius:2px;"></div>
                </div>
            </td>
            <td style="padding:10px 10px;width:160px;">
                <div style="font-size:11px;font-weight:600;color:#0f172a;font-variant-numeric:tabular-nums;margin-bottom:3px;">
                    {it['prompts']:,} prompts
                </div>
                <div style="background:#f1f5f9;height:4px;border-radius:2px;overflow:hidden;width:100%;">
                    <div style="background:#0f172a;width:{p_pct}%;height:4px;border-radius:2px;"></div>
                </div>
            </td>
        </tr>
        """)

    table_html = f"""
    <div style="border:1px solid #e2e8f0;border-radius:6px;overflow:hidden;margin-bottom:24px;background:#ffffff;">
        <table style="width:100%;border-collapse:collapse;text-align:left;">
            <thead>
                <tr style="background:#f8fafc;font-size:10px;color:#475569;text-transform:uppercase;letter-spacing:0.05em;border-bottom:1px solid #e2e8f0;">
                    <th style="padding:8px 10px;">{col_window}</th>
                    <th style="padding:8px 10px;">{col_users}</th>
                    <th style="padding:8px 10px;">{col_prompts}</th>
                </tr>
            </thead>
            <tbody>{''.join(rows)}</tbody>
        </table>
    </div>
    """
    return section_title, table_html


def aggregate_metrics(users: List[Dict[str, Any]], period: str = "D28", trend: List[Dict[str, Any]] = None) -> Dict[str, Any]:
    total_users = len(users)
    active_users = sum(1 for u in users if u["is_active"])
    inactive_users = total_users - active_users
    adoption_rate = round((active_users / total_users * 100), 1) if total_users > 0 else 0.0
    total_prompts = sum(u.get("prompts_submitted", 0) for u in users)
    avg_prompts = round(total_prompts / active_users, 1) if active_users > 0 else 0.0

    apps = ["Teams", "Chat", "Outlook", "Word", "Excel", "PowerPoint", "Loop", "OneNote"]
    app_stats = {}
    for app in apps:
        count = sum(1 for u in users if app in u.get("apps_used", []))
        rate = round((count / total_users * 100), 1) if total_users > 0 else 0.0
        app_stats[app] = {"active_count": count, "adoption_rate": rate}

    period_labels = {
        "D7": "Last 7 Days",
        "D28": "Last 28 Days",
        "D30": "Last 28 Days",
        "D90": "Last 90 Days",
        "D180": "Last 180 Days",
    }
    clean_p = period.upper() if period else "D28"
    period_label = period_labels.get(clean_p, f"Last {clean_p[1:]} Days" if clean_p.startswith("D") else f"Period: {clean_p}")

    return {
        "period": period,
        "period_label": period_label,
        "total_users": total_users,
        "active_users": active_users,
        "inactive_users": inactive_users,
        "adoption_rate": adoption_rate,
        "total_prompts": total_prompts,
        "avg_prompts": avg_prompts,
        "app_stats": app_stats,
        "trend_points": trend or [],
        "top_users": sorted(users, key=lambda x: (x.get("prompts_submitted", 0), x["total_active_days"]), reverse=True)[:10],
        "inactive_list": [u for u in users if not u["is_active"]],
    }


def generate_html(metrics: Dict[str, Any]) -> str:
    app_names = {
        "Teams": "Microsoft Teams", "Chat": "Business Chat", "Outlook": "Microsoft Outlook",
        "Word": "Microsoft Word", "Excel": "Microsoft Excel", "PowerPoint": "Microsoft PowerPoint",
        "Loop": "Microsoft Loop", "OneNote": "Microsoft OneNote",
    }
    apps_items = list(metrics["app_stats"].items())
    apps_rows = []
    for i in range(0, len(apps_items), 2):
        pair = apps_items[i:i+2]
        tds = []
        for app_name, stats in pair:
            title = app_names.get(app_name, app_name)
            rate = stats["adoption_rate"]
            tds.append(f"""
            <td style="width: 50%; vertical-align: top; padding: 4px; box-sizing: border-box;">
                <div style="background: #ffffff; border: 1px solid #e2e8f0; border-radius: 6px; padding: 10px 12px;">
                    <table style="width: 100%; border-collapse: collapse; margin-bottom: 6px;">
                        <tr>
                            <td style="vertical-align: middle; padding: 0; font-size: 12px; font-weight: 600; color: #0f172a; white-space: nowrap;">
                                {title}
                            </td>
                            <td style="text-align: right; vertical-align: middle; font-size: 11px; font-weight: 600; color: #475569; font-variant-numeric: tabular-nums; white-space: nowrap; padding: 0;">
                                {stats['active_count']} <span style="color: #94a3b8; font-weight: 400;">({rate}%)</span>
                            </td>
                        </tr>
                    </table>
                    <div style="background: #f1f5f9; border-radius: 2px; height: 4px; overflow: hidden; width: 100%;">
                        <div style="background: #0f172a; width: {min(max(rate, 1), 100)}%; height: 4px; border-radius: 2px;"></div>
                    </div>
                </div>
            </td>
            """)
        if len(pair) == 1:
            tds.append('<td style="width: 50%; padding: 4px;"></td>')
        apps_rows.append(f"<tr>{''.join(tds)}</tr>")
    apps_table = f'<table style="width: 100%; border-collapse: collapse; margin-bottom: 24px;">{"".join(apps_rows)}</table>'

    top_rows = ""
    for idx, u in enumerate(metrics["top_users"], 1):
        badges = "".join(f'<span style="background:#f8fafc;color:#334155;border:1px solid #e2e8f0;font-size:10px;padding:1px 5px;border-radius:3px;margin:1px;display:inline-block;">{a}</span>' for a in u["apps_used"]) or '<span style="color:#94a3b8;font-size:11px;">None</span>'
        top_rows += f"""
        <tr style="border-bottom:1px solid #f1f5f9;font-size:12px;">
            <td style="padding:9px 10px;font-weight:600;color:#64748b;width:32px;">#{idx}</td>
            <td style="padding:9px 10px;font-weight:600;color:#0f172a;">
                {u['display_name']}
                <div style="font-size:11px;color:#64748b;font-family:ui-monospace,monospace;font-weight:400;">{u['user_principal_name']}</div>
            </td>
            <td style="padding:9px 10px;text-align:right;font-weight:600;color:#0f172a;font-variant-numeric:tabular-nums;">{u.get('prompts_submitted', 0):,}</td>
            <td style="padding:9px 10px;text-align:right;color:#475569;font-variant-numeric:tabular-nums;">{u['total_active_days']} d</td>
            <td style="padding:9px 10px;">{badges}</td>
        </tr>
        """

    inactive_rows = ""
    for u in metrics["inactive_list"][:8]:
        inactive_rows += f"""
        <tr style="border-bottom:1px solid #f8fafc;font-size:12px;">
            <td style="padding:8px 10px;color:#334155;font-weight:500;">{u['display_name']}</td>
            <td style="padding:8px 10px;color:#64748b;font-family:ui-monospace,monospace;font-size:11px;">{u['user_principal_name']}</td>
            <td style="padding:8px 10px;text-align:right;"><span style="background:#fef2f2;color:#991b1b;border:1px solid #fee2e2;padding:1px 6px;border-radius:3px;font-size:10px;font-weight:600;">0 Prompts</span></td>
        </tr>
        """
    if not inactive_rows:
        inactive_rows = '<tr><td colspan="3" style="padding:14px 10px;text-align:center;color:#15803d;font-size:12px;">All licensed accounts have recorded Copilot activity during this period.</td></tr>'

    trend_title, trend_html = render_trend_table(
        metrics.get("trend_points", []),
        period=metrics.get("period", "D28"),
        total_users=metrics.get("total_users", 30)
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
</head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;background:#f8fafc;margin:0;padding:24px 12px;color:#0f172a;-webkit-font-smoothing:antialiased;">
<div style="max-width:680px;margin:0 auto;background:#ffffff;border-radius:8px;border:1px solid #e2e8f0;overflow:hidden;box-shadow:0 1px 3px rgba(0,0,0,0.04);">
    <div style="padding:24px 28px;border-bottom:1px solid #e2e8f0;">
        <h1 style="margin:0 0 6px 0;font-size:22px;font-weight:700;letter-spacing:-0.02em;color:#0f172a;">Microsoft 365 Copilot Adoption</h1>
        <div style="font-size:12px;color:#64748b;">Reporting Window: <strong>{metrics.get('period_label', 'Last 28 Days')}</strong> &bull; Generated {datetime.now().strftime('%d %b %Y, %H:%M')}</div>
    </div>
    <div style="padding:24px 28px;">
        <table style="width:100%;margin-bottom:24px;text-align:left;border-collapse:separate;border-spacing:6px 0;">
            <tr>
                <td style="padding:12px 10px;background:#ffffff;border:1px solid #e2e8f0;border-radius:6px;width:20%;vertical-align:top;">
                    <div style="font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:0.05em;color:#64748b;">Assigned</div>
                    <div style="font-size:22px;font-weight:700;color:#0f172a;margin-top:4px;font-variant-numeric:tabular-nums;">{metrics['total_users']}</div>
                    <div style="font-size:10px;color:#94a3b8;margin-top:4px;">Seats</div>
                </td>
                <td style="padding:12px 10px;background:#ffffff;border:1px solid #e2e8f0;border-radius:6px;width:20%;vertical-align:top;">
                    <div style="font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:0.05em;color:#64748b;">Active</div>
                    <div style="font-size:22px;font-weight:700;color:#0f172a;margin-top:4px;font-variant-numeric:tabular-nums;">{metrics['active_users']}</div>
                    <div style="font-size:10px;color:#94a3b8;margin-top:4px;">{metrics['adoption_rate']}% rate</div>
                </td>
                <td style="padding:12px 10px;background:#ffffff;border:1px solid #e2e8f0;border-radius:6px;width:20%;vertical-align:top;">
                    <div style="font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:0.05em;color:#64748b;">Adoption</div>
                    <div style="font-size:22px;font-weight:700;color:#0284c7;margin-top:4px;font-variant-numeric:tabular-nums;">{metrics['adoption_rate']}%</div>
                    <div style="font-size:10px;color:#94a3b8;margin-top:4px;">Utilization</div>
                </td>
                <td style="padding:12px 10px;background:#ffffff;border:1px solid #e2e8f0;border-radius:6px;width:20%;vertical-align:top;">
                    <div style="font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:0.05em;color:#64748b;">Prompts</div>
                    <div style="font-size:22px;font-weight:700;color:#0f172a;margin-top:4px;font-variant-numeric:tabular-nums;">{metrics['total_prompts']:,}</div>
                    <div style="font-size:10px;color:#94a3b8;margin-top:4px;">{metrics['avg_prompts']} / user</div>
                </td>
                <td style="padding:12px 10px;background:#ffffff;border:1px solid #e2e8f0;border-radius:6px;width:20%;vertical-align:top;">
                    <div style="font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:0.05em;color:#64748b;">Inactive</div>
                    <div style="font-size:22px;font-weight:700;color:#991b1b;margin-top:4px;font-variant-numeric:tabular-nums;">{metrics['inactive_users']}</div>
                    <div style="font-size:10px;color:#94a3b8;margin-top:4px;">0 activity</div>
                </td>
            </tr>
        </table>

        {f'<div style="font-size:13px;font-weight:700;text-transform:uppercase;letter-spacing:0.04em;color:#0f172a;margin:26px 0 10px 0;border-bottom:1px solid #e2e8f0;padding-bottom:6px;">{trend_title}</div>{trend_html}' if trend_html else ''}

        <div style="font-size:13px;font-weight:700;text-transform:uppercase;letter-spacing:0.04em;color:#0f172a;margin:26px 0 10px 0;border-bottom:1px solid #e2e8f0;padding-bottom:6px;">Application Penetration</div>
        {apps_table}

        <div style="font-size:13px;font-weight:700;text-transform:uppercase;letter-spacing:0.04em;color:#0f172a;margin:30px 0 10px 0;border-bottom:1px solid #e2e8f0;padding-bottom:6px;">Top Active Contributors</div>
        <div style="border:1px solid #e2e8f0;border-radius:6px;overflow:hidden;margin-bottom:24px;">
            <table style="width:100%;border-collapse:collapse;text-align:left;">
                <thead><tr style="background:#f8fafc;font-size:10px;color:#475569;text-transform:uppercase;letter-spacing:0.05em;border-bottom:1px solid #e2e8f0;"><th style="padding:8px 10px;width:32px;">Rank</th><th style="padding:8px 10px;">User</th><th style="padding:8px 10px;text-align:right;">Prompts</th><th style="padding:8px 10px;text-align:right;">Days</th><th style="padding:8px 10px;">Applications</th></tr></thead>
                <tbody>{top_rows}</tbody>
            </table>
        </div>

        {f'<div style="font-size:13px;font-weight:700;text-transform:uppercase;letter-spacing:0.04em;color:#991b1b;margin:30px 0 10px 0;border-bottom:1px solid #e2e8f0;padding-bottom:6px;">License Optimization & Reallocation Candidates</div><div style="border:1px solid #e2e8f0;border-radius:6px;overflow:hidden;margin-bottom:24px;"><table style="width:100%;border-collapse:collapse;text-align:left;"><thead><tr style="background:#f8fafc;font-size:10px;color:#475569;text-transform:uppercase;letter-spacing:0.05em;border-bottom:1px solid #e2e8f0;"><th style="padding:8px 10px;">User</th><th style="padding:8px 10px;">Email</th><th style="padding:8px 10px;text-align:right;">Status</th></tr></thead><tbody>{inactive_rows}</tbody></table></div>' if inactive_rows else ''}

        <!-- Attachment Callout Card -->
        <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:6px;padding:16px;margin-top:24px;">
            <table style="width:100%;border-collapse:collapse;">
                <tr>
                    <td style="width:28px;vertical-align:top;padding-right:10px;">
                        <span style="background:#107C41;color:#ffffff;font-size:11px;font-weight:700;padding:3px 7px;border-radius:4px;display:inline-block;font-family:-apple-system,sans-serif;">XLS</span>
                    </td>
                    <td style="vertical-align:top;">
                        <div style="font-size:13px;font-weight:700;color:#0f172a;margin-bottom:3px;">Detailed User Audit Roster Attached</div>
                        <p style="font-size:12px;color:#475569;line-height:1.5;margin:0;">
                            For detailed departmental audits and user-level analysis, the complete roster of all <strong>{metrics['total_users']} licensed accounts</strong> with individual application engagement timestamps is attached as an Excel spreadsheet (<code>copilot_usage_roster_{metrics['period']}.xlsx</code>).
                        </p>
                    </td>
                </tr>
            </table>
        </div>
    </div>
    <div style="background:#f8fafc;padding:16px 28px;font-size:11px;color:#94a3b8;border-top:1px solid #e2e8f0;display:flex;justify-content:space-between;">
        <span>Microsoft 365 Copilot Usage Report</span>
        <span>Generated on {datetime.now().strftime('%d %b %Y')}</span>
    </div>
</div>
</body>
</html>"""


def build_audit_attachment(users: List[Dict[str, Any]], period: str = "D28"):
    """
    Generates a genuine Microsoft Excel (.xlsx) file in memory using pure Python (zero external dependencies).
    Returns (filename, contentType, base64_content).
    """
    import io
    import zipfile
    import base64
    from xml.sax.saxutils import escape

    headers = [
        "Rank", "Display Name", "Email (UPN)", "Status", "Total Prompts",
        "Active Days", "Last Activity", "Teams", "Chat", "Outlook",
        "Word", "Excel", "PowerPoint", "Loop", "OneNote"
    ]
    cols_letters = ["A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L", "M", "N", "O"]
    col_widths = [8, 26, 32, 12, 16, 14, 16, 14, 14, 14, 14, 14, 14, 14, 14]

    styles_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="4">
    <font><name val="Segoe UI"/><sz val="10"/><color rgb="FF0F172A"/></font>
    <font><b/><color rgb="FFFFFFFF"/><name val="Segoe UI"/><sz val="10"/></font>
    <font><b/><color rgb="FF166534"/><name val="Segoe UI"/><sz val="9"/></font>
    <font><b/><color rgb="FF991B1B"/><name val="Segoe UI"/><sz val="9"/></font>
  </fonts>
  <fills count="6">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF0F172A"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFF8FAFC"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFDCFCE7"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFEE2E2"/></patternFill></fill>
  </fills>
  <borders count="2">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border>
      <left style="thin"><color rgb="FFE2E8F0"/></left>
      <right style="thin"><color rgb="FFE2E8F0"/></right>
      <top style="thin"><color rgb="FFE2E8F0"/></top>
      <bottom style="thin"><color rgb="FFE2E8F0"/></bottom>
    </border>
  </borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="7">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1"/>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"><alignment horizontal="center" vertical="center"/></xf>
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1"/>
    <xf numFmtId="0" fontId="0" fillId="3" borderId="1" xfId="0" applyFill="1" applyBorder="1"/>
    <xf numFmtId="0" fontId="2" fillId="4" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"><alignment horizontal="center" vertical="center"/></xf>
    <xf numFmtId="0" fontId="3" fillId="5" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"><alignment horizontal="center" vertical="center"/></xf>
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1"><alignment horizontal="right" vertical="center"/></xf>
  </cellXfs>
</styleSheet>"""

    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
</Types>"""

    root_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""

    wb_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""

    wb = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>
    <sheet name="Copilot User Roster" sheetId="1" r:id="rId1"/>
  </sheets>
</workbook>"""

    sheet_lines = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
        '<sheetViews><sheetView tabSelected="1" workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>',
        '<sheetFormatPr defaultRowHeight="18"/>',
        '<cols>'
    ]
    for idx, w in enumerate(col_widths, 1):
        sheet_lines.append(f'<col min="{idx}" max="{idx}" width="{w}" customWidth="1"/>')
    sheet_lines.append('</cols><sheetData>')

    # Header Row
    sheet_lines.append('<row r="1" ht="26" customHeight="1">')
    for c_idx, h in enumerate(headers):
        sheet_lines.append(f'<c r="{cols_letters[c_idx]}1" t="inlineStr" s="1"><is><t>{escape(str(h))}</t></is></c>')
    sheet_lines.append('</row>')

    sorted_users = sorted(users, key=lambda x: (x.get("is_active", False), x.get("prompts_submitted", 0), x.get("total_active_days", 0)), reverse=True)
    for r_idx, u in enumerate(sorted_users, start=2):
        act = u.get("app_last_activity", {})
        is_active = u.get("is_active", False)
        status_style = "4" if is_active else "5"
        row_base_style = "2" if r_idx % 2 == 0 else "3"

        row_data = [
            (r_idx - 1, True, row_base_style),
            (u.get("display_name", ""), False, row_base_style),
            (u.get("user_principal_name", ""), False, row_base_style),
            ("Active" if is_active else "Inactive", False, status_style),
            (u.get("prompts_submitted", 0), True, "6"),
            (u.get("total_active_days", 0), True, "6"),
            (u.get("last_activity_date") or "-", False, row_base_style),
            (act.get("Teams") or "-", False, row_base_style),
            (act.get("Chat") or "-", False, row_base_style),
            (act.get("Outlook") or "-", False, row_base_style),
            (act.get("Word") or "-", False, row_base_style),
            (act.get("Excel") or "-", False, row_base_style),
            (act.get("PowerPoint") or "-", False, row_base_style),
            (act.get("Loop") or "-", False, row_base_style),
            (act.get("OneNote") or "-", False, row_base_style),
        ]

        sheet_lines.append(f'<row r="{r_idx}" ht="20" customHeight="1">')
        for c_idx, (val, is_num, cell_style) in enumerate(row_data):
            col_letter = cols_letters[c_idx]
            if is_num and isinstance(val, (int, float)):
                sheet_lines.append(f'<c r="{col_letter}{r_idx}" s="{cell_style}"><v>{val}</v></c>')
            else:
                sheet_lines.append(f'<c r="{col_letter}{r_idx}" t="inlineStr" s="{cell_style}"><is><t>{escape(str(val))}</t></is></c>')
        sheet_lines.append('</row>')

    sheet_lines.append('</sheetData></worksheet>')
    sheet_xml = ''.join(sheet_lines)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", root_rels)
        z.writestr("xl/workbook.xml", wb)
        z.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        z.writestr("xl/styles.xml", styles_xml)
        z.writestr("xl/worksheets/sheet1.xml", sheet_xml)

    xlsx_bytes = buf.getvalue()
    b64 = base64.b64encode(xlsx_bytes).decode("ascii")
    fname = f"copilot_usage_roster_{period}.xlsx"
    ctype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return fname, ctype, b64


def send_email(token: str, html_body: str, sender: str = None, recipients: List[str] = None, subject: str = None, attachment: Optional[tuple] = None):
    sender = sender or MAIL_SENDER
    recipients = recipients or MAIL_RECIPIENTS
    subject = subject or get_default_subject()

    if not sender or not recipients:
        logger.warning("Sender or recipients not configured; skipping email dispatch.")
        return

    url = f"https://graph.microsoft.com/v1.0/users/{sender}/sendMail"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    msg = {
        "subject": subject,
        "body": {"contentType": "HTML", "content": html_body},
        "toRecipients": [{"emailAddress": {"address": r}} for r in recipients],
    }
    if attachment:
        fname, ctype, b64content = attachment
        msg["attachments"] = [{
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": fname,
            "contentType": ctype,
            "contentBytes": b64content,
        }]

    payload = {"message": msg, "saveToSentItems": "true"}
    logger.info(f"Dispatching email: {sender} -> {recipients}")
    res = requests.post(url, headers=headers, json=payload, timeout=40)
    if res.status_code in (200, 202):
        logger.info("Report email with audit attachment dispatched successfully.")
    else:
        res.raise_for_status()


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Azure Automation Copilot Usage Runbook")
    parser.add_argument("--period", default=None, help="Report period (D7, D28, D90, D180)")
    parser.add_argument("--sender", default=None, help="Sender mailbox UPN")
    parser.add_argument("--recipients", default=None, help="Comma-separated recipient emails")
    args, _ = parser.parse_known_args()

    period_var = REPORT_PERIOD
    sender_var = get_automation_var("CopilotReport-MailSender", MAIL_SENDER)
    recipients_var = ",".join(MAIL_RECIPIENTS)

    period = args.period or period_var or "D28"
    if period.upper() in ["D30", ""]:
        period = "D28"
    sender = (args.sender or sender_var or "").strip()
    recipients_str = args.recipients or recipients_var or ""
    recipients = [r.strip() for r in recipients_str.split(",") if r.strip()]
    subject = get_default_subject(period)

    logger.info("=== Azure Automation Copilot Usage Runbook Initialized ===")
    logger.info(f"Report Key: {REPORT_KEY or '(legacy single report)'}")
    logger.info("Authentication Mode: Azure System-Assigned Managed Identity (Credential-free)")
    logger.info(f"Report Period: {period}")
    logger.info(f"Mail Sender: {sender or '(None - Dry Run)'}")
    logger.info(f"Mail Recipients: {recipients or '(None - Dry Run)'}")

    token = get_token()
    usage_records = fetch_report(token, period=period)
    licensed_users = fetch_licensed_copilot_users(token)
    users = merge_licensed_with_usage(licensed_users, usage_records)
    trend = fetch_trend(token, period=period)
    logger.info(f"Reporting on {len(users)} users and {len(trend)} trend points.")

    metrics = aggregate_metrics(users, period=period, trend=trend)
    html_content = generate_html(metrics)
    attachment = build_audit_attachment(users, period=period)

    if sender and recipients:
        logger.info(f"Dispatching report email from '{sender}' to {recipients}...")
        send_email(token, html_content, sender=sender, recipients=recipients, subject=subject, attachment=attachment)
    else:
        logger.warning(
            "Dry-run / Preview Mode: Sender or recipients not configured. Email dispatch skipped. "
            "Please ensure Automation Variables 'CopilotReport-MailSender' and 'CopilotReport-MailRecipients' are set."
        )
    logger.info("=== Runbook Execution Completed ===")


if __name__ == "__main__":
    main()
