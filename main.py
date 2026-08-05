import os
import re
import requests
from typing import Optional
from datetime import datetime, timedelta
from dotenv import load_dotenv
from fastapi import FastAPI, Request, Response, Query

from bulk_processor import process_bulk_whatsapp_reply
from vehicle_api import (
    validate_user,
    fetch_non_working_vehicles,
    fetch_vehicle_by_reg,
    ticket_needs_service,
    ticket_is_active,
    ticket_active_label,
    chunk_vehicles,
    build_bulk_chunk_text,
    build_driver_escalation_text,
    log_to_csv,
)

load_dotenv()

META_WA_TOKEN         = os.getenv("META_WA_TOKEN")
META_PHONE_NUMBER_ID  = os.getenv("META_PHONE_NUMBER_ID")
WEBHOOK_VERIFY_TOKEN  = os.getenv("WEBHOOK_VERIFY_TOKEN")

app = FastAPI(title="GPS Support WhatsApp Bot")

user_sessions: dict = {}

APPROVED_CITIES = [
    "Delhi NCR", "Jaipur", "Mumbai", "Ahmedabad", "Kolkata",
    "Sonipat", "Pune", "Bhopal", "Indore", "Hyderabad", "Bangalore", "Ambala",
]

ALL_TIME_SLOTS = [
    {"id": "SLOT_9_12",  "title": "09:00 AM - 12:00 PM", "end_hour": 12},
    {"id": "SLOT_12_3",  "title": "12:00 PM - 03:00 PM", "end_hour": 15},
    {"id": "SLOT_3_6",   "title": "03:00 PM - 06:00 PM", "end_hour": 18},
    {"id": "SLOT_5_8",   "title": "05:00 PM - 08:00 PM", "end_hour": 20},
]

# Keywords that signal "I don't know / talk to someone else" (Feature 4).
# CRITICAL RULE: Only unambiguous multi-word human-intent phrases.
# Never include short words ("no", "nahi", "alternate", "dusra") that
# can appear inside normal vehicle complaint sentences like
# "HR55AC9838 ye gps nahi chal raha".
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

# =================================================================
# 1. WHATSAPP SEND HELPERS
# =================================================================

def send_whatsapp_message(payload: dict):
    url = f"https://graph.facebook.com/v19.0/{META_PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {META_WA_TOKEN}",
        "Content-Type": "application/json",
    }
    response = requests.post(url, json=payload, headers=headers)
    return response.json()


def send_text(to_phone: str, body: str):
    send_whatsapp_message({
        "messaging_product": "whatsapp",
        "to": to_phone,
        "text": {"body": body},
    })


def build_quick_reply(to_phone: str, body_text: str, buttons: list) -> dict:
    button_objects = [
        {"type": "reply", "reply": {"id": btn_id, "title": title[:20]}}
        for btn_id, title in buttons
    ]
    return {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_phone,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": body_text},
            "action": {"buttons": button_objects},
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
    payload = build_list_menu(
        to_phone=to_phone,
        body_text=f"*{vehicle_no}*: Is gaadi ka abhi status kya hai?",
        button_text="Select Status",
        sections=[{
            "title": "Vehicle Operating Status",
            "rows": [
                {"id": "STATUS_RUNNING",  "title": "🚛 Vehicle Running"},
                {"id": "STATUS_WORKSHOP", "title": "🏢 Workshop"},
                {"id": "STATUS_BATTERY",  "title": "🔋 Battery Removed"},
                {"id": "STATUS_ACCIDENT", "title": "🚗 Accident"},
            ],
        }],
    )
    send_whatsapp_message(payload)


def trigger_direct_service_flow(to_phone: str, vehicle_no: str):
    """Feature 2: Only called when a valid service location is available."""
    payload = build_quick_reply(
        to_phone=to_phone,
        body_text=f"Kya *{vehicle_no}* abhi technician visit ke liye available hai?",
        buttons=[
            ("AVAIL_YES", "Haan, Available"),
            ("AVAIL_NO",  "Abhi Nahi"),
        ],
    )
    send_whatsapp_message(payload)


def send_dynamic_time_slots(to_phone: str, selected_date_str: str):
    current_hour = datetime.now().hour
    is_today = "Aaj" in selected_date_str or "Today" in selected_date_str

    available_slots = [
        {"id": s["id"], "title": s["title"]}
        for s in ALL_TIME_SLOTS
        if not (is_today and s["end_hour"] <= current_hour)
    ]

    if not available_slots:
        payload = build_quick_reply(
            to_phone=to_phone,
            body_text="⚠️ Aaj ke liye sabhi slots full hain. Kripya Kal ka slot chunein:",
            buttons=[("DATE_TOMORROW", "Kal / Tomorrow")],
        )
        send_whatsapp_message(payload)
        return

    payload = build_list_menu(
        to_phone=to_phone,
        body_text="Apka preferred time slot (3 Hours) kaun sa rahega?",
        button_text="Select Time Slot",
        sections=[{"title": "Available 3-Hour Slots", "rows": available_slots}],
    )
    send_whatsapp_message(payload)


def extract_or_default_vehicle(text: str) -> str:
    clean_str = text.upper().replace(" ", "")
    found = re.findall(r"[A-Z]{2}\d{1,2}[A-Z]{1,3}\d{4}", clean_str)
    if found:
        return found[0]
    four_digits = re.findall(r"\d{4}", text)
    if four_digits:
        return f"DL01XY{four_digits[0]}"
    return "DL01XY9999"


def parse_prefilled_ticket(text: str) -> Optional[dict]:
    clean_str = text.replace("*", "").strip()
    vehicle_match = re.search(r"Vehicle\s*:\s*([A-Za-z0-9]+)", clean_str, re.IGNORECASE)
    city_match    = re.search(r"City\s*:\s*([A-Za-z0-9\s]+)", clean_str, re.IGNORECASE)
    slot_match    = re.search(r"Slot\s*:\s*([A-Za-z0-9\s-]+)", clean_str, re.IGNORECASE)
    phone_match   = re.search(
        r"(?:Driver\s*Phone|Phone|Mobile|Driver)\s*:\s*(\d{10})", clean_str, re.IGNORECASE
    )
    if vehicle_match and city_match:
        return {
            "vehicle":      extract_or_default_vehicle(vehicle_match.group(1).strip()),
            "city":         city_match.group(1).strip(),
            "slot":         slot_match.group(1).strip().title() if slot_match else "09:00 AM - 12:00 PM",
            "driver_phone": phone_match.group(1).strip() if phone_match else "N/A",
            "date":         "Kal",
        }
    return None


# =================================================================
# 2. FEATURE 4 — REDIRECT / ALTERNATE CONTACT HANDLING
# =================================================================

def _is_redirect_intent(text: str) -> bool:
    """
    Returns True ONLY if the message unambiguously signals
    'talk to someone else / share another number'.

    CRITICAL: If the message contains a vehicle registration number,
    this function MUST return False — vehicle messages are never redirects.
    """
    # Never trigger on a message that contains a vehicle plate number
    clean = text.upper().replace(" ", "")
    if re.search(r"[A-Z]{2}\d{1,2}[A-Z]{1,3}\d{4}", clean):
        return False

    lower = text.lower().strip()
    return any(kw in lower for kw in REDIRECT_KEYWORDS)


def _handle_redirect(phone: str):
    """
    Feature 4: Customer said No/Don't know/Share another number.
    Ask for the alternate contact number and store state.
    """
    session = user_sessions.setdefault(phone, {})
    session["step"] = "AWAITING_ALTERNATE_PHONE"
    send_text(
        phone,
        "📱 *Alternate Contact Number*\n\n"
        "Theek hai! Kripya us vyakti ka 10-digit mobile number bhejein jisse hum baat kar sakein:",
    )


def _forward_to_alternate(phone: str, alt_number: str):
    """
    Sends the same vehicle / conversation context message to the alternate number,
    then ends the original session.
    """
    session = user_sessions.get(phone, {})
    vehicle = session.get("vehicle", "")

    # Build forwarding message
    fwd_lines = [
        "📋 *GPS Support — Forwarded Message*\n",
        f"Aapko {phone} ki taraf se forward kiya gaya hai.\n",
    ]
    if vehicle:
        fwd_lines.append(f"• *Vehicle:* {vehicle}")
        fwd_lines.append(f"• *GPS Status:* NOT WORKING\n")
    fwd_lines.append(
        "Kripya is gaadi ka current status batayein ya GPS service book karein. "
        "Reply karein: *START*"
    )
    fwd_body = "\n".join(fwd_lines)

    # Normalise alternate number
    alt_digits = re.sub(r"\D", "", alt_number)
    if len(alt_digits) == 10:
        alt_digits = "91" + alt_digits
    elif len(alt_digits) == 11 and alt_digits.startswith("0"):
        alt_digits = "91" + alt_digits[1:]

    send_text(alt_digits, fwd_body)
    send_text(
        phone,
        f"✅ *Message Forward Ho Gaya!*\n\n"
        f"Hum ne {alt_number} ko message bhej diya hai. "
        "Woh jald hi reply karenge. Thank you!",
    )
    # Clear session
    if phone in user_sessions:
        del user_sessions[phone]


# =================================================================
# 3. FEATURE 6 — SINGLE VEHICLE LOOKUP BY REG NUMBER
# =================================================================

def _handle_single_vehicle_lookup(phone: str, veh_reg: str):
    """
    Single vehicle lookup flow — called for both:
      • Customer sends just a vehicle number: "HR55AC9838"
      • Customer sends vehicle + complaint: "HR55AC9838 ye gps nahi chal raha"

    Decision tree:
      1. Call API → fetch ticket_status + not_working_hrs
      2. GPS inactive >= 100 hrs → inform, no action
      3. ticket_is_active (Ticket Raised / Engineer Assigned / In Progress)
             → tell customer ticket status + "engineer will call you soon"  STOP
      4. ticket_needs_service (null / Service Back / Completed / Device Removed / Changed)
             → jump straight into service booking flow
      5. Vehicle not found in NOT WORKING list → show standard status menu
    """
    session = user_sessions.setdefault(phone, {})
    session["vehicle"] = veh_reg

    token  = session.get("api_token")
    userid = session.get("api_userid")

    if token and userid:
        send_text(phone, f"⏳ *{veh_reg}* ki details check ho rahi hain...")
        vehicle = fetch_vehicle_by_reg(token, userid, veh_reg)
    else:
        vehicle = None

    # ── Vehicle not found in NOT WORKING list ──────────────────────────
    if vehicle is None:
        # Could be working fine or not in this account — show standard menu
        show_main_status_menu(phone, veh_reg)
        return

    ticket = (vehicle.get("ticket_status") or "").strip()
    hrs    = vehicle.get("not_working_hrs", 0)
    gpstime = vehicle.get("gpstime", "N/A")

    # ── Step 2: GPS inactive >= 100 hrs — no new action needed ─────────
    if hrs >= 100:
        send_text(
            phone,
            f"📋 *{veh_reg}* — GPS Status\n\n"
            f"• *GPS Not Working Since:* {hrs} hrs\n"
            f"• *Last GPS Time:* {gpstime}\n"
            f"• *Ticket Status:* {ticket if ticket else 'N/A'}\n\n"
            "⚠️ Is gaadi ka GPS kaafi time se band hai. "
            "Humari team is case ko already review kar rahi hai. "
            "Kisi bhi update ke liye hum aapse sampark karenge. 🙏",
        )
        return

    # ── Step 3: Active ticket already exists — inform, do NOT book again ─
    if ticket_is_active(ticket):
        label = ticket_active_label(ticket)
        send_text(
            phone,
            f"📋 *{veh_reg}* — Ticket Status\n\n"
            f"• *Current Status:* {label}\n"
            f"• *GPS Not Working Since:* {hrs} hrs\n"
            f"• *Last GPS Time:* {gpstime}\n\n"
            "✅ Aapki gaadi par already ek ticket hai aur hamara engineer "
            "jald hi aapse sampark karega. Kripya thoda wait karein. 🙏",
        )
        return

    # ── Step 4: Needs fresh service — continue booking flow ────────────
    if ticket_needs_service(ticket):
        status_display = ticket if ticket else "No previous ticket"
        send_text(
            phone,
            f"📋 *{veh_reg}* — GPS Status\n\n"
            f"• *Previous Ticket:* {status_display}\n"
            f"• *GPS Not Working Since:* {hrs} hrs\n\n"
            "Is gaadi ke liye naya service ticket raise karte hain.",
        )
        trigger_direct_service_flow(phone, veh_reg)
        return

    # ── Step 5: Unknown/unrecognised ticket status — show status menu ──
    send_text(
        phone,
        f"📋 *{veh_reg}* — GPS Status\n\n"
        f"• *Ticket Status:* {ticket}\n"
        f"• *GPS Not Working Since:* {hrs} hrs\n"
        f"• *Last GPS Time:* {gpstime}\n\n"
        "Kripya neeche se gaadi ka current status select karein:",
    )
    show_main_status_menu(phone, veh_reg)


# =================================================================
# 4. START / BULK_START TRIGGER HANDLERS
# =================================================================

def handle_start_trigger(phone: str):
    customer_mobile = phone[-10:]
    send_text(phone, "⏳ Aapki details verify ki ja rahi hain, ek moment...")

    user_info = validate_user(customer_mobile)
    if not user_info:
        send_text(
            phone,
            "❌ Aapka number hamare system mein registered nahi hai. "
            "Kripya support team se sampark karein.",
        )
        return

    token  = user_info["token"]
    userid = user_info["userid"]

    # Cache credentials in session for Feature 6 lookups
    session = user_sessions.setdefault(phone, {})
    session["api_token"]  = token
    session["api_userid"] = userid

    # fetch_non_working_vehicles already applies Feature 1 + Feature 3 filters
    vehicles = fetch_non_working_vehicles(token, userid)

    if not vehicles:
        send_text(
            phone,
            "✅ Aapke account mein abhi koi GPS issue nahi hai jiske liye action needed hai. "
            "Sab theek lag raha hai!",
        )
        return

    for v in vehicles:
        log_to_csv(
            customer_mobile=customer_mobile,
            vehicle_number=v["vehicle_number"],
            driver_name=v["driver_name"],
            driver_number=v["driver_number"],
            gps_last_time=v["gpstime"],
            status=v["mode"],
        )

    session["fetched_vehicles"] = {v["vehicle_number"]: v for v in vehicles}

    if len(vehicles) == 1:
        v = vehicles[0]
        session["vehicle"] = v["vehicle_number"]
        show_main_status_menu(phone, v["vehicle_number"])
    else:
        # Feature 5: one combined chunked message, not separate per-vehicle messages
        _send_bulk_chunks(phone, vehicles)


def handle_bulk_start_trigger(phone: str):
    customer_mobile = phone[-10:]
    send_text(phone, "⏳ Bulk data fetch ho raha hai, ek moment...")

    user_info = validate_user(customer_mobile)
    if not user_info:
        send_text(
            phone,
            "❌ Aapka number hamare system mein registered nahi hai. "
            "Kripya support team se sampark karein.",
        )
        return

    token  = user_info["token"]
    userid = user_info["userid"]

    session = user_sessions.setdefault(phone, {})
    session["api_token"]  = token
    session["api_userid"] = userid

    vehicles = fetch_non_working_vehicles(token, userid)

    if not vehicles:
        send_text(
            phone,
            "✅ Aapke account mein abhi koi GPS issue nahi hai jiske liye action needed hai.",
        )
        return

    for v in vehicles:
        log_to_csv(
            customer_mobile=customer_mobile,
            vehicle_number=v["vehicle_number"],
            driver_name=v["driver_name"],
            driver_number=v["driver_number"],
            gps_last_time=v["gpstime"],
            status=v["mode"],
        )

    session["fetched_vehicles"] = {v["vehicle_number"]: v for v in vehicles}
    _send_bulk_chunks(phone, vehicles)


def _send_bulk_chunks(phone: str, vehicles: list):
    """Feature 5: Sends combined chunks — NOT one message per vehicle."""
    chunks = chunk_vehicles(vehicles, size=10)
    total  = len(chunks)
    for idx, chunk in enumerate(chunks, start=1):
        body = build_bulk_chunk_text(chunk, chunk_num=idx, total_chunks=total)
        send_text(phone, body)
        print(f"[BulkChunk] Sent chunk {idx}/{total} to {phone}")


# =================================================================
# 5. DRIVER ESCALATION ROUTING
# =================================================================

ESCALATION_KEYWORDS = [
    "driver se baat", "driver contact", "driver ko message",
    "forward to driver", "escalate", "driver se sampark",
]


def _check_driver_escalation(phone: str, text: str) -> bool:
    session = user_sessions.get(phone, {})
    fetched = session.get("fetched_vehicles", {})
    if not fetched:
        return False

    lower_text = text.lower()
    if not any(kw in lower_text for kw in ESCALATION_KEYWORDS):
        return False

    clean = text.upper().replace(" ", "")
    found = re.findall(r"[A-Z]{2}\d{1,2}[A-Z]{1,3}\d{4}", clean)
    target_vehicle = None

    for plate in found:
        if plate in fetched:
            target_vehicle = fetched[plate]
            break

    if not target_vehicle and len(fetched) == 1:
        target_vehicle = next(iter(fetched.values()))

    if not target_vehicle:
        send_text(phone, "⚠️ Kripya vehicle number bhi mention karein taaki hum sahi driver ko forward kar sakein.")
        return True

    driver_no = target_vehicle.get("driver_number", "")
    if not driver_no or len(re.sub(r"\D", "", driver_no)) < 10:
        send_text(phone, f"⚠️ *{target_vehicle['vehicle_number']}* ke driver ka number hamare records mein nahi hai.")
        return True

    escalation_body = build_driver_escalation_text(target_vehicle)
    driver_wa_no = re.sub(r"\D", "", driver_no)
    if len(driver_wa_no) == 10:
        driver_wa_no = "91" + driver_wa_no

    send_whatsapp_message({"messaging_product": "whatsapp", "to": driver_wa_no, "text": {"body": escalation_body}})
    send_text(
        phone,
        f"✅ *{target_vehicle['vehicle_number']}* ke driver ({target_vehicle['driver_name']}) "
        "ko WhatsApp message bhej diya gaya hai. Woh jald hi reply karenge.",
    )
    return True


# =================================================================
# 6. META WEBHOOK ENDPOINTS
# =================================================================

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

        message    = messages[0]
        from_phone = message["from"]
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

        if from_phone not in user_sessions:
            user_sessions[from_phone] = {}

        route_flowchart(from_phone, selected_id, user_text)

    except Exception as e:
        print(f"[Webhook Error]: {e}")

    return {"status": "ok"}


# =================================================================
# 6b. BULK VEHICLE LOOKUP — check each plate against API first
# =================================================================

def _handle_bulk_vehicle_lookup(phone: str, plates: list, user_text: str):
    """
    Customer sent multiple vehicle numbers in one message.
    For each plate:
      1. Check API → ticket_status + not_working_hrs
      2. GPS inactive >= 100 hrs        → mark as "No action needed"
      3. ticket_is_active               → tell customer ticket status + engineer call soon
      4. ticket_needs_service           → add to "needs booking" list
      5. Not found in NOT WORKING list  → add to "needs status update" list

    Sends ONE combined reply covering all vehicles.
    Falls back to LLM bulk processor only if no API credentials in session.
    """
    session = user_sessions.setdefault(phone, {})
    token  = session.get("api_token")
    userid = session.get("api_userid")

    # No API credentials — fall back to LLM processor
    if not token or not userid:
        summary_reply = process_bulk_whatsapp_reply(user_text)
        send_text(phone, summary_reply)
        return

    send_text(phone, f"⏳ {len(plates)} gaadiyo ki details check ho rahi hain...")

    active_tickets   = []   # already being handled
    needs_service    = []   # needs a new ticket
    high_hours       = []   # >= 100 hrs inactive
    not_found        = []   # not in NOT WORKING list

    for plate in plates:
        vehicle = fetch_vehicle_by_reg(token, userid, plate)

        if vehicle is None:
            not_found.append(plate)
            continue

        ticket  = (vehicle.get("ticket_status") or "").strip()
        hrs     = vehicle.get("not_working_hrs", 0)
        gpstime = vehicle.get("gpstime", "N/A")

        if hrs >= 100:
            high_hours.append({"plate": plate, "hrs": hrs, "gpstime": gpstime, "ticket": ticket})
        elif ticket_is_active(ticket):
            active_tickets.append({"plate": plate, "hrs": hrs, "label": ticket_active_label(ticket)})
        elif ticket_needs_service(ticket):
            needs_service.append({"plate": plate, "hrs": hrs, "ticket": ticket})
        else:
            # Unknown status — treat like needs_service
            needs_service.append({"plate": plate, "hrs": hrs, "ticket": ticket})

    # ── Build one combined reply ────────────────────────────────────────
    lines = ["📋 *Bulk Vehicle Status Check*\n"]

    if active_tickets:
        lines.append("🔧 *Active Ticket — Engineer Will Call Soon:*")
        for v in active_tickets:
            lines.append(f"  • *{v['plate']}* — {v['label']} | ⏱ {v['hrs']}h")
        lines.append(
            "\n✅ In gaadiyo par ticket already hai. "
            "Hamara engineer jald hi driver se sampark karega. Kripya wait karein.\n"
        )

    if needs_service:
        lines.append("⚠️ *New Service Needed:*")
        for v in needs_service:
            tag = f" [{v['ticket']}]" if v["ticket"] else ""
            lines.append(f"  • *{v['plate']}*{tag} | ⏱ {v['hrs']}h")
        lines.append(
            "\nIn gaadiyo ke liye naya service ticket raise karna hoga. "
            "Kripya vehicle number aur service city ke saath reply karein.\n"
        )

    if high_hours:
        lines.append("🕐 *GPS Long Inactive (>100 hrs) — Under Review:*")
        for v in high_hours:
            lines.append(f"  • *{v['plate']}* | ⏱ {v['hrs']}h | Last: {v['gpstime']}")
        lines.append(
            "\nIn gaadiyo ka GPS kaafi time se band hai. "
            "Humari team already in cases ko review kar rahi hai.\n"
        )

    if not_found:
        lines.append("✅ *GPS Working / Not in Issue List:*")
        for plate in not_found:
            lines.append(f"  • *{plate}*")
        lines.append("")

    send_text(phone, "\n".join(lines))

    # If there are vehicles needing service, store first one in session
    # so customer can continue booking flow immediately
    if needs_service:
        session["vehicle"] = needs_service[0]["plate"]


# =================================================================
# 7. ROUTER ENGINE
# =================================================================

def route_flowchart(
    phone: str,
    action_id: Optional[str] = None,
    user_text: Optional[str] = None,
):
    session = user_sessions[phone]

    # ----------------------------------------------------------------
    # A. START trigger
    # ----------------------------------------------------------------
    if user_text and user_text.strip().upper() == "START":
        handle_start_trigger(phone)
        return

    # ----------------------------------------------------------------
    # B. BULK_START trigger
    # ----------------------------------------------------------------
    if user_text and user_text.strip().upper() == "BULK_START":
        handle_bulk_start_trigger(phone)
        return

    # ----------------------------------------------------------------
    # C. AWAITING_ALTERNATE_PHONE step  (Fix 5: state cleared after valid number)
    # ----------------------------------------------------------------
    if session.get("step") == "AWAITING_ALTERNATE_PHONE" and user_text:
        digits = re.sub(r"\D", "", user_text)
        if len(digits) >= 10:
            # Fix 5+7: _forward_to_alternate clears session — no further handler runs
            _forward_to_alternate(phone, digits[-10:])
        else:
            send_text(phone, "❌ Kripya valid 10-digit mobile number bhejein:")
        return   # <-- hard return; nothing else runs after this step

    # ----------------------------------------------------------------
    # D. All free-text routing — single entry point, one handler wins
    # Fix 6: Only ONE of the branches below can ever execute per message.
    # ----------------------------------------------------------------
    if user_text and not action_id and not session.get("step"):
        clean_text = user_text.upper().replace(" ", "")

        # ── Step 1: Detect vehicle plate number FIRST (Fix 1, Fix 3, Fix 4) ──
        found_vehicles = re.findall(r"[A-Z]{2}\d{1,2}[A-Z]{1,3}\d{4}", clean_text)

        # Multi-vehicle bulk reply — check API for each plate first
        if len(found_vehicles) > 1:
            _handle_bulk_vehicle_lookup(phone, found_vehicles, user_text)
            return  # done — no other handler

        # Single vehicle number present → always go to API lookup (Fix 3, Fix 4, Fix 7)
        if len(found_vehicles) == 1:
            extracted_v = found_vehicles[0]
            # Never treat a vehicle-number message as redirect or general issue
            _handle_single_vehicle_lookup(phone, extracted_v)
            return  # done — no other handler

        # ── Step 2: No vehicle number — check driver escalation ──
        if _check_driver_escalation(phone, user_text):
            return  # done

        # ── Step 3: Pre-filled structured ticket (Vehicle: X, City: Y …) ──
        parsed_data = parse_prefilled_ticket(user_text)
        if parsed_data:
            city = parsed_data["city"]
            city_valid = any(c.lower() in city.lower() for c in APPROVED_CITIES)
            if not city_valid:
                send_text(
                    phone,
                    f"⚠️ *{city}* abhi hamari service cities mein nahi hai.\n\n"
                    "Supported cities: " + ", ".join(APPROVED_CITIES),
                )
                return
            session.update({
                "vehicle":       parsed_data["vehicle"],
                "selected_city": parsed_data["city"],
                "selected_date": parsed_data["date"],
                "selected_slot": parsed_data["slot"],
                "driver_phone":  parsed_data["driver_phone"],
                "step":          None,
            })
            summary = (
                f"📋 *Service Ticket Details Confirm Karein:*\n\n"
                f"• *Vehicle:* {session['vehicle']}\n"
                f"• *Location:* {session['selected_city']}\n"
                f"• *Date:* {session['selected_date']}\n"
                f"• *Slot:* {session['selected_slot']}\n"
                f"• *Driver Contact:* {session['driver_phone']}"
            )
            payload = build_quick_reply(
                to_phone=phone,
                body_text=summary,
                buttons=[
                    ("TICKET_CONFIRM", "Confirm Ticket ✅"),
                    ("MENU_MAIN",      "Cancel Karein ❌"),
                ],
            )
            send_whatsapp_message(payload)
            return  # done

        # ── Step 4: Redirect intent (Fix 2) — ONLY when no vehicle number found ──
        if _is_redirect_intent(user_text):
            _handle_redirect(phone)
            return  # done

        # ── Step 5: Direct service keywords ──
        if any(kw in user_text.upper() for kw in ["SERVICE", "MECHANIC", "REPAIR"]):
            extracted_v = extract_or_default_vehicle(user_text)
            session["vehicle"] = extracted_v
            trigger_direct_service_flow(phone, extracted_v)
            return  # done

        # ── Step 6: Fallback — show standard status menu ──
        extracted_v = extract_or_default_vehicle(user_text)
        session["vehicle"] = extracted_v
        show_main_status_menu(phone, extracted_v)
        return  # done

    # ----------------------------------------------------------------
    # H. AWAITING_DRIVER_PHONE step
    # ----------------------------------------------------------------
    if session.get("step") == "AWAITING_DRIVER_PHONE" and user_text:
        digits = re.sub(r"\D", "", user_text)

        if len(digits) >= 10:
            # Valid phone number received — save and move forward
            session["driver_phone"] = digits[-10:]
            session["step"]         = None
            current_v = session.get("vehicle", "DL01XY9999")
            summary = (
                f"📋 *Service Ticket Details Confirm Karein:*\n\n"
                f"• *Vehicle:* {current_v}\n"
                f"• *Location:* {session.get('selected_city')}\n"
                f"• *Date:* {session.get('selected_date')}\n"
                f"• *Slot:* {session.get('selected_slot')}\n"
                f"• *Driver Contact:* {session.get('driver_phone')}"
            )
            payload = build_quick_reply(
                to_phone=phone,
                body_text=summary,
                buttons=[
                    ("TICKET_CONFIRM", "Confirm Ticket ✅"),
                    ("MENU_MAIN",      "Cancel Karein ❌"),
                ],
            )
            send_whatsapp_message(payload)

        elif _is_redirect_intent(user_text):
            # Pure refusal — ask for alternate contact
            # _is_redirect_intent already blocks vehicle-number messages
            _handle_redirect(phone)

        else:
            send_text(
                phone,
                "❌ Kripya 10 digits ka sahi mobile number type karein (e.g. 9876543210).\n"
                "_Agar driver ka number nahi pata, 'Don't know' ya 'Kisi aur ko bhejo' reply karein._",
            )
        return

    # ----------------------------------------------------------------
    # I. MENU_MAIN re-entry
    # ----------------------------------------------------------------
    if action_id == "MENU_MAIN":
        show_main_status_menu(phone, session.get("vehicle", "DL01XY9999"))
        return

    # ----------------------------------------------------------------
    # J. Non-service status flows (Workshop, Battery, Accident, Parked)
    # ----------------------------------------------------------------
    elif action_id in ["STATUS_WORKSHOP", "STATUS_BATTERY", "STATUS_ACCIDENT", "STATUS_PARKED"]:
        status_map = {
            "STATUS_WORKSHOP": "Workshop",
            "STATUS_BATTERY":  "Battery Removed",
            "STATUS_ACCIDENT": "Accident",
            "STATUS_PARKED":   "Long Time Parked",
        }
        session["current_status"] = status_map[action_id]

        prompt_text = {
            "Workshop":        "Gaadi workshop se kab tak wapas aayegi / GPS kab tak start hone ki ummeed hai?",
            "Battery Removed": "Battery wapas lagne ke baad GPS kab tak start hone ki ummeed hai?",
            "Accident":        "Repairing poori hone ke baad GPS kab tak start hone ki ummeed hai?",
            "Long Time Parked":"Gaadi ka movement / GPS kab tak start hone ki ummeed hai?",
        }[session["current_status"]]

        payload = build_quick_reply(
            phone,
            prompt_text,
            [
                ("EXP_TOMORROW", "Kal / Tomorrow"),
                ("EXP_2DAYS",    "2 Din Baad"),
                ("EXP_1WEEK",    "1 Hafte Me"),
            ],
        )
        send_whatsapp_message(payload)

    elif action_id and action_id.startswith("EXP_"):
        expected_date = action_id.replace("EXP_", "").title()
        status_name   = session.get("current_status", "Updated")
        current_v     = session.get("vehicle", "DL01XY9999")
        terminal_msg  = (
            f"✅ *{status_name} Status Save Ho Gaya*\n\n"
            f"• *Vehicle:* {current_v}\n"
            f"• *Status:* {status_name}\n"
            f"• *Expected GPS Date:* {expected_date}\n\n"
            f"Hum {expected_date} ko GPS signal dobara recheck karenge. "
            "Service ticket ki zarurat nahi hai. Thank you!"
        )
        send_text(phone, terminal_msg)
        del user_sessions[phone]

    # ----------------------------------------------------------------
    # K. Service ticket flows (Running / Standing)
    # ----------------------------------------------------------------
    elif action_id in ["STATUS_RUNNING", "STATUS_STANDING"]:
        trigger_direct_service_flow(phone, session.get("vehicle", "DL01XY9999"))

    elif action_id == "AVAIL_NO":
        payload = build_quick_reply(
            to_phone=phone,
            body_text="Gaadi kab tak available ho jayegi? Select karein:",
            buttons=[
                ("HOLD_TOMORROW", "Kal / Tomorrow"),
                ("HOLD_2DAYS",    "2 Din Baad"),
                ("HOLD_LATER",    "Baad Me"),
            ],
        )
        send_whatsapp_message(payload)

    elif action_id == "HOLD_LATER":
        send_text(
            phone,
            "⏳ *Request Hold Par Hai*\n\nAapki selected date par hum booking ke liye dobara remind karenge.",
        )
        del user_sessions[phone]

    elif action_id in ["HOLD_2DAYS", "HOLD_TOMORROW"]:
        days = 2 if action_id == "HOLD_2DAYS" else 1
        label = "(2 Din Baad)" if days == 2 else "(Kal)"
        date_str = (datetime.now() + timedelta(days=days)).strftime("%d %b %Y")
        session["selected_date"] = f"{date_str} {label}"
        city_rows = [{"id": f"CITY_{i}", "title": c} for i, c in enumerate(APPROVED_CITIES)]
        payload = build_list_menu(
            to_phone=phone,
            body_text=f"Visit Date: *{session['selected_date']}*\n\nKripya apni service city select karein:",
            button_text="Select City",
            sections=[{"title": "Search Approved Cities", "rows": city_rows[:10]}],
        )
        send_whatsapp_message(payload)

    elif action_id == "AVAIL_YES":
        city_rows = [{"id": f"CITY_{i}", "title": c} for i, c in enumerate(APPROVED_CITIES)]
        payload = build_list_menu(
            to_phone=phone,
            body_text="Kripya apni service city select karein:",
            button_text="Select City",
            sections=[{"title": "Search Approved Cities", "rows": city_rows[:10]}],
        )
        send_whatsapp_message(payload)

    elif action_id and action_id.startswith("CITY_"):
        city_index            = int(action_id.split("_")[1])
        session["selected_city"] = APPROVED_CITIES[city_index]

        # Feature 2: city is now confirmed valid (it came from our approved list)
        if session.get("selected_date"):
            send_dynamic_time_slots(phone, session["selected_date"])
        else:
            payload = build_quick_reply(
                to_phone=phone,
                body_text=f"Selected City: *{session['selected_city']}*\n\nTechnician visit ke liye preferred date chunein:",
                buttons=[
                    ("DATE_TODAY",    "Aaj / Today"),
                    ("DATE_TOMORROW", "Kal / Tomorrow"),
                    ("DATE_NEXT",     "2 Din Baad"),
                ],
            )
            send_whatsapp_message(payload)

    elif action_id in ["DATE_TODAY", "DATE_TOMORROW", "DATE_NEXT"]:
        date_map = {
            "DATE_TODAY":    "Aaj / Today",
            "DATE_TOMORROW": "Kal / Tomorrow",
            "DATE_NEXT":     (datetime.now() + timedelta(days=2)).strftime("%d %b %Y"),
        }
        session["selected_date"] = date_map[action_id]
        send_dynamic_time_slots(phone, session["selected_date"])

    elif action_id and action_id.startswith("SLOT_"):
        slot_obj = next((s for s in ALL_TIME_SLOTS if s["id"] == action_id), None)
        session["selected_slot"] = slot_obj["title"] if slot_obj else action_id.replace("SLOT_", "")
        session["step"] = "AWAITING_DRIVER_PHONE"
        send_text(
            phone,
            "📱 *Driver / Contact Person Phone Number*\n\n"
            "Technician visit ke time kis number par call karna hai?\n"
            "Kripya driver ka 10-digit mobile number type karein:\n\n"
            "_Agar driver ka number nahi pata, toh 'No' ya 'Don't know' reply karein._",
        )

    elif action_id == "TICKET_CONFIRM":
        current_v  = session.get("vehicle", "DL01XY9999")
        ticket_msg = (
            f"🎉 *Service Ticket Book Ho Gaya Hai!*\n\n"
            f"• *Ticket ID:* #GPS-89421\n"
            f"• *Vehicle:* {current_v}\n"
            f"• *City:* {session.get('selected_city')}\n"
            f"• *Date:* {session.get('selected_date', 'Kal')}\n"
            f"• *Slot:* {session.get('selected_slot')}\n"
            f"• *Driver Phone:* {session.get('driver_phone', 'N/A')}\n\n"
            "Humara technician aane se pehle driver ko issi number par call kar lega."
        )
        send_text(phone, ticket_msg)
        log_to_csv(
            customer_mobile=phone[-10:],
            vehicle_number=current_v,
            driver_name="N/A",
            driver_number=session.get("driver_phone", "N/A"),
            gps_last_time="N/A",
            status="Service Ticket Confirmed",
        )
        del user_sessions[phone]


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)