import io
import os
from datetime import date
from decimal import Decimal
from xml.sax.saxutils import escape

from django.http import HttpResponse
from django.utils import timezone
from django.db.models import Q

from apps.academics.models import AcademicTerm, SchoolSettings
from apps.staff.models import TeacherAssignment
from .models import GradingScale, StudentResult, StudentScore, StudentTermSummary


AFFECTIVE_TRAITS = (
    "Punctuality", "Neatness", "Honesty", "Cooperation",
    "Leadership", "Responsibility", "Attentiveness", "Respect",
)
PSYCHOMOTOR_TRAITS = (
    "Handwriting", "Sports", "Creativity", "Drawing",
    "Practical Skills", "Communication",
)


def _field_url(field):
    try:
        return field.url if field and field.name else None
    except (ValueError, OSError, NotImplementedError):
        return None


def _field_path(field):
    try:
        return field.path if field and field.name else None
    except (ValueError, OSError, NotImplementedError):
        return None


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
    base = TeacherAssignment.objects.filter(
        academic_session=enrollment.academic_session,
        class_obj=enrollment.class_obj,
        is_active=True,
    ).select_related("staff")
    assignment = None
    if enrollment.class_arm_id:
        assignment = base.filter(
            class_arm_id=enrollment.class_arm_id,
        ).filter(
            # Older assignments may use the explicit flag while newer ones
            # may identify the role through assignment_type.
            Q(is_class_teacher=True)
            | Q(assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER)
        ).first()
    if not assignment:
        assignment = base.filter(class_arm__isnull=True).filter(
            Q(is_class_teacher=True)
            | Q(assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER)
        ).first()
    if not assignment:
        return ""
    staff = assignment.staff
    return f"{staff.first_name} {staff.middle_name or ''} {staff.last_name}".strip()


def build_report_card_payload(summary: StudentTermSummary) -> dict:
    """Build the data contract shared by the report-card HTML and PDF templates."""
    settings_obj = SchoolSettings.load()
    enrollment = summary.student_enrollment
    student = enrollment.student
    term = summary.academic_term
    session = enrollment.academic_session
    report_date = timezone.localdate()

    subject_results = (
        StudentResult.objects.filter(student_enrollment=enrollment, academic_term=term)
        .select_related("subject")
        .order_by("subject__name")
    )
    raw_scores = (
        StudentScore.objects.filter(student_enrollment=enrollment, academic_term=term)
        .select_related("assessment_component")
        .order_by("assessment_component__display_order")
    )

    breakdown_map = {}
    for score in raw_scores:
        component = score.assessment_component
        breakdown_map.setdefault(score.subject_id, []).append({
            "component_code": component.code,
            "component_name": component.name,
            "category": component.category,
            "raw_score": str(score.score) if score.score is not None else None,
            "max_score": str(score.max_score_snapshot),
            "weighted_score": str(score.weighted_score),
            "is_absent": score.is_absent,
            "is_exempted": score.is_exempted,
        })

    subjects_payload = []
    for result in subject_results:
        components = breakdown_map.get(result.subject_id, [])
        ca_score = Decimal("0.00")
        project_score = Decimal("0.00")
        exam_score = Decimal("0.00")
        for component in components:
            if component["is_absent"] or component["is_exempted"]:
                continue
            weighted = Decimal(component["weighted_score"] or "0")
            category = component["category"]
            if category == "EXAMINATION":
                exam_score += weighted
            elif category == "PROJECT":
                project_score += weighted
            else:
                ca_score += weighted

        # Older records may not have component snapshots available. Retain their
        # stored CA and exam totals rather than displaying invented component data.
        if not components:
            ca_score = Decimal(result.ca_total or "0")
            exam_score = Decimal(result.exam_score or "0")

        subjects_payload.append({
            "subject_id": str(result.subject_id),
            "subject_name": result.subject.name,
            "subject_code": result.subject.code,
            "min_score": str(result.class_lowest) if result.class_lowest is not None else "",
            "max_score": str(result.class_highest) if result.class_highest is not None else "",
            "ca_score": str(ca_score.quantize(Decimal("0.01"))),
            "project_score": str(project_score.quantize(Decimal("0.01"))) if any(
                item["category"] == "PROJECT" for item in components
            ) else "",
            "exam_score": str(exam_score.quantize(Decimal("0.01"))),
            "total_score": str(result.total_score),
            "grade": result.grade or "",
            # The current result model stores the grading-scale remark at subject
            # level. It is shown in the teacher-remark column; no free-text
            # per-subject teacher comment model exists in this release.
            "teacher_remark": result.remark or "",
            "ca_total": str(result.ca_total),
            "remark": result.remark or "",
            "subject_position": result.subject_position,
            "class_highest": str(result.class_highest),
            "class_lowest": str(result.class_lowest),
            "class_average": str(result.class_average),
            "grade_point": str(result.grade_point),
            "components": components,
        })

    overall_scale = None
    try:
        score_value = Decimal(summary.average_score or "0")
        education_level = enrollment.class_obj.education_level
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
    except Exception:
        overall_scale = None

    next_date = _next_resumption_date(term)
    class_teacher = _class_teacher_name(enrollment)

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
            "class": enrollment.class_obj.name,
            "class_arm": enrollment.class_arm.name if enrollment.class_arm else "",
            "class_teacher": class_teacher,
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
        },
        "attendance": {
            "total_school_days": None,
            "days_present": None,
            "days_absent": None,
        },
        "affective_assessment": [
            {"trait": trait, "rating": ""} for trait in AFFECTIVE_TRAITS
        ],
        "psychomotor_assessment": [
            {"trait": trait, "rating": ""} for trait in PSYCHOMOTOR_TRAITS
        ],
        "subjects": subjects_payload,
        "remarks_and_approval": {
            "teacher_remarks": summary.teacher_remarks or "",
            "principal_remarks": summary.principal_remarks or "",
            "status": summary.status,
            "published_at": summary.published_at.isoformat() if summary.published_at else None,
        },
        # Private file paths are used only by the PDF renderer and are removed
        # before returning the public JSON report-card payload.
        "_media_paths": {
            "school_logo": _field_path(settings_obj.logo),
            "student_photo": _field_path(student.passport_photograph),
            "principal_signature": _field_path(settings_obj.principal_signature),
            "chairman_signature": _field_path(settings_obj.examination_committee_chairman_signature),
        },
    }


def _report_paragraph(value, style, fallback="—"):
    from reportlab.platypus import Paragraph
    return Paragraph(escape(str(value if value not in (None, "") else fallback)), style)


def generate_report_card_pdf_response(report_data: dict) -> HttpResponse:
    """Generate a single-page, A4 portrait report card using ReportLab Platypus."""
    import re

    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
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
    remarks = report_data["remarks_and_approval"]
    attendance = report_data["attendance"]
    paths = report_data.get("_media_paths", {})

    navy = colors.HexColor("#102A56")
    royal = colors.HexColor("#2458C6")
    teal = colors.HexColor("#0F9EAA")
    turquoise = colors.HexColor("#22C5C6")
    purple = colors.HexColor("#6654B8")
    gold = colors.HexColor("#D6A63A")
    ink = colors.HexColor("#1D2B45")
    muted = colors.HexColor("#60718A")
    pale_blue = colors.HexColor("#EFF5FC")
    pale_teal = colors.HexColor("#EAF8F7")
    pale_purple = colors.HexColor("#F2EFFB")
    border = colors.HexColor("#D9E2EF")
    white = colors.white

    page_width, page_height = A4
    margin = 5.5 * mm
    usable_width = page_width - 2 * margin

    styles = getSampleStyleSheet()
    school_style = ParagraphStyle(
        "MIICSchoolName", parent=styles["Title"], fontName="Helvetica-Bold",
        fontSize=13, leading=14, alignment=1, textColor=white, spaceAfter=1,
    )
    contact_style = ParagraphStyle(
        "MIICContact", parent=styles["Normal"], fontName="Helvetica",
        fontSize=6.1, leading=7.2, alignment=1, textColor=colors.HexColor("#E4ECFA"),
    )
    title_style = ParagraphStyle(
        "MIICReportTitle", parent=styles["Title"], fontName="Helvetica-Bold",
        fontSize=11.5, leading=12.5, alignment=1, textColor=white,
    )
    subtitle_style = ParagraphStyle(
        "MIICReportSubtitle", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=6.5, leading=8, alignment=1, textColor=colors.HexColor("#EAFBFC"),
    )
    section_style = ParagraphStyle(
        "MIICSectionTitle", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=6.6, leading=7.4, textColor=white,
    )
    body_style = ParagraphStyle(
        "MIICBody", parent=styles["Normal"], fontName="Helvetica",
        fontSize=6.2, leading=7.2, textColor=ink,
    )
    small_style = ParagraphStyle(
        "MIICSmall", parent=styles["Normal"], fontName="Helvetica",
        fontSize=5.6, leading=6.4, textColor=muted,
    )
    label_style = ParagraphStyle(
        "MIICLabel", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=5.3, leading=6.1, textColor=muted,
    )
    table_style = ParagraphStyle(
        "MIICTable", parent=styles["Normal"], fontName="Helvetica",
        fontSize=5.6, leading=6.2, textColor=ink,
    )
    table_header_style = ParagraphStyle(
        "MIICTableHeader", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=5.3, leading=5.9, textColor=white, alignment=1,
    )
    summary_value_style = ParagraphStyle(
        "MIICSummaryValue", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=9, leading=10, alignment=1, textColor=navy,
    )
    summary_label_style = ParagraphStyle(
        "MIICSummaryLabel", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=5.2, leading=6, alignment=1, textColor=muted,
    )
    signature_name_style = ParagraphStyle(
        "MIICSignatureName", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=6.2, leading=7, alignment=1, textColor=ink,
    )
    signature_role_style = ParagraphStyle(
        "MIICSignatureRole", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=5.2, leading=6, alignment=1, textColor=muted,
    )
    signature_header_style = ParagraphStyle(
        "MIICSignatureHeader", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=5.2, leading=6, alignment=1, textColor=white,
    )

    def P(value, style=body_style, fallback="—"):
        return Paragraph(escape(str(value if value not in (None, "") else fallback)), style)

    def image_or_placeholder(path, width, height, label, style=small_style):
        if path and os.path.isfile(path):
            try:
                return RLImage(path, width=width, height=height, kind="proportional")
            except Exception:
                pass
        placeholder_label = escape(str(label)).replace("\\n", "<br/>")
        placeholder = Table([[Paragraph(placeholder_label, style)]], colWidths=[width], rowHeights=[height])
        placeholder.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F1F5FA")),
            ("BOX", (0, 0), (-1, -1), 0.6, border),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))
        return placeholder

    def section_bar(label, fill=royal):
        bar = Table([[Paragraph(escape(label.upper()), section_style)]], colWidths=[usable_width])
        bar.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), fill),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("TOPPADDING", (0, 0), (-1, -1), 2.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
        ]))
        return bar

    logo = image_or_placeholder(paths.get("school_logo"), 18*mm, 18*mm, "SCHOOL\nLOGO")
    school_identity = Table([[
        Paragraph(escape(school.get("school_name") or "SCHOOL NAME").upper(), school_style),
    ], [
        Paragraph(
            "<br/>".join(escape(str(value)) for value in (
                school.get("school_address") or "",
                " · ".join(value for value in (
                    f"Tel: {school.get('school_phone')}" if school.get("school_phone") else "",
                    f"Email: {school.get('school_email')}" if school.get("school_email") else "",
                ) if value),
            ) if value),
            contact_style,
        ),
    ]], colWidths=[usable_width - 24*mm])
    header = Table([[logo, school_identity]], colWidths=[24*mm, usable_width - 24*mm])
    header.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), navy),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (0, 0), "CENTER"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))

    title = Table([[
        Paragraph("STUDENT ACADEMIC REPORT CARD", title_style),
    ], [
        Paragraph(
            f"ACADEMIC SESSION: {escape(academic.get('session') or '—')}  "
            f"·  TERM: {escape(academic.get('term') or '—')}  "
            f"·  REPORT DATE: {escape(academic.get('report_date') or '—')}",
            subtitle_style,
        ),
    ]], colWidths=[usable_width])
    title.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), royal),
        ("LINEBELOW", (0, -1), (-1, -1), 2, gold),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))

    photo = image_or_placeholder(paths.get("student_photo"), 22*mm, 29*mm, "PASSPORT\\nPHOTO")
    info_rows = [
        [P("STUDENT FULL NAME", label_style), P(student.get("full_name")), P("ADMISSION NO.", label_style), P(student.get("admission_number")) , photo],
        [P("CLASS", label_style), P(academic.get("class")), P("CLASS ARM", label_style), P(academic.get("class_arm")), ""],
        [P("GENDER", label_style), P(student.get("gender")), P("AGE", label_style), P(student.get("age")), ""],
        [P("CLASS TEACHER", label_style), P(academic.get("class_teacher")), P("DATE OF BIRTH", label_style), P(student.get("date_of_birth")), ""],
    ]
    info_table = Table(info_rows, colWidths=[20*mm, 53*mm, 20*mm, 53*mm, 52*mm])
    info_table.setStyle(TableStyle([
        ("SPAN", (4, 0), (4, 3)),
        ("SPAN", (0, 0), (0, 0)),
        ("BACKGROUND", (0, 0), (0, -1), pale_blue),
        ("BACKGROUND", (2, 0), (2, -1), pale_blue),
        ("BACKGROUND", (4, 0), (4, -1), pale_blue),
        ("BOX", (0, 0), (-1, -1), 0.45, border),
        ("INNERGRID", (0, 0), (3, -1), 0.3, border),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (4, 0), (4, 3), "CENTER"),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 2.2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2.2),
    ]))
    summary_specs = [
        ("TOTAL MARKS OBTAINED", performance.get("total_score"), royal),
        ("OVERALL AVERAGE", f"{performance.get('average_score', '—')}%", teal),
        ("CLASS POSITION", (
            f"{performance.get('class_position')}/{performance.get('total_students_in_class')}"
            if performance.get("class_position") else "—"
        ), purple),
        ("NO. OF SUBJECTS", performance.get("subjects_offered"), navy),
        ("OVERALL GRADE", performance.get("overall_grade") or "—", gold),
    ]
    summary_cells = []
    for label, value, fill in summary_specs:
        cell = Table([[P(label, summary_label_style)], [P(value, summary_value_style)]], colWidths=[usable_width/5])
        cell.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FFFFFF")),
            ("LINEABOVE", (0, 0), (-1, 0), 2, fill),
            ("BOX", (0, 0), (-1, -1), 0.4, border),
            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ]))
        summary_cells.append(cell)
    summary_table = Table([summary_cells], colWidths=[usable_width/5]*5)
    summary_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 1),
        ("RIGHTPADDING", (0, 0), (-1, -1), 1),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))

    subject_count = len(report_data.get("subjects", []))
    subject_font_size = max(4.8, 5.6 - max(0, subject_count - 10) * 0.10)
    dynamic_subject_style = ParagraphStyle(
        "MIICSubjectDynamic", parent=table_style, fontSize=subject_font_size,
        leading=subject_font_size + 0.5,
    )
    headers = ["S/N", "SUBJECT", "MIN<br/>SCORE", "MAX<br/>SCORE", "CA", "PROJECT", "EXAM", "TOTAL", "GRADE", "TEACHER'S REMARK"]
    subject_rows = [[Paragraph(label, table_header_style) for label in headers]]
    for index, subject in enumerate(report_data.get("subjects", []), 1):
        subject_rows.append([
            P(index, dynamic_subject_style),
            P(subject.get("subject_name"), dynamic_subject_style),
            P(subject.get("min_score"), dynamic_subject_style),
            P(subject.get("max_score"), dynamic_subject_style),
            P(subject.get("ca_score"), dynamic_subject_style),
            P(subject.get("project_score"), dynamic_subject_style),
            P(subject.get("exam_score"), dynamic_subject_style),
            P(subject.get("total_score"), dynamic_subject_style),
            P(subject.get("grade"), dynamic_subject_style),
            P(subject.get("teacher_remark"), dynamic_subject_style),
        ])
    column_widths = [7*mm, 34*mm, 11*mm, 11*mm, 13*mm, 14*mm, 13*mm, 13*mm, 10*mm, usable_width - 126*mm]
    subject_table = Table(subject_rows, colWidths=column_widths, repeatRows=1, splitByRow=0)
    subject_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), navy),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [white, pale_blue]),
        ("BOX", (0, 0), (-1, -1), 0.45, border),
        ("INNERGRID", (0, 0), (-1, -1), 0.3, border),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (0, -1), "CENTER"),
        ("ALIGN", (2, 1), (8, -1), "CENTER"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))

    attendance_table = Table([[
        P("TOTAL SCHOOL DAYS", label_style), P(attendance.get("total_school_days")),
        P("DAYS PRESENT", label_style), P(attendance.get("days_present")),
        P("DAYS ABSENT", label_style), P(attendance.get("days_absent")),
    ]], colWidths=[32*mm, 30*mm, 25*mm, 30*mm, 25*mm, usable_width-142*mm])
    attendance_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, 0), pale_teal),
        ("BACKGROUND", (2, 0), (2, 0), pale_blue),
        ("BACKGROUND", (4, 0), (4, 0), pale_purple),
        ("BOX", (0, 0), (-1, -1), 0.45, border),
        ("INNERGRID", (0, 0), (-1, -1), 0.3, border),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))

    def trait_table(title_text, traits, fill):
        rows = [[P(title_text, table_header_style, fallback=""), P("RATING", table_header_style, fallback="")]]
        for trait in traits:
            rows.append([P(trait.get("trait"), table_style), P(trait.get("rating"), table_style)])
        table = Table(rows, colWidths=[usable_width/2 - 14*mm, 14*mm], rowHeights=[5.5*mm] + [4.0*mm]*len(traits))
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), fill),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [white, pale_blue]),
            ("BOX", (0, 0), (-1, -1), 0.4, border),
            ("INNERGRID", (0, 0), (-1, -1), 0.25, border),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ALIGN", (1, 1), (1, -1), "CENTER"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ("TOPPADDING", (0, 0), (-1, -1), 0.8),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0.8),
        ]))
        return table

    affective_table = trait_table("AFFECTIVE ASSESSMENT", report_data.get("affective_assessment", []), teal)
    psychomotor_table = trait_table("PSYCHOMOTOR ASSESSMENT", report_data.get("psychomotor_assessment", []), purple)
    traits_table = Table([[affective_table, psychomotor_table]], colWidths=[usable_width/2]*2)
    traits_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 1),
        ("RIGHTPADDING", (0, 0), (-1, -1), 1),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))

    comments_table = Table([[
        Table([
            [P("CLASS TEACHER'S COMMENT", section_style)],
            [P(remarks.get("teacher_remarks"), body_style, fallback=" ")],
        ], colWidths=[usable_width/2 - 2*mm], rowHeights=[5*mm, 15*mm]),
        Table([
            [P("PRINCIPAL'S COMMENT", section_style)],
            [P(remarks.get("principal_remarks"), body_style, fallback=" ")],
        ], colWidths=[usable_width/2 - 2*mm], rowHeights=[5*mm, 15*mm]),
    ]], colWidths=[usable_width/2]*2)
    comments_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, 0), teal),
        ("BACKGROUND", (1, 0), (1, 0), purple),
        ("BOX", (0, 0), (-1, -1), 0.4, border),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))

    def signature_block(role, name, path, fill):
        signature_image = image_or_placeholder(path, 27*mm, 8*mm, "SIGNATURE SPACE")
        block = Table([
            [P(role, signature_header_style)],
            [signature_image],
            [P(name, signature_name_style, fallback="________________________________")],
            [P(role, signature_role_style)],
        ], colWidths=[usable_width/2 - 2*mm], rowHeights=[4*mm, 10*mm, 5*mm, 3*mm])
        block.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), fill),
            ("BOX", (0, 0), (-1, -1), 0.4, border),
            ("LINEABOVE", (0, 2), (-1, 2), 0.5, muted),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ("TOPPADDING", (0, 0), (-1, -1), 0.8),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0.8),
        ]))
        return block

    signatures_table = Table([[
        signature_block("PRINCIPAL", school.get("principal_name"), paths.get("principal_signature"), royal),
        signature_block(
            "EXAMINATION COMMITTEE CHAIRMAN",
            school.get("chairman_name"),
            paths.get("chairman_signature"),
            purple,
        ),
    ]], colWidths=[usable_width/2]*2)
    signatures_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 1),
        ("RIGHTPADDING", (0, 0), (-1, -1), 1),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))

    resumption = Table([[
        P("NEXT TERM RESUMPTION DATE", label_style),
        P(academic.get("next_term_resumption_date")),
    ]], colWidths=[47*mm, usable_width-47*mm])
    resumption.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, 0), pale_teal),
        ("BOX", (0, 0), (-1, -1), 0.4, border),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))

    blocks = [
        header, Spacer(1, 1.2*mm), title, Spacer(1, 1.2*mm),
        section_bar("Student information", teal), info_table,
        section_bar("Academic performance summary", purple), summary_table,
        section_bar("Subject performance", royal), subject_table,
        section_bar("Attendance summary", teal), attendance_table,
        traits_table, comments_table, resumption, signatures_table,
    ]
    # A single non-splitting Platypus table enforces the one-page contract. If
    # the school has unusually many subjects or oversized remarks, generation
    # fails explicitly instead of silently producing a second page or clipping.
    frame_table = Table([[block] for block in blocks], colWidths=[usable_width], splitByRow=0)
    frame_table.setStyle(TableStyle([
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 1.1),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1.1),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))

    admission_no = re.sub(r"[^A-Za-z0-9_-]", "_", str(student.get("admission_number") or "student"))
    term_label = re.sub(r"[^A-Za-z0-9_-]", "_", str(academic.get("term") or "term").replace(" ", "_"))
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=margin,
        leftMargin=margin,
        topMargin=margin,
        bottomMargin=margin,
        title=f"Student Academic Report Card - {student.get('full_name', admission_no)}",
        author=school.get("school_name") or "School",
    )
    try:
        doc.build([frame_table])
    except Exception as exc:
        raise RuntimeError(
            "The report card could not fit on one A4 portrait page. Shorten unusually long comments or reduce the number of report subjects."
        ) from exc

    response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{admission_no}_{term_label}_report_card.pdf"'
    return response
