"""Shared helpers for alarm modules.

Nothing here is a registry or dispatch table — alarm modules import what
they need and no more. `Detection` is the value-type alarm modules yield;
subfiles (e.g. ``failure_rate.py``) are reusable PanDA-query helpers.

Snowflake rule (from the project dialog): each alarm is its own module
under ``swf_alarms/alarms/<name>.py`` that exposes ``detect(client, params)``.
If two alarms share code, they share it by importing the same helper —
not by being entries in a central registry.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def et(moment: datetime) -> str:
    """A time as an alarm states it. An event keeps the title and text of its
    first detection, so they give the date and time, never an age such as
    "5 days ago" (Torre Wenaus, 2026-12-21). A naive time is UTC."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(ET).strftime("%Y-%m-%d %H:%M ET")


@dataclass
class Detection:
    dedupe_key: str              # per-entity identifier, e.g. "task:35981"
    subject: str                 # short line for email subject + dashboard
    body_context: str            # detail text (appended to alarm config body)
    extra_data: dict = field(default_factory=dict)  # structured context
