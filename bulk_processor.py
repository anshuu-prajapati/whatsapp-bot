import json
import os
import re
import traceback
from typing import List
from dotenv import load_dotenv
from json_repair import repair_json
from langchain_core.prompts import PromptTemplate
from langchain_openai import ChatOpenAI
from schemas import BulkVehicleExtraction

load_dotenv()

APPROVED_CITIES = [
    "delhi ncr", "jaipur", "mumbai", "ahmedabad", "kolkata", 
    "sonipat", "pune", "bhopal", "indore", "hyderabad", 
    "bangalore", "ambala", "nagpur", "udaipur"
]

api_key = os.getenv("BEDROCK_API_KEY") or os.getenv("OPENAI_API_KEY") or "dummy_key"

llm = ChatOpenAI(
    base_url="https://bedrock-mantle.eu-north-1.api.aws/v1",
    api_key=api_key,
    model="openai.gpt-oss-120b",
    temperature=0.0,
    max_tokens=2000,
    timeout=30,
    max_retries=2
)

format_instructions = """
You MUST output ONLY a JSON object formatted exactly as below:
{
  "vehicles": [
    {
      "vehicle_no": "MH12AB1234",
      "action_type": "TICKET" or "NON_SERVICE" or "OUT_OF_SCOPE",
      "status": "Workshop" or "Accident" or "Battery Removed" or "Long Parked" or null,
      "city": "Nagpur" or null,
      "date": "Kal" or null,
      "time_slot": "5 PM" or null,
      "driver_phone": "9876543210" or null,
      "notes": "details" or null
    }
  ]
}
"""

prompt = PromptTemplate(
    template="""You are an automated fleet management parser for GPS tracking support.

Analyze the customer's vehicle status update and extract every vehicle mentioned.

Classification Rules:
1. "action_type": "TICKET" for service bookings/technician visits at a location.
2. "action_type": "NON_SERVICE" for Workshop, Accident, Battery Removed, or Parked.
3. "action_type": "OUT_OF_SCOPE" for general mechanic, roadside assistance, or engine noise issues.

{format_instructions}

Customer Message:
"{user_raw_text}"
""",
    input_variables=["user_raw_text"],
    partial_variables={"format_instructions": format_instructions},
)

chain = prompt | llm


def clean_and_extract_json(text: str) -> dict:
    """Uses json_repair to parse malformed or markdown-wrapped JSON strings from LLMs."""
    # Print raw LLM response for debugging in terminal
    print(f"\n--- RAW LLM RESPONSE ---\n{text}\n------------------------\n")

    # 1. Strip markdown code fences if present
    cleaned = re.sub(r"```(?:json)?", "", text).strip()

    # 2. Extract JSON object substring using Regex
    json_match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if json_match:
        cleaned = json_match.group(0).strip()

    # 3. Use json_repair to parse and fix structural flaws
    repaired = repair_json(cleaned, return_objects=True)

    if isinstance(repaired, dict):
        return repaired
    elif isinstance(repaired, str) and repaired.strip():
        return json.loads(repaired)

    return {"vehicles": []}


def process_bulk_whatsapp_reply(user_raw_text: str) -> str:
    try:
        raw_response = chain.invoke({"user_raw_text": user_raw_text})
        raw_text = raw_response.content if hasattr(raw_response, "content") else str(raw_response)

        json_dict = clean_and_extract_json(raw_text)
        extracted = BulkVehicleExtraction(**json_dict)

    except Exception as e:
        print(f"[LLM Extraction Error]: {e}")
        traceback.print_exc()
        return "Maaf kijiye, hum aapka message samajh nahi paye. Kripya dobara try karein."

    if not extracted or not extracted.vehicles:
        return "Hum aapke message se gaadiyo ki detail process nahi kar paye. Kripya vehicle number ke saath message bhejein."

    booked_tickets = []
    saved_statuses = []
    rejected_locations = []
    out_of_scope = []

    for item in extracted.vehicles:
        v_no = item.vehicle_no.upper()

        if item.action_type == "TICKET":
            if item.city:
                is_valid_city = any(c in item.city.lower() for c in APPROVED_CITIES)
                if is_valid_city:
                    driver_info = f" | Driver: {item.driver_phone}" if item.driver_phone else ""
                    booked_tickets.append(
                        f"• *{v_no}*: {item.city.title()} | {item.date or 'Kal'} | {item.time_slot or 'Anytime'}{driver_info}"
                    )
                else:
                    rejected_locations.append(f"• *{v_no}*: {item.city.title()} (City not in service list)")
            else:
                rejected_locations.append(f"• *{v_no}*: Location missing")

        elif item.action_type == "NON_SERVICE":
            saved_statuses.append(f"• *{v_no}*: {item.status or 'Recorded'} (Recheck scheduled)")

        else:
            out_of_scope.append(f"• *{v_no}*: {item.notes or 'General Issue'} -> Forwarded to Support")

    response_msg = "✅ *Bulk Update Processed Successfully!*\n\n"

    if booked_tickets:
        response_msg += "🎫 *Service Tickets Created:*\n" + "\n".join(booked_tickets) + "\n\n"

    if saved_statuses:
        response_msg += "📝 *Statuses Recorded (No Visit Needed):*\n" + "\n".join(saved_statuses) + "\n\n"

    if rejected_locations:
        response_msg += "⚠️ *Location Issues (Action Required):*\n" + "\n".join(rejected_locations) + "\n\n"

    if out_of_scope:
        response_msg += "📞 *Forwarded to Customer Support:*\n" + "\n".join(out_of_scope) + "\n\n"

    response_msg += "Humari team jald hi aapse sampark karegi. Thank you!"
    return response_msg