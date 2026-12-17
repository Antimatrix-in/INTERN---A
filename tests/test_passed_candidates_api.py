"""
Automated Tests for Assessment Portal Read-Only Passed Candidates API:
  - GET /api/v1/passed-candidates
  - GET /api/v1/passed-candidates/<candidate_id>
"""
import hashlib
import hmac
import time
from datetime import datetime, timedelta, timezone

import pytest

from models import Assessment, Attempt, Candidate, Credential, OfferLetter, Result, User, db
from services.offer_issued_api_service import reset_rate_limiter

TEST_SYNC_SECRET = "test-passed-api-sync-secret-2026"
TEST_API_KEY = "test-passed-api-key-2026"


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


def _sign_get(canonical_message, sync_secret=TEST_SYNC_SECRET, api_key=TEST_API_KEY, ts=None):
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


def _seed_assessment(code="01", title="GENERAL", pass_percentage=40.0):
    a = Assessment.query.filter_by(code=code).first()
    if not a:
        a = Assessment(
            code=code,
            title=title,
            duration_minutes=60,
            pass_percentage=pass_percentage,
            mcq_count=10,
            aptitude_count=5,
            coding_count=1,
            is_active=True,
        )
        db.session.add(a)
        db.session.flush()
    return a


def _seed_candidate_attempt(
    *,
    app_id,
    full_name,
    email,
    phone="9876543210",
    department="ARTIFICIAL INTELLIGENCE & MACHINE LEARNING",
    job_title="AI/ML INTERN",
    duration="3_months",
    attempt_status="COMPLETED",
    cred_status="USED",
    create_result=True,
    percentage=95.0,
    passed=True,
    violation_reason=None,
    auto_submission_reason=None,
    offer_status=None,
    email_status=None,
    assessment=None,
):
    assm = assessment or _seed_assessment()
    user = User(
        user_id=app_id,
        username=app_id.lower(),
        email=email,
        full_name=full_name,
        role='CANDIDATE',
        is_active=True,
        source_system='antimatrix_db',
    )
    user.set_password('CandPass@2026!')
    db.session.add(user)
    db.session.flush()

    prof = Candidate(
        application_id=app_id,
        full_name=full_name,
        email=email,
        phone=phone,
        job_title=job_title,
        department=department,
        duration=duration,
        user_id=user.id,
        sync_status='Synced',
    )
    db.session.add(prof)

    now = datetime.now(timezone.utc)
    cred = Credential(
        user_id=user.id,
        assessment_id=assm.id,
        credential_key=f"CRED-{app_id[-6:]}",
        expires_at=now + timedelta(days=2),
        status=cred_status,
    )
    db.session.add(cred)
    db.session.flush()

    att = Attempt(
        credential_id=cred.id,
        candidate_id=user.id,
        assessment_id=assm.id,
        status=attempt_status,
        started_at=now - timedelta(minutes=30),
        expires_at=now + timedelta(minutes=30),
        submitted_at=now if attempt_status == 'COMPLETED' else None,
        violation_reason=violation_reason,
        auto_submission_reason=auto_submission_reason,
        auto_submitted=bool(auto_submission_reason),
    )
    db.session.add(att)
    db.session.flush()

    if create_result:
        res = Result(
            attempt_id=att.id,
            candidate_id=user.id,
            assessment_id=assm.id,
            total_questions=16,
            answered_questions=16,
            correct_answers=15,
            score=percentage,
            max_score=100.0,
            percentage=percentage,
            passed=passed,
        )
        db.session.add(res)

    if offer_status:
        ol = OfferLetter(
            offer_letter_number=f"AM-OFFER-{app_id[-6:]}",
            candidate_id=user.id,
            application_id=app_id,
            candidate_name=full_name,
            candidate_email=email,
            candidate_phone=phone,
            job_role=job_title,
            department=department,
            internship_duration=duration,
            status=offer_status,
            email_status=email_status or ('ACCEPTED' if offer_status in ('EMAIL_SENT', 'ISSUED') else 'PENDING'),
            sent_at=now if offer_status in ('EMAIL_SENT', 'ISSUED') else None,
        )
        db.session.add(ol)

    db.session.commit()
    return user, prof


def test_passed_candidates_includes_no_offer_and_pending_offer_and_excludes_failed_incomplete(configured_app, client):
    with configured_app.app_context():
        assm = _seed_assessment(code="GEN-01", pass_percentage=40.0)
        _seed_candidate_attempt(
            app_id="AM-APP-000625",
            full_name="N BAHULI NAIDU",
            email="bahuli@example.com",
            department="ARTIFICIAL INTELLIGENCE & MACHINE LEARNING",
            job_title="AI/ML INTERN",
            duration="3_months",
            percentage=95.0,
            passed=True,
            offer_status=None,
            assessment=assm,
        )
        _seed_candidate_attempt(
            app_id="AM-APP-000624",
            full_name="RIDHIMA GOEL",
            email="ridhima@example.com",
            department="ARTIFICIAL INTELLIGENCE & MACHINE LEARNING",
            job_title="AI/ML INTERN",
            duration="3_months",
            percentage=100.0,
            passed=True,
            offer_status=None,
            assessment=assm,
        )
        _seed_candidate_attempt(
            app_id="AM-APP-000615",
            full_name="Pending Offer Passed",
            email="pending@example.com",
            department="WEB DEVELOPMENT",
            job_title="WEB DEVELOPMENT INTERN",
            duration="1_month",
            percentage=97.0,
            passed=True,
            offer_status="PENDING_APPROVAL",
            assessment=assm,
        )
        _seed_candidate_attempt(
            app_id="AM-APP-000620",
            full_name="Issued Offer Passed",
            email="issued@example.com",
            department="DATA ANALYTICS",
            job_title="DATA ANALYTICS INTERN",
            duration="3_months",
            percentage=80.0,
            passed=True,
            offer_status="EMAIL_SENT",
            email_status="ACCEPTED",
            assessment=assm,
        )
        # Excluded cases
        _seed_candidate_attempt(
            app_id="AM-APP-000611",
            full_name="Failed Candidate",
            email="failed@example.com",
            percentage=12.0,
            passed=False,
            assessment=assm,
        )
        _seed_candidate_attempt(
            app_id="AM-APP-000602",
            full_name="In Progress Attempt",
            email="inprogress@example.com",
            attempt_status="IN_PROGRESS",
            create_result=False,
            assessment=assm,
        )
        _seed_candidate_attempt(
            app_id="AM-APP-000698",
            full_name="Timed Out Attempt",
            email="timedout@example.com",
            attempt_status="TIMED_OUT",
            percentage=90.0,
            passed=True,
            assessment=assm,
        )
        _seed_candidate_attempt(
            app_id="AM-APP-000699",
            full_name="Disqualified Attempt",
            email="disq@example.com",
            attempt_status="COMPLETED",
            percentage=95.0,
            passed=True,
            auto_submission_reason="DISQUALIFIED_PROCTORING",
            assessment=assm,
        )
        _seed_candidate_attempt(
            app_id="AM-APP-000700",
            full_name="Invalidated Credential",
            email="invalidcred@example.com",
            cred_status="INVALIDATED",
            attempt_status="COMPLETED",
            percentage=95.0,
            passed=True,
            assessment=assm,
        )

    hdrs = _sign_get("GET:/api/v1/passed-candidates?page=1&per_page=25")
    resp = client.get("/api/v1/passed-candidates?page=1&per_page=25", headers=hdrs)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    ids = {c["application_id"] for c in body["data"]}
    assert ids == {"AM-APP-000625", "AM-APP-000624", "AM-APP-000615", "AM-APP-000620"}

    by_id = {c["application_id"]: c for c in body["data"]}
    assert by_id["AM-APP-000625"]["assessment_score"] == 95.0
    assert by_id["AM-APP-000625"]["offer_issued"] is False
    assert by_id["AM-APP-000625"]["offer_status"] == "NOT_ISSUED"
    assert by_id["AM-APP-000625"]["internship_domain"] == "ARTIFICIAL INTELLIGENCE & MACHINE LEARNING"
    assert by_id["AM-APP-000624"]["assessment_score"] == 100.0
    assert by_id["AM-APP-000620"]["offer_issued"] is True

    # Ensure existing /offer-issued-candidates remains strictly offer-issued only
    ohdrs = _sign_get("GET:/api/v1/offer-issued-candidates?page=1&per_page=25")
    oresp = client.get("/api/v1/offer-issued-candidates?page=1&per_page=25", headers=ohdrs)
    assert oresp.status_code == 200
    oids = {c["application_id"] for c in oresp.get_json()["data"]}
    assert oids == {"AM-APP-000620"}


def test_passed_candidate_detail_and_filters_and_auth(configured_app, client):
    with configured_app.app_context():
        assm = _seed_assessment(code="CUSTOM-75", pass_percentage=75.0)
        _seed_candidate_attempt(
            app_id="AM-APP-000701",
            full_name="High Bar Pass",
            email="hbpass@example.com",
            department="WEB DEVELOPMENT",
            duration="1_month",
            percentage=78.0,
            passed=True,
            assessment=assm,
        )
        _seed_candidate_attempt(
            app_id="AM-APP-000702",
            full_name="High Bar Fail",
            email="hbfail@example.com",
            department="WEB DEVELOPMENT",
            duration="1_month",
            percentage=60.0,
            passed=False,
            assessment=assm,
        )

    # Unauthenticated rejected
    assert client.get("/api/v1/passed-candidates").status_code == 401
    # Detail hit & miss
    r_ok = client.get(
        "/api/v1/passed-candidates/AM-APP-000701",
        headers=_sign_get("GET:/api/v1/passed-candidates/AM-APP-000701"),
    )
    assert r_ok.status_code == 200
    assert r_ok.get_json()["candidate"]["pass_percentage"] == 75.0

    r_miss = client.get(
        "/api/v1/passed-candidates/AM-APP-000702",
        headers=_sign_get("GET:/api/v1/passed-candidates/AM-APP-000702"),
    )
    assert r_miss.status_code == 404

    # Read-only method enforcement
    assert client.post("/api/v1/passed-candidates").status_code == 405


def test_passed_candidates_pagination_dedup_and_filters(configured_app, client):
    with configured_app.app_context():
        assm = _seed_assessment(code="PG-01", pass_percentage=40.0)
        u1, _ = _seed_candidate_attempt(
            app_id="AM-APP-000801",
            full_name="Alice AIML",
            email="alice@example.com",
            department="ARTIFICIAL INTELLIGENCE & MACHINE LEARNING",
            duration="3_months",
            percentage=92.0,
            passed=True,
            offer_status="EMAIL_SENT",
            email_status="ACCEPTED",
            assessment=assm,
        )
        # Second OfferLetter for Alice should NOT duplicate her in /passed-candidates
        db.session.add(OfferLetter(
            offer_letter_number="AM-OFFER-DUP-801",
            candidate_id=u1.id,
            application_id="AM-APP-000801",
            candidate_name="Alice AIML",
            candidate_email="alice@example.com",
            job_role="AI/ML INTERN",
            department="ARTIFICIAL INTELLIGENCE & MACHINE LEARNING",
            internship_duration="3_months",
            status="PENDING_APPROVAL",
            email_status="PENDING",
        ))
        _seed_candidate_attempt(
            app_id="AM-APP-000802",
            full_name="Bob Fullstack",
            email="bob@example.com",
            department="WEB DEVELOPMENT",
            job_title="WEB DEVELOPMENT INTERN",
            duration="1_month",
            percentage=75.0,
            passed=True,
            offer_status=None,
            assessment=assm,
        )
        _seed_candidate_attempt(
            app_id="AM-APP-000803",
            full_name="Cara Analytics",
            email="cara@example.com",
            department="DATA ANALYTICS",
            job_title="DATA ANALYTICS INTERN",
            duration="3_months",
            percentage=88.0,
            passed=True,
            offer_status="PENDING_APPROVAL",
            assessment=assm,
        )
        _seed_candidate_attempt(
            app_id="AM-APP-000804",
            full_name="Abandoned Attempt",
            email="abandoned@example.com",
            attempt_status="ABANDONED",
            percentage=90.0,
            passed=True,
            assessment=assm,
        )
        db.session.commit()

    # Page 1 & 2 with per_page=2 across 3 eligible passed candidates
    r1 = client.get(
        "/api/v1/passed-candidates?page=1&per_page=2",
        headers=_sign_get("GET:/api/v1/passed-candidates?page=1&per_page=2"),
    )
    r2 = client.get(
        "/api/v1/passed-candidates?page=2&per_page=2",
        headers=_sign_get("GET:/api/v1/passed-candidates?page=2&per_page=2"),
    )
    assert r1.status_code == 200 and r2.status_code == 200
    d1, d2 = r1.get_json(), r2.get_json()
    assert d1["pagination"]["total"] == 3
    assert d1["pagination"]["pages"] == 2
    all_ids = [c["application_id"] for c in d1["data"] + d2["data"]]
    assert len(all_ids) == 3
    assert set(all_ids) == {"AM-APP-000801", "AM-APP-000802", "AM-APP-000803"}

    # Domain filter FULLSTACK matches WEB DEVELOPMENT
    rf = client.get(
        "/api/v1/passed-candidates?page=1&per_page=10&domain=FULLSTACK",
        headers=_sign_get("GET:/api/v1/passed-candidates?page=1&per_page=10"),
    )
    assert rf.status_code == 200
    assert [c["application_id"] for c in rf.get_json()["data"]] == ["AM-APP-000802"]

    # Offer pending filter returns 802 (NOT_ISSUED) and 803 (PENDING_APPROVAL)
    rp = client.get(
        "/api/v1/passed-candidates?page=1&per_page=10&offer_status=pending",
        headers=_sign_get("GET:/api/v1/passed-candidates?page=1&per_page=10"),
    )
    assert rp.status_code == 200
    assert {c["application_id"] for c in rp.get_json()["data"]} == {"AM-APP-000802", "AM-APP-000803"}
