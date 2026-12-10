"""Acuity Scheduling: fetch one appointment and decide whether images were bought at booking."""

from __future__ import annotations

from typing import Any

import httpx

from app.config import get_settings


class AcuityError(RuntimeError):
    pass


Appointment = dict[str, Any]


def get_appointment(appointment_id: str) -> Appointment | None:
    """The appointment, or None if Acuity says it doesn't exist. Raises AcuityError otherwise."""
    s = get_settings()
    if not s.acuity_user_id or not s.acuity_api_key:
        raise AcuityError("ACUITY_USER_ID / ACUITY_API_KEY are not set")

    try:
        resp = httpx.get(
            f"{s.acuity_base_url}/appointments/{appointment_id}",
            auth=(s.acuity_user_id, s.acuity_api_key),
            timeout=15.0,
        )
    except httpx.HTTPError as exc:
        raise AcuityError(f"Acuity request failed: {type(exc).__name__}") from exc

    if resp.status_code in (400, 404):
        return None
    if resp.status_code != 200:
        # Body is not included: it can echo patient data.
        raise AcuityError(f"Acuity returned HTTP {resp.status_code} for appointment {appointment_id}")

    data = resp.json()
    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, dict) or not data.get("id"):
        return None
    return data


def is_canceled(appt: Appointment) -> bool:
    return bool(appt.get("canceled"))


def booked_images_addon(appt: Appointment) -> bool:
    """Images add-on chosen at booking and paid (paid is the string "yes"), not canceled."""
    addon = str(get_settings().images_addon_id)
    addon_ids = {str(a) for a in (appt.get("addonIDs") or [])}
    return addon in addon_ids and str(appt.get("paid", "")).lower() == "yes" and not is_canceled(appt)
