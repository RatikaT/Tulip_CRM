"""
Helper to create an Enrollment from a Lead.

Used wherever a lead becomes "Enrolled" — the lead-update endpoint, bulk upload,
and a one-time backfill — so an enrollment is ALWAYS created (not only when an
agent goes through the Confirm Enrollment modal).
"""
import logging
from typing import Optional

from app.models.lead import Lead
from app.models.enrollment import (
    Enrollment,
    ConnectStatus as EnrollmentConnectStatus,
    Trimester as EnrollmentTrimester,
)
from app.utils.enrollment_id import generate_enrollment_id
from app.database import get_database
from app.services.journey_service import build_journey_for_service

logger = logging.getLogger(__name__)


async def create_enrollment_from_lead(
    lead: Lead,
    created_by_id: str,
    created_by_name: str,
    skip_if_exists: bool = True,
) -> Optional[Enrollment]:
    """
    Create an Enrollment mirroring the lead's values. Returns the new enrollment,
    or None if one already exists for this lead (when skip_if_exists=True).
    """
    if skip_if_exists:
        existing = await Enrollment.find_one(
            Enrollment.linked_lead_id == lead.lead_id,
            Enrollment.is_deleted == False,
        )
        if existing:
            return None

    db = get_database()
    enrollment_id = await generate_enrollment_id(db)

    # The enrollment should stay with the agent who handled the lead, NOT whoever
    # happened to click "Enroll" (e.g. a super admin enrolling on the agent's behalf).
    owner_id = lead.assigned_to or created_by_id
    owner_name = lead.assigned_to_name or created_by_name

    # SPOC carries from the lead; if the lead never had one, default it to the
    # lead's agent so the SPOC and owner are the same person (not two strangers).
    spoc = lead.hclhc_spoc or lead.assigned_to_name

    trimester_value = None
    if lead.trimester:
        try:
            trimester_value = EnrollmentTrimester(lead.trimester)
        except ValueError:
            trimester_value = None

    enrollment = Enrollment(
        enrollment_id=enrollment_id,
        linked_lead_id=lead.lead_id,
        lead_source=lead.lead_source,          # carry the source over from the lead
        subscriber_name=lead.name,
        employee_id=lead.employee_id or "",
        phone_number=lead.phone_number,
        email=lead.email,
        uhid=lead.uhid,
        trimester=trimester_value,
        doctor_name=lead.doctor_name,
        service_enrolled=lead.service_requested,          # standardized: service flows lead -> enrollment
        package_name_enrolled=lead.package_requested,
        service_partner=lead.service_partner or None,
        partner_centre_selected=lead.provider_location,
        hclhc_spoc=spoc,
        connect_status=EnrollmentConnectStatus.CONNECTED,
        created_by=created_by_id,            # audit: who performed the enrollment
        created_by_name=created_by_name,
        assigned_to=owner_id,                # ownership: the lead's agent
        assigned_to_name=owner_name,
    )

    # Snapshot the service's care-journey template onto this enrollment.
    # Pass trimester so an Antenatal loop materializes immediately when set; with a
    # blank / "Not Conceived" trimester the engine builds only the non-recurring
    # steps (the loop is generated later when the agent sets a real trimester).
    trimester_ctx = lead.trimester if lead.trimester else None
    enrollment.journey = await build_journey_for_service(
        enrollment.service_enrolled,
        enrollment.created_at,
        ctx={"trimester": trimester_ctx} if trimester_ctx else None,
        do_not_contact=bool(getattr(lead, "do_not_contact", False)),
    )

    await enrollment.insert()
    logger.info(f"Created enrollment {enrollment_id} for lead {lead.lead_id}")
    return enrollment


def _coerce(v):
    return v.value if hasattr(v, "value") else v


async def reinstantiate_care_journey(enrollment) -> list:
    """
    Rebuild an enrollment's care journey from the (possibly reclassified) service
    template, using its trimester. Preserves done/skipped attribution for steps
    that still exist by step_id, and carries over ad-hoc steps. Used when the agent
    sets/changes the trimester or an admin reclassifies the record.
    """
    from datetime import datetime as _dt
    service = enrollment.journey_classification or enrollment.service_enrolled
    trimester = _coerce(enrollment.trimester)
    new_journey = await build_journey_for_service(
        service,
        enrollment.created_at or _dt.utcnow(),
        ctx={"trimester": trimester} if trimester else None,
        do_not_contact=bool(getattr(enrollment, "do_not_contact", False)),
    )
    old = enrollment.journey or []
    old_by_id = {s.get("step_id"): s for s in old}
    for s in new_journey:
        prev = old_by_id.get(s["step_id"])
        if prev and prev.get("status") in ("done", "skipped"):
            s["status"] = prev["status"]
            s["completed_date"] = prev.get("completed_date")
            s["completed_by"] = prev.get("completed_by")
            s["completed_by_name"] = prev.get("completed_by_name")
            for k in ("completed_via_call", "log"):
                if prev.get(k):
                    s[k] = prev[k]
            if prev.get("notes"):
                s["notes"] = prev.get("notes")
    # Carry over ad-hoc steps (not part of the template).
    new_journey.extend([s for s in old if s.get("is_adhoc")])
    return new_journey


async def trim_steps_after_delivery() -> int:
    """
    One-off clean-up (idempotent, run at startup): drop PENDING trimester-bound
    care steps planned after the expected delivery day (enrollment date + the
    trimester horizon). Older builds could push them past delivery. Done,
    skipped and ad-hoc steps are never touched. Returns enrollments changed.
    """
    from app.services.journey_service import (
        TRIMESTER_HORIZON_DAYS, delivery_day, get_template_for_service,
    )
    from app.utils.ist import ist_date

    horizon_ids: dict = {}   # service -> template step ids with a trimester horizon
    changed = 0
    enrollments = await Enrollment.find({
        "is_deleted": False,
        "journey_status": {"$ne": "stopped"},
        "trimester": {"$in": list(TRIMESTER_HORIZON_DAYS)},
        "journey.status": "pending",
    }).to_list()
    for e in enrollments:
        service = e.journey_classification or e.service_enrolled
        if service not in horizon_ids:
            tpl = await get_template_for_service(service)
            horizon_ids[service] = {st.step_id for st in (tpl.steps if tpl else []) if st.horizon == "trimester"}
        ids = horizon_ids[service]
        last_day = delivery_day(e.created_at, _coerce(e.trimester)) if e.created_at else None
        if not ids or not last_day:
            continue
        keep = [s for s in (e.journey or [])
                if not (s.get("status") == "pending" and s.get("template_step_id") in ids
                        and s.get("planned_date") and ist_date(s["planned_date"]) > last_day)]
        if len(keep) != len(e.journey or []):
            e.journey = keep
            await e.save()
            changed += 1
    return changed
