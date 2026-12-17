from datetime import datetime, timezone
from .database import db

class OfferLetterTemplate(db.Model):
    __tablename__ = 'offer_letter_templates'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False, index=True)
    filename = db.Column(db.String(255), nullable=False)
    file_path = db.Column(db.String(500), nullable=False)
    file_size = db.Column(db.Integer, nullable=True) # in bytes
    version = db.Column(db.Integer, default=1, nullable=False)
    template_type = db.Column(db.String(20), default='DOCX', nullable=False)
    page_count = db.Column(db.Integer, nullable=True)
    field_mappings = db.Column(db.JSON, nullable=True)
    preview_pdf_path = db.Column(db.String(500), nullable=True)
    is_default = db.Column(db.Boolean, default=False, nullable=False, index=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False, index=True)
    description = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False)

    # Relationships
    offer_letters = db.relationship('OfferLetter', back_populates='template')

    @property
    def usage_count(self):
        return len(self.offer_letters)

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'filename': self.filename,
            'file_size': self.file_size,
            'version': self.version,
            'template_type': self.template_type,
            'page_count': self.page_count,
            'field_mappings': self.field_mappings or [],
            'preview_pdf_path': self.preview_pdf_path,
            'is_default': self.is_default,
            'is_active': self.is_active,
            'description': self.description,
            'usage_count': self.usage_count,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None
        }

    def __repr__(self):
        return f"<OfferLetterTemplate {self.id}: {self.name} v{self.version} (default={self.is_default})>"


class OfferLetter(db.Model):
    __tablename__ = 'offer_letters'

    id = db.Column(db.Integer, primary_key=True)
    offer_letter_number = db.Column(db.String(60), unique=True, nullable=False, index=True)
    candidate_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    application_id = db.Column(db.String(60), nullable=True, index=True)
    candidate_email = db.Column(db.String(120), nullable=False)
    candidate_name = db.Column(db.String(160), nullable=False)
    candidate_phone = db.Column(db.String(50), nullable=True)

    # Employment / internship details
    job_role = db.Column(db.String(150), nullable=False)
    department = db.Column(db.String(100), nullable=True)
    internship_duration = db.Column(db.String(50), nullable=True)
    joining_date = db.Column(db.String(50), nullable=True)
    end_date = db.Column(db.String(50), nullable=True)
    work_location = db.Column(db.String(100), nullable=True)
    stipend = db.Column(db.String(50), nullable=True)
    reporting_manager = db.Column(db.String(100), nullable=True)

    # Company details
    company_name = db.Column(db.String(150), default='Anti-Matrix', nullable=False)
    company_address = db.Column(db.String(255), default='Tech Hub, Bengaluru, Karnataka, India', nullable=False)
    company_email = db.Column(db.String(120), default='info@antimatrix.co.in', nullable=False)
    company_website = db.Column(db.String(150), default='https://antimatrix.co.in', nullable=False)

    # Template reference
    template_id = db.Column(db.Integer, db.ForeignKey('offer_letter_templates.id', ondelete='SET NULL'), nullable=True, index=True)
    template_version = db.Column(db.Integer, default=1, nullable=False)

    # Document paths (preserving separate edited vs approved final PDF)
    docx_path = db.Column(db.String(500), nullable=True)
    edited_pdf_path = db.Column(db.String(500), nullable=True)
    approved_pdf_path = db.Column(db.String(500), nullable=True)
    pdf_path = db.Column(db.String(500), nullable=True)

    # Timestamps & Tracking
    issue_date = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    approved_by_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    approved_at = db.Column(db.DateTime(timezone=True), nullable=True)
    rejection_reason = db.Column(db.Text, nullable=True)

    # Status: DRAFT, GENERATED, PENDING_APPROVAL, ISSUED, EMAIL_SENT, EMAIL_FAILED, REISSUED
    status = db.Column(db.String(30), default='GENERATED', nullable=False, index=True)

    # Email delivery status: PENDING, ACCEPTED, SENT, FAILED
    email_status = db.Column(db.String(30), default='PENDING', nullable=False, index=True)
    brevo_message_id = db.Column(db.String(255), nullable=True)
    sent_at = db.Column(db.DateTime(timezone=True), nullable=True)
    failure_reason = db.Column(db.Text, nullable=True)

    # Versioning & Reissue chain
    reissued_from_id = db.Column(db.Integer, db.ForeignKey('offer_letters.id', ondelete='SET NULL'), nullable=True)

    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False)

    # Relationships
    template = db.relationship('OfferLetterTemplate', back_populates='offer_letters')
    candidate = db.relationship('User', foreign_keys=[candidate_id], backref=db.backref('offer_letters', cascade='all, delete-orphan'))
    created_by = db.relationship('User', foreign_keys=[created_by_id])
    approved_by = db.relationship('User', foreign_keys=[approved_by_id])
    reissued_from = db.relationship('OfferLetter', remote_side=[id])

    @property
    def formatted_issue_date(self):
        if not self.issue_date:
            return ""
        return self.issue_date.strftime('%B %d, %Y')

    def to_dict(self):
        return {
            'id': self.id,
            'offer_letter_number': self.offer_letter_number,
            'candidate_id': self.candidate_id,
            'candidate_name': self.candidate_name,
            'candidate_email': self.candidate_email,
            'application_id': self.application_id,
            'job_role': self.job_role,
            'department': self.department,
            'internship_duration': self.internship_duration,
            'joining_date': self.joining_date,
            'end_date': self.end_date,
            'work_location': self.work_location,
            'stipend': self.stipend,
            'reporting_manager': self.reporting_manager,
            'template_id': self.template_id,
            'template_name': self.template.name if self.template else None,
            'status': self.status,
            'approved_at': self.approved_at.isoformat() if self.approved_at else None,
            'rejection_reason': self.rejection_reason,
            'email_status': self.email_status,
            'brevo_message_id': self.brevo_message_id,
            'sent_at': self.sent_at.isoformat() if self.sent_at else None,
            'failure_reason': self.failure_reason,
            'issue_date': self.issue_date.isoformat() if self.issue_date else None,
            'created_at': self.created_at.isoformat() if self.created_at else None
        }

    def __repr__(self):
        return f"<OfferLetter {self.offer_letter_number}: {self.candidate_name} ({self.status})>"
