"""Connection status values shared by session views."""

from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field


class SensorKind(StrEnum):
    """Sensor identities used by metric tiles and connection status."""

    HEART_RATE = "HR"
    SPEED = "Speed"
    CADENCE = "Cadence"
    POWER = "Power"
    DISTANCE = "Distance"

    def tooltip(self, *, connected: bool) -> str:
        """Return the connection tooltip for this sensor."""
        state = "connected" if connected else "not connected"
        return f"{self.value} sensor {state}"


class SensorStatus(BaseModel):
    """Describe which live measurement sources are currently connected."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    hr: bool = False
    speed: bool = False
    cadence: bool = False
    power: bool = False
    distance: bool = False
    batteries: dict[SensorKind, Annotated[int, Field(ge=0, le=100)]] = Field(default_factory=dict)

    def battery_for(self, kind: SensorKind) -> int | None:
        """Return a battery reading only while its measurement source is connected."""
        return self.batteries.get(kind) if self.is_connected(kind) else None

    def is_connected(self, kind: SensorKind) -> bool:
        """Return whether the sensor identified by ``kind`` is connected."""
        match kind:
            case SensorKind.HEART_RATE:
                return self.hr
            case SensorKind.SPEED:
                return self.speed
            case SensorKind.CADENCE:
                return self.cadence
            case SensorKind.POWER:
                return self.power
            case SensorKind.DISTANCE:
                return self.distance
