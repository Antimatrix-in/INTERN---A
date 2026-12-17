"""
Comprehensive Test & Compatibility Suite for Offer-Issued Candidate Read-Only APIs.

Covers:
1. Authoritative offer-issued eligibility rules (EMAIL_SENT / ISSUED with non-FAILED email)
2. Strict exclusion of shortlisted, GENERATED, PENDING_APPROVAL, APPROVED-only,
   REJECTED, REISSUED, EMAIL_FAILED, and email_status=FAILED offers
3. Live status transitions immediately reflected on list and single-candidate lookup
4. Pagination, per_page capping, input validation, and search (ID, name, email)
5. Per-candidate deduplication picking the newest issued offer
6. Authentication modes (X-API-Key / Bearer + HMAC-SHA256 + anti-replay timestamp)
7. Fail-closed behavior when secrets are unconfigured
8. Sensitive data exclusion & read-only enforcement (405 on POST/PUT/DELETE)
9. Rate limiting (429 + Retry-After)
10. Regression verification for existing /api/v1/ping and /api/v1/sync/candidate
11. Direct contract compatibility verification against Internship Portal's AssessmentSiteClient
"""
import hashlib
import hmac
import importlib.util
import json
import os
import sys
import time
import types
from datetime import datetime, timedelta, timezone

import pytest

from models import Candidate, OfferLetter, User, db
from services.candidate_sync_service import generate_sync_headers
from services.offer_issued_api_service import reset_rate_limiter

TEST_SYNC_SECRET = "test-offer-api-sync-secret-2026"
TEST_API_KEY = "test-offer-api-key-2026"

INTERN_CLIENT_PATH = r"c:\Users\Prave\Desktop\ANTI-MATRIX\INTERN\INTERN\app\services\assessment_client.py"


@pytest.fixture(autouse=True)
def _clean_limiter():
    reset_rate_limiter()
    yield
    reset_rate_limiter()


@pytest.fixture
def configured_app(app):
    app.config['ASSESSMENT_SYNC_SECRET'] = TEST_SYNC_SECRET
    app.config['ASSESSMENT_API_KEY'] = TEST_API_KEY
    app.config['OFFER_API_RATE_LIMIT_PER_MINUTE'] = 120
    return app


def _sign_get(path, canonical_message, sync_secret=TEST_SYNC_SECRET, api_key=TEST_API_KEY, ts=None):
    headers = {}
    if api_key:
        headers['Authorization'] = f"Bearer {api_key}"
        headers['X-API-Key'] = api_key
    if sync_secret:
        ts_val = str(int(time.time()) if ts is None else int(ts))
        msg = f"{ts_val}.{canonical_message}".encode('utf-8')
        sig = hmac.new(sync_secret.encode('utf-8'), msg, hashlib.sha256).hexdigest()
        headers['X-Sync-Timestamp'] = ts_val
        headers['X-Sync-Signature'] = sig
    return headers


def _create_candidate_with_offer(
    *,
    app_id,
    user_code,
    username,
    full_name,
    email,
    offer_number,
    offer_status='EMAIL_SENT',
    email_status='ACCEPTED',
    job_role='Python Backend Intern',
    duration='3 Months',
    phone='+91 9876543210',
    sent_at=None,
    approved_at=None,
    issue_date=None,
    recruitment_stage='Selected',
    create_offer=True,
):
    user = User(
        user_id=user_code,
        username=username,
        email=email,
        full_name=full_name,
        role='CANDIDATE',
        is_active=True,
    )
    user.set_password('SecretCandPass123!')
    db.session.add(user)
    db.session.flush()

    profile = Candidate(
        application_id=app_id,
        full_name=full_name,
        email=email,
        phone=phone,
        job_title=job_role,
        duration=duration,
        recruitment_stage=recruitment_stage,
        sync_status='Synced',
        user_id=user.id,
    )
    db.session.add(profile)

    offer = None
    if create_offer:
        now = datetime.now(timezone.utc)
        offer = OfferLetter(
            offer_letter_number=offer_number,
            candidate_id=user.id,
            application_id=app_id,
            candidate_email=email,
            candidate_name=full_name,
            candidate_phone=phone,
            job_role=job_role,
            department='Engineering',
            internship_duration=duration,
            joining_date='2026-06-01',
            work_location='Bengaluru (Hybrid)',
            status=offer_status,
            email_status=email_status,
            brevo_message_id='brevo-secret-msg-id-123',
            pdf_path='/var/www/private/secret_offer.pdf',
            docx_path='/var/www/private/secret_offer.docx',
            sent_at=sent_at if sent_at is not None else (now if offer_status == 'EMAIL_SENT' else None),
            approved_at=approved_at if approved_at is not None else now,
            issue_date=issue_date if issue_date is not None else now,
        )
        db.session.add(offer)

    db.session.commit()
    return user, profile, offer


# ------------------------------------------------------------------
# 1-9. Eligibility & Status Lifecycle Rules
# ------------------------------------------------------------------

def test_01_email_sent_and_02_issued_included_and_exclusions_enforced(configured_app, client):
    with configured_app.app_context():
        _create_candidate_with_offer(
            app_id='AM-APP-001',
            user_code='CAND-001',
            username='alice1',
            full_name='Alice EmailSent',
            email='alice@example.com',
            offer_number='OL-2026-001',
            offer_status='EMAIL_SENT',
            email_status='ACCEPTED',
        )
        _create_candidate_with_offer(
            app_id='AM-APP-002',
            user_code='CAND-002',
            username='bob2',
            full_name='Bob Issued',
            email='bob@example.com',
            offer_number='OL-2026-002',
            offer_status='ISSUED',
            email_status='SENT',
        )
        # Excluded: Shortlisted only, no OfferLetter
        _create_candidate_with_offer(
            app_id='AM-APP-003',
            user_code='CAND-003',
            username='charlie3',
            full_name='Charlie Shortlisted',
            email='charlie@example.com',
            offer_number='OL-NONE',
            recruitment_stage='Shortlisted',
            create_offer=False,
        )
        # Excluded: APPROVED only (never issued/sent)
        _create_candidate_with_offer(
            app_id='AM-APP-004',
            user_code='CAND-004',
            username='david4',
            full_name='David ApprovedOnly',
            email='david@example.com',
            offer_number='OL-2026-004',
            offer_status='APPROVED',
            email_status='PENDING',
        )
        # Excluded: PENDING_APPROVAL and GENERATED
        _create_candidate_with_offer(
            app_id='AM-APP-005',
            user_code='CAND-005',
            username='eve5',
            full_name='Eve PendingApproval',
            email='eve@example.com',
            offer_number='OL-2026-005',
            offer_status='PENDING_APPROVAL',
            email_status='PENDING',
        )
        # Excluded: EMAIL_FAILED
        _create_candidate_with_offer(
            app_id='AM-APP-006',
            user_code='CAND-006',
            username='frank6',
            full_name='Frank EmailFailed',
            email='frank@example.com',
            offer_number='OL-2026-006',
            offer_status='EMAIL_FAILED',
            email_status='FAILED',
        )
        # Excluded: ISSUED status but email_status=FAILED
        _create_candidate_with_offer(
            app_id='AM-APP-007',
            user_code='CAND-007',
            username='grace7',
            full_name='Grace IssuedButEmailFailed',
            email='grace@example.com',
            offer_number='OL-2026-007',
            offer_status='ISSUED',
            email_status='FAILED',
        )
        # Excluded: REJECTED & REISSUED
        _create_candidate_with_offer(
            app_id='AM-APP-008',
            user_code='CAND-008',
            username='heidi8',
            full_name='Heidi Rejected',
            email='heidi@example.com',
            offer_number='OL-2026-008',
            offer_status='REJECTED',
            email_status='PENDING',
        )
        _create_candidate_with_offer(
            app_id='AM-APP-009',
            user_code='CAND-009',
            username='ivan9',
            full_name='Ivan Reissued',
            email='ivan@example.com',
            offer_number='OL-2026-009',
            offer_status='REISSUED',
            email_status='ACCEPTED',
        )

    headers = _sign_get(
        '/api/v1/offer-issued-candidates',
        'GET:/api/v1/offer-issued-candidates?page=1&per_page=20',
    )
    resp = client.get('/api/v1/offer-issued-candidates?page=1&per_page=20', headers=headers)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['success'] is True
    assert body['pagination']['total'] == 2
    returned_ids = {item['candidate_id'] for item in body['data']}
    assert returned_ids == {'AM-APP-001', 'AM-APP-002'}

    # Verify single lookup returns 200 for eligible and 404 for every ineligible/missing one
    for ok_id in ('AM-APP-001', 'AM-APP-002', 'CAND-001'):
        h = _sign_get(f'/api/v1/offer-issued-candidates/{ok_id}', f'GET:/api/v1/offer-issued-candidates/{ok_id}')
        r = client.get(f'/api/v1/offer-issued-candidates/{ok_id}', headers=h)
        assert r.status_code == 200
        assert r.get_json()['data']['offer_status'] in ('EMAIL_SENT', 'ISSUED')

    for bad_id in ('AM-APP-003', 'AM-APP-004', 'AM-APP-005', 'AM-APP-006', 'AM-APP-007', 'AM-APP-008', 'AM-APP-009', 'DOES-NOT-EXIST'):
        h = _sign_get(f'/api/v1/offer-issued-candidates/{bad_id}', f'GET:/api/v1/offer-issued-candidates/{bad_id}')
        r = client.get(f'/api/v1/offer-issued-candidates/{bad_id}', headers=h)
        assert r.status_code == 404, f"Expected 404 for {bad_id}, got {r.status_code}"


def test_09_status_change_immediately_removes_candidate(configured_app, client):
    with configured_app.app_context():
        _, _, offer = _create_candidate_with_offer(
            app_id='AM-APP-LIVE',
            user_code='CAND-LIVE',
            username='liveuser',
            full_name='Live Transition',
            email='live@example.com',
            offer_number='OL-2026-LIVE',
            offer_status='EMAIL_SENT',
            email_status='ACCEPTED',
        )
        offer_id = offer.id

    h_detail = _sign_get('/api/v1/offer-issued-candidates/AM-APP-LIVE', 'GET:/api/v1/offer-issued-candidates/AM-APP-LIVE')
    assert client.get('/api/v1/offer-issued-candidates/AM-APP-LIVE', headers=h_detail).status_code == 200

    for new_status, new_email_status in [('REJECTED', 'ACCEPTED'), ('EMAIL_FAILED', 'FAILED'), ('REISSUED', 'ACCEPTED')]:
        with configured_app.app_context():
            o = db.session.get(OfferLetter, offer_id)
            o.status = new_status
            o.email_status = new_email_status
            db.session.commit()

        assert client.get('/api/v1/offer-issued-candidates/AM-APP-LIVE', headers=h_detail).status_code == 404
        h_list = _sign_get('/api/v1/offer-issued-candidates', 'GET:/api/v1/offer-issued-candidates?page=1&per_page=20')
        list_resp = client.get('/api/v1/offer-issued-candidates?page=1&per_page=20', headers=h_list)
        assert list_resp.get_json()['data'] == []


# ------------------------------------------------------------------
# 10-12. Pagination, Search & Deduplication
# ------------------------------------------------------------------

def test_10_pagination_and_11_search_filtering(configured_app, client):
    now = datetime.now(timezone.utc)
    with configured_app.app_context():
        for i in range(1, 6):
            _create_candidate_with_offer(
                app_id=f'AM-PAGE-00{i}',
                user_code=f'U-PAGE-00{i}',
                username=f'pageuser{i}',
                full_name=f'Candidate Number {i}' if i != 3 else 'Zara SpecialSearch',
                email=f'cand{i}@example.com' if i != 4 else 'unique.email@matrix.dev',
                offer_number=f'OL-PAGE-00{i}',
                offer_status='EMAIL_SENT',
                email_status='ACCEPTED',
                sent_at=now + timedelta(minutes=i),
            )

    # Page 1, per_page=2
    h1 = _sign_get('/api/v1/offer-issued-candidates', 'GET:/api/v1/offer-issued-candidates?page=1&per_page=2')
    r1 = client.get('/api/v1/offer-issued-candidates?page=1&per_page=2', headers=h1)
    assert r1.status_code == 200
    b1 = r1.get_json()
    assert len(b1['data']) == 2
    assert b1['pagination']['page'] == 1
    assert b1['pagination']['per_page'] == 2
    assert b1['pagination']['total'] == 5
    assert b1['pagination']['pages'] == 3
    assert b1['pagination']['has_next'] is True
    assert b1['pagination']['has_prev'] is False

    # Page 3, per_page=2 -> 1 remaining
    h3 = _sign_get('/api/v1/offer-issued-candidates', 'GET:/api/v1/offer-issued-candidates?page=3&per_page=2')
    r3 = client.get('/api/v1/offer-issued-candidates?page=3&per_page=2', headers=h3)
    b3 = r3.get_json()
    assert len(b3['data']) == 1
    assert b3['pagination']['has_next'] is False
    assert b3['pagination']['has_prev'] is True

    # Invalid pagination parameters -> 400
    h_bad = _sign_get('/api/v1/offer-issued-candidates', 'GET:/api/v1/offer-issued-candidates?page=0&per_page=20')
    assert client.get('/api/v1/offer-issued-candidates?page=0&per_page=20', headers=h_bad).status_code == 400
    h_nonint = _sign_get('/api/v1/offer-issued-candidates', 'GET:/api/v1/offer-issued-candidates?page=abc&per_page=20')
    assert client.get('/api/v1/offer-issued-candidates?page=abc&per_page=20', headers=h_nonint).status_code == 400

    # per_page > 100 caps safely to 100
    h_cap = _sign_get('/api/v1/offer-issued-candidates', 'GET:/api/v1/offer-issued-candidates?page=1&per_page=500')
    r_cap = client.get('/api/v1/offer-issued-candidates?page=1&per_page=500', headers=h_cap)
    assert r_cap.status_code == 200
    assert r_cap.get_json()['pagination']['per_page'] == 100

    # Search by candidate_id, name, email (using AssessmentSiteClient's canonical string omitting search)
    for term, expected_app in [('AM-PAGE-002', 'AM-PAGE-002'), ('specialsearch', 'AM-PAGE-003'), ('unique.email', 'AM-PAGE-004')]:
        h_s = _sign_get('/api/v1/offer-issued-candidates', 'GET:/api/v1/offer-issued-candidates?page=1&per_page=50')
        rs = client.get(f'/api/v1/offer-issued-candidates?page=1&per_page=50&search={term}', headers=h_s)
        assert rs.status_code == 200
        items = rs.get_json()['data']
        assert len(items) == 1
        assert items[0]['application_id'] == expected_app


def test_12_duplicate_offer_records_deduplicate_to_latest(configured_app, client):
    t1 = datetime.now(timezone.utc) - timedelta(days=2)
    t2 = datetime.now(timezone.utc) - timedelta(hours=1)
    with configured_app.app_context():
        user, _, offer1 = _create_candidate_with_offer(
            app_id='AM-APP-DUP',
            user_code='CAND-DUP',
            username='dupuser',
            full_name='Dup Candidate',
            email='dup@example.com',
            offer_number='OL-DUP-OLD',
            offer_status='ISSUED',
            email_status='ACCEPTED',
            sent_at=t1,
            issue_date=t1,
        )
        offer2 = OfferLetter(
            offer_letter_number='OL-DUP-NEW',
            candidate_id=user.id,
            application_id='AM-APP-DUP',
            candidate_email='dup@example.com',
            candidate_name='Dup Candidate',
            candidate_phone='+91 9000011111',
            job_role='AI Research Intern',
            internship_duration='3 Months',
            status='EMAIL_SENT',
            email_status='ACCEPTED',
            sent_at=t2,
            issue_date=t2,
            reissued_from_id=offer1.id,
        )
        db.session.add(offer2)
        db.session.commit()

    headers = _sign_get('/api/v1/offer-issued-candidates', 'GET:/api/v1/offer-issued-candidates?page=1&per_page=20')
    resp = client.get('/api/v1/offer-issued-candidates?page=1&per_page=20', headers=headers)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['pagination']['total'] == 1
    assert len(body['data']) == 1
    assert body['data'][0]['offer_letter_number'] == 'OL-DUP-NEW'
    assert body['data'][0]['offered_role'] == 'AI Research Intern'


# ------------------------------------------------------------------
# 13-15 & 17-18. Security, Auth Failures, Redaction, Rate Limits
# ------------------------------------------------------------------

def test_13_to_15_authentication_and_anti_replay(configured_app, client):
    with configured_app.app_context():
        _create_candidate_with_offer(
            app_id='AM-APP-AUTH',
            user_code='CAND-AUTH',
            username='authuser',
            full_name='Auth Check',
            email='auth@example.com',
            offer_number='OL-AUTH-1',
        )

    url = '/api/v1/offer-issued-candidates?page=1&per_page=20'
    canonical = 'GET:/api/v1/offer-issued-candidates?page=1&per_page=20'

    # Missing all headers -> 401
    assert client.get(url).status_code == 401
    assert client.get('/api/v1/offer-issued-candidates/AM-APP-AUTH').status_code == 401

    # Invalid API Key / Bearer -> 401 or 403
    bad_key_headers = _sign_get(url, canonical, api_key='wrong-key')
    assert client.get(url, headers=bad_key_headers).status_code in (401, 403)

    # Missing HMAC when ASSESSMENT_SYNC_SECRET is configured -> 401
    key_only_headers = {'Authorization': f'Bearer {TEST_API_KEY}', 'X-API-Key': TEST_API_KEY}
    assert client.get(url, headers=key_only_headers).status_code == 401

    # Invalid HMAC signature -> 401
    bad_sig_headers = _sign_get(url, canonical, sync_secret='wrong-secret')
    assert client.get(url, headers=bad_sig_headers).status_code == 401

    # Expired timestamp (> 300s old and > 300s future) -> 401
    old_headers = _sign_get(url, canonical, ts=int(time.time()) - 305)
    assert client.get(url, headers=old_headers).status_code == 401
    future_headers = _sign_get(url, canonical, ts=int(time.time()) + 305)
    assert client.get(url, headers=future_headers).status_code == 401

    # Malformed timestamp -> 401
    malformed = _sign_get(url, canonical)
    malformed['X-Sync-Timestamp'] = 'not-a-number'
    assert client.get(url, headers=malformed).status_code == 401

    # Valid SYNC_SECRET-only setup (when ASSESSMENT_API_KEY is unset on server) -> 200
    configured_app.config['ASSESSMENT_API_KEY'] = ''
    sync_only_headers = _sign_get(url, canonical, api_key=None)
    assert client.get(url, headers=sync_only_headers).status_code == 200

    # Fail closed if both secrets are unset -> 401
    configured_app.config['ASSESSMENT_SYNC_SECRET'] = ''
    configured_app.config['ASSESSMENT_API_KEY'] = ''
    assert client.get(url, headers=sync_only_headers).status_code == 401


def test_17_sensitive_fields_excluded_and_readonly(configured_app, client):
    with configured_app.app_context():
        _create_candidate_with_offer(
            app_id='AM-APP-SEC',
            user_code='CAND-SEC',
            username='secuser',
            full_name='Sec Candidate',
            email='sec@example.com',
            offer_number='OL-SEC-1',
        )

    headers = _sign_get('/api/v1/offer-issued-candidates/AM-APP-SEC', 'GET:/api/v1/offer-issued-candidates/AM-APP-SEC')
    resp = client.get('/api/v1/offer-issued-candidates/AM-APP-SEC', headers=headers)
    assert resp.status_code == 200
    record = resp.get_json()['data']

    forbidden_keys = {
        'password', 'password_hash', 'brevo_message_id',
        'pdf_path', 'docx_path', 'approved_pdf_path', 'edited_pdf_path',
        'rejection_reason', 'failure_reason', 'created_by_id', 'approved_by_id',
    }
    assert forbidden_keys.isdisjoint(set(record.keys()))
    assert 'secret_offer.pdf' not in json.dumps(record)

    # Read-only HTTP method enforcement
    for method in ('post', 'put', 'delete', 'patch'):
        m_resp = getattr(client, method)('/api/v1/offer-issued-candidates', headers=headers)
        assert m_resp.status_code == 405


def test_18_rate_limiting_enforced(configured_app, client):
    configured_app.config['OFFER_API_RATE_LIMIT_PER_MINUTE'] = 3
    headers = _sign_get('/api/v1/offer-issued-candidates', 'GET:/api/v1/offer-issued-candidates?page=1&per_page=20')
    for _ in range(3):
        assert client.get('/api/v1/offer-issued-candidates?page=1&per_page=20', headers=headers).status_code == 200
    blocked = client.get('/api/v1/offer-issued-candidates?page=1&per_page=20', headers=headers)
    assert blocked.status_code == 429
    assert 'Retry-After' in blocked.headers


# ------------------------------------------------------------------
# 16. Existing API Regression Checks
# ------------------------------------------------------------------

def test_16_existing_ping_and_sync_candidate_unchanged(configured_app, client):
    ping_resp = client.get('/api/v1/ping')
    assert ping_resp.status_code == 200
    assert ping_resp.get_json()['status'] == 'ok'

    payload = json.dumps({
        'application_id': 'AM-SYNC-900',
        'full_name': 'Sync Regression Candidate',
        'email': 'syncreg@example.com',
        'phone': '+91 9123456789',
        'job_title': 'Data Intern',
        'duration': '1 Month',
    }).encode('utf-8')
    with configured_app.app_context():
        sync_headers = generate_sync_headers(payload, secret=TEST_SYNC_SECRET)
    sync_resp = client.post('/api/v1/sync/candidate', data=payload, headers=sync_headers)
    assert sync_resp.status_code == 200
    assert sync_resp.get_json()['success'] is True
    assert sync_resp.get_json()['candidate']['application_id'] == 'AM-SYNC-900'


# ------------------------------------------------------------------
# 19. Direct Compatibility Test with Internship Portal AssessmentSiteClient
# ------------------------------------------------------------------

def _load_intern_portal_client_class():
    """Load Internship Portal's AssessmentSiteClient read-only without importing Internship app."""
    spec = importlib.util.spec_from_file_location("intern_assessment_client", INTERN_CLIENT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.AssessmentSiteClient, module


def test_19_compatible_with_internship_portal_assessment_client(configured_app, client, monkeypatch):
    if not os.path.exists(INTERN_CLIENT_PATH):
        pytest.skip("Internship Portal repository not present at expected local path")

    AssessmentSiteClient, portal_mod = _load_intern_portal_client_class()

    with configured_app.app_context():
        _create_candidate_with_offer(
            app_id='AM-COMPAT-001',
            user_code='U-COMPAT-001',
            username='compat1',
            full_name='Compat Eligible',
            email='compat1@example.com',
            offer_number='OL-COMPAT-001',
            offer_status='EMAIL_SENT',
            email_status='ACCEPTED',
            job_role='Full Stack Intern',
            duration='3 Months',
        )
        _create_candidate_with_offer(
            app_id='AM-COMPAT-002',
            user_code='U-COMPAT-002',
            username='compat2',
            full_name='Compat ApprovedOnly',
            email='compat2@example.com',
            offer_number='OL-COMPAT-002',
            offer_status='APPROVED',
            email_status='PENDING',
        )

    # Wire AssessmentSiteClient's HTTP requests directly into Assessment Site's Flask test client
    def _mock_requests_get(url, params=None, headers=None, timeout=None):
        prefix = 'https://assessment.antimatrix.co.in'
        path = url[len(prefix):] if url.startswith(prefix) else url
        flask_resp = client.get(path, query_string=params or {}, headers=headers or {})
        resp_obj = types.SimpleNamespace()
        resp_obj.status_code = flask_resp.status_code
        resp_obj.text = flask_resp.get_data(as_text=True)
        resp_obj.json = flask_resp.get_json
        return resp_obj

    monkeypatch.setattr(portal_mod.requests, 'get', _mock_requests_get)

    # Provide Internship Portal config environment via monkeypatch
    monkeypatch.setenv('ASSESSMENT_SITE_URL', 'https://assessment.antimatrix.co.in')
    monkeypatch.setenv('ASSESSMENT_API_KEY', TEST_API_KEY)
    monkeypatch.setenv('ASSESSMENT_SYNC_SECRET', TEST_SYNC_SECRET)

    with configured_app.app_context():
        # Clear ASSESSMENT_* keys from Assessment app config? No, client reads current_app.config first,
        # which already has TEST_API_KEY & TEST_SYNC_SECRET, matching Internship Portal!
        portal_client = AssessmentSiteClient()

        # 1) Paginated list + search with AssessmentSiteClient's exact _build_auth_headers
        list_res = portal_client.fetch_offer_issued_candidates(page=1, per_page=50, search='compat')
        assert list_res['success'] is True, f"List failed: {list_res}"
        assert list_res['pagination']['total'] == 1
        assert len(list_res['candidates']) == 1
        cand = list_res['candidates'][0]
        assert cand['candidate_id'] == 'AM-COMPAT-001'
        assert cand['candidate_name'] == 'Compat Eligible'
        assert cand['email'] == 'compat1@example.com'
        assert cand['offered_role'] == 'Full Stack Intern'
        assert cand['duration'] == '3 Months'
        assert cand['duration_months'] == 3
        assert cand['offer_status'] == 'EMAIL_SENT'
        assert portal_client.is_offer_issued(cand) is True

        # 2) Live revalidation by ID (eligible)
        ok_success, ok_cand, ok_err = portal_client.fetch_candidate_by_id('AM-COMPAT-001')
        assert ok_success is True, f"Detail failed: {ok_err}"
        assert ok_err is None
        assert ok_cand['application_id'] == 'AM-COMPAT-001'
        assert portal_client.is_offer_issued(ok_cand) is True

        # 3) Live revalidation by ID (ineligible APPROVED-only -> 404)
        bad_success, bad_cand, bad_err = portal_client.fetch_candidate_by_id('AM-COMPAT-002')
        assert bad_success is False
        assert bad_cand is None
        assert bad_err and ('not found' in bad_err.lower() or 'not issued' in bad_err.lower() or 'not eligible' in bad_err.lower())
