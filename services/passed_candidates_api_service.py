"""
Read-Only Passed Candidate API Service for Anti-Matrix Assessment Platform.

Returns deduplicated, officially passed assessment candidates regardless of whether
an offer letter has been issued yet, while attaching current offer metadata and
registered internship domain. Strictly excludes incomplete, timed-out, abandoned,
failed, disqualified, and invalidated attempts.
"""
from sqlalchemy import func, or_

from models import Assessment, Attempt, Candidate, OfferLetter, Result, User, db
from services.offer_issued_api_service import (
    DEFAULT_PER_PAGE,
    MAX_PER_PAGE,
    MAX_SEARCH_LENGTH,
    _offer_sort_key,
    is_offer_record_eligible,
)

GENERIC_DOMAIN_VALUES = {'', 'internship', 'intern', 'engineering & technology', 'general'}
DISQUALIFYING_ATTEMPT_REASONS = ('DISQUALIF', 'INVALIDAT')
DISQUALIFYING_CREDENTIAL_STATUSES = ('INVALIDATED', 'REVOKED')


def _clean_non_generic(*values):
    """Pick first non-empty value excluding generic placeholder strings."""
    for val in values:
        txt = str(val or '').strip()
        if txt and txt.lower() not in GENERIC_DOMAIN_VALUES:
            return txt
    for val in values:
        txt = str(val or '').strip()
        if txt:
            return txt
    return None


def _matches_domain_filter(domain_text, role_text, filter_value):
    """Case-insensitive canonical/substring filter matching 4 Anti-Matrix internship domains."""
    fv = (filter_value or '').strip().lower()
    if not fv or fv in ('all', ''):
        return True
    combined = f"{domain_text or ''} {role_text or ''}".strip().lower()
    if fv in ('aiml', 'ai/ml', 'ai & ml', 'ai_ml'):
        return any(tok in combined for tok in ('ai', 'ml', 'machine learning', 'artificial intelligence', 'deep learning', 'nlp', 'generative'))
    if fv in ('fullstack', 'full_stack', 'web', 'web_dev', 'full stack'):
        return any(tok in combined for tok in ('full stack', 'fullstack', 'full-stack', 'web dev', 'web application', 'flask', 'mern', 'mean', 'frontend', 'backend'))
    if fv in ('appdev', 'app_dev', 'mobile', 'app development'):
        return any(tok in combined for tok in ('app dev', 'application dev', 'mobile', 'android', 'ios', 'flutter', 'react native'))
    if fv in ('data_analytics', 'data analytics', 'analytics'):
        return any(tok in combined for tok in ('data analytics', 'data analysis', 'analyst', 'power bi', 'tableau', 'business intelligence'))
    return fv in combined


def _matches_duration_filter(duration_text, filter_value):
    fv = (filter_value or '').strip().lower()
    if not fv or fv == 'all':
        return True
    dur = str(duration_text or '').strip().lower()
    if fv in ('1', '1m', '1_month', '1 month', '1_months', 'one'):
        return '1' in dur
    if fv in ('3', '3m', '3_month', '3_months', '3 months', 'three'):
        return '3' in dur
    return fv in dur


def is_passed_attempt_and_result_eligible(result, attempt, user, profile):
    """
    Authoritative eligibility check for Assessment-completed, officially passed candidates.
    Does NOT require an offer letter to exist or be issued.
    """
    if not result or result.passed is not True:
        return False
    if not user or user.is_active is False:
        return False
    if not profile or not (profile.application_id or '').strip():
        return False
    if not attempt:
        return False

    att_status = (attempt.status or '').strip().upper()
    if att_status != 'COMPLETED':
        return False

    reason_text = f"{attempt.violation_reason or ''} {attempt.auto_submission_reason or ''}".upper()
    if any(tok in reason_text for tok in DISQUALIFYING_ATTEMPT_REASONS):
        return False

    cred = getattr(attempt, 'credential', None)
    if cred and (cred.status or '').strip().upper() in DISQUALIFYING_CREDENTIAL_STATUSES:
        return False

    return True


def _pick_authoritative_offer(offers):
    """Prefer newest genuinely issued offer if any, otherwise newest offer row."""
    if not offers:
        return None
    issued = [o for o in offers if is_offer_record_eligible(o)]
    if issued:
        issued.sort(key=_offer_sort_key, reverse=True)
        return issued[0]
    offers_sorted = sorted(
        offers,
        key=lambda o: (
            (o.updated_at or o.created_at).timestamp() if (o.updated_at or o.created_at) else 0.0,
            o.id or 0,
        ),
        reverse=True,
    )
    return offers_sorted[0]


def _build_passed_candidate_payload(result, attempt, assessment, user, profile, offer):
    """Serialize passed candidate profile, official assessment result, and latest offer info."""
    app_id = (profile.application_id or '').strip() if profile else None
    usr_id = (user.user_id or '').strip() if user and user.user_id else None
    canonical_id = app_id or usr_id

    full_name = (
        (profile.full_name.strip() if profile and profile.full_name else '')
        or (user.full_name.strip() if user and user.full_name else '')
        or (offer.candidate_name.strip() if offer and offer.candidate_name else '')
        or None
    )
    email = (
        (profile.email.strip().lower() if profile and profile.email else '')
        or (user.email.strip().lower() if user and user.email else '')
        or (offer.candidate_email.strip().lower() if offer and offer.candidate_email else '')
        or None
    )
    phone = (
        (profile.phone.strip() if profile and profile.phone else '')
        or (offer.candidate_phone.strip() if offer and offer.candidate_phone else '')
        or None
    )

    internship_domain = _clean_non_generic(
        getattr(profile, 'department', None) if profile else None,
        offer.department if offer else None,
        profile.job_title if profile else None,
        offer.job_role if offer else None,
    )
    internship_role = _clean_non_generic(
        offer.job_role if offer else None,
        profile.job_title if profile else None,
        getattr(profile, 'department', None) if profile else None,
    ) or (profile.job_title if profile else None)

    raw_dur = (
        (offer.internship_duration.strip() if offer and offer.internship_duration else '')
        or (profile.duration.strip() if profile and profile.duration else '')
        or None
    )
    if raw_dur:
        dlow = raw_dur.lower()
        if '3' in dlow or 'three' in dlow:
            duration = '3 Months'
        elif '1' in dlow or 'one' in dlow:
            duration = '1 Month'
        else:
            duration = raw_dur
    else:
        duration = None

    completed_dt = attempt.submitted_at or result.created_at
    offer_issued = bool(offer and is_offer_record_eligible(offer))
    issued_dt = (offer.sent_at or offer.issue_date) if (offer and offer_issued) else None
    offer_status = (offer.status or 'PENDING_APPROVAL') if offer else 'NOT_ISSUED'

    pct = round(float(result.percentage or 0.0), 2)
    raw_score = round(float(result.score or 0.0), 2)
    max_score = round(float(result.max_score or 0.0), 2)
    pass_pct = round(float(assessment.pass_percentage), 2) if (assessment and assessment.pass_percentage is not None) else None

    return {
        "candidate_id": canonical_id,
        "application_id": app_id,
        "user_id": usr_id,
        "full_name": full_name,
        "email": email,
        "phone": phone,
        "internship_domain": internship_domain,
        "department": internship_domain,
        "internship_role": internship_role,
        "offered_role": internship_role,
        "job_role": internship_role,
        "internship_duration": duration,
        "assessment_score": pct,
        "assessment_raw_score": raw_score,
        "assessment_max_score": max_score,
        "assessment_percentage": pct,
        "pass_percentage": pass_pct,
        "assessment_completion_status": "COMPLETED",
        "pass_fail_status": "PASSED",
        "passed": True,
        "assessment_completed_at": completed_dt.isoformat() if completed_dt else None,
        "assessment_title": assessment.title if assessment else None,
        "offer_issued": offer_issued,
        "offer_status": offer_status,
        "offer_letter_status": offer_status,
        "offer_letter_number": offer.offer_letter_number if offer else None,
        "offer_issued_at": issued_dt.isoformat() if issued_dt else None,
        "email_status": offer.email_status if offer else None,
        "approved_at": (offer.approved_at.isoformat() if (offer and offer.approved_at) else None),
        "sent_at": (offer.sent_at.isoformat() if (offer and offer.sent_at) else None),
        "issue_date": (offer.issue_date.isoformat() if (offer and offer.issue_date) else None),
        "source_system": "assessment.antimatrix.co.in",
    }


def _matches_passed_search(payload, search_lower):
    if not search_lower:
        return True
    vals = (
        payload.get("candidate_id"),
        payload.get("application_id"),
        payload.get("user_id"),
        payload.get("full_name"),
        payload.get("email"),
        payload.get("internship_domain"),
        payload.get("internship_role"),
        payload.get("offer_letter_number"),
    )
    return any(v and search_lower in str(v).lower() for v in vals)


def _fetch_eligible_passed_payloads():
    """Load, filter, attach offers/domains, and deduplicate officially passed candidates."""
    rows = (
        db.session.query(Result, Attempt, User, Candidate, Assessment)
        .join(Attempt, Result.attempt_id == Attempt.id)
        .join(User, Result.candidate_id == User.id)
        .join(Candidate, Candidate.user_id == User.id)
        .outerjoin(Assessment, Result.assessment_id == Assessment.id)
        .filter(
            Result.passed.is_(True),
            Attempt.status == 'COMPLETED',
        )
        .all()
    )

    rows.sort(
        key=lambda row: (
            (row[1].submitted_at or row[0].created_at).timestamp()
            if (row[1] and (row[1].submitted_at or row[0].created_at)) else 0.0,
            float(row[0].percentage or 0.0),
            row[0].id or 0,
        ),
        reverse=True,
    )

    user_ids = {r[2].id for r in rows if r[2]}
    app_ids = {r[3].application_id.strip().upper() for r in rows if r[3] and r[3].application_id}

    offers_by_uid = {}
    offers_by_app_id = {}
    if user_ids or app_ids:
        filters = []
        if user_ids:
            filters.append(OfferLetter.candidate_id.in_(user_ids))
        if app_ids:
            filters.append(func.upper(OfferLetter.application_id).in_(app_ids))
        for ol in OfferLetter.query.filter(or_(*filters)).all():
            if ol.candidate_id:
                offers_by_uid.setdefault(ol.candidate_id, []).append(ol)
            if ol.application_id:
                offers_by_app_id.setdefault(ol.application_id.strip().upper(), []).append(ol)

    records = []
    seen_user_ids = set()
    seen_cand_ids = set()

    for res, att, usr, prof, assm in rows:
        if not is_passed_attempt_and_result_eligible(res, att, usr, prof):
            continue

        app_upper = (prof.application_id or '').strip().upper()
        if usr.id in seen_user_ids or (app_upper and app_upper in seen_cand_ids):
            continue

        cand_offers = list(offers_by_uid.get(usr.id, []))
        seen_offer_ids = {o.id for o in cand_offers}
        if app_upper:
            for o in offers_by_app_id.get(app_upper, []):
                if o.id not in seen_offer_ids:
                    cand_offers.append(o)
                    seen_offer_ids.add(o.id)

        auth_offer = _pick_authoritative_offer(cand_offers)
        payload = _build_passed_candidate_payload(res, att, assm, usr, prof, auth_offer)
        cid_key = (payload.get("candidate_id") or '').strip().upper()
        if not cid_key:
            continue

        seen_user_ids.add(usr.id)
        seen_cand_ids.add(cid_key)
        records.append(payload)

    return records


def list_passed_candidates(
    page=1,
    per_page=DEFAULT_PER_PAGE,
    search='',
    offer_status='',
    domain='',
    duration='',
):
    """Return paginated, filtered list of officially passed Assessment candidates."""
    all_records = _fetch_eligible_passed_payloads()

    search_clean = (search or '').strip()[:MAX_SEARCH_LENGTH].lower()
    offer_filter = (offer_status or '').strip().lower()

    filtered = []
    for item in all_records:
        if not _matches_passed_search(item, search_clean):
            continue
        if offer_filter == 'issued' and not item.get('offer_issued'):
            continue
        if offer_filter in ('pending', 'not_issued') and item.get('offer_issued'):
            continue
        if not _matches_domain_filter(item.get('internship_domain'), item.get('internship_role'), domain):
            continue
        if not _matches_duration_filter(item.get('internship_duration'), duration):
            continue
        filtered.append(item)

    total = len(filtered)
    total_pages = (total + per_page - 1) // per_page if total > 0 else 0
    offset = (page - 1) * per_page
    paged_items = filtered[offset:offset + per_page]

    return {
        "data": paged_items,
        "pagination": {
            "page": page,
            "per_page": per_page,
            "total": total,
            "pages": total_pages,
            "total_pages": total_pages,
            "has_next": page < total_pages,
            "has_prev": page > 1 and total > 0,
        },
    }


def get_passed_candidate_by_id(candidate_id):
    """
    Live single-candidate check by application_id, candidate_id, or user_id.
    Returns normalized payload if the candidate completed & passed an official assessment, else None.
    """
    lookup_key = (candidate_id or '').strip().upper()
    if not lookup_key:
        return None

    for item in _fetch_eligible_passed_payloads():
        keys = {
            (item.get("candidate_id") or '').strip().upper(),
            (item.get("application_id") or '').strip().upper(),
            (item.get("user_id") or '').strip().upper(),
        }
        if lookup_key in keys:
            return item
    return None
