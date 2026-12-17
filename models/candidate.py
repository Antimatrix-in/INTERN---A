from datetime import datetime, timezone
from .database import db

class Candidate(db.Model):
    __tablename__ = 'candidates'

    id = db.Column(db.Integer, primary_key=True)
    application_id = db.Column(db.String(50), unique=True, nullable=False, index=True)
    full_name = db.Column(db.String(160), nullable=False)
    email = db.Column(db.String(120), nullable=False, index=True)
    phone = db.Column(db.String(50), nullable=True)
    job_code = db.Column(db.String(50), nullable=True)
    job_title = db.Column(db.String(150), nullable=True)
    department = db.Column(db.String(120), nullable=True)
    duration = db.Column(db.String(50), nullable=True)
    applied_at = db.Column(db.DateTime(timezone=True), nullable=True)
    ack_sent_at = db.Column(db.DateTime(timezone=True), nullable=True)
    payment_status = db.Column(db.String(30), default='Pending', nullable=False)
    recruitment_stage = db.Column(db.String(30), default='Applied', nullable=False)
    sync_status = db.Column(db.String(30), default='Synced', nullable=False) # 'Pending', 'Synced', 'Failed'
    synced_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    sync_error = db.Column(db.Text, nullable=True)

    # Link to assessment User account once credentials are created
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    user = db.relationship('User', foreign_keys=[user_id], backref=db.backref('candidate_profile', uselist=False))

    @property
    def has_credential(self):
        return bool(self.user and self.user.credential)

    @property
    def credential(self):
        return self.user.credential if self.user else None

    @property
    def assessment_status(self):
        if not self.user or not self.user.credential:
            return 'Not Issued'
        cred = self.user.credential
        if cred.attempt:
            if cred.attempt.status == 'COMPLETED':
                return 'Completed'
            return 'In Progress'
        if cred.is_expired:
            return 'Expired'
        if cred.status == 'ACTIVE':
            return 'Credentials Issued'
        return cred.status

    @property
    def applied_at_ist(self):
        if not self.applied_at:
            return "—"
        try:
            # Display UTC in IST (+5:30)
            from datetime import timedelta
            ist_time = self.applied_at + timedelta(hours=5, minutes=30)
            return ist_time.strftime('%b %d, %Y %I:%M %p IST')
        except Exception:
            return str(self.applied_at)

    @property
    def synced_at_ist(self):
        if not self.synced_at:
            return "—"
        try:
            from datetime import timedelta
            ist_time = self.synced_at + timedelta(hours=5, minutes=30)
            return ist_time.strftime('%b %d, %Y %I:%M %p IST')
        except Exception:
            return str(self.synced_at)

    def to_dict(self):
        return {
            "id": self.id,
            "application_id": self.application_id,
            "full_name": self.full_name,
            "email": self.email,
            "phone": self.phone,
            "job_code": self.job_code,
            "job_title": self.job_title,
            "department": self.department,
            "duration": self.duration,
            "applied_at": self.applied_at.isoformat() if self.applied_at else None,
            "ack_sent_at": self.ack_sent_at.isoformat() if self.ack_sent_at else None,
            "payment_status": self.payment_status,
            "recruitment_stage": self.recruitment_stage,
            "sync_status": self.sync_status,
            "synced_at": self.synced_at.isoformat() if self.synced_at else None,
            "assessment_status": self.assessment_status,
            "has_credential": self.has_credential
        }

    def __repr__(self):
        return f"<Candidate {self.application_id}: {self.full_name} ({self.email})>"
