import os
import requests
from fastapi import FastAPI, Request, Response, Query
from dotenv import load_dotenv
from ui_templates import build_quick_reply, build_list_menu

load_dotenv()

META_WA_TOKEN = os.getenv("META_WA_TOKEN")
META_PHONE_NUMBER_ID = os.getenv("META_PHONE_NUMBER_ID")
WEBHOOK_VERIFY_TOKEN = os.getenv("WEBHOOK_VERIFY_TOKEN")

app = FastAPI()

# Simple In-Memory Session State (Use Redis for production)
user_sessions = {}

# Approved Cities
APPROVED_CITIES = [
    "Delhi NCR", "Jaipur", "Mumbai", "Ahmedabad", "Kolkata", 
    "Sonipat", "Pune", "Bhopal", "Indore", "Hyderabad", "Bangalore", "Ambala"
]

def send_whatsapp_message(payload: dict):
    """Sends payload to WhatsApp Cloud API endpoint"""
    url = f"https://graph.facebook.com/v19.0/{META_PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {META_WA_TOKEN}",
        "Content-Type": "application/json"
    }
    response = requests.post(url, json=payload, headers=headers)
    return response.json()

# -------------------------------------------------------------
# 1. META WEBHOOK VERIFICATION (GET Endpoint)
# -------------------------------------------------------------
@app.get("/webhook")
async def verify_webhook(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
    hub_verify_token: str = Query(None, alias="hub.verify_token")
):
    if hub_mode == "subscribe" and hub_verify_token == WEBHOOK_VERIFY_TOKEN:
        return Response(content=hub_challenge, media_type="text/plain")
    return Response(status_code=403)

# -------------------------------------------------------------
# 2. WEBHOOK RECEIVER (POST Endpoint)
# -------------------------------------------------------------
@app.post("/webhook")
async def handle_webhook(request: Request):
    data = await request.json()
    
    try:
        entry = data["entry"][0]["changes"][0]["value"]
        messages = entry.get("messages")
        
        if not messages:
            return {"status": "no message"}
            
        message = messages[0]
        from_phone = message["from"]
        
        # User Button Selection Payload ID
        selected_id = None
        
        if message["type"] == "interactive":
            interactive = message["interactive"]
            if interactive["type"] == "button_reply":
                selected_id = interactive["button_reply"]["id"]
            elif interactive["type"] == "list_reply":
                selected_id = interactive["list_reply"]["id"]
                
        # Initialize session state if absent
        if from_phone not in user_sessions:
            user_sessions[from_phone] = {"step": "MAIN_MENU", "vehicle": "MH12AB1234"}

        # Route workflow based on selected button ID
        route_flowchart(from_phone, selected_id)

    except Exception as e:
        print(f"[Error Processing Webhook]: {e}")

    return {"status": "ok"}

# -------------------------------------------------------------
# 3. FLOWCHART ROUTER ENGINE
# -------------------------------------------------------------
def route_flowchart(phone: str, action_id: str):
    session = user_sessions[phone]

    # INITIAL ENTRYPOINT or MORE OPTIONS BACK
    if not action_id or action_id == "MENU_MAIN":
        session["step"] = "MAIN_MENU"
        payload = build_list_menu(
            to_phone=phone,
            body_text="⚠️ *GPS Signal Warning*\n\nWe are not receiving GPS data for vehicle *MH12AB1234*.\nPlease select current vehicle status:",
            button_text="Select Status",
            sections=[{
                "title": "Vehicle Status Options",
                "rows": [
                    {"id": "STATUS_WORKSHOP", "title": "🏢 Workshop"},
                    {"id": "STATUS_BATTERY", "title": "🔋 Battery Removed"},
                    {"id": "STATUS_ACCIDENT", "title": "🚗 Accident"},
                    {"id": "STATUS_MORE", "title": "➜ More Options"}
                ]
            }]
        )
        send_whatsapp_message(payload)

    # BRANCH: MORE OPTIONS
    elif action_id == "STATUS_MORE":
        payload = build_list_menu(
            to_phone=phone,
            body_text="Select operating status for *MH12AB1234*:",
            button_text="Choose Option",
            sections=[{
                "title": "Extended Status Options",
                "rows": [
                    {"id": "STATUS_RUNNING", "title": "🚛 Vehicle Running"},
                    {"id": "STATUS_STANDING", "title": "🅿️ Standing (2 Days)"},
                    {"id": "STATUS_PARKED", "title": "🚫 Long Time Parked"},
                    {"id": "MENU_MAIN", "title": "⬅️ Back Main Menu"}
                ]
            }]
        )
        send_whatsapp_message(payload)

    # ------------------- WORKSHOP FLOW -------------------
    elif action_id == "STATUS_WORKSHOP":
        payload = build_quick_reply(
            to_phone=phone,
            body_text="Has vehicle *MH12AB1234* been moved into a workshop?",
            buttons=[("WS_YES", "Yes"), ("MENU_MAIN", "No")]
        )
        send_whatsapp_message(payload)

    elif action_id == "WS_YES":
        payload = build_quick_reply(
            to_phone=phone,
            body_text="Select Workshop Entry Date:",
            buttons=[("WS_DATE_TODAY", "Today"), ("WS_DATE_YEST", "Yesterday"), ("WS_DATE_OTHER", "Earlier")]
        )
        send_whatsapp_message(payload)

    elif action_id in ["WS_DATE_TODAY", "WS_DATE_YEST", "WS_DATE_OTHER"]:
        payload = build_quick_reply(
            to_phone=phone,
            body_text="Is GPS expected to auto-resume after service?",
            buttons=[("WS_CONFIRM", "Yes"), ("WS_CONFIRM", "Not Sure")]
        )
        send_whatsapp_message(payload)

    elif action_id == "WS_CONFIRM":
        # Save to DB / Terminal Step
        send_whatsapp_message({
            "messaging_product": "whatsapp",
            "to": phone,
            "text": {"body": "✅ *Status Saved*\n\nVehicle: MH12AB1234\nStatus: Workshop\nNo Service Ticket generated. Rechecking later."}
        })
        del user_sessions[phone]

    # ------------------- RUNNING / STANDING FLOW -------------------
    elif action_id in ["STATUS_RUNNING", "STATUS_STANDING"]:
        payload = build_quick_reply(
            to_phone=phone,
            body_text="Is the vehicle available for a technician visit?",
            buttons=[("AVAIL_YES", "Yes, Available"), ("AVAIL_NO", "No, Not Available")]
        )
        send_whatsapp_message(payload)

    elif action_id == "AVAIL_NO":
        send_whatsapp_message({
            "messaging_product": "whatsapp",
            "to": phone,
            "text": {"body": "⏳ *Request On Hold*\n\nWe will re-attempt booking once the vehicle becomes available."}
        })
        del user_sessions[phone]

    elif action_id == "AVAIL_YES":
        city_rows = [{"id": f"CITY_{idx}", "title": city} for idx, city in enumerate(APPROVED_CITIES)]
        payload = build_list_menu(
            to_phone=phone,
            body_text="Please select your current service city:",
            button_text="Select City",
            sections=[{"title": "Approved Cities", "rows": city_rows[:10]}] # Meta list max limit 10
        )
        send_whatsapp_message(payload)

    elif action_id.startswith("CITY_"):
        city_index = int(action_id.split("_")[1])
        session["selected_city"] = APPROVED_CITIES[city_index]
        
        payload = build_quick_reply(
            to_phone=phone,
            body_text=f"Selected City: *{session['selected_city']}*\n\nSelect preferred service date:",
            buttons=[("DATE_TODAY", "Today"), ("DATE_TOMORROW", "Tomorrow"), ("DATE_NEXT", "In 2 Days")]
        )
        send_whatsapp_message(payload)

    elif action_id in ["DATE_TODAY", "DATE_TOMORROW", "DATE_NEXT"]:
        session["selected_date"] = action_id.replace("DATE_", "").title()
        
        payload = build_quick_reply(
            to_phone=phone,
            body_text="Select preferred time slot:",
            buttons=[("SLOT_MORNING", "Morning 🌅"), ("SLOT_AFTERNOON", "Afternoon ☀️"), ("SLOT_EVENING", "Evening 🌙")]
        )
        send_whatsapp_message(payload)

    elif action_id.startswith("SLOT_"):
        session["selected_slot"] = action_id.replace("SLOT_", "").title()
        
        summary = (
            f"📋 *Please Confirm Service Ticket Details:*\n\n"
            f"• *Vehicle:* MH12AB1234\n"
            f"• *Location:* {session.get('selected_city')}\n"
            f"• *Date:* {session.get('selected_date')}\n"
            f"• *Slot:* {session.get('selected_slot')}"
        )
        
        payload = build_quick_reply(
            to_phone=phone,
            body_text=summary,
            buttons=[("TICKET_CONFIRM", "Confirm Ticket ✅"), ("MENU_MAIN", "Cancel ❌")]
        )
        send_whatsapp_message(payload)

    elif action_id == "TICKET_CONFIRM":
        # Final Ticket Creation Step
        ticket_msg = (
            f"🎉 *Service Ticket Created Successfully!*\n\n"
            f"• *Ticket ID:* #GPS-89421\n"
            f"• *Vehicle:* MH12AB1234\n"
            f"• *City:* {session.get('selected_city')}\n"
            f"• *Slot:* {session.get('selected_slot')}\n\n"
            f"Our technician will reach out prior to arrival."
        )
        send_whatsapp_message({"messaging_product": "whatsapp", "to": phone, "text": {"body": ticket_msg}})
        del user_sessions[phone]

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)