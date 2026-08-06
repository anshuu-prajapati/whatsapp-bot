"""
bulk_processor.py
-----------------
LLM-powered parser for bulk vehicle status replies.
Uses AWS Bedrock Mantle (OpenAI-compatible endpoint) via LangChain.

Upgraded to:
  - Extract vehicle, status, city, date per reply block
  - Flag which vehicles have MISSING details
  - Return structured output for the bot to act on
"""

import json
import os
import re
import traceback
from typing import List, Optional

from dotenv import load_dotenv
from json_repair import repair_json
from langchain_core.prompts import PromptTemplate
from langchain_openai import ChatOpenAI
from schemas import BulkVehicleExtraction

load_dotenv()

api_key = os.getenv("BEDROCK_API_KEY") or os.getenv("OPENAI_API_KEY") or "dummy_key"

llm = ChatOpenAI(
    base_url="https://bedrock-mantle.eu-north-1.api.aws/v1",
    api_key=api_key,
    model="openai.gpt-oss-120b",
    temperature=0.0,
    max_tokens=3000,
    timeout=30,
    max_retries=2,
)

APPROVED_CITIES = [
    "delhi", "delhi ncr", "chennai", "jaipur", "mumbai", "ahmedabad", "kolkata",
    "sonipat", "pune", "bhopal", "indore", "hyderabad",
    "bangalore", "ambala", "nagpur", "udaipur", "guwahati",
]

FORMAT_INSTRUCTIONS = """
Output ONLY a valid JSON object:
{
  "vehicles": [
    {
      "vehicle_no": "MH12AB1234",
      "action_type": "TICKET" | "NON_SERVICE" | "OUT_OF_SCOPE",
      "status": "Workshop" | "Accident" | "Battery Removed" | "Long Parked" | "Running" | "Service Complete" | "Device Changed" | null,
      "city": "Nagpur" | null,
      "date": "Kal" | "2026-08-06" | null,
      "time_slot": "5 PM" | "Morning" | null,
      "driver_phone": "9876543210" | null,
      "notes": "extra details" | null,
      "missing_fields": ["city", "date"]   // list of fields still needed for TICKET action
    }
  ]
}

Rules:
- action_type = TICKET  → customer wants technician visit at a location
- action_type = NON_SERVICE → workshop / accident / battery / parked (no visit needed)
- action_type = OUT_OF_SCOPE → engine noise, roadside, unrelated
- missing_fields → for TICKET entries, list fields from [city, date, time_slot] that are absent
- If city is present but not in service list, still extract it; caller validates
"""

PROMPT = PromptTemplate(
    template="""You are a GPS fleet management assistant parsing customer status update messages.

Extract every vehicle mentioned with its status, location and date.

{format_instructions}

Customer message:
\"\"\"{user_raw_text}\"\"\"
""",
    input_variables=["user_raw_text"],
    partial_variables={"format_instructions": FORMAT_INSTRUCTIONS},
)

chain = PROMPT | llm


def _clean_json(text: str) -> dict:
    print(f"\n--- LLM RAW ---\n{text}\n---\n")
    cleaned = re.sub(r"```(?:json)?", "", text).strip()
    match   = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if match:
        cleaned = match.group(0)
    repaired = repair_json(cleaned, return_objects=True)
    if isinstance(repaired, dict):
        return repaired
    if isinstance(repaired, str) and repaired.strip():
        return json.loads(repaired)
    return {"vehicles": []}


def parse_bulk_reply(user_raw_text: str) -> Optional[BulkVehicleExtraction]:
    """
    Calls LLM and returns a BulkVehicleExtraction or None on failure.
    """
    try:
        raw      = chain.invoke({"user_raw_text": user_raw_text})
        raw_text = raw.content if hasattr(raw, "content") else str(raw)
        json_dict = _clean_json(raw_text)
        return BulkVehicleExtraction(**json_dict)
    except Exception as e:
        print(f"[parse_bulk_reply] Error: {e}")
        traceback.print_exc()
        return None


def summarise_bulk_reply(user_raw_text: str) -> str:
    """
    Legacy plain-text summary (kept for compatibility).
    """
    extracted = parse_bulk_reply(user_raw_text)
    if not extracted or not extracted.vehicles:
        return "Hum aapke message se gaadiyo ki detail process nahi kar paye. Kripya vehicle number ke saath message bhejein."

    booked, saved, rejected, oos = [], [], [], []
    for item in extracted.vehicles:
        v = item.vehicle_no.upper()
        if item.action_type == "TICKET":
            if item.city and any(c in item.city.lower() for c in APPROVED_CITIES):
                d = f" | {item.driver_phone}" if item.driver_phone else ""
                booked.append(f"• *{v}*: {item.city.title()} | {item.date or 'Kal'} | {item.time_slot or 'Anytime'}{d}")
            else:
                rejected.append(f"• *{v}*: {item.city or 'Location missing'}")
        elif item.action_type == "NON_SERVICE":
            saved.append(f"• *{v}*: {item.status or 'Recorded'}")
        else:
            oos.append(f"• *{v}*: {item.notes or 'General Issue'}")

    msg = "✅ *Bulk Update Processed!*\n\n"
    if booked:
        msg += "🎫 *Service Tickets:*\n" + "\n".join(booked) + "\n\n"
    if saved:
        msg += "📝 *Statuses Recorded:*\n" + "\n".join(saved) + "\n\n"
    if rejected:
        msg += "⚠️ *Location Issues:*\n" + "\n".join(rejected) + "\n\n"
    if oos:
        msg += "📞 *Forwarded to Support:*\n" + "\n".join(oos) + "\n\n"
    msg += "Humari team jald hi sampark karegi. Thank you!"
    return msg