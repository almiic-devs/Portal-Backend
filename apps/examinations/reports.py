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


@lru_cache(maxsize=1)
def _chairman_approval_stamp_assets():
    """Return the bundled chairman approval stamp assets for previews and PDFs."""
    assets_dir = (
        Path(__file__).resolve().parents[1]
        / "academics"
        / "static"
        / "academics"
    )
    svg_path = assets_dir / "almiic-chairman-approved-stamp.svg"
    png_path = assets_dir / "almiic-chairman-approved-stamp.png"
    svg_bytes = None
    try:
        svg_bytes = svg_path.read_bytes()
    except OSError:
        logger.warning("The bundled chairman approval stamp SVG could not be read.", exc_info=True)
    return svg_path, png_path, svg_bytes


@lru_cache(maxsize=1)
def _chairman_approval_stamp_png_bytes():
    """Cache the PDF-ready chairman approval stamp raster for single and bulk exports."""
    _svg_path, png_path, _svg_bytes = _chairman_approval_stamp_assets()
    try:
        return png_path.read_bytes()
    except OSError:
        logger.warning("The bundled chairman approval stamp PNG could not be read.", exc_info=True)
        return None



def _report_card_assets_dir():
    return (
        Path(__file__).resolve().parents[1]
        / "academics"
        / "static"
        / "academics"
    )


def _read_bundled_report_asset(filename):
    path = _report_card_assets_dir() / filename
    try:
        return path.read_bytes()
    except OSError:
        logger.warning("Bundled report-card asset %s could not be read.", filename, exc_info=True)
        return None


@lru_cache(maxsize=1)
def _report_card_school_logo_bytes():
    """Use the transparent school crest supplied as school_nobg.png."""
    return _read_bundled_report_asset("almiic-report-card-logo.png")


@lru_cache(maxsize=1)
def _report_card_principal_stamp_bytes():
    """Use the supplied blue general stamp for the principal's approval."""
    return _prepare_report_stamp(
        _read_bundled_report_asset("almiic-general-stamp.png"),
        rotation_degrees=-3,
        opacity=0.90,
    )


@lru_cache(maxsize=1)
def _report_card_exam_stamp_bytes():
    """Use the supplied red exam committee stamp for the chairman's approval."""
    return _prepare_report_stamp(
        _read_bundled_report_asset("almiic-exam-stamp.png"),
        rotation_degrees=2,
        opacity=0.90,
    )


@lru_cache(maxsize=2)
def _prepare_report_stamp(source_bytes, rotation_degrees=0, opacity=1.0):
    if not source_bytes:
        return None
    try:
        from PIL import Image
        image = Image.open(io.BytesIO(source_bytes)).convert("RGBA")
        resampling = getattr(Image, "Resampling", Image)
        image = image.rotate(
            rotation_degrees,
            resample=getattr(resampling, "BICUBIC"),
            expand=True,
            fillcolor=(255, 255, 255, 0),
        )
        alpha = image.getchannel("A")
        alpha = alpha.point(lambda value: max(0, min(255, int(value * opacity))))
        image.putalpha(alpha)
        output = io.BytesIO()
        image.save(output, format="PNG", optimize=True)
        return output.getvalue()
    except Exception:
        logger.warning("A supplied report-card stamp could not be prepared; using its original image.", exc_info=True)
        return source_bytes


@lru_cache(maxsize=1)
def _report_card_watermark_bytes():
    """Create a low-contrast monochrome watermark from the school's supplied crest."""
    source_bytes = _report_card_school_logo_bytes()
    if not source_bytes:
        return None
    try:
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(source_bytes)) as source:
            original = source.convert("RGBA")
            original_alpha = original.getchannel("A")
            grayscale = ImageOps.grayscale(original.convert("RGB"))
            watermark = ImageOps.colorize(
                grayscale,
                black="#8FA0B2",
                white="#FFFFFF",
            ).convert("RGBA")
        # Preserve the crest's transparent background and reduce only the
        # visible logo pixels to a faint watermark opacity.
        watermark.putalpha(original_alpha.point(lambda value: value * 12 // 255))
        output = io.BytesIO()
        watermark.save(output, format="PNG", optimize=True)
        return output.getvalue()
    except Exception:
        logger.warning("The school-logo report-card watermark could not be prepared.", exc_info=True)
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


def _format_report_mark(value):
    """Format component marks compactly for narrow report-card columns."""
    if value in (None, ""):
        return "—"
    try:
        return format(Decimal(str(value)).normalize(), "f")
    except Exception:
        return str(value)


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
    # Keep the age and issue-date presentation stable for a published result.
    # Unpublished previews continue to use the current local date.
    report_date = summary.published_at.date() if summary.published_at else timezone.localdate()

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
            "component_id": str(component.id),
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

    assessment_components_payload = [
        {
            "id": str(component.id),
            "code": component.code,
            "name": component.name,
            "category": component.category,
            "maximum_score": _format_report_mark(component.maximum_score),
            "weight_percentage": _format_report_mark(component.weight_percentage),
        }
        for component in active_components
    ]

    subjects_payload = []
    for result in subject_results:
        components = breakdown_map.get(result.subject_id, [])
        components_by_id = {item["component_id"]: item for item in components}
        component_scores = []
        for component in active_components:
            score_item = components_by_id.get(str(component.id))
            if not score_item:
                display_value = "—"
            elif score_item["is_absent"]:
                display_value = "ABS"
            elif score_item["is_exempted"]:
                display_value = "EXM"
            elif score_item["raw_score"] is None:
                display_value = "—"
            else:
                # Result sheets display the student's obtained mark only.
                # The component maximum remains available in the column header
                # and in the payload for context; it is not repeated per student.
                display_value = _format_report_mark(score_item["raw_score"])
            component_scores.append({
                "component_id": str(component.id),
                "value": display_value,
                "raw_score": score_item["raw_score"] if score_item else None,
                "max_score": score_item["max_score"] if score_item else str(component.maximum_score),
                "is_absent": bool(score_item and score_item["is_absent"]),
                "is_exempted": bool(score_item and score_item["is_exempted"]),
            })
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
            "component_scores": component_scores,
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

    _chairman_stamp_svg_path, _chairman_stamp_png_path, chairman_stamp_svg_bytes = _chairman_approval_stamp_assets()
    chairman_stamp_data_url = (
        "data:image/svg+xml;base64," + base64.b64encode(chairman_stamp_svg_bytes).decode("ascii")
        if chairman_stamp_svg_bytes else None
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
            "chairman_approval_stamp_url": chairman_stamp_data_url,
        },
        "student_info": {
            "student_id": str(student.id),
            "admission_number": student.user.login_id,
            "full_name": f"{student.last_name}, {student.first_name} {student.middle_name or ''}".strip(),
            "gender": student.get_gender_display() if hasattr(student, "get_gender_display") else student.gender,
            # Keep the student record unchanged; the report-card privacy policy
            # intentionally displays NIL for every student's date of birth.
            "date_of_birth": "NIL",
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
        "assessment_components": assessment_components_payload,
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
            "school_logo": _report_card_school_logo_bytes() or _field_source(settings_obj.logo),
            "school_logo_watermark": _report_card_watermark_bytes(),
            "student_photo": _field_source(student.passport_photograph),
            "principal_signature": _field_source(settings_obj.principal_signature),
            "chairman_signature": _field_source(settings_obj.examination_committee_chairman_signature),
            "principal_stamp": _report_card_principal_stamp_bytes() or _principal_stamp_png_bytes(),
            "chairman_approval_stamp": _report_card_exam_stamp_bytes() or _chairman_approval_stamp_png_bytes(),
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
    """Render the Al-MIIC one-page A4 academic report template.

    The report payload, calculation rules, media sources and export contract are
    unchanged. This function controls presentation only.
    """
    import re

    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.lib.utils import ImageReader
        from reportlab.platypus import Image as RLImage, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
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
    subjects = report_data.get("subjects", []) or []
    affective_items = report_data.get("affective_assessment", []) or []
    psychomotor_items = report_data.get("psychomotor_assessment", []) or []

    is_black_white = str(color_mode or "colour").strip().lower().replace("-", "_") in {
        "black_white", "bw", "monochrome", "grayscale", "greyscale",
    }

    navy = colors.HexColor("#102B50")
    green = colors.HexColor("#08785F")
    gold = colors.HexColor("#C7A34A")
    ink = colors.HexColor("#17263A")
    muted = colors.HexColor("#657286")
    line = colors.HexColor("#D7DEE7")
    pale = colors.HexColor("#F3F6F9")
    pale_green = colors.HexColor("#EDF5F2")
    white = colors.white
    if is_black_white:
        navy = green = gold = ink = colors.black
        muted = colors.HexColor("#444444")
        line = colors.HexColor("#888888")
        pale = pale_green = colors.HexColor("#EEEEEE")

    page_width, page_height = A4
    margin = 5.5 * mm
    usable_width = page_width - 2 * margin
    styles = getSampleStyleSheet()

    def style(name, parent="Normal", **kwargs):
        return ParagraphStyle(name, parent=styles[parent], **kwargs)

    school_name_style = style("MIICNewSchool", "Title", fontName="Times-Bold", fontSize=14.2, leading=15.2, textColor=navy, alignment=0, spaceAfter=0)
    motto_style = style("MIICNewMotto", fontName="Helvetica-Bold", fontSize=5.1, leading=5.8, textColor=green, tracking=1.0)
    contact_style = style("MIICNewContact", fontName="Helvetica", fontSize=5.5, leading=6.2, textColor=muted)
    meta_label_style = style("MIICNewMetaLabel", fontName="Helvetica-Bold", fontSize=5.4, leading=6, textColor=green, alignment=2)
    meta_value_style = style("MIICNewMetaValue", fontName="Times-Bold", fontSize=10, leading=11, textColor=navy, alignment=2)
    meta_term_style = style("MIICNewMetaTerm", fontName="Helvetica", fontSize=5.8, leading=6.4, textColor=muted, alignment=2)
    banner_kicker_style = style("MIICNewBannerKick", fontName="Helvetica-Bold", fontSize=5.2, leading=5.8, textColor=colors.HexColor("#D6E2EF"), tracking=1.0)
    banner_title_style = style("MIICNewBannerTitle", fontName="Times-Bold", fontSize=12.5, leading=13.4, textColor=white)
    banner_term_style = style("MIICNewBannerTerm", fontName="Helvetica-Bold", fontSize=7.1, leading=8, textColor=white, alignment=2)
    section_style = style("MIICNewSection", fontName="Helvetica-Bold", fontSize=6.8, leading=7.4, textColor=navy)
    label_style = style("MIICNewLabel", fontName="Helvetica-Bold", fontSize=4.8, leading=5.2, textColor=muted)
    value_style = style("MIICNewValue", fontName="Helvetica-Bold", fontSize=6.3, leading=7.1, textColor=ink)
    small_style = style("MIICNewSmall", fontName="Helvetica", fontSize=5.2, leading=5.8, textColor=muted)
    summary_label_style = style("MIICNewSummaryLabel", fontName="Helvetica-Bold", fontSize=4.5, leading=5.1, textColor=muted, alignment=1)
    summary_value_style = style("MIICNewSummaryValue", fontName="Times-Bold", fontSize=9.0, leading=9.6, textColor=navy, alignment=1)
    summary_average_label_style = style("MIICNewSummaryAverageLabel", fontName="Helvetica-Bold", fontSize=4.6, leading=5.2, textColor=white, alignment=1)
    summary_average_value_style = style("MIICNewSummaryAverageValue", fontName="Times-Bold", fontSize=10.5, leading=11.2, textColor=gold, alignment=1)
    table_header_style = style("MIICNewTableHeader", fontName="Helvetica-Bold", fontSize=4.8, leading=5.2, textColor=white, alignment=1)
    trait_style = style("MIICNewTrait", fontName="Helvetica", fontSize=5.3, leading=5.8, textColor=ink)
    trait_header_style = style("MIICNewTraitHead", fontName="Helvetica-Bold", fontSize=4.8, leading=5.2, textColor=white)
    comment_style = style("MIICNewComment", fontName="Helvetica", fontSize=5.8, leading=6.8, textColor=ink)
    signature_name_style = style("MIICNewSignName", fontName="Helvetica-Bold", fontSize=5.8, leading=6.2, textColor=ink)
    signature_role_style = style("MIICNewSignRole", fontName="Helvetica-Bold", fontSize=4.8, leading=5.2, textColor=muted)
    warning_style = style("MIICNewWarning", fontName="Helvetica-Bold", fontSize=4.8, leading=5.4, textColor=colors.HexColor("#8A1C1C"), backColor=colors.HexColor("#FFF0F0"), borderPadding=2)

    def P(value, para_style=value_style, fallback="—"):
        text = value if value not in (None, "") else fallback
        return Paragraph(escape(str(text)), para_style)

    def ordinal(value):
        if not value:
            return "—"
        value = int(value)
        suffix = "th" if 11 <= value % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(value % 10, "th")
        return f"{value}{suffix}"

    def display_date(value):
        if not value:
            return "—"
        try:
            from datetime import datetime
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return parsed.strftime("%d %b %Y")
        except (TypeError, ValueError):
            return str(value)

    def image_or_placeholder(source, width, height, label, monochrome=False):
        image_bytes = _read_media_bytes(source)
        if image_bytes:
            try:
                if monochrome:
                    try:
                        from PIL import Image as PILImage
                        converted = io.BytesIO()
                        with PILImage.open(io.BytesIO(image_bytes)) as opened:
                            rgba = opened.convert("RGBA")
                            alpha = rgba.getchannel("A")
                            gray = rgba.convert("L").convert("RGBA")
                            gray.putalpha(alpha)
                            gray.save(converted, format="PNG")
                        converted.seek(0)
                        image_buffer = converted
                    except Exception:
                        image_buffer = io.BytesIO(image_bytes)
                else:
                    image_buffer = io.BytesIO(image_bytes)
                img = RLImage(image_buffer, width=width, height=height, kind="proportional")
                img._miic_buffer = image_buffer
                img.hAlign = "CENTER"
                return img
            except Exception:
                logger.warning("A report-card image could not be decoded; using a placeholder.", exc_info=True)
        placeholder = Table([[Paragraph(escape(label).replace("\n", "<br/>"), small_style)]], colWidths=[width], rowHeights=[height])
        placeholder.setStyle(TableStyle([
            ("BOX", (0, 0), (-1, -1), .45, line), ("BACKGROUND", (0, 0), (-1, -1), pale),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))
        return placeholder

    def section_bar(number, label):
        bar = Table([[Paragraph(f"<b>{escape(str(number))}</b>", style(f"MIICCircle{number}", fontName="Helvetica-Bold", fontSize=5.2, leading=6, textColor=white, alignment=1)), Paragraph(escape(label.upper()), section_style)]], colWidths=[7 * mm, usable_width - 7 * mm])
        bar.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (0, 0), green), ("BACKGROUND", (1, 0), (1, 0), white),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 1),
            ("RIGHTPADDING", (0, 0), (-1, -1), 1), ("TOPPADDING", (0, 0), (-1, -1), 1.2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 1.2), ("LINEBELOW", (0, 0), (-1, -1), .35, line),
        ]))
        return bar

    def draw_page(canvas, doc):
        canvas.saveState()
        canvas.setFillColor(white)
        canvas.rect(0, 0, page_width, page_height, fill=1, stroke=0)

        # Use the approved school crest as a subtle, monochrome watermark.
        # This is drawn before report content and never obscures marks or text.
        watermark_bytes = media_files.get("school_logo_watermark") or _report_card_watermark_bytes()
        if watermark_bytes:
            try:
                watermark_reader = ImageReader(io.BytesIO(watermark_bytes))
                logo_width, logo_height = watermark_reader.getSize()
                watermark_box = 155 * mm
                scale = min(watermark_box / max(logo_width, 1), watermark_box / max(logo_height, 1))
                watermark_width = logo_width * scale
                watermark_height = logo_height * scale
                canvas.saveState()
                try:
                    canvas.drawImage(
                        watermark_reader,
                        (page_width - watermark_width) / 2,
                        (page_height - watermark_height) / 2,
                        width=watermark_width,
                        height=watermark_height,
                        preserveAspectRatio=True,
                        mask="auto",
                    )
                finally:
                    canvas.restoreState()
            except Exception:
                logger.warning("Unable to draw the supplied school-logo watermark.", exc_info=True)

        canvas.setFillColor(navy)
        canvas.rect(0, page_height - 2.1 * mm, page_width * .62, 2.1 * mm, fill=1, stroke=0)
        canvas.setFillColor(green)
        canvas.rect(page_width * .62, page_height - 2.1 * mm, page_width * .24, 2.1 * mm, fill=1, stroke=0)
        canvas.setFillColor(gold)
        canvas.rect(page_width * .86, page_height - 2.1 * mm, page_width * .14, 2.1 * mm, fill=1, stroke=0)
        canvas.setStrokeColor(line)
        canvas.setLineWidth(.35)
        canvas.line(margin, 4 * mm, page_width - margin, 4 * mm)
        canvas.setFont("Helvetica", 4.7)
        canvas.setFillColor(muted)
        canvas.drawString(margin, 2.2 * mm, str(school.get("school_name") or ""))
        canvas.drawCentredString(page_width / 2, 2.2 * mm, f"Next Term Resumption: {display_date(academic.get('next_term_resumption_date'))}")
        canvas.drawRightString(page_width - margin, 2.2 * mm, "OFFICIAL ACADEMIC REPORT")
        canvas.restoreState()

    # 1. School identity and official session meta.
    logo = image_or_placeholder(media_files.get("school_logo"), 22 * mm, 22 * mm, "SCHOOL\nLOGO", is_black_white)
    contacts = [school.get("school_address") or ""]
    if school.get("school_phone"):
        contacts.append(f"Tel: {school.get('school_phone')}")
    if school.get("school_email"):
        contacts.append(f"Email: {school.get('school_email')}")
    identity = Table([
        [Paragraph("KNOWLEDGE · CHARACTER · SERVICE", motto_style)],
        [Paragraph(escape(str(school.get("school_name") or "AL-MAWRID ISLAMIC INTERNATIONAL COLLEGE").upper()), school_name_style)],
        [Paragraph(escape("  •  ".join(value for value in contacts if value)), contact_style)],
    ], colWidths=[usable_width - 22 * mm - 35 * mm])
    identity.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2), ("TOPPADDING", (0, 0), (-1, -1), .5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), .5),
    ]))
    meta = Table([
        [Paragraph("OFFICIAL REPORT", meta_label_style)],
        [Paragraph(escape(str(academic.get("session") or "—")), meta_value_style)],
        [Paragraph(escape(str(academic.get("term") or "—")), meta_term_style)],
    ], colWidths=[35 * mm])
    header = Table([[logo, identity, meta]], colWidths=[22 * mm, usable_width - 22 * mm - 35 * mm, 35 * mm])
    header.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LINEBELOW", (0, 0), (-1, -1), .7, line),
        ("LINEBEFORE", (2, 0), (2, 0), .5, line), ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2), ("TOPPADDING", (0, 0), (-1, -1), 1.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
    ]))

    exam_title = academic.get("exam_title") or f"{academic.get('session', '')} {academic.get('term', '')} EXAMINATION"
    banner = Table([[
        [Paragraph("STUDENT ASSESSMENT RECORD", banner_kicker_style), Paragraph("STUDENT ACADEMIC REPORT", banner_title_style)],
        [Paragraph("TERM", meta_term_style), Paragraph(escape(str(academic.get("term") or "—")), banner_term_style)],
    ]], colWidths=[usable_width - 31 * mm, 31 * mm])
    banner.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), navy), ("LINEBEFORE", (0, 0), (0, 0), 3, green),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("ALIGN", (1, 0), (1, 0), "RIGHT"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 2.1), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.1),
    ]))

    # 2. Student profile, attendance and passport area.
    photo = image_or_placeholder(media_files.get("student_photo"), 20 * mm, 24 * mm, "PASSPORT\nPHOTO", is_black_white)
    info_label = style("MIICInfoLabel", fontName="Helvetica-Bold", fontSize=4.45, leading=4.9, textColor=muted)
    info_value = style("MIICInfoValue", fontName="Helvetica-Bold", fontSize=5.8, leading=6.4, textColor=ink)
    def field(label, value):
        return [Paragraph(escape(label.upper()), info_label), Paragraph(escape(str(value if value not in (None, "") else "—")), info_value)]
    data_rows = [
        [field("Student's full name", student.get("full_name")), field("Admission number", student.get("admission_number"))],
        [field("Class", academic.get("class")), field("Class arm", academic.get("class_arm"))],
        [field("Gender", student.get("gender")), field("Date of birth", student.get("date_of_birth"))],
        [field("Academic session", academic.get("session")), field("Class teacher", academic.get("class_teacher"))],
    ]
    info_cells = []
    for row in data_rows:
        info_cells.append([row[0][0], row[0][1], row[1][0], row[1][1]])
    info = Table(info_cells, colWidths=[24 * mm, 54 * mm, 22 * mm, 52 * mm], rowHeights=[5.7 * mm] * 4)
    info.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, -1), pale), ("BACKGROUND", (2, 0), (2, -1), pale),
        ("BOX", (0, 0), (-1, -1), .4, line), ("INNERGRID", (0, 0), (-1, -1), .25, line),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 2.2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2.2), ("TOPPADDING", (0, 0), (-1, -1), .6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), .6),
    ]))
    attendance_rows = []
    for label, value in [
        ("School Days", attendance.get("total_school_days")),
        ("Days Present", attendance.get("days_present")),
        ("Days Absent", attendance.get("days_absent")),
    ]:
        attendance_rows.append([P(label, label_style), P(value, value_style)])
    attendance_table = Table(attendance_rows, colWidths=[18 * mm, 9 * mm], rowHeights=[7.6 * mm] * 3)
    attendance_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), pale), ("BOX", (0, 0), (-1, -1), .4, line),
        ("INNERGRID", (0, 0), (-1, -1), .25, line), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"), ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2), ("TOPPADDING", (0, 0), (-1, -1), .5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), .5),
    ]))
    student_panel = Table([[info, attendance_table, photo]], colWidths=[152 * mm, 27 * mm, 20 * mm])
    student_panel.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 1), ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))

    # 3. Subject table: render every configured assessment component separately.
    # Component cells show the raw marks obtained; the final mark is the weighted
    # result calculated by the examination engine.
    subject_count = len(subjects)
    rendered_count = max(subject_count, 1)
    row_height_mm = min(4.1, max(2.2, 62.0 / rendered_count))
    row_height = row_height_mm * mm
    row_font = min(5.8, max(4.0, row_height_mm * 1.35))
    row_style = style("MIICSubjectRow", fontName="Helvetica", fontSize=row_font, leading=row_font + .45, textColor=ink)
    row_bold = style("MIICSubjectBold", fontName="Helvetica-Bold", fontSize=row_font, leading=row_font + .45, textColor=navy)
    component_header_style = style("MIICComponentHeader", fontName="Helvetica-Bold", fontSize=4.15, leading=4.55, textColor=white, alignment=1)
    assessment_components = report_data.get("assessment_components") or []
    if assessment_components:
        component_headers = [
            Paragraph(
                f'{escape(str(component.get("name") or component.get("code") or "Assessment"))}'
                f'<br/><font size="3.6">{escape(str(component.get("weight_percentage") or "0"))}% · Max {escape(str(component.get("maximum_score") or "—"))}</font>',
                component_header_style,
            )
            for component in assessment_components
        ]
    else:
        # Backward compatibility for report payloads generated before dynamic
        # assessment components were added.
        component_headers = [Paragraph("C.A", component_header_style), Paragraph("EXAM", component_header_style)]

    subject_headers = ["S/N", "SUBJECT"] + component_headers + [
        "MARK<br/>OBTAINED", "MIN<br/>MARK", "MAX<br/>MARK", "POSITION", "GRADE", "REMARK"
    ]
    rows = [[Paragraph(item, table_header_style) if isinstance(item, str) else item for item in subject_headers]]
    source_rows = subjects or [{}]
    component_count = len(component_headers)
    for index, subject_row in enumerate(source_rows):
        if assessment_components:
            component_values = [
                P((subject_row.get("component_scores") or [])[component_index].get("value"), row_style)
                if component_index < len(subject_row.get("component_scores") or []) else P("—", row_style)
                for component_index in range(component_count)
            ]
        else:
            component_values = [P(subject_row.get("ca_score"), row_style), P(subject_row.get("exam_score"), row_style)]
        rows.append([
            P(index + 1 if subject_count else "—", row_style),
            P((subject_row.get("subject_name") or "No subject results available") + (" *" if subject_row.get("exemption_adjusted") else ""), row_style),
            *component_values,
            P(subject_row.get("total_score"), row_bold), P(subject_row.get("min_score"), row_style),
            P(subject_row.get("max_score"), row_style), P(ordinal(subject_row.get("subject_position")), row_style),
            P(subject_row.get("grade"), row_bold), P(subject_row.get("teacher_remark") or subject_row.get("remark"), row_style),
        ])

    # Keep the A4 portrait layout legible as component columns are added. The
    # component columns share the available width; the remark column retains a
    # minimum width for readable teacher remarks.
    component_width_mm = min(24.0, max(12.0, (usable_width / mm - 112.0) / max(component_count, 1)))
    fixed_widths_mm = [6.0, 34.0] + [component_width_mm] * component_count + [12.0, 9.0, 9.0, 9.0, 8.0]
    remark_width_mm = max(18.0, usable_width / mm - sum(fixed_widths_mm))
    widths_mm = fixed_widths_mm + [remark_width_mm]
    # Correct any floating-point rounding so the table exactly matches the page.
    widths_mm[-1] += usable_width / mm - sum(widths_mm)
    subject_table = Table(rows, colWidths=[value * mm for value in widths_mm], rowHeights=[6.5 * mm] + [row_height] * rendered_count, repeatRows=1, splitByRow=0)
    total_column = 2 + component_count
    last_column = len(subject_headers) - 1
    subject_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), navy), ("LINEBELOW", (0, 0), (-1, 0), .8, green),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [white, pale]), ("BOX", (0, 0), (-1, -1), .4, line),
        ("INNERGRID", (0, 0), (-1, -1), .25, line), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (0, -1), "CENTER"), ("ALIGN", (2, 1), (total_column - 1, -1), "CENTER"),
        ("ALIGN", (total_column, 1), (last_column - 1, -1), "CENTER"),
        ("ALIGN", (last_column, 1), (last_column, -1), "LEFT"), ("LEFTPADDING", (0, 0), (-1, -1), 1.2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 1.2), ("TOPPADDING", (0, 0), (-1, -1), .25),
        ("BOTTOMPADDING", (0, 0), (-1, -1), .25),
    ]))

    # Summary strip uses only existing payload values and the configured 100-point subject total.
    total_possible = subject_count * 100
    class_position = ordinal(performance.get("class_position"))
    total_class = performance.get("total_students_in_class")
    position_text = f"{class_position} of {total_class}" if performance.get("class_position") and total_class else (
        f"Arm {ordinal(performance.get('arm_position'))}" if performance.get("arm_position") else "—"
    )
    summary_items = [
        ("TOTAL MARKS OBTAINED", performance.get("total_score")),
        ("MAXIMUM POSSIBLE TOTAL", f"{total_possible:,}"),
        ("OVERALL AVERAGE", f"{performance.get('average_score', '—')}%"),
        ("OVERALL GRADE", performance.get("overall_grade") or "—"),
        ("OVERALL CLASS POSITION", position_text),
        ("SUBJECTS OFFERED", performance.get("subjects_offered")),
    ]
    summary_cells = []
    summary_width = usable_width / len(summary_items)
    for index, (label, value) in enumerate(summary_items):
        is_average = index == 2
        label_style = summary_average_label_style if is_average else summary_label_style
        value_style = summary_average_value_style if is_average else summary_value_style
        accent = gold if is_average else navy
        cell = Table([[P(label, label_style)], [P(value, value_style)]], colWidths=[summary_width])
        cell.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), navy if is_average else pale),
            ("BOX", (0, 0), (-1, -1), .45, gold if is_average else line),
            ("LINEABOVE", (0, 0), (-1, 0), 1.3, accent),
            ("TOPPADDING", (0, 0), (-1, -1), 1.2), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.2),
            ("LEFTPADDING", (0, 0), (-1, -1), 1), ("RIGHTPADDING", (0, 0), (-1, -1), 1),
        ]))
        summary_cells.append(cell)
    summary_table = Table([summary_cells], colWidths=[summary_width] * len(summary_cells))
    summary_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), .5),
        ("RIGHTPADDING", (0, 0), (-1, -1), .5), ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))

    def trait_table(title_text, items, width):
        rows = [[Paragraph("S/N", trait_header_style), Paragraph(escape(title_text.upper()), trait_header_style), Paragraph("RATING", trait_header_style)]]
        for index, item in enumerate(items):
            rows.append([P(index + 1, trait_style), P(item.get("trait"), trait_style), P(item.get("rating"), trait_style)])
        table = Table(rows, colWidths=[7 * mm, width - 22 * mm, 15 * mm], rowHeights=[4.8 * mm] + [3.0 * mm] * len(items))
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), navy), ("ROWBACKGROUNDS", (0, 1), (-1, -1), [white, pale]),
            ("BOX", (0, 0), (-1, -1), .35, line), ("INNERGRID", (0, 0), (-1, -1), .25, line),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("ALIGN", (0, 0), (0, -1), "CENTER"),
            ("ALIGN", (2, 0), (2, -1), "CENTER"), ("LEFTPADDING", (0, 0), (-1, -1), 1.8),
            ("RIGHTPADDING", (0, 0), (-1, -1), 1.8), ("TOPPADDING", (0, 0), (-1, -1), .2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), .2),
        ]))
        return table

    half = usable_width / 2
    affective = trait_table("Behavioural Trait", affective_items, half - 1.2 * mm)
    psychomotor = trait_table("Behavioural Trait", psychomotor_items, half - 1.2 * mm)
    affective_panel = Table([[Paragraph("03  AFFECTIVE ASSESSMENT", section_style)], [Paragraph("Personal conduct and social development", small_style)], [affective]], colWidths=[half - 1.2 * mm])
    psychomotor_panel = Table([[Paragraph("04  PSYCHOMOTOR ASSESSMENT", section_style)], [Paragraph("Practical, creative and physical development", small_style)], [psychomotor], [Paragraph("<b>RATING SCALE</b> &nbsp; 1 Poor &nbsp;  2 Fair &nbsp;  3 Good &nbsp;  4 Very Good &nbsp;  5 Excellent", style("MIICRatingLegend", fontName="Helvetica", fontSize=4.3, leading=4.8, textColor=green, backColor=pale_green, alignment=1))]], colWidths=[half - 1.2 * mm])
    assessments = Table([[affective_panel, psychomotor_panel]], colWidths=[half, half])
    assessments.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), .7),
        ("RIGHTPADDING", (0, 0), (-1, -1), .7), ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))

    teacher_remarks = remarks.get("teacher_remarks") or ""
    teacher_remark_box = Table([
        [Paragraph("CLASS TEACHER'S REMARK", style("MIICRemarkTitle", fontName="Helvetica-Bold", fontSize=5.7, leading=6.2, textColor=white))],
        [Paragraph(escape(teacher_remarks) if teacher_remarks else " ", comment_style)],
    ], colWidths=[usable_width], rowHeights=[4.8 * mm, 10 * mm])
    teacher_remark_box.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), navy), ("BACKGROUND", (0, 1), (-1, 1), pale),
        ("BOX", (0, 0), (-1, -1), .4, line), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), .7), ("BOTTOMPADDING", (0, 0), (-1, -1), .7),
    ]))
    teacher_meta = Table([[
        P("CLASS TEACHER'S NAME", label_style), P(academic.get("class_teacher"), value_style),
        P("SIGNATURE", label_style), P("________________________________", small_style),
        P("DATE", label_style), P(display_date(academic.get("report_date")), value_style),
    ]], colWidths=[23 * mm, 42 * mm, 15 * mm, 45 * mm, 10 * mm, usable_width - 135 * mm])
    teacher_meta.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), white), ("BOX", (0, 0), (-1, -1), .35, line),
        ("INNERGRID", (0, 0), (-1, -1), .25, line), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2), ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 1.1), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.1),
    ]))

    # Official approval panels. Both approval seals are bundled template assets
    # recreated from the school's supplied report-card reference.
    approval_width = usable_width / 2 - 1 * mm
    signature_style = style("MIICApprovalName", fontName="Helvetica-Bold", fontSize=5.6, leading=6, textColor=ink)
    principal_stamp_size = 18 * mm
    chairman_stamp_size = 19 * mm

    def approval_signature(
        role, name, source, width, stamp_source=None, stamp_label="APPROVAL STAMP",
        stamp_size=22 * mm,
    ):
        signature_image = image_or_placeholder(source, 35 * mm, 6 * mm, "SIGNATURE", is_black_white) if source else Table([[""]], colWidths=[35 * mm], rowHeights=[6 * mm])
        if not source:
            signature_image.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, -1), .5, muted)]))
        text_width = width - stamp_size - 2 * mm if stamp_source else width
        sign_text = Table([
            [signature_image], [P(name, signature_style, fallback=" ")],
            [P(role.upper(), signature_role_style)],
        ], colWidths=[text_width])
        sign_text.setStyle(TableStyle([
            ("ALIGN", (0, 0), (-1, -1), "LEFT"), ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
            ("LEFTPADDING", (0, 0), (-1, -1), 2), ("RIGHTPADDING", (0, 0), (-1, -1), 2),
            ("TOPPADDING", (0, 0), (-1, -1), .25), ("BOTTOMPADDING", (0, 0), (-1, -1), .25),
        ]))
        if stamp_source:
            seal = image_or_placeholder(stamp_source, stamp_size, stamp_size, stamp_label, is_black_white)
            inner = Table([[sign_text, seal]], colWidths=[text_width, stamp_size])
            inner.setStyle(TableStyle([
                ("VALIGN", (0, 0), (-1, -1), "BOTTOM"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]))
            return inner
        return sign_text

    principal_inner = approval_signature(
        "PRINCIPAL", school.get("principal_name"), media_files.get("principal_signature"),
        approval_width - 4 * mm, stamp_source=media_files.get("principal_stamp"),
        stamp_label="OFFICIAL PRINCIPAL SEAL", stamp_size=principal_stamp_size,
    )
    chairman_inner = approval_signature(
        "CHAIRMAN, EXAMINATION COMMITTEE", school.get("chairman_name"),
        media_files.get("chairman_signature"), approval_width - 4 * mm,
        stamp_source=media_files.get("chairman_approval_stamp"),
        stamp_label="CHAIRMAN APPROVED EXAMINATION COMMITTEE",
        stamp_size=chairman_stamp_size,
    )
    def approval_card(kicker, number, inner, accent):
        heading = Table([[P(kicker, style(f"MIICApprovalKicker{number}", fontName="Helvetica-Bold", fontSize=4.9, leading=5.4, textColor=white)), Paragraph(number, style(f"MIICApprovalNum{number}", fontName="Times-Bold", fontSize=11, leading=11, textColor=colors.HexColor("#DCE8F2"), alignment=2))]], colWidths=[approval_width - 8 * mm, 8 * mm])
        heading.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), accent), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 2), ("RIGHTPADDING", (0, 0), (-1, -1), 2),
            ("TOPPADDING", (0, 0), (-1, -1), 1.2), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.2),
        ]))
        card = Table([[heading], [inner]], colWidths=[approval_width], rowHeights=[5.5 * mm, 22.5 * mm])
        card.setStyle(TableStyle([
            ("BACKGROUND", (0, 1), (-1, -1), white),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 1),
            ("RIGHTPADDING", (0, 0), (-1, -1), 1), ("TOPPADDING", (0, 0), (-1, -1), .25),
            ("BOTTOMPADDING", (0, 0), (-1, -1), .25),
        ]))
        return card
    principal_card = approval_card("REVIEWED & ENDORSED BY · PRINCIPAL", "01", principal_inner, navy)
    chairman_card = approval_card("CERTIFIED & APPROVED BY · EXAMINATION COMMITTEE", "02", chairman_inner, green)
    approval_cards = Table([[principal_card, chairman_card]], colWidths=[approval_width, approval_width])
    approval_cards.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), .5),
        ("RIGHTPADDING", (0, 0), (-1, -1), .5), ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))

    issued = display_date(remarks.get("published_at") or academic.get("report_date"))
    verification_meta = Table([
        [P("DATE ISSUED", label_style), P(issued, value_style)],
        [P("STATUS", label_style), P(remarks.get("status") or "—", value_style)],
    ], colWidths=[14 * mm, 18 * mm])
    verification_data = report_data.get("verification") or {}
    verification_qr_bytes = media_files.get("verification_qr")
    if verification_qr_bytes:
        verification_visual = RLImage(
            io.BytesIO(verification_qr_bytes),
            width=24 * mm,
            height=24 * mm,
            kind="proportional",
        )
        verification_visual.hAlign = "CENTER"
        verification_visual_width = 26 * mm
    else:
        verification_visual = Paragraph("<b>✓</b>", style("MIICVerifyIcon", fontName="Helvetica-Bold", fontSize=10, leading=10, textColor=white, alignment=1))
        verification_visual_width = 8 * mm
    verification_copy = [
        P("SCAN TO VERIFY · OFFICIAL ACADEMIC RECORD" if verification_qr_bytes else "ACADEMIC RECORD VERIFICATION", style("MIICVerifyTitle", fontName="Helvetica-Bold", fontSize=5.1, leading=5.7, textColor=navy)),
        P("This published result can be checked against the school's current official record.", small_style),
        P("If the QR code cannot be scanned, visit portal.almawrid.com.ng/verify-result and enter the serial number.", small_style),
    ]
    if verification_data.get("serial_number"):
        fingerprint_text = f" · FP: {verification_data['fingerprint_short']}" if verification_data.get("fingerprint_short") else ""
        verification_copy.append(P(f"SERIAL: {verification_data['serial_number']}{fingerprint_text}", style("MIICVerifySerial", fontName="Helvetica-Bold", fontSize=4.2, leading=4.6, textColor=green)))
    verification = Table([[
        verification_visual,
        verification_copy,
        verification_meta,
    ]], colWidths=[verification_visual_width, usable_width - verification_visual_width - 32 * mm, 32 * mm])
    verification.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FBF7E9") if not is_black_white else pale),
        ("BACKGROUND", (0, 0), (0, 0), gold), ("BOX", (0, 0), (-1, -1), .4, gold),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("ALIGN", (0, 0), (0, 0), "CENTER"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2), ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 1.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
    ]))

    warning = None
    if report_data.get("has_reconciliation_warning"):
        warning = Paragraph("RESULT RECONCILIATION WARNING: One or more subject breakdowns do not reconcile with saved result totals.", warning_style)
    exemption_note = None
    if report_data.get("has_exemption_adjustment"):
        exemption_note = Paragraph("* Approved assessment exemption; the remaining assessment contributions were proportionally adjusted.", small_style)

    blocks = [
        header, Spacer(1, 1.4 * mm), banner, Spacer(1, .8 * mm),
        section_bar("01", "Student Information"), student_panel,
        Spacer(1, 1.2 * mm), section_bar("02", "Academic Performance"),
        *([warning] if warning else []), *([exemption_note] if exemption_note else []),
        subject_table, summary_table,
        Spacer(1, 1.1 * mm), assessments,
        Spacer(1, 1.1 * mm), section_bar("05", "Class Teacher's Remark"),
        teacher_remark_box, teacher_meta,
        Spacer(1, 1.1 * mm), section_bar("06", "Official Approval"), approval_cards,
        Spacer(1, 1.2 * mm), verification,
    ]
    page_table = Table([[block] for block in blocks], colWidths=[usable_width], splitByRow=0)
    page_table.setStyle(TableStyle([
        ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), .45), ("BOTTOMPADDING", (0, 0), (-1, -1), .45),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))

    admission_no = re.sub(r"[^A-Za-z0-9_-]", "_", str(student.get("admission_number") or "student"))
    exam_label = re.sub(r"[^A-Za-z0-9_-]", "_", str(exam_title).replace(" ", "_")[:70])
    top_margin = 3.5 * mm
    bottom_margin = 7 * mm
    if target_canvas is not None:
        try:
            available_height = page_height - top_margin - bottom_margin
            _, content_height = page_table.wrapOn(target_canvas, usable_width, available_height)
            if content_height > available_height:
                raise ValueError(f"Report card requires {content_height / mm:.1f}mm but only {available_height / mm:.1f}mm is available.")
            draw_page(target_canvas, None)
            page_table.drawOn(target_canvas, margin, bottom_margin)
            target_canvas.showPage()
            return None
        except Exception as exc:
            raise RuntimeError(
                "The redesigned academic report could not fit on one A4 portrait page. "
                "All registered subjects are retained; shorten unusually long remarks or subject names and try again."
            ) from exc

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, rightMargin=margin, leftMargin=margin,
        topMargin=top_margin, bottomMargin=bottom_margin,
        title=f"{exam_title} - {student.get('full_name', admission_no)}",
        author=school.get("school_name") or "Al-Mawrid Islamic International College",
    )
    try:
        doc.build([page_table], onFirstPage=draw_page, onLaterPages=draw_page)
    except Exception as exc:
        raise RuntimeError(
            "The redesigned academic report could not fit on one A4 portrait page. "
            "All registered subjects are retained; shorten unusually long remarks or subject names and try again."
        ) from exc
    response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{admission_no}_{exam_label}_report_card.pdf"'
    response["X-Report-Card-Color-Mode"] = "black_white" if is_black_white else "colour"
    verification_data = report_data.get("verification") or {}
    if verification_data.get("serial_number"):
        response["X-Report-Card-Serial"] = verification_data["serial_number"]
    if verification_data.get("record_fingerprint"):
        response["X-Report-Card-Fingerprint"] = verification_data["record_fingerprint"]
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

