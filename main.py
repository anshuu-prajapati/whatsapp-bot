import os
import re
import requests
from typing import Optional
from datetime import datetime, timedelta
from dotenv import load_dotenv
from fastapi import FastAPI, Request, Response, Query

from bulk_processor import process_bulk_whatsapp_reply

load_dotenv()

# Meta WhatsApp Cloud API Credentials
META_WA_TOKEN = os.getenv("META_WA_TOKEN")
META_PHONE_NUMBER_ID = os.getenv("META_PHONE_NUMBER_ID")
WEBHOOK_VERIFY_TOKEN = os.getenv("WEBHOOK_VERIFY_TOKEN")

app = FastAPI(title="GPS Support WhatsApp Bot")

# In-Memory Session State (Use Redis in production)
user_sessions = {}

# Approved Cities for Service Visits
APPROVED_CITIES = [
    "Delhi NCR", "Jaipur", "Mumbai", "Ahmedabad", "Kolkata", 
    "Sonipat", "Pune", "Bhopal", "Indore", "Hyderabad", "Bangalore", "Ambala"
]

# Indian Vehicle Number Regex Pattern
VEHICLE_REGEX = r"^[A-Z]{2}\d{1,2}[A-Z]{1,3}\d{4}$"

# Hourly Time Slots from 9:00 AM to 7:00 PM
ALL_TIME_SLOTS = [
    {"id": "SLOT_9_10", "title": "09:00 AM - 10:00 AM", "start_hour": 9},
    {"id": "SLOT_10_11", "title": "10:00 AM - 11:00 AM", "start_hour": 10},
    {"id": "SLOT_11_12", "title": "11:00 AM - 12:00 PM", "start_hour": 11},
    {"id": "SLOT_12_1", "title": "12:00 PM - 01:00 PM", "start_hour": 12},
    {"id": "SLOT_1_2", "title": "01:00 PM - 02:00 PM", "start_hour": 13},
    {"id": "SLOT_2_3", "title": "02:00 PM - 03:00 PM", "start_hour": 14},
    {"id": "SLOT_3_4", "title": "03:00 PM - 04:00 PM", "start_hour": 15},
    {"id": "SLOT_4_5", "title": "04:00 PM - 05:00 PM", "start_hour": 16},
    {"id": "SLOT_5_6", "title": "05:00 PM - 06:00 PM", "start_hour": 17},
    {"id": "SLOT_6_7", "title": "06:00 PM - 07:00 PM", "start_hour": 18},
]

# =================================================================
# 1. HELPER FUNCTIONS FOR INTERACTIVE PAYLOADS & PARSING
# =================================================================

def send_whatsapp_message(payload: dict):
    """Sends payload to Meta WhatsApp Cloud API endpoint"""
    url = f"https://graph.facebook.com/v19.0/{META_PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {META_WA_TOKEN}",
        "Content-Type": "application/json"
    }
    response = requests.post(url, json=payload, headers=headers)
    return response.json()

def build_quick_reply(to_phone: str, body_text: str, buttons: list) -> dict:
    """Creates Quick Reply Buttons (Max 3 buttons allowed by WhatsApp)"""
    button_objects = [
        {
            "type": "reply",
            "reply": {"id": btn_id, "title": title[:20]}  # 20 char limit per button title
        }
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
            "action": {"buttons": button_objects}
        }
    }

def build_list_menu(to_phone: str, body_text: str, button_text: str, sections: list) -> dict:
    """Creates a Dropdown List Menu (Up to 10 options)"""
    return {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_phone,
        "type": "interactive",
        "interactive": {
            "type": "list",
            "body": {"text": body_text},
            "action": {
                "button": button_text[:20],
                "sections": sections
            }
        }
    }

def show_main_status_menu(to_phone: str, vehicle_no: str):
    """Displays single consolidated list menu containing ALL vehicle status options"""
    payload = build_list_menu(
        to_phone=to_phone,
        body_text=f"⚠️ *GPS Signal Warning*\n\nGaadi *{vehicle_no}* se GPS data nahi mil raha hai.\nKripya gaadi ka current status confirm karein:",
        button_text="Select Status",
        sections=[{
            "title": "Vehicle Operating Status",
            "rows": [
                {"id": "STATUS_RUNNING", "title": "🚛 Vehicle Running"},
                {"id": "STATUS_STANDING", "title": "🅿️ Standing (2 Days)"},
                {"id": "STATUS_WORKSHOP", "title": "🏢 Workshop"},
                {"id": "STATUS_BATTERY", "title": "🔋 Battery Removed"},
                {"id": "STATUS_ACCIDENT", "title": "🚗 Accident"},
                {"id": "STATUS_PARKED", "title": "🚫 Long Time Parked"}
            ]
        }]
    )
    send_whatsapp_message(payload)

def send_dynamic_time_slots(to_phone: str, selected_date_str: str):
    """Generates time slot options based on current time if 'Today' is selected"""
    current_hour = datetime.now().hour
    is_today = "Aaj" in selected_date_str or "Today" in selected_date_str

    available_slots = []
    for slot in ALL_TIME_SLOTS:
        # Filter out past slots if booking is for Today
        if is_today and slot["start_hour"] <= current_hour:
            continue
        available_slots.append({"id": slot["id"], "title": slot["title"]})

    if not available_slots:
        # Fallback if no slots remain for today
        payload = build_quick_reply(
            to_phone=to_phone,
            body_text="⚠️ Aaj ke liye sabhi time slots full ho chuke hain. Kripya Kal ka slot chunein:",
            buttons=[("DATE_TOMORROW", "Kal / Tomorrow")]
        )
        send_whatsapp_message(payload)
        return

    payload = build_list_menu(
        to_phone=to_phone,
        body_text="Apka preferred time slot kaun sa rahega?",
        button_text="Select Time Slot",
        sections=[{"title": "Available Slots", "rows": available_slots[:10]}]
    )
    send_whatsapp_message(payload)

def parse_prefilled_ticket(text: str) -> Optional[dict]:
    """Scrapes structured ticket data pasted directly in a WhatsApp text message."""
    clean_str = text.replace("*", "").strip()

    vehicle_match = re.search(r"Vehicle\s*:\s*([A-Za-z0-9]+)", clean_str, re.IGNORECASE)
    city_match = re.search(r"City\s*:\s*([A-Za-z0-9\s]+)", clean_str, re.IGNORECASE)
    slot_match = re.search(r"Slot\s*:\s*([A-Za-z0-9\s-]+)", clean_str, re.IGNORECASE)
    phone_match = re.search(r"(?:Driver\s*Phone|Phone|Mobile|Driver)\s*:\s*(\d{10})", clean_str, re.IGNORECASE)

    if vehicle_match and city_match:
        return {
            "vehicle": vehicle_match.group(1).strip().upper(),
            "city": city_match.group(1).strip(),
            "slot": slot_match.group(1).strip().title() if slot_match else "09:00 AM - 10:00 AM",
            "driver_phone": phone_match.group(1).strip() if phone_match else "N/A",
            "date": "Kal"
        }
    return None

# =================================================================
# 2. META WEBHOOK ENDPOINTS
# =================================================================

@app.get("/webhook")
@app.get("/webhook/")
async def verify_webhook(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
    hub_verify_token: str = Query(None, alias="hub.verify_token")
):
    if hub_mode == "subscribe" and hub_verify_token == WEBHOOK_VERIFY_TOKEN:
        return Response(content=hub_challenge, media_type="text/plain")
    return Response(status_code=403)

@app.post("/webhook")
@app.post("/webhook/")
async def handle_webhook(request: Request):
    data = await request.json()
    
    try:
        entry = data["entry"][0]["changes"][0]["value"]
        messages = entry.get("messages")
        
        if not messages:
            return {"status": "no message"}
            
        message = messages[0]
        from_phone = message["from"]
        
        selected_id = None
        user_text = None
        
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
# 3. ROUTER ENGINE
# =================================================================

def route_flowchart(
    phone: str,
    action_id: Optional[str] = None,
    user_text: Optional[str] = None,
):
    session = user_sessions[phone]

    # --- 1. BULK ALERT START TRIGGER (TEST COMMAND) ---
    if user_text and user_text.upper() == "BULK_START":
        bulk_alert_msg = (
            "⚠️ *GPS Signal Warning*\n\n"
            "Niche di gayi gaadiyo se GPS data nahi mil raha hai:\n\n"
            "• MH12AB1234\n"
            "• MH14CD5678\n"
            "• MH20EF9012\n"
            "• MH43GH3456\n"
            "• MH04JK7890\n"
            "• MH15LM2345\n"
            "• MH31NP6789\n"
            "• MH49QR1122\n"
            "• MH16ST4455\n"
            "• MH18UV9988\n\n"
            "Kripya sabhi gaadiyo ka current status ek sath reply karke batayein "
            "(jaise workshop, service location, ya date)."
        )
        send_whatsapp_message({
            "messaging_product": "whatsapp",
            "to": phone,
            "text": {"body": bulk_alert_msg},
        })
        return

    # --- 2. HANDLE PRE-FILLED SINGLE-VEHICLE DATA SCRAPING FIRST ---
    if user_text and not action_id:
        parsed_data = parse_prefilled_ticket(user_text)
        if parsed_data:
            session.update({
                "vehicle": parsed_data["vehicle"],
                "selected_city": parsed_data["city"],
                "selected_date": parsed_data["date"],
                "selected_slot": parsed_data["slot"],
                "driver_phone": parsed_data["driver_phone"],
                "step": None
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
                    ("MENU_MAIN", "Cancel Karein ❌"),
                ],
            )
            send_whatsapp_message(payload)
            return

    # --- 3. HANDLE GENERAL TEXT (INBOUND GREETINGS, SINGLE VEHICLE QUERIES, OR BULK) ---
    if user_text and not action_id and not session.get("step"):
        clean_text = user_text.upper().replace(" ", "")

        # Extract all vehicle numbers anywhere in text
        found_vehicles = re.findall(r"[A-Z]{2}\d{1,2}[A-Z]{1,3}\d{4}", clean_text)

        # Explicit "START" trigger
        if clean_text == "START":
            session["vehicle"] = session.get("vehicle", "DL01XY9999")
            show_main_status_menu(phone, session["vehicle"])
            return

        # Single vehicle detected -> Show consolidated status list
        if len(found_vehicles) == 1:
            extracted_v = found_vehicles[0]
            session["vehicle"] = extracted_v
            show_main_status_menu(phone, extracted_v)
            return

        # Multi-vehicle / Bulk replies -> Process via Bedrock/OpenAI LLM parser
        if len(found_vehicles) > 1 or len(re.findall(r"[A-Z]{2}\d{2}", clean_text)) > 1:
            summary_reply = process_bulk_whatsapp_reply(user_text)
            send_whatsapp_message({
                "messaging_product": "whatsapp",
                "to": phone,
                "text": {"body": summary_reply},
            })
            return

        # Plain inbound greeting ("Hi", "Hello", "Help"): Prompt for Vehicle Number
        session["step"] = "AWAITING_INBOUND_VEHICLE"
        ask_vehicle_msg = (
            "🙏 *GPS Support Desk Me Aapka Swagat Hai!*\n\n"
            "Kripya apni gaadi ka number message me type karke bhejein (e.g. *DL01XY9999*):"
        )
        send_whatsapp_message({
            "messaging_product": "whatsapp",
            "to": phone,
            "text": {"body": ask_vehicle_msg},
        })
        return

    # --- 4. CAPTURE VEHICLE NUMBER IF PREVIOUSLY PROMPTED ---
    if session.get("step") == "AWAITING_INBOUND_VEHICLE" and user_text:
        clean_text = user_text.upper().replace(" ", "")
        found_vehicles = re.findall(r"[A-Z]{2}\d{1,2}[A-Z]{1,3}\d{4}", clean_text)

        if found_vehicles or len(clean_text) >= 8:
            session["vehicle"] = found_vehicles[0] if found_vehicles else clean_text
            session["step"] = None  # Clear lock
            show_main_status_menu(phone, session["vehicle"])
            return
        else:
            send_whatsapp_message({
                "messaging_product": "whatsapp",
                "to": phone,
                "text": {"body": "❌ Kripya sahi vehicle number type karein (e.g. *DL01XY9999*):"},
            })
            return

    # --- 5. CAPTURE DRIVER PHONE NUMBER FOR SINGLE-VEHICLE TICKET ---
    if session.get("step") == "AWAITING_DRIVER_PHONE" and user_text:
        digits = re.sub(r"\D", "", user_text)
        if len(digits) >= 10:
            session["driver_phone"] = digits[-10:]
            session["step"] = None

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
                    ("MENU_MAIN", "Cancel Karein ❌"),
                ],
            )
            send_whatsapp_message(payload)
            return
        else:
            send_whatsapp_message({
                "messaging_product": "whatsapp",
                "to": phone,
                "text": {"body": "❌ Kripya 10 digits ka sahi mobile number type karein (e.g. 9876543210):"},
            })
            return

    # --- 6. MAIN MENU RE-ENTRY ---
    if action_id == "MENU_MAIN":
        current_v = session.get("vehicle", "DL01XY9999")
        show_main_status_menu(phone, current_v)
        return

    # --- 7. DIRECT NON-SERVICE FLOWS (Workshop, Battery, Accident, Long Parked) ---
    elif action_id in ["STATUS_WORKSHOP", "STATUS_BATTERY", "STATUS_ACCIDENT", "STATUS_PARKED"]:
        status_map = {
            "STATUS_WORKSHOP": "Workshop",
            "STATUS_BATTERY": "Battery Removed",
            "STATUS_ACCIDENT": "Accident",
            "STATUS_PARKED": "Long Time Parked",
        }
        session["current_status"] = status_map[action_id]

        prompt_text = {
            "Workshop": "Gaadi workshop se kab tak wapas aayegi / GPS kab tak start hone ki ummeed hai?",
            "Battery Removed": "Battery wapas lagne ke baad GPS kab tak start hone ki ummeed hai?",
            "Accident": "Repairing poori hone ke baad GPS kab tak start hone ki ummeed hai?",
            "Long Time Parked": "Gaadi ka movement / GPS kab tak start hone ki ummeed hai?",
        }[session["current_status"]]

        payload = build_quick_reply(
            phone,
            prompt_text,
            [
                ("EXP_TOMORROW", "Kal / Tomorrow"),
                ("EXP_2DAYS", "2 Din Baad"),
                ("EXP_1WEEK", "1 Hafte Me"),
            ],
        )
        send_whatsapp_message(payload)

    elif action_id.startswith("EXP_"):
        expected_date = action_id.replace("EXP_", "").title()
        status_name = session.get("current_status", "Updated")
        current_v = session.get("vehicle", "DL01XY9999")

        terminal_msg = (
            f"✅ *{status_name} Status Save Ho Gaya*\n\n"
            f"• *Vehicle:* {current_v}\n"
            f"• *Status:* {status_name}\n"
            f"• *Expected GPS Date:* {expected_date}\n\n"
            f"Hum {expected_date} ko GPS signal dobara recheck karenge. Service ticket ki zarurat nahi hai. Thank you!"
        )
        send_whatsapp_message({
            "messaging_product": "whatsapp",
            "to": phone,
            "text": {"body": terminal_msg},
        })
        del user_sessions[phone]

    # --- 8. SERVICE TICKET FLOWS (Vehicle Running & Standing) ---
    elif action_id in ["STATUS_RUNNING", "STATUS_STANDING"]:
        current_v = session.get("vehicle", "DL01XY9999")
        payload = build_quick_reply(
            to_phone=phone,
            body_text=f"Kya *{current_v}* abhi technician visit ke liye available hai?",
            buttons=[
                ("AVAIL_YES", "Haan, Available"),
                ("AVAIL_NO", "Abhi Nahi"),
            ],
        )
        send_whatsapp_message(payload)

    elif action_id == "AVAIL_NO":
        payload = build_quick_reply(
            to_phone=phone,
            body_text="Gaadi kab tak available ho jayegi? Select karein:",
            buttons=[
                ("HOLD_TOMORROW", "Kal / Tomorrow"),
                ("HOLD_2DAYS", "2 Din Baad"),
                ("HOLD_LATER", "Baad Me"),
            ],
        )
        send_whatsapp_message(payload)

    elif action_id == "HOLD_LATER":
        send_whatsapp_message({
            "messaging_product": "whatsapp",
            "to": phone,
            "text": {"body": "⏳ *Request Hold Par Hai*\n\nAapki selected date par hum booking ke liye dobara remind karenge."},
        })
        del user_sessions[phone]

    elif action_id == "HOLD_2DAYS":
        # Direct booking for 2 days later
        two_days_date = (datetime.now() + timedelta(days=2)).strftime("%d %b %Y")
        session["selected_date"] = f"{two_days_date} (2 Din Baad)"
        
        city_rows = [
            {"id": f"CITY_{idx}", "title": city}
            for idx, city in enumerate(APPROVED_CITIES)
        ]

        payload = build_list_menu(
            to_phone=phone,
            body_text=f"Visit Date: *{session['selected_date']}*\n\nKripya apni service city select karein:",
            button_text="Select City",
            sections=[{"title": "Approved Cities", "rows": city_rows[:10]}],
        )
        send_whatsapp_message(payload)

    elif action_id == "HOLD_TOMORROW":
        tomorrow_date = (datetime.now() + timedelta(days=1)).strftime("%d %b %Y")
        session["selected_date"] = f"{tomorrow_date} (Kal)"
        
        city_rows = [
            {"id": f"CITY_{idx}", "title": city}
            for idx, city in enumerate(APPROVED_CITIES)
        ]

        payload = build_list_menu(
            to_phone=phone,
            body_text=f"Visit Date: *{session['selected_date']}*\n\nKripya apni service city select karein:",
            button_text="Select City",
            sections=[{"title": "Approved Cities", "rows": city_rows[:10]}],
        )
        send_whatsapp_message(payload)

    elif action_id == "AVAIL_YES":
        city_rows = [
            {"id": f"CITY_{idx}", "title": city}
            for idx, city in enumerate(APPROVED_CITIES)
        ]

        payload = build_list_menu(
            to_phone=phone,
            body_text="Kripya apni service city select karein:",
            button_text="Select City",
            sections=[{"title": "Approved Cities", "rows": city_rows[:10]}],
        )
        send_whatsapp_message(payload)

    elif action_id.startswith("CITY_"):
        city_index = int(action_id.split("_")[1])
        session["selected_city"] = APPROVED_CITIES[city_index]

        # Skip date selection if date was pre-selected from 2 Din Baad / Kal
        if session.get("selected_date"):
            send_dynamic_time_slots(phone, session["selected_date"])
        else:
            payload = build_quick_reply(
                to_phone=phone,
                body_text=f"Selected City: *{session['selected_city']}*\n\nTechnician visit ke liye preferred date chunein:",
                buttons=[
                    ("DATE_TODAY", "Aaj / Today"),
                    ("DATE_TOMORROW", "Kal / Tomorrow"),
                    ("DATE_NEXT", "2 Din Baad"),
                ],
            )
            send_whatsapp_message(payload)

    elif action_id in ["DATE_TODAY", "DATE_TOMORROW", "DATE_NEXT"]:
        date_map = {
            "DATE_TODAY": "Aaj / Today",
            "DATE_TOMORROW": "Kal / Tomorrow",
            "DATE_NEXT": (datetime.now() + timedelta(days=2)).strftime("%d %b %Y")
        }
        session["selected_date"] = date_map[action_id]
        send_dynamic_time_slots(phone, session["selected_date"])

    elif action_id.startswith("SLOT_"):
        slot_obj = next((s for s in ALL_TIME_SLOTS if s["id"] == action_id), None)
        session["selected_slot"] = slot_obj["title"] if slot_obj else action_id.replace("SLOT_", "")
        session["step"] = "AWAITING_DRIVER_PHONE"

        ask_driver_msg = (
            "📱 *Driver / Contact Person Phone Number*\n\n"
            "Technician visit ke time kis number par call karna hai? Kripya driver ka 10-digit mobile number message me type karke bhejein:"
        )
        send_whatsapp_message({
            "messaging_product": "whatsapp",
            "to": phone,
            "text": {"body": ask_driver_msg},
        })

    elif action_id == "TICKET_CONFIRM":
        current_v = session.get("vehicle", "DL01XY9999")
        ticket_msg = (
            f"🎉 *Service Ticket Book Ho Gaya Hai!*\n\n"
            f"• *Ticket ID:* #GPS-89421\n"
            f"• *Vehicle:* {current_v}\n"
            f"• *City:* {session.get('selected_city')}\n"
            f"• *Date:* {session.get('selected_date', 'Kal')}\n"
            f"• *Slot:* {session.get('selected_slot')}\n"
            f"• *Driver Phone:* {session.get('driver_phone', 'N/A')}\n\n"
            f"Humara technician aane se pehle driver ko issi number par call kar lega."
        )
        send_whatsapp_message({
            "messaging_product": "whatsapp",
            "to": phone,
            "text": {"body": ticket_msg},
        })
        del user_sessions[phone]


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)