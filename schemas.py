from typing import List, Literal, Optional
from pydantic import BaseModel, Field


class SingleVehicleEntry(BaseModel):
    vehicle_no: str = Field(description="Vehicle plate number e.g. MH12AB1234")
    action_type: Literal["TICKET", "NON_SERVICE", "OUT_OF_SCOPE", "UNKNOWN"] = Field(
        description="TICKET=technician visit, NON_SERVICE=workshop/accident/battery, OUT_OF_SCOPE=unrelated"
    )
    status: Optional[str] = Field(default=None)
    city:   Optional[str] = Field(default=None)
    date:   Optional[str] = Field(default=None)
    time_slot:    Optional[str] = Field(default=None)
    driver_phone: Optional[str] = Field(default=None)
    notes:        Optional[str] = Field(default=None)
    missing_fields: Optional[List[str]] = Field(
        default=None,
        description="Fields still needed for a TICKET: city, date, time_slot"
    )


class BulkVehicleExtraction(BaseModel):
    vehicles: List[SingleVehicleEntry]