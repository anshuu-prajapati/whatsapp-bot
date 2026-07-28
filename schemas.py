from typing import List, Literal, Optional
from pydantic import BaseModel, Field


class SingleVehicleEntry(BaseModel):
  vehicle_no: str = Field(
      description="Extracted vehicle plate number (e.g., MH12AB1234)"
  )
  action_type: Literal["TICKET", "NON_SERVICE", "OUT_OF_SCOPE", "UNKNOWN"] = (
      Field(
          description=(
              "TICKET for service booking, NON_SERVICE for"
              " workshop/accident/battery, OUT_OF_SCOPE for non-GPS queries"
              " like mechanic/roadside assistance"
          )
      )
  )
  status: Optional[str] = Field(
      default=None,
      description=(
          "Workshop, Accident, Battery Removed, Long Parked, Running, Standing"
      ),
  )
  city: Optional[str] = Field(
      default=None, description="Extracted city for visit (e.g., Nagpur, Jaipur)"
  )
  date: Optional[str] = Field(
      default=None, description="Requested date (e.g., Kal, Aaj, 2026-07-29)"
  )
  time_slot: Optional[str] = Field(
      default=None, description="Time or slot (e.g., 5 PM, Morning, Afternoon)"
  )
  driver_phone: Optional[str] = Field(
      default=None,
      description="Driver phone number if provided in the text input",
  )
  notes: Optional[str] = Field(
      default=None, description="Extra notes or specific requests"
  )


class BulkVehicleExtraction(BaseModel):
  vehicles: List[SingleVehicleEntry]