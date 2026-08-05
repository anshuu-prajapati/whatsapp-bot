"""
vehicle_api.py
--------------
Handles all external API calls, driver escalation routing,
and CSV service-log persistence for the GPS Support WhatsApp Bot.
"""

import csv
import os
from datetime import datetime
from pathlib import Path
from typing import Optional

import requests

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
VALIDATE_URL = "http://203.115.101.58:8000/api/users/validate-mobile/{mobile}/"

VEHICLE_LIST_URL = (
    "https://gtrac.in:8089/trackingdashboard/getListVehiclesmob"
    "?token={token}&userid={userid}&puserid=1&index=0&mode=NOT%20WORKING"
)

# Single-vehicle lookup by vehReg (used in Feature 6)
VEHICLE_SINGLE_URL = (
    "https://gtrac.in:8089/trackingdashboard/getListVehiclesmob"
    "?token={token}&userid={userid}&puserid=1&index=0&mode=NOT%20WORKING&search={veh_reg}"
)

CSV_PATH = Path("service_raised.csv")
CSV_HEADERS = [
    "timestamp",
    "customer_mobile",
    "vehicle_number",
    "driver_name",
    "driver_number",
    "gps_last_time",
    "status",
]

# ---------------------------------------------------------------------------
# Ticket status buckets
# ---------------------------------------------------------------------------

# Statuses that mean "needs fresh service / ticket" — continue the booking flow
ACTIONABLE_TICKET_STATUSES = {
    None, "", "null",
    "service back", "service completed", "service complete",
    "device removed", "device changed",
}

# Statuses that mean "already being handled" — inform customer, do NOT book again
ACTIVE_TICKET_STATUSES = {
    "ticket raised",
    "ticket raised cce",
    "engineer assigned",
    "engineer on the way",
    "in progress",
    "open",
    "pending",
}

# Human-readable labels for active statuses shown in WhatsApp messages
ACTIVE_TICKET_LABELS = {
    "ticket raised":      "Ticket Raised ✅",
    "ticket raised cce":  "Ticket Raised (CCE) ✅",
    "engineer assigned":  "Engineer Assigned 👨‍🔧",
    "engineer on the way":"Engineer On The Way 🚗",
    "in progress":        "Work In Progress 🔧",
    "open":               "Ticket Open 📋",
    "pending":            "Pending Review ⏳",
}


def ticket_needs_service(ticket_status: Optional[str]) -> bool:
    """
    Returns True when the ticket_status means the vehicle needs a new service ticket.
    Covers: null / empty, Service Back, Service Completed, Device Removed, Device Changed.
    """
    if ticket_status is None:
        return True
    return ticket_status.strip().lower() in ACTIONABLE_TICKET_STATUSES


def ticket_is_active(ticket_status: Optional[str]) -> bool:
    """
    Returns True when an active ticket already exists and no new booking should be made.
    Covers: Ticket Raised, Engineer Assigned, In Progress, etc.

    Handles compound API values like 'Engineer Assigned-101#Kaishav-1' by checking
    whether the status string STARTS WITH any known active-status prefix.
    """
    if not ticket_status:
        return False
    lower = ticket_status.strip().lower()
    # Exact match
    if lower in ACTIVE_TICKET_STATUSES:
        return True
    # Prefix match — handles "Engineer Assigned-101#Kaishav-1" etc.
    for active in ACTIVE_TICKET_STATUSES:
        if lower.startswith(active):
            return True
    return False


def ticket_active_label(ticket_status: str) -> str:
    """Returns a friendly display label for an active ticket status."""
    lower = ticket_status.strip().lower()
    # Exact match first
    if lower in ACTIVE_TICKET_LABELS:
        return ACTIVE_TICKET_LABELS[lower]
    # Prefix match for compound values
    for key, label in ACTIVE_TICKET_LABELS.items():
        if lower.startswith(key):
            return label
    return ticket_status.strip()

# ---------------------------------------------------------------------------
# GPS hours threshold (Feature 3)
# ---------------------------------------------------------------------------
GPS_ALERT_MAX_HRS = 100   # vehicles inactive >= this many hours are silently skipped

# ---------------------------------------------------------------------------
# User Validation
# ---------------------------------------------------------------------------

def validate_user(customer_mobile: str) -> Optional[dict]:
    """
    GET /api/users/validate-mobile/{customer_mobile}/
    Returns {"token": ..., "userid": ..., "valid": True/False} or None on error.
    """
    try:
        url = VALIDATE_URL.format(mobile=customer_mobile)
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        if data.get("valid"):
            return {"token": data["token"], "userid": data["userid"]}
        return None
    except Exception as e:
        print(f"[validate_user] Error: {e}")
        return None


# ---------------------------------------------------------------------------
# Internal parser — convert one raw API item into a normalised vehicle dict
# ---------------------------------------------------------------------------

def _parse_vehicle_item(item: dict) -> Optional[dict]:
    """
    Converts one raw list item from gtrac API into a flat normalised dict.
    Returns None if the item should be skipped (invalid reg, etc.).
    """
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

    gps_dtl     = item.get("gpsDtl") or {}
    lat_lng_dtl = gps_dtl.get("latLngDtl") or {}
    gpstime     = lat_lng_dtl.get("gpstime") or "N/A"
    mode        = gps_dtl.get("mode") or "NOT WORKING"

    not_working_hrs = int(gps_dtl.get("notworkingHrs") or 0)
    ticket_status   = gps_dtl.get("ticket_status")   # keep None as-is
    inactive_reason = gps_dtl.get("inactiveReason") or ""
    location        = lat_lng_dtl.get("addr") or ""

    return {
        "vehicle_number":  veh_reg,
        "driver_name":     driver_name,
        "driver_number":   driver_phone,
        "gpstime":         gpstime,
        "mode":            mode,
        "not_working_hrs": not_working_hrs,
        "ticket_status":   ticket_status,   # raw value from API (may be None)
        "inactive_reason": inactive_reason,
        "location":        location,
    }


# ---------------------------------------------------------------------------
# Fetch Non-Working Vehicles  (Feature 1, 3)
# ---------------------------------------------------------------------------

def fetch_non_working_vehicles(token: str, userid: str) -> list[dict]:
    """
    Fetches all non-working vehicles for the account.

    Applies two filters before returning:
      • Feature 1 : only include vehicles whose ticket_status signals a new
                    service is needed (null / Service Back / Completed /
                    Device Removed / Device Changed).
      • Feature 3 : skip vehicles with not_working_hrs >= GPS_ALERT_MAX_HRS.
    """
    try:
        url = VEHICLE_LIST_URL.format(token=token, userid=userid)
        resp = requests.get(url, timeout=15, verify=False)
        resp.raise_for_status()
        raw = resp.json()

        print(f"[fetch] success={raw.get('success')} totalcount={raw.get('totalcount')}")

        if isinstance(raw, list):
            items = raw
        else:
            items = raw.get("list") or raw.get("data") or raw.get("vehicles") or []

        vehicles = []
        skipped_ticket = 0
        skipped_hrs    = 0

        for item in items:
            v = _parse_vehicle_item(item)
            if v is None:
                continue

            # Feature 1 — only actionable ticket statuses
            if not ticket_needs_service(v["ticket_status"]):
                skipped_ticket += 1
                print(f"  [skip-ticket] {v['vehicle_number']} ticket='{v['ticket_status']}'")
                continue

            # Feature 3 — skip vehicles inactive >= 100 hrs
            if v["not_working_hrs"] >= GPS_ALERT_MAX_HRS:
                skipped_hrs += 1
                print(f"  [skip-hrs] {v['vehicle_number']} hrs={v['not_working_hrs']}")
                continue

            vehicles.append(v)

        print(
            f"[fetch] Returning {len(vehicles)} vehicles "
            f"(skipped {skipped_ticket} by ticket, {skipped_hrs} by hrs)"
        )
        return vehicles

    except Exception as e:
        print(f"[fetch_non_working_vehicles] Error: {e}")
        return []


# ---------------------------------------------------------------------------
# Fetch single vehicle by reg number (Feature 6)
# ---------------------------------------------------------------------------

def fetch_vehicle_by_reg(token: str, userid: str, veh_reg: str) -> Optional[dict]:
    """
    Looks up a specific vehicle in the NOT WORKING list by registration number.
    Returns the normalised vehicle dict or None if not found / not in that list.
    """
    try:
        # First try with search param (if API supports it)
        url = VEHICLE_SINGLE_URL.format(token=token, userid=userid, veh_reg=veh_reg)
        resp = requests.get(url, timeout=15, verify=False)
        resp.raise_for_status()
        raw = resp.json()

        if isinstance(raw, list):
            items = raw
        else:
            items = raw.get("list") or raw.get("data") or raw.get("vehicles") or []

        for item in items:
            v = _parse_vehicle_item(item)
            if v and v["vehicle_number"].upper().replace(" ", "") == veh_reg.upper().replace(" ", ""):
                return v

        return None
    except Exception as e:
        print(f"[fetch_vehicle_by_reg] Error: {e}")
        return None


# ---------------------------------------------------------------------------
# Chunk helper  (Feature 5)
# ---------------------------------------------------------------------------

def chunk_vehicles(vehicles: list, size: int = 10) -> list[list]:
    """Splits a list into sub-lists of at most `size` items."""
    return [vehicles[i : i + size] for i in range(0, len(vehicles), size)]


def build_bulk_chunk_text(chunk: list[dict], chunk_num: int = 1, total_chunks: int = 1) -> str:
    """
    Feature 5: One combined message listing all affected vehicles.
    Includes hours inactive and ticket status per vehicle.
    """
    header = "⚠️ *GPS Signal Warning*"
    if total_chunks > 1:
        header += f" ({chunk_num}/{total_chunks})"

    lines = [header, ""]
    lines.append("Niche di gayi gaadiyo se GPS data nahi mil raha hai:\n")

    for v in chunk:
        hrs    = v.get("not_working_hrs", 0)
        ticket = (v.get("ticket_status") or "").strip()
        hrs_tag    = f" | ⏱ {hrs}h" if hrs else ""
        ticket_tag = f" [{ticket}]"   if ticket else ""
        lines.append(f"• *{v['vehicle_number']}*{hrs_tag}{ticket_tag}")

    lines.append(
        "\nKripya sabhi gaadiyo ka current status ek sath reply karke batayein "
        "(jaise workshop, service location, ya date)."
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Driver Escalation
# ---------------------------------------------------------------------------

def build_driver_escalation_text(vehicle: dict) -> str:
    """Composes the message sent to a driver's WhatsApp number."""
    return (
        f"🚛 *GPS Alert — Aapki Gaadi Ka Status Needed*\n\n"
        f"• *Vehicle:* {vehicle['vehicle_number']}\n"
        f"• *Last GPS Time:* {vehicle['gpstime']}\n"
        f"• *Mode:* {vehicle['mode']}\n\n"
        "Kripya apni gaadi ka current status reply karein "
        "(Workshop / Running / Accident / Battery Removed)."
    )


# ---------------------------------------------------------------------------
# CSV Logging
# ---------------------------------------------------------------------------

def _ensure_csv_headers():
    if not CSV_PATH.exists():
        with CSV_PATH.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
            writer.writeheader()


def log_to_csv(
    customer_mobile: str,
    vehicle_number: str,
    driver_name: str = "N/A",
    driver_number: str = "N/A",
    gps_last_time: str = "N/A",
    status: str = "N/A",
):
    """Appends one interaction record to service_raised.csv."""
    _ensure_csv_headers()
    row = {
        "timestamp":       datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "customer_mobile": customer_mobile,
        "vehicle_number":  vehicle_number,
        "driver_name":     driver_name,
        "driver_number":   driver_number,
        "gps_last_time":   gps_last_time,
        "status":          status,
    }
    with CSV_PATH.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        writer.writerow(row)
    print(f"[CSV] Logged: {row}")