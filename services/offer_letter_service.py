"""
Offer Letter Generation, Template Management, and PDF Conversion Service
for Anti-Matrix Assessment Platform.
"""
import os
import re
import shutil
import logging
import subprocess
from datetime import datetime, timezone
import docx
from docx.shared import Inches, Mm, Pt, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT
from flask import current_app
from models import db, User, Candidate, Result, Assessment, OfferLetterTemplate, OfferLetter
from .brevo_service import send_offer_letter_brevo_email
from .pdf_offer_engine import (
    DYNAMIC_FIELD_DEFINITIONS,
    FONT_OPTIONS,
    inspect_pdf_template,
    populate_pdf_template,
    sanitize_field_mappings,
    render_pdf_page_png,
    build_sample_values,
)

logger = logging.getLogger(__name__)

# Allowed active template extensions (PDF-native workflow) and maximum size (10 MB)
ALLOWED_EXTENSIONS = {'.pdf'}
MAX_TEMPLATE_SIZE = 10 * 1024 * 1024

# The exact six required placeholders in the Anti-Matrix offer letter template
REQUIRED_PLACEHOLDERS = [
    '{{issue_date}}',
    '{{candidate_name}}',
    '{{application_id}}',
    '{{job_role}}',
    '{{internship_duration}}',
    '{{joining_date}}'
]

# Supported optional placeholders
KNOWN_OPTIONAL_PLACEHOLDERS = [
    '{{candidate_id}}',
    '{{candidate_email}}',
    '{{candidate_phone}}',
    '{{department}}',
    '{{end_date}}',
    '{{work_location}}',
    '{{stipend}}',
    '{{reporting_manager}}',
    '{{offer_letter_number}}',
    '{{company_name}}',
    '{{company_address}}',
    '{{company_email}}',
    '{{company_website}}'
]


def scan_docx_placeholders(docx_path):
    """
    Scans all paragraphs, tables, headers, and footers of a DOCX template
    and returns a comprehensive placeholder analysis dictionary.
    """
    if not docx_path or not os.path.exists(docx_path):
        return {
            'found': [],
            'missing': REQUIRED_PLACEHOLDERS.copy(),
            'unsupported': [],
            'is_valid': False,
            'total_found': 0,
            'error': 'Template file does not exist on disk.'
        }

    try:
        doc = docx.Document(docx_path)
    except Exception as e:
        return {
            'found': [],
            'missing': REQUIRED_PLACEHOLDERS.copy(),
            'unsupported': [],
            'is_valid': False,
            'total_found': 0,
            'error': f'Failed to parse DOCX file: {str(e)}'
        }

    all_text_chunks = []

    # 1. Main body paragraphs
    for p in doc.paragraphs:
        all_text_chunks.append(p.text)

    # 2. Tables
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                for p in cell.paragraphs:
                    all_text_chunks.append(p.text)

    # 3. Headers and footers
    for section in doc.sections:
        if section.header:
            for p in section.header.paragraphs:
                all_text_chunks.append(p.text)
        if section.footer:
            for p in section.footer.paragraphs:
                all_text_chunks.append(p.text)

    full_content = "\n".join(all_text_chunks)
    found_raw = set(re.findall(r'\{\{\s*[a-zA-Z0-9_]+\s*\}\}', full_content))
    found_normalized = {re.sub(r'\{\{\s*([a-zA-Z0-9_]+)\s*\}\}', r'{{\1}}', f) for f in found_raw}

    missing = [req for req in REQUIRED_PLACEHOLDERS if req not in found_normalized]
    all_known = set(REQUIRED_PLACEHOLDERS).union(set(KNOWN_OPTIONAL_PLACEHOLDERS))
    unsupported = [p for p in found_normalized if p not in all_known]
    is_valid = len(missing) == 0

    return {
        'found': sorted(list(found_normalized)),
        'missing': missing,
        'unsupported': sorted(unsupported),
        'is_valid': is_valid,
        'total_found': len(found_normalized)
    }


def validate_template_file(docx_path):
    """
    Validates that a DOCX template file exists, can be opened, and contains all 6 required placeholders.
    Returns: (is_valid: bool, error_message: str or None, scan_info: dict)
    """
    scan_info = scan_docx_placeholders(docx_path)
    if not scan_info['is_valid']:
        missing_str = ", ".join(scan_info['missing'])
        req_str = ", ".join(REQUIRED_PLACEHOLDERS)
        err = (
            f"Template validation failed. Missing required placeholder(s): {missing_str}. "
            f"All {len(REQUIRED_PLACEHOLDERS)} required placeholders must be present in the DOCX: {req_str}."
        )
        return False, err, scan_info

    return True, None, scan_info

def get_storage_dirs():
    """Returns absolute paths to all offer letter storage directories, creating them if needed."""
    if current_app:
        base_dir = os.path.join(current_app.root_path, 'storage')
    else:
        base_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'storage')

    template_dir = os.path.join(base_dir, 'offer_templates')
    preview_dir = os.path.join(template_dir, 'previews')
    docx_dir = os.path.join(base_dir, 'offer_letters', 'docx')
    pdf_dir = os.path.join(base_dir, 'offer_letters', 'pdf')
    approved_dir = os.path.join(base_dir, 'offer_letters', 'approved')

    for d in [template_dir, preview_dir, docx_dir, pdf_dir, approved_dir]:
        os.makedirs(d, exist_ok=True)

    return {
        'template_dir': template_dir,
        'preview_dir': preview_dir,
        'docx_dir': docx_dir,
        'pdf_dir': pdf_dir,
        'approved_dir': approved_dir,
    }


def ensure_offer_letter_schema_columns():
    """
    Safely ensures new PDF template and offer approval columns exist in both
    PostgreSQL and SQLite without dropping tables or modifying existing rows.
    """
    is_pg = 'postgres' in str(db.engine.url).lower()
    alters = [
        ("offer_letter_templates", "template_type", "VARCHAR(20) NOT NULL DEFAULT 'DOCX'"),
        ("offer_letter_templates", "page_count", "INTEGER"),
        ("offer_letter_templates", "field_mappings", "JSON"),
        ("offer_letter_templates", "preview_pdf_path", "VARCHAR(500)"),
        ("offer_letters", "edited_pdf_path", "VARCHAR(500)"),
        ("offer_letters", "approved_pdf_path", "VARCHAR(500)"),
        ("offer_letters", "approved_by_id", "INTEGER"),
        ("offer_letters", "approved_at", "TIMESTAMP WITH TIME ZONE" if is_pg else "DATETIME"),
        ("offer_letters", "rejection_reason", "TEXT"),
    ]
    with db.engine.connect() as conn:
        if is_pg:
            for tbl, col, col_def in alters:
                conn.execute(db.text(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS {col} {col_def};"))
        else:
            existing_cache = {}
            for tbl, col, col_def in alters:
                if tbl not in existing_cache:
                    rows = conn.execute(db.text(f"PRAGMA table_info({tbl});")).fetchall()
                    existing_cache[tbl] = {r[1] for r in rows}
                if col not in existing_cache[tbl]:
                    conn.execute(db.text(f"ALTER TABLE {tbl} ADD COLUMN {col} {col_def};"))
                    existing_cache[tbl].add(col)
        conn.commit()


# ============================================================================
# 1. TEMPLATE MANAGEMENT
# ============================================================================

def create_default_offer_template_docx(target_path):
    """
    Initializes the official Anti-Matrix Offer Letter DOCX template.
    Prioritizes copying the authentic 'offer letter(1).docx' master document
    to preserve logos, letterhead, green page borders, horizontal lines,
    11 Terms & Conditions, and candidate signature section.
    Falls back to generating a compliant document if the file is unavailable.
    """
    dirs = get_storage_dirs()
    candidates = [
        os.path.join(dirs['template_dir'], 'offer letter(1).docx'),
        os.path.join(dirs['template_dir'], 'offer_letter(1).docx'),
        os.path.join(dirs['template_dir'], 'default_anti_matrix_offer_template.docx'),
        r'C:\Users\Prave\Downloads\offer letter.docx',
        r'C:\Users\Prave\Downloads\offer letter(1).docx',
        '/var/www/anti-matrix-assessment/storage/offer_templates/offer letter(1).docx',
        '/var/www/anti-matrix-assessment/storage/offer_templates/default_anti_matrix_offer_template.docx',
        '/var/www/anti-matrix/static/default_templates/offer letter (Anti-matrix) with pages removed (1).docx'
    ]

    for cand_path in candidates:
        if os.path.exists(cand_path) and os.path.abspath(cand_path) != os.path.abspath(target_path):
            try:
                # Confirm it is valid before copying
                val_ok, _, _ = validate_template_file(cand_path)
                if val_ok:
                    shutil.copy2(cand_path, target_path)
                    logger.info(f"Initialized default offer template from official master {cand_path}")
                    return target_path
            except Exception as e:
                logger.warning(f"Could not copy template from {cand_path}: {e}")

    # Fallback: Programmatic generation containing all 6 required placeholders
    doc = docx.Document()

    # Set genuine A4 Portrait dimensions (210mm x 297mm) with 19mm margins
    sections = doc.sections
    for section in sections:
        section.page_width = Mm(210)
        section.page_height = Mm(297)
        section.top_margin = Mm(19)
        section.bottom_margin = Mm(19)
        section.left_margin = Mm(19)
        section.right_margin = Mm(19)

    # Header / Branding
    p_header = doc.add_paragraph()
    p_header.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run_company = p_header.add_run("ANTI-MATRIX TECHNOLOGIES\n")
    run_company.font.name = "Arial"
    run_company.font.size = Pt(20)
    run_company.font.bold = True
    run_company.font.color.rgb = RGBColor(15, 23, 42) # Slate 900

    run_sub = p_header.add_run("OFFICIAL LETTER OF APPOINTMENT / INTERNSHIP OFFER")
    run_sub.font.name = "Arial"
    run_sub.font.size = Pt(11)
    run_sub.font.bold = True
    run_sub.font.color.rgb = RGBColor(249, 115, 22) # Brand Orange

    doc.add_paragraph().paragraph_format.space_after = Pt(4)

    # Reference Details Box (Table)
    table_meta = doc.add_table(rows=2, cols=2)
    table_meta.alignment = WD_TABLE_ALIGNMENT.CENTER
    table_meta.autofit = False

    table_meta.cell(0, 0).text = "Offer Reference: {{offer_letter_number}}"
    table_meta.cell(0, 1).text = "Date of Issue: {{issue_date}}"
    table_meta.cell(1, 0).text = "Application ID: {{application_id}}"
    table_meta.cell(1, 1).text = "Candidate ID: {{candidate_id}}"

    for row in table_meta.rows:
        for cell in row.cells:
            for p in cell.paragraphs:
                p.paragraph_format.space_after = Pt(2)
                for run in p.runs:
                    run.font.name = "Arial"
                    run.font.size = Pt(9.5)
                    run.font.color.rgb = RGBColor(71, 85, 105)

    doc.add_paragraph().paragraph_format.space_after = Pt(8)

    # Salutation
    p_to = doc.add_paragraph()
    run_to = p_to.add_run("Dear {{candidate_name}},")
    run_to.font.name = "Arial"
    run_to.font.size = Pt(11)
    run_to.font.bold = True

    # Congratulatory intro
    p_intro = doc.add_paragraph()
    p_intro.paragraph_format.space_after = Pt(6)
    r1 = p_intro.add_run(
        "On behalf of {{company_name}}, we are delighted to offer you the position of "
        "{{job_role}} in the {{department}} department. We were thoroughly impressed by your performance "
        "in our technical evaluation and assessment process, and we are confident that your skills, creativity, "
        "and analytical abilities will contribute significantly to our organizational objectives."
    )
    r1.font.name = "Arial"
    r1.font.size = Pt(10.5)

    # Terms Table
    doc.add_paragraph()
    p_terms_head = doc.add_paragraph()
    r_terms_head = p_terms_head.add_run("TERMS & CONDITIONS OF EMPLOYMENT / INTERNSHIP")
    r_terms_head.font.name = "Arial"
    r_terms_head.font.size = Pt(11)
    r_terms_head.font.bold = True
    r_terms_head.font.color.rgb = RGBColor(15, 23, 42)

    terms_table = doc.add_table(rows=7, cols=2)
    terms_table.alignment = WD_TABLE_ALIGNMENT.CENTER
    terms_table.autofit = False

    terms_data = [
        ("Designation / Role", "{{job_role}}"),
        ("Department", "{{department}}"),
        ("Internship Duration", "{{internship_duration}}"),
        ("Reporting Manager", "{{reporting_manager}}"),
        ("Work Location", "{{work_location}}"),
        ("Stipend / Remuneration", "{{stipend}}"),
        ("Joining Date", "{{joining_date}}")
    ]

    for idx, (label, val) in enumerate(terms_data):
        row = terms_table.rows[idx]
        cell_lbl, cell_val = row.cells[0], row.cells[1]
        
        p_l = cell_lbl.paragraphs[0]
        r_l = p_l.add_run(label)
        r_l.font.name = "Arial"
        r_l.font.size = Pt(10)
        r_l.font.bold = True
        r_l.font.color.rgb = RGBColor(51, 65, 85)

        p_v = cell_val.paragraphs[0]
        r_v = p_v.add_run(val)
        r_v.font.name = "Arial"
        r_v.font.size = Pt(10)
        r_v.font.color.rgb = RGBColor(15, 23, 42)

    doc.add_paragraph().paragraph_format.space_after = Pt(6)

    # General policies
    p_pol = doc.add_paragraph()
    p_pol.paragraph_format.space_after = Pt(4)
    r_pol = p_pol.add_run(
        "1. Code of Conduct & Confidentiality: During your tenure, you will have access to confidential intellectual property and proprietary systems of {{company_name}}. You agree to maintain strict confidentiality and abide by all information security and workplace conduct guidelines.\n"
        "2. Working Hours & Modality: You are required to observe standard office hours as prescribed by your department. Any remote work or flexible schedule must be authorized in writing by your reporting manager.\n"
        "3. Verification: This offer is contingent upon successful verification of the credentials, academic records, and personal identification provided during your application."
    )
    r_pol.font.name = "Arial"
    r_pol.font.size = Pt(9.5)
    r_pol.font.color.rgb = RGBColor(71, 85, 105)

    # Closing
    p_close = doc.add_paragraph()
    p_close.paragraph_format.space_after = Pt(12)
    r_close = p_close.add_run(
        "Please sign and return the duplicate copy of this letter within five (5) business days to confirm your acceptance. "
        "We look forward to welcoming you to the Anti-Matrix team."
    )
    r_close.font.name = "Arial"
    r_close.font.size = Pt(10)

    # Signatures
    p_sig = doc.add_paragraph()
    p_sig.paragraph_format.space_after = Pt(20)
    r_sig = p_sig.add_run(
        "Sincerely,\n"
        "For {{company_name}}\n\n\n"
        "_____________________________\n"
        "Authorized Signatory\n"
        "Anti-Matrix Recruitment & People Operations"
    )
    r_sig.font.name = "Arial"
    r_sig.font.size = Pt(10)
    r_sig.font.bold = True

    # Footer note
    p_foot = doc.add_paragraph()
    p_foot.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r_foot = p_foot.add_run(
        "{{company_name}} | {{company_address}} | {{company_email}} | {{company_website}}"
    )
    r_foot.font.name = "Arial"
    r_foot.font.size = Pt(8.5)
    r_foot.font.color.rgb = RGBColor(148, 163, 184)

    doc.save(target_path)
    return target_path


def ensure_default_offer_template():
    """
    Checks if a default offer letter template exists in the DB without ever
    overwriting custom uploaded templates or historical files.
    """
    template = OfferLetterTemplate.query.filter_by(is_default=True).first()
    if template and os.path.exists(template.file_path):
        return template

    # If an active template exists (preferring PDF templates), make it default
    any_pdf = OfferLetterTemplate.query.filter_by(is_active=True, template_type='PDF').first()
    if any_pdf and os.path.exists(any_pdf.file_path):
        any_pdf.is_default = True
        db.session.commit()
        return any_pdf

    any_tmpl = OfferLetterTemplate.query.filter_by(is_active=True).first()
    if any_tmpl and os.path.exists(any_tmpl.file_path):
        any_tmpl.is_default = True
        db.session.commit()
        return any_tmpl

    dirs = get_storage_dirs()
    file_name = "default_anti_matrix_offer_template.docx"
    file_path = os.path.join(dirs['template_dir'], file_name)
    if not os.path.exists(file_path):
        create_default_offer_template_docx(file_path)

    tmpl = OfferLetterTemplate.query.filter_by(name="Default Anti-Matrix Offer Template").first()
    if not tmpl:
        tmpl = OfferLetterTemplate(
            name="Default Anti-Matrix Offer Template",
            filename=file_name,
            file_path=file_path,
            file_size=os.path.getsize(file_path) if os.path.exists(file_path) else 0,
            version=1,
            template_type='DOCX',
            is_default=True,
            is_active=True,
            description="Historical default Anti-Matrix offer letter template."
        )
        db.session.add(tmpl)
    else:
        tmpl.file_path = file_path
        tmpl.file_size = os.path.getsize(file_path) if os.path.exists(file_path) else 0
        tmpl.is_default = True
        tmpl.is_active = True

    db.session.commit()
    return tmpl


def upload_offer_template(file_storage, name, description=None, is_default=False):
    """
    Validates, saves, and registers a new PDF offer letter template while keeping
    the original uploaded PDF immutable on disk.
    Returns: (template, error)
    """
    if not file_storage or not file_storage.filename:
        return None, "No file provided for upload."

    orig_name = file_storage.filename.strip()
    ext = os.path.splitext(orig_name)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        return None, f"Invalid file format '{ext}'. Only PDF (.pdf) templates are supported."

    clean_name = name.strip() if name else os.path.splitext(orig_name)[0]
    existing = OfferLetterTemplate.query.filter_by(name=clean_name).first()
    if existing:
        return None, f"An offer letter template with the name '{clean_name}' already exists."

    dirs = get_storage_dirs()
    timestamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
    safe_base = re.sub(r'[^a-zA-Z0-9_\-]', '_', os.path.splitext(orig_name)[0])
    target_filename = f"{safe_base}_{timestamp}.pdf"
    target_path = os.path.join(dirs['template_dir'], target_filename)

    try:
        file_storage.save(target_path)
        file_size = os.path.getsize(target_path)

        if file_size == 0:
            os.remove(target_path)
            return None, "Uploaded PDF file is empty."

        if file_size > MAX_TEMPLATE_SIZE:
            os.remove(target_path)
            return None, "File size exceeds the 10 MB maximum limit."

        # Inspect PDF integrity, page count, dimensions, and any embedded {{placeholder}} spans
        inspect_info = inspect_pdf_template(target_path)
        if not inspect_info.get('is_valid'):
            if os.path.exists(target_path):
                os.remove(target_path)
            return None, inspect_info.get('error', 'Corrupted or invalid PDF file.')

        initial_mappings = inspect_info.get('detected_placeholders', [])

        if is_default:
            OfferLetterTemplate.query.update({OfferLetterTemplate.is_default: False})

        new_tmpl = OfferLetterTemplate(
            name=clean_name,
            filename=target_filename,
            file_path=target_path,
            file_size=file_size,
            version=1,
            template_type='PDF',
            page_count=inspect_info.get('page_count', 1),
            field_mappings=initial_mappings,
            is_default=bool(is_default),
            is_active=True,
            description=description.strip() if description else None
        )
        db.session.add(new_tmpl)
        db.session.commit()
        logger.info(f"PDF offer letter template '{clean_name}' uploaded successfully (id={new_tmpl.id}, pages={new_tmpl.page_count}).")
        return new_tmpl, None
    except Exception as e:
        db.session.rollback()
        if os.path.exists(target_path):
            try:
                os.remove(target_path)
            except Exception:
                pass
        logger.error(f"Error uploading PDF offer template: {str(e)}")
        return None, f"Failed to save offer letter template: {str(e)}"


def get_all_offer_templates():
    """Returns all offer letter templates ordered by default desc, created desc."""
    ensure_default_offer_template()
    return OfferLetterTemplate.query.order_by(
        OfferLetterTemplate.is_default.desc(),
        OfferLetterTemplate.created_at.desc()
    ).all()


def set_default_offer_template(template_id):
    """Sets the designated template as default and clears others."""
    tmpl = db.session.get(OfferLetterTemplate, template_id)
    if not tmpl:
        return False, "Template not found."

    OfferLetterTemplate.query.update({OfferLetterTemplate.is_default: False})
    tmpl.is_default = True
    tmpl.is_active = True
    db.session.commit()
    return True, None


def toggle_offer_template_status(template_id):
    """Toggles active/inactive status."""
    tmpl = db.session.get(OfferLetterTemplate, template_id)
    if not tmpl:
        return False, "Template not found."

    if tmpl.is_default and tmpl.is_active:
        return False, "The default template cannot be deactivated. Set another template as default first."

    tmpl.is_active = not tmpl.is_active
    db.session.commit()
    return True, None


def delete_offer_template(template_id):
    """Deletes only unused templates with confirmation."""
    tmpl = db.session.get(OfferLetterTemplate, template_id)
    if not tmpl:
        return False, "Template not found."

    if tmpl.usage_count > 0:
        return False, f"Cannot delete template '{tmpl.name}' because it has been used in {tmpl.usage_count} issued offer letter(s). You can deactivate it instead."

    if tmpl.is_default:
        return False, "Cannot delete the default template. Please designate another default template first."

    file_path = tmpl.file_path
    db.session.delete(tmpl)
    db.session.commit()

    if os.path.exists(file_path):
        try:
            os.remove(file_path)
        except Exception as e:
            logger.warning(f"Could not remove template file {file_path}: {e}")

    return True, None


def replace_offer_template_file(template_id, new_file):
    """
    Uploads a replacement PDF template file under a new versioned filename,
    preserving the previous template file and historical offer letters intact.
    """
    tmpl = db.session.get(OfferLetterTemplate, template_id)
    if not tmpl:
        return False, "Template not found."

    if not new_file or not new_file.filename:
        return False, "No file provided for replacement."

    ext = os.path.splitext(new_file.filename)[1].lower()
    if ext != '.pdf':
        return False, "Replacement file must be a .pdf document."

    dirs = get_storage_dirs()
    timestamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
    target_filename = f"template_{tmpl.id}_v{tmpl.version + 1}_{timestamp}.pdf"
    target_path = os.path.join(dirs['template_dir'], target_filename)

    try:
        new_file.save(target_path)
        file_size = os.path.getsize(target_path)
        if file_size == 0:
            os.remove(target_path)
            return False, "Uploaded PDF file is empty."
        if file_size > MAX_TEMPLATE_SIZE:
            os.remove(target_path)
            return False, "File size exceeds the 10 MB maximum limit."

        inspect_info = inspect_pdf_template(target_path)
        if not inspect_info.get('is_valid'):
            if os.path.exists(target_path):
                os.remove(target_path)
            return False, inspect_info.get('error', 'Invalid PDF file.')

        if not tmpl.field_mappings and inspect_info.get('detected_placeholders'):
            tmpl.field_mappings = inspect_info.get('detected_placeholders')

        tmpl.filename = target_filename
        tmpl.file_path = target_path
        tmpl.file_size = file_size
        tmpl.template_type = 'PDF'
        tmpl.page_count = inspect_info.get('page_count', 1)
        tmpl.preview_pdf_path = None
        tmpl.version += 1
        tmpl.updated_at = datetime.now(timezone.utc)
        db.session.commit()
        return True, None
    except Exception as e:
        if os.path.exists(target_path):
            os.remove(target_path)
        return False, f"Failed to replace template: {str(e)}"


def save_pdf_template_fields(template_id, raw_mappings):
    """Validates and persists coordinate field mappings for a PDF template."""
    tmpl = db.session.get(OfferLetterTemplate, template_id)
    if not tmpl:
        return False, "Template not found.", []

    if (tmpl.template_type or '').upper() != 'PDF' and not str(tmpl.file_path).lower().endswith('.pdf'):
        return False, "Field coordinate configuration is only supported for PDF templates.", []

    info = inspect_pdf_template(tmpl.file_path)
    if not info.get('is_valid'):
        return False, info.get('error', 'Invalid PDF template.'), []

    cleaned = sanitize_field_mappings(raw_mappings, page_count=info['page_count'])
    tmpl.field_mappings = cleaned
    tmpl.page_count = info['page_count']
    tmpl.preview_pdf_path = None
    tmpl.updated_at = datetime.now(timezone.utc)
    db.session.commit()
    return True, None, cleaned


def generate_template_sample_preview(template_id, sample_override=None):
    """
    Populates a separate preview copy of a PDF template with sample candidate data
    so administrators can inspect exact layout fidelity before issuing offer letters.
    The original uploaded PDF (`tmpl.file_path`) is never modified.
    """
    tmpl = db.session.get(OfferLetterTemplate, template_id)
    if not tmpl or not os.path.exists(tmpl.file_path):
        return None, "Template file not found."

    if (tmpl.template_type or '').upper() != 'PDF' and not str(tmpl.file_path).lower().endswith('.pdf'):
        return None, "Sample PDF overlay preview is only available for PDF templates."

    dirs = get_storage_dirs()
    out_path = os.path.join(dirs['preview_dir'], f"template_{tmpl.id}_v{tmpl.version}_sample.pdf")
    values = build_sample_values(sample_override)
    ok, err = populate_pdf_template(tmpl.file_path, out_path, tmpl.field_mappings or [], values)
    if not ok:
        return None, err

    tmpl.preview_pdf_path = out_path
    db.session.commit()
    return out_path, None


# ============================================================================
# 2. PLACEHOLDER REPLACEMENT & DOCUMENT ENGINE
# ============================================================================

def replace_in_runs(runs, placeholder, replacement):
    """
    Substitutes a placeholder within a list of Word XML runs while strictly preserving
    character formatting (bold, italic, font family, size, color) across each run.
    Handles placeholders that span across two or more consecutive Word XML runs.
    """
    if not runs:
        return

    while True:
        full_text = ''.join(r.text for r in runs)
        pos = full_text.find(placeholder)
        if pos == -1:
            break
        end_pos = pos + len(placeholder)

        curr = 0
        start_run = -1
        start_offset = -1
        end_run = -1
        end_offset = -1

        for idx, r in enumerate(runs):
            run_len = len(r.text)
            run_end = curr + run_len
            if start_run == -1 and curr <= pos < run_end:
                start_run = idx
                start_offset = pos - curr
            if curr < end_pos <= run_end:
                end_run = idx
                end_offset = end_pos - curr
                break
            curr = run_end

        if start_run != -1 and end_run != -1:
            if start_run == end_run:
                # Contained completely inside a single run -> preserve all run styles
                r = runs[start_run]
                r.text = r.text[:start_offset] + replacement + r.text[end_offset:]
            else:
                # Spans across multiple consecutive runs -> replace in first run, clear intermediate/head
                runs[start_run].text = runs[start_run].text[:start_offset] + replacement
                for mid in range(start_run + 1, end_run):
                    runs[mid].text = ''
                runs[end_run].text = runs[end_run].text[end_offset:]
        else:
            # Fallback boundary replacement if edge offset anomaly occurs
            runs[0].text = full_text.replace(placeholder, replacement)
            for r in runs[1:]:
                r.text = ''
            break


def replace_placeholders_in_paragraph(paragraph, replacements):
    """
    Replaces all placeholders in a paragraph while strictly preserving
    surrounding typography, bold styling, font family, and run properties.
    """
    if not paragraph.runs:
        for placeholder, val in replacements.items():
            if placeholder in paragraph.text:
                paragraph.text = paragraph.text.replace(placeholder, str(val) if val is not None else "")
        return

    for placeholder, val in replacements.items():
        sub_val = str(val) if val is not None else ""
        if placeholder in paragraph.text:
            replace_in_runs(paragraph.runs, placeholder, sub_val)


def _enforce_pagination_guards(doc):
    """
    Ensures A4 portrait geometry and keeps closing/signature blocks attached so
    signatures are never orphaned onto an extra page.
    """
    for section in doc.sections:
        if not section.page_width or abs(section.page_width.mm - 210) > 2:
            section.page_width = Mm(210)
        if not section.page_height or abs(section.page_height.mm - 297) > 2:
            section.page_height = Mm(297)

    # Collapse consecutive empty non-drawing, non-page-break spacer paragraphs right before signature labels
    def _is_plain_empty(p):
        if p.text.strip():
            return False
        xml_str = p._p.xml
        if 'w:drawing' in xml_str or 'w:pict' in xml_str or 'w:br' in xml_str:
            return False
        return True

    paras = list(doc.paragraphs)
    for idx in range(len(paras) - 1, 0, -1):
        txt_lower = paras[idx].text.strip().lower()
        if any(k in txt_lower for k in ('candidate signature', 'best regards')):
            j = idx - 1
            empty_run = []
            while j >= 0 and _is_plain_empty(paras[j]):
                empty_run.append(paras[j])
                j -= 1
            for extra_p in empty_run[:-1] if len(empty_run) > 1 else empty_run:
                if 'candidate signature' in txt_lower or len(empty_run) > 1:
                    parent = extra_p._element.getparent()
                    if parent is not None:
                        parent.remove(extra_p._element)

    all_paras = list(doc.paragraphs) + list(_iter_table_paragraphs(doc.tables))
    for i, p in enumerate(all_paras):
        txt = p.text.strip().lower()
        if not txt:
            continue
        if any(k in txt for k in ('best regards', 'sincerely', 'yours truly')):
            p.paragraph_format.keep_together = True
            p.paragraph_format.keep_with_next = True
        elif 'acknowledgement' in txt:
            p.paragraph_format.keep_together = True
            for k in range(i + 1, min(i + 4, len(all_paras))):
                if 'candidate signature' in all_paras[k].text.lower():
                    p.paragraph_format.keep_with_next = True
                    break
        elif 'candidate signature' in txt or 'terms & conditions' in txt:
            p.paragraph_format.keep_together = True
            if 'terms & conditions' in txt:
                p.paragraph_format.keep_with_next = True


def _iter_table_paragraphs(tables):
    """Yields all paragraphs inside tables, including nested tables."""
    for table in tables:
        for row in table.rows:
            for cell in row.cells:
                for p in cell.paragraphs:
                    yield p
                if cell.tables:
                    yield from _iter_table_paragraphs(cell.tables)


def replace_placeholders_in_doc(doc, replacements):
    """Replaces placeholders across paragraphs, tables, nested tables, headers, and footers."""
    # 1. Main body paragraphs
    for p in doc.paragraphs:
        replace_placeholders_in_paragraph(p, replacements)

    # 2. Tables (including nested tables)
    for p in _iter_table_paragraphs(doc.tables):
        replace_placeholders_in_paragraph(p, replacements)

    # 3. Headers and Footers (paragraphs and tables)
    for section in doc.sections:
        if section.header:
            for p in section.header.paragraphs:
                replace_placeholders_in_paragraph(p, replacements)
            for p in _iter_table_paragraphs(section.header.tables):
                replace_placeholders_in_paragraph(p, replacements)
        if section.footer:
            for p in section.footer.paragraphs:
                replace_placeholders_in_paragraph(p, replacements)
            for p in _iter_table_paragraphs(section.footer.tables):
                replace_placeholders_in_paragraph(p, replacements)


def check_unresolved_placeholders(doc):
    """
    Scans the document for any unresolved {{...}} placeholders.
    Returns a sorted list of unique unresolved placeholder strings.
    """
    unresolved = set()

    def scan_p(p):
        matches = re.findall(r'\{\{\s*[a-zA-Z0-9_]+\s*\}\}', p.text)
        if matches:
            unresolved.update(matches)

    for p in doc.paragraphs:
        scan_p(p)

    for p in _iter_table_paragraphs(doc.tables):
        scan_p(p)

    for section in doc.sections:
        if section.header:
            for p in section.header.paragraphs:
                scan_p(p)
            for p in _iter_table_paragraphs(section.header.tables):
                scan_p(p)
        if section.footer:
            for p in section.footer.paragraphs:
                scan_p(p)
            for p in _iter_table_paragraphs(section.footer.tables):
                scan_p(p)

    return sorted(list(unresolved))


def convert_docx_to_pdf(docx_path, output_pdf_path):
    """
    Converts DOCX to PDF using LibreOffice headless.
    Supports Linux VPS (/usr/bin/soffice) and Windows installation paths.
    Falls back to reportlab-based rendering on dev environments without LibreOffice.
    """
    out_dir = os.path.dirname(output_pdf_path)
    os.makedirs(out_dir, exist_ok=True)

    # 1. Attempt LibreOffice / soffice conversion (high fidelity)
    soffice_cmd = shutil.which('soffice') or shutil.which('libreoffice')
    if not soffice_cmd and os.name == 'nt':
        win_candidates = [
            r'C:\Program Files\LibreOffice\program\soffice.exe',
            r'C:\Program Files (x86)\LibreOffice\program\soffice.exe'
        ]
        for c in win_candidates:
            if os.path.exists(c):
                soffice_cmd = c
                break

    if soffice_cmd:
        try:
            cmd = [
                soffice_cmd,
                '--headless',
                '--convert-to', 'pdf',
                '--outdir', out_dir,
                docx_path
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
            base_pdf_name = os.path.splitext(os.path.basename(docx_path))[0] + '.pdf'
            generated_pdf = os.path.join(out_dir, base_pdf_name)

            if os.path.exists(generated_pdf) and os.path.getsize(generated_pdf) > 0:
                if os.path.abspath(generated_pdf) != os.path.abspath(output_pdf_path):
                    shutil.move(generated_pdf, output_pdf_path)
                return True, None
            else:
                logger.warning(f"soffice conversion did not produce output: {res.stderr}")
        except Exception as e:
            logger.warning(f"soffice execution failed: {e}. Falling back to reportlab.")

    # 2. Fallback: ReportLab PDF generator
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.units import inch, mm
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak
        from reportlab.lib import colors

        # Read paragraphs from the populated DOCX
        doc = docx.Document(docx_path)
        pdf = SimpleDocTemplate(
            output_pdf_path,
            pagesize=A4,
            leftMargin=19 * mm,
            rightMargin=19 * mm,
            topMargin=19 * mm,
            bottomMargin=19 * mm
        )

        styles = getSampleStyleSheet()
        normal = styles['Normal']
        normal.fontSize = 10
        normal.leading = 14
        normal.textColor = colors.HexColor('#1e293b')

        heading = ParagraphStyle(
            'OfferHeading',
            parent=styles['Heading1'],
            fontSize=18,
            leading=22,
            alignment=1, # Center
            textColor=colors.HexColor('#0f172a'),
            spaceAfter=4
        )

        subheading = ParagraphStyle(
            'OfferSubHeading',
            parent=normal,
            fontSize=11,
            leading=15,
            alignment=1, # Center
            textColor=colors.HexColor('#f97316'),
            spaceAfter=12
        )

        story = []
        is_first = True
        for p in doc.paragraphs:
            if p._p.findall('.//{http://schemas.openxmlformats.org/wordprocessingml/2006/main}br[@{http://schemas.openxmlformats.org/wordprocessingml/2006/main}type="page"]'):
                text = p.text.strip()
                if not text:
                    story.append(PageBreak())
                    continue
            text = p.text.strip()
            if not text:
                story.append(Spacer(1, 8))
                continue

            if is_first:
                story.append(Paragraph(text, heading))
                is_first = False
            elif "APPOINTMENT" in text.upper() or "OFFER" in text.upper() and len(story) < 3:
                story.append(Paragraph(text, subheading))
            elif "TERMS & CONDITIONS" in text.upper():
                h2 = ParagraphStyle('THead', parent=normal, fontSize=11, leading=15, fontName='Helvetica-Bold', textColor=colors.HexColor('#0f172a'), spaceBefore=8, spaceAfter=6)
                story.append(Paragraph(text, h2))
            else:
                story.append(Paragraph(text.replace('\n', '<br/>'), normal))
                story.append(Spacer(1, 6))

        # Tables from DOCX
        for t in doc.tables:
            data = []
            for row in t.rows:
                row_data = [Paragraph(cell.text.strip().replace('\n', '<br/>'), normal) for cell in row.cells]
                data.append(row_data)
            if data:
                num_cols = max(len(r) for r in data)
                if num_cols == 2:
                    col_widths = [2.5 * inch, 4.2 * inch]
                elif num_cols > 0:
                    col_widths = [6.7 * inch / num_cols] * num_cols
                else:
                    col_widths = None
                rtable = Table(data, colWidths=col_widths)
                rtable.setStyle(TableStyle([
                    ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#f8fafc')),
                    ('TEXTCOLOR', (0, 0), (-1, -1), colors.HexColor('#0f172a')),
                    ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#e2e8f0')),
                    ('BOX', (0, 0), (-1, -1), 1, colors.HexColor('#cbd5e1')),
                    ('TOPPADDING', (0, 0), (-1, -1), 5),
                    ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
                ]))
                story.append(rtable)
                story.append(Spacer(1, 10))

        pdf.build(story)
        if os.path.exists(output_pdf_path) and os.path.getsize(output_pdf_path) > 0:
            return True, None
        return False, "ReportLab failed to generate PDF file."
    except Exception as e:
        logger.error(f"ReportLab fallback failed: {str(e)}")
        return False, f"PDF conversion failed: {str(e)}"


# ============================================================================
# 3. OFFER LETTER NUMBER & ELIGIBILITY
# ============================================================================

def generate_next_offer_letter_number():
    """Generates unique sequential offer letter number: AM-OFFER-2026-000001."""
    year = datetime.now(timezone.utc).year
    prefix = f"AM-OFFER-{year}-"

    latest = OfferLetter.query.filter(
        OfferLetter.offer_letter_number.like(f"{prefix}%")
    ).order_by(OfferLetter.id.desc()).first()

    if latest:
        try:
            suffix_str = latest.offer_letter_number.replace(prefix, "")
            # Extract digits before any revision suffix
            digits_match = re.match(r'^(\d+)', suffix_str)
            if digits_match:
                next_seq = int(digits_match.group(1)) + 1
            else:
                next_seq = OfferLetter.query.count() + 1
        except Exception:
            next_seq = OfferLetter.query.count() + 1
    else:
        next_seq = 1

    return f"{prefix}{next_seq:06d}"



_offer_api_issue_lock = __import__('threading').Lock()


def _resolve_authoritative_offer_role(department_text, raw_role_text, fallback_title="Intern"):
    """Resolve specific internship role from verified domain/role rather than generic 'Internship'."""
    dept = str(department_text or '').strip()
    role = str(raw_role_text or '').strip()
    generic = {'', 'internship', 'intern', 'engineering & technology', 'general'}
    if role.lower() not in generic:
        return role
    dlow = dept.lower()
    if any(k in dlow for k in ('ai', 'ml', 'machine learning', 'artificial intelligence')):
        return 'AI/ML Intern'
    if any(k in dlow for k in ('full stack', 'fullstack', 'full-stack', 'web dev', 'web application')):
        return 'Full Stack Web Development Intern'
    if any(k in dlow for k in ('app dev', 'application dev', 'mobile', 'android', 'ios')):
        return 'App Development Intern'
    if any(k in dlow for k in ('data analytics', 'data analysis', 'analytics', 'business intelligence')):
        return 'Data Analytics Intern'
    if dept and dept.lower() not in generic:
        return f"{dept} Intern"
    return fallback_title if str(fallback_title or '').strip().lower() not in generic else 'Software Engineering Intern'


def is_candidate_eligible_for_offer(candidate_user_id):
    """
    Evaluates recruitment policy eligibility for offer letter issuance.
    Returns: (is_eligible: bool, reason: str or None)
    """
    cand = db.session.get(User, candidate_user_id)
    if not cand:
        return False, "Candidate account not found."

    # Look up candidate assessment result
    res = Result.query.filter_by(candidate_id=candidate_user_id).order_by(Result.created_at.desc()).first()
    if not res:
        return False, "Candidate has not completed any examination attempt."

    if not res.passed:
        pass_pct = res.assessment.pass_percentage if res.assessment else 60.0
        return False, f"Candidate has not met the required pass threshold (Scored {res.percentage:.1f}%, Pass Threshold: {pass_pct:.1f}%)."

    return True, None


def get_candidate_offer_context(candidate_user_id):
    """
    Retrieves candidate, application, and assessment data to pre-populate the offer issuance modal.
    """
    cand = db.session.get(User, candidate_user_id)
    if not cand:
        return None

    # Retrieve synchronized candidate profile if available
    profile = cand.candidate_profile
    if not profile:
        profile = Candidate.query.filter(
            (Candidate.email == cand.email) | (Candidate.user_id == cand.id)
        ).first()

    # Retrieve latest result
    result = Result.query.filter_by(candidate_id=candidate_user_id).order_by(Result.created_at.desc()).first()
    assessment = result.assessment if result else None

    # Check for existing active or issued offer letter
    existing_offer = OfferLetter.query.filter_by(
        candidate_id=candidate_user_id
    ).order_by(OfferLetter.id.desc()).first()

    app_id = profile.application_id if profile else cand.user_id
    raw_dept = (getattr(profile, 'department', None) or '').strip() if profile else ''
    raw_job_title = (profile.job_title or '').strip() if profile else ''
    phone = profile.phone if profile and profile.phone else ""
    raw_dur = (profile.duration or '').strip() if profile else ""
    dur_lower = raw_dur.lower()
    if '3' in dur_lower or 'three' in dur_lower:
        duration = "3 Months"
    elif '1' in dur_lower or 'one' in dur_lower:
        duration = "1 Month"
    else:
        duration = raw_dur or "6 Months"

    job_role = _resolve_authoritative_offer_role(raw_dept, raw_job_title, assessment.title if assessment else "Intern")
    department = raw_dept or 'Engineering & Technology'

    return {
        'candidate_id': cand.id,
        'user_id': cand.user_id,
        'candidate_name': cand.full_name,
        'candidate_email': cand.email,
        'candidate_phone': phone,
        'application_id': app_id,
        'job_role': job_role,
        'department': department,
        'internship_duration': duration,
        'joining_date': '',
        'end_date': '',
        'work_location': 'Bengaluru, India (Hybrid)',
        'stipend': '₹15,000 / Month',
        'reporting_manager': 'Engineering Team Lead',
        'company_name': 'Anti-Matrix',
        'company_address': 'Tech Hub, Bengaluru, Karnataka, India',
        'company_email': 'info@antimatrix.co.in',
        'company_website': 'https://antimatrix.co.in',
        'assessment_title': assessment.title if assessment else 'Assessment',
        'assessment_code': assessment.code if assessment else 'AM-ASSESS',
        'score': result.score if result else 0.0,
        'max_score': result.max_score if result else 0.0,
        'percentage': result.percentage if result else 0.0,
        'passed': result.passed if result else False,
        'existing_offer': existing_offer
    }


# ============================================================================
# 4. OFFER LETTER GENERATION WORKFLOW
# ============================================================================

def generate_offer_letter(candidate_user_id, template_id, form_data, created_by_id=None):
    """
    Validates candidate record, generates personalized DOCX, converts to PDF,
    and stores an OfferLetter record with PENDING_APPROVAL status.
    Returns: (offer_letter, error)
    """
    # 1. Eligibility validation
    is_eligible, err = is_candidate_eligible_for_offer(candidate_user_id)
    if not is_eligible:
        return None, err

    cand = db.session.get(User, candidate_user_id)
    if not cand:
        return None, "Candidate not found."

    # 2. Template retrieval
    if template_id:
        tmpl = db.session.get(OfferLetterTemplate, template_id)
    else:
        tmpl = ensure_default_offer_template()

    if not tmpl or not os.path.exists(tmpl.file_path):
        tmpl = ensure_default_offer_template()

    # 3. Context & Form data extraction
    ctx = get_candidate_offer_context(candidate_user_id) or {}
    def _extract_field(key, fallback=None):
        if key in form_data:
            val = form_data.get(key)
            return (val if val is not None else '').strip()
        return (ctx.get(key) if ctx.get(key) is not None else (fallback or '')).strip()

    candidate_name = _extract_field('candidate_name')
    candidate_email = _extract_field('candidate_email')
    application_id = _extract_field('application_id')
    job_role = _extract_field('job_role')
    department = _extract_field('department', 'Engineering & Technology')
    internship_duration = _extract_field('internship_duration', '6 Months')
    joining_date = _extract_field('joining_date')
    end_date = _extract_field('end_date')
    work_location = _extract_field('work_location', 'Bengaluru, India (Hybrid)')
    stipend = _extract_field('stipend', '₹15,000 / Month')
    reporting_manager = _extract_field('reporting_manager', 'Engineering Team Lead')
    candidate_phone = _extract_field('candidate_phone')

    # Validate mandatory fields (all 6 required values must be present)
    if not candidate_name:
        return None, "Candidate Name is required."
    if not candidate_email:
        return None, "Candidate Email is required."
    if not application_id:
        return None, "Application ID is required."
    if not job_role:
        return None, "Job Role is required."
    if not internship_duration:
        return None, "Internship Duration is required."
    if not joining_date:
        return None, "Proposed Joining Date is required."

    # Format joining_date if YYYY-MM-DD
    formatted_joining_date = joining_date
    if joining_date and re.match(r'^\d{4}-\d{2}-\d{2}$', joining_date):
        try:
            dt = datetime.strptime(joining_date, '%Y-%m-%d')
            formatted_joining_date = dt.strftime('%B %d, %Y')
        except Exception:
            formatted_joining_date = joining_date

    # 4. Generate unique Offer Letter Number and Issue Date in Asia/Kolkata
    offer_num = generate_next_offer_letter_number()
    now_utc = datetime.now(timezone.utc)
    try:
        import zoneinfo
        kolkata_tz = zoneinfo.ZoneInfo("Asia/Kolkata")
    except Exception:
        from datetime import timedelta
        kolkata_tz = timezone(timedelta(hours=5, minutes=30))
    now_kolkata = datetime.now(kolkata_tz)
    issue_date_str = now_kolkata.strftime('%B %d, %Y')

    replacements = {
        '{{candidate_name}}': candidate_name,
        '{{candidate_id}}': cand.user_id,
        '{{application_id}}': application_id,
        '{{candidate_email}}': candidate_email,
        '{{candidate_phone}}': candidate_phone,
        '{{job_role}}': job_role,
        '{{department}}': department,
        '{{internship_duration}}': internship_duration,
        '{{joining_date}}': formatted_joining_date,
        '{{end_date}}': end_date or 'As mutually agreed upon',
        '{{work_location}}': work_location,
        '{{stipend}}': stipend,
        '{{reporting_manager}}': reporting_manager,
        '{{offer_letter_number}}': offer_num,
        '{{issue_date}}': issue_date_str,
        '{{company_name}}': ctx.get('company_name', 'Anti-Matrix'),
        '{{company_address}}': ctx.get('company_address', 'Chennai, Tamil Nadu, India'),
        '{{company_email}}': ctx.get('company_email', 'info@antimatrix.co.in'),
        '{{company_website}}': ctx.get('company_website', 'www.antimatrix.co.in'),
    }

    dirs = get_storage_dirs()
    safe_app_id = re.sub(r'[^a-zA-Z0-9_\-]', '_', application_id or 'APP')
    safe_num = re.sub(r'[^a-zA-Z0-9_\-]', '_', offer_num)
    gen_docx_filename = f"{safe_app_id}_{safe_num}.docx"
    gen_pdf_filename = f"{safe_app_id}_{safe_num}.pdf"
    gen_docx_path = os.path.join(dirs['docx_dir'], gen_docx_filename)
    gen_pdf_path = os.path.join(dirs['pdf_dir'], gen_pdf_filename)

    is_pdf_template = (
        (tmpl.template_type or '').upper() == 'PDF'
        or str(tmpl.file_path).lower().endswith('.pdf')
    )

    try:
        if is_pdf_template:
            # Native PDF workflow: copy/edit only configured dynamic field regions
            field_values = {
                'candidate_name': candidate_name,
                'candidate_id': cand.user_id,
                'application_id': application_id,
                'candidate_email': candidate_email,
                'candidate_phone': candidate_phone,
                'job_role': job_role,
                'department': department,
                'internship_duration': internship_duration,
                'joining_date': formatted_joining_date,
                'end_date': end_date or 'As mutually agreed upon',
                'work_location': work_location,
                'stipend': stipend,
                'reporting_manager': reporting_manager,
                'offer_letter_number': offer_num,
                'issue_date': issue_date_str,
                'company_name': ctx.get('company_name', 'Anti-Matrix'),
                'company_address': ctx.get('company_address', 'Chennai, Tamil Nadu, India'),
                'company_email': ctx.get('company_email', 'info@antimatrix.co.in'),
                'company_website': ctx.get('company_website', 'www.antimatrix.co.in'),
            }
            pdf_ok, pdf_err = populate_pdf_template(
                tmpl.file_path,
                gen_pdf_path,
                tmpl.field_mappings or [],
                field_values,
            )
            if not pdf_ok:
                return None, pdf_err
            saved_docx_path = None
        else:
            # Historical DOCX workflow preserved intact without altering layout structure
            doc = docx.Document(tmpl.file_path)
            replace_placeholders_in_doc(doc, replacements)

            unresolved = check_unresolved_placeholders(doc)
            if unresolved:
                return None, f"Document validation error: Unresolved placeholder(s) detected: {', '.join(unresolved)}."

            doc.save(gen_docx_path)
            pdf_ok, pdf_err = convert_docx_to_pdf(gen_docx_path, gen_pdf_path)
            if not pdf_ok:
                return None, f"PDF generation failed: {pdf_err}"
            saved_docx_path = gen_docx_path

        # Create OfferLetter DB record
        offer = OfferLetter(
            offer_letter_number=offer_num,
            candidate_id=cand.id,
            application_id=application_id,
            candidate_email=candidate_email,
            candidate_name=candidate_name,
            candidate_phone=candidate_phone,
            job_role=job_role,
            department=department,
            internship_duration=internship_duration,
            joining_date=joining_date,
            end_date=end_date,
            work_location=work_location,
            stipend=stipend,
            reporting_manager=reporting_manager,
            template_id=tmpl.id,
            template_version=tmpl.version,
            docx_path=saved_docx_path,
            edited_pdf_path=gen_pdf_path,
            pdf_path=gen_pdf_path,
            issue_date=now_utc,
            created_by_id=created_by_id,
            status='PENDING_APPROVAL',
            email_status='PENDING'
        )

        db.session.add(offer)
        db.session.commit()
        logger.info(f"Offer letter {offer_num} generated for {candidate_name} (ID: {offer.id}, PDF-native={is_pdf_template}).")
        return offer, None
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error during offer letter generation: {str(e)}")
        return None, f"Generation error: {str(e)}"


def _build_offer_field_values(offer):
    """Builds the dynamic placeholder value dict from an existing OfferLetter record."""
    formatted_j = offer.joining_date or ""
    if formatted_j:
        try:
            formatted_j = datetime.strptime(formatted_j, '%Y-%m-%d').strftime('%B %d, %Y')
        except Exception:
            pass
    cand = db.session.get(User, offer.candidate_id)
    return {
        'candidate_name': offer.candidate_name or '',
        'candidate_id': cand.user_id if cand else (offer.application_id or ''),
        'application_id': offer.application_id or '',
        'candidate_email': offer.candidate_email or '',
        'candidate_phone': offer.candidate_phone or '',
        'job_role': offer.job_role or '',
        'department': offer.department or 'Engineering & Technology',
        'internship_duration': offer.internship_duration or '6 Months',
        'joining_date': formatted_j,
        'end_date': offer.end_date or 'As mutually agreed upon',
        'work_location': offer.work_location or 'Bengaluru, India (Hybrid)',
        'stipend': offer.stipend or 'Performance Based',
        'reporting_manager': offer.reporting_manager or 'Engineering Team Lead',
        'offer_letter_number': offer.offer_letter_number,
        'issue_date': offer.formatted_issue_date,
        'company_name': offer.company_name or 'Anti-Matrix',
        'company_address': offer.company_address or 'Chennai, Tamil Nadu, India',
        'company_email': offer.company_email or 'info@antimatrix.co.in',
        'company_website': offer.company_website or 'www.antimatrix.co.in',
    }


def regenerate_offer_letter_pdf(offer_id):
    """
    Regenerates the edited preview PDF for an offer letter without changing
    candidate details, offer number, or historical dispatched documents.
    """
    offer = db.session.get(OfferLetter, offer_id)
    if not offer:
        return False, "Offer letter not found."
    if offer.status in ('EMAIL_SENT', 'REISSUED'):
        return False, f"Cannot regenerate offer letter in status '{offer.status}'."
    tmpl = offer.template or ensure_default_offer_template()
    if not tmpl or not os.path.exists(tmpl.file_path):
        return False, "Associated template file not found."

    dirs = get_storage_dirs()
    safe_app_id = re.sub(r'[^a-zA-Z0-9_\-]', '_', offer.application_id or 'APP')
    safe_num = re.sub(r'[^a-zA-Z0-9_\-]', '_', offer.offer_letter_number)
    target_pdf = offer.edited_pdf_path or os.path.join(dirs['pdf_dir'], f"{safe_app_id}_{safe_num}.pdf")

    is_pdf_template = (
        (tmpl.template_type or '').upper() == 'PDF'
        or str(tmpl.file_path).lower().endswith('.pdf')
    )
    vals = _build_offer_field_values(offer)
    if is_pdf_template:
        ok, err = populate_pdf_template(tmpl.file_path, target_pdf, tmpl.field_mappings or [], vals)
        if not ok:
            return False, err
    else:
        replacements = {f"{{{{{k}}}}}": v for k, v in vals.items()}
        doc = docx.Document(tmpl.file_path)
        replace_placeholders_in_doc(doc, replacements)
        target_docx = offer.docx_path or os.path.join(dirs['docx_dir'], f"{safe_app_id}_{safe_num}.docx")
        doc.save(target_docx)
        ok, err = convert_docx_to_pdf(target_docx, target_pdf)
        if not ok:
            return False, err
        offer.docx_path = target_docx

    offer.edited_pdf_path = target_pdf
    offer.pdf_path = target_pdf
    offer.approved_pdf_path = None
    offer.approved_at = None
    offer.approved_by_id = None
    offer.rejection_reason = None
    offer.status = 'PENDING_APPROVAL'
    offer.updated_at = datetime.now(timezone.utc)
    db.session.commit()
    return True, "Preview regenerated successfully from the template."


def approve_offer_letter(offer_id, approved_by_id=None):
    """
    Approves an offer letter and writes an immutable approved copy to
    storage/offer_letters/approved/ so exported/sent PDFs stay identical to the preview.
    """
    offer = db.session.get(OfferLetter, offer_id)
    if not offer:
        return False, "Offer letter not found."
    if offer.status == 'REISSUED':
        return False, "Reissued (superseded) offer letters cannot be approved."
    if offer.status == 'EMAIL_SENT':
        return False, "Offer letter has already been dispatched."

    src_pdf = offer.edited_pdf_path or offer.pdf_path
    if not src_pdf or not os.path.exists(src_pdf):
        return False, "Generated PDF preview does not exist on disk."

    dirs = get_storage_dirs()
    safe_num = re.sub(r'[^a-zA-Z0-9_\-]', '_', offer.offer_letter_number)
    approved_path = os.path.join(dirs['approved_dir'], f"{safe_num}_APPROVED.pdf")
    shutil.copy2(src_pdf, approved_path)

    offer.approved_pdf_path = approved_path
    offer.pdf_path = approved_path
    offer.approved_by_id = approved_by_id
    offer.approved_at = datetime.now(timezone.utc)
    offer.rejection_reason = None
    offer.status = 'APPROVED'
    offer.updated_at = datetime.now(timezone.utc)
    db.session.commit()
    return True, "Offer letter approved and locked for download and email dispatch."


def reject_offer_letter(offer_id, reason=None, rejected_by_id=None):
    """Marks an offer letter as REJECTED with optional reason, blocking dispatch."""
    offer = db.session.get(OfferLetter, offer_id)
    if not offer:
        return False, "Offer letter not found."
    if offer.status in ('EMAIL_SENT', 'REISSUED'):
        return False, f"Cannot reject offer letter in status '{offer.status}'."

    offer.status = 'REJECTED'
    offer.rejection_reason = (reason or '').strip() or "Rejected by administrator during PDF review."
    offer.approved_pdf_path = None
    offer.approved_at = None
    offer.approved_by_id = None
    offer.updated_at = datetime.now(timezone.utc)
    db.session.commit()
    return True, "Offer letter marked as rejected."


def send_approved_offer_letter(offer_id):
    """
    Sends the generated/approved offer letter PDF to the candidate via Brevo.
    Updates offer status and audit logs.
    Returns: (success: bool, error_or_msg: str)
    """
    offer = db.session.get(OfferLetter, offer_id)
    if not offer:
        return False, "Offer letter record not found."

    if offer.status == 'REJECTED':
        return False, "Offer letter was rejected. Please regenerate or reissue and approve before sending."

    dispatch_pdf = offer.approved_pdf_path or offer.pdf_path
    if not dispatch_pdf or not os.path.exists(dispatch_pdf):
        return False, "Offer letter PDF does not exist on disk."

    # Prevent duplicate send if already sent successfully
    if offer.status in ['ISSUED', 'EMAIL_SENT'] and offer.email_status in ['ACCEPTED', 'SENT']:
        return False, f"Offer letter {offer.offer_letter_number} was already dispatched on {offer.sent_at}."

    success, msg, provider_id = send_offer_letter_brevo_email(
        recipient_email=offer.candidate_email,
        recipient_name=offer.candidate_name,
        application_id=offer.application_id,
        job_role=offer.job_role,
        offer_letter_number=offer.offer_letter_number,
        joining_date=offer.joining_date,
        pdf_path=dispatch_pdf
    )

    if success:
        offer.status = 'EMAIL_SENT'
        offer.email_status = 'ACCEPTED'
        offer.brevo_message_id = provider_id
        offer.sent_at = datetime.now(timezone.utc)
        offer.failure_reason = None
        db.session.commit()
        logger.info(f"Offer letter {offer.offer_letter_number} dispatched successfully via Brevo ({provider_id}).")
        return True, f"Offer letter dispatched successfully (Brevo ID: {provider_id})."
    else:
        offer.status = 'EMAIL_FAILED'
        offer.email_status = 'FAILED'
        offer.failure_reason = msg
        db.session.commit()
        logger.error(f"Failed to dispatch offer letter {offer.offer_letter_number}: {msg}")
        return False, f"Email delivery failed: {msg}"


def retry_offer_letter_email(offer_id):
    """
    Retries sending an existing approved offer letter without regenerating the document
    or changing the offer letter number.
    """
    offer = db.session.get(OfferLetter, offer_id)
    if not offer:
        return False, "Offer letter record not found."

    dispatch_pdf = offer.approved_pdf_path or offer.pdf_path
    if not dispatch_pdf or not os.path.exists(dispatch_pdf):
        return False, "Offer letter PDF does not exist on disk."

    success, msg, provider_id = send_offer_letter_brevo_email(
        recipient_email=offer.candidate_email,
        recipient_name=offer.candidate_name,
        application_id=offer.application_id,
        job_role=offer.job_role,
        offer_letter_number=offer.offer_letter_number,
        joining_date=offer.joining_date,
        pdf_path=dispatch_pdf
    )

    if success:
        offer.status = 'EMAIL_SENT'
        offer.email_status = 'ACCEPTED'
        offer.brevo_message_id = provider_id
        offer.sent_at = datetime.now(timezone.utc)
        offer.failure_reason = None
        db.session.commit()
        return True, f"Email retried successfully (Brevo ID: {provider_id})."
    else:
        offer.status = 'EMAIL_FAILED'
        offer.email_status = 'FAILED'
        offer.failure_reason = msg
        db.session.commit()
        return False, f"Email retry failed: {msg}"


def reissue_offer_letter(original_offer_id, template_id, form_data, created_by_id=None):
    """
    Creates a revised offer letter with a new offer letter number,
    preserving the original record with status REISSUED.
    """
    orig = db.session.get(OfferLetter, original_offer_id)
    if not orig:
        return None, "Original offer letter not found."

    # Mark original as REISSUED
    orig.status = 'REISSUED'
    orig.updated_at = datetime.now(timezone.utc)

    # Generate new offer letter
    new_offer, err = generate_offer_letter(
        candidate_user_id=orig.candidate_id,
        template_id=template_id,
        form_data=form_data,
        created_by_id=created_by_id
    )

    if err:
        db.session.rollback()
        return None, err

    new_offer.reissued_from_id = orig.id
    db.session.commit()
    logger.info(f"Offer letter reissued: {orig.offer_letter_number} -> {new_offer.offer_letter_number}")
    return new_offer, None


def issue_or_dispatch_candidate_offer(candidate_key, *, confirm_approval=False, joining_date=None, approved_by_id=None):
    """
    Server-to-server idempotent offer issuance reusing the existing offer template,
    DOCX/PDF generation, approval workflow, and Brevo email dispatch.
    Never creates duplicate offer letters or duplicate emails for repeated/concurrent clicks.
    """
    from datetime import date, timedelta
    from sqlalchemy import func, or_
    from models import Attempt
    from services.offer_issued_api_service import is_offer_record_eligible, DISQUALIFYING_EMAIL_STATUSES, _get_config_value
    from services.passed_candidates_api_service import is_passed_attempt_and_result_eligible, get_passed_candidate_by_id

    clean_key = str(candidate_key or '').strip()
    if not clean_key:
        return False, 400, {'error_code': 'INVALID_ID'}, "Candidate identifier is required."

    norm_key = clean_key.upper()
    base_portal = (_get_config_value('ASSESSMENT_PUBLIC_URL') or 'https://assesment.antimatrix.co.in').rstrip('/')

    with _offer_api_issue_lock:
        profile = Candidate.query.filter(func.upper(Candidate.application_id) == norm_key).first()
        user = None
        if profile and profile.user_id:
            user = db.session.get(User, profile.user_id)
        if not user:
            user = User.query.filter(func.upper(User.user_id) == norm_key).first()
            if user and not profile:
                profile = Candidate.query.filter_by(user_id=user.id).first()

        if not user:
            return False, 404, {'error_code': 'NOT_FOUND'}, "Candidate account not found on Assessment Portal."

        # Verify authoritative passed result & non-disqualified completed attempt
        latest_res = Result.query.filter_by(candidate_id=user.id).order_by(Result.id.desc()).first()
        latest_att = db.session.get(Attempt, latest_res.attempt_id) if (latest_res and latest_res.attempt_id) else None
        if not is_passed_attempt_and_result_eligible(latest_res, latest_att, user, profile):
            return False, 400, {'error_code': 'NOT_ELIGIBLE'}, "Candidate has not officially completed and passed the assessment."

        ok_elig, elig_err = is_candidate_eligible_for_offer(user.id)
        if not ok_elig:
            return False, 400, {'error_code': 'NOT_ELIGIBLE'}, elig_err or "Candidate is not eligible for an offer letter."

        app_id = (profile.application_id if profile and profile.application_id else user.user_id or norm_key).strip()
        offers = (
            OfferLetter.query.filter(
                or_(
                    OfferLetter.candidate_id == user.id,
                    func.upper(OfferLetter.application_id) == app_id.upper(),
                )
            )
            .order_by(OfferLetter.id.desc())
            .all()
        )

        # 1. Idempotency guard: if an offer has already been issued/sent cleanly, return immediately
        already_sent = next((o for o in offers if is_offer_record_eligible(o)), None)
        if already_sent:
            cand_payload = get_passed_candidate_by_id(app_id)
            return True, 200, {
                'already_issued': True,
                'offer_issued': True,
                'offer_id': already_sent.id,
                'offer_letter_number': already_sent.offer_letter_number,
                'offer_status': already_sent.status,
                'email_status': already_sent.email_status,
                'candidate': cand_payload,
            }, f"Offer letter {already_sent.offer_letter_number} was already issued and dispatched."

        # Find latest non-reissued offer record if any
        active_offer = next((o for o in offers if (o.status or '').upper() != 'REISSUED'), None)

        if active_offer:
            st = (active_offer.status or '').strip().upper()
            em_st = (active_offer.email_status or '').strip().upper()

            if st == 'REJECTED':
                return False, 409, {
                    'error_code': 'APPROVAL_REQUIRED',
                    'approval_required': True,
                    'offer_id': active_offer.id,
                    'offer_letter_number': active_offer.offer_letter_number,
                    'approval_url': f"{base_portal}/admin/offer-letters/{active_offer.id}/review",
                    'candidate': get_passed_candidate_by_id(app_id),
                }, (
                    f"Offer letter {active_offer.offer_letter_number} was previously rejected and requires "
                    f"explicit review/reissue in the Assessment Portal before sending."
                )

            if st in ('PENDING_APPROVAL', 'GENERATED') and not confirm_approval:
                return False, 409, {
                    'error_code': 'APPROVAL_REQUIRED',
                    'approval_required': True,
                    'offer_id': active_offer.id,
                    'offer_letter_number': active_offer.offer_letter_number,
                    'approval_url': f"{base_portal}/admin/offer-letters/{active_offer.id}/review",
                    'candidate': get_passed_candidate_by_id(app_id),
                }, (
                    f"Offer letter {active_offer.offer_letter_number} is awaiting administrator approval. "
                    f"Please approve it in the Assessment Portal or confirm approval before sending."
                )

            if st in ('PENDING_APPROVAL', 'GENERATED', 'EMAIL_FAILED') and not active_offer.approved_at:
                if not confirm_approval:
                    return False, 409, {
                        'error_code': 'APPROVAL_REQUIRED',
                        'approval_required': True,
                        'offer_id': active_offer.id,
                        'offer_letter_number': active_offer.offer_letter_number,
                        'approval_url': f"{base_portal}/admin/offer-letters/{active_offer.id}/review",
                        'candidate': get_passed_candidate_by_id(app_id),
                    }, f"Offer letter {active_offer.offer_letter_number} requires administrator approval before sending."
                app_ok, app_msg = approve_offer_letter(active_offer.id, approved_by_id=approved_by_id)
                if not app_ok:
                    return False, 400, {
                        'error_code': 'APPROVAL_FAILED',
                        'offer_id': active_offer.id,
                        'candidate': get_passed_candidate_by_id(app_id),
                    }, app_msg

            if st == 'EMAIL_FAILED' or em_st in DISQUALIFYING_EMAIL_STATUSES:
                send_ok, send_msg = retry_offer_letter_email(active_offer.id)
            else:
                send_ok, send_msg = send_approved_offer_letter(active_offer.id)

            fresh = get_passed_candidate_by_id(app_id)
            if not send_ok:
                return False, 502, {
                    'error_code': 'EMAIL_FAILED',
                    'offer_issued': False,
                    'offer_id': active_offer.id,
                    'offer_letter_number': active_offer.offer_letter_number,
                    'offer_status': active_offer.status,
                    'email_status': active_offer.email_status,
                    'candidate': fresh,
                }, send_msg or "Failed to dispatch offer letter email."

            return True, 200, {
                'already_issued': False,
                'offer_issued': True,
                'offer_id': active_offer.id,
                'offer_letter_number': active_offer.offer_letter_number,
                'offer_status': active_offer.status,
                'email_status': active_offer.email_status,
                'candidate': fresh,
            }, f"Offer letter {active_offer.offer_letter_number} approved and dispatched to {active_offer.candidate_email}."

        # 2. No active offer exists yet: generate using existing default template & context
        ctx = get_candidate_offer_context(user.id) or {}
        target_joining_date = str(joining_date or '').strip() or (date.today() + timedelta(days=14)).strftime('%Y-%m-%d')
        form_data = {
            'candidate_name': ctx.get('candidate_name') or user.full_name,
            'candidate_email': ctx.get('candidate_email') or user.email,
            'application_id': app_id,
            'candidate_phone': ctx.get('candidate_phone') or '',
            'job_role': ctx.get('job_role') or 'Intern',
            'department': ctx.get('department') or 'Engineering & Technology',
            'internship_duration': ctx.get('internship_duration') or '1 Month',
            'joining_date': target_joining_date,
            'end_date': ctx.get('end_date') or '',
            'work_location': ctx.get('work_location') or 'Remote',
            'stipend': ctx.get('stipend') or 'Unpaid / Academic',
            'reporting_manager': ctx.get('reporting_manager') or 'Engineering Team Lead',
        }

        new_offer, gen_err = generate_offer_letter(
            candidate_user_id=user.id,
            template_id=None,
            form_data=form_data,
            created_by_id=approved_by_id,
        )
        if not new_offer or gen_err:
            return False, 400, {
                'error_code': 'GENERATION_FAILED',
                'candidate': get_passed_candidate_by_id(app_id),
            }, gen_err or "Failed to generate offer letter."

        if not confirm_approval:
            return False, 409, {
                'error_code': 'APPROVAL_REQUIRED',
                'approval_required': True,
                'offer_id': new_offer.id,
                'offer_letter_number': new_offer.offer_letter_number,
                'approval_url': f"{base_portal}/admin/offer-letters/{new_offer.id}/review",
                'candidate': get_passed_candidate_by_id(app_id),
            }, (
                f"Offer letter {new_offer.offer_letter_number} was generated and is Pending Approval. "
                f"Approve it in Assessment Portal or confirm approval to send."
            )

        app_ok, app_msg = approve_offer_letter(new_offer.id, approved_by_id=approved_by_id)
        if not app_ok:
            return False, 400, {
                'error_code': 'APPROVAL_FAILED',
                'offer_id': new_offer.id,
                'approval_url': f"{base_portal}/admin/offer-letters/{new_offer.id}/review",
                'candidate': get_passed_candidate_by_id(app_id),
            }, app_msg

        send_ok, send_msg = send_approved_offer_letter(new_offer.id)
        fresh = get_passed_candidate_by_id(app_id)
        if not send_ok:
            return False, 502, {
                'error_code': 'EMAIL_FAILED',
                'offer_issued': False,
                'offer_id': new_offer.id,
                'offer_letter_number': new_offer.offer_letter_number,
                'offer_status': new_offer.status,
                'email_status': new_offer.email_status,
                'candidate': fresh,
            }, send_msg or "Offer letter generated and approved, but email dispatch failed."

        return True, 200, {
            'already_issued': False,
            'offer_issued': True,
            'offer_id': new_offer.id,
            'offer_letter_number': new_offer.offer_letter_number,
            'offer_status': new_offer.status,
            'email_status': new_offer.email_status,
            'candidate': fresh,
        }, f"Offer letter {new_offer.offer_letter_number} generated, approved, and sent to {new_offer.candidate_email}."
