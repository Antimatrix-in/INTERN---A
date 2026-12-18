"""
Read-Only Offer-Issued Candidate API Service for Anti-Matrix Assessment Platform.

Provides server-to-server authentication verification, sliding-window rate limiting,
authoritative offer-issuance eligibility filtering, candidate deduplication, and
normalized serialization compatible with the Internship Portal's AssessmentSiteClient.
"""
import hashlib
import hmac
import logging
import os
import threading
import time
from collections import defaultdict, deque

from flask import current_app
from sqlalchemy import func, or_

from models import Candidate, OfferLetter, User, db

logger = logging.getLogger('assessment.offer_api')

ELIGIBLE_OFFER_STATUSES = ('EMAIL_SENT', 'ISSUED')
DISQUALIFYING_EMAIL_STATUSES = ('FAILED', 'BOUNCED', 'ERROR')
DEFAULT_TIMESTAMP_WINDOW_SECONDS = 300
DEFAULT_RATE_LIMIT_PER_MINUTE = 120
MAX_PER_PAGE = 100
DEFAULT_PER_PAGE = 25
MAX_SEARCH_LENGTH = 120

_rate_limit_lock = threading.Lock()
_rate_limit_buckets = defaultdict(deque)


def reset_rate_limiter():
    """Clear in-memory rate-limit buckets (intended for automated tests)."""
    with _rate_limit_lock:
        _rate_limit_buckets.clear()


def _get_config_value(key):
    """Read configuration setting from Flask app config or environment safely."""
    if current_app and key in current_app.config:
        val = current_app.config.get(key)
    else:
        val = os.environ.get(key)
    if val is None:
        return ''
    return str(val).strip()


def _extract_provided_api_key(req):
    """Extract bearer token or X-API-Key header value from request."""
    x_api_key = (req.headers.get('X-API-Key') or '').strip()
    if x_api_key:
        return x_api_key

    auth_header = (req.headers.get('Authorization') or '').strip()
    if auth_header.lower().startswith('bearer '):
        return auth_header[7:].strip()

    return ''


def _build_allowed_get_canonical_messages(req):
    """
    Build valid canonical GET payload strings bound to method + request.path.
    Compatible with AssessmentSiteClient._build_auth_headers canonical formatting:
      - List endpoint: "GET:/api/v1/offer-issued-candidates?page=<p>&per_page=<pp>"
      - Detail endpoint: "GET:/api/v1/offer-issued-candidates/<candidate_id>"
    """
    path = req.path
    candidates = []

    page_arg = req.args.get('page')
    per_page_arg = req.args.get('per_page')
    if page_arg is not None and per_page_arg is not None:
        candidates.append(f"GET:{path}?page={page_arg}&per_page={per_page_arg}")

    raw_qs = req.query_string.decode('utf-8', errors='ignore') if req.query_string else ''
    if raw_qs:
        candidates.append(f"GET:{path}?{raw_qs}")

    candidates.append(f"GET:{path}")
    return list(dict.fromkeys(candidates))


def verify_offer_api_request(req):
    """
    Verify server-to-server GET credentials without hardcoded fallback secrets.

    Supports:
      - ASSESSMENT_API_KEY via X-API-Key or Authorization: Bearer <key>
      - ASSESSMENT_SYNC_SECRET via X-Sync-Timestamp (<= 300s) + X-Sync-Signature (HMAC-SHA256)
    If both are configured, both must validate. If neither is configured, fails closed.

    Returns:
      (is_valid: bool, status_code: int, error_message: str | None)
    """
    configured_api_key = _get_config_value('ASSESSMENT_API_KEY')
    configured_sync_secret = _get_config_value('ASSESSMENT_SYNC_SECRET')

    if not configured_api_key and not configured_sync_secret:
        logger.warning(
            "Offer API access rejected: authentication secrets are not configured (path=%s, ip=%s)",
            req.path,
            req.remote_addr,
        )
        return False, 401, "API authentication is not configured on server."

    if configured_api_key:
        provided_key = _extract_provided_api_key(req)
        if not provided_key:
            logger.warning("Offer API missing API key (path=%s, ip=%s)", req.path, req.remote_addr)
            return False, 401, "Authentication failed: missing API key."
        if not hmac.compare_digest(provided_key, configured_api_key):
            logger.warning("Offer API invalid API key (path=%s, ip=%s)", req.path, req.remote_addr)
            return False, 403, "Authentication failed: invalid API key."

    if configured_sync_secret:
        signature = (req.headers.get('X-Sync-Signature') or '').strip()
        timestamp_str = (req.headers.get('X-Sync-Timestamp') or '').strip()
        if not signature or not timestamp_str:
            logger.warning(
                "Offer API missing HMAC headers (path=%s, ip=%s)", req.path, req.remote_addr
            )
            return False, 401, "Authentication failed: missing HMAC signature or timestamp headers."

        try:
            timestamp = int(timestamp_str)
        except (ValueError, TypeError):
            logger.warning("Offer API invalid timestamp format (path=%s, ip=%s)", req.path, req.remote_addr)
            return False, 401, "Authentication failed: invalid timestamp format."

        drift = abs(int(time.time()) - timestamp)
        if drift > DEFAULT_TIMESTAMP_WINDOW_SECONDS:
            logger.warning(
                "Offer API expired timestamp drift=%ss (path=%s, ip=%s)",
                drift,
                req.path,
                req.remote_addr,
            )
            return False, 401, f"Authentication failed: timestamp expired (drift {drift}s > {DEFAULT_TIMESTAMP_WINDOW_SECONDS}s)."

        sig_lower = signature.lower()
        secret_bytes = configured_sync_secret.encode('utf-8')
        matched = False
        for canonical in _build_allowed_get_canonical_messages(req):
            payload_to_sign = f"{timestamp}.{canonical}".encode('utf-8')
            expected_sig = hmac.new(secret_bytes, payload_to_sign, hashlib.sha256).hexdigest()
            if hmac.compare_digest(sig_lower, expected_sig.lower()):
                matched = True

        if not matched:
            logger.warning("Offer API invalid HMAC signature (path=%s, ip=%s)", req.path, req.remote_addr)
            return False, 401, "Authentication failed: invalid HMAC signature."

    return True, 200, None


def verify_post_api_request(req):
    """
    Verify server-to-server POST credentials using ASSESSMENT_API_KEY (if configured)
    and HMAC-SHA256 over {timestamp}.{raw_body_bytes} or {timestamp}.POST:{path}.
    Fails closed when no secret is configured.
    """
    configured_api_key = _get_config_value('ASSESSMENT_API_KEY')
    configured_sync_secret = _get_config_value('ASSESSMENT_SYNC_SECRET')

    if not configured_api_key and not configured_sync_secret:
        return False, 401, "API authentication is not configured on server."

    if configured_api_key:
        provided_key = _extract_provided_api_key(req)
        if not provided_key:
            return False, 401, "Authentication failed: missing API key."
        if not hmac.compare_digest(provided_key, configured_api_key):
            return False, 403, "Authentication failed: invalid API key."

    if configured_sync_secret:
        signature = (req.headers.get('X-Sync-Signature') or '').strip()
        timestamp_str = (req.headers.get('X-Sync-Timestamp') or '').strip()
        if not signature or not timestamp_str:
            return False, 401, "Authentication failed: missing HMAC signature or timestamp headers."
        try:
            timestamp = int(timestamp_str)
        except (ValueError, TypeError):
            return False, 401, "Authentication failed: invalid timestamp format."

        drift = abs(int(time.time()) - timestamp)
        if drift > DEFAULT_TIMESTAMP_WINDOW_SECONDS:
            return False, 401, f"Authentication failed: timestamp expired (drift {drift}s > {DEFAULT_TIMESTAMP_WINDOW_SECONDS}s)."

        raw_body = req.get_data() or b''
        secret_bytes = configured_sync_secret.encode('utf-8')
        sig_lower = signature.lower()
        candidates = [
            f"{timestamp}.".encode('utf-8') + raw_body,
            f"{timestamp}.POST:{req.path}".encode('utf-8'),
        ]
        if not any(hmac.compare_digest(sig_lower, hmac.new(secret_bytes, msg, hashlib.sha256).hexdigest().lower()) for msg in candidates):
            return False, 401, "Authentication failed: invalid HMAC signature."

    return True, 200, None


def check_offer_api_rate_limit(req):
    """
    Lightweight sliding-window per-client rate check for server-to-server read APIs.
    Returns (allowed: bool, retry_after_seconds: int).
    """
    raw_limit = _get_config_value('OFFER_API_RATE_LIMIT_PER_MINUTE')
    if raw_limit:
        try:
            limit = int(raw_limit)
        except ValueError:
            limit = DEFAULT_RATE_LIMIT_PER_MINUTE
    else:
        limit = DEFAULT_RATE_LIMIT_PER_MINUTE

    if limit <= 0:
        return True, 0

    client_key = req.remote_addr or 'unknown'
    now = time.time()
    cutoff = now - 60.0

    with _rate_limit_lock:
        bucket = _rate_limit_buckets[client_key]
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            retry_after = max(1, int(60 - (now - bucket[0])) + 1)
            return False, retry_after
        bucket.append(now)

    return True, 0


def is_offer_record_eligible(offer):
    """
    Authoritative offer issuance eligibility check.
    Requires:
      - Offer status in ('EMAIL_SENT', 'ISSUED')
      - Email status not indicating failure ('FAILED', 'BOUNCED', 'ERROR')
    """
    if offer is None:
        return False
    status = (offer.status or '').strip().upper()
    email_status = (offer.email_status or '').strip().upper()
    if status not in ELIGIBLE_OFFER_STATUSES:
        return False
    if email_status in DISQUALIFYING_EMAIL_STATUSES:
        return False
    return True


def _offer_sort_key(offer):
    """Deterministic ordering key selecting the newest issued offer per candidate."""
    ts = offer.sent_at or offer.issue_date or offer.created_at
    unix_ts = ts.timestamp() if ts else 0.0
    return (unix_ts, offer.id or 0)


def _resolve_candidate_profiles(offers):
    """Batch-resolve Candidate profile rows linked via User or application_id."""
    user_ids = {o.candidate_id for o in offers if o.candidate_id}
    app_ids = {o.application_id.strip().upper() for o in offers if o.application_id}

    profiles_by_uid = {}
    profiles_by_app_id = {}

    if user_ids:
        for cand in Candidate.query.filter(Candidate.user_id.in_(user_ids)).all():
            if cand.user_id:
                profiles_by_uid[cand.user_id] = cand
            if cand.application_id:
                profiles_by_app_id[cand.application_id.strip().upper()] = cand

    missing_app_ids = app_ids - set(profiles_by_app_id.keys())
    if missing_app_ids:
        for cand in Candidate.query.filter(
            func.upper(Candidate.application_id).in_(missing_app_ids)
        ).all():
            if cand.application_id:
                profiles_by_app_id[cand.application_id.strip().upper()] = cand

    return profiles_by_uid, profiles_by_app_id


def _build_candidate_payload(offer, user, profile):
    """
    Serialize candidate + authoritative offer fields using actual DB columns.
    Returns None instead of fabricated defaults when an optional field is absent.
    """
    app_id = (
        (profile.application_id if profile and profile.application_id else None)
        or (offer.application_id.strip() if offer.application_id else None)
    )
    usr_id = user.user_id.strip() if user and user.user_id else None
    canonical_id = app_id or usr_id

    full_name = (
        (offer.candidate_name or '').strip()
        or (profile.full_name.strip() if profile and profile.full_name else '')
        or (user.full_name.strip() if user and user.full_name else '')
        or None
    )
    email = (
        (offer.candidate_email or '').strip().lower()
        or (profile.email.strip().lower() if profile and profile.email else '')
        or (user.email.strip().lower() if user and user.email else '')
        or None
    )
    phone = (
        (offer.candidate_phone or '').strip()
        or (profile.phone.strip() if profile and profile.phone else '')
        or None
    )
    offered_role = (
        (offer.job_role or '').strip()
        or (profile.job_title.strip() if profile and profile.job_title else '')
        or None
    )
    duration = (
        (offer.internship_duration or '').strip()
        or (profile.duration.strip() if profile and profile.duration else '')
        or None
    )

    issued_dt = offer.sent_at or offer.issue_date

    return {
        "candidate_id": canonical_id,
        "application_id": app_id,
        "user_id": usr_id,
        "full_name": full_name,
        "email": email,
        "phone": phone,
        "job_role": offered_role,
        "offered_role": offered_role,
        "department": (
            (profile.department.strip() if profile and getattr(profile, "department", None) else "")
            or ((offer.department or "").strip() if (offer.department or "").strip().lower() not in ("", "engineering & technology") else "")
            or (offer.department or "").strip()
            or None
        ),
        "internship_duration": duration,
        "joining_date": (offer.joining_date or '').strip() or None,
        "end_date": (offer.end_date or '').strip() or None,
        "work_location": (offer.work_location or '').strip() or None,
        "stipend": (offer.stipend or '').strip() or None,
        "reporting_manager": (offer.reporting_manager or '').strip() or None,
        "offer_letter_number": offer.offer_letter_number,
        "offer_status": offer.status,
        "email_status": offer.email_status,
        "offer_issued_at": issued_dt.isoformat() if issued_dt else None,
        "sent_at": offer.sent_at.isoformat() if offer.sent_at else None,
        "issue_date": offer.issue_date.isoformat() if offer.issue_date else None,
        "approved_at": offer.approved_at.isoformat() if offer.approved_at else None,
        "source_system": "assessment.antimatrix.co.in",
    }


def _matches_search(payload, search_lower):
    """Case-insensitive substring search across IDs, name, email, and offer number."""
    if not search_lower:
        return True
    searchable_values = (
        payload.get("candidate_id"),
        payload.get("application_id"),
        payload.get("user_id"),
        payload.get("full_name"),
        payload.get("email"),
        payload.get("offer_letter_number"),
    )
    return any(
        val and search_lower in str(val).lower()
        for val in searchable_values
    )


def _eligible_offer_base_query():
    """Return read-only SQLAlchemy query for eligible OfferLetter records."""
    return (
        OfferLetter.query
        .filter(func.upper(OfferLetter.status).in_(ELIGIBLE_OFFER_STATUSES))
        .filter(
            func.upper(func.coalesce(OfferLetter.email_status, '')).notin_(
                DISQUALIFYING_EMAIL_STATUSES
            )
        )
    )


def list_offer_issued_candidates(page=1, per_page=DEFAULT_PER_PAGE, search=''):
    """
    Retrieve deduplicated, paginated candidates with genuinely issued offers.
    """
    offers = _eligible_offer_base_query().all()
    offers.sort(key=_offer_sort_key, reverse=True)

    user_ids = {o.candidate_id for o in offers if o.candidate_id}
    users_by_id = (
        {u.id: u for u in User.query.filter(User.id.in_(user_ids)).all()}
        if user_ids else {}
    )
    profiles_by_uid, profiles_by_app_id = _resolve_candidate_profiles(offers)

    search_clean = (search or '').strip()[:MAX_SEARCH_LENGTH].lower()

    deduped_records = []
    seen_user_ids = set()
    seen_candidate_ids = set()

    for offer in offers:
        if not is_offer_record_eligible(offer):
            continue

        user = users_by_id.get(offer.candidate_id)
        profile = profiles_by_uid.get(offer.candidate_id)
        if not profile and offer.application_id:
            profile = profiles_by_app_id.get(offer.application_id.strip().upper())

        payload = _build_candidate_payload(offer, user, profile)
        cid_key = (payload.get("candidate_id") or '').strip().upper()
        if not cid_key:
            continue

        if offer.candidate_id in seen_user_ids or cid_key in seen_candidate_ids:
            continue

        seen_user_ids.add(offer.candidate_id)
        seen_candidate_ids.add(cid_key)

        if _matches_search(payload, search_clean):
            deduped_records.append(payload)

    total = len(deduped_records)
    total_pages = (total + per_page - 1) // per_page if total > 0 else 0
    offset = (page - 1) * per_page
    paged_items = deduped_records[offset:offset + per_page]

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


def get_offer_issued_candidate_by_id(candidate_id):
    """
    Perform live revalidation of a single candidate by application_id, candidate_id, or user_id.
    Returns serialized candidate dict if an eligible issued offer exists, else None.
    """
    lookup_key = (candidate_id or '').strip()
    if not lookup_key:
        return None

    normalized = lookup_key.upper()

    # Resolve linked user_ids matching either Candidate.application_id or User.user_id
    matched_profile = Candidate.query.filter(
        func.upper(Candidate.application_id) == normalized
    ).first()
    matched_user = User.query.filter(
        func.upper(User.user_id) == normalized
    ).first()

    candidate_user_ids = set()
    if matched_profile and matched_profile.user_id:
        candidate_user_ids.add(matched_profile.user_id)
    if matched_user:
        candidate_user_ids.add(matched_user.id)

    filters = [func.upper(OfferLetter.application_id) == normalized]
    if candidate_user_ids:
        filters.append(OfferLetter.candidate_id.in_(candidate_user_ids))

    offers = (
        _eligible_offer_base_query()
        .filter(or_(*filters))
        .all()
    )
    if not offers:
        return None

    offers.sort(key=_offer_sort_key, reverse=True)
    best_offer = next((o for o in offers if is_offer_record_eligible(o)), None)
    if not best_offer:
        return None

    user = matched_user or db.session.get(User, best_offer.candidate_id)
    profile = matched_profile
    if not profile and user:
        profile = Candidate.query.filter_by(user_id=user.id).first()
    if not profile and best_offer.application_id:
        profile = Candidate.query.filter(
            func.upper(Candidate.application_id) == best_offer.application_id.strip().upper()
        ).first()

    return _build_candidate_payload(best_offer, user, profile)
