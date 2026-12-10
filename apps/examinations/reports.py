import base64
import io
import logging
from pathlib import Path
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from xml.sax.saxutils import escape

from django.http import HttpResponse
from django.utils import timezone
from django.db.models import Q, Count

from apps.academics.models import AcademicTerm, SchoolSettings
from apps.staff.models import TeacherAssignment
from .models import GradingScale, StudentResult, StudentScore, StudentTermSummary
from .report_card_constants import AFFECTIVE_TRAITS, PSYCHOMOTOR_TRAITS


_REPORT_ARG_UNSET = object()
logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _principal_stamp_assets():
    """Return the bundled school stamp assets used by previews and PDFs."""
    assets_dir = (
        Path(__file__).resolve().parents[1]
        / "academics"
        / "static"
        / "academics"
    )
    svg_path = assets_dir / "almiic-principal-stamp.svg"
    png_path = assets_dir / "almiic-principal-stamp.png"
    svg_bytes = None
    try:
        svg_bytes = svg_path.read_bytes()
    except OSError:
        logger.warning("The bundled Al-Mawrid principal stamp SVG could not be read.", exc_info=True)
    return svg_path, png_path, svg_bytes


@lru_cache(maxsize=1)
def _principal_stamp_png_bytes():
    """Cache the PDF-ready stamp raster for single and bulk report exports."""
    _svg_path, png_path, _svg_bytes = _principal_stamp_assets()
    try:
        return png_path.read_bytes()
    except OSError:
        logger.warning("The bundled Al-Mawrid principal stamp PNG could not be read.", exc_info=True)
        return None


def _field_url(field):
    try:
        return field.url if field and field.name else None
    except Exception:
        logger.warning('Unable to resolve report-card media URL from configured storage.', exc_info=True)
        return None


def _field_source(field):
    """Keep the Django FieldFile so renderers can read from any configured storage."""
    return field if field and getattr(field, 'name', None) else None


def _read_media_bytes(source):
    """Read an image through its storage backend, not through a local filesystem path.

    Django FieldFile.open() delegates to the configured storage. This works with
    local filesystems and compatible remote object-storage backends (for example,
    Cloudinary or S3/R2 adapters) without requiring ``FieldFile.path``.
    """
    if not source:
        return None
    if isinstance(source, (bytes, bytearray)):
        return bytes(source)
    if isinstance(source, str):
        try:
            with open(source, 'rb') as image_file:
                return image_file.read()
        except (OSError, ValueError):
            logger.warning('Unable to read report-card image from local path.', exc_info=True)
            return None

    stream = source
    try:
        opener = getattr(source, 'open', None)
        if callable(opener):
            opened = opener('rb')
            if opened is not None:
                stream = opened
        reader = getattr(stream, 'read', None)
        if not callable(reader):
            return None
        content = reader()
        return bytes(content) if content else None
    except Exception:
        logger.warning('Unable to read report-card image from configured storage.', exc_info=True)
        return None
    finally:
        closer = getattr(stream, 'close', None)
        if callable(closer):
            try:
                closer()
            except Exception:
                logger.debug('Unable to close report-card media stream cleanly.', exc_info=True)


def _calculate_age(date_of_birth, reference_date):
    if not date_of_birth:
        return None
    return reference_date.year - date_of_birth.year - (
        (reference_date.month, reference_date.day)
        < (date_of_birth.month, date_of_birth.day)
    )


def _next_resumption_date(term):
    return (
        AcademicTerm.objects.filter(start_date__gt=term.end_date)
        .order_by("start_date")
        .values_list("start_date", flat=True)
        .first()
    )


def _class_teacher_name(enrollment):
    """Return all active class teachers for the student's most-specific scope."""
    base = TeacherAssignment.objects.filter(
        academic_session=enrollment.academic_session,
        class_obj=enrollment.class_obj,
        is_active=True,
    ).filter(
        Q(is_class_teacher=True)
        | Q(assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER)
    )

    if enrollment.class_arm_id:
        arm_assignments = base.filter(class_arm_id=enrollment.class_arm_id)
        if arm_assignments.exists():
            selected = arm_assignments
        else:
            selected = base.filter(class_arm__isnull=True)
    else:
        selected = base.filter(class_arm__isnull=True)

    names = []
    for assignment in selected.select_related("staff").order_by("staff__last_name", "staff__first_name"):
        staff = assignment.staff
        full_name = f"{staff.first_name} {staff.middle_name or ''} {staff.last_name}".strip()
        if full_name and full_name not in names:
            names.append(full_name)
    return ", ".join(names)


def build_report_card_payload(
    summary: StudentTermSummary,
    *,
    settings_obj=None,
    subject_results=None,
    raw_scores=None,
    next_resumption_date=_REPORT_ARG_UNSET,
    class_teacher=_REPORT_ARG_UNSET,
    grading_scales=None,
    active_components=None,
    total_students_in_arm=_REPORT_ARG_UNSET,
) -> dict:
    """Build the data contract shared by the report-card HTML and PDF templates.

    Optional preloaded values let bulk report exports reuse shared academic data
    and prefetched student records instead of issuing queries for every student.
    """
    settings_obj = settings_obj or SchoolSettings.load()
    enrollment = summary.student_enrollment
    student = enrollment.student
    term = summary.academic_term
    session = enrollment.academic_session
    report_date = timezone.localdate()

    if subject_results is None:
        subject_results = (
            StudentResult.objects.filter(student_enrollment=enrollment, academic_term=term)
            .select_related("subject")
            .order_by("subject__name")
        )
    if raw_scores is None:
        raw_scores = (
            StudentScore.objects.filter(student_enrollment=enrollment, academic_term=term)
            .select_related("assessment_component")
            .order_by("assessment_component__display_order")
        )

    if active_components is None:
        from .services import get_applicable_components
        active_components = list(get_applicable_components(session, term, enrollment.class_obj))
    active_component_ids = {component.id for component in active_components}
    raw_scores = [
        score for score in raw_scores
        if score.assessment_component_id in active_component_ids
    ]

    breakdown_map = {}
    for score in raw_scores:
        component = score.assessment_component
        breakdown_map.setdefault(score.subject_id, []).append({
            "component_code": component.code,
            "component_name": component.name,
            "category": component.category,
            "raw_score": str(score.score) if score.score is not None else None,
            "max_score": str(score.max_score_snapshot),
            "weight_percentage": str(score.weight_snapshot),
            "weighted_score": str(score.weighted_score),
            "is_absent": score.is_absent,
            "is_exempted": score.is_exempted,
        })

    subjects_payload = []
    for result in subject_results:
        components = breakdown_map.get(result.subject_id, [])
        raw_ca_score = Decimal(result.ca_total or "0.00")
        raw_exam_score = Decimal(result.exam_score or "0.00")
        exempted_weight = sum(
            (Decimal(item.get("weight_percentage") or "0.00")
             for item in components if item.get("is_exempted")),
            Decimal("0.00"),
        )

        # The result row is the canonical computed source for CA, examination
        # and final marks. Rebuild the displayed split from those saved totals,
        # not by independently summing raw score rows. When a component is
        # exempted, the computation engine redistributes its weight over the
        # remaining components; apply the same factor to the displayed CA and
        # Exam values so their displayed sum reconciles with Mark Obtained.
        ca_score = raw_ca_score
        exam_score = raw_exam_score
        exemption_adjusted = (
            not result.is_incomplete
            and exempted_weight > Decimal("0.00")
            and exempted_weight < Decimal("100.00")
        )
        if exemption_adjusted:
            remaining_weight = Decimal("100.00") - exempted_weight
            factor = Decimal("100.00") / remaining_weight
            ca_score = (raw_ca_score * factor).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            exam_score = (raw_exam_score * factor).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            # Independent two-decimal rounding can create a one-cent drift.
            # Reconcile that rounding residue to the larger displayed part.
            rounding_difference = Decimal(result.total_score) - (ca_score + exam_score)
            if rounding_difference and abs(rounding_difference) <= Decimal("0.01"):
                if abs(raw_exam_score) >= abs(raw_ca_score):
                    exam_score += rounding_difference
                else:
                    ca_score += rounding_difference

        project_score = sum(
            (Decimal(item["weighted_score"] or "0.00") for item in components
             if item["category"] == "PROJECT" and not item["is_absent"] and not item["is_exempted"]),
            Decimal("0.00"),
        )
        if exemption_adjusted and exempted_weight < Decimal("100.00"):
            project_score = (project_score * Decimal("100.00") / (Decimal("100.00") - exempted_weight)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )

        component_ca_total = sum(
            (Decimal(item["weighted_score"] or "0.00") for item in components
             if item["category"] != "EXAMINATION" and not item["is_absent"] and not item["is_exempted"]),
            Decimal("0.00"),
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        component_exam_total = sum(
            (Decimal(item["weighted_score"] or "0.00") for item in components
             if item["category"] == "EXAMINATION" and not item["is_absent"] and not item["is_exempted"]),
            Decimal("0.00"),
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        component_breakdown_consistent = (
            component_ca_total == raw_ca_score.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            and component_exam_total == raw_exam_score.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        ) if components else True
        displayed_total_consistent = abs(
            (ca_score + exam_score) - Decimal(result.total_score)
        ) <= Decimal("0.01")
        breakdown_consistent = component_breakdown_consistent and displayed_total_consistent

        subjects_payload.append({
            "subject_id": str(result.subject_id),
            "subject_name": result.subject.name,
            "subject_code": result.subject.code,
            "min_score": str(result.class_lowest) if result.class_lowest is not None else "",
            "max_score": str(result.class_highest) if result.class_highest is not None else "",
            "ca_score": str(ca_score.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "project_score": str(project_score.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if any(
                item["category"] == "PROJECT" for item in components
            ) else "",
            "exam_score": str(exam_score.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "total_score": str(result.total_score),
            "grade": result.grade or "",
            "teacher_remark": result.remark or "",
            "ca_total": str(result.ca_total),
            "remark": result.remark or "",
            "subject_position": result.subject_position,
            "class_highest": str(result.class_highest),
            "class_lowest": str(result.class_lowest),
            "class_average": str(result.class_average),
            "grade_point": str(result.grade_point),
            "components": components,
            "exemption_adjusted": exemption_adjusted,
            "exempted_weight": str(exempted_weight.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "exemption_note": (
                "CA and examination contributions have been proportionally adjusted because one or more assessment components were exempted."
                if exemption_adjusted else ""
            ),
            "breakdown_consistent": breakdown_consistent,
        })

    overall_scale = None
    try:
        score_value = Decimal(summary.average_score or "0")
        education_level = enrollment.class_obj.education_level
        if grading_scales is None:
            scopes = (
                {"academic_session": session, "education_level": education_level},
                {"academic_session": session, "education_level__isnull": True},
                {"academic_session__isnull": True, "education_level": education_level},
                {"academic_session__isnull": True, "education_level__isnull": True},
            )
            for scope in scopes:
                overall_scale = GradingScale.objects.filter(
                    is_active=True,
                    min_score__lte=score_value,
                    max_score__gte=score_value,
                    **scope,
                ).first()
                if overall_scale:
                    break
        else:
            # Preserve the existing session/education-level fallback order and
            # the GradingScale model's descending min_score ordering.
            scope_keys = (
                (session.id, education_level),
                (session.id, None),
                (None, education_level),
                (None, None),
            )
            for session_scope, level_scope in scope_keys:
                overall_scale = next((
                    scale for scale in grading_scales
                    if scale.academic_session_id == session_scope
                    and scale.education_level == level_scope
                    and scale.min_score <= score_value <= scale.max_score
                ), None)
                if overall_scale:
                    break
    except Exception:
        overall_scale = None

    next_date = (
        _next_resumption_date(term)
        if next_resumption_date is _REPORT_ARG_UNSET
        else next_resumption_date
    )
    class_teacher_name = (
        _class_teacher_name(enrollment)
        if class_teacher is _REPORT_ARG_UNSET
        else class_teacher
    )

    configured_exam_days = (
        summary.examination.total_school_days
        if summary.examination_id and summary.examination.total_school_days is not None
        else summary.attendance_total_school_days
    )
    absent_days = summary.attendance_days_absent
    if absent_days is None and configured_exam_days is not None and summary.attendance_days_present is not None:
        absent_days = configured_exam_days - summary.attendance_days_present
    present_days = (
        configured_exam_days - absent_days
        if configured_exam_days is not None and absent_days is not None
        else summary.attendance_days_present
    )

    if total_students_in_arm is _REPORT_ARG_UNSET:
        if enrollment.class_arm_id:
            total_students_in_arm = StudentTermSummary.objects.filter(
                academic_term=term,
                student_enrollment__academic_session=session,
                student_enrollment__class_obj=enrollment.class_obj,
                student_enrollment__class_arm_id=enrollment.class_arm_id,
                arm_position__isnull=False,
            ).count()
        else:
            total_students_in_arm = 0
    class_rank_display = (
        f"{summary.class_position}/{summary.total_students_in_class}"
        if summary.class_position else ""
    )
    arm_rank_total = total_students_in_arm or (
        summary.total_students_in_class if summary.arm_position else 0
    )
    arm_rank_display = (
        f"{summary.arm_position}/{arm_rank_total}"
        if summary.arm_position and arm_rank_total else ""
    )
    if class_rank_display and arm_rank_display:
        rank_display = f"Class {class_rank_display} · Arm {arm_rank_display}"
    elif class_rank_display:
        rank_display = f"Class {class_rank_display}"
    elif arm_rank_display:
        rank_display = f"Arm {arm_rank_display}"
    else:
        rank_display = "—"

    _stamp_svg_path, _stamp_png_path, stamp_svg_bytes = _principal_stamp_assets()
    stamp_data_url = (
        "data:image/svg+xml;base64," + base64.b64encode(stamp_svg_bytes).decode("ascii")
        if stamp_svg_bytes else None
    )

    return {
        "school_info": {
            "school_name": settings_obj.school_name,
            "school_motto": "",
            "school_address": settings_obj.address or "",
            "school_phone": settings_obj.phone_number or "",
            "school_email": settings_obj.contact_email or "",
            "logo_url": _field_url(settings_obj.logo),
            "principal_name": settings_obj.principal_name or "",
            "principal_signature_url": _field_url(settings_obj.principal_signature),
            "chairman_name": settings_obj.examination_committee_chairman_name or "",
            "chairman_signature_url": _field_url(settings_obj.examination_committee_chairman_signature),
            "principal_stamp_url": stamp_data_url,
        },
        "student_info": {
            "student_id": str(student.id),
            "admission_number": student.user.login_id,
            "full_name": f"{student.last_name}, {student.first_name} {student.middle_name or ''}".strip(),
            "gender": student.get_gender_display() if hasattr(student, "get_gender_display") else student.gender,
            "date_of_birth": str(student.date_of_birth) if student.date_of_birth else None,
            "age": _calculate_age(student.date_of_birth, report_date),
            "passport_photo_url": _field_url(student.passport_photograph),
        },
        "academic_context": {
            "session": session.name,
            "term": term.get_name_display(),
            "exam_title": (summary.examination.name if summary.examination_id else f"{session.name} {term.get_name_display()} EXAMINATION").upper(),
            "class": enrollment.class_obj.name,
            "class_arm": enrollment.class_arm.name if enrollment.class_arm else "",
            "class_teacher": class_teacher_name,
            "report_date": report_date.isoformat(),
            "next_term_resumption_date": next_date.isoformat() if next_date else "",
        },
        "performance_summary": {
            "subjects_offered": summary.subjects_offered,
            "subjects_passed": summary.subjects_passed,
            "total_score": str(summary.total_score),
            "average_score": str(summary.average_score),
            "overall_grade": overall_scale.grade_letter if overall_scale else "",
            "gpa": str(summary.gpa),
            "class_position": summary.class_position,
            "arm_position": summary.arm_position,
            "total_students_in_class": summary.total_students_in_class,
            "total_students_in_arm": total_students_in_arm,
            "rank_display": rank_display,
        },
        "attendance": {
            "is_recorded": configured_exam_days is not None and absent_days is not None,
            "total_school_days": configured_exam_days,
            "days_present": present_days,
            "days_absent": absent_days,
        },
        "affective_assessment": [
            {"trait": trait, "rating": (summary.affective_assessment or {}).get(trait, "")}
            for trait in AFFECTIVE_TRAITS
        ],
        "psychomotor_assessment": [
            {"trait": trait, "rating": (summary.psychomotor_assessment or {}).get(trait, "")}
            for trait in PSYCHOMOTOR_TRAITS
        ],
        "subjects": subjects_payload,
        "has_exemption_adjustment": any(
            subject.get("exemption_adjusted") for subject in subjects_payload
        ),
        "has_reconciliation_warning": any(
            not subject.get("breakdown_consistent", True) for subject in subjects_payload
        ),
        "remarks_and_approval": {
            "teacher_remarks": summary.teacher_remarks or "",
            "principal_remarks": summary.principal_remarks or "",
            "status": summary.status,
            "published_at": summary.published_at.isoformat() if summary.published_at else None,
        },
        # Private FieldFile objects are used only by the PDF renderer. They are
        # read through their storage backend and removed before public JSON output.
        "_media_files": {
            "school_logo": _field_source(settings_obj.logo),
            "student_photo": _field_source(student.passport_photograph),
            "principal_signature": _field_source(settings_obj.principal_signature),
            "chairman_signature": _field_source(settings_obj.examination_committee_chairman_signature),
            "principal_stamp": _principal_stamp_png_bytes(),
        },
    }


def build_bulk_report_card_payloads(summaries) -> list[dict]:
    """Build report-card payloads for a class export with bounded query count.

    The caller should provide summaries whose enrollments have prefetched
    `_bulk_report_subject_results` and `_bulk_report_scores` attributes.
    Shared settings, grading scales, next-term date and class-teacher assignments
    are loaded once for the whole export.
    """
    summaries = list(summaries)
    if not summaries:
        return []

    first_enrollment = summaries[0].student_enrollment
    academic_session = first_enrollment.academic_session
    academic_term = summaries[0].academic_term
    class_obj = first_enrollment.class_obj
    education_level = class_obj.education_level

    settings_obj = SchoolSettings.load()
    next_date = _next_resumption_date(academic_term)

    from .services import get_applicable_components
    active_components = list(get_applicable_components(academic_session, academic_term, class_obj))
    arm_rank_counts = dict(
        StudentTermSummary.objects.filter(
            academic_term=academic_term,
            student_enrollment__academic_session=academic_session,
            student_enrollment__class_obj=class_obj,
            arm_position__isnull=False,
        ).values('student_enrollment__class_arm_id').annotate(
            total=Count('id')
        ).values_list('student_enrollment__class_arm_id', 'total')
    )

    grading_scales = list(
        GradingScale.objects.filter(is_active=True).filter(
            Q(academic_session=academic_session, education_level=education_level)
            | Q(academic_session=academic_session, education_level__isnull=True)
            | Q(academic_session__isnull=True, education_level=education_level)
            | Q(academic_session__isnull=True, education_level__isnull=True)
        ).order_by("-min_score")
    )

    class_teacher_assignments = list(
        TeacherAssignment.objects.filter(
            academic_session=academic_session,
            class_obj=class_obj,
            is_active=True,
        ).filter(
            Q(is_class_teacher=True)
            | Q(assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER)
        ).select_related("staff")
    )
    class_level_assignments = [
        assignment for assignment in class_teacher_assignments
        if assignment.class_arm_id is None
    ]
    arm_assignments = {}
    for assignment in class_teacher_assignments:
        if assignment.class_arm_id is not None:
            arm_assignments.setdefault(assignment.class_arm_id, []).append(assignment)

    payloads = []
    for summary in summaries:
        enrollment = summary.student_enrollment
        selected_assignments = arm_assignments.get(enrollment.class_arm_id) or class_level_assignments
        teacher_names = []
        for assignment in sorted(
            selected_assignments,
            key=lambda item: (item.staff.last_name.lower(), item.staff.first_name.lower()),
        ):
            staff = assignment.staff
            name = f"{staff.first_name} {staff.middle_name or ''} {staff.last_name}".strip()
            if name and name not in teacher_names:
                teacher_names.append(name)
        teacher_name = ", ".join(teacher_names)

        payloads.append(build_report_card_payload(
            summary,
            settings_obj=settings_obj,
            subject_results=getattr(enrollment, "_bulk_report_subject_results", None),
            raw_scores=getattr(enrollment, "_bulk_report_scores", None),
            next_resumption_date=next_date,
            class_teacher=teacher_name,
            grading_scales=grading_scales,
            active_components=active_components,
            total_students_in_arm=arm_rank_counts.get(enrollment.class_arm_id, 0),
        ))

    return payloads


def _report_paragraph(value, style, fallback="—"):
    from reportlab.platypus import Paragraph
    return Paragraph(escape(str(value if value not in (None, "") else fallback)), style)


def generate_report_card_pdf_response(
    report_data: dict, *, target_canvas=None, color_mode: str = "colour"
) -> HttpResponse | None:
    """Generate a single-page A4 portrait report card.

    When `target_canvas` is supplied, draw this report card as one page on a
    shared ReportLab canvas. This is used by the class-wide PDF export.
    """
    import re

    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.lib.utils import ImageReader
        from reportlab.platypus import (
            Image as RLImage, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
        )
    except ImportError as exc:
        raise RuntimeError(
            "ReportLab is required for report-card PDF generation. Install backend requirements."
        ) from exc

    school = report_data["school_info"]
    student = report_data["student_info"]
    academic = report_data["academic_context"]
    performance = report_data["performance_summary"]
    attendance = report_data.get("attendance", {})
    remarks = report_data["remarks_and_approval"]
    media_files = report_data.get("_media_files", {})
    subjects = report_data.get("subjects", [])

    is_black_white = str(color_mode or "colour").strip().lower().replace("-", "_") in {
        "black_white", "bw", "monochrome", "grayscale", "greyscale",
    }

    # Keep the established cream, royal-purple and antique-gold design by
    # default. The monochrome variant reuses the same geometry and typography,
    # changing only the palette (including embedded photographs/signatures).
    if is_black_white:
        paper = colors.white
        paper_light = colors.white
        purple = colors.HexColor("#111111")
        deep_purple = colors.HexColor("#292929")
        gold = colors.HexColor("#111111")
        ink = colors.HexColor("#111111")
        muted = colors.HexColor("#3F3F3F")
        border = colors.HexColor("#777777")
        white = colors.white
        alt_row = colors.HexColor("#F0F0F0")
        pale_green = colors.HexColor("#E6E6E6")
        pale_blue = colors.HexColor("#EEEEEE")
        pale_gold = colors.HexColor("#E1E1E1")
        pale_rose = colors.HexColor("#F5F5F5")
        header_text = colors.white
        light_accent = colors.HexColor("#EAEAEA")
    else:
        paper = colors.HexColor("#FFF4D8")
        paper_light = colors.HexColor("#FFFAEA")
        purple = colors.HexColor("#4B1F63")
        deep_purple = colors.HexColor("#351447")
        gold = colors.HexColor("#C6A34A")
        ink = colors.HexColor("#2C2031")
        muted = colors.HexColor("#6C5A70")
        border = colors.HexColor("#CDBB8B")
        white = colors.HexColor("#FFFDF5")
        alt_row = colors.HexColor("#FFF8E8")
        pale_green = colors.HexColor("#DDEED6")
        pale_blue = colors.HexColor("#E7E0F0")
        pale_gold = colors.HexColor("#F4E7B9")
        pale_rose = colors.HexColor("#F2DFDC")
        header_text = gold
        light_accent = colors.HexColor("#F1E5C4")

    page_width, page_height = A4
    margin = 6 * mm
    usable_width = page_width - (2 * margin)

    styles = getSampleStyleSheet()
    school_style = ParagraphStyle(
        "MIICSchoolNameCream", parent=styles["Title"], fontName="Times-Bold",
        fontSize=16, leading=17, alignment=1, textColor=purple, spaceAfter=1,
    )
    contact_style = ParagraphStyle(
        "MIICContactCream", parent=styles["Normal"], fontName="Times-Roman",
        fontSize=6.6, leading=7.5, alignment=1, textColor=muted,
    )
    title_style = ParagraphStyle(
        "MIICExamTitleCream", parent=styles["Title"], fontName="Times-Bold",
        fontSize=13.5, leading=15, alignment=1, textColor=header_text,
    )
    title_meta_style = ParagraphStyle(
        "MIICExamMetaCream", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=6.4, leading=7.2, alignment=1, textColor=white,
    )
    section_style = ParagraphStyle(
        "MIICSectionCream", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=6.7, leading=7.2, textColor=header_text,
    )
    label_style = ParagraphStyle(
        "MIICLabelCream", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=5.4, leading=6.2, textColor=purple,
    )
    value_style = ParagraphStyle(
        "MIICValueCream", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=7, leading=8, textColor=ink,
    )
    table_style = ParagraphStyle(
        "MIICTableCream", parent=styles["Normal"], fontName="Times-Roman",
        fontSize=6.5, leading=7.1, textColor=ink,
    )
    table_header_style = ParagraphStyle(
        "MIICTableHeaderCream", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=6.1, leading=6.7, alignment=1, textColor=header_text,
    )
    summary_label_style = ParagraphStyle(
        "MIICSummaryLabelCream", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=5.3, leading=6, alignment=1, textColor=muted,
    )
    summary_value_style = ParagraphStyle(
        "MIICSummaryValueCream", parent=styles["Normal"], fontName="Times-Bold",
        fontSize=10.2, leading=11, alignment=1, textColor=purple,
    )
    trait_style = ParagraphStyle(
        "MIICTraitCream", parent=styles["Normal"], fontName="Times-Roman",
        fontSize=6.2, leading=6.8, textColor=ink,
    )
    comment_style = ParagraphStyle(
        "MIICCommentCream", parent=styles["Normal"], fontName="Times-Italic",
        fontSize=7, leading=8.5, textColor=ink,
    )
    signature_name_style = ParagraphStyle(
        "MIICSignatureNameCream", parent=styles["Normal"], fontName="Times-Bold",
        fontSize=6.8, leading=7.4, alignment=1, textColor=ink,
    )
    signature_role_style = ParagraphStyle(
        "MIICSignatureRoleCream", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=5.7, leading=6.3, alignment=1, textColor=purple,
    )
    tiny_style = ParagraphStyle(
        "MIICTinyCream", parent=styles["Normal"], fontName="Helvetica",
        fontSize=5.4, leading=6, textColor=muted,
    )
    warning_style = ParagraphStyle(
        "MIICReportWarning", parent=tiny_style,
        textColor=ink if is_black_white else colors.HexColor("#8A1C1C"),
        backColor=paper_light if is_black_white else colors.HexColor("#FFF1F1"),
        borderPadding=2,
    )

    def P(value, style=table_style, fallback="—"):
        text = value if value not in (None, "") else fallback
        return Paragraph(escape(str(text)), style)

    def image_or_placeholder(source, width, height, label, style=tiny_style):
        image_bytes = _read_media_bytes(source)
        if image_bytes:
            try:
                if is_black_white:
                    try:
                        from PIL import Image as PILImage
                        image_buffer = io.BytesIO()
                        with PILImage.open(io.BytesIO(image_bytes)) as source_image:
                            source_image.convert("L").convert("RGB").save(image_buffer, format="PNG")
                        image_buffer.seek(0)
                    except Exception:
                        image_buffer = io.BytesIO(image_bytes)
                else:
                    image_buffer = io.BytesIO(image_bytes)
                image = RLImage(image_buffer, width=width, height=height, kind="proportional")
                # Keep the in-memory image alive until ReportLab finishes rendering.
                image._report_card_image_buffer = image_buffer
                image.hAlign = "CENTER"
                return image
            except Exception:
                logger.warning('A report-card image could not be decoded; using a placeholder.', exc_info=True)
        placeholder = Table(
            [[Paragraph(escape(label).replace("\n", "<br/>"), style)]],
            colWidths=[width],
            rowHeights=[height],
        )
        placeholder.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), paper_light),
            ("BOX", (0, 0), (-1, -1), 0.6, gold),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))
        return placeholder

    def section_bar(label):
        bar = Table([[Paragraph(escape(label.upper()), section_style)]], colWidths=[usable_width])
        bar.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), purple),
            ("LINEBELOW", (0, 0), (-1, -1), 1, gold),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("TOPPADDING", (0, 0), (-1, -1), 2.2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2.2),
        ]))
        return bar

    # Prepare the official stamp once per report-card PDF. The bundled raster
    # bytes are cached at module level so class-wide exports do not reread the
    # same asset from disk for every student.
    stamp_bytes = _read_media_bytes(media_files.get("principal_stamp"))
    stamp_reader = None
    if stamp_bytes:
        if is_black_white:
            try:
                from PIL import Image as PILImage
                stamp_buffer = io.BytesIO()
                with PILImage.open(io.BytesIO(stamp_bytes)) as stamp_image:
                    rgba = stamp_image.convert("RGBA")
                    alpha = rgba.getchannel("A")
                    grayscale = rgba.convert("L").convert("RGBA")
                    grayscale.putalpha(alpha)
                    grayscale.save(stamp_buffer, format="PNG")
                stamp_buffer.seek(0)
                stamp_bytes = stamp_buffer.getvalue()
            except Exception:
                logger.warning("Unable to convert the report-card stamp to monochrome.", exc_info=True)
        try:
            stamp_reader = ImageReader(io.BytesIO(stamp_bytes))
        except Exception:
            logger.warning("The report-card principal stamp could not be prepared.", exc_info=True)

    def draw_page(canvas, doc):
        canvas.saveState()
        canvas.setFillColor(paper)
        canvas.rect(0, 0, page_width, page_height, fill=1, stroke=0)
        canvas.setStrokeColor(gold)
        canvas.setLineWidth(1.1)
        canvas.rect(4 * mm, 4 * mm, page_width - 8 * mm, page_height - 8 * mm, fill=0, stroke=1)
        canvas.setStrokeColor(purple)
        canvas.setLineWidth(2.5)
        # Small corner accents echo the supplied reference without intruding
        # into the printable content area.
        path = canvas.beginPath()
        path.moveTo(4 * mm, page_height - 4 * mm)
        path.lineTo(23 * mm, page_height - 4 * mm)
        path.lineTo(4 * mm, page_height - 23 * mm)
        path.close()
        canvas.setFillColor(purple)
        canvas.drawPath(path, fill=1, stroke=0)
        path = canvas.beginPath()
        path.moveTo(page_width - 4 * mm, 4 * mm)
        path.lineTo(page_width - 12 * mm, 4 * mm)
        path.lineTo(page_width - 4 * mm, 12 * mm)
        path.close()
        canvas.drawPath(path, fill=1, stroke=0)
        canvas.setFont("Times-Roman", 5.5)
        canvas.setFillColor(muted)
        footer_name = str(school.get("school_name") or "SCHOOL")
        stamp_size = 22 * mm
        footer_left_limit = (page_width / 2) - (stamp_size / 2) - (10 * mm)
        while footer_name and canvas.stringWidth(footer_name, "Times-Roman", 5.5) > footer_left_limit:
            footer_name = footer_name[:-4].rstrip() + "..."
        canvas.drawString(8 * mm, 7 * mm, footer_name)
        canvas.drawRightString(page_width - 8 * mm, 7 * mm, "OFFICIAL ACADEMIC RECORD")

        if stamp_reader:
            try:
                canvas.drawImage(
                    stamp_reader,
                    (page_width - stamp_size) / 2,
                    4.5 * mm,
                    width=stamp_size,
                    height=stamp_size,
                    preserveAspectRatio=True,
                    anchor="c",
                    mask="auto",
                )
            except Exception:
                logger.warning("The report-card principal stamp could not be drawn.", exc_info=True)
        canvas.restoreState()

    # School identity: crest/logo on the left, institutional name and contacts.
    logo = image_or_placeholder(media_files.get("school_logo"), 25 * mm, 25 * mm, "SCHOOL\nCREST")
    identity_text = Table([
        [Paragraph(escape((school.get("school_name") or "SCHOOL NAME").upper()), school_style)],
        [Paragraph(
            "<br/>".join(
                escape(str(value)) for value in (
                    school.get("school_address") or "",
                    "  |  ".join(value for value in (
                        f"Tel: {school.get('school_phone')}" if school.get("school_phone") else "",
                        f"Email: {school.get('school_email')}" if school.get("school_email") else "",
                    ) if value),
                ) if value
            ),
            contact_style,
        )],
    ], colWidths=[usable_width - 31 * mm])
    header = Table([[logo, identity_text]], colWidths=[31 * mm, usable_width - 31 * mm])
    header.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), paper),
        ("BOX", (0, 0), (-1, -1), 0.8, gold),
        ("LINEBELOW", (0, 0), (-1, -1), 1.2, purple),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (0, 0), "CENTER"),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 2.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
    ]))

    exam_title = academic.get("exam_title") or (
        f"{academic.get('session', '')} {academic.get('term', '')} EXAMINATION"
    ).strip().upper()
    title = Table([
        [Paragraph(escape(exam_title), title_style)],
        [Paragraph(
            f"RESULT DATE: {escape(str(academic.get('report_date') or '—'))}",
            title_meta_style,
        )],
    ], colWidths=[usable_width])
    title.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), purple),
        ("BOX", (0, 0), (-1, -1), 0.8, gold),
        ("LINEBELOW", (0, -1), (-1, -1), 1.4, gold),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))

    # Student identity and photograph.
    photo = image_or_placeholder(media_files.get("student_photo"), 21 * mm, 25 * mm, "PASSPORT\nPHOTO")
    info_rows = [
        [P("STUDENT NAME", label_style), P(student.get("full_name"), value_style),
         P("ADMISSION NO.", label_style), P(student.get("admission_number"), value_style), photo],
        [P("CLASS", label_style), P(academic.get("class"), value_style),
         P("CLASS ARM", label_style), P(academic.get("class_arm"), value_style), ""],
        [P("GENDER", label_style), P(student.get("gender"), value_style),
         P("AGE", label_style), P(student.get("age"), value_style), ""],
        [P("CLASS TEACHER", label_style), P(academic.get("class_teacher"), value_style),
         P("DATE OF BIRTH", label_style), P(student.get("date_of_birth"), value_style), ""],
        [
            P("ATTENDANCE", label_style),
            P(
                f'{attendance.get("days_present")} / {attendance.get("total_school_days")} days present'
                if attendance.get("days_present") is not None and attendance.get("total_school_days") is not None
                else "Not recorded",
                value_style,
            ),
            P("DAYS ABSENT", label_style),
            P(attendance.get("days_absent"), value_style),
            "",
        ],
    ]
    info_table = Table(
        info_rows,
        colWidths=[20 * mm, 55 * mm, 21 * mm, usable_width - 20 * mm - 55 * mm - 21 * mm - 24 * mm, 24 * mm],
        rowHeights=[5.8 * mm] * 4 + [5.2 * mm],
    )
    info_table.setStyle(TableStyle([
        ("SPAN", (4, 0), (4, 4)),
        ("BACKGROUND", (0, 0), (0, -1), light_accent),
        ("BACKGROUND", (2, 0), (2, -1), light_accent),
        ("BACKGROUND", (4, 0), (4, -1), paper_light),
        ("BOX", (0, 0), (-1, -1), 0.6, gold),
        ("INNERGRID", (0, 0), (3, -1), 0.35, border),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (4, 0), (4, 3), "CENTER"),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 1.2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1.2),
    ]))

    # Compact overall performance strip, retaining the useful summary from
    # the reference while omitting the grade key and duplicate comment panel.
    position = performance.get("rank_display") or (
        f"{performance.get('class_position')}/{performance.get('total_students_in_class')}"
        if performance.get("class_position") else (
            f"Arm {performance.get('arm_position')}/{performance.get('total_students_in_arm') or performance.get('total_students_in_class')}"
            if performance.get("arm_position") else "—"
        )
    )
    summary_specs = [
        ("TOTAL MARKS OBTAINED", performance.get("total_score"), purple),
        ("OVERALL AVERAGE", f"{performance.get('average_score', '—')}%", gold),
        ("OVERALL RANK", position, purple),
        ("SUBJECTS OFFERED", performance.get("subjects_offered"), gold),
    ]
    summary_cells = []
    for label, value, accent in summary_specs:
        cell = Table([
            [P(label, summary_label_style)],
            [P(value, summary_value_style)],
        ], colWidths=[usable_width / 4])
        cell.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), paper_light),
            ("LINEABOVE", (0, 0), (-1, 0), 1.5, accent),
            ("BOX", (0, 0), (-1, -1), 0.5, border),
            ("TOPPADDING", (0, 0), (-1, -1), 1.8),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 1.8),
        ]))
        summary_cells.append(cell)
    summary_table = Table([summary_cells], colWidths=[usable_width / 4] * 4)
    summary_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 1),
        ("RIGHTPADDING", (0, 0), (-1, -1), 1),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))

    # Subject rows are data-driven: every registered/computed subject is shown,
    # with no fixed 15-row cap or artificial blank rows. For larger subject
    # loads, row height and typography scale down together to preserve the
    # established one-page A4 portrait design for normal school subject counts.
    subject_count = len(subjects)
    rendered_subject_count = max(1, subject_count)
    target_subject_body_height_mm = 54.0
    row_height_mm = min(6.0, max(1.0, target_subject_body_height_mm / rendered_subject_count))
    row_height = row_height_mm * mm
    row_height_points = row_height_mm * mm
    cell_vertical_padding = min(1.1, max(0.08, (row_height_points - 3.0) / 2))
    dynamic_font_size = min(6.3, max(2.4, row_height_points - (2 * cell_vertical_padding) - 0.9))
    dynamic_leading = min(7.0, dynamic_font_size * 1.05)
    dynamic_style = ParagraphStyle(
        "MIICSubjectCellDynamic", parent=table_style,
        fontSize=dynamic_font_size,
        leading=dynamic_leading,
    )
    headers = [
        "No.", "Subject", "C.A", "Exam", "Mark<br/>Obtained",
        "Min Score<br/>Obtained", "Max Score<br/>Obtained", "Grade", "Remarks",
    ]
    subject_rows = [[Paragraph(header, table_header_style) for header in headers]]
    remark_fills = []
    subject_rows_source = subjects or [{}]
    for index, subject in enumerate(subject_rows_source):
        remark = subject.get("teacher_remark") or subject.get("remark") or ""
        subject_label = subject.get("subject_name") or ""
        if subject.get("exemption_adjusted"):
            subject_label = f"{subject_label} *"
        subject_rows.append([
            P(index + 1 if subject_count else "—", dynamic_style),
            P(subject_label if subject_count else "No subject results are available.", dynamic_style, fallback=" "),
            P(subject.get("ca_score"), dynamic_style, fallback=" "),
            P(subject.get("exam_score"), dynamic_style, fallback=" "),
            P(subject.get("total_score"), dynamic_style, fallback=" "),
            P(subject.get("min_score"), dynamic_style, fallback=" "),
            P(subject.get("max_score"), dynamic_style, fallback=" "),
            P(subject.get("grade"), dynamic_style, fallback=" "),
            P(remark, dynamic_style, fallback=" "),
        ])
        normalized = str(remark).strip().lower()
        if is_black_white:
            fill = pale_green if "excellent" in normalized else (
                pale_blue if "very good" in normalized else (
                    pale_gold if normalized in {"good", "good performance", "fair"}
                    else pale_rose if "improvement" in normalized or "poor" in normalized
                    else (paper_light if (index + 1) % 2 else alt_row)
                )
            )
        elif "excellent" in normalized:
            fill = pale_green
        elif "very good" in normalized:
            fill = pale_blue
        elif normalized in {"good", "good performance", "fair"}:
            fill = pale_gold
        elif "improvement" in normalized or "poor" in normalized:
            fill = pale_rose
        else:
            fill = paper_light if (index + 1) % 2 else alt_row
        remark_fills.append(fill)

    # The extra Mark Obtained column displays the subject's computed total.
    # The subject and remarks columns retain most of the available width.
    fixed_widths_mm = [7, 34, 11, 11, 16, 21, 21, 12]
    column_widths = [width * mm for width in fixed_widths_mm]
    column_widths.append(usable_width - sum(column_widths))
    subject_table = Table(
        subject_rows,
        colWidths=column_widths,
        rowHeights=[9.5 * mm] + [row_height] * rendered_subject_count,
        repeatRows=1,
        splitByRow=0,
    )
    subject_style_commands = [
        ("BACKGROUND", (0, 0), (-1, 0), purple),
        ("LINEBELOW", (0, 0), (-1, 0), 1, gold),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [white, alt_row]),
        ("BOX", (0, 0), (-1, -1), 0.65, gold),
        ("INNERGRID", (0, 0), (-1, -1), 0.35, border),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (0, -1), "CENTER"),
        ("ALIGN", (2, 1), (7, -1), "CENTER"),
        ("ALIGN", (8, 1), (8, -1), "CENTER"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2.2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2.2),
        ("TOPPADDING", (0, 0), (-1, -1), cell_vertical_padding),
        ("BOTTOMPADDING", (0, 0), (-1, -1), cell_vertical_padding),
    ]
    for row_index, fill in enumerate(remark_fills, 1):
        subject_style_commands.append(("BACKGROUND", (8, row_index), (8, row_index), fill))
    subject_table.setStyle(TableStyle(subject_style_commands))

    # Two balanced assessment panels. Psychomotor has six traits; the remaining
    # two rows are intentionally left blank to align with the eight-row panel.
    def trait_table(title_text, traits, width, fill):
        rows = [
            [Paragraph(escape(title_text.upper()), table_header_style), Paragraph("RATING", table_header_style)],
            [Paragraph("Trait", table_header_style), Paragraph("Rating", table_header_style)],
        ]
        trait_values = list(traits or [])
        for index in range(8):
            if index < len(trait_values):
                item = trait_values[index]
                rows.append([P(item.get("trait"), trait_style), P(item.get("rating"), trait_style, fallback=" ")])
            else:
                rows.append([P(" ", trait_style, fallback=" "), P(" ", trait_style, fallback=" ")])
        table = Table(
            rows,
            colWidths=[width - 17 * mm, 17 * mm],
            rowHeights=[4.8 * mm, 4.0 * mm] + [3.35 * mm] * 8,
        )
        table.setStyle(TableStyle([
            ("SPAN", (0, 0), (1, 0)),
            ("BACKGROUND", (0, 0), (-1, 0), fill),
            ("BACKGROUND", (0, 1), (-1, 1), deep_purple),
            ("ROWBACKGROUNDS", (0, 2), (-1, -1), [white, alt_row]),
            ("BOX", (0, 0), (-1, -1), 0.5, gold),
            ("INNERGRID", (0, 1), (-1, -1), 0.3, border),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ALIGN", (1, 1), (1, -1), "CENTER"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ("TOPPADDING", (0, 0), (-1, -1), 0.4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0.4),
        ]))
        return table

    half_width = usable_width / 2
    affective = trait_table("Affective Assessment", report_data.get("affective_assessment"), half_width - 1.5 * mm, purple)
    psychomotor = trait_table("Psychomotor Assessment", report_data.get("psychomotor_assessment"), half_width - 1.5 * mm, purple)
    assessments = Table([[affective, psychomotor]], colWidths=[half_width, half_width])
    assessments.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0.7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0.7),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))

    teacher_remark = remarks.get("teacher_remarks") or ""
    if teacher_remark:
        comment_content = Paragraph(escape(teacher_remark), comment_style)
    else:
        comment_content = Paragraph(
            "____________________________________________________________________________________________",
            tiny_style,
        )
    teacher_comment = Table([
        [Paragraph("CLASS TEACHER'S REMARK", section_style)],
        [comment_content],
    ], colWidths=[usable_width], rowHeights=[5 * mm, 15 * mm])
    teacher_comment.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), purple),
        ("BOX", (0, 0), (-1, -1), 0.6, gold),
        ("LINEBELOW", (0, 0), (-1, 0), 1, gold),
        ("BACKGROUND", (0, 1), (-1, 1), paper_light),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 1.2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1.2),
    ]))

    # Signature panels retain a clear signing area whether or not images exist.
    def signature_block(role, name, source, width):
        if source:
            signature_content = image_or_placeholder(source, 34 * mm, 8 * mm, "SIGNATURE")
        else:
            signature_content = Table([[""]], colWidths=[34 * mm], rowHeights=[8 * mm])
            signature_content.setStyle(TableStyle([
                ("LINEBELOW", (0, 0), (-1, -1), 0.6, muted),
            ]))
        block = Table([
            [Paragraph(escape(role.upper()), table_header_style)],
            [signature_content],
            [P(name, signature_name_style, fallback="________________________________")],
            [P(role.upper(), signature_role_style)],
        ], colWidths=[width], rowHeights=[4.8 * mm, 9.5 * mm, 4.8 * mm, 3.6 * mm])
        block.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), purple),
            ("BOX", (0, 0), (-1, -1), 0.6, gold),
            ("LINEABOVE", (0, 2), (-1, 2), 0.5, muted),
            ("BACKGROUND", (0, 1), (-1, -1), paper_light),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ("TOPPADDING", (0, 0), (-1, -1), 0.4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0.4),
        ]))
        return block

    signature_width = half_width - 1.5 * mm
    signatures = Table([[
        signature_block("PRINCIPAL", school.get("principal_name"), media_files.get("principal_signature"), signature_width),
        signature_block(
            "EXAMINATION COMMITTEE CHAIRMAN",
            school.get("chairman_name"),
            media_files.get("chairman_signature"),
            signature_width,
        ),
    ]], colWidths=[half_width, half_width])
    signatures.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0.7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0.7),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))

    resumption = Table([[
        P("NEXT TERM RESUMPTION", label_style),
        P(academic.get("next_term_resumption_date"), value_style),
    ]], colWidths=[40 * mm, usable_width - 40 * mm])
    resumption.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, 0), light_accent),
        ("BACKGROUND", (1, 0), (1, 0), paper_light),
        ("BOX", (0, 0), (-1, -1), 0.5, gold),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 1.6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1.6),
    ]))

    exemption_adjusted_subjects = [
        item for item in subjects if item.get("exemption_adjusted")
    ]
    reconciliation_warning = None
    if report_data.get("has_reconciliation_warning"):
        reconciliation_warning = Paragraph(
            escape(
                "RESULT RECONCILIATION WARNING: One or more subject breakdowns do not reconcile with the saved result totals. Do not publish until the results are reviewed and recomputed."
            ),
            warning_style,
        )
    exemption_note = None
    if exemption_adjusted_subjects:
        exemption_note = Paragraph(
            escape(
                "EXEMPTION ADJUSTMENT: An asterisk (*) marks a subject whose CA and examination "
                "contributions were proportionally adjusted after an assessment exemption."
            ),
            tiny_style,
        )

    blocks = [
        header, Spacer(1, 1.2 * mm),
        title, Spacer(1, 1.3 * mm),
        section_bar("Student Information"), info_table,
        section_bar("Overall Performance"), summary_table,
        section_bar("Academic Results"), subject_table,
        *([reconciliation_warning] if reconciliation_warning else []),
        *([exemption_note] if exemption_note else []),
        section_bar("Affective and Psychomotor Assessment"), assessments,
        teacher_comment,
        resumption,
        signatures,
    ]
    frame_table = Table([[block] for block in blocks], colWidths=[usable_width], splitByRow=0)
    frame_table.setStyle(TableStyle([
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0.7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0.7),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))

    admission_no = re.sub(r"[^A-Za-z0-9_-]", "_", str(student.get("admission_number") or "student"))
    exam_label = re.sub(
        r"[^A-Za-z0-9_-]", "_",
        str(exam_title).replace(" ", "_")[:70],
    )
    footer_reserved_height = 27 * mm
    top_content_margin = margin + 1 * mm
    if target_canvas is not None:
        try:
            available_height = page_height - top_content_margin - footer_reserved_height
            _, content_height = frame_table.wrapOn(
                target_canvas, usable_width, available_height
            )
            if content_height > available_height:
                raise ValueError("The report-card content exceeds the available A4 page height.")
            draw_page(target_canvas, None)
            frame_table.drawOn(target_canvas, margin, footer_reserved_height)
            target_canvas.showPage()
            return None
        except Exception as exc:
            raise RuntimeError(
                "The examination report card could not fit on one A4 portrait page. "
                "All subjects are included; shorten unusually long remarks or subject names and try again."
            ) from exc

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=margin,
        leftMargin=margin,
        topMargin=top_content_margin,
        bottomMargin=footer_reserved_height,
        title=f"{exam_title} - {student.get('full_name', admission_no)}",
        author=school.get("school_name") or "School",
    )
    try:
        doc.build([frame_table], onFirstPage=draw_page, onLaterPages=draw_page)
    except Exception as exc:
        raise RuntimeError(
            "The examination report card could not fit on one A4 portrait page. "
            "All subjects are included; shorten unusually long remarks or subject names and try again."
        ) from exc

    response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{admission_no}_{exam_label}_report_card.pdf"'
    response["X-Report-Card-Color-Mode"] = "black_white" if is_black_white else "colour"
    return response


def generate_bulk_report_cards_pdf_response(report_data_list, *, color_mode: str = "colour") -> HttpResponse:
    """Generate one PDF containing one A4 report-card page per student."""
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen import canvas as pdf_canvas
    except ImportError as exc:
        raise RuntimeError(
            "ReportLab is required for report-card PDF generation. Install backend requirements."
        ) from exc

    report_data_list = list(report_data_list)
    if not report_data_list:
        raise ValueError("There are no report cards to export.")

    buffer = io.BytesIO()
    shared_canvas = pdf_canvas.Canvas(buffer, pagesize=A4, pageCompression=1)
    shared_canvas.setTitle("Under-review examination report cards")
    shared_canvas.setAuthor(
        report_data_list[0].get("school_info", {}).get("school_name") or "School"
    )

    for report_data in report_data_list:
        generate_report_card_pdf_response(
            report_data, target_canvas=shared_canvas, color_mode=color_mode
        )

    shared_canvas.save()
    response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = (
        'attachment; filename="MIIC_Under_Review_Report_Cards.pdf"'
    )
    response["X-Report-Card-Count"] = str(len(report_data_list))
    response["X-Report-Card-Color-Mode"] = (
        "black_white" if str(color_mode).strip().lower().replace("-", "_") in {
            "black_white", "bw", "monochrome", "grayscale", "greyscale",
        } else "colour"
    )
    return response

