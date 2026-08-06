"""
main.py — GPS Support WhatsApp Agent Bot
=========================================
Key upgrades:
  • Auto-validates every inbound phone number on first contact (no START needed)
  • Persistent SQLite sessions — bot never forgets previous chats
  • /send-outbound endpoint for manual bulk alerts
  • START curl still works for manual trigger per number
  • 4-digit plate matching against cached vehicle list
  • Smarter bulk reply: LLM parses, bot asks follow-up for missing fields
  • gtrac_caller_number used for outbound WA message routing
  • Single responsibility router — one handler per message, guaranteed
"""

import os
import re
import requests
from typing import Optional
from datetime import datetime, timedelta
from dotenv import load_dotenv
from fastapi import FastAPI, Request, Response, Query, BackgroundTasks

from session_store import SessionStore, init_db
from bulk_processor import parse_bulk_reply, summarise_bulk_reply
from vehicle_api import (
    validate_user,
    fetch_all_non_working,
    filter_actionable,
    find_vehicle_in_list,
    ticket_needs_service,
    ticket_is_active,
    ticket_active_label,
    GPS_ALERT_MAX_HRS,
    build_outbound_alert,
    build_driver_escalation_text,
    chunk_vehicles,
    log_to_csv,
    read_service_log,
)

load_dotenv()

META_WA_TOKEN        = os.getenv("META_WA_TOKEN")
META_PHONE_NUMBER_ID = os.getenv("META_PHONE_NUMBER_ID")
WEBHOOK_VERIFY_TOKEN = os.getenv("WEBHOOK_VERIFY_TOKEN")

app = FastAPI(title="GPS Support WhatsApp Agent")

# Persistent session store
init_db()
sessions = SessionStore()

APPROVED_CITIES = [
    "Delhi", "Delhi NCR", "Chennai", "Jaipur", "Mumbai", "Ahmedabad", "Kolkata",
    "Sonipat", "Pune", "Bhopal", "Indore", "Hyderabad", "Bangalore", "Ambala",
    "Nagpur", "Udaipur", "Guwahati",
]

ALL_TIME_SLOTS = [
    {"id": "SLOT_9_12",  "title": "09:00 AM - 12:00 PM", "end_hour": 12},
    {"id": "SLOT_12_3",  "title": "12:00 PM - 03:00 PM", "end_hour": 15},
    {"id": "SLOT_3_6",   "title": "03:00 PM - 06:00 PM", "end_hour": 18},
    {"id": "SLOT_5_8",   "title": "05:00 PM - 08:00 PM", "end_hour": 20},
]

# Redirect keywords — only unambiguous multi-word phrases
REDIRECT_KEYWORDS = [
    "don't know", "dont know",
    "pata nahi driver ka", "pata nhi driver ka",
    "kisi aur se baat", "talk to someone else",
    "share another number", "contact another person",
    "aur kisi ko batao", "kisi aur ko call karo",
    "dusra number do", "doosra number do",
    "owner se baat", "malik se baat",
    "kisi aur ko bhejo", "forward kar do",
]

ESCALATION_KEYWORDS = [
    "driver se baat", "driver contact", "driver ko message",
    "forward to driver", "escalate", "driver se sampark",
]

# =============================================================================
# WHATSAPP HELPERS
# =============================================================================

def send_whatsapp_message(payload: dict):
    url     = f"https://graph.facebook.com/v19.0/{META_PHONE_NUMBER_ID}/messages"
    headers = {"Authorization": f"Bearer {META_WA_TOKEN}", "Content-Type": "application/json"}
    r = requests.post(url, json=payload, headers=headers)
    return r.json()


def send_text(to_phone: str, body: str):
    send_whatsapp_message({
        "messaging_product": "whatsapp",
        "to": to_phone,
        "text": {"body": body},
    })


def build_quick_reply(to_phone: str, body_text: str, buttons: list) -> dict:
    return {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_phone,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": body_text},
            "action": {"buttons": [
                {"type": "reply", "reply": {"id": bid, "title": title[:20]}}
                for bid, title in buttons
            ]},
        },
    }


def build_list_menu(to_phone: str, body_text: str, button_text: str, sections: list) -> dict:
    return {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_phone,
        "type": "interactive",
        "interactive": {
            "type": "list",
            "body": {"text": body_text},
            "action": {"button": button_text[:20], "sections": sections},
        },
    }


def show_main_status_menu(to_phone: str, vehicle_no: str):
    send_whatsapp_message(build_list_menu(
        to_phone=to_phone,
        body_text=f"*{vehicle_no}*: Is gaadi ka abhi status kya hai?",
        button_text="Select Status",
        sections=[{"title": "Vehicle Operating Status", "rows": [
            {"id": "STATUS_RUNNING",  "title": "🚛 Vehicle Running"},
            {"id": "STATUS_WORKSHOP", "title": "🏢 Workshop"},
            {"id": "STATUS_BATTERY",  "title": "🔋 Battery Removed"},
            {"id": "STATUS_ACCIDENT", "title": "🚗 Accident"},
        ]}],
    ))


def trigger_direct_service_flow(to_phone: str, vehicle_no: str):
    send_whatsapp_message(build_quick_reply(
        to_phone=to_phone,
        body_text=f"Kya *{vehicle_no}* abhi technician visit ke liye available hai?",
        buttons=[("AVAIL_YES", "Haan, Available"), ("AVAIL_NO", "Abhi Nahi")],
    ))


def send_dynamic_time_slots(to_phone: str, selected_date_str: str):
    current_hour = datetime.now().hour
    is_today     = "Aaj" in selected_date_str or "Today" in selected_date_str
    slots = [
        {"id": s["id"], "title": s["title"]}
        for s in ALL_TIME_SLOTS
        if not (is_today and s["end_hour"] <= current_hour)
    ]
    if not slots:
        send_whatsapp_message(build_quick_reply(
            to_phone=to_phone,
            body_text="⚠️ Aaj ke liye sabhi slots full hain. Kripya Kal ka slot chunein:",
            buttons=[("DATE_TOMORROW", "Kal / Tomorrow")],
        ))
        return
    send_whatsapp_message(build_list_menu(
        to_phone=to_phone,
        body_text="Apka preferred time slot (3 Hours) kaun sa rahega?",
        button_text="Select Time Slot",
        sections=[{"title": "Available 3-Hour Slots", "rows": slots}],
    ))

# =============================================================================
# AUTO VALIDATE + SESSION BOOTSTRAP
# =============================================================================

def _ensure_user_validated(phone: str) -> bool:
    """
    Called automatically on every inbound message.
    If credentials already cached in session → skip API call.
    On first contact → validate, cache token/userid/wa_number, cache full vehicle list.
    Returns True if user is valid, False if not registered.
    """
    sess = sessions[phone]

    # Already validated this session
    if sess.get("api_token") and sess.get("api_userid"):
        if not sess.get("vehicle_index"):
            # Ensure cached vehicle list exists for 4-digit plate matching
            token  = sess["api_token"]
            userid = sess["api_userid"]
            all_vehicles  = fetch_all_non_working(token, userid)
            sess["vehicle_index"] = {v["vehicle_number"]: v for v in all_vehicles}
            sessions.save(phone, sess)
        return True

    customer_mobile = phone[-10:]
    user_info = validate_user(customer_mobile)

    if not user_info:
        return False

    token  = user_info["token"]
    userid = user_info["userid"]
    # Always keep the original sender as the outbound recipient for user-facing responses
    wa_out = phone

    # Fetch and cache full vehicle list
    all_vehicles  = fetch_all_non_working(token, userid)
    vehicle_index = {v["vehicle_number"]: v for v in all_vehicles}

    sess["api_token"]     = token
    sess["api_userid"]    = userid
    sess["wa_out"]        = wa_out
    sess["vehicle_index"] = vehicle_index   # full dict of all NOT WORKING vehicles
    sessions.save(phone, sess)
    return True


def _refresh_vehicle_cache(phone: str):
    """Re-fetches vehicle list and updates session cache."""
    sess = sessions[phone]
    token  = sess.get("api_token")
    userid = sess.get("api_userid")
    if not token or not userid:
        return
    all_vehicles  = fetch_all_non_working(token, userid)
    vehicle_index = {v["vehicle_number"]: v for v in all_vehicles}
    sess["vehicle_index"] = vehicle_index
    sessions.save(phone, sess)


# =============================================================================
# SINGLE VEHICLE LOOKUP
# =============================================================================

def _lookup_vehicle(phone: str, veh_reg: str) -> Optional[dict]:
    """
    Finds a vehicle in the cached index by full plate or last-4-digits.
    Returns None if not found.
    """
    sess         = sessions[phone]
    vehicle_index = sess.get("vehicle_index", {})
    vehicles_list = list(vehicle_index.values())
    return find_vehicle_in_list(vehicles_list, veh_reg)


def _handle_single_vehicle_lookup(phone: str, veh_reg: str):
    """
    Full decision tree for a single vehicle:
    1. Not in NOT WORKING list       → show standard status menu
    2. GPS inactive >= 100 hrs       → inform, stop
    3. ticket_is_active              → show ticket status, stop
    4. ticket_needs_service          → start service booking flow
    5. Unknown status                → show status menu
    """
    sess = sessions[phone]
    sess["vehicle"] = veh_reg
    sessions.save(phone, sess)

    vehicle = _lookup_vehicle(phone, veh_reg)

    if vehicle is None:
        show_main_status_menu(phone, veh_reg)
        return

    ticket  = (vehicle.get("ticket_status") or "").strip()
    hrs     = vehicle.get("not_working_hrs", 0)
    gpstime = vehicle.get("gpstime", "N/A")

    if ticket_is_active(ticket):
        send_text(phone,
            f"📋 *{veh_reg}* — Ticket Status\n\n"
            f"• *Current Status:* {ticket_active_label(ticket)}\n"
            f"• *GPS Not Working Since:* {hrs} hrs\n"
            f"• *Last GPS Time:* {gpstime}\n\n"
            "✅ Aapki gaadi par already ek ticket hai aur hamara engineer "
            "jald hi aapse sampark karega. Kripya thoda wait karein. 🙏"
        )
        return

    if ticket_needs_service(ticket):
        prev = ticket or "No previous ticket"
        send_text(phone,
            f"📋 *{veh_reg}* — GPS Status\n\n"
            f"• *Previous Ticket:* {prev}\n"
            f"• *GPS Not Working Since:* {hrs} hrs\n\n"
            "Is gaadi ke liye naya service ticket raise karte hain."
        )
        trigger_direct_service_flow(phone, veh_reg)
        return

    if hrs >= GPS_ALERT_MAX_HRS:
        send_text(phone,
            f"📋 *{veh_reg}* — GPS Status\n\n"
            f"• *GPS Not Working Since:* {hrs} hrs\n"
            f"• *Last GPS Time:* {gpstime}\n"
            f"• *Ticket Status:* {ticket or 'N/A'}\n\n"
            "⚠️ Is gaadi ka GPS kaafi time se band hai. "
            "Humari team already review kar rahi hai. "
            "Kisi update ke liye hum aapse sampark karenge. 🙏"
        )
        return

    send_text(phone,
        f"📋 *{veh_reg}* — GPS Status\n\n"
        f"• *Ticket Status:* {ticket}\n"
        f"• *GPS Not Working Since:* {hrs} hrs\n"
        f"• *Last GPS Time:* {gpstime}\n\n"
        "Kripya neeche se gaadi ka current status select karein:"
    )
    show_main_status_menu(phone, veh_reg)


# =============================================================================
# BULK VEHICLE LOOKUP
# =============================================================================

def _handle_bulk_vehicle_lookup(phone: str, plates: list, user_text: str):
    """
    Multi-vehicle message handler.
    Uses LLM to parse statuses + intent.
    Checks each vehicle in cached API data.
    Sends ONE combined reply. Tracks vehicles needing follow-up.
    """
    sess          = sessions[phone]
    vehicle_index = sess.get("vehicle_index", {})

    send_text(phone, f"⏳ {len(plates)} gaadiyo ki details check ho rahi hain...")

    # Parse with LLM first to understand customer intent per vehicle
    extracted = parse_bulk_reply(user_text)

    active_tickets = []
    needs_service  = []
    high_hours     = []
    non_service    = []
    not_found      = []
    # Vehicles needing follow-up questions (TICKET but missing city/date)
    pending_followup = {}   # plate → missing_fields list

    llm_map = {}
    if extracted:
        for item in extracted.vehicles:
            llm_map[item.vehicle_no.upper().replace(" ", "")] = item

    for plate in plates:
        # Look up in cache (full plate or 4-digit)
        vehicle = find_vehicle_in_list(list(vehicle_index.values()), plate)
        llm_item = llm_map.get(plate.upper().replace(" ", ""))

        if vehicle is None:
            not_found.append(plate)
            continue

        ticket  = (vehicle.get("ticket_status") or "").strip()
        hrs     = vehicle.get("not_working_hrs", 0)
        gpstime = vehicle.get("gpstime", "N/A")

        # API-level checks first
        if hrs >= GPS_ALERT_MAX_HRS:
            high_hours.append({"plate": plate, "hrs": hrs, "gpstime": gpstime, "ticket": ticket})
            continue

        if ticket_is_active(ticket):
            active_tickets.append({"plate": plate, "hrs": hrs, "label": ticket_active_label(ticket)})
            # Save to CSV
            log_to_csv(phone[-10:], plate, vehicle.get("driver_name","N/A"),
                       vehicle.get("driver_number","N/A"), gpstime, ticket_active_label(ticket))
            continue

        # Use LLM understanding of customer intent
        if llm_item:
            if llm_item.action_type == "NON_SERVICE":
                non_service.append({
                    "plate": plate, "status": llm_item.status or "Recorded",
                    "notes": llm_item.notes or ""
                })
                log_to_csv(phone[-10:], plate, vehicle.get("driver_name","N/A"),
                           vehicle.get("driver_number","N/A"), gpstime, llm_item.status or "NON_SERVICE")
                continue

            if llm_item.action_type == "TICKET":
                missing = llm_item.missing_fields or []
                # Validate city
                if llm_item.city and not any(c.lower() in llm_item.city.lower() for c in [x.lower() for x in APPROVED_CITIES]):
                    missing = list(set(missing + ["city"]))
                if missing:
                    pending_followup[plate] = {"missing": missing, "llm": llm_item}
                else:
                    needs_service.append({
                        "plate": plate, "city": llm_item.city,
                        "date": llm_item.date or "Kal",
                        "slot": llm_item.time_slot or "Anytime",
                        "driver": llm_item.driver_phone or "N/A",
                        "hrs": hrs,
                    })
                    log_to_csv(phone[-10:], plate, vehicle.get("driver_name","N/A"),
                               vehicle.get("driver_number","N/A"), gpstime, "Service Ticket Raised",
                               llm_item.city or "N/A", llm_item.date or "Kal", llm_item.time_slot or "Anytime")
                continue

        # No LLM match but ticket needs service → add to pending
        pending_followup[plate] = {"missing": ["status", "city", "date"], "llm": None}

    # ── Build combined reply ──────────────────────────────────────────────────
    lines = ["📋 *Bulk Vehicle Status Update*\n"]

    if active_tickets:
        lines.append("🔧 *Active Ticket — Engineer Will Call Soon:*")
        for v in active_tickets:
            lines.append(f"  • *{v['plate']}* — {v['label']} | ⏱ {v['hrs']}h")
        lines.append("✅ In gaadiyo par ticket already hai. Hamara engineer jald sampark karega.\n")

    if needs_service:
        lines.append("🎫 *Service Tickets Raised:*")
        for v in needs_service:
            lines.append(f"  • *{v['plate']}* → {v['city']} | {v['date']} | {v['slot']}")
        lines.append("")

    if non_service:
        lines.append("📝 *Statuses Recorded (No Visit Needed):*")
        for v in non_service:
            lines.append(f"  • *{v['plate']}* — {v['status']}")
        lines.append("")

    if high_hours:
        lines.append("🕐 *GPS Long Inactive (>100 hrs) — Under Review:*")
        for v in high_hours:
            lines.append(f"  • *{v['plate']}* | ⏱ {v['hrs']}h | Last: {v['gpstime']}")
        lines.append("")

    if not_found:
        lines.append("✅ *GPS Working / Not in Issue List:*")
        for p in not_found:
            lines.append(f"  • *{p}*")
        lines.append("")

    if pending_followup:
        lines.append("⚠️ *Kuch Gaadiyo Ki Details Missing Hain:*")
        for plate, info in pending_followup.items():
            missing_str = ", ".join(info["missing"])
            lines.append(f"  • *{plate}* — zarurat hai: {missing_str}")
        lines.append("\nKripya in gaadiyo ke liye missing details ek message mein bhejein.")

    send_text(phone, "\n".join(lines))

    # Save pending follow-up state
    if pending_followup:
        sess["bulk_pending"] = pending_followup
        sess["step"]         = "AWAITING_BULK_FOLLOWUP"
        sessions.save(phone, sess)
    else:
        # Clear any old pending state
        sess.pop("bulk_pending", None)
        sess.pop("step", None)
        sessions.save(phone, sess)


def _handle_bulk_followup(phone: str, user_text: str):
    """
    Customer replied with missing details for pending bulk vehicles.
    Parse again with LLM, fill in gaps, raise tickets, ask for anything still missing.
    """
    sess    = sessions[phone]
    pending = sess.get("bulk_pending", {})

    if not pending:
        sess["step"] = None
        sessions.save(phone, sess)
        return

    # Re-parse the follow-up message
    extracted = parse_bulk_reply(user_text)
    llm_map   = {}
    if extracted:
        for item in extracted.vehicles:
            key = item.vehicle_no.upper().replace(" ", "")
            llm_map[key] = item

    resolved = []
    still_missing = {}

    for plate, info in pending.items():
        normalized_plate = plate.upper().replace(" ", "")
        llm_item = llm_map.get(normalized_plate)
        if not llm_item and extracted:
            # Fallback: match by last 4 digits if the LLM returned a short vehicle reference
            last4 = normalized_plate[-4:]
            for item in extracted.vehicles:
                if item.vehicle_no and item.vehicle_no.upper().replace(" ", "").endswith(last4):
                    llm_item = item
                    break

        if not llm_item:
            still_missing[plate] = info
            continue

        if llm_item.action_type in ["NON_SERVICE", "OUT_OF_SCOPE"]:
            status = llm_item.status or (llm_item.action_type.replace("_", " ").title())
            resolved.append({
                "plate": plate,
                "status": status,
                "city": llm_item.city or "N/A",
                "date": llm_item.date or "Kal",
                "slot": llm_item.time_slot or "Anytime",
            })
            log_to_csv(
                phone[-10:], plate,
                status=status,
                city=llm_item.city or "N/A",
                date=llm_item.date or "Kal",
                slot=llm_item.time_slot or "Anytime",
            )
            continue

        missing = []
        city  = llm_item.city
        date  = llm_item.date or "Kal"
        slot  = llm_item.time_slot or "Anytime"
        if not city or not any(c.lower() in city.lower() for c in [x.lower() for x in APPROVED_CITIES]):
            missing.append("city (valid service city)")
        if missing:
            still_missing[plate] = {"missing": missing, "llm": llm_item}
        else:
            resolved.append({"plate": plate, "city": city, "date": date, "slot": slot})
            log_to_csv(phone[-10:], plate, status="Service Ticket Raised",
                       city=city, date=date, slot=slot)

    service_tickets = []
    status_updates = []
    for v in resolved:
        if v.get("status") and v["status"] != "Service Ticket Raised":
            status_updates.append(v)
        else:
            service_tickets.append(v)

    lines = []
    if service_tickets:
        lines.append("🎫 *Service Tickets Raised:*")
        for v in service_tickets:
            lines.append(f"  • *{v['plate']}* → {v['city']} | {v['date']} | {v['slot']}")

    if status_updates:
        if service_tickets:
            lines.append("")
        lines.append("✅ *Status Updates Recorded:*")
        for v in status_updates:
            lines.append(
                f"  • *{v['plate']}* → {v['status']} | {v['city']} | {v['date']} | {v['slot']}"
            )

    if still_missing:
        lines.append("\n⚠️ *Ab Bhi Details Missing:*")
        for plate, info in still_missing.items():
            lines.append(f"  • *{plate}* — zarurat hai: {', '.join(info['missing'])}")
        lines.append("\nKripya in details ke saath reply karein.")

    send_text(phone, "\n".join(lines) if lines else "✅ Sabhi details process ho gayi!")

    if still_missing:
        sess["bulk_pending"] = still_missing
    else:
        sess.pop("bulk_pending", None)
        sess["step"] = None
    sessions.save(phone, sess)


# =============================================================================
# REDIRECT / ALTERNATE CONTACT
# =============================================================================

def _extract_phone_number(text: str) -> Optional[str]:
    digits = re.sub(r"\D", "", text)
    if len(digits) >= 10:
        return digits[-10:]
    return None


def _is_redirect_intent(text: str) -> bool:
    clean = text.lower().strip()
    if re.search(r"[A-Z]{2}\d{1,2}[A-Z]{1,3}\d{4}", text.upper().replace(" ", "")):
        return False
    if re.search(r"\b\d{10}\b", text):
        return any(kw in clean for kw in [
            "iss number", "iss number par", "number par", "baat karo", "call karo",
            "contact karo", "contact number", "kisi aur", "forward", "share another number",
            "doosra number", "dusra number", "doosra contact"
        ])
    return any(kw in clean for kw in REDIRECT_KEYWORDS)


def _handle_redirect(phone: str):
    sess = sessions[phone]
    sess["step"] = "AWAITING_ALTERNATE_PHONE"
    sessions.save(phone, sess)
    send_text(phone,
        "📱 *Alternate Contact Number*\n\n"
        "Theek hai! Kripya us vyakti ka 10-digit mobile number bhejein jisse hum baat kar sakein:"
    )

def _is_anonymous_intent(text: str) -> bool:
    """Detect if the user is asking for an anonymous reply or to remain anonymous."""
    if not text:
        return False
    lower = text.lower()
    # common variants / typos
    anon_keywords = [
        "anonymous", "anymous", "anonymously", "anonymous answer",
        "naam mat", "naam nahi", "don't tell", "dont tell", "keep anonymous",
    ]
    return any(kw in lower for kw in anon_keywords)


def _forward_to_alternate(phone: str, alt_number: str):
    sess    = sessions[phone]
    vehicle = sess.get("vehicle", "")

    fwd_lines = ["📋 *GPS Support — Forwarded Message*\n", f"Aapko {phone} ki taraf se forward kiya gaya hai.\n"]
    if vehicle:
        fwd_lines += [f"• *Vehicle:* {vehicle}", "• *GPS Status:* NOT WORKING\n"]
    fwd_lines.append("Kripya is gaadi ka current status batayein ya GPS service book karein. Reply karein: *START*")

    alt_digits = re.sub(r"\D", "", alt_number)
    if len(alt_digits) == 10:
        alt_digits = "91" + alt_digits
    elif len(alt_digits) == 11 and alt_digits.startswith("0"):
        alt_digits = "91" + alt_digits[1:]

    send_text(alt_digits, "\n".join(fwd_lines))
    send_text(phone, f"✅ *Message Forward Ho Gaya!*\n\n{alt_number} ko message bhej diya. Woh jald reply karenge.")

    # Transfer the vehicle context to the alternate session then clear original step
    alt_sess = sessions[alt_digits]
    if vehicle:
        alt_sess["vehicle"]     = vehicle
        alt_sess["referred_by"] = phone
        sessions.save(alt_digits, alt_sess)

    sess["step"] = None
    sessions.save(phone, sess)


# =============================================================================
# DRIVER ESCALATION
# =============================================================================

def _check_driver_escalation(phone: str, text: str) -> bool:
    sess          = sessions[phone]
    vehicle_index = sess.get("vehicle_index", {})
    if not vehicle_index:
        return False

    lower = text.lower()
    if not any(kw in lower for kw in ESCALATION_KEYWORDS):
        return False

    clean = text.upper().replace(" ", "")
    found = re.findall(r"[A-Z]{2}\d{1,2}[A-Z]{1,3}\d{4}", clean)
    target = None
    for plate in found:
        if plate in vehicle_index:
            target = vehicle_index[plate]
            break
    if not target and len(vehicle_index) == 1:
        target = next(iter(vehicle_index.values()))

    if not target:
        send_text(phone, "⚠️ Kripya vehicle number bhi mention karein taaki hum sahi driver ko contact kar sakein.")
        return True

    driver_no = target.get("driver_number", "")
    digits    = re.sub(r"\D", "", driver_no)
    if len(digits) < 10:
        send_text(phone, f"⚠️ *{target['vehicle_number']}* ke driver ka number hamare records mein nahi hai.")
        return True

    wa_driver = ("91" + digits) if len(digits) == 10 else digits
    send_whatsapp_message({"messaging_product": "whatsapp", "to": wa_driver,
                           "text": {"body": build_driver_escalation_text(target)}})
    send_text(phone,
        f"✅ *{target['vehicle_number']}* ke driver ({target['driver_name']}) "
        "ko WhatsApp message bhej diya gaya. Woh jald reply karenge."
    )
    return True


# =============================================================================
# OUTBOUND ALERT — manual trigger endpoint
# =============================================================================

@app.post("/send-outbound")
async def send_outbound(request: Request, background_tasks: BackgroundTasks):
    """
    Manual trigger for outbound GPS alerts.
    Body: { "phone": "918882374849" }
    Validates the number, fetches non-working vehicles filtered by:
      - ticket_status actionable (null / service back / completed / device removed / changed)
      - GPS inactive < 100 hrs
    Sends chunked WhatsApp alert to gtrac_caller_number (or the provided phone).
    """
    body  = await request.json()
    phone = str(body.get("phone", "")).strip()
    if not phone:
        return {"error": "phone required"}

    background_tasks.add_task(_run_outbound_alert, phone)
    return {"status": "queued", "phone": phone}


def _run_outbound_alert(phone: str):
    customer_mobile = phone[-10:]
    user_info = validate_user(customer_mobile)

    if not user_info:
        print(f"[Outbound] {phone} not registered")
        return

    token  = user_info["token"]
    userid = user_info["userid"]
    wa_out = phone

    # Cache in session
    sess = sessions[phone]
    sess["api_token"]  = token
    sess["api_userid"] = userid
    sess["wa_out"]     = wa_out
    sessions.save(phone, sess)

    all_vehicles = fetch_all_non_working(token, userid)
    actionable   = filter_actionable(all_vehicles)

    if not actionable:
        send_text(wa_out, "✅ Aapke account mein abhi koi actionable GPS issue nahi hai.")
        return

    # Cache vehicle index for follow-up inbound messages
    sess["vehicle_index"] = {v["vehicle_number"]: v for v in all_vehicles}
    sessions.save(phone, sess)
    # Also cache under wa_out if different
    if wa_out != phone:
        out_sess = sessions[wa_out]
        out_sess["api_token"]     = token
        out_sess["api_userid"]    = userid
        out_sess["vehicle_index"] = sess["vehicle_index"]
        sessions.save(wa_out, out_sess)

    # Send chunked alert messages
    messages = build_outbound_alert(actionable)
    for msg in messages:
        send_text(wa_out, msg)
        print(f"[Outbound] Sent chunk to {wa_out}")


# =============================================================================
# WEBHOOK ENDPOINTS
# =============================================================================

@app.get("/webhook")
@app.get("/webhook/")
async def verify_webhook(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
):
    if hub_mode == "subscribe" and hub_verify_token == WEBHOOK_VERIFY_TOKEN:
        return Response(content=hub_challenge, media_type="text/plain")
    return Response(status_code=403)


@app.post("/webhook")
@app.post("/webhook/")
async def handle_webhook(request: Request):
    data = await request.json()
    try:
        entry    = data["entry"][0]["changes"][0]["value"]
        messages = entry.get("messages")
        if not messages:
            return {"status": "no message"}

        message     = messages[0]
        from_phone  = message["from"]
        selected_id = None
        user_text   = None

        if message["type"] == "interactive":
            interactive = message["interactive"]
            if interactive["type"] == "button_reply":
                selected_id = interactive["button_reply"]["id"]
            elif interactive["type"] == "list_reply":
                selected_id = interactive["list_reply"]["id"]
        elif message["type"] == "text":
            user_text = message["text"]["body"].strip()

        # Ensure session exists
        if from_phone not in sessions:
            sessions[from_phone] = {}

        route_flowchart(from_phone, selected_id, user_text)

    except Exception as e:
        print(f"[Webhook Error]: {e}")
        import traceback; traceback.print_exc()

    return {"status": "ok"}


# =============================================================================
# ROUTER ENGINE
# =============================================================================

def route_flowchart(phone: str, action_id: Optional[str] = None, user_text: Optional[str] = None):
    # ── A. START trigger (manual curl or WhatsApp text) ──────────────────────
    if user_text and user_text.strip().upper() == "START":
        _run_outbound_alert(phone)
        return

    # ── B. AUTO-VALIDATE on every inbound message ─────────────────────────────
    if not action_id:   # only for text messages, not button presses
        valid = _ensure_user_validated(phone)
        if not valid:
            send_text(phone,
                "❌ Aapka number hamare system mein registered nahi hai. "
                "Kripya support team se sampark karein."
            )
            return

    sess = sessions[phone]

    # ── C. AWAITING_ALTERNATE_PHONE ───────────────────────────────────────────
    if sess.get("step") == "AWAITING_ALTERNATE_PHONE" and user_text:
        digits = re.sub(r"\D", "", user_text)
        if len(digits) >= 10:
            _forward_to_alternate(phone, digits[-10:])
        else:
            send_text(phone, "❌ Kripya valid 10-digit mobile number bhejein:")
        return

    # ── D. AWAITING_BULK_FOLLOWUP ─────────────────────────────────────────────
    if sess.get("step") == "AWAITING_BULK_FOLLOWUP" and user_text:
        _handle_bulk_followup(phone, user_text)
        return

    # ── E. All free-text routing — ONE handler wins ───────────────────────────
    if user_text and not action_id and not sess.get("step"):
        clean = user_text.upper().replace(" ", "")

        # Anonymous intent: politely refuse and ask to provide vehicle number or START
        if _is_anonymous_intent(user_text):
            send_text(phone,
                "Maaf kijiye, main sirf G-TRAC vehicle support se jude prashnon mein madad kar sakta hoon.\n\n\n"
                "Kripya vehicle number ya start type kijiye taaki mai aapki non working vehicle check kar saku"
            )
            return

        # Step 1: Vehicle numbers FIRST
        found_vehicles = re.findall(r"[A-Z]{2}\d{1,2}[A-Z]{1,3}\d{4}", clean)

        # Also check 4-digit codes
        if not found_vehicles:
            four_digits = re.findall(r"\b\d{4}\b", user_text)
            if four_digits:
                vehicle_index = sess.get("vehicle_index", {})
                from vehicle_api import find_vehicle_in_list
                found_vehicles = []
                seen = set()
                for code in four_digits:
                    matched = find_vehicle_in_list(list(vehicle_index.values()), code)
                    if matched:
                        vehicle_number = matched["vehicle_number"]
                        if vehicle_number not in seen:
                            seen.add(vehicle_number)
                            found_vehicles.append(vehicle_number)

        if any(kw in user_text.lower() for kw in [
            "service info", "service history", "service raised", "vehicle info",
            "all vehicle info", "share my", "saved service"
        ]):
            _send_service_history(phone)
            return

        if len(found_vehicles) > 1:
            _handle_bulk_vehicle_lookup(phone, found_vehicles, user_text)
            return

        if len(found_vehicles) == 1:
            _handle_single_vehicle_lookup(phone, found_vehicles[0])
            return

        # Step 2: Driver escalation
        if _check_driver_escalation(phone, user_text):
            return

        # Step 3: Redirect intent
        if _is_redirect_intent(user_text):
            alt_digits = _extract_phone_number(user_text)
            if alt_digits:
                _forward_to_alternate(phone, alt_digits)
            else:
                _handle_redirect(phone)
            return

        # Step 4: Service keywords
        if any(kw in user_text.upper() for kw in ["SERVICE", "MECHANIC", "REPAIR"]):
            v = sess.get("vehicle", "DL01XY9999")
            trigger_direct_service_flow(phone, v)
            return

        # Step 5: Human-like fallback using current session context
        if sess.get("step") == "AWAITING_DRIVER_PHONE":
            send_text(phone,
                "Mujhe lagta hai aap driver ka phone number bhejna chahte hain.\n"
                "Kripya 10-digit number bhejein, ya 'Don't know' type karein."
            )
            return

        if sess.get("bulk_pending"):
            send_text(phone,
                "Main abhi bulk vehicle follow-up process kar raha hoon.\n"
                "Kripya un gaadiyon ke missing details bhejein jin par abhi tak kaam chal raha hai."
            )
            return

        if sess.get("vehicle"):
            send_text(phone,
                "Agar aap isi vehicle ke baare mein baat kar rahe hain, toh uska current status bata sakte hain,\n"
                "ya agar kisi doosre number par baat karni hai toh woh number bhejein."
            )
            return

        send_text(phone,
            "Main aapki GPS support assistant hoon.\n"
            "Aap apna vehicle number bhejein ya mujhe bataayein agar aap kisi aur number par baat karna chahte hain."
        )
        return

    # ── F. AWAITING_DRIVER_PHONE ─────────────────────────────────────────────
    if sess.get("step") == "AWAITING_DRIVER_PHONE" and user_text:
        digits = re.sub(r"\D", "", user_text)
        if len(digits) >= 10:
            sess["driver_phone"] = digits[-10:]
            sess["step"]         = None
            _show_ticket_summary(phone, sess)
        elif _is_redirect_intent(user_text):
            _handle_redirect(phone)
        else:
            send_text(phone,
                "❌ Kripya 10 digits ka sahi mobile number type karein.\n"
                "_Agar pata nahi toh 'Don't know' reply karein._"
            )
        sessions.save(phone, sess)
        return

    # ── G. MENU_MAIN ──────────────────────────────────────────────────────────
    if action_id == "MENU_MAIN":
        show_main_status_menu(phone, sess.get("vehicle", "DL01XY9999"))
        return

    # ── H. NON-SERVICE STATUS (Workshop / Battery / Accident / Parked) ────────
    elif action_id in ["STATUS_WORKSHOP", "STATUS_BATTERY", "STATUS_ACCIDENT", "STATUS_PARKED"]:
        status_map = {
            "STATUS_WORKSHOP": "Workshop",
            "STATUS_BATTERY":  "Battery Removed",
            "STATUS_ACCIDENT": "Accident",
            "STATUS_PARKED":   "Long Time Parked",
        }
        sess["current_status"] = status_map[action_id]
        sessions.save(phone, sess)
        prompt = {
            "Workshop":        "Gaadi workshop se kab tak wapas aayegi?",
            "Battery Removed": "Battery wapas lagne ke baad GPS kab tak start hoga?",
            "Accident":        "Repairing poori hone ke baad GPS kab tak start hoga?",
            "Long Time Parked":"Gaadi ka movement kab tak hoga?",
        }[sess["current_status"]]
        send_whatsapp_message(build_quick_reply(phone, prompt, [
            ("EXP_TOMORROW", "Kal / Tomorrow"),
            ("EXP_2DAYS",    "2 Din Baad"),
            ("EXP_1WEEK",    "1 Hafte Me"),
        ]))

    elif action_id and action_id.startswith("EXP_"):
        expected   = action_id.replace("EXP_", "").title()
        status     = sess.get("current_status", "Updated")
        current_v  = sess.get("vehicle", "DL01XY9999")
        send_text(phone,
            f"✅ *{status} Status Save Ho Gaya*\n\n"
            f"• *Vehicle:* {current_v}\n• *Status:* {status}\n"
            f"• *Expected GPS Date:* {expected}\n\n"
            f"Hum {expected} ko GPS signal recheck karenge. Thank you!"
        )
        log_to_csv(phone[-10:], current_v, status=status, date=expected)
        sess["step"] = None
        sessions.save(phone, sess)

    # ── I. SERVICE TICKET FLOW ────────────────────────────────────────────────
    elif action_id in ["STATUS_RUNNING", "STATUS_STANDING"]:
        trigger_direct_service_flow(phone, sess.get("vehicle", "DL01XY9999"))

    elif action_id == "AVAIL_NO":
        send_whatsapp_message(build_quick_reply(phone, "Gaadi kab tak available hogi?", [
            ("HOLD_TOMORROW", "Kal / Tomorrow"),
            ("HOLD_2DAYS",    "2 Din Baad"),
            ("HOLD_LATER",    "Baad Me"),
        ]))

    elif action_id == "HOLD_LATER":
        send_text(phone, "⏳ *Request Hold Par Hai*\n\nHum dobara remind karenge.")
        sess["step"] = None
        sessions.save(phone, sess)

    elif action_id in ["HOLD_2DAYS", "HOLD_TOMORROW"]:
        days      = 2 if action_id == "HOLD_2DAYS" else 1
        label     = "(2 Din Baad)" if days == 2 else "(Kal)"
        date_str  = (datetime.now() + timedelta(days=days)).strftime("%d %b %Y")
        sess["selected_date"] = f"{date_str} {label}"
        sessions.save(phone, sess)
        _send_city_picker(phone, sess["selected_date"])

    elif action_id == "AVAIL_YES":
        _send_city_picker(phone, sess.get("selected_date", ""))

    elif action_id and action_id.startswith("CITY_"):
        city_index = int(action_id.split("_")[1])
        sess["selected_city"] = APPROVED_CITIES[city_index]
        sessions.save(phone, sess)
        if sess.get("selected_date"):
            send_dynamic_time_slots(phone, sess["selected_date"])
        else:
            send_whatsapp_message(build_quick_reply(phone,
                f"City: *{sess['selected_city']}*\n\nPreferred date chunein:",
                [("DATE_TODAY", "Aaj / Today"), ("DATE_TOMORROW", "Kal / Tomorrow"), ("DATE_NEXT", "2 Din Baad")]
            ))

    elif action_id in ["DATE_TODAY", "DATE_TOMORROW", "DATE_NEXT"]:
        date_map = {
            "DATE_TODAY":    "Aaj / Today",
            "DATE_TOMORROW": "Kal / Tomorrow",
            "DATE_NEXT":     (datetime.now() + timedelta(days=2)).strftime("%d %b %Y"),
        }
        sess["selected_date"] = date_map[action_id]
        sessions.save(phone, sess)
        send_dynamic_time_slots(phone, sess["selected_date"])

    elif action_id and action_id.startswith("SLOT_"):
        slot_obj = next((s for s in ALL_TIME_SLOTS if s["id"] == action_id), None)
        sess["selected_slot"] = slot_obj["title"] if slot_obj else action_id.replace("SLOT_", "")
        sess["step"]          = "AWAITING_DRIVER_PHONE"
        sessions.save(phone, sess)
        send_text(phone,
            "📱 *Driver / Contact Person Phone Number*\n\n"
            "Technician visit ke time driver ka 10-digit number bhejein:\n\n"
            "_Agar pata nahi toh 'Don't know' reply karein._"
        )

    elif action_id == "TICKET_CONFIRM":
        current_v = sess.get("vehicle", "DL01XY9999")
        send_text(phone,
            f"🎉 *Service Ticket Book Ho Gaya!*\n\n"
            f"• *Ticket ID:* #GPS-{datetime.now().strftime('%H%M%S')}\n"
            f"• *Vehicle:* {current_v}\n"
            f"• *City:* {sess.get('selected_city')}\n"
            f"• *Date:* {sess.get('selected_date', 'Kal')}\n"
            f"• *Slot:* {sess.get('selected_slot')}\n"
            f"• *Driver Phone:* {sess.get('driver_phone', 'N/A')}\n\n"
            "Hamara technician aane se pehle driver ko call karega. 🙏"
        )
        log_to_csv(
            phone[-10:], current_v,
            driver_number=sess.get("driver_phone", "N/A"),
            status="Service Ticket Confirmed",
            city=sess.get("selected_city", "N/A"),
            date=sess.get("selected_date", "N/A"),
            slot=sess.get("selected_slot", "N/A"),
        )
        # Clear ticket booking state but keep session alive
        for k in ["selected_city", "selected_date", "selected_slot", "driver_phone", "step"]:
            sess.pop(k, None)
        sessions.save(phone, sess)


# =============================================================================
# HELPER — city picker list
# =============================================================================

def _send_city_picker(phone: str, date_label: str = ""):
    city_rows = [{"id": f"CITY_{i}", "title": c} for i, c in enumerate(APPROVED_CITIES)]
    prefix    = f"Visit Date: *{date_label}*\n\n" if date_label else ""
    send_whatsapp_message(build_list_menu(
        to_phone=phone,
        body_text=f"{prefix}Kripya apni service city select karein:",
        button_text="Select City",
        sections=[{"title": "Approved Service Cities", "rows": city_rows[:10]}],
    ))


def _send_service_history(phone: str):
    customer_mobile = phone[-10:]
    entries = read_service_log(customer_mobile)
    if not entries:
        send_text(phone,
            "📋 *Service Info Not Found*\n\n"
            "Aapke account ke liye abhi koi saved service ticket info available nahi hai."
        )
        return

    lines = [
        "📋 *Saved Service Vehicle Info*\n"
    ]
    for entry in entries[-10:]:
        lines.append(
            f"• *{entry.get('vehicle_number','N/A')}* | {entry.get('status','N/A')}"
            f" | {entry.get('city','N/A')} | {entry.get('date','N/A')} | {entry.get('slot','N/A')}"
        )
    if len(entries) > 10:
        lines.insert(1, f"_Showing latest 10 of {len(entries)} entries_\n")

    send_text(phone, "\n".join(lines))


# =============================================================================
# HELPER — show ticket confirmation summary
# =============================================================================

def _show_ticket_summary(phone: str, sess: dict):
    current_v = sess.get("vehicle", "DL01XY9999")
    summary = (
        f"📋 *Service Ticket Details Confirm Karein:*\n\n"
        f"• *Vehicle:* {current_v}\n"
        f"• *Location:* {sess.get('selected_city')}\n"
        f"• *Date:* {sess.get('selected_date')}\n"
        f"• *Slot:* {sess.get('selected_slot')}\n"
        f"• *Driver Contact:* {sess.get('driver_phone', 'N/A')}"
    )
    send_whatsapp_message(build_quick_reply(phone, summary, [
        ("TICKET_CONFIRM", "Confirm Ticket ✅"),
        ("MENU_MAIN",      "Cancel Karein ❌"),
    ]))


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)