"""
Enrollment Management Routes
"""
# Updated: Bug fixes for bulk upload
from fastapi import APIRouter, HTTPException, status, Depends, Query, UploadFile, File
from fastapi.responses import StreamingResponse
from typing import Optional, List, Tuple
from datetime import datetime, date, timedelta, timezone
import csv
import io
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from app.schemas.enrollment import (
    EnrollmentCreateRequest,
    EnrollmentUpdateRequest,
    EnrollmentResponse,
    EnrollmentListResponse,
    EnrollmentStatsResponse,
    FollowUpCreateRequest,
    BulkUploadResponse,
    AddServiceRequest,
)
from app.models.enrollment import Enrollment, ConnectStatus, ActionTaken
from app.models.lead import Trimester, ServicePartner, ServiceEnrolled, Lead, LeadStatus
from app.utils.lead_id import generate_lead_id
from app.models.audit_log import AuditLog, AuditAction
from app.models.enrollment_audit_log import EnrollmentAuditLog, EnrollmentAuditAction
from app.models.user import User
from app.middleware.auth_middleware import get_current_user, get_current_admin, get_current_super_admin
from app.utils.ist import now_ist, today_ist, ist_date, ist_day_start_utc, ist_range_utc
from app.database import get_database
from app.services.journey_service import build_journey_for_service
from app.services.enrollment_helpers import reinstantiate_care_journey
from app.models.journey_template import service_match_pattern
from app.models.journey_template import normalize_service, CARE_SERVICES
from app.utils.excel_export import (
    write_headers, write_row, finalize, summary_sheet, summary_kv, summary_section,
)
from app.utils.mis_helpers import care_rollups, parse_dt
from collections import Counter, defaultdict
from app.services.journey_ops import compute_care_triggers, stop_journey_steps
from app.services.journey_state import (
    ANTENATAL_INTEREST, CLOSED_OTHERS, CONVERTS, STATES as JOURNEY_STATES, is_converts, services as care_services, NEEDS_NOTE as JS_NEEDS_NOTE,
    allowed_states, apply_state, is_closed as js_is_closed, label as js_label,
    service_key, validate as js_validate, call_summary, CONNECTED, NOT_CONNECTED,
    CALL_OUTCOMES, NOT_CONNECTED_REASONS, CALL_BACK, DEFAULT_SERVICES,
)
from pydantic import BaseModel, Field
import logging
import math
import re
import uuid

logger = logging.getLogger(__name__)

router = APIRouter()


async def generate_enrollment_id() -> str:
    """Generate unique enrollment ID: ENR_DDMMYYYY_XXX (IST date)"""
    today = now_ist()
    date_str = today.strftime("%d%m%Y")
    prefix = f"ENR_{date_str}_"

    # Find the highest number for today using regex
    existing = await Enrollment.find(
        {"enrollment_id": {"$regex": f"^{prefix}"}}
    ).sort("-enrollment_id").first_or_none()

    if existing:
        # Extract the number part and increment
        try:
            last_num = int(existing.enrollment_id.split("_")[-1])
            new_num = last_num + 1
        except (ValueError, IndexError):
            new_num = 1
    else:
        new_num = 1

    return f"{prefix}{new_num:03d}"


def enrollment_to_response(enrollment: Enrollment) -> dict:
    """Convert Enrollment document to response dict"""
    return {
        "id": str(enrollment.id),
        "enrollment_id": enrollment.enrollment_id,
        "linked_lead_id": enrollment.linked_lead_id,
        "customer_group_id": getattr(enrollment, "customer_group_id", None),
        "lead_source": getattr(enrollment, "lead_source", None),

        # Timestamps
        "created_at": enrollment.created_at,
        "updated_at": enrollment.updated_at,

        # Billing Info
        "billed_date": enrollment.billed_date,
        "package_billed": enrollment.package_billed,

        # HCLH Details
        "hclhc_spoc": enrollment.hclhc_spoc,
        "hcl_facility": enrollment.hcl_facility,

        # User Details
        "uhid": enrollment.uhid,
        "subscriber_name": enrollment.subscriber_name,
        "dob": enrollment.dob,
        "employee_id": enrollment.employee_id,
        "name": enrollment.name,
        "phone_number": enrollment.phone_number,
        "email": enrollment.email,
        "address": enrollment.address,

        # Service Details
        "trimester": enrollment.trimester.value if enrollment.trimester else None,
        "service_enrolled": enrollment.service_enrolled if enrollment.service_enrolled else None,
        "package_name_enrolled": enrollment.package_name_enrolled,
        "doctor_name": enrollment.doctor_name,
        "service_partner": enrollment.service_partner if enrollment.service_partner else None,
        "partner_centre_selected": enrollment.partner_centre_selected,
        "partner_gynaecologist": enrollment.partner_gynaecologist,

        # Status
        "connect_status": enrollment.connect_status.value if enrollment.connect_status else None,
        "action_taken": enrollment.action_taken.value if enrollment.action_taken else None,

        # Follow-up Tracking
        "follow_up_date": enrollment.follow_up_date,
        "next_follow_up_date": enrollment.next_follow_up_date,
        "customer_feedback": enrollment.customer_feedback,
        "remarks": enrollment.remarks,

        # Follow-ups History
        "follow_ups": enrollment.follow_ups,

        # Care Journey (snapshot of the service's journey template)
        "journey": getattr(enrollment, "journey", []) or [],
        "journey_status": getattr(enrollment, "journey_status", "active"),
        "journey_stopped_reason": getattr(enrollment, "journey_stopped_reason", None),
        "journey_stopped_by_name": getattr(enrollment, "journey_stopped_by_name", None),
        "journey_stopped_at": getattr(enrollment, "journey_stopped_at", None),
        "paused_at": getattr(enrollment, "paused_at", None),
        "paused_by_name": getattr(enrollment, "paused_by_name", None),
        "pause_reason": getattr(enrollment, "pause_reason", None),
        "resume_on": getattr(enrollment, "resume_on", None),
        "journey_flag": getattr(enrollment, "journey_flag", None),
        "journey_flag_note": getattr(enrollment, "journey_flag_note", None),
        "journey_classification": getattr(enrollment, "journey_classification", None),
        "converted_to_lead_id": getattr(enrollment, "converted_to_lead_id", None),
        "journey_state": enrollment.journey_state,
        "journey_state_note": enrollment.journey_state_note,
        "journey_state_label": js_label(enrollment.journey_state, enrollment.journey_state_note),
        "journey_state_closed": js_is_closed(enrollment.journey_state),
        "journey_service_key": service_key(enrollment),   # which Journey Status list applies
        "journey_state_by_name": enrollment.journey_state_by_name,
        "journey_state_at": enrollment.journey_state_at,
        "journey_state_history": enrollment.journey_state_history or [],
        # No calls on closed / stopped / Do Not Contact customers.
        "call_locked": bool(js_is_closed(enrollment.journey_state) or enrollment.do_not_contact
                            or enrollment.journey_status == "stopped"),
        "do_not_contact": bool(getattr(enrollment, "do_not_contact", False)),
        "dnc_reason": getattr(enrollment, "dnc_reason", None),
        # Agent-facing trigger hints (spec 4e).
        "journey_triggers": compute_care_triggers(
            enrollment.service_enrolled, enrollment.trimester
        ),

        # Assignment
        "assigned_to": enrollment.assigned_to,
        "assigned_to_name": enrollment.assigned_to_name,
        "assigned_date": enrollment.assigned_date,
        "reassigned_to": enrollment.reassigned_to,
        "reassigned_to_name": enrollment.reassigned_to_name,
        "reassigned_date": enrollment.reassigned_date,

        # System
        "created_by": enrollment.created_by,
        "created_by_name": enrollment.created_by_name,
    }


# ---- Enrollment follow-up cards (same rules as the Daily SPOC Report) ----
def _enr_scope(current_user: dict) -> dict:
    """SPOCs: customers where they are the Nurture Buddy; admins: everyone."""
    q = {"is_deleted": False}
    if current_user.get("role") == "agent":
        q["hclhc_spoc"] = {"$regex": f"^{re.escape(current_user.get('full_name', ''))}$", "$options": "i"}
    return q


def stopped_or_dnc_query(current_user: dict) -> dict:
    """"Paused / Stopped / DNC" card: journey paused or stopped, or DNC set."""
    return {**_enr_scope(current_user),
            "$or": [{"do_not_contact": True}, {"journey_status": {"$in": ["stopped", "paused"]}}]}


async def enrollment_follow_ups_due(current_user: dict) -> Tuple[List[str], List[str]]:
    """("Follow-ups Today" card) customers due today - Next Follow-up Due today or
    a care step planned today - and customers overdue: Next Follow-up Due or a
    pending care step dated before today. Same rule as the table and the
    Follow-up Sheet (the date has passed). Counted once per customer (due wins).
    Paused, stopped / closed and DNC customers are left out.
    Returns (due_today_ids, overdue_ids)."""
    from app.utils.mis_helpers import parse_dt
    day_start, day_end = ist_range_utc(today_ist())
    await resume_due_pauses()
    enrs = await Enrollment.find({**_enr_scope(current_user), "do_not_contact": {"$ne": True},
                                  "journey_status": "active"}).to_list()

    def d(x):
        """Stored value -> naive UTC datetime."""
        v = parse_dt(x)
        if v is not None and v.tzinfo is not None:
            v = v.astimezone(timezone.utc).replace(tzinfo=None)
        return v

    due, overdue = [], []
    for e in enrs:
        dates = [d(e.next_follow_up_date)] + [d(s.get("planned_date")) for s in (e.journey or [])
                                              if s.get("status") == "pending"]
        dates = [x for x in dates if x]
        if any(day_start <= x < day_end for x in dates):
            due.append(e.enrollment_id)
        elif any(x < day_start for x in dates):
            overdue.append(e.enrollment_id)
    return due, overdue


async def _enr_due_ids(which: Optional[str], current_user: dict) -> Optional[List[str]]:
    if not which or which.lower() in ("false", "0"):
        return None
    due, overdue = await enrollment_follow_ups_due(current_user)
    return due if which == "today" else overdue if which == "overdue" else due + overdue


@router.get("/stats", response_model=EnrollmentStatsResponse)
async def get_enrollment_stats(
    current_user: dict = Depends(get_current_user)
):
    """Get enrollment statistics by partner and status"""
    # MongoDB stores all dates in UTC and the server (Render) runs in UTC,
    # so "today" must come from the shared IST helper, not date.today().
    # IST midnight = UTC previous day 18:30
    IST_OFFSET = timedelta(hours=5, minutes=30)

    today = today_ist()
    # IST midnight today (00:00:00 IST) = UTC yesterday 18:30:00
    today_start_ist = datetime.combine(today, datetime.min.time())
    today_start_utc = today_start_ist - IST_OFFSET

    # IST end of today (23:59:59 IST) = UTC today 18:29:59
    today_end_ist = datetime.combine(today, datetime.max.time())
    today_end_utc = today_end_ist - IST_OFFSET

    is_agent = current_user.get("role") == "agent"
    agent_name = current_user.get("full_name", "")
    db = get_database()
    await resume_due_pauses()

    logger.info(f"Fetching stats for user: {agent_name}, role: {current_user.get('role')}")
    logger.info(f"Today (IST): {today}, UTC range: {today_start_utc} to {today_end_utc}")

    # Base query - for agents, filter by hclhc_spoc (case-insensitive)
    if is_agent and agent_name:
        # Use case-insensitive regex match for hclhc_spoc
        base_query = {
            "is_deleted": False,
            "hclhc_spoc": {"$regex": f"^{re.escape(agent_name)}$", "$options": "i"}
        }
    else:
        base_query = {"is_deleted": False}

    # 1. Total count (for agents: total where they are HCLHC SPOC)
    total = await db.enrollments.count_documents(base_query)
    logger.info(f"Total enrollments for {agent_name}: {total}")

    # Agent-specific stats
    new_today = 0
    assigned_today = 0
    follow_up_today = 0

    if is_agent and agent_name:
        hclhc_filter = {"$regex": f"^{re.escape(agent_name)}$", "$options": "i"}

        # 2. New Enrollments Today - created today where she is HCLHC SPOC
        new_today = await db.enrollments.count_documents({
            "is_deleted": False,
            "hclhc_spoc": hclhc_filter,
            "created_at": {"$gte": today_start_utc, "$lte": today_end_utc}
        })

        # 3. Enrollments Assigned Today - where hclhc_spoc is this agent AND
        # (assigned_date OR reassigned_date is today) - irrespective of created date
        # "New / Assigned Today": created for them, assigned or reassigned today
        assigned_today = await db.enrollments.count_documents({
            "is_deleted": False,
            "hclhc_spoc": hclhc_filter,
            "$or": [
                {"created_at": {"$gte": today_start_utc, "$lte": today_end_utc}},
                {"assigned_date": {"$gte": today_start_utc, "$lte": today_end_utc}},
                {"reassigned_date": {"$gte": today_start_utc, "$lte": today_end_utc}}
            ]
        })


        logger.info(f"Agent stats - new_today: {new_today}, assigned_today: {assigned_today}, follow_up_today: {follow_up_today}")
    else:
        # Admin stats - new today is just created today
        new_today = await db.enrollments.count_documents({
            **base_query,
            "created_at": {"$gte": today_start_utc, "$lte": today_end_utc}
        })

    # Follow-ups Today (due today + overdue) and Stopped / DNC - every role
    due_ids, overdue_ids = await enrollment_follow_ups_due(current_user)
    follow_up_today = len(due_ids) + len(overdue_ids)
    stopped_or_dnc = await db.enrollments.count_documents(stopped_or_dnc_query(current_user))

    # By partner
    by_partner = {}
    for partner in ServicePartner:
        partner_query = {**base_query, "service_partner": partner.value}
        count = await db.enrollments.count_documents(partner_query)
        if count > 0:
            by_partner[partner.value] = count

    # By connect status
    by_status = {}
    for status_val in ConnectStatus:
        status_query = {**base_query, "connect_status": status_val.value}
        count = await db.enrollments.count_documents(status_query)
        if count > 0:
            by_status[status_val.value] = count

    return {
        "total": total,
        "new_today": new_today,
        "assigned_today": assigned_today,
        "follow_up_today": follow_up_today,
        "follow_up_due_today": len(due_ids),
        "follow_up_overdue": len(overdue_ids),
        "stopped_or_dnc": stopped_or_dnc,
        "by_partner": by_partner,
        "by_status": by_status
    }


@router.get("/bulk-upload/template")
async def get_bulk_upload_template(
    current_user: dict = Depends(get_current_user)
):
    """
    Download a CSV template for bulk enrollment upload
    """
    # Define template columns
    columns = [
        "name", "phone_number", "email", "uhid", "employee_id", "subscriber_name", "dob",
        "billed_date", "package_billed", "hclhc_spoc", "hcl_facility",
        "trimester", "service_enrolled", "package_name_enrolled",
        "service_partner", "partner_centre_selected", "partner_gynaecologist",
        "doctor_name", "address", "connect_status", "action_taken",
        "customer_feedback", "remarks", "next_follow_up_date"
    ]

    # Create CSV content
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(columns)
    # Add a sample row
    writer.writerow([
        "Jane Doe", "9876543210", "jane@example.com", "UHID002", "EMP002", "John Doe", "1990-01-15",
        "2026-01-15", "Premium Package", "Agent Name", "Delhi Facility",
        "Trimester 2", "Tulip Antenatal", "Premium",
        "Apollo Cradle", "Kondapur Center", "Dr. Gynae",
        "Dr. Smith", "123 Main St, Delhi", "Connected", "Appointment Booked",
        "Good feedback", "First call completed", "2026-02-15"
    ])

    output.seek(0)
    return StreamingResponse(
        io.BytesIO(output.getvalue().encode('utf-8-sig')),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=enrollments_bulk_upload_template.csv"}
    )


# Bulk-upload header aliases. The first entry is the current template header;
# the rest keep older files (and the snake_case template) working.
_EMPLOYEE_NAME_HEADERS = ("Employee Name", "Name", "name", "employee_name")
_SPOC_HEADERS = (
    "HCLH SPOC (Nurture Buddy)", "HCLH SPOC", "HCLHC SPOC", "Hclhc Spoc", "hclhc_spoc",
)
_NEXT_FOLLOW_UP_HEADERS = (
    "Next Follow-up Due", "Next Follow Up Date", "Next Follow-up Date", "next_follow_up_date",
)


def _upload_cell(row: dict, *headers: str) -> str:
    """First non-empty value among the given headers (exact match first, then
    case/whitespace-insensitive), stripped. Returns '' when none match."""
    for h in headers:
        v = row.get(h)
        if v and str(v).strip():
            return str(v).strip()
    norm = {" ".join(str(k).split()).lower(): v for k, v in row.items() if k}
    for h in headers:
        v = norm.get(" ".join(h.split()).lower())
        if v and str(v).strip():
            return str(v).strip()
    return ""


@router.post("/bulk-upload", response_model=BulkUploadResponse)
async def bulk_upload_enrollments(
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_admin)
):
    """Bulk upload enrollments from CSV file (Admin only)"""
    if not file.filename.endswith('.csv'):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only CSV files are supported"
        )

    errors = []
    created_count = 0
    total_rows = 0

    try:
        # Excel-exported CSVs are commonly cp1252/latin-1, not utf-8 —
        # try a few encodings before failing.
        contents = await file.read()
        decoded = None
        for enc in ('utf-8-sig', 'utf-8', 'cp1252', 'latin-1'):
            try:
                decoded = contents.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if decoded is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Could not decode file. Please save it as CSV UTF-8 from Excel."
            )
        reader = csv.DictReader(io.StringIO(decoded))

        for row_num, row in enumerate(reader, start=2):
            total_rows += 1
            try:
                # Optional field - Subscriber Name
                subscriber_name = row.get('Subscriber Name', row.get('subscriber_name', '')).strip() or None

                # At least one identifier required: Email, UHID, or Contact No.
                email = row.get('Email', row.get('email', '')).strip() or None
                uhid = row.get('UHID', row.get('uhid', '')).strip() or None
                phone = row.get('Contact No.', row.get('Phone Number', row.get('phone_number', ''))).strip() or None
                employee_id_val = row.get('EmployeeID', row.get('employee_id', '')).strip() or None

                if not email and not uhid and not phone:
                    errors.append({"row": row_num, "error": "At least one of Email, UHID, or Contact No. is required"})
                    continue

                # Validate phone number format if provided
                if phone:
                    if len(phone) != 10 or not phone.isdigit():
                        errors.append({"row": row_num, "error": f"Invalid Contact No.: {phone} (must be 10 digits)"})
                        continue
                    if phone[0] not in "6789":
                        errors.append({"row": row_num, "error": f"Invalid Contact No.: {phone} (must start with 6, 7, 8, or 9)"})
                        continue

                # Parse service partner
                partner_str = row.get('Service (Partner)', row.get('service_partner', '')).strip()
                service_partner = None
                if partner_str:
                    partner_map = {
                        'motherhood': ServicePartner.MOTHERHOOD,
                        'rainbow': ServicePartner.RAINBOW,
                        'fortis': ServicePartner.FORTIS,
                        'apollo cradle': ServicePartner.APOLLO_CRADLE,
                        'cloud 9': ServicePartner.CLOUD_9,
                        'hcl healthcare': ServicePartner.HCL_HEALTHCARE,
                        'mamily': ServicePartner.MAMILY,
                        'others': ServicePartner.OTHERS,
                    }
                    service_partner = partner_map.get(partner_str.lower(), ServicePartner.OTHERS)

                # Parse connect status
                status_str = row.get('Connect Status', row.get('connect_status', '')).strip()
                connect_status = None
                if status_str:
                    status_map = {
                        'connected': ConnectStatus.CONNECTED,
                        'no response': ConnectStatus.NO_RESPONSE,
                        'follow up required': ConnectStatus.FOLLOW_UP_REQUIRED,
                        'others': ConnectStatus.OTHERS,
                    }
                    connect_status = status_map.get(status_str.lower())

                # Parse action taken
                action_str = row.get('Action Taken', row.get('action_taken', '')).strip()
                action_taken = None
                if action_str:
                    action_map = {
                        'appointment booked': ActionTaken.APPOINTMENT_BOOKED,
                        'feedback taken': ActionTaken.FEEDBACK_TAKEN,
                        'no action required': ActionTaken.NO_ACTION_REQUIRED,
                        'liasoned with partner team': ActionTaken.LIASONED_WITH_PARTNER,
                    }
                    action_taken = action_map.get(action_str.lower())

                # Parse trimester
                trimester_str = row.get('Current Trimester', row.get('trimester', '')).strip()
                trimester = None
                if trimester_str:
                    trimester_map = {
                        'trimester 1': Trimester.TRIMESTER_1,
                        'trimester1': Trimester.TRIMESTER_1,
                        '1': Trimester.TRIMESTER_1,
                        'trimester 2': Trimester.TRIMESTER_2,
                        'trimester2': Trimester.TRIMESTER_2,
                        '2': Trimester.TRIMESTER_2,
                        'trimester 3': Trimester.TRIMESTER_3,
                        'trimester3': Trimester.TRIMESTER_3,
                        '3': Trimester.TRIMESTER_3,
                        'not conceived': Trimester.NOT_CONCEIVED,
                    }
                    trimester = trimester_map.get(trimester_str.lower())

                # Parse service enrolled
                service_enrolled_str = row.get('Service Enrolled', row.get('service_enrolled', '')).strip()
                service_enrolled = None
                if service_enrolled_str:
                    service_enrolled_map = {
                        'preconception': ServiceEnrolled.PRE_CONCEPTION,
                        'pre conception': ServiceEnrolled.PRE_CONCEPTION,
                        'pre-conception': ServiceEnrolled.PRE_CONCEPTION,
                        'antenatal': ServiceEnrolled.ANTENATAL,
                        'maternitywellness': ServiceEnrolled.MATERNITY_WELLNESS,
                        'maternity wellness': ServiceEnrolled.MATERNITY_WELLNESS,
                        'maternity-wellness': ServiceEnrolled.MATERNITY_WELLNESS,
                    }
                    service_enrolled = service_enrolled_map.get(service_enrolled_str.lower())

                # Get package name enrolled
                package_name_enrolled = row.get('Package Name Enrolled', row.get('package_name_enrolled', '')).strip() or None

                # Parse dates
                billed_date = None
                billed_str = row.get('Billed Date', row.get('billed_date', '')).strip()
                if billed_str:
                    try:
                        for fmt in ['%d/%m/%Y', '%Y-%m-%d', '%d-%m-%Y']:
                            try:
                                billed_date = datetime.strptime(billed_str, fmt).date()
                                break
                            except ValueError:
                                continue
                    except:
                        pass

                dob = None
                dob_str = row.get('DOB', row.get('dob', '')).strip()
                if dob_str:
                    try:
                        for fmt in ['%d/%m/%Y', '%Y-%m-%d', '%d-%m-%Y']:
                            try:
                                dob = datetime.strptime(dob_str, fmt).date()
                                break
                            except ValueError:
                                continue
                    except:
                        pass

                # The legacy "Follow Up Date" / follow_up_date column is no longer
                # used for enrollments; if an old file still has it, it's ignored.
                next_follow_up_date = None
                next_follow_str = _upload_cell(row, *_NEXT_FOLLOW_UP_HEADERS)
                if next_follow_str:
                    try:
                        for fmt in ['%d/%m/%Y', '%Y-%m-%d', '%d-%m-%Y']:
                            try:
                                next_follow_up_date = datetime.strptime(next_follow_str, fmt)
                                break
                            except ValueError:
                                continue
                    except:
                        pass

                # Create enrollment
                enrollment = Enrollment(
                    enrollment_id=await generate_enrollment_id(),
                    subscriber_name=subscriber_name,
                    employee_id=employee_id_val,
                    phone_number=phone,
                    email=email,
                    billed_date=billed_date,
                    package_billed=row.get('Package Billed', row.get('package_billed', '')).strip() or None,
                    hclhc_spoc=_upload_cell(row, *_SPOC_HEADERS) or None,
                    hcl_facility=row.get('HCL Facility', row.get('hcl_facility', '')).strip() or None,
                    uhid=uhid,
                    dob=dob,
                    name=_upload_cell(row, *_EMPLOYEE_NAME_HEADERS) or None,
                    address=row.get('Address', row.get('address', '')).strip() or None,
                    trimester=trimester,
                    service_enrolled=service_enrolled,
                    package_name_enrolled=package_name_enrolled,
                    doctor_name=row.get('Doctor Name', row.get('doctor_name', '')).strip() or None,
                    service_partner=service_partner,
                    partner_centre_selected=row.get('Partner Centre Selected', row.get('partner_centre_selected', '')).strip() or None,
                    partner_gynaecologist=row.get('Partner Gynaecologist', row.get('partner_gynaecologist', '')).strip() or None,
                    connect_status=connect_status,
                    action_taken=action_taken,
                    next_follow_up_date=next_follow_up_date,
                    customer_feedback=row.get('Customer Feedback', row.get('customer_feedback', '')).strip() or None,
                    remarks=row.get('Remarks', row.get('remarks', '')).strip() or None,
                    created_by=current_user["user_id"],
                    created_by_name=current_user.get("full_name", current_user["email"]),
                    assigned_to=current_user["user_id"],
                    assigned_to_name=current_user.get("full_name", current_user["email"]),
                )
                await enrollment.insert()
                created_count += 1

            except Exception as e:
                logger.error(f"Row {row_num} bulk upload error: {type(e).__name__}: {str(e)}")
                errors.append({"row": row_num, "error": str(e)})

        logger.info(f"Bulk upload by {current_user['email']}: {created_count}/{total_rows} created")

        return {
            "success": True,
            "message": f"Processed {total_rows} rows. Created {created_count} enrollments. {len(errors)} errors.",
            "total_rows": total_rows,
            "created": created_count,
            "errors": errors
        }

    except Exception as e:
        logger.error(f"Bulk upload error: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Failed to process file: {str(e)}"
        )


@router.get("/export/excel")
async def export_enrollments_excel(
    start_date: Optional[str] = Query(None, description="Start date (YYYY-MM-DD), inclusive, IST"),
    end_date: Optional[str] = Query(None, description="End date (YYYY-MM-DD), inclusive, IST"),
    search: Optional[str] = None,
    connect_status: Optional[List[str]] = Query(None),
    action_taken: Optional[List[str]] = Query(None),
    service_partner: Optional[List[str]] = Query(None),
    service_enrolled: Optional[List[str]] = Query(None),
    package: Optional[str] = None,
    uhid: Optional[List[str]] = Query(None),
    hclhc_spoc: Optional[str] = None,
    created_date_from: Optional[str] = None,
    created_date_to: Optional[str] = None,
    next_follow_up_date: Optional[str] = None,
    assigned_today: Optional[bool] = None,
    my_role: Optional[str] = None,
    follow_ups_due: Optional[str] = None,
    stopped_or_dnc: Optional[bool] = None,
    journey_state: Optional[List[str]] = Query(None),
    antenatal_pending: Optional[bool] = None,
    no_service: Optional[bool] = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Enrollments MIS export: Summary (+ Agent x Service matrix), Enrollments (with
    care roll-ups), Care Journey (per step), Follow-ups. Exports exactly the list
    the user is looking at (same filters, search and visibility as the page).
    start_date / end_date (created, IST) are kept for older links.
    """
    IST_OFFSET = timedelta(hours=5, minutes=30)
    today = (datetime.utcnow() + IST_OFFSET).date()
    for d in (start_date, end_date, created_date_from, created_date_to):
        if d:
            try:
                datetime.strptime(d, "%Y-%m-%d")
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid date (expected YYYY-MM-DD)")
    query = build_enrollment_list_query(
        search=search,
        connect_status=connect_status,
        action_taken=action_taken,
        service_partner=service_partner,
        service_enrolled=service_enrolled,
        package=package,
        uhid=uhid,
        hclhc_spoc=hclhc_spoc,
        created_date_from=created_date_from or start_date,
        created_date_to=created_date_to or end_date,
        next_follow_up_date=next_follow_up_date,
        assigned_today=assigned_today,
        my_role=my_role,
        current_user=current_user,
        enrollment_ids=await _enr_due_ids(follow_ups_due, current_user),
        stopped_or_dnc=stopped_or_dnc,
        journey_state=journey_state,
        antenatal_pending=antenatal_pending,
        no_service=no_service,
    )

    enrollments = await Enrollment.find(query).sort("-created_at").to_list()

    # Last Activity: the latest thing anyone did on the record - a follow-up
    # logged, any edit (audit log), a care step done / skipped / rescheduled,
    # journey paused / stopped, or DNC set. Blank if nothing yet.
    from app.utils.mis_helpers import parse_dt as _pdt
    last_activity: dict = {}

    def _bump(eid, when):
        d = _pdt(when)
        if d is not None:
            d = d.replace(tzinfo=None) if d.tzinfo is None else d.astimezone(timezone.utc).replace(tzinfo=None)
            if eid not in last_activity or d > last_activity[eid]:
                last_activity[eid] = d

    if enrollments:
        ids = [e.enrollment_id for e in enrollments]
        pipeline = [{"$match": {"enrollment_id": {"$in": ids}, "action": {"$ne": "created"}}},
                    {"$group": {"_id": "$enrollment_id", "last": {"$max": "$timestamp"}}}]
        async for row_ in get_database().enrollment_audit_logs.aggregate(pipeline):
            _bump(row_["_id"], row_["last"])
        for e in enrollments:
            for fu in e.follow_ups or []:
                _bump(e.enrollment_id, fu.get("created_at"))
            for st in e.journey or []:
                _bump(e.enrollment_id, st.get("completed_date"))
                for lg in st.get("log") or []:
                    _bump(e.enrollment_id, lg.get("at"))
            for t in (e.journey_stopped_at, e.dnc_at, getattr(e, "paused_at", None)):
                _bump(e.enrollment_id, t)

    def _v(x):
        return x.value if hasattr(x, "value") else x

    # Pre-compute care roll-ups + aggregates.
    rollups = {e.enrollment_id: care_rollups(e, today) for e in enrollments}
    due_today = 0
    overdue_total = 0
    for e in enrollments:
        if getattr(e, "journey_status", "active") != "active":
            continue
        for s in (e.journey or []):
            if s.get("status") == "pending":
                d = parse_dt(s.get("planned_date"))
                if d:
                    if ist_date(d) == today:
                        due_today += 1
                    elif ist_date(d) < today:
                        overdue_total += 1

    wb = Workbook()
    wb.remove(wb.active)

    # ===== Summary =====
    sm = summary_sheet(wb, "Enrollments MIS - Summary")
    summary_kv(sm, "Date range (IST)", f"{start_date or 'All'}  to  {end_date or 'All'}")
    summary_kv(sm, "Total enrollments", len(enrollments))
    summary_kv(sm, "Care steps due today", due_today)
    summary_kv(sm, "Care steps overdue", overdue_total)
    summary_kv(sm, "Generated by", current_user.get("full_name") or current_user.get("email"))
    summary_kv(sm, "Generated at", datetime.utcnow() + IST_OFFSET, dt=True)
    by_service = Counter(_v(e.service_enrolled) or "-" for e in enrollments)
    by_spoc = Counter(e.hclhc_spoc or "Unassigned" for e in enrollments)
    by_connect = Counter(_v(e.connect_status) or "-" for e in enrollments)
    summary_section(sm, "By Service Enrolled", sorted(by_service.items(), key=lambda x: -x[1]))
    summary_section(sm, "By HCLH SPOC (Nurture Buddy)", sorted(by_spoc.items(), key=lambda x: -x[1]))
    summary_section(sm, "By Connect Status", sorted(by_connect.items(), key=lambda x: -x[1]))
    by_state = Counter(e.journey_state or "Not set" for e in enrollments)
    summary_section(sm, "By Journey Status", sorted(by_state.items(), key=lambda x: -x[1]))

    # Agent x Service matrix (rows = SPOC, cols = the 3 standard services).
    svc_cols = care_services()
    matrix = defaultdict(lambda: {s: 0 for s in svc_cols})
    for e in enrollments:
        svc = service_key(e.service_enrolled)
        if svc in svc_cols:
            matrix[e.hclhc_spoc or "Unassigned"][svc] += 1
    mr = getattr(sm, "_next", 3) + 1
    hc = sm.cell(row=mr, column=1, value="Agent x Service matrix")
    from app.utils.excel_export import HEADER_FONT as _HF, HEADER_FILL as _HFill, LABEL_FONT as _LF
    hc.font = _HF; hc.fill = _HFill
    mr += 1
    sm.cell(row=mr, column=1, value="HCLH SPOC (Nurture Buddy)").font = _LF
    for ci, svc in enumerate(svc_cols, 2):
        sm.cell(row=mr, column=ci, value=svc).font = _LF
    mr += 1
    for spoc in sorted(matrix.keys()):
        sm.cell(row=mr, column=1, value=spoc)
        for ci, svc in enumerate(svc_cols, 2):
            sm.cell(row=mr, column=ci, value=matrix[spoc][svc])
        mr += 1
    finalize(sm, cap=44)

    # ===== Enrollments =====
    ws = wb.create_sheet("Enrollments")
    headers = [
        "Enrollment ID", "Linked Lead", "Source", "Subscriber Name", "Employee Name",
        "EmployeeID", "Contact No.", "Email", "UHID",
        "Service Enrolled", "Package Name Enrolled", "Package Billed", "Current Trimester",
        "HCLH SPOC (Nurture Buddy)", "Service (Partner)", "Partner Centre Selected", "Partner Gynaecologist",
        "Doctor Name", "HCL Facility", "Connect Status", "Action Taken",
        "Care Progress", "Next Care Step", "Next Due", "Last Completed Step",
        "Last Completed On", "Care Overdue",
        "Billed Date", "Next Follow-up Due",
        "Customer Feedback", "Remarks", "Assigned To", "DOB", "Address", "Created At",
        "Last Activity", "Journey Status", "Last Call Result",
    ]
    write_headers(ws, headers)
    for r, e in enumerate(enrollments, 2):
        ru = rollups[e.enrollment_id]
        row = [
            e.enrollment_id, e.linked_lead_id, getattr(e, "lead_source", None),
            e.subscriber_name, e.name, e.employee_id, e.phone_number, e.email, e.uhid,
            _v(e.service_enrolled), e.package_name_enrolled, e.package_billed, _v(e.trimester),
            e.hclhc_spoc, _v(e.service_partner), e.partner_centre_selected, e.partner_gynaecologist,
            e.doctor_name, e.hcl_facility, _v(e.connect_status), _v(e.action_taken),
            ru["progress"], ru["next_step"], ru["next_due"], ru["last_step"],
            ru["last_on"], ru["overdue"],
            e.billed_date, e.next_follow_up_date,
            e.customer_feedback, e.remarks, e.assigned_to_name, e.dob, e.address, e.created_at,
        ]
        row.append(last_activity.get(e.enrollment_id))
        row.append(js_label(e.journey_state, e.journey_state_note))
        row.append(call_summary(e.follow_ups[-1]) if e.follow_ups else None)
        write_row(ws, r, row, dt_cols={29, 35, 36}, date_cols={24, 26, 28, 33})
    finalize(ws)

    # ===== Care Journey (one row per step) =====
    ws_j = wb.create_sheet("Care Journey")
    write_headers(ws_j, ["Enrollment ID", "Name", "Step", "Type", "Planned Date",
                         "Status", "Completed Date", "Completed By", "Remarks"])
    jr = 2
    for e in sorted(enrollments, key=lambda x: x.enrollment_id or ""):
        steps = sorted((e.journey or []), key=lambda s: s.get("order", 0))
        for s in steps:
            st = s.get("status")
            pd = parse_dt(s.get("planned_date"))
            display = st.title() if st else ""
            if st == "pending" and pd and ist_date(pd) < today:
                display = "Overdue"
            write_row(ws_j, jr, [
                e.enrollment_id, e.subscriber_name or e.name, s.get("name"), s.get("step_type"),
                pd, display, parse_dt(s.get("completed_date")), s.get("completed_by_name"), s.get("notes"),
            ], date_cols={5, 7})
            jr += 1
    finalize(ws_j)

    # ===== Follow-ups =====
    ws_f = wb.create_sheet("Follow-ups")
    write_headers(ws_f, ["Enrollment ID", "Subscriber Name", "Follow-up #", "Date",
                         "Connect Status", "Action Taken", "Feedback", "Remarks", "Created By",
                         "Call Result", "Next Date", "Care Step Completed"])
    fr = 2
    for e in enrollments:
        for fu in (e.follow_ups or []):
            write_row(ws_f, fr, [
                e.enrollment_id, e.subscriber_name or e.name, fu.get("follow_up_number"),
                parse_dt(fu.get("date") or fu.get("created_at")),
                fu.get("connect_status"), fu.get("action_taken"), fu.get("feedback"),
                fu.get("remarks"), fu.get("created_by_name"),
                call_summary(fu), parse_dt(fu.get("next_follow_up_date")), fu.get("step_name"),
            ], dt_cols={4, 11})
            fr += 1
    finalize(ws_f, cap=60)

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    filename = f"enrollments_mis_{now_ist().strftime('%Y%m%d_%H%M%S')}.xlsx"
    logger.info(f"Enrollments MIS export by {current_user['email']}: {len(enrollments)} enrollments")
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


def build_enrollment_list_query(
    search: Optional[str] = None,
    connect_status: Optional[List[str]] = None,
    action_taken: Optional[List[str]] = None,
    service_partner: Optional[List[str]] = None,
    service_enrolled: Optional[List[str]] = None,
    package: Optional[str] = None,
    uhid: Optional[List[str]] = None,
    hclhc_spoc: Optional[str] = None,
    created_date_from: Optional[str] = None,
    created_date_to: Optional[str] = None,
    next_follow_up_date: Optional[str] = None,
    assigned_today: Optional[bool] = None,
    my_role: Optional[str] = None,
    current_user: dict = None,
    enrollment_ids: Optional[List[str]] = None,
    stopped_or_dnc: Optional[bool] = None,
    journey_state: Optional[List[str]] = None,
    antenatal_pending: Optional[bool] = None,
    no_service: Optional[bool] = None,
) -> dict:
    """The Enrollments page filters as one Mongo query (agent visibility, filters,
    search, quick filters). Shared by the list and the MIS export."""
    query = {"is_deleted": False}

    # Visibility for agents: an enrollment shows on their page if they are the
    # current follow-up SPOC OR they are the agent who enrolled it (monitor view).
    # `my_role` lets the agent split the two:
    #   'following_up' = mine to act on (I'm the SPOC)
    #   'enrolled'     = I enrolled it but someone else now follows up (read-only)
    agent_or = None
    if current_user.get("role") == "agent":
        user_name = current_user.get("full_name", "")
        user_id = current_user["user_id"]
        spoc_regex = {"$regex": f"^{re.escape(user_name)}$", "$options": "i"}
        spoc_match = {"hclhc_spoc": spoc_regex}
        enrolled_monitor = {"$and": [
            {"created_by": user_id},
            {"hclhc_spoc": {"$not": spoc_regex}},
        ]}
        if my_role == "following_up":
            agent_or = [spoc_match]
        elif my_role == "enrolled":
            agent_or = [enrolled_monitor]
        else:
            agent_or = [spoc_match, {"created_by": user_id}]

    # Apply filters (support multiple values with $in)
    if connect_status and len(connect_status) > 0:
        query["connect_status"] = {"$in": connect_status}
    if action_taken and len(action_taken) > 0:
        query["action_taken"] = {"$in": action_taken}
    if service_partner and len(service_partner) > 0:
        query["service_partner"] = {"$in": service_partner}
    # Service enrolled - multi-select; matches legacy variants too
    # (e.g. "Antenatal" also matches "Tulip Antenatal").
    if service_enrolled and len(service_enrolled) > 0:
        svc_pats = [service_match_pattern(s) for s in service_enrolled if s and s.strip()]
        if svc_pats:
            query["service_enrolled"] = {"$regex": "(" + "|".join(svc_pats) + ")", "$options": "i"}
    # Package (free text) - partial, case-insensitive match on package_name_enrolled
    if package and package.strip():
        query["package_name_enrolled"] = {"$regex": re.escape(package.strip()), "$options": "i"}
    # UHID: whitespace-tolerant case-insensitive match (some rows have padding)
    if uhid and len(uhid) > 0:
        uhid_alternation = "|".join(re.escape(u.strip()) for u in uhid if u and u.strip())
        if uhid_alternation:
            query["uhid"] = {"$regex": f"^\\s*({uhid_alternation})\\s*$", "$options": "i"}
    if hclhc_spoc:
        query["hclhc_spoc"] = {"$regex": re.escape(hclhc_spoc), "$options": "i"}

    # Date range filter for created_at
    if created_date_from or created_date_to:
        created_at_filter = {}
        if created_date_from:
            try:
                from_date = datetime.strptime(created_date_from, "%Y-%m-%d").date()
                created_at_filter["$gte"] = ist_day_start_utc(from_date)
            except ValueError:
                pass
        if created_date_to:
            try:
                to_date = datetime.strptime(created_date_to, "%Y-%m-%d").date()
                created_at_filter["$lt"] = ist_day_start_utc(to_date) + timedelta(days=1)
            except ValueError:
                pass
        if created_at_filter:
            query["created_at"] = created_at_filter

    if next_follow_up_date:
        try:
            filter_date = datetime.strptime(next_follow_up_date, "%Y-%m-%d").date()
            day_start, day_end = ist_range_utc(filter_date)
            query["next_follow_up_date"] = {"$gte": day_start, "$lt": day_end}
        except ValueError:
            pass

    # Search across all common identifying fields (escape regex special chars for security)
    search_conditions = None
    if search and search.strip():
        escaped_search = re.escape(search.strip())
        search_conditions = [
            {"subscriber_name": {"$regex": escaped_search, "$options": "i"}},
            {"employee_id": {"$regex": escaped_search, "$options": "i"}},
            {"name": {"$regex": escaped_search, "$options": "i"}},
            {"phone_number": {"$regex": escaped_search}},
            {"enrollment_id": {"$regex": escaped_search, "$options": "i"}},
            {"linked_lead_id": {"$regex": escaped_search, "$options": "i"}},
            {"email": {"$regex": escaped_search, "$options": "i"}},
            {"uhid": {"$regex": escaped_search, "$options": "i"}},
            {"package_name_enrolled": {"$regex": escaped_search, "$options": "i"}},
            {"doctor_name": {"$regex": escaped_search, "$options": "i"}},
            {"hclhc_spoc": {"$regex": escaped_search, "$options": "i"}},
            {"partner_centre_selected": {"$regex": escaped_search, "$options": "i"}},
            {"assigned_to_name": {"$regex": escaped_search, "$options": "i"}},
            {"reassign_to_name": {"$regex": escaped_search, "$options": "i"}},
            {"created_by_name": {"$regex": escaped_search, "$options": "i"}},
        ]

    # Combine agent visibility and search as ANDed $or groups (each must hold)
    and_groups = []
    if agent_or is not None:
        and_groups.append({"$or": agent_or})
    if search_conditions is not None:
        and_groups.append({"$or": search_conditions})
    if and_groups:
        query.setdefault("$and", []).extend(and_groups)

    # "Assigned today" quick filter: assigned_date OR reassigned_date is today (IST).
    # Mirrors the Assigned-Today KPI card. Applied last as an $and wrapper.
    if assigned_today:
        IST_OFFSET = timedelta(hours=5, minutes=30)
        t = today_ist()
        a_start = datetime.combine(t, datetime.min.time()) - IST_OFFSET
        a_end = datetime.combine(t, datetime.max.time()) - IST_OFFSET
        query = {"$and": [query, {"$or": [
            {"created_at": {"$gte": a_start, "$lte": a_end}},
            {"assigned_date": {"$gte": a_start, "$lte": a_end}},
            {"reassigned_date": {"$gte": a_start, "$lte": a_end}},
        ]}]}

    # Card filters: "Follow-ups Today" (ids from enrollment_follow_ups_due) and
    # "Stopped / Do Not Contact"
    if enrollment_ids is not None:
        query = {"$and": [query, {"enrollment_id": {"$in": enrollment_ids}}]}
    if stopped_or_dnc:
        query = {"$and": [query, stopped_or_dnc_query(current_user)]}
    if journey_state:
        query = {"$and": [query, {"journey_state": {"$in": journey_state}}]}
    # "Interested in Antenatal – lead not created"
    if antenatal_pending:
        query = {"$and": [query, {"journey_state": {"$in": sorted(CONVERTS)},
                                  "converted_to_lead_id": None}]}
    # Active customers with no service: no care journey, so nothing ever falls due
    if no_service:
        query = {"$and": [query, {"journey_status": {"$ne": "stopped"},
                                  "service_enrolled": {"$in": [None, ""]}}]}
    return query


@router.get("/user-groups")
async def get_enrollments_user_groups(
    page: int = Query(1, ge=1),
    per_page: int = Query(25, ge=1, le=100),
    search: Optional[str] = None,
    connect_status: Optional[List[str]] = Query(None),
    action_taken: Optional[List[str]] = Query(None),
    service_partner: Optional[List[str]] = Query(None),
    service_enrolled: Optional[List[str]] = Query(None),
    package: Optional[str] = None,
    uhid: Optional[List[str]] = Query(None),
    hclhc_spoc: Optional[str] = None,
    created_date_from: Optional[str] = None,
    created_date_to: Optional[str] = None,
    next_follow_up_date: Optional[str] = None,
    assigned_today: Optional[bool] = None,
    my_role: Optional[str] = None,
    follow_ups_due: Optional[str] = None,
    stopped_or_dnc: Optional[bool] = None,
    journey_state: Optional[List[str]] = Query(None),
    antenatal_pending: Optional[bool] = None,
    no_service: Optional[bool] = None,
    current_user: dict = Depends(get_current_user)
):
    """User Level view: the filtered list grouped by customer (UHID) across ALL
    matching records, a page of groups at a time, with each group's records."""
    from app.utils.user_groups import group_by_uhid, records_for_keys, uhid_key
    query = build_enrollment_list_query(
        search=search,
        connect_status=connect_status,
        action_taken=action_taken,
        service_partner=service_partner,
        service_enrolled=service_enrolled,
        package=package,
        uhid=uhid,
        hclhc_spoc=hclhc_spoc,
        created_date_from=created_date_from,
        created_date_to=created_date_to,
        next_follow_up_date=next_follow_up_date,
        assigned_today=assigned_today,
        my_role=my_role,
        current_user=current_user,
        enrollment_ids=await _enr_due_ids(follow_ups_due, current_user),
        stopped_or_dnc=stopped_or_dnc,
        journey_state=journey_state,
        antenatal_pending=antenatal_pending,
        no_service=no_service,
    )
    db = get_database()
    g = await group_by_uhid(db.enrollments, query, page, per_page, ist_range_utc(today_ist()))
    recs = await Enrollment.find(records_for_keys(query, g["keys"])).sort("-created_at").to_list() if g["keys"] else []
    by_key = {}
    for r in recs:
        by_key.setdefault(uhid_key(r.uhid), []).append(enrollment_to_response(r))
    return {
        "total_users": g["total_users"],
        "users_created_today": g["users_created_today"],
        "total_records": g["total_records"],
        "total_groups": g["total_groups"],
        "page": page,
        "pages": max(1, -(-g["total_groups"] // per_page)),
        "groups": [{"uhid": k or "Unknown", "records": by_key.get(k, [])} for k in g["keys"]],
    }


@router.get("", response_model=EnrollmentListResponse)
async def get_enrollments(
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=100),
    search: Optional[str] = None,
    connect_status: Optional[List[str]] = Query(None),
    action_taken: Optional[List[str]] = Query(None),
    service_partner: Optional[List[str]] = Query(None),
    service_enrolled: Optional[List[str]] = Query(None),
    package: Optional[str] = None,
    uhid: Optional[List[str]] = Query(None),
    hclhc_spoc: Optional[str] = None,
    created_date_from: Optional[str] = None,
    created_date_to: Optional[str] = None,
    next_follow_up_date: Optional[str] = None,
    assigned_today: Optional[bool] = None,
    my_role: Optional[str] = None,
    follow_ups_due: Optional[str] = None,
    stopped_or_dnc: Optional[bool] = None,
    journey_state: Optional[List[str]] = Query(None),
    antenatal_pending: Optional[bool] = None,
    no_service: Optional[bool] = None,
    current_user: dict = Depends(get_current_user)
):
    """Get enrollments with pagination and filters"""
    try:
        query = build_enrollment_list_query(
            search=search,
            connect_status=connect_status,
            action_taken=action_taken,
            service_partner=service_partner,
            service_enrolled=service_enrolled,
            package=package,
            uhid=uhid,
            hclhc_spoc=hclhc_spoc,
            created_date_from=created_date_from,
            created_date_to=created_date_to,
            next_follow_up_date=next_follow_up_date,
            assigned_today=assigned_today,
            my_role=my_role,
            current_user=current_user,
            enrollment_ids=await _enr_due_ids(follow_ups_due, current_user),
            stopped_or_dnc=stopped_or_dnc,
            journey_state=journey_state,
            antenatal_pending=antenatal_pending,
            no_service=no_service,
        )

        total = await Enrollment.find(query).count()
        pages = math.ceil(total / per_page) if total > 0 else 1

        # Pagination
        skip = (page - 1) * per_page
        enrollments = await Enrollment.find(query).sort("-created_at").skip(skip).limit(per_page).to_list()

        return {
            "enrollments": [enrollment_to_response(e) for e in enrollments],
            "total": total,
            "page": page,
            "per_page": per_page,
            "pages": pages
        }
    except Exception as e:
        logger.error(f"Error in get_enrollments: {e}")
        import traceback
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))


@router.post("", response_model=EnrollmentResponse)
async def create_enrollment(
    enrollment_data: EnrollmentCreateRequest,
    current_user: dict = Depends(get_current_user)
):
    """Create a new enrollment"""
    logger.info(f"Creating enrollment by user: {current_user.get('full_name')} ({current_user.get('email')})")

    # Exclude assigned_to from model_dump to avoid duplicate kwarg
    data_dict = enrollment_data.model_dump(exclude_unset=True, exclude={'assigned_to'})

    logger.debug(f"Initial hclhc_spoc from request: '{data_dict.get('hclhc_spoc')}'")

    # Handle hclhc_spoc - if empty/None/whitespace, default to current user's name
    hclhc_spoc_value = data_dict.get('hclhc_spoc')
    if not hclhc_spoc_value or (isinstance(hclhc_spoc_value, str) and not hclhc_spoc_value.strip()):
        hclhc_spoc = current_user.get("full_name") or current_user.get("email")
        logger.info(f"hclhc_spoc was empty, defaulting to current user: '{hclhc_spoc}'")
    else:
        hclhc_spoc = hclhc_spoc_value.strip()
        logger.info(f"Using provided hclhc_spoc: '{hclhc_spoc}'")

    # Remove hclhc_spoc from data_dict to avoid conflict, we'll set it explicitly
    data_dict.pop('hclhc_spoc', None)

    # Sync assigned_to and assigned_to_name from hclhc_spoc
    assigned_to = current_user["user_id"]
    assigned_to_name = hclhc_spoc

    # Look up user by full_name matching hclhc_spoc
    spoc_user = await User.find_one({"full_name": {"$regex": f"^{re.escape(hclhc_spoc)}$", "$options": "i"}})
    if spoc_user:
        assigned_to = str(spoc_user.id)
        assigned_to_name = spoc_user.full_name

    enrollment = Enrollment(
        enrollment_id=await generate_enrollment_id(),
        **data_dict,
        hclhc_spoc=hclhc_spoc,  # Set explicitly
        created_by=current_user["user_id"],
        created_by_name=current_user.get("full_name", current_user["email"]),
        assigned_to=assigned_to,
        assigned_to_name=assigned_to_name,
        assigned_date=datetime.utcnow(),  # Set assigned date on creation
    )

    logger.info(f"Enrollment object hclhc_spoc before insert: '{enrollment.hclhc_spoc}'")
    await enrollment.insert()
    logger.info(f"Enrollment {enrollment.enrollment_id} created with hclhc_spoc: '{enrollment.hclhc_spoc}'")

    # Create audit log for enrollment creation
    audit = EnrollmentAuditLog(
        enrollment_id=enrollment.enrollment_id,
        user_id=current_user["user_id"],
        user_email=current_user["email"],
        user_name=current_user.get("full_name", current_user["email"]),
        action=EnrollmentAuditAction.CREATED,
        changes=[{"field": "enrollment", "old_value": None, "new_value": "created"}]
    )
    await audit.insert()

    logger.info(f"Enrollment {enrollment.enrollment_id} created by {current_user['email']}")

    return enrollment_to_response(enrollment)


@router.post("/journey/backfill")
async def backfill_care_journeys(
    force: bool = False,
    current_user: dict = Depends(get_current_super_admin),
):
    """
    One-click bulk fix (Super Admin): build the care journey for existing enrolled
    leads that don't have one yet, resolving legacy service values (e.g.
    "Tulip Pre-Conception" -> PreConception) to the right template.

    By default only enrollments with an EMPTY journey are built (progress on
    existing journeys is untouched). `force=true` rebuilds all active journeys
    (preserving done/skipped step attribution). Skips stopped / Do-Not-Contact
    enrollments. Read-only w.r.t. service values (never rewrites service_enrolled).
    """
    enrollments = await Enrollment.find({
        "is_deleted": False,
        "journey_status": {"$ne": "stopped"},
        "do_not_contact": {"$ne": True},
    }).to_list()

    built = 0
    skipped_has_journey = 0
    skipped_no_template = 0
    for enr in enrollments:
        if enr.journey and not force:
            skipped_has_journey += 1
            continue
        new_journey = await reinstantiate_care_journey(enr)
        if new_journey:
            enr.journey = new_journey
            enr.updated_at = datetime.utcnow()
            enr.last_modified_by = current_user["user_id"]
            await enr.save()
            built += 1
        else:
            # No template for this service (unknown/off-list) -> nothing to build.
            skipped_no_template += 1

    logger.info(
        f"journey backfill by {current_user['email']}: checked={len(enrollments)} "
        f"built={built} skipped_has_journey={skipped_has_journey} skipped_no_template={skipped_no_template}"
    )
    return {
        "message": f"Built care journeys for {built} enrollment(s)",
        "checked": len(enrollments),
        "built": built,
        "skipped_has_journey": skipped_has_journey,
        "skipped_no_template": skipped_no_template,
    }


@router.post("/backfill-source")
async def backfill_source(current_user: dict = Depends(get_current_super_admin)):
    """
    One-click bulk fix (Super Admin): fill lead_source on existing enrollments
    that were converted from a lead (have linked_lead_id) but have no source yet,
    by copying the source from the linked lead. Enrollments created directly (no
    linked lead) can't be backfilled — those capture Source at creation going
    forward. Read-only on everything else.
    """
    enrollments = await Enrollment.find({
        "is_deleted": False,
        "linked_lead_id": {"$ne": None},
        "$or": [
            {"lead_source": None},
            {"lead_source": ""},
            {"lead_source": {"$exists": False}},
        ],
    }).to_list()

    updated = 0
    skipped_no_source = 0
    lead_cache: dict = {}
    for enr in enrollments:
        lid = enr.linked_lead_id
        if lid in lead_cache:
            src = lead_cache[lid]
        else:
            lead = await Lead.find_one(Lead.lead_id == lid)
            src = lead.lead_source if lead else None
            lead_cache[lid] = src
        if src and str(src).strip():
            enr.lead_source = src
            enr.updated_at = datetime.utcnow()
            enr.last_modified_by = current_user["user_id"]
            await enr.save()
            updated += 1
        else:
            skipped_no_source += 1

    logger.info(
        f"source backfill by {current_user['email']}: checked={len(enrollments)} "
        f"updated={updated} skipped_no_source={skipped_no_source}"
    )
    return {
        "message": f"Backfilled source on {updated} enrollment(s)",
        "checked": len(enrollments),
        "updated": updated,
        "skipped_no_source": skipped_no_source,
    }


@router.post("/backfill-spoc")
async def backfill_hclhc_spoc(current_user: dict = Depends(get_current_super_admin)):
    """
    One-time data fix (Super Admin): fill the HCLHC SPOC on old enrollments that
    were created before SPOC was mandatory.

    For every enrollment whose hclhc_spoc is null / empty / missing, look up the
    enrolling agent (created_by) and set hclhc_spoc = that user's full_name. Also
    fill assigned_to / assigned_to_name from the same user IF they are blank.

    Never overwrites an enrollment that already has a non-empty hclhc_spoc.
    Returns counts of what was changed.
    """
    # Defined as a literal path BEFORE the dynamic /{enrollment_id} routes so it
    # is matched as an action, not as an enrollment id.
    blank_spoc_query = {
        "is_deleted": False,
        "$or": [
            {"hclhc_spoc": None},
            {"hclhc_spoc": ""},
            {"hclhc_spoc": {"$exists": False}},
        ],
    }
    candidates = await Enrollment.find(blank_spoc_query).to_list()

    user_cache: dict = {}          # created_by id -> full_name (or None if not found)
    updated = 0
    skipped_no_creator = 0
    assigned_filled = 0

    for enr in candidates:
        # Safety: never touch one that already has a non-empty SPOC.
        if enr.hclhc_spoc and enr.hclhc_spoc.strip():
            continue

        creator_id = enr.created_by
        if not creator_id:
            skipped_no_creator += 1
            continue

        if creator_id in user_cache:
            full_name = user_cache[creator_id]
        else:
            full_name = None
            try:
                u = await User.get(creator_id)
                if u:
                    full_name = u.full_name
            except Exception:
                full_name = None
            user_cache[creator_id] = full_name

        if not full_name:
            skipped_no_creator += 1
            continue

        enr.hclhc_spoc = full_name

        # Fill assignment only when blank — don't disturb an existing owner.
        if not enr.assigned_to:
            enr.assigned_to = creator_id
            assigned_filled += 1
        if not enr.assigned_to_name:
            enr.assigned_to_name = full_name

        enr.updated_at = datetime.utcnow()
        enr.last_modified_by = current_user["user_id"]
        await enr.save()
        updated += 1

    logger.info(
        f"backfill-spoc by {current_user['email']}: "
        f"checked={len(candidates)}, updated={updated}, "
        f"assigned_filled={assigned_filled}, skipped_no_creator={skipped_no_creator}"
    )
    return {
        "message": f"Backfilled HCLH SPOC (Nurture Buddy) on {updated} enrollment(s)",
        "checked": len(candidates),
        "updated": updated,
        "assigned_filled": assigned_filled,
        "skipped_no_creator": skipped_no_creator,
    }


def _is_leap_year(year: int) -> bool:
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def _birthday_matches(dob, today: date) -> bool:
    """True if `dob` (a date/datetime) has its birthday on `today`. Feb 29
    birthdays match Feb 28 in non-leap years."""
    if not dob:
        return False
    if dob.month == today.month and dob.day == today.day:
        return True
    if (dob.month == 2 and dob.day == 29
            and today.month == 2 and today.day == 28
            and not _is_leap_year(today.year)):
        return True
    return False


@router.get("/birthdays-today")
async def get_birthdays_today(current_user: dict = Depends(get_current_user)):
    """
    Enrolled customers whose birthday is today (IST) — an internal reminder for
    staff to wish them. Does NOT message customers.

    - Feb 29 birthdays are matched on Feb 28 in non-leap years.
    - Agents see only customers where they are the hclhc_spoc; admin/super-admin
      see all.
    - Deduped to one entry per customer via customer_group_id (fallback:
      name+phone+uhid identity) so a customer with multiple services appears once.
    """
    IST_OFFSET = timedelta(hours=5, minutes=30)
    today_ist = (datetime.utcnow() + IST_OFFSET).date()

    query: dict = {"is_deleted": False, "dob": {"$ne": None}}
    if current_user.get("role") == "agent":
        spoc_name = current_user.get("full_name", "") or ""
        query["hclhc_spoc"] = {"$regex": f"^{re.escape(spoc_name)}$", "$options": "i"}

    candidates = await Enrollment.find(query).to_list()

    seen = set()
    birthdays = []
    for e in candidates:
        if not _birthday_matches(e.dob, today_ist):
            continue

        if e.customer_group_id:
            key = f"grp:{e.customer_group_id}"
        else:
            ident_name = (e.name or e.subscriber_name or "").strip().lower()
            key = f"id:{ident_name}|{e.phone_number or ''}|{e.uhid or ''}"
        if key in seen:
            continue
        seen.add(key)

        birthdays.append({
            "enrollment_id": e.enrollment_id,
            "name": e.name or e.subscriber_name,
            "phone_number": e.phone_number,
            "service_enrolled": e.service_enrolled,
            "hclhc_spoc": e.hclhc_spoc,
        })

    return {"date": today_ist.isoformat(), "count": len(birthdays), "birthdays": birthdays}


# ---------------------------------------------------------------------------
# Journey Status: options, bulk update (admin), bulk Antenatal leads
# ---------------------------------------------------------------------------

@router.get("/journey-state/options")
async def get_journey_state_options(current_user: dict = Depends(get_current_user)):
    """Journey Status lists per service (grouped), plus the Log a call options."""
    return {
        "states": JOURNEY_STATES,
        "needs_note": sorted(JS_NEEDS_NOTE),
        "antenatal_interest": ANTENATAL_INTEREST,
        "converts": sorted(CONVERTS),
        "services": care_services(),
        "call_outcomes": CALL_OUTCOMES,
        "not_connected_reasons": NOT_CONNECTED_REASONS,
    }


# ---------------------------------------------------------------------------
# Log a call options (Super Admin, Configurations)
# ---------------------------------------------------------------------------
class CallOptionsIn(BaseModel):
    items: List[str]                       # the full list, in order (a rename is just the new label)


async def _call_option_usage(field: str) -> dict:
    key = "outcome" if field == "call_outcomes" else "reason"
    pipe = [{"$match": {"is_deleted": False}}, {"$unwind": "$follow_ups"},
            {"$match": {f"follow_ups.{key}": {"$nin": [None, ""]}}},
            {"$group": {"_id": f"$follow_ups.{key}", "n": {"$sum": 1}}}]
    return {r["_id"]: r["n"] async for r in get_database().enrollments.aggregate(pipe)}


@router.get("/journey-state/call-options")
async def get_call_options(current_user: dict = Depends(get_current_super_admin)):
    """Log a call lists for Configurations: built-ins are locked."""
    from app.services.journey_state import load_call_options, CALL_OPTION_FIELDS
    await load_call_options()
    out = {}
    for field, (title, builtin, live) in CALL_OPTION_FIELDS.items():
        use = await _call_option_usage(field)
        out[field] = {"title": title, "items": [{"label": x, "builtin": x in builtin, "used": use.get(x, 0)}
                                                for x in live]}
    return out


@router.put("/journey-state/call-options/{field}")
async def save_call_options(field: str, body: CallOptionsIn,
                            current_user: dict = Depends(get_current_super_admin)):
    """Save one list. Built-ins can't be renamed or removed; added ones can.
    Past calls keep the text they were saved with."""
    from app.models.dropdown_config import DropdownConfig
    from app.services.journey_state import load_call_options, tidy_call_options, CALL_OPTION_FIELDS
    if field not in CALL_OPTION_FIELDS:
        raise HTTPException(status_code=404, detail="Unknown list")
    title, builtin, _ = CALL_OPTION_FIELDS[field]
    items = [re.sub(r"\s+", " ", x).strip() for x in body.items]
    if any(not x for x in items):
        raise HTTPException(status_code=400, detail="An option can't be empty")
    if len({x.lower() for x in items}) != len(items):
        raise HTTPException(status_code=400, detail="Each option must be different")
    missing = [b for b in builtin if b not in items]
    if missing:
        raise HTTPException(status_code=400, detail=f'"{missing[0]}" is built in and can\'t be removed')
    cfg = await DropdownConfig.find_one({"field_name": field})
    if not cfg:
        cfg = DropdownConfig(field_name=field, display_name=title, category="enrollments")
    cfg.options = tidy_call_options(builtin, items)
    cfg.updated_at = datetime.utcnow()
    await cfg.save()
    await load_call_options()
    logger.info(f"Call options '{field}' updated by {current_user.get('email')}: {cfg.options}")
    return await get_call_options(current_user)


# ---------------------------------------------------------------------------
# Services & Journey Status lists (Super Admin, Configurations)
# ---------------------------------------------------------------------------

async def _service_usage() -> dict:
    """{configured service: (leads, enrollments)} counted through service_key,
    so older names like "Tulip Antenatal" count under Antenatal."""
    db = get_database()
    use = defaultdict(lambda: [0, 0])
    for i, (coll, field) in enumerate((("leads", "service_requested"), ("enrollments", "service_enrolled"))):
        async for row in db[coll].aggregate([{"$match": {"is_deleted": {"$ne": True}}},
                                             {"$group": {"_id": f"${field}", "n": {"$sum": 1}}}]):
            key = service_key(row["_id"]) if row["_id"] else None
            if key:
                use[key][i] += row["n"]
    return use


async def _state_usage(service: str) -> Counter:
    """Customers of this service per Journey Status."""
    c = Counter()
    for e in await Enrollment.find({"is_deleted": False, "journey_state": {"$ne": None}}).to_list():
        if service_key(e) == service:
            c[e.journey_state] += 1
    return c


@router.get("/journey-state/config")
async def get_journey_state_config(current_user: dict = Depends(get_current_super_admin)):
    from app.models.journey_status_config import JourneyStatusConfig
    from app.services.journey_state import load_config
    await load_config()
    use = await _service_usage()
    rows = {r.service: r for r in await JourneyStatusConfig.find_all().to_list()}
    out = []
    for svc in care_services():
        st_use = await _state_usage(svc)
        out.append({
            "service": svc, "leads": use[svc][0], "enrollments": use[svc][1],
            "items": [{**it.model_dump(), "in_use": st_use.get(it.label, 0)} for it in rows[svc].items],
        })
    return {"services": out, "locked": [CLOSED_OTHERS], "built_in": DEFAULT_SERVICES}


class JsItemIn(BaseModel):
    label: str
    group: str = "active"
    needs_note: bool = False
    was: Optional[str] = None      # previous label when renamed


class JsListIn(BaseModel):
    items: List[JsItemIn]


@router.put("/journey-state/config/{service}")
async def save_journey_state_list(
    service: str,
    body: JsListIn,
    current_user: dict = Depends(get_current_super_admin),
):
    """Replace one service's Journey Status list. Renames update the customers
    who have that status; a status in use can't be removed or change group."""
    from app.models.journey_status_config import JourneyStatusConfig, JourneyStatusItem
    from app.services.journey_state import load_config, GROUPS
    await load_config()
    row = await JourneyStatusConfig.find_one({"service": service})
    if not row:
        raise HTTPException(status_code=404, detail="Unknown service")
    old = {it.label: it for it in row.items}
    items = [JsItemIn(label=re.sub(r"\s+", " ", i.label).strip(), group=i.group, needs_note=i.needs_note,
                      was=i.was) for i in body.items]
    labels = [i.label for i in items]
    if any(not x for x in labels):
        raise HTTPException(status_code=400, detail="A status can't be blank")
    if len(set(x.lower() for x in labels)) != len(labels):
        raise HTTPException(status_code=400, detail="Each status must be different")
    if any(i.group not in GROUPS for i in items):
        raise HTTPException(status_code=400, detail="Group must be Active, Converts or Closed")
    if not any(i.group == "active" for i in items):
        raise HTTPException(status_code=400, detail="Keep at least one Active status")
    if not any(i.label == CLOSED_OTHERS and i.group == "closed" for i in items):
        raise HTTPException(status_code=400, detail=f'"{CLOSED_OTHERS}" is used by the system and must stay in the Closed group')
    # One label means the same thing everywhere (Active vs Closed is checked by label).
    for other in await JourneyStatusConfig.find({"service": {"$ne": service}}).to_list():
        og = {it.label: it.group for it in other.items}
        for i in items:
            if i.label in og and og[i.label] != i.group:
                raise HTTPException(status_code=400, detail=f'"{i.label}" is {og[i.label]} in {other.service}; use the same group or a different name')
    use = await _state_usage(service)
    renames = {}
    for i in items:
        prev = i.was if i.was in old else (i.label if i.label in old else None)
        if prev and use.get(prev) and old[prev].group != i.group:
            raise HTTPException(status_code=400, detail=f'"{prev}" is used by {use[prev]} customer(s), so it can\'t move to another group')
        if prev and prev != i.label:
            renames[prev] = i.label
    kept = set(renames) | {i.label for i in items}
    for lbl, n in use.items():
        if lbl in old and lbl not in kept and n:
            raise HTTPException(status_code=400, detail=f'"{lbl}" is used by {n} customer(s). Rename it instead, or move those customers to another status first')
    row.items = [JourneyStatusItem(label=i.label, group=i.group, needs_note=i.needs_note) for i in items]
    row.updated_at = datetime.utcnow()
    row.updated_by_name = current_user.get("full_name") or current_user.get("email")
    await row.save()
    moved = 0
    for prev, new in renames.items():
        for e in await Enrollment.find({"is_deleted": False, "journey_state": prev}).to_list():
            if service_key(e) != service:
                continue
            e.journey_state = new
            if e.journey_stopped_reason and e.journey_stopped_reason.startswith(prev):
                e.journey_stopped_reason = new + e.journey_stopped_reason[len(prev):]
            await e.save()
            moved += 1
    await load_config()
    logger.info(f"Journey Status list for {service} saved by {current_user['email']} ({len(renames)} renamed, {moved} customers updated)")
    return {"renamed": len(renames), "customers_updated": moved}


class ServiceIn(BaseModel):
    name: str


class ServiceRenameIn(BaseModel):
    old: str
    new: str


class ServiceOrderIn(BaseModel):
    services: List[str]


async def _service_dropdown():
    from app.models.dropdown_config import DropdownConfig
    cfg = await DropdownConfig.find_one({"field_name": "service_enrolled"})
    if not cfg:
        cfg = DropdownConfig(field_name="service_enrolled", display_name="Services (Leads & Enrollments)",
                             category="common", options=care_services())
        await cfg.insert()
    return cfg


@router.post("/journey-state/services")
async def add_service(body: ServiceIn, current_user: dict = Depends(get_current_super_admin)):
    from app.services.journey_state import load_config
    name = re.sub(r"\s+", " ", body.name).strip()
    if not name:
        raise HTTPException(status_code=400, detail="Enter the service name")
    cfg = await _service_dropdown()
    if any(o.lower() == name.lower() for o in cfg.options):
        raise HTTPException(status_code=400, detail="That service already exists")
    cfg.options = cfg.options + [name]
    cfg.updated_at = datetime.utcnow()
    await cfg.save()
    await load_config()      # seeds its Journey Status list
    return {"services": care_services()}


@router.put("/journey-state/services/order")
async def reorder_services(body: ServiceOrderIn, current_user: dict = Depends(get_current_super_admin)):
    from app.services.journey_state import load_config
    cfg = await _service_dropdown()
    if sorted(body.services) != sorted(cfg.options):
        raise HTTPException(status_code=400, detail="The list changed; refresh and try again")
    cfg.options = body.services
    await cfg.save()
    await load_config()
    return {"services": care_services()}


@router.put("/journey-state/services/rename")
async def rename_service(body: ServiceRenameIn, current_user: dict = Depends(get_current_super_admin)):
    """Rename a service everywhere: the dropdown, leads, enrollments, care /
    outreach journey templates and its Journey Status list."""
    from app.models.journey_status_config import JourneyStatusConfig
    from app.models.journey_template import JourneyTemplate
    from app.services.journey_state import load_config
    old, new = body.old, re.sub(r"\s+", " ", body.new).strip()
    if old in DEFAULT_SERVICES:
        raise HTTPException(status_code=400, detail=f"{old} is a built-in service (trimester scheduling and the Antenatal conversion rely on its name), so it can't be renamed")
    cfg = await _service_dropdown()
    if old not in cfg.options:
        raise HTTPException(status_code=404, detail="Unknown service")
    if not new or any(o.lower() == new.lower() for o in cfg.options if o != old):
        raise HTTPException(status_code=400, detail="Enter a new, different name")
    cfg.options = [new if o == old else o for o in cfg.options]
    await cfg.save()
    db = get_database()
    leads = await db.leads.update_many({"service_requested": old}, {"$set": {"service_requested": new}})
    enrs = await db.enrollments.update_many({"service_enrolled": old}, {"$set": {"service_enrolled": new}})
    await db.enrollments.update_many({"journey_classification": old}, {"$set": {"journey_classification": new}})
    await db.journey_templates.update_many({"context": "care", "trigger_key": old}, {"$set": {"trigger_key": new}})
    for t in await JourneyTemplate.find({"context": "outreach", "trigger_key": {"$regex": f"::{re.escape(old)}$"}}).to_list():
        t.trigger_key = t.trigger_key[: -len(old)] + new
        await t.save()
    row = await JourneyStatusConfig.find_one({"service": old})
    if row:
        row.service = new
        await row.save()
    await load_config()
    logger.info(f"Service {old!r} renamed to {new!r} by {current_user['email']}")
    return {"services": care_services(), "leads_updated": leads.modified_count,
            "enrollments_updated": enrs.modified_count}


@router.delete("/journey-state/services/{name}")
async def remove_service(name: str, current_user: dict = Depends(get_current_super_admin)):
    from app.models.journey_status_config import JourneyStatusConfig
    from app.services.journey_state import load_config
    if name in DEFAULT_SERVICES:
        raise HTTPException(status_code=400, detail=f"{name} is a built-in service and can't be removed")
    cfg = await _service_dropdown()
    if name not in cfg.options:
        raise HTTPException(status_code=404, detail="Unknown service")
    if len(cfg.options) == 1:
        raise HTTPException(status_code=400, detail="Keep at least one service")
    n_leads, n_enrs = (await _service_usage())[name]
    if n_leads or n_enrs:
        raise HTTPException(status_code=400, detail=f"{name} is used by {n_leads} lead(s) and {n_enrs} enrollment(s), so it can't be removed. You can rename it instead.")
    cfg.options = [o for o in cfg.options if o != name]
    await cfg.save()
    await JourneyStatusConfig.find({"service": name}).delete()
    await load_config()
    return {"services": care_services()}


_JS_COLS = ["Enrollment ID *", "Customer (not uploaded)", "Service (not uploaded)",
            "Journey Status *", "Others – description", "Remarks (optional)"]


@router.get("/journey-state/template")
async def get_journey_state_template(current_user: dict = Depends(get_current_admin)):
    """Excel template, pre-filled with every enrollment and its current Journey
    Status, plus a sheet of the allowed values per service."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Journey Status"
    write_headers(ws, _JS_COLS)
    enrs = await Enrollment.find({"is_deleted": False}).sort("-created_at").to_list()
    for r, e in enumerate(enrs, 2):
        write_row(ws, r, [e.enrollment_id, e.subscriber_name or e.name, e.service_enrolled,
                          e.journey_state, e.journey_state_note, None])
    finalize(ws)
    wa = wb.create_sheet("Allowed values")
    write_headers(wa, ["Service", "Group", "Journey Status", "Needs description"])
    r = 2
    for svc, groups in JOURNEY_STATES.items():
        for g, items in groups.items():
            for it in items:
                write_row(wa, r, [svc, "Closed (stops the journey)" if g == "Closed" else g, it,
                                  "Yes" if it in JS_NEEDS_NOTE else ""])
                r += 1
    finalize(wa)
    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    return StreamingResponse(
        out, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=journey_status_bulk_update.xlsx"})


def _read_upload_rows(content: bytes, filename: str) -> List[dict]:
    if (filename or "").lower().endswith(".csv"):
        text = content.decode("utf-8-sig", errors="replace")
        return [dict(r) for r in csv.DictReader(io.StringIO(text))]
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    ws = wb["Journey Status"] if "Journey Status" in wb.sheetnames else wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []
    head = [str(h or "").strip() for h in rows[0]]
    return [{head[i]: v for i, v in enumerate(r) if i < len(head)} for r in rows[1:]]


def _cell(row: dict, prefix: str) -> str:
    for k, v in row.items():
        if k and str(k).strip().lower().startswith(prefix.lower()):
            return str(v).strip() if v is not None else ""
    return ""


@router.post("/journey-state/bulk-upload")
async def bulk_update_journey_state(
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_admin),
):
    """Update only the Journey Status of many enrollments from Excel/CSV.
    Never creates Antenatal leads; those are listed for the SPOCs to create."""
    rows = _read_upload_rows(await file.read(), file.filename or "")
    updated, unchanged, failed, antenatal = 0, 0, [], []
    norm = lambda x: re.sub(r"\s*[–-]\s*", " – ", x.strip()).lower()
    for i, row in enumerate(rows, 2):
        eid, state = _cell(row, "Enrollment ID"), _cell(row, "Journey Status")
        note, remarks = _cell(row, "Others"), _cell(row, "Remarks")
        if not eid and not state:
            continue
        if not eid or not state:
            failed.append({"row": i, "enrollment_id": eid, "error": "Enrollment ID and Journey Status are required"})
            continue
        e = await Enrollment.find_one({"enrollment_id": eid, "is_deleted": False})
        if not e:
            failed.append({"row": i, "enrollment_id": eid, "error": "Enrollment ID not found"})
            continue
        # Accept "-" for "–" and any letter case.
        state = next((s for s in allowed_states(e) if norm(s) == norm(state)), state)
        err = js_validate(e, state, note)
        if err:
            failed.append({"row": i, "enrollment_id": eid, "error": err})
            continue
        if await apply_state(e, state, note, current_user, source="bulk"):
            if remarks:
                e.journey_state_history[-1]["remarks"] = remarks
                await e.save()
            updated += 1
        else:
            unchanged += 1
        if is_converts(state) and not e.converted_to_lead_id:
            antenatal.append({"enrollment_id": eid, "name": e.subscriber_name or e.name,
                              "spoc": e.hclhc_spoc})
    logger.info(f"Journey Status bulk upload by {current_user['email']}: "
                f"{updated} updated, {unchanged} unchanged, {len(failed)} failed")
    return {"updated": updated, "unchanged": unchanged, "failed": failed,
            "antenatal_pending": antenatal}


class BulkAntenatalRequest(BaseModel):
    enrollment_ids: List[str]


@router.post("/convert-to-antenatal/bulk")
async def bulk_convert_to_antenatal(
    body: BulkAntenatalRequest,
    current_user: dict = Depends(get_current_user),
):
    """Create Antenatal leads for the selected enrollments (each must be
    'Pregnant – Interested in Antenatal program' and not converted yet)."""
    created, failed = [], []
    for eid in body.enrollment_ids[:200]:
        e = await Enrollment.find_one({"enrollment_id": eid, "is_deleted": False})
        if not e:
            failed.append({"enrollment_id": eid, "error": "Not found"})
            continue
        if current_user.get("role") == "agent" and not _agent_can_act(e, current_user):
            failed.append({"enrollment_id": eid, "error": "Not your customer"})
            continue
        if not is_converts(e.journey_state):
            failed.append({"enrollment_id": eid, "error": "Journey Status is not 'Interested in Antenatal'"})
            continue
        if e.converted_to_lead_id:
            failed.append({"enrollment_id": eid, "error": f"Already converted to {e.converted_to_lead_id}"})
            continue
        lead_id = await _create_antenatal_lead(e, current_user)
        created.append({"enrollment_id": eid, "lead_id": lead_id})
    return {"created": created, "failed": failed}


@router.get("/{enrollment_id}", response_model=EnrollmentResponse)
async def get_enrollment(
    enrollment_id: str,
    current_user: dict = Depends(get_current_user)
):
    """Get a single enrollment by ID"""
    enrollment = await Enrollment.find_one(
        Enrollment.enrollment_id == enrollment_id,
        Enrollment.is_deleted == False
    )
    if not enrollment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Enrollment not found"
        )

    # Agents can view enrollments where they are HCLHC SPOC — or, for legacy
    # blank-SPOC enrollments, where they are the agent who enrolled it. Mirrors
    # the edit/follow-up/journey safety net (_agent_can_act).
    if current_user.get("role") == "agent" and not _agent_can_act(enrollment, current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only view enrollments where you are the HCLH SPOC (Nurture Buddy)"
        )

    return enrollment_to_response(enrollment)


def _agent_can_act(enrollment: Enrollment, current_user: dict) -> bool:
    """
    Whether a non-admin agent may edit / log follow-ups / work the journey on
    this enrollment.

    True when:
      - the agent is the current HCLHC SPOC, OR
      - (safety net for old enrollments created before SPOC was mandatory) the
        enrollment has no SPOC yet AND the agent is the one who enrolled it
        (created_by == this user).
    """
    user_name = (current_user.get("full_name") or "").strip().lower()
    spoc = (enrollment.hclhc_spoc or "").strip()
    if spoc and spoc.lower() == user_name:
        return True
    if not spoc and enrollment.created_by and enrollment.created_by == current_user.get("user_id"):
        return True
    return False


@router.put("/{enrollment_id}", response_model=EnrollmentResponse)
async def update_enrollment(
    enrollment_id: str,
    update_data: EnrollmentUpdateRequest,
    current_user: dict = Depends(get_current_user)
):
    """Update an enrollment"""
    logger.debug(f"Updating enrollment {enrollment_id} by user={current_user['email']}")
    enrollment = await Enrollment.find_one(
        Enrollment.enrollment_id == enrollment_id,
        Enrollment.is_deleted == False
    )
    if not enrollment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Enrollment not found"
        )

    # Agents can update enrollments where they are HCLHC SPOC — or, for legacy
    # blank-SPOC enrollments, where they are the agent who enrolled it.
    if current_user.get("role") == "agent" and not _agent_can_act(enrollment, current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only edit enrollments where you are the HCLH SPOC (Nurture Buddy)"
        )

    # Track changes for audit log
    changes = []
    update_dict = update_data.model_dump(exclude_unset=True)

    for field, new_value in update_dict.items():
        old_value = getattr(enrollment, field, None)

        # Handle enum values for comparison
        if hasattr(old_value, 'value'):
            old_value_str = old_value.value
        else:
            old_value_str = old_value

        if hasattr(new_value, 'value'):
            new_value_str = new_value.value
        else:
            new_value_str = new_value

        # Only record if value actually changed
        if old_value_str != new_value_str:
            changes.append({
                "field": field,
                "old_value": old_value_str,
                "new_value": new_value_str
            })

        setattr(enrollment, field, new_value)

    # Sync assigned_to when hclhc_spoc is updated (this is a reassignment)
    if 'hclhc_spoc' in update_dict and update_dict['hclhc_spoc']:
        hclhc_spoc = update_dict['hclhc_spoc']
        old_assigned_to = enrollment.assigned_to

        spoc_user = await User.find_one({"full_name": {"$regex": f"^{re.escape(hclhc_spoc)}$", "$options": "i"}})
        new_assigned_to = str(spoc_user.id) if spoc_user else None
        new_assigned_to_name = spoc_user.full_name if spoc_user else hclhc_spoc

        # Check if this is a reassignment (assigned_to changed)
        if old_assigned_to and new_assigned_to and old_assigned_to != new_assigned_to:
            # This is a reassignment - set reassigned fields
            enrollment.reassigned_to = new_assigned_to
            enrollment.reassigned_to_name = new_assigned_to_name
            enrollment.reassigned_date = datetime.utcnow()

        # Always update assigned_to to the new user
        if spoc_user:
            enrollment.assigned_to = str(spoc_user.id)
            enrollment.assigned_to_name = spoc_user.full_name
        else:
            enrollment.assigned_to_name = hclhc_spoc

    enrollment.updated_at = datetime.utcnow()
    enrollment.last_modified_by = current_user["user_id"]
    await enrollment.save()

    # Trimester change on a care journey (esp. Antenatal blank/"Not Conceived" ->
    # a real trimester) re-instantiates the journey so the loop materializes.
    # Preserves completed-step attribution + ad-hoc steps. Skips stopped journeys.
    trimester_changed = any(c["field"] == "trimester" for c in changes)
    service_changed = any(c["field"] == "service_enrolled" for c in changes)
    # A service set or changed: its care journey is built (or rebuilt) too.
    if service_changed or (trimester_changed and not enrollment.journey):
        trimester_changed = True
    if trimester_changed and enrollment.journey_status == "active" and not enrollment.do_not_contact:
        try:
            enrollment.journey = await reinstantiate_care_journey(enrollment)
            await enrollment.save()
        except Exception as e:
            logger.error(f"Failed to re-instantiate journey for {enrollment_id}: {e}")

    # Journey Status follows the service: set the default when there is none,
    # or when the current one isn't in the new service's list (a Closed one
    # stays closed as "Closed – Others").
    if service_key(enrollment) and enrollment.journey_state not in allowed_states(enrollment):
        old_state = js_label(enrollment.journey_state, enrollment.journey_state_note)
        if js_is_closed(enrollment.journey_state):
            await apply_state(enrollment, CLOSED_OTHERS, old_state, current_user)
        else:
            from app.services.journey_state import default_state
            await apply_state(enrollment, default_state(enrollment), None, current_user)

    # Create audit log only if there were changes
    if changes:
        audit = EnrollmentAuditLog(
            enrollment_id=enrollment_id,
            user_id=current_user["user_id"],
            user_email=current_user["email"],
            user_name=current_user.get("full_name", current_user["email"]),
            action=EnrollmentAuditAction.UPDATED,
            changes=changes
        )
        await audit.insert()

    logger.info(f"Enrollment {enrollment_id} updated by {current_user['email']}")

    return enrollment_to_response(enrollment)


@router.delete("/{enrollment_id}")
async def delete_enrollment(
    enrollment_id: str,
    current_user: dict = Depends(get_current_admin)
):
    """Soft delete an enrollment (Admin only)"""
    logger.debug(f"Deleting enrollment {enrollment_id} by user={current_user['email']}")
    enrollment = await Enrollment.find_one(
        Enrollment.enrollment_id == enrollment_id,
        Enrollment.is_deleted == False
    )
    if not enrollment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Enrollment not found"
        )

    enrollment.is_deleted = True
    enrollment.updated_at = datetime.utcnow()
    await enrollment.save()

    # Create audit log for deletion
    audit = EnrollmentAuditLog(
        enrollment_id=enrollment_id,
        user_id=current_user["user_id"],
        user_email=current_user["email"],
        user_name=current_user.get("full_name", current_user["email"]),
        action=EnrollmentAuditAction.DELETED,
        changes=[{"field": "is_deleted", "old_value": False, "new_value": True}]
    )
    await audit.insert()

    logger.info(f"Enrollment {enrollment_id} deleted by {current_user['email']}")

    return {"message": "Enrollment deleted successfully"}


@router.get("/{enrollment_id}/follow-ups")
async def get_follow_ups(
    enrollment_id: str,
    current_user: dict = Depends(get_current_user)
):
    """Get all follow-ups for an enrollment"""
    enrollment = await Enrollment.find_one(
        Enrollment.enrollment_id == enrollment_id,
        Enrollment.is_deleted == False
    )
    if not enrollment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Enrollment not found"
        )

    return {
        "enrollment_id": enrollment_id,
        "follow_ups": enrollment.follow_ups or []
    }


@router.post("/{enrollment_id}/follow-ups", response_model=EnrollmentResponse)
async def add_follow_up(
    enrollment_id: str,
    follow_up_data: FollowUpCreateRequest,
    current_user: dict = Depends(get_current_user)
):
    """Add a follow-up entry to an enrollment"""
    enrollment = await Enrollment.find_one(
        Enrollment.enrollment_id == enrollment_id,
        Enrollment.is_deleted == False
    )
    if not enrollment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Enrollment not found"
        )

    # Only the current follow-up SPOC (or an admin) may log follow-ups. The agent
    # who enrolled the lead can see it but is read-only once it's handed off — except
    # for legacy blank-SPOC enrollments, where the enroller may still act.
    if current_user.get("role") == "agent" and not _agent_can_act(enrollment, current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the assigned HCLH SPOC (Nurture Buddy) can add follow-ups"
        )

    # Create follow-up entry
    follow_up_number = len(enrollment.follow_ups) + 1
    follow_up_entry = {
        "follow_up_number": follow_up_number,
        "date": datetime.utcnow().isoformat(),
        "connect_status": follow_up_data.connect_status.value if follow_up_data.connect_status else None,
        "action_taken": follow_up_data.action_taken.value if follow_up_data.action_taken else None,
        "feedback": follow_up_data.feedback,
        "remarks": follow_up_data.remarks,
        "next_follow_up_date": follow_up_data.follow_up_date.isoformat() if follow_up_data.follow_up_date else None,
        "created_by": current_user["user_id"],
        "created_by_name": current_user.get("full_name", current_user["email"]),
        "created_at": datetime.utcnow().isoformat()
    }

    enrollment.follow_ups.append(follow_up_entry)

    # Update current status fields
    if follow_up_data.connect_status:
        enrollment.connect_status = follow_up_data.connect_status
    if follow_up_data.action_taken:
        enrollment.action_taken = follow_up_data.action_taken
    if follow_up_data.feedback:
        enrollment.customer_feedback = follow_up_data.feedback
    if follow_up_data.remarks:
        enrollment.remarks = follow_up_data.remarks
    if follow_up_data.follow_up_date:
        enrollment.next_follow_up_date = follow_up_data.follow_up_date

    enrollment.updated_at = datetime.utcnow()
    await enrollment.save()

    # Create audit log for follow-up addition
    follow_up_changes = [
        {"field": f"Follow-up #{follow_up_number}", "old_value": None, "new_value": "Added"}
    ]
    if follow_up_data.connect_status:
        follow_up_changes.append({
            "field": "connect_status",
            "old_value": None,
            "new_value": follow_up_data.connect_status.value
        })
    if follow_up_data.action_taken:
        follow_up_changes.append({
            "field": "action_taken",
            "old_value": None,
            "new_value": follow_up_data.action_taken.value
        })
    if follow_up_data.feedback:
        feedback_summary = follow_up_data.feedback[:50] + "..." if len(follow_up_data.feedback) > 50 else follow_up_data.feedback
        follow_up_changes.append({
            "field": "feedback",
            "old_value": None,
            "new_value": feedback_summary
        })
    if follow_up_data.follow_up_date:
        follow_up_changes.append({
            "field": "next_follow_up_date",
            "old_value": None,
            "new_value": follow_up_data.follow_up_date.isoformat()
        })

    audit = EnrollmentAuditLog(
        enrollment_id=enrollment_id,
        user_id=current_user["user_id"],
        user_email=current_user["email"],
        user_name=current_user.get("full_name", current_user["email"]),
        action=EnrollmentAuditAction.FOLLOW_UP_ADDED,
        changes=follow_up_changes
    )
    await audit.insert()

    logger.info(f"Follow-up #{follow_up_number} added to {enrollment_id} by {current_user['email']}")

    return enrollment_to_response(enrollment)


class JourneyStateRequest(BaseModel):
    state: str
    note: Optional[str] = None
    create_antenatal_lead: bool = False


@router.post("/{enrollment_id}/journey-state")
async def set_journey_state(
    enrollment_id: str,
    body: JourneyStateRequest,
    current_user: dict = Depends(get_current_user),
):
    """Set the Journey Status (SPOC/admin). Closed statuses stop the care journey;
    an active status after a Closed one reopens it. On screen, choosing
    "Pregnant – Interested in Antenatal program" can also create the Antenatal lead."""
    enrollment = await _get_enrollment_or_404(enrollment_id)
    _require_spoc_or_admin(enrollment, current_user)
    err = js_validate(enrollment, body.state, body.note)
    if err:
        raise HTTPException(status_code=400, detail=err)
    await apply_state(enrollment, body.state, body.note, current_user)
    lead_id = None
    if body.create_antenatal_lead and is_converts(body.state) and not enrollment.converted_to_lead_id:
        lead_id = await _create_antenatal_lead(enrollment, current_user)
    return {"lead_id": lead_id, "enrollment": enrollment_to_response(enrollment)}


class LogCallRequest(BaseModel):
    call_status: str                      # Connected | Not connected
    outcome: Optional[str] = None         # when Connected
    reason: Optional[str] = None          # when Not connected (optional)
    other_text: Optional[str] = Field(None, max_length=500)
    remarks: Optional[str] = Field(None, max_length=2000)
    next_date: Optional[datetime] = None
    step_id: Optional[str] = None         # care step this call completed


# New call fields -> the older Connect Status / Action Taken on the record
_OUTCOME_TO_ACTION = {
    "Feedback taken": ActionTaken.FEEDBACK_TAKEN,
    "Appointment booked": ActionTaken.APPOINTMENT_BOOKED,
    "Liaised with partner team": ActionTaken.LIASONED_WITH_PARTNER,
    "No action required": ActionTaken.NO_ACTION_REQUIRED,
}


@router.post("/{enrollment_id}/calls")
async def log_call(
    enrollment_id: str,
    body: LogCallRequest,
    current_user: dict = Depends(get_current_user),
):
    """Log a call: Connected -> outcome, or Not connected -> reason + try-again
    date. Optionally marks a care step done in the same save (one action)."""
    enrollment = await _get_enrollment_or_404(enrollment_id)
    if current_user.get("role") == "agent" and not _agent_can_act(enrollment, current_user):
        raise HTTPException(status_code=403, detail="Only the assigned HCLH SPOC (Nurture Buddy) can log calls")
    if js_is_closed(enrollment.journey_state) or enrollment.do_not_contact or enrollment.journey_status == "stopped":
        raise HTTPException(status_code=400, detail="This customer is closed / stopped / Do Not Contact. Reopen before logging a call.")

    connected = body.call_status == CONNECTED
    if body.call_status not in (CONNECTED, NOT_CONNECTED):
        raise HTTPException(status_code=400, detail="Choose Connected or Not connected")
    if connected and body.outcome not in CALL_OUTCOMES:
        raise HTTPException(status_code=400, detail="Choose the call outcome")
    if not connected and body.reason and body.reason not in NOT_CONNECTED_REASONS:
        raise HTTPException(status_code=400, detail="Unknown reason")
    picked = body.outcome if connected else body.reason
    other = (body.other_text or "").strip()
    if picked == "Others" and not other:
        raise HTTPException(status_code=400, detail="Describe what happened")
    if (not connected or body.outcome == CALL_BACK) and not body.next_date:
        raise HTTPException(status_code=400, detail="Choose when to try again" if not connected else "Choose the call-back date")
    next_date = body.next_date
    if next_date is not None and next_date.tzinfo is not None:
        next_date = next_date.astimezone(timezone.utc).replace(tzinfo=None)
    if next_date is not None and ist_date(next_date) < today_ist():
        raise HTTPException(status_code=400, detail="The next date can't be in the past")

    now = datetime.utcnow()
    who = current_user.get("full_name", current_user["email"])
    step = None
    if body.step_id:
        step = next((x for x in (enrollment.journey or []) if x.get("step_id") == body.step_id), None)
        if not step or step.get("status") != "pending":
            raise HTTPException(status_code=400, detail="That care step isn't pending any more")

    number = len(enrollment.follow_ups or []) + 1
    entry = {
        "follow_up_number": number,
        "date": now.isoformat(),
        "call_status": body.call_status,
        "outcome": body.outcome if connected else None,
        "reason": body.reason if not connected else None,
        "other_text": other or None,
        # Older fields kept filled so existing screens and reports read it too.
        "connect_status": ConnectStatus.CONNECTED.value if connected else ConnectStatus.NO_RESPONSE.value,
        "action_taken": _OUTCOME_TO_ACTION[body.outcome].value if connected and body.outcome in _OUTCOME_TO_ACTION else None,
        "feedback": None,
        "remarks": (body.remarks or "").strip() or None,
        "next_follow_up_date": next_date.isoformat() if next_date else None,
        "step_id": step.get("step_id") if step else None,
        "step_name": step.get("name") if step else None,
        "created_by": current_user["user_id"],
        "created_by_name": who,
        "created_at": now.isoformat(),
    }
    enrollment.follow_ups = (enrollment.follow_ups or []) + [entry]
    enrollment.connect_status = ConnectStatus(entry["connect_status"])
    if entry["action_taken"]:
        enrollment.action_taken = ActionTaken(entry["action_taken"])
    if next_date:
        enrollment.next_follow_up_date = next_date
    if step:
        step["status"] = "done"
        step["completed_date"] = now
        step["completed_by"] = current_user["user_id"]
        step["completed_by_name"] = who
        step["completed_via_call"] = number
    enrollment.updated_at = now
    await enrollment.save()

    changes = [{"field": f"Follow-up #{number}", "old_value": None, "new_value": "Added"},
               {"field": "call_result", "old_value": None, "new_value": call_summary(entry)}]
    if next_date:
        changes.append({"field": "next_follow_up_date", "old_value": None, "new_value": next_date.isoformat()})
    if step:
        changes.append({"field": "care_step_done", "old_value": None, "new_value": step.get("name")})
    await EnrollmentAuditLog(
        enrollment_id=enrollment_id,
        user_id=current_user["user_id"],
        user_email=current_user["email"],
        user_name=who,
        action=EnrollmentAuditAction.FOLLOW_UP_ADDED,
        changes=changes,
    ).insert()
    return enrollment_to_response(enrollment)


# ---------------------------------------------------------------------------
# Care Journey execution (worked by the follow-up SPOC / admins)
# ---------------------------------------------------------------------------

class JourneyStepUpdateRequest(BaseModel):
    status: Optional[str] = None            # pending | done | skipped
    planned_date: Optional[datetime] = None
    notes: Optional[str] = None


class JourneyStepCreateRequest(BaseModel):
    name: str
    description: Optional[str] = None
    step_type: Optional[str] = "Other"
    planned_date: Optional[datetime] = None


def _require_spoc_or_admin(enrollment: Enrollment, current_user: dict):
    """
    Only the current follow-up SPOC (or an admin) may work the journey — plus, for
    legacy blank-SPOC enrollments, the agent who enrolled it (see _agent_can_act).
    """
    if current_user.get("role") == "agent" and not _agent_can_act(enrollment, current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the assigned HCLH SPOC (Nurture Buddy) can update the care journey",
        )


async def _get_enrollment_or_404(enrollment_id: str) -> Enrollment:
    enrollment = await Enrollment.find_one(
        Enrollment.enrollment_id == enrollment_id,
        Enrollment.is_deleted == False
    )
    if not enrollment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Enrollment not found"
        )
    return enrollment


@router.post("/{enrollment_id}/add-service", response_model=EnrollmentResponse)
async def add_service_to_enrollment(
    enrollment_id: str,
    body: AddServiceRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Add an additional service to an already-enrolled customer. Creates a NEW
    linked Enrollment (not a nested array), copying identity fields from the
    source and grouping both under a shared customer_group_id. Repeats of the
    same service are allowed (no uniqueness restriction). Available to all roles.
    """
    source = await _get_enrollment_or_404(enrollment_id)

    # Mandatory-field validation (mirrors Create Enrollment / convert-to-Enrolled)
    missing = []
    if not body.billed_date:
        missing.append("Billed Date")
    if not (body.package_billed or "").strip():
        missing.append("Package Billed")
    if not (body.service_enrolled or "").strip():
        missing.append("Service Enrolled")
    if not (body.hclhc_spoc or "").strip():
        missing.append("HCLH SPOC (Nurture Buddy)")
    if missing:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"{', '.join(missing)} {'is' if len(missing) == 1 else 'are'} required",
        )

    # Ensure the source anchors a customer group (backfill legacy records lazily).
    if not source.customer_group_id:
        source.customer_group_id = source.enrollment_id
        source.updated_at = datetime.utcnow()
        await source.save()
    group_id = source.customer_group_id

    # Resolve SPOC -> assignment, matching create_enrollment's behaviour.
    hclhc_spoc = body.hclhc_spoc.strip()
    assigned_to = body.assigned_to or current_user["user_id"]
    assigned_to_name = body.assigned_to_name or hclhc_spoc
    spoc_user = await User.find_one(
        {"full_name": {"$regex": f"^{re.escape(hclhc_spoc)}$", "$options": "i"}}
    )
    if spoc_user:
        assigned_to = str(spoc_user.id)
        assigned_to_name = spoc_user.full_name

    trimester_value = body.trimester

    new_enrollment = Enrollment(
        enrollment_id=await generate_enrollment_id(),
        customer_group_id=group_id,
        # Identity copied from the source enrollment.
        name=source.name,
        subscriber_name=source.subscriber_name,
        phone_number=source.phone_number,
        email=source.email,
        uhid=source.uhid,
        employee_id=source.employee_id,
        dob=source.dob,
        address=source.address,
        linked_lead_id=source.linked_lead_id,
        lead_source=source.lead_source,
        # Service-specific fields from the request.
        billed_date=body.billed_date,
        package_billed=body.package_billed.strip(),
        service_enrolled=body.service_enrolled.strip(),
        hclhc_spoc=hclhc_spoc,
        trimester=trimester_value,
        package_name_enrolled=body.package_name_enrolled,
        service_partner=body.service_partner or None,
        partner_centre_selected=body.partner_centre_selected,
        partner_gynaecologist=body.partner_gynaecologist,
        connect_status=ConnectStatus.CONNECTED,
        created_by=current_user["user_id"],
        created_by_name=current_user.get("full_name", current_user["email"]),
        assigned_to=assigned_to,
        assigned_to_name=assigned_to_name,
        assigned_date=datetime.utcnow(),
    )

    # Instantiate the care journey for the chosen service (same engine used at
    # enrollment time). Pass trimester so an Antenatal loop materializes at once.
    trimester_ctx = trimester_value.value if hasattr(trimester_value, "value") else trimester_value
    new_enrollment.journey = await build_journey_for_service(
        new_enrollment.service_enrolled,
        new_enrollment.created_at,
        ctx={"trimester": trimester_ctx} if trimester_ctx else None,
        do_not_contact=False,
    )

    await new_enrollment.insert()

    audit = EnrollmentAuditLog(
        enrollment_id=new_enrollment.enrollment_id,
        user_id=current_user["user_id"],
        user_email=current_user["email"],
        user_name=current_user.get("full_name", current_user["email"]),
        action=EnrollmentAuditAction.CREATED,
        changes=[{
            "field": "service_added",
            "old_value": None,
            "new_value": new_enrollment.service_enrolled,
        }],
    )
    await audit.insert()

    logger.info(
        "add-service: %s -> new %s (service=%r, group=%s) by %s",
        enrollment_id, new_enrollment.enrollment_id,
        new_enrollment.service_enrolled, group_id, current_user["email"],
    )
    return enrollment_to_response(new_enrollment)


@router.get("/{enrollment_id}/services")
async def get_customer_services(
    enrollment_id: str,
    current_user: dict = Depends(get_current_user),
):
    """
    List all non-deleted enrollments (services) belonging to the same customer as
    the given enrollment, sorted by created_at. Falls back to just the source
    enrollment for legacy records that were never grouped.
    """
    source = await _get_enrollment_or_404(enrollment_id)
    group_id = source.customer_group_id or source.enrollment_id

    services = await Enrollment.find(
        Enrollment.customer_group_id == group_id,
        Enrollment.is_deleted == False,
    ).sort("+created_at").to_list()

    if not services:
        services = [source]

    return {
        "customer_group_id": group_id,
        "count": len(services),
        "services": [enrollment_to_response(e) for e in services],
    }


@router.post("/{enrollment_id}/journey/instantiate")
async def instantiate_journey(
    enrollment_id: str,
    force: bool = False,
    current_user: dict = Depends(get_current_user)
):
    """
    Build (or rebuild) this enrollment's care journey from the current template
    for its service. Used for enrollments created before journeys existed.
    Skips if a journey already exists unless force=True.
    """
    enrollment = await _get_enrollment_or_404(enrollment_id)
    _require_spoc_or_admin(enrollment, current_user)

    if enrollment.journey and not force:
        return enrollment_to_response(enrollment)
    # A stopped journey stays stopped: rebuilding must not quietly restart it
    if enrollment.journey_status == "stopped":
        raise HTTPException(status_code=409, detail="This care journey is stopped, so it can't be rebuilt. It has to be resumed on purpose first.")

    # Trimester-aware rebuild that preserves done/skipped attribution + ad-hoc steps.
    enrollment.journey = await reinstantiate_care_journey(enrollment)
    enrollment.journey_status = "active"
    enrollment.updated_at = datetime.utcnow()
    await enrollment.save()
    logger.info(
        "instantiate %s: service=%r trimester=%r built=%d",
        enrollment_id,
        enrollment.journey_classification or enrollment.service_enrolled,
        (enrollment.trimester.value if hasattr(enrollment.trimester, "value") else enrollment.trimester),
        len(enrollment.journey or []),
    )
    return enrollment_to_response(enrollment)


@router.put("/{enrollment_id}/journey/{step_id}")
async def update_journey_step(
    enrollment_id: str,
    step_id: str,
    body: JourneyStepUpdateRequest,
    current_user: dict = Depends(get_current_user)
):
    """Update a single journey step: mark done/skipped, reschedule, or add notes."""
    enrollment = await _get_enrollment_or_404(enrollment_id)
    _require_spoc_or_admin(enrollment, current_user)

    journey = enrollment.journey or []
    step = next((s for s in journey if s.get("step_id") == step_id), None)
    if not step:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Journey step not found")

    who = {"at": datetime.utcnow(), "by": current_user["user_id"],
           "by_name": current_user.get("full_name", current_user["email"])}
    if body.status == "skipped" and step.get("status") != "skipped":
        step.setdefault("log", []).append({**who, "action": "skipped"})
    if body.planned_date is not None and body.planned_date != step.get("planned_date"):
        step.setdefault("log", []).append({**who, "action": "rescheduled",
                                           "from": step.get("planned_date"), "to": body.planned_date})
    if body.status is not None:
        if body.status not in ("pending", "done", "skipped"):
            raise HTTPException(status_code=400, detail="status must be pending, done or skipped")
        step["status"] = body.status
        if body.status == "done":
            step["completed_date"] = datetime.utcnow()
            step["completed_by"] = current_user["user_id"]
            step["completed_by_name"] = current_user.get("full_name", current_user["email"])
        else:
            # reverting to pending / skipping clears completion stamp
            step["completed_date"] = None
            step["completed_by"] = None
            step["completed_by_name"] = None
    if body.planned_date is not None:
        step["planned_date"] = body.planned_date
    if body.notes is not None:
        step["notes"] = body.notes

    enrollment.journey = journey
    enrollment.updated_at = datetime.utcnow()
    await enrollment.save()
    return enrollment_to_response(enrollment)


@router.post("/{enrollment_id}/journey")
async def add_journey_step(
    enrollment_id: str,
    body: JourneyStepCreateRequest,
    current_user: dict = Depends(get_current_user)
):
    """Add an ad-hoc step to this one enrollment's journey (does not touch the template)."""
    enrollment = await _get_enrollment_or_404(enrollment_id)
    _require_spoc_or_admin(enrollment, current_user)

    journey = enrollment.journey or []
    max_order = max((s.get("order", 0) for s in journey), default=-1)
    journey.append({
        "step_id": uuid.uuid4().hex[:12],
        "name": body.name.strip(),
        "description": (body.description.strip() if body.description else None),
        "step_type": body.step_type or "Other",
        "planned_date": body.planned_date,
        "status": "pending",
        "completed_date": None,
        "completed_by": None,
        "completed_by_name": None,
        "notes": None,
        "order": max_order + 1,
        "is_adhoc": True,
    })
    enrollment.journey = journey
    enrollment.updated_at = datetime.utcnow()
    await enrollment.save()
    return enrollment_to_response(enrollment)


@router.delete("/{enrollment_id}/journey/{step_id}")
async def delete_journey_step(
    enrollment_id: str,
    step_id: str,
    current_user: dict = Depends(get_current_user)
):
    """Remove a step from this enrollment's journey."""
    enrollment = await _get_enrollment_or_404(enrollment_id)
    _require_spoc_or_admin(enrollment, current_user)

    journey = enrollment.journey or []
    new_journey = [s for s in journey if s.get("step_id") != step_id]
    if len(new_journey) == len(journey):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Journey step not found")
    enrollment.journey = new_journey
    enrollment.updated_at = datetime.utcnow()
    await enrollment.save()
    return enrollment_to_response(enrollment)


class JourneyStopRequest(BaseModel):
    reason: Optional[str] = None


class DncRequest(BaseModel):
    do_not_contact: bool = True
    reason: Optional[str] = None


class JourneyFlagRequest(BaseModel):
    flag: str = "trimester_contradiction"
    note: Optional[str] = None


class ReclassifyRequest(BaseModel):
    target: str        # "PreConception" | "Antenatal" | "Outreach"


@router.post("/{enrollment_id}/journey/stop")
async def stop_enrollment_journey(
    enrollment_id: str,
    body: JourneyStopRequest,
    current_user: dict = Depends(get_current_user),
):
    """Stop the care journey (SPOC/admin): cancel pending steps, keep history."""
    enrollment = await _get_enrollment_or_404(enrollment_id)
    _require_spoc_or_admin(enrollment, current_user)
    enrollment.journey = stop_journey_steps(enrollment.journey or [])
    enrollment.journey_status = "stopped"
    enrollment.journey_stopped_reason = body.reason
    enrollment.journey_stopped_by = current_user["user_id"]
    enrollment.journey_stopped_by_name = current_user.get("full_name", current_user["email"])
    enrollment.journey_stopped_at = datetime.utcnow()
    enrollment.updated_at = datetime.utcnow()
    await enrollment.save()
    # Keep the Journey Status in step (closing is normally done from there).
    if service_key(enrollment) and not js_is_closed(enrollment.journey_state):
        await apply_state(enrollment, CLOSED_OTHERS, body.reason or "Journey stopped", current_user)
    return enrollment_to_response(enrollment)


class JourneyPauseRequest(BaseModel):
    resume_on: datetime
    reason: Optional[str] = None


def _pause_audit(enrollment, current_user, old, new, extra=None):
    return EnrollmentAuditLog(
        enrollment_id=enrollment.enrollment_id,
        user_id=current_user.get("user_id"),
        user_email=current_user.get("email", ""),
        user_name=current_user.get("full_name", current_user.get("email", "")),
        action=EnrollmentAuditAction.UPDATED,
        changes=[{"field": "journey_status", "old_value": old, "new_value": new}] + (extra or []),
    )


def _apply_resume(enrollment, at: datetime):
    """Back to active; remaining (pending) steps move forward by the pause length."""
    shift = at - enrollment.paused_at if enrollment.paused_at else timedelta(0)
    if shift > timedelta(0):
        for st in enrollment.journey or []:
            if st.get("status") == "pending" and isinstance(st.get("planned_date"), datetime):
                st["planned_date"] = st["planned_date"] + shift
    enrollment.journey_status = "active"
    enrollment.paused_at = enrollment.paused_by = enrollment.paused_by_name = None
    enrollment.pause_reason = enrollment.resume_on = None
    enrollment.updated_at = datetime.utcnow()
    return shift


async def resume_due_pauses() -> int:
    """Resume every paused journey whose resume-on date has come (idempotent, cheap)."""
    now = datetime.utcnow()
    due = await Enrollment.find({"journey_status": "paused", "resume_on": {"$lte": now}}).to_list()
    for e in due:
        shift = _apply_resume(e, e.resume_on)
        await e.save()
        await _pause_audit(e, {"user_id": None, "email": "system", "full_name": "Auto-resume"},
                           "paused", "active",
                           [{"field": "journey_shift_days", "old_value": None, "new_value": shift.days}]).insert()
    return len(due)


@router.post("/{enrollment_id}/journey/pause")
async def pause_enrollment_journey(
    enrollment_id: str,
    body: JourneyPauseRequest,
    current_user: dict = Depends(get_current_user),
):
    """Pause the care journey until a date (SPOC / Nurture Buddy or admin)."""
    enrollment = await _get_enrollment_or_404(enrollment_id)
    _require_spoc_or_admin(enrollment, current_user)
    if enrollment.journey_status != "active" or enrollment.do_not_contact:
        raise HTTPException(status_code=400, detail="Only an active care journey can be paused.")
    resume_on = body.resume_on.replace(tzinfo=None) if body.resume_on.tzinfo is None else \
        body.resume_on.astimezone(timezone.utc).replace(tzinfo=None)
    if resume_on <= datetime.utcnow():
        raise HTTPException(status_code=400, detail="Choose a resume date in the future.")
    enrollment.journey_status = "paused"
    enrollment.paused_at = datetime.utcnow()
    enrollment.paused_by = current_user["user_id"]
    enrollment.paused_by_name = current_user.get("full_name", current_user["email"])
    enrollment.pause_reason = body.reason
    enrollment.resume_on = resume_on
    enrollment.updated_at = datetime.utcnow()
    await enrollment.save()
    await _pause_audit(enrollment, current_user, "active", "paused",
                       [{"field": "resume_on", "old_value": None, "new_value": resume_on},
                        {"field": "pause_reason", "old_value": None, "new_value": body.reason}]).insert()
    return enrollment_to_response(enrollment)


@router.post("/{enrollment_id}/journey/resume")
async def resume_enrollment_journey(
    enrollment_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Resume a paused journey now (before its resume date)."""
    enrollment = await _get_enrollment_or_404(enrollment_id)
    _require_spoc_or_admin(enrollment, current_user)
    if enrollment.journey_status != "paused":
        raise HTTPException(status_code=400, detail="This care journey isn't paused.")
    shift = _apply_resume(enrollment, datetime.utcnow())
    await enrollment.save()
    await _pause_audit(enrollment, current_user, "paused", "active",
                       [{"field": "journey_shift_days", "old_value": None, "new_value": shift.days}]).insert()
    return enrollment_to_response(enrollment)


@router.post("/{enrollment_id}/dnc")
async def set_enrollment_dnc(
    enrollment_id: str,
    body: DncRequest,
    current_user: dict = Depends(get_current_user),
):
    """Set/clear Do-Not-Contact (SPOC/admin). Setting it hard-stops the journey."""
    enrollment = await _get_enrollment_or_404(enrollment_id)
    _require_spoc_or_admin(enrollment, current_user)
    enrollment.do_not_contact = bool(body.do_not_contact)
    if enrollment.do_not_contact:
        enrollment.dnc_reason = body.reason
        enrollment.dnc_set_by = current_user["user_id"]
        enrollment.dnc_at = datetime.utcnow()
        enrollment.journey = stop_journey_steps(enrollment.journey or [])
        enrollment.journey_status = "stopped"
        enrollment.journey_stopped_reason = enrollment.journey_stopped_reason or "Do Not Contact"
        enrollment.journey_stopped_at = datetime.utcnow()
    else:
        enrollment.dnc_reason = None
    enrollment.updated_at = datetime.utcnow()
    await enrollment.save()
    if enrollment.do_not_contact and service_key(enrollment) and not js_is_closed(enrollment.journey_state):
        await apply_state(enrollment, CLOSED_OTHERS, body.reason or "Do Not Contact", current_user)
    return enrollment_to_response(enrollment)


@router.post("/{enrollment_id}/journey/flag")
async def flag_enrollment_journey(
    enrollment_id: str,
    body: JourneyFlagRequest,
    current_user: dict = Depends(get_current_user),
):
    """Agent flags the record to Admin (e.g. Antenatal + 'Not Conceived')."""
    enrollment = await _get_enrollment_or_404(enrollment_id)
    _require_spoc_or_admin(enrollment, current_user)
    enrollment.journey_flag = body.flag
    enrollment.journey_flag_note = body.note
    enrollment.journey_flagged_at = datetime.utcnow()
    enrollment.updated_at = datetime.utcnow()
    await enrollment.save()
    return enrollment_to_response(enrollment)


@router.post("/{enrollment_id}/journey/reclassify")
async def reclassify_enrollment_journey(
    enrollment_id: str,
    body: ReclassifyRequest,
    current_user: dict = Depends(get_current_admin),
):
    """
    Admin reclassifies a flagged record's journey (spec 4e):
      - PreConception / Antenatal -> set service_enrolled to the target and rebuild
        the care journey (preserving completed steps).
      - Outreach -> stop the care journey; the lead is handled via outreach.
    Clears the agent flag.
    """
    target = (body.target or "").strip()
    enrollment = await _get_enrollment_or_404(enrollment_id)

    if target.lower() in ("preconception", "antenatal", "maternitywellness"):
        canonical = next(
            (s for s in ("PreConception", "Antenatal", "MaternityWellness")
             if s.lower() == target.lower()), target
        )
        enrollment.service_enrolled = canonical
        enrollment.journey_classification = canonical
        # A stopped journey stays stopped; only an active one is rebuilt
        if enrollment.journey_status != "stopped":
            enrollment.journey = await reinstantiate_care_journey(enrollment)
    elif target.lower() == "outreach":
        enrollment.journey_classification = "Outreach"
        enrollment.journey = stop_journey_steps(enrollment.journey or [])
        enrollment.journey_status = "stopped"
        enrollment.journey_stopped_reason = "Reclassified to outreach"
        enrollment.journey_stopped_at = datetime.utcnow()
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="target must be PreConception, Antenatal, MaternityWellness or Outreach",
        )

    enrollment.journey_flag = None
    enrollment.journey_flag_note = None
    enrollment.updated_at = datetime.utcnow()
    enrollment.last_modified_by = current_user["user_id"]
    await enrollment.save()
    return enrollment_to_response(enrollment)


async def _create_antenatal_lead(enrollment: Enrollment, current_user: dict) -> str:
    """Spawn a pre-filled Antenatal lead (contact details, same SPOC, linked back
    to this enrollment), stop the PreConception journey (reason "Conceived") and
    set Journey Status to "Pregnant – Interested in Antenatal program"."""
    db = get_database()
    new_lead_id = await generate_lead_id(db)
    new_lead = Lead(
        lead_id=new_lead_id,
        lead_creation_date=today_ist(),
        status=LeadStatus.ENQUIRY_LEAD.value,
        name=enrollment.name or enrollment.subscriber_name or "Unknown",
        email=enrollment.email,
        phone_number=enrollment.phone_number,
        employee_id=enrollment.employee_id or None,
        uhid=enrollment.uhid,
        service_requested="Antenatal",
        assigned_to=enrollment.assigned_to,
        assigned_to_name=enrollment.assigned_to_name,
        assigned_date=datetime.utcnow(),
        hclhc_spoc=enrollment.hclhc_spoc,
        converted_from_enrollment_id=enrollment.enrollment_id,
        created_by=current_user["user_id"],
    )
    await new_lead.insert()

    conv = (JOURNEY_STATES.get(service_key(enrollment) or "") or {}).get("Converts") or []
    if not is_converts(enrollment.journey_state) and conv:
        await apply_state(enrollment, conv[0], None, current_user)
    # Stop the PreConception keep-in-touch loop, keep history.
    enrollment.journey = stop_journey_steps(enrollment.journey or [])
    enrollment.journey_status = "stopped"
    enrollment.journey_stopped_reason = "Conceived"
    enrollment.journey_stopped_by = current_user["user_id"]
    enrollment.journey_stopped_by_name = current_user.get("full_name", current_user["email"])
    enrollment.journey_stopped_at = datetime.utcnow()
    enrollment.converted_to_lead_id = new_lead_id
    enrollment.updated_at = datetime.utcnow()
    await enrollment.save()
    await EnrollmentAuditLog(
        enrollment_id=enrollment.enrollment_id,
        user_id=current_user["user_id"],
        user_email=current_user["email"],
        user_name=current_user.get("full_name", current_user["email"]),
        action=EnrollmentAuditAction.UPDATED,
        changes=[{"field": "converted_to_lead_id", "old_value": None, "new_value": new_lead_id}],
    ).insert()
    return new_lead_id


@router.post("/{enrollment_id}/convert-to-antenatal")
async def convert_to_antenatal(
    enrollment_id: str,
    current_user: dict = Depends(get_current_user),
):
    """
    PreConception -> Antenatal happy path (SPOC/admin): spawn a new pre-filled
    Antenatal lead (carrying contact details, linked back to this enrollment) and
    stop the PreConception keep-in-touch loop (reason "Conceived").
    """
    enrollment = await _get_enrollment_or_404(enrollment_id)
    _require_spoc_or_admin(enrollment, current_user)

    if enrollment.converted_to_lead_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Already converted to lead {enrollment.converted_to_lead_id}",
        )
    new_lead_id = await _create_antenatal_lead(enrollment, current_user)

    return {
        "message": f"Created Antenatal lead {new_lead_id} from enrollment {enrollment_id}",
        "lead_id": new_lead_id,
        "enrollment": enrollment_to_response(enrollment),
    }


@router.get("/{enrollment_id}/audit")
async def get_enrollment_audit_trail(
    enrollment_id: str,
    current_user: dict = Depends(get_current_admin)
):
    """Get audit trail for an enrollment (Admin only)"""
    # Verify enrollment exists
    enrollment = await Enrollment.find_one(
        Enrollment.enrollment_id == enrollment_id
    )
    if not enrollment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Enrollment not found"
        )

    # Get audit logs sorted by timestamp descending (most recent first)
    audit_logs = await EnrollmentAuditLog.find(
        EnrollmentAuditLog.enrollment_id == enrollment_id
    ).sort("-timestamp").to_list()

    return {
        "enrollment_id": enrollment_id,
        "audit_trail": [
            {
                "id": str(log.id),
                "user_email": log.user_email,
                "user_name": log.user_name,
                "action": log.action.value,
                "changes": log.changes,
                "timestamp": log.timestamp.isoformat()
            }
            for log in audit_logs
        ]
    }
