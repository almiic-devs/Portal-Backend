"""Public verification support for issued Al-MIIC report cards.

The record fingerprint covers the academic data displayed on the report card.
It is not a hash of the rendered PDF bytes. Public verification exposes only
identity and issue metadata needed to validate the document; it never returns
marks, grades, attendance details, or private contact information.
"""

import base64
import hashlib
import hmac
import io
import json

from django.conf import settings

from .models import ReportCardVerificationRecord, ResultWorkflowStatus


REPORT_CARD_SIGNING_SALT = "almiic.examinations.report-card-verification.v2"
PUBLISHED_RESULT_STATES = {ResultWorkflowStatus.PUBLISHED, ResultWorkflowStatus.LOCKED}


def report_card_record_fingerprint(report_data: dict) -> str:
    """Return a stable, secret-keyed HMAC-SHA-256 fingerprint of the issued record.

    Age, report-generation date, current class-teacher assignment, next-term
    resumption date and branding/media URLs are excluded because they can
    change independently of the published academic result.
    """
    student = report_data.get("student_info", {}) or {}
    academic = report_data.get("academic_context", {}) or {}
    performance = report_data.get("performance_summary", {}) or {}
    remarks = report_data.get("remarks_and_approval", {}) or {}

    record = {
        "student_info": {
            key: student.get(key)
            for key in ("student_id", "admission_number", "full_name", "gender")
        },
        "academic_context": {
            key: academic.get(key)
            for key in ("session", "term", "exam_title", "class", "class_arm")
        },
        "performance_summary": performance,
        "attendance": report_data.get("attendance", {}) or {},
        "affective_assessment": report_data.get("affective_assessment", []) or [],
        "psychomotor_assessment": report_data.get("psychomotor_assessment", []) or [],
        "assessment_components": report_data.get("assessment_components", []) or [],
        "subjects": report_data.get("subjects", []) or [],
        "remarks_and_approval": {
            "teacher_remarks": remarks.get("teacher_remarks"),
            "principal_remarks": remarks.get("principal_remarks"),
            "publication_state": "ISSUED" if str(remarks.get("status") or "").upper() in {"PUBLISHED", "LOCKED"} else remarks.get("status"),
            "published_at": remarks.get("published_at"),
        },
    }
    canonical = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    key = f"{settings.SECRET_KEY}:{REPORT_CARD_SIGNING_SALT}".encode("utf-8")
    return hmac.new(key, canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def _qr_png_data(url: str) -> bytes:
    """Create a crisp QR PNG with a four-module quiet zone for printed scanning."""
    from PIL import Image, ImageDraw
    from reportlab.graphics.barcode.qr import QrCodeWidget

    qr_widget = QrCodeWidget(url, barLevel="Q")
    qr_widget.qr.make()
    modules = qr_widget.qr.modules
    module_count = len(modules)
    quiet_zone = 4
    pixels_per_module = 16
    image_size = (module_count + quiet_zone * 2) * pixels_per_module
    image = Image.new("RGB", (image_size, image_size), "white")
    draw = ImageDraw.Draw(image)
    for row_index, row in enumerate(modules):
        for column_index, dark in enumerate(row):
            if dark:
                left = (column_index + quiet_zone) * pixels_per_module
                top = (row_index + quiet_zone) * pixels_per_module
                draw.rectangle(
                    (left, top, left + pixels_per_module - 1, top + pixels_per_module - 1),
                    fill="black",
                )
    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    return output.getvalue()


def build_report_card_verification(summary, report_data: dict):
    """Return (public metadata, QR PNG bytes) for one published report version.

    The verification record is created once per (summary, published_at) pair.
    If data is altered without a formal republication, the original fingerprint
    is retained and public verification reports a review-required mismatch.
    """
    published_at = summary.published_at
    status_value = str(summary.status or "").upper()
    if status_value not in {str(value) for value in PUBLISHED_RESULT_STATES} or not published_at:
        return None, None

    fingerprint = report_card_record_fingerprint(report_data)
    issue_version = published_at.isoformat()
    serial_digest = hashlib.sha256(
        f"{summary.pk}|{issue_version}|{fingerprint}".encode("utf-8")
    ).hexdigest()[:12].upper()
    serial_number = f"MIIC-{published_at:%Y}-{serial_digest}"

    verification_record, _created = ReportCardVerificationRecord.objects.get_or_create(
        summary=summary,
        published_at=published_at,
        defaults={
            "serial_number": serial_number,
            "record_fingerprint": fingerprint,
        },
    )

    public_portal_url = str(getattr(settings, "PUBLIC_PORTAL_URL", None) or "https://portal.almawrid.com.ng").rstrip("/")
    verify_url = f"{public_portal_url}/verify-result/{verification_record.public_token}"

    try:
        qr_bytes = _qr_png_data(verify_url)
        qr_data_url = "data:image/png;base64," + base64.b64encode(qr_bytes).decode("ascii")
    except Exception:
        # A QR rendering failure must not prevent the report card from opening.
        qr_bytes = None
        qr_data_url = ""

    return {
        "serial_number": verification_record.serial_number,
        "record_fingerprint": verification_record.record_fingerprint,
        "fingerprint_short": verification_record.record_fingerprint[:20].upper(),
        "verify_url": verify_url,
        "qr_code_data_url": qr_data_url,
    }, qr_bytes
