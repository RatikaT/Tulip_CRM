"""
Dashboard Routes - Metrics and Analytics
Updated with enrollment metrics
"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from datetime import datetime, timedelta, date
from typing import Optional, List
from app.models.lead import Lead, LeadStatus
from app.models.user import User
from app.models.summary import Summary, SummaryType
from app.models.audit_log import AuditLog, AuditAction
from app.models.enrollment import Enrollment
from app.models.enrollment_audit_log import EnrollmentAuditLog, EnrollmentAuditAction
from app.middleware.auth_middleware import get_current_user, get_current_admin
from app.database import get_database
from app.utils.ist import now_ist, today_ist, ist_date, ist_day_start_utc, ist_range_utc, parse_ymd
from bson import ObjectId
import logging
import re

logger = logging.getLogger(__name__)

router = APIRouter()


# Application timezone — all "today" buckets on the dashboard are IST.
IST_OFFSET = timedelta(hours=5, minutes=30)


def _ist_today_utc_bounds():
    """Return (start, end) UTC datetimes covering the current IST calendar day.

    Computed from UTC explicitly so the result is correct regardless of the
    host's local timezone (Render/Vercel hosts typically run in UTC).
    """
    now_ist = datetime.utcnow() + IST_OFFSET
    ist_midnight = datetime.combine(now_ist.date(), datetime.min.time())
    start_utc = ist_midnight - IST_OFFSET
    end_utc = start_utc + timedelta(days=1)
    return start_utc, end_utc


async def _daily_lead_counts(base_query: dict, today_start_utc: datetime, days: int):
    """Daily lead-creation counts for the last `days` IST days ending today.

    Both the bucketing ($dateToString with Asia/Kolkata) and the zero-fill
    labels are in IST so the series aligns properly across the IST/UTC
    boundary — otherwise leads created between 00:00 and 05:29 IST fall into
    the next UTC day and disappear off the end of the chart.
    """
    window_start_utc = today_start_utc - timedelta(days=days - 1)
    pipeline = [
        {"$match": {**base_query, "created_at": {"$gte": window_start_utc}}},
        {"$group": {
            "_id": {"$dateToString": {
                "format": "%Y-%m-%d",
                "date": "$created_at",
                "timezone": "Asia/Kolkata",
            }},
            "count": {"$sum": 1},
        }},
        {"$sort": {"_id": 1}},
    ]
    rows = await get_database().leads.aggregate(pipeline).to_list(None)
    by_date = {row["_id"]: row["count"] for row in rows}
    # Labels are IST calendar dates; derive them by adding IST offset to UTC.
    window_start_ist = window_start_utc + IST_OFFSET
    return [
        {
            "date": (window_start_ist + timedelta(days=i)).strftime("%Y-%m-%d"),
            "count": by_date.get((window_start_ist + timedelta(days=i)).strftime("%Y-%m-%d"), 0),
        }
        for i in range(days)
    ]


class SummaryCreateRequest(BaseModel):
    summary_type: str
    content: str
    agent_id: Optional[str] = None
    agent_name: Optional[str] = None
    summary_date: Optional[str] = None
    total_leads: int = 0
    status_distribution: dict = {}
    source_distribution: dict = {}
    service_distribution: dict = {}
    # For daily agent activity summaries
    activity_metrics: Optional[dict] = None
    lead_details: Optional[dict] = None


@router.get("/metrics")
async def get_dashboard_metrics(
    current_user: dict = Depends(get_current_user)
):
    """
    Get dashboard metrics for all users
    """
    # All timestamps in MongoDB are stored as UTC. We operate in IST regardless
    # of host timezone, so derive IST "today" from UTC and convert back to UTC
    # for the actual queries.
    today_start_utc, today_end_utc = _ist_today_utc_bounds()

    # Base query - exclude deleted leads (handles both existing and missing is_deleted field)
    # and exclude duplicate leads (pending/confirmed) from dashboard counts
    base_query = {
        "$or": [{"is_deleted": False}, {"is_deleted": {"$exists": False}}],
        "duplicate_status": {"$in": [None, "not_duplicate"]},
    }

    # Total leads (unique — duplicates are excluded by base_query)
    total_leads = await Lead.find(base_query).count()

    # Duplicate leads — flagged (pending/confirmed) and hidden from the lists,
    # but still counted so the Total Leads card can show where they went.
    duplicate_leads = await Lead.find({
        "$or": [{"is_deleted": False}, {"is_deleted": {"$exists": False}}],
        "duplicate_status": {"$in": ["pending", "confirmed"]},
    }).count()

    # Unique users (by employee_id)
    pipeline = [
        {"$match": {"is_deleted": False, "employee_id": {"$ne": None, "$ne": ""}}},
        {"$group": {"_id": "$employee_id"}},
        {"$count": "unique_users"}
    ]
    unique_users_result = await get_database().leads.aggregate(pipeline).to_list(1)
    unique_users = unique_users_result[0]["unique_users"] if unique_users_result else 0

    # New leads today (IST)
    new_today = await Lead.find({
        **base_query,
        "created_at": {"$gte": today_start_utc, "$lt": today_end_utc}
    }).count()

    # Follow-ups today: the same rule as the Leads page card (open, non-duplicate
    # leads due today + overdue), so the two numbers always match.
    from app.routers.leads import follow_ups_due
    fu_due_ids, fu_overdue_ids = await follow_ups_due(current_user)
    follow_ups_today = len(fu_due_ids) + len(fu_overdue_ids)

    # Leads by status
    status_pipeline = [
        {"$match": base_query},
        {"$group": {"_id": "$status", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}}
    ]
    status_result = await get_database().leads.aggregate(status_pipeline).to_list(None)
    leads_by_status = {item["_id"]: item["count"] for item in status_result if item["_id"]}

    # Leads by source
    source_pipeline = [
        {"$match": base_query},
        {"$group": {"_id": "$lead_source", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}}
    ]
    source_result = await get_database().leads.aggregate(source_pipeline).to_list(None)
    leads_by_source = {item["_id"]: item["count"] for item in source_result if item["_id"]}

    # Leads by service requested (Lead.service_enrolled was renamed to service_requested)
    service_pipeline = [
        {"$match": {**base_query, "service_requested": {"$ne": None, "$nin": ["", None]}}},
        {"$group": {"_id": "$service_requested", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}}
    ]
    service_result = await get_database().leads.aggregate(service_pipeline).to_list(None)
    leads_by_service = {item["_id"]: item["count"] for item in service_result if item["_id"]}

    # Daily leads trend — 7-day series for the chart, 30-day series for the
    # percentile band the frontend overlays.
    filled_trends = await _daily_lead_counts(base_query, today_start_utc, 7)
    daily_trends_30d = await _daily_lead_counts(base_query, today_start_utc, 30)

    # Enrollment metrics - use direct MongoDB queries for accurate datetime comparisons
    db = get_database()
    enrollment_base_query = {"is_deleted": False}
    total_enrollments = await db.enrollments.count_documents(enrollment_base_query)

    # New enrollments today (IST)
    new_enrollments_today = await db.enrollments.count_documents({
        **enrollment_base_query,
        "created_at": {"$gte": today_start_utc, "$lt": today_end_utc}
    })

    logger.info(f"Dashboard metrics - UTC range: {today_start_utc} to {today_end_utc}")
    logger.info(f"Dashboard metrics - total_enrollments: {total_enrollments}, new_enrollments_today: {new_enrollments_today}")

    # Enrollments by service partner
    partner_pipeline = [
        {"$match": enrollment_base_query},
        {"$group": {"_id": "$service_partner", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}}
    ]
    partner_result = await get_database().enrollments.aggregate(partner_pipeline).to_list(None)
    enrollments_by_partner = {item["_id"]: item["count"] for item in partner_result if item["_id"]}

    # Enrollments by action taken
    action_pipeline = [
        {"$match": enrollment_base_query},
        {"$group": {"_id": "$action_taken", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}}
    ]
    action_result = await get_database().enrollments.aggregate(action_pipeline).to_list(None)
    enrollments_by_action = {item["_id"]: item["count"] for item in action_result if item["_id"]}

    # NEW METRICS:
    # 1. Leads enrolled today - leads whose status was changed to "Enrolled" today
    # (from the history, like the reports), plus leads created as Enrolled today.
    # Editing an older Enrolled lead today no longer counts.
    enrolled_logs = await AuditLog.find({
        "timestamp": {"$gte": today_start_utc, "$lt": today_end_utc},
        "changes": {"$elemMatch": {"field": "status", "new_value": LeadStatus.ENROLLED.value}},
    }).to_list()
    created_enrolled = await Lead.find({
        **base_query,
        "status": LeadStatus.ENROLLED.value,
        "created_at": {"$gte": today_start_utc, "$lt": today_end_utc},
    }).to_list()
    enrolled_ids = {lg.lead_id for lg in enrolled_logs} | {l.lead_id for l in created_enrolled}
    leads_enrolled_today = await Lead.find({
        **base_query,
        "lead_id": {"$in": list(enrolled_ids)},
        "status": LeadStatus.ENROLLED.value,
    }).count() if enrolled_ids else 0

    # 2. Leads with follow-up today (already calculated as follow_ups_today above)
    # Using the same value

    # 3. Enrollments with follow-up today (next_follow_up_date is today)
    enrollments_followup_today = await db.enrollments.count_documents({
        **enrollment_base_query,
        "next_follow_up_date": {"$gte": today_start_utc, "$lt": today_end_utc}
    })

    logger.info(f"Dashboard metrics - leads_enrolled_today: {leads_enrolled_today}, enrollments_followup_today: {enrollments_followup_today}")

    return {
        "total_leads": total_leads,
        "unique_leads": total_leads,                       # explicit alias (= non-duplicate)
        "duplicate_leads": duplicate_leads,                # flagged duplicates (hidden from lists)
        "total_leads_all": total_leads + duplicate_leads,  # unique + duplicate
        "unique_users": unique_users,
        "new_leads_today": new_today,
        "follow_ups_today": follow_ups_today,
        "leads_by_status": leads_by_status,
        "leads_by_source": leads_by_source,
        "leads_by_service": leads_by_service,
        "daily_trends": filled_trends,
        "daily_trends_30d": daily_trends_30d,
        "total_enrollments": total_enrollments,
        "new_enrollments_today": new_enrollments_today,
        "enrollments_by_partner": enrollments_by_partner,
        "enrollments_by_action": enrollments_by_action,
        # New metrics for stat cards
        "leads_enrolled_today": leads_enrolled_today,
        "leads_followup_today": follow_ups_today,  # Same as follow_ups_today
        "leads_followup_due_today": len(fu_due_ids),
        "leads_followup_overdue": len(fu_overdue_ids),
        "enrollments_followup_today": enrollments_followup_today
    }


@router.get("/admin")
async def get_admin_dashboard(
    current_user: dict = Depends(get_current_admin)
):
    """
    Get admin-specific dashboard metrics
    """
    return await get_dashboard_metrics(current_user)


@router.get("/agent")
async def get_agent_dashboard(
    current_user: dict = Depends(get_current_user)
):
    """
    Get agent-specific dashboard metrics (their assigned leads only)
    """
    today_start_utc, today_end_utc = _ist_today_utc_bounds()

    # Base query - agent's assigned leads only (handles both existing and missing is_deleted field)
    base_query = {
        "$and": [
            {"$or": [{"is_deleted": False}, {"is_deleted": {"$exists": False}}]},
            {"assigned_to": current_user["user_id"]}
        ]
    }

    # Total assigned leads
    total_leads = await Lead.find(base_query).count()

    # New leads today (IST)
    new_today = await Lead.find({
        **base_query,
        "created_at": {"$gte": today_start_utc, "$lt": today_end_utc}
    }).count()

    # Follow-ups today (IST)
    follow_ups_today = await Lead.find({
        **base_query,
        "follow_up_date": {"$gte": today_start_utc, "$lt": today_end_utc}
    }).count()

    # Leads by status
    status_pipeline = [
        {"$match": base_query},
        {"$group": {"_id": "$status", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}}
    ]
    status_result = await get_database().leads.aggregate(status_pipeline).to_list(None)
    leads_by_status = {item["_id"]: item["count"] for item in status_result if item["_id"]}

    # Leads by source
    source_pipeline = [
        {"$match": base_query},
        {"$group": {"_id": "$lead_source", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}}
    ]
    source_result = await get_database().leads.aggregate(source_pipeline).to_list(None)
    leads_by_source = {item["_id"]: item["count"] for item in source_result if item["_id"]}

    # Leads by service requested
    service_pipeline = [
        {"$match": {**base_query, "service_requested": {"$ne": None, "$nin": ["", None]}}},
        {"$group": {"_id": "$service_requested", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}}
    ]
    service_result = await get_database().leads.aggregate(service_pipeline).to_list(None)
    leads_by_service = {item["_id"]: item["count"] for item in service_result if item["_id"]}

    # Daily leads trend — 7-day series for the chart, 30-day series for the band.
    filled_trends = await _daily_lead_counts(base_query, today_start_utc, 7)
    daily_trends_30d = await _daily_lead_counts(base_query, today_start_utc, 30)

    # ============ ENROLLMENT STATS FOR AGENT ============
    # Agent's enrollments are determined by hclhc_spoc field matching agent's full name
    agent_name = current_user.get("full_name", "")

    # 1. Total Enrollments (where agent is HCLHC SPOC)
    enrollment_base_query = {
        "is_deleted": False,
        "hclhc_spoc": {"$regex": f"^{agent_name}$", "$options": "i"}
    }
    total_enrollments = await Enrollment.find(enrollment_base_query).count()

    # 2. New Enrollments Assigned Today (IST)
    # Enrollments created today AND assigned to this agent (hclhc_spoc) with assigned_date today
    new_enrollments_today = await Enrollment.find({
        "is_deleted": False,
        "hclhc_spoc": {"$regex": f"^{agent_name}$", "$options": "i"},
        "created_at": {"$gte": today_start_utc, "$lt": today_end_utc},
        "assigned_date": {"$gte": today_start_utc, "$lt": today_end_utc}
    }).count()

    # 3. Total Enrollments Assigned Today (IST)
    enrollments_assigned_today = await Enrollment.find({
        "is_deleted": False,
        "hclhc_spoc": {"$regex": f"^{agent_name}$", "$options": "i"},
        "$or": [
            {"assigned_date": {"$gte": today_start_utc, "$lt": today_end_utc}},
            {"reassigned_date": {"$gte": today_start_utc, "$lt": today_end_utc}}
        ]
    }).count()

    # 4. Enrollments with Follow-up Today (IST)
    enrollments_followup_today = await Enrollment.find({
        "is_deleted": False,
        "hclhc_spoc": {"$regex": f"^{agent_name}$", "$options": "i"},
        "next_follow_up_date": {"$gte": today_start_utc, "$lt": today_end_utc}
    }).count()

    return {
        "total_leads": total_leads,
        "unique_leads": total_leads,
        "duplicate_leads": 0,                 # duplicates are managed at the org level, not per-agent
        "total_leads_all": total_leads,
        "unique_users": 0,
        "new_leads_today": new_today,
        "connected_leads": 0,
        "follow_ups_today": follow_ups_today,
        "leads_by_status": leads_by_status,
        "leads_by_source": leads_by_source,
        "leads_by_service": leads_by_service,
        "daily_trends": filled_trends,
        "daily_trends_30d": daily_trends_30d,
        # Enrollment stats for agent
        "total_enrollments": total_enrollments,
        "new_enrollments_today": new_enrollments_today,
        "enrollments_assigned_today": enrollments_assigned_today,
        "enrollments_followup_today": enrollments_followup_today
    }


@router.get("/summary-data")
async def get_summary_data(
    summary_type: str = "overall",
    agent_id: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Get data for AI summary generation
    """
    # Build query conditions
    conditions = [{"$or": [{"is_deleted": False}, {"is_deleted": {"$exists": False}}]}]

    # Filter by agent if specified
    if agent_id:
        conditions.append({"assigned_to": agent_id})

    # Filter by date range: IST calendar days, "To" day inclusive
    d_from, d_to = parse_ymd(date_from), parse_ymd(date_to)
    if d_from:
        conditions.append({"created_at": {"$gte": ist_day_start_utc(d_from)}})
    if d_to:
        conditions.append({"created_at": {"$lt": ist_day_start_utc(d_to) + timedelta(days=1)}})

    # Combine all conditions
    base_query = {"$and": conditions} if len(conditions) > 1 else conditions[0]

    # Get leads
    leads = await Lead.find(base_query).to_list()

    # Calculate summary stats
    total = len(leads)
    status_counts = {}
    source_counts = {}
    service_counts = {}

    for lead in leads:
        status = lead.status if lead.status else "Unknown"
        status_counts[status] = status_counts.get(status, 0) + 1

        source = lead.lead_source if lead.lead_source else "Unknown"
        source_counts[source] = source_counts.get(source, 0) + 1

        if lead.service_requested:
            service = lead.service_requested
            service_counts[service] = service_counts.get(service, 0) + 1

    # Get agent name if filtered
    agent_name = None
    if agent_id:
        agent = await User.get(agent_id)
        if agent:
            agent_name = agent.full_name

    return {
        "total_leads": total,
        "status_distribution": status_counts,
        "source_distribution": source_counts,
        "service_distribution": service_counts,
        "agent_name": agent_name,
        "date_range": {"from": date_from, "to": date_to}
    }


@router.post("/summaries")
async def save_summary(
    request: SummaryCreateRequest,
    current_user: dict = Depends(get_current_user)
):
    """
    Save a generated summary
    """
    summary = Summary(
        summary_type=SummaryType(request.summary_type),
        content=request.content,
        agent_id=request.agent_id,
        agent_name=request.agent_name,
        summary_date=request.summary_date,
        total_leads=request.total_leads,
        status_distribution=request.status_distribution,
        source_distribution=request.source_distribution,
        service_distribution=request.service_distribution,
        activity_metrics=request.activity_metrics,
        lead_details=request.lead_details,
        created_by=current_user["user_id"],
        created_by_name=current_user["full_name"]
    )

    await summary.insert()

    logger.info(f"Summary saved by {current_user['email']}")

    return {
        "id": str(summary.id),
        "message": "Summary saved successfully"
    }


@router.get("/summaries")
async def get_summaries(
    limit: int = 20,
    agent_id: Optional[str] = None,
    summary_type: Optional[str] = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Get stored summaries, sorted by latest date.
    Agents can only see their own summaries.
    Admins can see all summaries or filter by agent_id.
    """
    is_admin = current_user.get("role") in ["admin", "super_admin"]

    # Build query
    query = {}

    # Access control: agents can only see their own summaries
    if not is_admin:
        query["agent_id"] = current_user["user_id"]
    elif agent_id:
        # Admin filtering by specific agent
        query["agent_id"] = agent_id

    # Optional filter by summary type
    if summary_type:
        query["summary_type"] = SummaryType(summary_type)

    summaries = await Summary.find(query).sort("-created_at").limit(limit).to_list()

    return {
        "summaries": [
            {
                "id": str(s.id),
                "summary_type": s.summary_type.value,
                "content": s.content,
                "agent_id": s.agent_id,
                "agent_name": s.agent_name,
                "summary_date": s.summary_date,
                "total_leads": s.total_leads,
                "status_distribution": s.status_distribution,
                "source_distribution": s.source_distribution,
                "service_distribution": s.service_distribution,
                "activity_metrics": s.activity_metrics,
                "lead_details": s.lead_details,
                "created_at": s.created_at,
                "created_by_name": s.created_by_name
            }
            for s in summaries
        ]
    }


@router.delete("/summaries/{summary_id}")
async def delete_summary(
    summary_id: str,
    current_user: dict = Depends(get_current_admin)
):
    """
    Delete a summary (Admin only)
    """
    summary = await Summary.get(ObjectId(summary_id))
    if not summary:
        raise HTTPException(status_code=404, detail="Summary not found")

    await summary.delete()

    return {"message": "Summary deleted successfully"}


@router.get("/leads-by-status")
async def get_leads_by_status(
    current_user: dict = Depends(get_current_user)
):
    """Get leads grouped by status for charts"""
    base_query = {"$or": [{"is_deleted": False}, {"is_deleted": {"$exists": False}}]}

    status_pipeline = [
        {"$match": base_query},
        {"$group": {"_id": "$status", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}}
    ]
    status_result = await get_database().leads.aggregate(status_pipeline).to_list(None)

    return {
        "data": [
            {"status": item["_id"] or "Unknown", "count": item["count"]}
            for item in status_result
        ]
    }


@router.get("/leads-by-source")
async def get_leads_by_source(
    current_user: dict = Depends(get_current_user)
):
    """Get leads grouped by source for charts"""
    base_query = {"$or": [{"is_deleted": False}, {"is_deleted": {"$exists": False}}]}

    source_pipeline = [
        {"$match": base_query},
        {"$group": {"_id": "$lead_source", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}}
    ]
    source_result = await get_database().leads.aggregate(source_pipeline).to_list(None)

    return {
        "data": [
            {"source": item["_id"] or "Unknown", "count": item["count"]}
            for item in source_result
        ]
    }


@router.get("/agent-activity")
async def get_agent_activity(
    agent_id: Optional[str] = None,
    date: Optional[str] = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Get comprehensive agent activity for a specific date.
    Includes leads and enrollments: assignments, actions, and follow-ups.

    Returns:
    - leads_assignment: new leads, reassigned in/out
    - enrollments_assignment: new enrollments, reassigned in/out
    - followups: leads and enrollments with follow-ups due
    - lead_actions: all actions from audit_logs
    - enrollment_actions: all actions from enrollment_audit_logs
    - summary: aggregate stats for dashboard cards
    """
    # Default to current user's ID if not provided
    if not agent_id:
        agent_id = current_user["user_id"]

    # Default to today if date not provided
    if not date:
        date = today_ist().strftime("%Y-%m-%d")

    # Access control: agents can only see their own data
    is_admin = current_user.get("role") in ["admin", "super_admin"]
    if not is_admin and current_user["user_id"] != agent_id:
        raise HTTPException(
            status_code=403,
            detail="You can only view your own activity"
        )

    # The picked date is an IST calendar day -> UTC bounds (timestamps in DB are UTC)
    try:
        target_date = datetime.strptime(date, "%Y-%m-%d")
        date_start, date_end = ist_range_utc(target_date.date())
        logger.info(f"Agent activity query: {date} -> UTC range {date_start} to {date_end}")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")

    # Get agent info
    agent = await User.get(ObjectId(agent_id))
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    agent_name = agent.full_name
    db = get_database()

    logger.info(f"=== AGENT ACTIVITY DEBUG ===")
    logger.info(f"Agent ID: {agent_id}, Agent Name: {agent_name}")
    logger.info(f"Date: {date}, UTC Range: {date_start} to {date_end}")

    # =============================================
    # SECTION 1: LEADS ASSIGNMENT
    # =============================================

    # New leads: created on this date AND assigned to agent
    new_leads_query = {
        "$or": [{"is_deleted": False}, {"is_deleted": {"$exists": False}}],
        "assigned_to": agent_id,
        "created_at": {"$gte": date_start, "$lt": date_end}
    }
    logger.info(f"New leads query: {new_leads_query}")
    new_leads = await Lead.find(new_leads_query).to_list()
    logger.info(f"New leads found: {len(new_leads)}")
    new_leads_list = [
        {
            "lead_id": lead.lead_id,
            "name": lead.name or "Unknown",
            "phone": lead.phone_number,
            "status": lead.status if lead.status else "New",
            "lead_source": lead.lead_source if lead.lead_source else None,
            "created_at": lead.created_at.isoformat() if lead.created_at else None
        }
        for lead in new_leads
    ]

    # Reassigned TO this agent (from audit logs)
    reassigned_to_agent_query = {
        "timestamp": {"$gte": date_start, "$lt": date_end},
        "changes": {
            "$elemMatch": {
                "field": {"$in": ["assigned_to", "reassign_to"]},
                "new_value": agent_id
            }
        }
    }
    reassigned_to_logs = await AuditLog.find(reassigned_to_agent_query).to_list()
    logger.info(f"Reassigned TO agent logs found: {len(reassigned_to_logs)}")

    # Get unique lead IDs (avoid duplicates)
    reassigned_to_lead_ids = set()
    reassigned_to_agent_list = []
    for log in reassigned_to_logs:
        if log.lead_id in reassigned_to_lead_ids:
            continue
        reassigned_to_lead_ids.add(log.lead_id)

        # Get lead info
        lead = await Lead.find_one({"lead_id": log.lead_id})
        lead_name = lead.name if lead else log.lead_id
        lead_status = lead.status if lead and lead.status else "N/A"

        reassigned_to_agent_list.append({
            "lead_id": log.lead_id,
            "name": lead_name or log.lead_id,
            "status": lead_status,
            "reassigned_at": log.timestamp.isoformat() if log.timestamp else None
        })

    # Reassigned FROM this agent (audit logs where agent's ID was old value)
    reassigned_from_agent_query = {
        "timestamp": {"$gte": date_start, "$lt": date_end},
        "changes": {
            "$elemMatch": {
                "field": {"$in": ["assigned_to", "reassign_to"]},
                "old_value": agent_id
            }
        }
    }
    reassigned_from_logs = await AuditLog.find(reassigned_from_agent_query).to_list()
    logger.info(f"Reassigned FROM agent logs found: {len(reassigned_from_logs)}")

    reassigned_from_lead_ids = set()
    reassigned_from_agent_list = []
    for log in reassigned_from_logs:
        if log.lead_id in reassigned_from_lead_ids:
            continue
        reassigned_from_lead_ids.add(log.lead_id)

        lead = await Lead.find_one({"lead_id": log.lead_id})
        lead_name = lead.name if lead else log.lead_id
        lead_status = lead.status if lead and lead.status else "N/A"

        reassigned_from_agent_list.append({
            "lead_id": log.lead_id,
            "name": lead_name or log.lead_id,
            "status": lead_status,
            "reassigned_at": log.timestamp.isoformat() if log.timestamp else None
        })

    # =============================================
    # SECTION 2: ENROLLMENTS ASSIGNMENT
    # =============================================

    # New enrollments: created on this date AND hclhc_spoc = agent name
    new_enrollments_query = {
        "is_deleted": False,
        "hclhc_spoc": {"$regex": f"^{agent_name}$", "$options": "i"},
        "created_at": {"$gte": date_start, "$lt": date_end}
    }
    new_enrollments = await Enrollment.find(new_enrollments_query).to_list()
    new_enrollments_list = [
        {
            "enrollment_id": e.enrollment_id,
            "name": e.name or e.subscriber_name or "Unknown",
            "phone": e.phone_number,
            "connect_status": e.connect_status.value if e.connect_status else None,
            "service_enrolled": e.service_enrolled,
            "created_at": e.created_at.isoformat() if e.created_at else None
        }
        for e in new_enrollments
    ]

    # Reassigned TO agent (enrollment audit logs - hclhc_spoc changed to this agent's name)
    enr_reassigned_to_query = {
        "timestamp": {"$gte": date_start, "$lt": date_end},
        "changes": {
            "$elemMatch": {
                "field": {"$in": ["hclhc_spoc", "assigned_to"]},
                "new_value": {"$regex": f"^{agent_name}$", "$options": "i"}
            }
        }
    }
    enr_reassigned_to_logs = await EnrollmentAuditLog.find(enr_reassigned_to_query).to_list()
    logger.info(f"Enrollment reassigned TO agent logs found: {len(enr_reassigned_to_logs)}")

    # Get unique enrollment IDs
    enr_reassigned_to_ids = set()
    enr_reassigned_to_list = []
    for log in enr_reassigned_to_logs:
        if log.enrollment_id in enr_reassigned_to_ids:
            continue
        enr_reassigned_to_ids.add(log.enrollment_id)

        enrollment = await Enrollment.find_one({"enrollment_id": log.enrollment_id})
        enr_name = (enrollment.name or enrollment.subscriber_name) if enrollment else log.enrollment_id

        enr_reassigned_to_list.append({
            "enrollment_id": log.enrollment_id,
            "name": enr_name or log.enrollment_id,
            "connect_status": enrollment.connect_status.value if enrollment and enrollment.connect_status else None,
            "reassigned_at": log.timestamp.isoformat() if log.timestamp else None
        })

    # Reassigned FROM agent (enrollment audit logs)
    enr_reassigned_from_query = {
        "timestamp": {"$gte": date_start, "$lt": date_end},
        "changes": {
            "$elemMatch": {
                "field": {"$in": ["hclhc_spoc", "assigned_to"]},
                "old_value": {"$regex": f"^{agent_name}$", "$options": "i"}
            }
        }
    }
    enr_reassigned_from_logs = await EnrollmentAuditLog.find(enr_reassigned_from_query).to_list()
    logger.info(f"Enrollment reassigned FROM agent logs found: {len(enr_reassigned_from_logs)}")

    enr_reassigned_from_ids = set()
    enr_reassigned_from_list = []
    for log in enr_reassigned_from_logs:
        if log.enrollment_id in enr_reassigned_from_ids:
            continue
        enr_reassigned_from_ids.add(log.enrollment_id)

        enrollment = await Enrollment.find_one({"enrollment_id": log.enrollment_id})
        enr_name = (enrollment.name or enrollment.subscriber_name) if enrollment else log.enrollment_id

        enr_reassigned_from_list.append({
            "enrollment_id": log.enrollment_id,
            "name": enr_name or log.enrollment_id,
            "connect_status": enrollment.connect_status.value if enrollment and enrollment.connect_status else None,
            "reassigned_at": log.timestamp.isoformat() if log.timestamp else None
        })

    # =============================================
    # SECTION 3: FOLLOW-UPS DUE
    # =============================================

    # Lead follow-ups due on this date
    lead_followups_query = {
        "$or": [{"is_deleted": False}, {"is_deleted": {"$exists": False}}],
        "assigned_to": agent_id,
        "follow_up_date": {"$gte": date_start, "$lt": date_end}
    }
    leads_with_followups = await Lead.find(lead_followups_query).to_list()
    lead_followups_list = []
    for lead in leads_with_followups:
        is_overdue = False
        if lead.follow_up_date:
            # Check if follow-up time has passed
            now = datetime.utcnow()
            if lead.follow_up_date < now:
                is_overdue = True

        lead_followups_list.append({
            "lead_id": lead.lead_id,
            "name": lead.name or "Unknown",
            "status": lead.status if lead.status else "Unknown",
            "follow_up_time": lead.follow_up_date.isoformat() if lead.follow_up_date else None,
            "is_overdue": is_overdue
        })

    # Enrollment follow-ups due on this date
    enr_followups_query = {
        "is_deleted": False,
        "hclhc_spoc": {"$regex": f"^{agent_name}$", "$options": "i"},
        "next_follow_up_date": {"$gte": date_start, "$lt": date_end}
    }
    enrollments_with_followups = await Enrollment.find(enr_followups_query).to_list()
    enr_followups_list = [
        {
            "enrollment_id": e.enrollment_id,
            "name": e.name or e.subscriber_name or "Unknown",
            "connect_status": e.connect_status.value if e.connect_status else None,
            "next_follow_up_date": e.next_follow_up_date.isoformat() if e.next_follow_up_date else None
        }
        for e in enrollments_with_followups
    ]

    # =============================================
    # SECTION 4: LEAD ACTIONS (from audit_logs)
    # =============================================

    lead_audit_query = {
        "user_id": agent_id,
        "timestamp": {"$gte": date_start, "$lt": date_end}
    }
    logger.info(f"Lead audit query: {lead_audit_query}")
    lead_audit_logs = await AuditLog.find(lead_audit_query).sort("timestamp").to_list()
    logger.info(f"Lead audit logs found: {len(lead_audit_logs)}")

    # Categorize actions
    lead_action_counts = {
        "status_changes": 0,
        "comments_added": 0,
        "calls_logged": 0,
        "field_updates": 0
    }

    lead_action_details = []
    unique_leads_worked = set()

    for log in lead_audit_logs:
        unique_leads_worked.add(log.lead_id)

        # Get lead name
        lead = await Lead.find_one({"lead_id": log.lead_id})
        lead_name = lead.name if lead else "Unknown"

        # Determine action type
        action_type = log.action.value if log.action else "updated"

        # Count by type
        if log.action == AuditAction.STATUS_CHANGED:
            lead_action_counts["status_changes"] += 1
        elif log.action == AuditAction.CALL_ADDED:
            lead_action_counts["calls_logged"] += 1
        else:
            # Check changes for comments
            has_comment = any(c.get("field") == "comments" for c in log.changes)
            if has_comment:
                lead_action_counts["comments_added"] += 1
            else:
                lead_action_counts["field_updates"] += 1

        lead_action_details.append({
            "lead_id": log.lead_id,
            "lead_name": lead_name,
            "action_type": action_type,
            "changes": log.changes,
            "timestamp": log.timestamp.isoformat() if log.timestamp else None
        })

    # =============================================
    # SECTION 5: ENROLLMENT ACTIONS (from enrollment_audit_logs)
    # =============================================

    # Query by user_id or user_name for enrollment audit logs
    enr_audit_query = {
        "$or": [
            {"user_id": agent_id},
            {"user_name": {"$regex": f"^{agent_name}$", "$options": "i"}}
        ],
        "timestamp": {"$gte": date_start, "$lt": date_end}
    }
    logger.info(f"Enrollment audit query: {enr_audit_query}")
    enr_audit_logs = await EnrollmentAuditLog.find(enr_audit_query).sort("timestamp").to_list()
    logger.info(f"Enrollment audit logs found: {len(enr_audit_logs)}")

    enr_action_counts = {
        "status_changes": 0,
        "follow_ups_added": 0,
        "field_updates": 0
    }

    enr_action_details = []
    unique_enrollments_worked = set()

    for log in enr_audit_logs:
        unique_enrollments_worked.add(log.enrollment_id)

        # Get enrollment name
        enrollment = await Enrollment.find_one({"enrollment_id": log.enrollment_id})
        enr_name = enrollment.name or enrollment.subscriber_name if enrollment else "Unknown"

        action_type = log.action.value if log.action else "updated"

        # Count by type
        if log.action == EnrollmentAuditAction.STATUS_CHANGED:
            enr_action_counts["status_changes"] += 1
        elif log.action == EnrollmentAuditAction.FOLLOW_UP_ADDED:
            enr_action_counts["follow_ups_added"] += 1
        else:
            enr_action_counts["field_updates"] += 1

        enr_action_details.append({
            "enrollment_id": log.enrollment_id,
            "enrollment_name": enr_name,
            "action_type": action_type,
            "changes": log.changes,
            "timestamp": log.timestamp.isoformat() if log.timestamp else None
        })

    # =============================================
    # SECTION 6: TOTAL PORTFOLIO (all leads/enrollments with agent)
    # =============================================

    # Total leads currently assigned to agent (no date filter - their portfolio)
    total_leads_with_agent = await Lead.find({
        "$or": [{"is_deleted": False}, {"is_deleted": {"$exists": False}}],
        "assigned_to": agent_id
    }).count()
    logger.info(f"Total leads with agent: {total_leads_with_agent}")

    # Total enrollments with agent as HCLHC SPOC (no date filter)
    total_enrollments_with_agent = await Enrollment.find({
        "is_deleted": False,
        "hclhc_spoc": {"$regex": f"^{agent_name}$", "$options": "i"}
    }).count()
    logger.info(f"Total enrollments with agent: {total_enrollments_with_agent}")

    # =============================================
    # SECTION 7: SUMMARY STATS
    # =============================================

    summary = {
        # Portfolio totals (all leads/enrollments with this agent)
        "total_leads_with_agent": total_leads_with_agent,
        "total_enrollments_with_agent": total_enrollments_with_agent,
        # Activity on selected date
        "total_leads_worked": len(unique_leads_worked),
        "total_enrollments_worked": len(unique_enrollments_worked),
        "new_leads_assigned": len(new_leads_list),
        "leads_reassigned_in": len(reassigned_to_agent_list),
        "leads_reassigned_out": len(reassigned_from_agent_list),
        "new_enrollments_assigned": len(new_enrollments_list),
        "enrollments_reassigned_in": len(enr_reassigned_to_list),
        "enrollments_reassigned_out": len(enr_reassigned_from_list),
        "total_lead_actions": len(lead_audit_logs),
        "total_enrollment_actions": len(enr_audit_logs),
        "followups_due_leads": len(lead_followups_list),
        "followups_due_enrollments": len(enr_followups_list)
    }

    logger.info(f"=== AGENT ACTIVITY SUMMARY ===")
    logger.info(f"Summary: {summary}")

    # Build response
    return {
        "agent_id": agent_id,
        "agent_name": agent_name,
        "date": date,

        "leads_assignment": {
            "new_leads": new_leads_list,
            "reassigned_to_agent": reassigned_to_agent_list,
            "reassigned_from_agent": reassigned_from_agent_list
        },

        "enrollments_assignment": {
            "new_enrollments": new_enrollments_list,
            "reassigned_to_agent": enr_reassigned_to_list,
            "reassigned_from_agent": enr_reassigned_from_list
        },

        "followups": {
            "leads": lead_followups_list,
            "enrollments": enr_followups_list
        },

        "lead_actions": {
            "total_actions": len(lead_audit_logs),
            "by_type": lead_action_counts,
            "details": lead_action_details
        },

        "enrollment_actions": {
            "total_actions": len(enr_audit_logs),
            "by_type": enr_action_counts,
            "details": enr_action_details
        },

        "summary": summary
    }


@router.get("/my-tasks")
async def get_my_tasks(current_user: dict = Depends(get_current_user)):
    """
    Unified "My Tasks" worklist for the current user (any role sees their own):
    the ONE next thing to do per person — an earliest-due care step (where they
    are the enrollment's HCLHC SPOC) or a due lead follow-up (assigned/reassigned
    to them). Window = overdue OR due within the next 7 days. No far-future
    recurring steps. Additive, read-only.
    """
    uid = current_user["user_id"]
    user_name = (current_user.get("full_name") or "").strip()
    today = today_ist()
    cutoff = today + timedelta(days=7)

    def _due_info(dt):
        """Return (date, is_overdue, in_window) for a due datetime."""
        if not isinstance(dt, datetime):
            return None, False, False
        d = ist_date(dt)
        return d, (d < today), (d <= cutoff)

    from app.routers.enrollments import resume_due_pauses
    await resume_due_pauses()
    items = []

    # --- CARE STEPS: earliest pending step on the user's SPOC enrollments ---
    if user_name:
        spoc_enrollments = await Enrollment.find({
            "is_deleted": False,
            "hclhc_spoc": {"$regex": f"^{re.escape(user_name)}$", "$options": "i"},
            "journey_status": "active",
            "do_not_contact": {"$ne": True},
            "journey": {"$exists": True, "$ne": []},
        }).to_list()
        for enr in spoc_enrollments:
            journey = enr.journey or []
            pending = [s for s in journey if s.get("status") == "pending" and isinstance(s.get("planned_date"), datetime)]
            if not pending:
                continue
            nxt = min(pending, key=lambda s: s["planned_date"])
            due_date, is_overdue, in_window = _due_info(nxt.get("planned_date"))
            if not in_window:
                continue  # earliest pending is far-future -> not a task yet
            done = sum(1 for s in journey if s.get("status") == "done")
            items.append({
                "task_type": "care_step",
                "person_name": enr.subscriber_name or enr.name,
                "phone_number": enr.phone_number,
                "record_id": enr.enrollment_id,
                "enrollment_id": enr.enrollment_id,
                "lead_id": None,
                "step_id": nxt.get("step_id"),
                "action_name": nxt.get("name"),
                "step_type": nxt.get("step_type"),
                "service": enr.service_enrolled,
                "due_date": nxt.get("planned_date"),
                "is_overdue": is_overdue,
                "done": done,
                "total": len(journey),
            })

    # --- LEAD FOLLOW-UPS: due follow-ups on the user's assigned/reassigned leads ---
    # Only ACTIVE follow-up statuses belong to the agent. Closed/outreach statuses
    # (Not Interested, Lead Closed-No Response) are Admin outreach and must NOT
    # appear here; Enrolled -> care step; Duplicate -> hidden.
    # Same rule as the Leads page "Follow-ups Today" card: any open lead
    # (Enquiry Lead included) that this person owns now.
    from app.routers.leads import CLOSED_LEAD_STATUSES, owned_by
    lead_query = {
        "is_deleted": False,
        "duplicate_status": {"$in": [None, "not_duplicate"]},
        "status": {"$nin": CLOSED_LEAD_STATUSES},
        "follow_up_date": {"$ne": None},
        **owned_by(uid),
    }
    lead_tasks = await Lead.find(lead_query).to_list()
    for lead in lead_tasks:
        due_date, is_overdue, in_window = _due_info(lead.follow_up_date)
        if not in_window:
            continue
        items.append({
            "task_type": "lead_follow_up",
            "person_name": lead.name,
            "phone_number": lead.phone_number,
            "record_id": lead.lead_id,
            "enrollment_id": None,
            "lead_id": lead.lead_id,
            "step_id": None,
            "action_name": "Follow-up",
            "step_type": "Call",
            "service": lead.service_requested,
            "status": lead.status,
            "due_date": lead.follow_up_date,
            "is_overdue": is_overdue,
            "done": None,
            "total": None,
        })

    items.sort(key=lambda x: (x["due_date"] or datetime.max))
    overdue = sum(1 for i in items if i["is_overdue"])
    due_today = sum(1 for i in items if isinstance(i["due_date"], datetime) and ist_date(i["due_date"]) == today)
    upcoming = len(items) - overdue - due_today
    lead_due_today = sum(1 for i in items if i["task_type"] == "lead_follow_up"
                         and isinstance(i["due_date"], datetime) and ist_date(i["due_date"]) == today)
    return {
        "items": items,
        "total": len(items),
        "counts": {"overdue": overdue, "due_today": due_today, "upcoming": upcoming,
                   "lead_due_today": lead_due_today, "care_due_today": due_today - lead_due_today},
    }


@router.get("/scorecard")
async def get_scorecard(
    user_id: Optional[str] = None,
    start: Optional[str] = None,
    end: Optional[str] = None,
    team: bool = False,
    current_user: dict = Depends(get_current_user),
):
    """
    Structured, server-computed scorecard across three journeys (Lead, Care,
    Outreach). Access control: non-admins are forced to their own scope and get
    no Outreach section. Admin/super-admin may pass any user_id or team=true.
    No row caps.
    """
    from app.utils.mis_helpers import parse_dt as _pd

    role = current_user.get("role")
    is_admin = role in ("admin", "super_admin")
    include_outreach = is_admin

    # ---- scope ----
    if not is_admin:
        team = False
        target_uid = current_user["user_id"]
        target_name = current_user.get("full_name", "")
        mode = "self"
    elif team:
        target_uid = None
        target_name = None
        mode = "team"
    elif user_id:
        u = await User.get(user_id)
        target_uid = user_id
        target_name = u.full_name if u else ""
        mode = "user"
    else:
        target_uid = current_user["user_id"]
        target_name = current_user.get("full_name", "")
        mode = "self"

    # ---- date range (IST calendar -> UTC boundaries) ----
    ist_today = (datetime.utcnow() + IST_OFFSET).date()
    try:
        sd = datetime.strptime(start, "%Y-%m-%d").date() if start else ist_today
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid start (YYYY-MM-DD)")
    try:
        ed = datetime.strptime(end, "%Y-%m-%d").date() if end else sd
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid end (YYYY-MM-DD)")
    start_utc = datetime(sd.year, sd.month, sd.day) - IST_OFFSET
    end_utc = datetime(ed.year, ed.month, ed.day) + timedelta(days=1) - IST_OFFSET

    def in_range(dt):
        d = _pd(dt)
        return d is not None and start_utc <= d < end_utc

    def _v(x):
        return x.value if hasattr(x, "value") else x

    # ================= ① LEAD JOURNEY =================
    assign_and = [{"is_deleted": False}]
    if not team:
        assign_and.append({"$or": [{"assigned_to": target_uid}, {"reassign_to": target_uid}]})
    assign_and.append({"$or": [
        {"assigned_date": {"$gte": start_utc, "$lt": end_utc}},
        {"reassigned_date": {"$gte": start_utc, "$lt": end_utc}},
    ]})
    assigned_leads = await Lead.find({"$and": assign_and}).to_list()
    status_bifurcation = {}
    for l in assigned_leads:
        s = _v(l.status) or "-"
        status_bifurcation[s] = status_bifurcation.get(s, 0) + 1

    # follow-ups done = calls in range on the user's leads
    calls_q = {"is_deleted": False}
    if not team:
        calls_q["$or"] = [{"assigned_to": target_uid}, {"reassign_to": target_uid}]
    user_leads = await Lead.find(calls_q).to_list()
    follow_ups_done = 0
    for l in user_leads:
        for c in (l.calls or []):
            if in_range(c.get("date_time")):
                follow_ups_done += 1

    # closed / enrolled via audit log (status change by this user, in range)
    def audit_query(new_values):
        q = {
            "timestamp": {"$gte": start_utc, "$lt": end_utc},
            "changes": {"$elemMatch": {"field": "status", "new_value": {"$in": new_values}}},
        }
        if not team:
            q["$or"] = [{"user_id": target_uid}, {"user_name": target_name}]
        return q

    closed_logs = await AuditLog.find(audit_query(["Not Interested", "Lead Closed-No Response"])).to_list()
    closed_lead_ids = list({lg.lead_id for lg in closed_logs})
    closed_list, by_reason = [], {}
    if closed_lead_ids:
        cl_leads = await Lead.find({"lead_id": {"$in": closed_lead_ids}}).to_list()
        for l in cl_leads:
            reason = _v(l.reason_for_no_sale) or "Not specified"
            by_reason[reason] = by_reason.get(reason, 0) + 1
            closed_list.append({
                "lead_id": l.lead_id, "name": l.name, "status": _v(l.status),
                "reason": reason, "reason_other": getattr(l, "reason_for_no_sale_other", None),
            })
    enrolled_logs = await AuditLog.find(audit_query(["Enrolled"])).to_list()
    enrolled_count = len({lg.lead_id for lg in enrolled_logs})

    lead_journey = {
        "assigned": len(assigned_leads),
        "status_bifurcation": status_bifurcation,
        "follow_ups_done": follow_ups_done,
        "closed": {"total": len(closed_list), "by_reason": by_reason, "list": closed_list},
        "enrolled": enrolled_count,
    }

    # ================= ② CARE JOURNEY =================
    enr_q = {"is_deleted": False, "journey_status": "active"}
    if not team:
        enr_q["hclhc_spoc"] = {"$regex": f"^{re.escape(target_name)}$", "$options": "i"}
    care_enrollments = await Enrollment.find(enr_q).to_list()
    steps_due = steps_done = steps_overdue = steps_skipped = 0
    buckets = {"early": 0, "mid": 0, "near_done": 0}
    journeys_completed = 0
    for e in care_enrollments:
        journey = e.journey or []
        total = len(journey)
        done = 0
        for s in journey:
            st = s.get("status")
            if st == "done":
                done += 1
                if in_range(s.get("completed_date")):
                    steps_done += 1
            elif st == "skipped":
                steps_skipped += 1
            elif st == "pending":
                pd = _pd(s.get("planned_date"))
                if in_range(s.get("planned_date")):
                    steps_due += 1
                if pd and ist_date(pd) < ist_today:
                    steps_overdue += 1
        if total:
            pct = done / total
            if pct <= 0.33:
                buckets["early"] += 1
            elif pct <= 0.66:
                buckets["mid"] += 1
            else:
                buckets["near_done"] += 1
            if done == total and any(in_range(s.get("completed_date")) for s in journey):
                journeys_completed += 1

    conv_q = {"is_deleted": False, "converted_to_lead_id": {"$ne": None},
              "journey_stopped_at": {"$gte": start_utc, "$lt": end_utc}}
    if not team:
        conv_q["hclhc_spoc"] = {"$regex": f"^{re.escape(target_name)}$", "$options": "i"}
    conversions = await Enrollment.find(conv_q).count()

    care_journey = {
        "patients": len(care_enrollments),
        "steps_due": steps_due, "steps_done": steps_done,
        "steps_overdue": steps_overdue, "steps_skipped": steps_skipped,
        "buckets": buckets,
        "conversions": conversions,
        "journeys_completed": journeys_completed,
    }

    # ================= ③ OUTREACH JOURNEY (admin only) =================
    outreach = None
    if include_outreach:
        oleads = await Lead.find({
            "is_deleted": False, "journey_status": "active",
            "journey": {"$exists": True, "$ne": []},
        }).to_list()
        t_done = t_pending = t_overdue = 0
        for l in oleads:
            for s in (l.journey or []):
                st = s.get("status")
                if st == "done" and in_range(s.get("completed_date")):
                    t_done += 1
                elif st == "pending":
                    t_pending += 1
                    pd = _pd(s.get("planned_date"))
                    if pd and ist_date(pd) < ist_today:
                        t_overdue += 1
        re_engaged = await Lead.find({
            "is_deleted": False, "journey_stopped_reason": "Re-engaged",
            "journey_stopped_at": {"$gte": start_utc, "$lt": end_utc},
        }).count()
        outreach = {
            "touchpoints_done": t_done, "touchpoints_pending": t_pending,
            "touchpoints_overdue": t_overdue, "re_engaged": re_engaged,
        }

    return {
        "scope": {
            "mode": mode, "user_id": target_uid, "user_name": target_name,
            "start": sd.isoformat(), "end": ed.isoformat(),
            "include_outreach": include_outreach,
        },
        "lead": lead_journey,
        "care": care_journey,
        "outreach": outreach,
    }


# =============================================================================
# Activity Log: who did what, when - across Leads and Enrollments
# =============================================================================
def _activity_window(start: Optional[str], end: Optional[str]):
    """IST calendar days start..end (default: today) -> (start_date, end_date, utc_from, utc_to)."""
    sd = parse_ymd(start) or today_ist()
    ed = parse_ymd(end) or sd
    if ed < sd:
        raise HTTPException(status_code=400, detail="End date is before start date")
    f, t = ist_range_utc(sd, ed)
    return sd, ed, f, t


@router.get("/activity-summary")
async def get_activity_summary(
    start: Optional[str] = None,
    end: Optional[str] = None,
    current_user: dict = Depends(get_current_admin),
):
    """Per-person activity counts for IST days start..end (default today)."""
    from app.services.activity_log import collect_activity, summarize_by_person, summary_columns
    sd, ed, f, t = _activity_window(start, end)
    rows = await collect_activity(f, t)
    people = summarize_by_person(rows)
    return {
        "start": sd.isoformat(), "end": ed.isoformat(),
        "columns": summary_columns(people),
        "people": people,
        "total_actions": len(rows),
    }


@router.get("/activity-log/export")
async def export_activity_log(
    start: Optional[str] = None,
    end: Optional[str] = None,
    current_user: dict = Depends(get_current_admin),
):
    """Activity Log MIS: Summary (per person) + Activity Log (one row per action), IST."""
    import io
    from openpyxl import Workbook
    from fastapi.responses import StreamingResponse
    from app.utils.excel_export import (
        write_headers, write_row, finalize, summary_sheet, summary_kv,
    )
    from app.services.activity_log import collect_activity, summarize_by_person

    sd, ed, f, t = _activity_window(start, end)
    rows = await collect_activity(f, t)
    people = summarize_by_person(rows)

    wb = Workbook()
    wb.remove(wb.active)
    sm = summary_sheet(wb, "Activity Log MIS")
    summary_kv(sm, "Period (IST)", f"{sd.strftime('%d %b %Y')} to {ed.strftime('%d %b %Y')}")
    summary_kv(sm, "Generated at", now_ist(), dt=True)
    summary_kv(sm, "Total actions", len(rows))
    summary_kv(sm, "People active", len(people))

    # By Person: Lead columns together, Enrollment columns together, split by service
    from openpyxl.styles import Alignment, Font, PatternFill
    from app.services.activity_log import LEAD_COLUMNS, ENR_COLUMNS, by_person_and_service
    ws_p = wb.create_sheet("By Person")
    ws_p.sheet_properties.outlinePr.summaryBelow = False
    nL, nE = len(LEAD_COLUMNS), len(ENR_COLUMNS)
    tot_c = 3 + nL + nE
    period = f"Period (IST): {sd.strftime('%d %b %Y')} to {ed.strftime('%d %b %Y')}"
    ws_p.cell(row=1, column=1, value=period).font = Font(bold=True, size=12)
    lead_fill, enr_fill = PatternFill("solid", fgColor="DCE6F7"), PatternFill("solid", fgColor="E2F4EA")
    spoc_fill = PatternFill("solid", fgColor="F2F4F7")
    wrap = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for c1, c2, label, fill in ((3, 2 + nL, "LEADS", lead_fill), (3 + nL, 2 + nL + nE, "ENROLLMENTS", enr_fill)):
        ws_p.merge_cells(start_row=2, start_column=c1, end_row=2, end_column=c2)
        x = ws_p.cell(row=2, column=c1, value=label)
        x.font, x.alignment = Font(bold=True), wrap
        for c in range(c1, c2 + 1):
            ws_p.cell(row=2, column=c).fill = fill
    heads = ["Person", "Service", *LEAD_COLUMNS, *ENR_COLUMNS, "Total actions", "Last activity"]
    for c, h in enumerate(heads, 1):
        x = ws_p.cell(row=3, column=c, value=h)
        x.font, x.alignment = Font(bold=True), wrap
        x.fill = lead_fill if 3 <= c < 3 + nL else enr_fill if 3 + nL <= c < tot_c else PatternFill("solid", fgColor="D6E0EC")
    ws_p.row_dimensions[3].height = 45
    r = 4
    for p in by_person_and_service(rows):
        write_row(ws_p, r, [p["name"], "All services", *p["all"], p["last_activity"]], dt_cols={tot_c + 1})
        for c in range(1, tot_c + 2):
            ws_p.cell(row=r, column=c).font = Font(bold=True)
            ws_p.cell(row=r, column=c).fill = spoc_fill
        r += 1
        for svc, vals in p["services"]:
            write_row(ws_p, r, [None, "   " + svc, *vals, None])
            ws_p.row_dimensions[r].outline_level = 1
            r += 1
    ws_p.freeze_panes = "C4"
    ws_p.column_dimensions["A"].width = 22
    ws_p.column_dimensions["B"].width = 22
    from openpyxl.utils import get_column_letter
    for c in range(3, tot_c + 1):
        ws_p.column_dimensions[get_column_letter(c)].width = 12
    ws_p.column_dimensions[get_column_letter(tot_c + 1)].width = 18

    ws = wb.create_sheet("Activity Log")
    write_headers(ws, ["Date & Time (IST)", "Type", "Record ID", "Customer", "Service",
                       "Owner (today)", "Action", "Field / Item", "From", "To", "Details", "Done By"])
    for r, a in enumerate(rows, 2):
        frm, to = a["from"], a["to"]
        write_row(ws, r, [a["at"], a["type"], a["record_id"], a["customer"], a["service"],
                          a["owner"], a["action"], a["field"],
                          frm if isinstance(frm, (int, float)) or frm is None else str(frm),
                          to if isinstance(to, (int, float)) or to is None else str(to),
                          a.get("details") or None, a["by"] or "Unknown"], dt_cols={1})
    finalize(ws, cap=50)

    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    filename = f"activity_log_mis_{sd.strftime('%Y%m%d')}_{ed.strftime('%Y%m%d')}.xlsx"
    logger.info(f"Activity Log MIS export by {current_user['email']}: {len(rows)} rows")
    return StreamingResponse(
        out,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


# =============================================================================
# Daily SPOC Report (Summaries page): actionable vs acted on, per SPOC
# =============================================================================
class SpocReportRequest(BaseModel):
    start: Optional[str] = None
    end: Optional[str] = None
    user_id: Optional[str] = None
    note: Optional[str] = None


def _report_scope(current_user: dict, user_id: Optional[str]) -> Optional[str]:
    """SPOCs only ever see their own row; admins see everyone or one SPOC."""
    if current_user.get("role") not in ("admin", "super_admin"):
        return current_user["user_id"]
    return user_id or None


@router.get("/spoc-report")
async def get_spoc_report(
    start: Optional[str] = None,
    end: Optional[str] = None,
    user_id: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
):
    from app.services.spoc_report import build_report
    sd, ed, _, _ = _activity_window(start, end)
    return await build_report(sd, ed, only_user_id=_report_scope(current_user, user_id))


@router.get("/spoc-report/export")
async def export_spoc_report(
    start: Optional[str] = None,
    end: Optional[str] = None,
    user_id: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
):
    """Daily SPOC Report MIS: Summary per SPOC, the actionable list, other work, results."""
    import io
    from openpyxl import Workbook
    from fastapi.responses import StreamingResponse
    from app.utils.excel_export import write_headers, write_row, finalize, summary_sheet, summary_kv
    from app.services.spoc_report import build_report

    sd, ed, _, _ = _activity_window(start, end)
    rep = await build_report(sd, ed, only_user_id=_report_scope(current_user, user_id), with_trend=False)
    BUCKET = {"newL": "New lead", "due": "Lead due", "over": "Lead overdue",
              "enrDue": "Enrollment due", "enrOver": "Enrollment overdue"}

    wb = Workbook()
    wb.remove(wb.active)
    sm = summary_sheet(wb, "Daily SPOC Report")
    summary_kv(sm, "Period (IST)", f"{sd.strftime('%d %b %Y')} to {ed.strftime('%d %b %Y')}")
    summary_kv(sm, "Generated at", now_ist(), dt=True)
    summary_kv(sm, "New leads created", rep["headline"]["new_leads_created"])
    summary_kv(sm, "Not yet assigned", rep["headline"]["unassigned"])
    summary_kv(sm, "Total actionable", rep["totals"]["total"])
    summary_kv(sm, "Acted on", rep["totals"]["acted"])

    ws = wb.create_sheet("By SPOC")
    write_headers(ws, ["SPOC", "New leads assigned", "Leads due", "Leads overdue",
                       "Enrollments due", "Enrollments overdue", "Total actionable", "Acted on",
                       "Not acted on", "% acted on", "Enrolled", "Closed (no sale)",
                       "Care steps planned", "Care steps done", "Leads owned now", "Enrollments owned now"])
    for i, r in enumerate(rep["rows"], 2):
        c = r["counts"]
        write_row(ws, i, [r["name"], c["newL"], c["due"], c["over"], c["enrDue"], c["enrOver"],
                          c["total"], c["acted"], c["not"],
                          f"{round(c['acted'] / c['total'] * 100)}%" if c["total"] else "-",
                          r["results"]["enrolled"], r["results"]["closed"],
                          r["care"]["planned"], r["care"]["done"],
                          r["portfolio"]["leads"], r["portfolio"]["enrollments"]])
    finalize(ws)

    ws = wb.create_sheet("Actionable List")
    write_headers(ws, ["SPOC", "Type", "Record ID", "Customer", "Why on the list", "Bucket",
                       "Acted on?", "What was done", "Done by"])
    i = 2
    for r in rep["rows"]:
        for it in r["items"]:
            write_row(ws, i, [r["name"], it["type"].title(), it["id"], it["name"], it["why"],
                              BUCKET.get(it["bucket"], it["bucket"]), "Yes" if it["acted"] else "No",
                              "; ".join(a["what"] for a in it["actions"]),
                              ", ".join(dict.fromkeys(a["by"] for a in it["actions"]))])
            i += 1
    finalize(ws, cap=60)

    ws = wb.create_sheet("Other Work")
    write_headers(ws, ["SPOC", "Type", "Record ID", "Customer", "What was done", "Done by"])
    i = 2
    for r in rep["rows"]:
        for it in r["extra"]:
            write_row(ws, i, [r["name"], it["type"].title(), it["id"], it["name"],
                              "; ".join(a["what"] for a in it["actions"]),
                              ", ".join(dict.fromkeys(a["by"] for a in it["actions"]))])
            i += 1
    finalize(ws, cap=60)

    ws = wb.create_sheet("Results")
    write_headers(ws, ["Done by", "Lead ID", "Customer", "Result", "Reason", "When (IST)"])
    i = 2
    for r in rep["rows"]:
        for x in r["results"]["enrolled_list"]:
            write_row(ws, i, [x["by"], x["id"], x["name"], "Enrolled", None, datetime.fromisoformat(x["at"])], dt_cols={6})
            i += 1
        for x in r["results"]["closed_list"]:
            write_row(ws, i, [x["by"], x["id"], x["name"], x["status"], x["reason"], datetime.fromisoformat(x["at"])], dt_cols={6})
            i += 1
    finalize(ws)

    import io as _io
    out = _io.BytesIO()
    wb.save(out)
    out.seek(0)
    filename = f"spoc_report_{sd.strftime('%Y%m%d')}_{ed.strftime('%Y%m%d')}.xlsx"
    return StreamingResponse(
        out, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


def _report_digest(rep: dict) -> str:
    lines = [f"Period: {rep['start']} to {rep['end']} (IST)",
             f"New leads created: {rep['headline']['new_leads_created']} "
             f"({rep['headline']['unassigned']} not yet assigned)",
             f"All SPOCs: {rep['totals']['total']} actionable, {rep['totals']['acted']} acted on"]
    for r in rep["rows"]:
        c = r["counts"]
        if not c["total"] and not r["results"]["enrolled"] and not r["results"]["closed"]:
            continue
        lines.append(
            f"- {r['name']}: new {c['newL']}, leads due {c['due']}, leads overdue {c['over']}, "
            f"enrollments due {c['enrDue']}, enrollments overdue {c['enrOver']}; "
            f"actionable {c['total']}, acted on {c['acted']}, not acted on {c['not']}; "
            f"not acted by bucket: " + ", ".join(f"{k} {v[0]-v[1]}" for k, v in r["split"].items() if v[0] - v[1]) +
            f"; enrolled {r['results']['enrolled']}, closed {r['results']['closed']}")
    return "\n".join(lines)


@router.post("/spoc-report/ai-note")
async def spoc_report_ai_note(body: SpocReportRequest, current_user: dict = Depends(get_current_user)):
    """A short written note on the report. Numbers come from the server; the AI only describes them."""
    import asyncio
    from app.config import settings
    from app.services.spoc_report import build_report
    if not settings.GEMINI_API_KEY:
        raise HTTPException(status_code=503, detail="The AI note isn't set up on the server yet (GEMINI_API_KEY).")
    import google.generativeai as genai
    genai.configure(api_key=settings.GEMINI_API_KEY)
    sd, ed, _, _ = _activity_window(body.start, body.end)
    rep = await build_report(sd, ed, only_user_id=_report_scope(current_user, body.user_id), with_trend=False)
    prompt = (
        "You write a short note for a maternity-care CRM manager about their SPOCs' follow-up work.\n"
        "Use ONLY the numbers below. Do not invent, estimate or recompute anything; do not add "
        "advice about medicine. Write 3 to 5 short bullet points in plain English: overall "
        "acted-on share, who has the most left and in which bucket, anyone who cleared everything, "
        "and unassigned new leads if any. No headings.\n\n" + _report_digest(rep)
    )
    try:
        model = genai.GenerativeModel("gemini-2.0-flash")
        res = await asyncio.get_running_loop().run_in_executor(None, lambda: model.generate_content(prompt))
        note = (res.text or "").strip()
    except Exception as e:
        logger.error(f"AI note failed: {e}")
        raise HTTPException(status_code=502, detail="The AI service didn't respond. Please try again.")
    return {"note": note}


@router.post("/spoc-report/save")
async def save_spoc_report(body: SpocReportRequest, current_user: dict = Depends(get_current_admin)):
    """Save the report's numbers (and the AI note, if any) so it can be re-opened later."""
    from app.services.spoc_report import build_report
    sd, ed, _, _ = _activity_window(body.start, body.end)
    rep = await build_report(sd, ed, only_user_id=body.user_id or None, with_trend=False)
    snapshot = {
        "start": rep["start"], "end": rep["end"], "headline": rep["headline"], "totals": rep["totals"],
        "rows": [{"name": r["name"], "user_id": r["user_id"], "counts": r["counts"],
                  "results": {k: r["results"][k] for k in ("enrolled", "closed", "closed_reasons")},
                  "care": r["care"], "portfolio": r["portfolio"]} for r in rep["rows"]],
    }
    period = sd.strftime("%d %b %Y") if sd == ed else f"{sd.strftime('%d %b %Y')} to {ed.strftime('%d %b %Y')}"
    s = Summary(
        summary_type=SummaryType.SPOC_REPORT, content=body.note or "",
        summary_date=period, total_leads=rep["totals"]["total"], activity_metrics=snapshot,
        created_by=current_user["user_id"], created_by_name=current_user["full_name"],
    )
    await s.insert()
    return {"id": str(s.id), "message": "Report saved"}


# =============================================================================
# Follow-up Sheet (Summaries): Overdue / Due / Future and actioned, per SPOC
# =============================================================================
async def _follow_up_sheet(start, end, user_id, current_user):
    from app.services.follow_up_sheet import build_sheet
    sd, ed, _, _ = _activity_window(start, end)
    if current_user.get("role") not in ("admin", "super_admin"):
        return await build_sheet(sd, ed, only_user_id=current_user["user_id"],
                                 only_user_name=current_user.get("full_name"))
    if user_id:
        u = await User.get(user_id)
        return await build_sheet(sd, ed, only_user_id=user_id, only_user_name=u.full_name if u else None)
    return await build_sheet(sd, ed)


@router.get("/follow-up-sheet")
async def get_follow_up_sheet(
    start: Optional[str] = None,
    end: Optional[str] = None,
    user_id: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
):
    return await _follow_up_sheet(start, end, user_id, current_user)


@router.get("/follow-up-sheet/export")
async def export_follow_up_sheet(
    start: Optional[str] = None,
    end: Optional[str] = None,
    user_id: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
):
    """Excel: Summary (Leads + Enrollments tables) and one detail sheet each."""
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from fastapi.responses import StreamingResponse
    from app.utils.excel_export import write_headers, write_row, finalize

    rep = await _follow_up_sheet(start, end, user_id, current_user)
    sd, ed = date.fromisoformat(rep["start"]), date.fromisoformat(rep["end"])
    fmt = lambda d: d.strftime("%d-%b-%y")
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    ws.sheet_properties.outlinePr.summaryBelow = False  # service rows fold under their SPOC
    thin = Side(style="thin", color="999999")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    bold = Font(bold=True)
    head_fill = PatternFill("solid", fgColor="D6E0EC")
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)

    def cell(r, c, v, b=False, fill=None, merge_to=None):
        x = ws.cell(row=r, column=c, value=v)
        x.border = box
        x.alignment = center if c > 1 or b else Alignment(vertical="center")
        if b:
            x.font = bold
        if fill:
            x.fill = fill
        if merge_to:
            ws.merge_cells(start_row=r, start_column=c, end_row=r, end_column=merge_to)
            for cc in range(c, merge_to + 1):
                ws.cell(row=r, column=cc).border = box
        return x

    cell(1, 1, "Date period" if sd != ed else "Date", b=True)
    cell(1, 2, fmt(sd))
    if sd != ed:
        cell(1, 3, fmt(ed))
    row = 3
    for title, part, label, is_lead in (("Leads (follow-ups: Follow up-In Process & Follow up-No Response)", rep["leads"], "SPOC Name", True),
                                        ("Enrollments (active care journeys)", rep["enrollments"], "Nurture Buddy", False)):
        ws.cell(row=row, column=1, value=title).font = Font(bold=True, size=12)
        row += 1
        cell(row, 1, label, b=True, fill=head_fill)
        ws.merge_cells(start_row=row, start_column=1, end_row=row + 1, end_column=1)
        cell(row, 2, "Service", b=True, fill=head_fill)
        ws.merge_cells(start_row=row, start_column=2, end_row=row + 1, end_column=2)
        cell(row, 3, "Overdue", b=True, fill=head_fill, merge_to=4)
        cell(row, 5, "Due", b=True, fill=head_fill, merge_to=6)
        cell(row, 7, f"Future (1 week: {fmt(date.fromisoformat(rep['future_from']))} to {fmt(date.fromisoformat(rep['future_to']))})",
             b=True, fill=head_fill, merge_to=8)
        extra_fill = PatternFill("solid", fgColor="E2F4EA")
        if is_lead:
            cell(row, 9, "New leads assigned", b=True, fill=extra_fill, merge_to=10)
            cell(row, 11, "Other leads worked", b=True, fill=extra_fill)
        else:
            cell(row, 9, "Other customers worked", b=True, fill=extra_fill)
        row += 1
        subs = ["Total Overdue", "Actioned Overdue", "Total Due", "Actioned Due",
                "Total Future follow up", "Actioned Future follow up"]
        subs += ["Total New", "Actioned New", "Worked on, not due"] if is_lead else ["Worked on, not due"]
        for c, h in enumerate(subs, 3):
            cell(row, c, h, b=True, fill=head_fill if c <= 8 else extra_fill)
        row += 1

        def vals(cs):
            v = [cs["overdue"][0], cs["overdue"][1], cs["due"][0], cs["due"][1], cs["future"][0], cs["future"][1]]
            return v + ([cs["new"][0], cs["new"][1], cs["other"][0]] if is_lead else [cs["other"][0]])

        def block(name, counts, by_service, fill=None):
            """'All services' row, then one collapsible row per service."""
            nonlocal row
            cell(row, 1, name, b=True, fill=fill)
            cell(row, 2, "All services", b=True, fill=fill)
            for c, v in enumerate(vals(counts), 3):
                cell(row, c, v, b=True, fill=fill)
            row += 1
            for svc in rep["services"]:
                cell(row, 1, None)
                ws.cell(row=row, column=2, value="   " + svc).border = box
                for c, v in enumerate(vals(by_service[svc]), 3):
                    cell(row, c, v)
                ws.row_dimensions[row].outline_level = 1
                row += 1
        spoc_fill = PatternFill("solid", fgColor="F2F4F7")
        for r in part["rows"]:
            block(r["name"], r["counts"], r["by_service"], spoc_fill)
        block("Total", part["totals"], part["totals_by_service"], head_fill)
        row += 2
    ws.column_dimensions["A"].width = 30
    ws.column_dimensions["B"].width = 24
    for col in "CDEFGHIJK":
        ws.column_dimensions[col].width = 18

    B = {"overdue": "Overdue", "due": "Due", "future": "Future", "new": "New lead assigned",
         "other": "Other worked (not due)"}
    ws_l = wb.create_sheet("Leads detail")
    write_headers(ws_l, ["SPOC", "Lead ID", "Customer", "Service", "Status at start", "Status now", "Follow-up date",
                         "Bucket", "Why on the list", "Actioned?", "What was done", "Done by", "When (IST)"])
    i = 2
    for r in rep["leads"]["rows"]:
        for it in r["items"]:
            last = it["actions"][-1] if it["actions"] else None
            write_row(ws_l, i, [r["name"], it["id"], it["name"], it.get("service") or "Service not defined",
                                it["status_start"], it["status_now"],
                                it["date_label"], B[it["bucket"]], it.get("why") or {"overdue": "Follow-up date before the dates", "due": "Follow-up date within the dates", "future": "Follow-up date in the next 7 days"}.get(it["bucket"]),
                                "Yes" if it["actioned"] else "No",
                                "; ".join(a["what"] for a in it["actions"]) or None,
                                ", ".join(dict.fromkeys(a["by"] for a in it["actions"])) or None,
                                datetime.fromisoformat(last["at"]) if last else None], dt_cols={13})
            i += 1
    finalize(ws_l, cap=60)

    ws_e = wb.create_sheet("Enrollments detail")
    write_headers(ws_e, ["Nurture Buddy", "Enrollment ID", "Customer", "Service", "Why on the list",
                         "Bucket", "Actioned?", "What was done", "Done by", "When (IST)"])
    i = 2
    for r in rep["enrollments"]["rows"]:
        for it in r["items"]:
            last = it["actions"][-1] if it["actions"] else None
            write_row(ws_e, i, [r["name"], it["id"], it["name"], it.get("service") or "Service not defined", it["why"],
                                B[it["bucket"]], "Yes" if it["actioned"] else "No",
                                "; ".join(a["what"] for a in it["actions"]) or None,
                                ", ".join(dict.fromkeys(a["by"] for a in it["actions"])) or None,
                                datetime.fromisoformat(last["at"]) if last else None], dt_cols={10})
            i += 1
    finalize(ws_e, cap=60)

    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    filename = f"follow_up_sheet_{sd.strftime('%Y%m%d')}_{ed.strftime('%Y%m%d')}.xlsx"
    return StreamingResponse(
        out, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )
