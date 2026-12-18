"""Tests for Assessment Portal POST /api/v1/candidates/<candidate_id>/issue-offer."""
import hashlib
import hmac
import json
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import docx
import pytest

from models import Assessment, Attempt, Candidate, Credential, OfferLetter, OfferLetterTemplate, Result, User, db
from services.offer_issued_api_service import reset_rate_limiter

TEST_SYNC_SECRET = "test-issue-offer-secret-2026"
TEST_API_KEY = "test-issue-offer-key-2026"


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


def _sign_post(body_dict, sync_secret=TEST_SYNC_SECRET, api_key=TEST_API_KEY, ts=None):
    raw_bytes = json.dumps(body_dict).encode('utf-8')
    headers = {'Content-Type': 'application/json'}
    if api_key:
        headers['Authorization'] = f"Bearer {api_key}"
        headers['X-API-Key'] = api_key
    if sync_secret:
        ts_val = str(int(time.time()) if ts is None else int(ts))
        msg = f"{ts_val}.".encode('utf-8') + raw_bytes
        sig = hmac.new(sync_secret.encode('utf-8'), msg, hashlib.sha256).hexdigest()
        headers['X-Sync-Timestamp'] = ts_val
        headers['X-Sync-Signature'] = sig
    return raw_bytes, headers


def _seed_template(tmp_dir):
    t = OfferLetterTemplate.query.filter_by(is_default=True).first()
    if t and os.path.exists(t.file_path):
        return t
    docx_path = os.path.join(tmp_dir, "test_offer_tmpl.docx")
    d = docx.Document()
    d.add_paragraph("Offer Letter {{offer_letter_number}}")
    d.add_paragraph("Candidate: {{candidate_name}} ({{application_id}})")
    d.add_paragraph("Role: {{job_role}} | Duration: {{internship_duration}}")
    d.add_paragraph("Joining: {{joining_date}} | Issued: {{issue_date}}")
    d.save(docx_path)
    t = OfferLetterTemplate(
        name="Test Default Offer Template",
        filename="test_offer_tmpl.docx",
        file_path=docx_path,
        version=1,
        template_type="DOCX",
        is_default=True,
        is_active=True,
    )
    db.session.add(t)
    db.session.flush()
    return t


def _seed_passed_cand(app_id, name, email, department, duration="3_months", passed=True, status="COMPLETED"):
    assm = Assessment.query.filter_by(code="01").first()
    if not assm:
        assm = Assessment(code="01", title="GENERAL", duration_minutes=60, pass_percentage=40.0, mcq_count=10, aptitude_count=5, coding_count=1, is_active=True)
        db.session.add(assm)
        db.session.flush()

    user = User(user_id=app_id, username=app_id.lower(), email=email, full_name=name, role="CANDIDATE", is_active=True)
    user.set_password("CandPass@2026!")
    db.session.add(user)
    db.session.flush()

    cand = Candidate(application_id=app_id, full_name=name, email=email, phone="9876543210", job_title="Internship", department=department, duration=duration, user_id=user.id)
    db.session.add(cand)

    now = datetime.now(timezone.utc)
    cred = Credential(user_id=user.id, assessment_id=assm.id, credential_key=f"CRED-{app_id[-6:]}", expires_at=now + timedelta(days=2), status="USED")
    db.session.add(cred)
    db.session.flush()

    att = Attempt(credential_id=cred.id, candidate_id=user.id, assessment_id=assm.id, status=status, started_at=now - timedelta(minutes=20), expires_at=now + timedelta(minutes=20), submitted_at=now if status == "COMPLETED" else None)
    db.session.add(att)
    db.session.flush()

    res = Result(attempt_id=att.id, candidate_id=user.id, assessment_id=assm.id, total_questions=16, answered_questions=16, correct_answers=15 if passed else 2, score=95.0 if passed else 12.0, max_score=100.0, percentage=95.0 if passed else 12.0, passed=passed)
    db.session.add(res)
    db.session.commit()
    return user, cand


def _fake_pdf_convert(src_docx, out_pdf):
    os.makedirs(os.path.dirname(out_pdf), exist_ok=True)
    with open(out_pdf, 'wb') as f:
        f.write(b'%PDF-1.4\n%Mock Offer PDF\n%%EOF\n')
    return True, None


def test_issue_offer_requires_auth_and_post_only(configured_app, client):
    assert client.get("/api/v1/candidates/AM-APP-000625/issue-offer").status_code == 405
    assert client.post("/api/v1/candidates/AM-APP-000625/issue-offer", json={}).status_code == 401


def test_issue_offer_approval_gate_idempotency_and_brevo_retry(configured_app, client):
    with tempfile.TemporaryDirectory() as tmp_dir:
        with configured_app.app_context():
            _seed_template(tmp_dir)
            _seed_passed_cand(
                "AM-APP-000625",
                "N BAHULI NAIDU",
                "bahuli@example.com",
                "ARTIFICIAL INTELLIGENCE & MACHINE LEARNING",
                duration="3_months",
            )
            _seed_passed_cand(
                "AM-APP-000611",
                "Failed Student",
                "failed@example.com",
                "DATA ANALYTICS",
                duration="1_month",
                passed=False,
            )

        with patch("services.offer_letter_service.convert_docx_to_pdf", side_effect=_fake_pdf_convert), \
             patch("services.offer_letter_service.send_offer_letter_brevo_email") as mock_brevo:
            mock_brevo.return_value = (True, "Accepted", "brevo-offer-1")

            # 1. Failed student rejected cleanly
            b_fail, h_fail = _sign_post({"confirm_approval": True})
            r_fail = client.post("/api/v1/candidates/AM-APP-000611/issue-offer", data=b_fail, headers=h_fail)
            assert r_fail.status_code == 400
            mock_brevo.assert_not_called()

            # 2. Missing approval -> creates PENDING_APPROVAL and returns 409 APPROVAL_REQUIRED (zero email sent)
            b1, h1 = _sign_post({"confirm_approval": False, "joining_date": "2026-12-28"})
            r1 = client.post("/api/v1/candidates/AM-APP-000625/issue-offer", data=b1, headers=h1)
            assert r1.status_code == 409
            d1 = r1.get_json()
            assert d1["error_code"] == "APPROVAL_REQUIRED"
            assert "/review" in d1["approval_url"]
            mock_brevo.assert_not_called()

            # 3. Confirm approval -> approves same OfferLetter and dispatches once!
            b2, h2 = _sign_post({"confirm_approval": True})
            r2 = client.post("/api/v1/candidates/AM-APP-000625/issue-offer", data=b2, headers=h2)
            assert r2.status_code == 200
            d2 = r2.get_json()
            assert d2["success"] is True
            assert d2["offer_issued"] is True
            assert d2["candidate"]["offer_issued"] is True
            assert d2["candidate"]["offer_status"] == "EMAIL_SENT"
            assert d2["candidate"]["internship_role"] == "AI/ML Intern"
            assert d2["candidate"]["internship_duration"] == "3 Months"
            mock_brevo.assert_called_once()

            # 4. Duplicate click -> returns already_issued=True, no duplicate offer or second email!
            b3, h3 = _sign_post({"confirm_approval": True})
            r3 = client.post("/api/v1/candidates/AM-APP-000625/issue-offer", data=b3, headers=h3)
            assert r3.status_code == 200
            assert r3.get_json()["already_issued"] is True
            mock_brevo.assert_called_once()

        with configured_app.app_context():
            offers = OfferLetter.query.filter_by(application_id="AM-APP-000625").all()
            assert len(offers) == 1


def test_issue_offer_email_failure_and_rejected_guard(configured_app, client):
    with tempfile.TemporaryDirectory() as tmp_dir:
        with configured_app.app_context():
            _seed_template(tmp_dir)
            _seed_passed_cand(
                "AM-APP-000624",
                "RIDHIMA GOEL",
                "ridhima@example.com",
                "WEB DEVELOPMENT",
                duration="1_month",
            )
            u_rej, _ = _seed_passed_cand(
                "AM-APP-000699",
                "Rejected Offer Cand",
                "rej@example.com",
                "DATA ANALYTICS",
                duration="3_months",
            )
            db.session.add(OfferLetter(
                offer_letter_number="AM-OFFER-REJ-1",
                candidate_id=u_rej.id,
                application_id="AM-APP-000699",
                candidate_name="Rejected Offer Cand",
                candidate_email="rej@example.com",
                job_role="Data Analytics Intern",
                department="DATA ANALYTICS",
                internship_duration="3 Months",
                status="REJECTED",
                email_status="PENDING",
            ))
            db.session.commit()

        # Rejected offer stays blocked even when confirm_approval=True
        br, hr = _sign_post({"confirm_approval": True})
        rr = client.post("/api/v1/candidates/AM-APP-000699/issue-offer", data=br, headers=hr)
        assert rr.status_code == 409
        assert rr.get_json()["error_code"] == "APPROVAL_REQUIRED"

        # Brevo failure sets EMAIL_FAILED, then retry succeeds with same offer number
        with patch("services.offer_letter_service.convert_docx_to_pdf", side_effect=_fake_pdf_convert), \
             patch("services.offer_letter_service.send_offer_letter_brevo_email") as mock_brevo:
            mock_brevo.return_value = (False, "Brevo 500", None)
            b_ok, h_ok = _sign_post({"confirm_approval": True})
            r_fail = client.post("/api/v1/candidates/AM-APP-000624/issue-offer", data=b_ok, headers=h_ok)
            assert r_fail.status_code == 502
            dfail = r_fail.get_json()
            assert dfail["offer_status"] == "EMAIL_FAILED"
            assert dfail["candidate"]["offer_issued"] is False
            offer_num = dfail["offer_letter_number"]

            mock_brevo.return_value = (True, "Accepted", "brevo-retry-ok")
            b_ret, h_ret = _sign_post({"confirm_approval": True})
            r_ok = client.post("/api/v1/candidates/AM-APP-000624/issue-offer", data=b_ret, headers=h_ret)
            assert r_ok.status_code == 200
            assert r_ok.get_json()["offer_letter_number"] == offer_num
