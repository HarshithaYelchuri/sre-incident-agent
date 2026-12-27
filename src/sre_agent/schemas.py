from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Alert(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    status: Literal["firing", "resolved"]
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    starts_at: datetime = Field(alias="startsAt")
    ends_at: datetime | None = Field(default=None, alias="endsAt")
    fingerprint: str = Field(min_length=1, max_length=256)

    @field_validator("starts_at", "ends_at")
    @classmethod
    def require_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.utcoffset() is None:
            raise ValueError("Alert timestamps must include a timezone")
        return value

    @field_validator("labels")
    @classmethod
    def validate_labels(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 50:
            raise ValueError("An alert may contain at most 50 labels")
        if any(len(key) > 128 or len(item) > 512 for key, item in value.items()):
            raise ValueError("Alert label keys and values are too long")
        return value

    @field_validator("annotations")
    @classmethod
    def validate_annotations(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 20:
            raise ValueError("An alert may contain at most 20 annotations")
        if any(len(key) > 128 or len(item) > 2000 for key, item in value.items()):
            raise ValueError("Alert annotation keys and values are too long")
        return value


class AlertmanagerWebhook(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    version: str = Field(min_length=1, max_length=32)
    group_key: str | None = Field(default=None, alias="groupKey", max_length=512)
    status: Literal["firing", "resolved"]
    alerts: list[Alert] = Field(min_length=1, max_length=100)


class AcceptedAlert(BaseModel):
    fingerprint: str
    incident_id: str
    status: Literal["firing", "resolved"]
    duplicate: bool


class IngestResponse(BaseModel):
    accepted: bool = True
    alerts: list[AcceptedAlert]

