"""
API routes for Anti-Matrix Assessment Platform.
Provides authenticated server-to-server endpoints for external integrations.
"""
import logging
from flask import Blueprint, request, jsonify
from services.candidate_sync_service import verify_sync_signature, upsert_candidate_from_sync
from services.offer_issued_api_service import (
    MAX_PER_PAGE,
    MAX_SEARCH_LENGTH,
    check_offer_api_rate_limit,
    get_offer_issued_candidate_by_id,
    list_offer_issued_candidates,
    verify_offer_api_request,
    verify_post_api_request,
)
from services.passed_candidates_api_service import (
    get_passed_candidate_by_id,
    list_passed_candidates,
)

api_bp = Blueprint('api', __name__, url_prefix='/api/v1')
offer_api_logger = logging.getLogger('assessment.offer_api')


def _audit_log(endpoint_label, status_code, details=""):
    """Log safe server-to-server audit trail without secrets or sensitive headers."""
    client_ip = request.headers.get('X-Forwarded-For', request.remote_addr or 'unknown').split(',')[0].strip()
    suffix = f" | {details}" if details else ""
    offer_api_logger.info(f"[OFFER_API_AUDIT] {request.method} {endpoint_label} status={status_code} ip={client_ip}{suffix}")


def _authorize_and_throttle(endpoint_label):
    """Enforce per-IP rate limit and server-to-server authentication on GET endpoints."""
    allowed, retry_after = check_offer_api_rate_limit(request)
    if not allowed:
        _audit_log(endpoint_label, 429, f"rate_limited retry_after={retry_after}s")
        resp = jsonify({
            "success": False,
            "error": "Rate limit exceeded. Please try again later."
        })
        resp.status_code = 429
        resp.headers['Retry-After'] = str(retry_after)
        return resp

    is_valid, status_code, auth_err = verify_offer_api_request(request)
    if not is_valid:
        _audit_log(endpoint_label, status_code, f"auth_failed={auth_err}")
        return jsonify({
            "success": False,
            "error": auth_err
        }), status_code

    return None


@api_bp.route('/ping', methods=['GET'])
def ping():
    return jsonify({
        "status": "ok",
        "service": "anti-matrix-assessment-api",
        "version": "1.0.0"
    }), 200


@api_bp.route('/sync/candidate', methods=['POST'])
def sync_candidate():
    """
    Authenticated Server-to-Server candidate synchronization endpoint.
    Requires:
      - X-Sync-Signature: HMAC-SHA256 signature of {timestamp}.{raw_body}
      - X-Sync-Timestamp: Unix timestamp
      - JSON body containing application_id, full_name, email, etc.
    """
    raw_data = request.get_data()
    signature = request.headers.get('X-Sync-Signature')
    timestamp = request.headers.get('X-Sync-Timestamp')

    # 1. HMAC Signature Verification
    is_valid, auth_err = verify_sync_signature(raw_data, signature, timestamp)
    if not is_valid:
        return jsonify({
            "success": False,
            "error": f"Authentication failed: {auth_err}"
        }), 401

    # 2. Parse JSON Payload
    payload = request.get_json(silent=True)
    if not payload or not isinstance(payload, dict):
        return jsonify({
            "success": False,
            "error": "Malformed request: valid JSON object required"
        }), 400

    # 3. Idempotent Upsert
    success, candidate, msg = upsert_candidate_from_sync(payload)
    if not success:
        return jsonify({
            "success": False,
            "error": msg
        }), 400

    return jsonify({
        "success": True,
        "message": msg,
        "candidate": candidate.to_dict()
    }), 200


@api_bp.route('/offer-issued-candidates', methods=['GET'])
def offer_issued_candidates_list():
    """
    Authenticated, strictly read-only endpoint returning deduplicated candidates
    whose offer letters have authoritatively been issued (EMAIL_SENT or ISSUED,
    with email_status not indicating failure).
    """
    endpoint_label = '/api/v1/offer-issued-candidates'
    blocked_resp = _authorize_and_throttle(endpoint_label)
    if blocked_resp is not None:
        return blocked_resp

    raw_page = request.args.get('page', '1')
    raw_per_page = request.args.get('per_page', '25')
    search = (request.args.get('search') or '').strip()[:MAX_SEARCH_LENGTH]

    try:
        page = int(raw_page)
        per_page = int(raw_per_page)
    except (TypeError, ValueError):
        _audit_log(endpoint_label, 400, "invalid_pagination_type")
        return jsonify({
            "success": False,
            "error": "Invalid pagination parameters: page and per_page must be integers."
        }), 400

    if page < 1 or per_page < 1:
        _audit_log(endpoint_label, 400, "invalid_pagination_range")
        return jsonify({
            "success": False,
            "error": "Invalid pagination parameters: page and per_page must be >= 1."
        }), 400

    per_page = min(per_page, MAX_PER_PAGE)
    result = list_offer_issued_candidates(page=page, per_page=per_page, search=search)
    _audit_log(
        endpoint_label,
        200,
        f"page={page} per_page={per_page} search={bool(search)} count={len(result['data'])} total={result['pagination']['total']}"
    )
    return jsonify({
        "success": True,
        "data": result["data"],
        "pagination": result["pagination"]
    }), 200


@api_bp.route('/offer-issued-candidates/<candidate_id>', methods=['GET'])
def offer_issued_candidate_detail(candidate_id):
    """
    Authenticated, strictly read-only endpoint performing live single-candidate
    offer-issuance revalidation by candidate_id / application_id / user_id.
    Returns 404 if missing or not eligible.
    """
    endpoint_label = '/api/v1/offer-issued-candidates/<candidate_id>'
    blocked_resp = _authorize_and_throttle(endpoint_label)
    if blocked_resp is not None:
        return blocked_resp

    clean_id = (candidate_id or '').strip()
    if not clean_id or len(clean_id) > 64:
        _audit_log(endpoint_label, 400, "invalid_candidate_id")
        return jsonify({
            "success": False,
            "error": "Invalid candidate identifier."
        }), 400

    candidate_payload = get_offer_issued_candidate_by_id(clean_id)
    if not candidate_payload:
        _audit_log(endpoint_label, 404, f"candidate_id={clean_id} eligible=false")
        return jsonify({
            "success": False,
            "error": "Candidate not found or offer letter has not been issued."
        }), 404

    _audit_log(endpoint_label, 200, f"candidate_id={clean_id} status={candidate_payload.get('offer_status')}")
    return jsonify({
        "success": True,
        "data": candidate_payload,
        "candidate": candidate_payload
    }), 200


@api_bp.route('/passed-candidates', methods=['GET'])
def passed_candidates_list():
    """
    Authenticated, strictly read-only endpoint returning deduplicated candidates
    who completed an official assessment attempt and officially passed according to
    configured assessment passing criteria, regardless of offer issuance status.
    """
    endpoint_label = '/api/v1/passed-candidates'
    blocked_resp = _authorize_and_throttle(endpoint_label)
    if blocked_resp is not None:
        return blocked_resp

    raw_page = request.args.get('page', '1')
    raw_per_page = request.args.get('per_page', '25')
    search = (request.args.get('search') or '').strip()[:MAX_SEARCH_LENGTH]
    offer_status = (request.args.get('offer_status') or '').strip()
    domain = (request.args.get('domain') or '').strip()
    duration = (request.args.get('duration') or '').strip()

    try:
        page = int(raw_page)
        per_page = int(raw_per_page)
    except (TypeError, ValueError):
        _audit_log(endpoint_label, 400, "invalid_pagination_type")
        return jsonify({
            "success": False,
            "error": "Invalid pagination parameters: page and per_page must be integers."
        }), 400

    if page < 1 or per_page < 1:
        _audit_log(endpoint_label, 400, "invalid_pagination_range")
        return jsonify({
            "success": False,
            "error": "Invalid pagination parameters: page and per_page must be >= 1."
        }), 400

    per_page = min(per_page, MAX_PER_PAGE)
    result = list_passed_candidates(
        page=page,
        per_page=per_page,
        search=search,
        offer_status=offer_status,
        domain=domain,
        duration=duration,
    )
    _audit_log(
        endpoint_label,
        200,
        f"page={page} per_page={per_page} search={bool(search)} count={len(result['data'])} total={result['pagination']['total']}"
    )
    return jsonify({
        "success": True,
        "data": result["data"],
        "candidates": result["data"],
        "pagination": result["pagination"]
    }), 200


@api_bp.route('/passed-candidates/<candidate_id>', methods=['GET'])
def passed_candidate_detail(candidate_id):
    """
    Authenticated, strictly read-only endpoint performing live single-candidate
    official pass verification by candidate_id / application_id / user_id.
    Returns 404 if missing or not officially passed.
    """
    endpoint_label = '/api/v1/passed-candidates/<candidate_id>'
    blocked_resp = _authorize_and_throttle(endpoint_label)
    if blocked_resp is not None:
        return blocked_resp

    clean_id = (candidate_id or '').strip()
    if not clean_id or len(clean_id) > 64:
        _audit_log(endpoint_label, 400, "invalid_candidate_id")
        return jsonify({
            "success": False,
            "error": "Invalid candidate identifier."
        }), 400

    candidate_payload = get_passed_candidate_by_id(clean_id)
    if not candidate_payload:
        _audit_log(endpoint_label, 404, f"candidate_id={clean_id} passed=false")
        return jsonify({
            "success": False,
            "error": "Candidate not found or has not officially passed the assessment."
        }), 404

    _audit_log(
        endpoint_label,
        200,
        f"candidate_id={clean_id} passed=True offer_status={candidate_payload.get('offer_status')}"
    )
    return jsonify({
        "success": True,
        "data": candidate_payload,
        "candidate": candidate_payload
    }), 200


@api_bp.route('/candidates/<candidate_id>/issue-offer', methods=['POST'])
def api_issue_candidate_offer(candidate_id):
    """
    Authenticated server-to-server POST endpoint invoking the existing Assessment Portal
    offer-letter generation, approval, and Brevo email delivery workflow idempotently.
    Never introduces state-changing GET endpoints.
    """
    endpoint_label = '/api/v1/candidates/<candidate_id>/issue-offer'
    allowed, retry_after = check_offer_api_rate_limit(request)
    if not allowed:
        _audit_log(endpoint_label, 429, f"rate_limited retry_after={retry_after}s")
        resp = jsonify({"success": False, "error": "Rate limit exceeded. Please try again later."})
        resp.status_code = 429
        resp.headers['Retry-After'] = str(retry_after)
        return resp

    is_valid, status_code, auth_err = verify_post_api_request(request)
    if not is_valid:
        _audit_log(endpoint_label, status_code, f"auth_failed={auth_err}")
        return jsonify({"success": False, "error": auth_err}), status_code

    clean_id = (candidate_id or '').strip()
    if not clean_id or len(clean_id) > 64:
        return jsonify({"success": False, "error": "Invalid candidate identifier."}), 400

    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({"success": False, "error": "JSON payload expected."}), 400

    confirm_approval = bool(payload.get('confirm_approval', False))
    joining_date = (payload.get('joining_date') or '').strip() or None

    from services.offer_letter_service import issue_or_dispatch_candidate_offer
    ok, http_code, meta, message = issue_or_dispatch_candidate_offer(
        clean_id,
        confirm_approval=confirm_approval,
        joining_date=joining_date,
    )
    _audit_log(endpoint_label, http_code, f"candidate_id={clean_id} ok={ok} code={meta.get('error_code', meta.get('offer_status', ''))}")

    res_body = dict(meta or {})
    res_body['success'] = bool(ok)
    if ok:
        res_body['message'] = message
    else:
        res_body['error'] = message
    return jsonify(res_body), http_code
