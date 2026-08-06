"""
vehicle_api.py
--------------
External API calls, ticket classification, driver escalation,
CSV logging for the GPS Support WhatsApp Bot.
"""

import csv
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

import requests

# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
VALIDATE_URL      = "http://203.115.101.58:8000/api/users/validate-mobile/{mobile}/"
VEHICLE_LIST_URL  = (
    "https://gtrac.in:8089/trackingdashboard/getListVehiclesmob"
    "?token={token}&userid={userid}&puserid=1&index=0&mode=NOT%20WORKING"
)

CSV_PATH    = Path("service_raised.csv")
CSV_HEADERS = [
    "timestamp", "customer_mobile", "vehicle_number",
    "driver_name", "driver_number", "gps_last_time", "status", "city", "date", "slot",
]

# ---------------------------------------------------------------------------
# Ticket status classification
# ---------------------------------------------------------------------------

# → means a fresh service ticket should be created
ACTIONABLE_TICKET_STATUSES = {
    None, "", "null",
    "service back", "service back - vehicle not available",
    "service completed", "service complete",
    "device removed", "device changed",
}

# → ticket already open, just inform customer
ACTIVE_TICKET_STATUSES = {
    "ticket raised", "ticket raised cce",
    "engineer assigned", "engineer on the way",
    "in progress", "open", "pending",
}

ACTIVE_TICKET_LABELS = {
    "ticket raised":       "Ticket Raised ✅",
    "ticket raised cce":   "Ticket Raised (CCE) ✅",
    "engineer assigned":   "Engineer Assigned 👨‍🔧",
    "engineer on the way": "Engineer On The Way 🚗",
    "in progress":         "Work In Progress 🔧",
    "open":                "Ticket Open 📋",
    "pending":             "Pending Review ⏳",
}

GPS_ALERT_MAX_HRS = 100


def ticket_needs_service(ticket_status: Optional[str]) -> bool:
    if ticket_status is None:
        return True
    return ticket_status.strip().lower() in ACTIONABLE_TICKET_STATUSES


def ticket_is_active(ticket_status: Optional[str]) -> bool:
    if not ticket_status:
        return False
    lower = ticket_status.strip().lower()
    if lower in ACTIVE_TICKET_STATUSES:
        return True
    for s in ACTIVE_TICKET_STATUSES:
        if lower.startswith(s):
            return True
    return False


def ticket_active_label(ticket_status: str) -> str:
    lower = ticket_status.strip().lower()
    if lower in ACTIVE_TICKET_LABELS:
        return ACTIVE_TICKET_LABELS[lower]
    for key, label in ACTIVE_TICKET_LABELS.items():
        if lower.startswith(key):
            return label
    return ticket_status.strip()


# ---------------------------------------------------------------------------
# User validation  (called automatically on every first contact)
# ---------------------------------------------------------------------------

def validate_user(customer_mobile: str) -> Optional[dict]:
    """
    Returns full validate response dict (token, userid, gtrac_caller_number …)
    or None if invalid / API error.
    """
    try:
        url  = VALIDATE_URL.format(mobile=customer_mobile)
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        if data.get("valid"):
            return data          # full dict — caller picks what it needs
        return None
    except Exception as e:
        print(f"[validate_user] Error for {customer_mobile}: {e}")
        return None


# ---------------------------------------------------------------------------
# Raw item parser
# ---------------------------------------------------------------------------

def _parse_vehicle_item(item: dict) -> Optional[dict]:
    veh_reg = (item.get("vehReg") or "").strip()
    if not veh_reg or veh_reg.upper() in ("NA", "UNDEFINED"):
        return None

    drivers_block = item.get("drivers") or {}
    driver_name   = (drivers_block.get("driverName") or "N/A").strip()
    driver_phone  = (drivers_block.get("phoneNumber") or "").strip()
    if "amzn1.relay" in driver_name.lower():
        driver_name = "N/A"
    if driver_phone.upper() in ("NA", ""):
        driver_phone = ""

    gps_dtl      = item.get("gpsDtl") or {}
    lat_lng_dtl  = gps_dtl.get("latLngDtl") or {}
    gpstime      = lat_lng_dtl.get("gpstime") or "N/A"
    mode         = gps_dtl.get("mode") or "NOT WORKING"
    not_working_hrs = int(gps_dtl.get("notworkingHrs") or 0)
    ticket_status   = gps_dtl.get("ticket_status")
    inactive_reason = gps_dtl.get("inactiveReason") or ""
    location        = lat_lng_dtl.get("addr") or ""

    return {
        "vehicle_number":  veh_reg,
        "driver_name":     driver_name,
        "driver_number":   driver_phone,
        "gpstime":         gpstime,
        "mode":            mode,
        "not_working_hrs": not_working_hrs,
        "ticket_status":   ticket_status,
        "inactive_reason": inactive_reason,
        "location":        location,
    }


# ---------------------------------------------------------------------------
# Fetch ALL not-working vehicles (no filtering — caller decides what to do)
# ---------------------------------------------------------------------------

def fetch_all_non_working(token: str, userid: str) -> list[dict]:
    """
    Returns ALL vehicles in NOT WORKING mode, unfiltered.
    Callers apply their own ticket/hour filters as needed.
    """
    try:
        url  = VEHICLE_LIST_URL.format(token=token, userid=userid)
        resp = requests.get(url, timeout=15, verify=False)
        resp.raise_for_status()
        raw  = resp.json()
        print(f"[fetch] totalcount={raw.get('totalcount')}")
        items = raw if isinstance(raw, list) else (
            raw.get("list") or raw.get("data") or raw.get("vehicles") or []
        )
        result = []
        for item in items:
            v = _parse_vehicle_item(item)
            if v:
                result.append(v)
        print(f"[fetch] parsed {len(result)} vehicles")
        return result
    except Exception as e:
        print(f"[fetch_all_non_working] Error: {e}")
        return []


# ---------------------------------------------------------------------------
# Filter helpers used by inbound handler
# ---------------------------------------------------------------------------

def filter_actionable(vehicles: list[dict]) -> list[dict]:
    """Vehicles that need a new service ticket AND < 100 hrs inactive."""
    return [
        v for v in vehicles
        if ticket_needs_service(v["ticket_status"])
        and v["not_working_hrs"] < GPS_ALERT_MAX_HRS
    ]


def find_vehicle_in_list(vehicles: list[dict], veh_reg: str) -> Optional[dict]:
    """
    Case-insensitive search. Also matches last-4-digit suffix.
    e.g. '9838' matches 'HR55AC9838'.
    """
    clean_reg = veh_reg.upper().replace(" ", "")
    # Full plate match
    for v in vehicles:
        if v["vehicle_number"].upper().replace(" ", "") == clean_reg:
            return v
    # Last-4-digit match
    if re.fullmatch(r"\d{4}", clean_reg):
        for v in vehicles:
            if v["vehicle_number"].replace(" ", "").endswith(clean_reg):
                return v
    return None


# ---------------------------------------------------------------------------
# Outbound alert message builder
# ---------------------------------------------------------------------------

def build_outbound_alert(vehicles: list[dict]) -> list[str]:
    """
    Splits vehicles into chunks of 10 and returns a list of WhatsApp messages.
    Format matches the spec exactly.
    """
    def chunk(lst, n):
        for i in range(0, len(lst), n):
            yield lst[i:i + n]

    messages = []
    chunks   = list(chunk(vehicles, 10))
    total    = len(chunks)

    for idx, group in enumerate(chunks, 1):
        suffix = f" ({idx}/{total})" if total > 1 else ""
        lines  = [
            f"⚠️ *GPS Signal Warning*{suffix}\n",
            "Namaste,\n",
            "Niche di gayi gaadiyon se GPS data receive nahi ho raha hai:\n",
        ]
        for v in group:
            lines.append(f"• *{v['vehicle_number']}*")
        lines.append(
            "\nKripya in gaadiyon ka current status batayein "
            "(jaise: workshop, service location, ya expected service date).\n"
            "\nDhanyavaad! 🙏"
        )
        messages.append("\n".join(lines))

    return messages


# ---------------------------------------------------------------------------
# Driver escalation message
# ---------------------------------------------------------------------------

def build_driver_escalation_text(vehicle: dict) -> str:
    return (
        f"🚛 *GPS Alert — Aapki Gaadi Ka Status Needed*\n\n"
        f"• *Vehicle:* {vehicle['vehicle_number']}\n"
        f"• *Last GPS Time:* {vehicle['gpstime']}\n"
        f"• *Mode:* {vehicle['mode']}\n\n"
        "Kripya apni gaadi ka current status reply karein "
        "(Workshop / Running / Accident / Battery Removed)."
    )


# ---------------------------------------------------------------------------
# CSV logging
# ---------------------------------------------------------------------------

def _ensure_csv():
    if not CSV_PATH.exists():
        with CSV_PATH.open("w", newline="", encoding="utf-8") as f:
            csv.DictWriter(f, fieldnames=CSV_HEADERS).writeheader()


def log_to_csv(
    customer_mobile: str,
    vehicle_number:  str,
    driver_name:     str = "N/A",
    driver_number:   str = "N/A",
    gps_last_time:   str = "N/A",
    status:          str = "N/A",
    city:            str = "N/A",
    date:            str = "N/A",
    slot:            str = "N/A",
):
    _ensure_csv()
    row = {
        "timestamp":       datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "customer_mobile": customer_mobile,
        "vehicle_number":  vehicle_number,
        "driver_name":     driver_name,
        "driver_number":   driver_number,
        "gps_last_time":   gps_last_time,
        "status":          status,
        "city":            city,
        "date":            date,
        "slot":            slot,
    }
    with CSV_PATH.open("a", newline="", encoding="utf-8") as f:
        csv.DictWriter(f, fieldnames=CSV_HEADERS).writerow(row)
    print(f"[CSV] {row}")


# ---------------------------------------------------------------------------
# Chunk helper (kept for bulk chunks)
# ---------------------------------------------------------------------------

def chunk_vehicles(vehicles: list, size: int = 10) -> list[list]:
    return [vehicles[i:i + size] for i in range(0, len(vehicles), size)]