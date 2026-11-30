import io
from django.http import HttpResponse
from apps.academics.models import SchoolSettings
from .models import StudentResult, StudentScore, StudentTermSummary


def build_report_card_payload(summary: StudentTermSummary) -> dict:
    """
    Constructs a complete, structured report card dictionary for a StudentTermSummary instance.
    """
    settings_obj = SchoolSettings.load()
    enrollment = summary.student_enrollment
    student = enrollment.student
    term = summary.academic_term
    session = enrollment.academic_session

    subject_results = StudentResult.objects.filter(
        student_enrollment=enrollment,
        academic_term=term
    ).select_related('subject').order_by('subject__name')

    raw_scores = StudentScore.objects.filter(
        student_enrollment=enrollment,
        academic_term=term
    ).select_related('assessment_component')

    # Group component breakdowns by subject_id
    breakdown_map = {}
    for s in raw_scores:
        breakdown_map.setdefault(s.subject_id, []).append({
            "component_code": s.assessment_component.code,
            "component_name": s.assessment_component.name,
            "raw_score": str(s.score) if s.score is not None else None,
            "max_score": str(s.max_score_snapshot),
            "weighted_score": str(s.weighted_score),
            "is_absent": s.is_absent,
            "is_exempted": s.is_exempted,
        })

    subjects_payload = []
    for res in subject_results:
        subjects_payload.append({
            "subject_id": str(res.subject_id),
            "subject_name": res.subject.name,
            "subject_code": res.subject.code,
            "ca_total": str(res.ca_total),
            "exam_score": str(res.exam_score),
            "total_score": str(res.total_score),
            "grade": res.grade,
            "grade_point": str(res.grade_point),
            "remark": res.remark,
            "subject_position": res.subject_position,
            "class_highest": str(res.class_highest),
            "class_lowest": str(res.class_lowest),
            "class_average": str(res.class_average),
            "components": breakdown_map.get(res.subject_id, []),
        })

    return {
        "school_info": {
            "school_name": getattr(settings_obj, 'school_name', 'Almawrid Islamic International College'),
            "school_motto": getattr(settings_obj, 'school_motto', ''),
            "school_address": getattr(settings_obj, 'address', ''),
        },
        "student_info": {
            "student_id": str(student.id),
            "admission_number": student.user.login_id,
            "full_name": f"{student.last_name}, {student.first_name} {student.middle_name or ''}".strip(),
            "gender": student.gender,
            "date_of_birth": str(student.date_of_birth) if student.date_of_birth else None,
        },
        "academic_context": {
            "session": session.name,
            "term": term.get_name_display(),
            "class": enrollment.class_obj.name,
            "class_arm": enrollment.class_arm.name if enrollment.class_arm else None,
        },
        "performance_summary": {
            "subjects_offered": summary.subjects_offered,
            "subjects_passed": summary.subjects_passed,
            "total_score": str(summary.total_score),
            "average_score": str(summary.average_score),
            "gpa": str(summary.gpa),
            "class_position": summary.class_position,
            "arm_position": summary.arm_position,
            "total_students_in_class": summary.total_students_in_class,
        },
        "subjects": subjects_payload,
        "remarks_and_approval": {
            "teacher_remarks": summary.teacher_remarks or "",
            "principal_remarks": summary.principal_remarks or "",
            "status": summary.status,
            "published_at": summary.published_at.isoformat() if summary.published_at else None,
        },
    }


def generate_report_card_pdf_response(report_data: dict) -> HttpResponse:
    """
    Generate a paginated, printable report card using ReportLab Platypus.

    The PDF includes school/student details, academic context, term summary,
    subject grades and assessment-component breakdowns. ReportLab is listed in
    the backend requirements; an invalid text file is never returned as PDF.
    """
    import re
    from xml.sax.saxutils import escape

    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER, TA_LEFT
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.platypus import (
            SimpleDocTemplate,
            Paragraph,
            Spacer,
            Table,
            TableStyle,
            KeepTogether,
        )
    except ImportError as exc:
        raise RuntimeError(
            "ReportLab is required for report-card PDF generation. Install the backend requirements."
        ) from exc

    student_info = report_data['student_info']
    academic_context = report_data['academic_context']
    performance = report_data['performance_summary']
    school_info = report_data['school_info']
    remarks = report_data['remarks_and_approval']

    def safe(value, fallback="—"):
        if value is None or str(value).strip() == "":
            return fallback
        return escape(str(value)).replace("\n", "<br/>")

    def paragraph(value, style):
        return Paragraph(safe(value), style)

    admission_no = re.sub(r"[^A-Za-z0-9_-]", "_", str(student_info.get("admission_number", "student")))
    term_label = re.sub(r"[^A-Za-z0-9_-]", "_", str(academic_context.get("term", "term")).replace(" ", "_"))
    filename = f"MIIC_ReportCard_{admission_no}_{term_label}.pdf"

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=16 * mm,
        leftMargin=16 * mm,
        topMargin=17 * mm,
        bottomMargin=17 * mm,
        title=f"Report Card - {student_info.get('full_name', admission_no)}",
        author=school_info.get("school_name", "MIIC"),
    )

    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(
        name="MIICSchool",
        parent=styles["Title"],
        fontName="Helvetica-Bold",
        fontSize=17,
        leading=21,
        alignment=TA_CENTER,
        textColor=colors.HexColor("#123B5D"),
        spaceAfter=3,
    ))
    styles.add(ParagraphStyle(
        name="MIICSubtitle",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=12,
        alignment=TA_CENTER,
        textColor=colors.HexColor("#526477"),
    ))
    styles.add(ParagraphStyle(
        name="MIICSection",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=10,
        leading=13,
        textColor=colors.HexColor("#123B5D"),
        spaceBefore=9,
        spaceAfter=5,
    ))
    styles.add(ParagraphStyle(
        name="MIICBody",
        parent=styles["BodyText"],
        fontName="Helvetica",
        fontSize=8,
        leading=11,
        textColor=colors.HexColor("#25364A"),
    ))
    styles.add(ParagraphStyle(
        name="MIICSmall",
        parent=styles["BodyText"],
        fontName="Helvetica",
        fontSize=7,
        leading=9,
        textColor=colors.HexColor("#526477"),
    ))
    styles.add(ParagraphStyle(
        name="MIICTable",
        parent=styles["BodyText"],
        fontName="Helvetica",
        fontSize=7,
        leading=9,
        textColor=colors.HexColor("#25364A"),
    ))
    styles.add(ParagraphStyle(
        name="MIICTableHeader",
        parent=styles["BodyText"],
        fontName="Helvetica-Bold",
        fontSize=7,
        leading=9,
        textColor=colors.white,
    ))

    story = [
        Paragraph(safe(school_info.get("school_name"), "Al-MIIC"), styles["MIICSchool"]),
    ]
    motto = school_info.get("school_motto")
    address = school_info.get("school_address")
    if motto:
        story.append(Paragraph(safe(motto), styles["MIICSubtitle"]))
    if address:
        story.append(Paragraph(safe(address), styles["MIICSmall"]))
    story.extend([
        Spacer(1, 5 * mm),
        Paragraph(
            f"STUDENT TERM REPORT CARD · {safe(academic_context.get('session'))} · "
            f"{safe(academic_context.get('term'))}",
            ParagraphStyle(
                "MIICReportHeading",
                parent=styles["Heading1"],
                fontName="Helvetica-Bold",
                fontSize=11,
                leading=14,
                alignment=TA_CENTER,
                textColor=colors.HexColor("#E76E43"),
                spaceAfter=8,
            ),
        ),
    ])

    student_rows = [
        [
            paragraph("Student", styles["MIICSmall"]),
            paragraph(student_info.get("full_name"), styles["MIICBody"]),
            paragraph("Admission No.", styles["MIICSmall"]),
            paragraph(student_info.get("admission_number"), styles["MIICBody"]),
        ],
        [
            paragraph("Class", styles["MIICSmall"]),
            paragraph(
                f"{academic_context.get('class', '')} {academic_context.get('class_arm') or ''}".strip(),
                styles["MIICBody"],
            ),
            paragraph("Gender", styles["MIICSmall"]),
            paragraph(student_info.get("gender"), styles["MIICBody"]),
        ],
        [
            paragraph("Session", styles["MIICSmall"]),
            paragraph(academic_context.get("session"), styles["MIICBody"]),
            paragraph("Term", styles["MIICSmall"]),
            paragraph(academic_context.get("term"), styles["MIICBody"]),
        ],
    ]
    student_table = Table(student_rows, colWidths=[22*mm, 66*mm, 25*mm, 57*mm])
    student_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#EEF5FA")),
        ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#EEF5FA")),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#D8E2EA")),
        ("INNERGRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D8E2EA")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.extend([
        Paragraph("STUDENT INFORMATION", styles["MIICSection"]),
        student_table,
        Paragraph("TERM PERFORMANCE SUMMARY", styles["MIICSection"]),
    ])

    summary_cells = [
        ("Subjects offered", performance.get("subjects_offered", 0)),
        ("Subjects passed", performance.get("subjects_passed", 0)),
        ("Total score", performance.get("total_score", "0")),
        ("Average", f"{performance.get('average_score', '0')}%"),
        ("GPA", performance.get("gpa", "0")),
        ("Class position", (
            f"{performance.get('class_position')}/{performance.get('total_students_in_class')}"
            if performance.get("class_position") else "—"
        )),
    ]
    summary_rows = [
        [paragraph(label, styles["MIICSmall"]) for label, _ in summary_cells],
        [paragraph(value, styles["MIICBody"]) for _, value in summary_cells],
    ]
    summary_table = Table(summary_rows, colWidths=[29.67*mm] * 6)
    summary_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EEF5FA")),
        ("BACKGROUND", (0, 1), (-1, 1), colors.HexColor("#F8FAFC")),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#D8E2EA")),
        ("INNERGRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D8E2EA")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.extend([summary_table, Paragraph("SUBJECT PERFORMANCE", styles["MIICSection"])])

    subject_header = [
        paragraph("Subject", styles["MIICTableHeader"]),
        paragraph("CA", styles["MIICTableHeader"]),
        paragraph("Exam", styles["MIICTableHeader"]),
        paragraph("Total", styles["MIICTableHeader"]),
        paragraph("Grade", styles["MIICTableHeader"]),
        paragraph("Remark", styles["MIICTableHeader"]),
    ]
    subject_rows = [subject_header]
    for subject in report_data.get("subjects", []):
        subject_rows.append([
            paragraph(subject.get("subject_name"), styles["MIICTable"]),
            paragraph(subject.get("ca_total"), styles["MIICTable"]),
            paragraph(subject.get("exam_score"), styles["MIICTable"]),
            paragraph(subject.get("total_score"), styles["MIICTable"]),
            paragraph(subject.get("grade"), styles["MIICTable"]),
            paragraph(subject.get("remark"), styles["MIICTable"]),
        ])
    subject_table = Table(
        subject_rows,
        colWidths=[50*mm, 18*mm, 18*mm, 18*mm, 14*mm, 60*mm],
        repeatRows=1,
        hAlign="LEFT",
    )
    subject_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#123B5D")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [
            colors.white, colors.HexColor("#F7FAFC")
        ]),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#D8E2EA")),
        ("INNERGRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D8E2EA")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (1, 1), (4, -1), "RIGHT"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(subject_table)

    component_rows = []
    for subject in report_data.get("subjects", []):
        for component in subject.get("components", []):
            state = (
                "Absent" if component.get("is_absent")
                else "Exempted" if component.get("is_exempted")
                else "Recorded"
            )
            component_rows.append([
                paragraph(subject.get("subject_name"), styles["MIICTable"]),
                paragraph(component.get("component_name") or component.get("component_code"), styles["MIICTable"]),
                paragraph(component.get("raw_score"), styles["MIICTable"]),
                paragraph(component.get("max_score"), styles["MIICTable"]),
                paragraph(component.get("weighted_score"), styles["MIICTable"]),
                paragraph(state, styles["MIICTable"]),
            ])

    if component_rows:
        story.append(Paragraph("ASSESSMENT COMPONENT BREAKDOWN", styles["MIICSection"]))
        component_table = Table(
            [[
                paragraph("Subject", styles["MIICTableHeader"]),
                paragraph("Component", styles["MIICTableHeader"]),
                paragraph("Raw", styles["MIICTableHeader"]),
                paragraph("Maximum", styles["MIICTableHeader"]),
                paragraph("Weighted", styles["MIICTableHeader"]),
                paragraph("Status", styles["MIICTableHeader"]),
            ]] + component_rows,
            colWidths=[36*mm, 44*mm, 18*mm, 22*mm, 24*mm, 34*mm],
            repeatRows=1,
        )
        component_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#177EAE")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [
                colors.white, colors.HexColor("#F7FAFC")
            ]),
            ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#D8E2EA")),
            ("INNERGRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D8E2EA")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ]))
        story.append(component_table)

    story.append(Paragraph("TEACHER AND PRINCIPAL REMARKS", styles["MIICSection"]))
    remarks_rows = [
        [
            paragraph("Teacher's remarks", styles["MIICSmall"]),
            paragraph(remarks.get("teacher_remarks") or "No remarks recorded.", styles["MIICBody"]),
        ],
        [
            paragraph("Principal's remarks", styles["MIICSmall"]),
            paragraph(remarks.get("principal_remarks") or "No remarks recorded.", styles["MIICBody"]),
        ],
    ]
    remarks_table = Table(remarks_rows, colWidths=[38*mm, 140*mm])
    remarks_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#EEF5FA")),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#D8E2EA")),
        ("INNERGRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D8E2EA")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
    ]))
    story.extend([
        remarks_table,
        Spacer(1, 7 * mm),
        Paragraph(
            f"Result status: <b>{safe(remarks.get('status'))}</b> &nbsp;&nbsp; "
            f"Publication date: <b>{safe(remarks.get('published_at'))}</b>",
            styles["MIICSmall"],
        ),
        Spacer(1, 12 * mm),
        Table(
            [[
                Paragraph("____________________________<br/>Class Teacher", styles["MIICSmall"]),
                Paragraph("____________________________<br/>Principal", styles["MIICSmall"]),
                Paragraph("____________________________<br/>Parent / Guardian", styles["MIICSmall"]),
            ]],
            colWidths=[59.3*mm] * 3,
            style=TableStyle([
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
            ]),
        ),
    ])

    def draw_page(canvas, document):
        canvas.saveState()
        canvas.setStrokeColor(colors.HexColor("#D8E2EA"))
        canvas.setLineWidth(0.5)
        canvas.line(16 * mm, 12 * mm, A4[0] - 16 * mm, 12 * mm)
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(colors.HexColor("#718096"))
        canvas.drawString(16 * mm, 8 * mm, "Al-MIIC School Management Information System")
        canvas.drawRightString(A4[0] - 16 * mm, 8 * mm, f"Page {document.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=draw_page, onLaterPages=draw_page)
    buffer.seek(0)
    response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["X-Content-Type-Options"] = "nosniff"
    return response

