"""
Candidate Sync Service for Anti-Matrix Assessment Platform.
Handles secure, authenticated, and idempotent synchronization of candidate records
from the Anti-Matrix recruitment website.
"""
import os
import hmac
import hashlib
import time
import logging
from datetime import datetime, timezone
from flask import current_app
from models import db, Candidate, User

logger = logging.getLogger(__name__)

# Default shared secret if not specified in .env (for dev/testing fallback)
DEFAULT_SYNC_SECRET = "antimatrix-assessment-sync-sec-key-2026-production"

def get_sync_secret():
    """Retrieve shared secret for HMAC signature verification."""
    if current_app:
        sec = current_app.config.get('ASSESSMENT_SYNC_SECRET')
        if sec:
            return sec
    return os.environ.get('ASSESSMENT_SYNC_SECRET', DEFAULT_SYNC_SECRET)

def verify_sync_signature(raw_body_bytes, signature, timestamp_str):
    """
    Verifies HMAC-SHA256 signature on incoming sync payloads.
    Signature format: HMAC_SHA256(secret, timestamp + '.' + raw_body).hexdigest()
    Timestamp window: 300 seconds (anti-replay).
    """
    if not signature or not timestamp_str:
        return False, "Missing signature or timestamp headers"

    try:
        timestamp = int(timestamp_str)
    except (ValueError, TypeError):
        return False, "Invalid timestamp format"

    now = int(time.time())
    if abs(now - timestamp) > 300:
        return False, f"Request timestamp expired (drift: {abs(now - timestamp)}s > 300s)"

    secret = get_sync_secret()
    if not secret:
        return False, "Sync secret not configured"

    payload_to_sign = f"{timestamp}.".encode('utf-8') + raw_body_bytes
    expected_sig = hmac.new(
        secret.encode('utf-8'),
        payload_to_sign,
        hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(signature.lower(), expected_sig.lower()):
        return False, "Invalid HMAC signature"

    return True, None

def generate_sync_headers(payload_bytes, secret=None):
    """
    Helper for sending systems or integration tests to generate valid headers.
    Returns: dict of headers {'X-Sync-Timestamp': ..., 'X-Sync-Signature': ...}
    """
    sec = secret or get_sync_secret()
    ts = str(int(time.time()))
    payload_to_sign = f"{ts}.".encode('utf-8') + payload_bytes
    sig = hmac.new(sec.encode('utf-8'), payload_to_sign, hashlib.sha256).hexdigest()
    return {
        'X-Sync-Timestamp': ts,
        'X-Sync-Signature': sig,
        'Content-Type': 'application/json'
    }

def parse_iso_datetime(dt_str):
    """Safely parse ISO datetime string into UTC datetime."""
    if not dt_str:
        return None
    try:
        dt = datetime.fromisoformat(str(dt_str).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None

def upsert_candidate_from_sync(payload):
    """
    Idempotent upsert of candidate application details.
    Guarantees:
      - Unique on application_id.
      - Never overwrites issued assessment credentials or attempt results.
      - Updates contact info, payment status, and recruitment stage.
    Returns: (success: bool, candidate: Candidate, message: str)
    """
    if not isinstance(payload, dict):
        return False, None, "Invalid payload: JSON object expected"

    app_id = str(payload.get('application_id') or '').strip().upper()
    full_name = str(payload.get('full_name') or '').strip()
    email = str(payload.get('email') or '').strip().lower()

    if not app_id:
        return False, None, "application_id is required"
    if not full_name:
        return False, None, "full_name is required"
    if not email:
        return False, None, "email is required"

    phone = str(payload.get('phone') or '').strip() or None
    job_code = str(payload.get('job_code') or '').strip() or None
    job_title = str(payload.get('job_title') or '').strip() or None
    department = str(payload.get('department') or '').strip() or None
    duration = str(payload.get('duration') or '').strip() or None
    payment_status = str(payload.get('payment_status') or 'Pending').strip()
    recruitment_stage = str(payload.get('recruitment_stage') or 'Applied').strip()
    applied_at = parse_iso_datetime(payload.get('applied_at'))
    ack_sent_at = parse_iso_datetime(payload.get('ack_sent_at'))

    now = datetime.now(timezone.utc)

    try:
        candidate = Candidate.query.filter_by(application_id=app_id).first()

        if candidate:
            # Update existing candidate record
            candidate.full_name = full_name
            candidate.email = email
            candidate.phone = phone or candidate.phone
            candidate.job_code = job_code or candidate.job_code
            candidate.job_title = job_title or candidate.job_title
            candidate.department = department or candidate.department
            candidate.duration = duration or candidate.duration
            candidate.payment_status = payment_status
            candidate.recruitment_stage = recruitment_stage
            if ack_sent_at:
                candidate.ack_sent_at = ack_sent_at
            if applied_at and not candidate.applied_at:
                candidate.applied_at = applied_at
            candidate.sync_status = 'Synced'
            candidate.synced_at = now
            candidate.sync_error = None

            # If user already exists and is linked, synchronize contact details
            if candidate.user:
                candidate.user.full_name = full_name
                candidate.user.email = email

            db.session.commit()
            logger.info(f"Updated candidate record {app_id} successfully.")
            return True, candidate, f"Candidate {app_id} updated successfully"

        else:
            # Check if a User already exists with this user_id / email
            linked_user = User.query.filter(
                (User.user_id == app_id) |
                (db.func.lower(User.email) == email)
            ).first()

            candidate = Candidate(
                application_id=app_id,
                full_name=full_name,
                email=email,
                phone=phone,
                job_code=job_code,
                job_title=job_title,
                department=department,
                duration=duration,
                applied_at=applied_at or now,
                ack_sent_at=ack_sent_at or now,
                payment_status=payment_status,
                recruitment_stage=recruitment_stage,
                sync_status='Synced',
                synced_at=now,
                sync_error=None,
                user_id=linked_user.id if linked_user else None
            )
            db.session.add(candidate)
            db.session.commit()
            logger.info(f"Created new synchronized candidate record {app_id}.")
            return True, candidate, f"Candidate {app_id} created successfully"

    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to upsert candidate {app_id}: {e}")
        return False, None, f"Database error: {str(e)}"


def reconcile_candidates_from_source():
    """
    Directly queries the authoritative core recruitment database (via ANTIMATRIX_READONLY_DATABASE_URL),
    identifies any applications with successfully sent acknowledgment emails missing from Assessment Portal,
    and upserts them idempotently.
    Returns: (synced_count: int, synced_ids: list)
    """
    if current_app and current_app.config.get('TESTING'):
        return 0, []

    ro_url = None
    if current_app:
        ro_url = current_app.config.get('ANTIMATRIX_READONLY_DATABASE_URL')
    ro_url = ro_url or os.environ.get('ANTIMATRIX_READONLY_DATABASE_URL')

    if not ro_url:
        logger.warning("ANTIMATRIX_READONLY_DATABASE_URL not configured for candidate reconciliation.")
        return 0, []

    import psycopg2

    try:
        conn = psycopg2.connect(ro_url)
        cur = conn.cursor()

        # Query all applications where acknowledgment email was successfully SENT
        cur.execute("""
            SELECT application_code, full_name, email, phone, duration,
                   payment_status, status, created_at, application_success_email_sent_at,
                   job_id, department
            FROM job_applications
            WHERE LOWER(COALESCE(application_success_email_status, '')) = 'sent'
            ORDER BY id ASC;
        """)
        rows = cur.fetchall()

        # Lookup job postings for job titles, codes, and departments
        jobs_map = {}
        try:
            cur.execute("SELECT id, title, job_code, department FROM job_postings;")
            for jid, jtitle, jcode, jdept in cur.fetchall():
                jobs_map[jid] = {'title': jtitle, 'code': jcode, 'department': jdept}
        except Exception:
            conn.rollback()

        conn.close()
    except Exception as e:
        logger.error(f"Error querying source database for candidate reconciliation: {e}")
        return 0, []

    synced_count = 0
    synced_ids = []

    for row in rows:
        app_code, full_name, email, phone, duration, payment_status, status, created_at, ack_sent_at, job_id, app_dept = row
        app_id = (app_code or '').strip().upper()
        if not app_id or not email:
            continue

        job_info = jobs_map.get(job_id, {})
        job_title = job_info.get('title') or 'Internship'
        job_code = job_info.get('code')
        department = (app_dept or '').strip() or (job_info.get('department') or '').strip() or None

        payload = {
            'application_id': app_id,
            'full_name': full_name or email,
            'email': email,
            'phone': phone,
            'job_code': job_code,
            'job_title': job_title,
            'department': department,
            'duration': duration,
            'payment_status': payment_status or 'Pending',
            'recruitment_stage': status or 'Applied',
            'applied_at': created_at.isoformat() if created_at else None,
            'ack_sent_at': ack_sent_at.isoformat() if ack_sent_at else None
        }

        existing = Candidate.query.filter_by(application_id=app_id).first()
        if not existing:
            ok, cand, msg = upsert_candidate_from_sync(payload)
            if ok:
                synced_count += 1
                synced_ids.append(app_id)
                logger.info(f"Reconciled missing candidate {app_id} into Assessment Portal.")
        else:
            # Refresh details (status, payment, contact) without altering credentials
            upsert_candidate_from_sync(payload)

    return synced_count, synced_ids
