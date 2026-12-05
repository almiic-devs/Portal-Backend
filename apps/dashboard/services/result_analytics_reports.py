from io import BytesIO

from django.http import HttpResponse
from django.utils import timezone
from django.utils.text import slugify


def _report_title(payload):
    context = payload.get('academic_context') or {}
    session = (context.get('session') or {}).get('name') or 'Academic session'
    term = (context.get('term') or {}).get('display_name')
    scope = 'All terms' if context.get('all_terms') else (term or 'Selected term')
    return f'{session} · {scope}'


def _safe_rows(rows, fields):
    return [[row.get(field, '') if row.get(field) is not None else '' for field in fields] for row in rows]


def build_result_analytics_pdf_response(payload):
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER, TA_LEFT
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    except ImportError as exc:
        raise RuntimeError('ReportLab is required for academic performance PDF exports.') from exc

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        rightMargin=12 * mm,
        leftMargin=12 * mm,
        topMargin=13 * mm,
        bottomMargin=15 * mm,
        title=f'Academic Performance Report - {_report_title(payload)}',
        author='School Management System',
    )
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(
        name='ReportSubtitle', parent=styles['Normal'], fontSize=8, leading=11,
        textColor=colors.HexColor('#526174'), alignment=TA_LEFT,
    ))
    styles.add(ParagraphStyle(
        name='SectionHeadingMIIC', parent=styles['Heading2'], fontSize=11,
        leading=14, textColor=colors.HexColor('#173B63'), spaceBefore=8, spaceAfter=5,
    ))
    styles.add(ParagraphStyle(
        name='SmallCellMIIC', parent=styles['BodyText'], fontSize=7, leading=9,
    ))
    styles.add(ParagraphStyle(
        name='SmallCellBoldMIIC', parent=styles['BodyText'], fontSize=7, leading=9,
        textColor=colors.HexColor('#173B63'),
    ))

    context = payload.get('academic_context') or {}
    performance = payload.get('overall_performance') or {}
    workflow = payload.get('workflow_pipeline') or {}
    school_name = 'Al-MIIC'
    try:
        from apps.academics.models import SchoolSettings
        settings_obj = SchoolSettings.objects.first()
        if settings_obj and settings_obj.school_name:
            school_name = settings_obj.school_name
    except Exception:
        pass

    def paragraph(value, bold=False):
        style = styles['SmallCellBoldMIIC'] if bold else styles['SmallCellMIIC']
        text = str(value if value is not None else '')
        text = text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
        return Paragraph(text, style)

    def make_table(headers, rows, widths=None):
        data = [[paragraph(item, bold=True) for item in headers]]
        data.extend([[paragraph(value) for value in row] for row in rows])
        if len(data) == 1:
            data.append([paragraph('No records available') for _ in headers])
        if widths is None:
            widths = [doc.width / max(len(headers), 1)] * len(headers)
        table = Table(data, colWidths=widths, repeatRows=1, hAlign='LEFT')
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#E8F0F7')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.HexColor('#173B63')),
            ('GRID', (0, 0), (-1, -1), 0.35, colors.HexColor('#D6DEE8')),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('LEFTPADDING', (0, 0), (-1, -1), 5),
            ('RIGHTPADDING', (0, 0), (-1, -1), 5),
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F8FAFC')]),
        ]))
        return table

    story = [
        Paragraph(school_name, styles['Title']),
        Paragraph('ACADEMIC PERFORMANCE & RESULTS MANAGEMENT REPORT', styles['Heading2']),
        Paragraph(
            f"Scope: {_report_title(payload)} · Generated: {timezone.localtime().strftime('%d %b %Y, %I:%M %p')}",
            styles['ReportSubtitle'],
        ),
        Spacer(1, 7),
        Paragraph('Executive summary', styles['SectionHeadingMIIC']),
    ]

    summary_rows = [
        ['Computed student-term records', performance.get('total_evaluated_records', 0)],
        ['Incomplete student-term records', performance.get('incomplete_student_records', 0)],
        ['Mean student average', f"{performance.get('mean_average', '0.00')}%"],
        ['Mean GPA', performance.get('mean_gpa', '0.00')],
        ['Highest student average', f"{performance.get('highest_average', '0.00')}%"],
        ['Lowest student average', f"{performance.get('lowest_average', '0.00')}%"],
        ['Student averages at/above configured pass mark', performance.get('students_passing_overall', 0)],
        ['Overall pass rate', f"{performance.get('overall_pass_rate_percentage', '0.00')}%"],
        ['Students needing academic support', payload.get('students_needing_support_count', 0)],
    ]
    story.append(make_table(['Measure', 'Value'], summary_rows, widths=[95 * mm, 55 * mm]))

    story.append(Paragraph('Workflow pipeline', styles['SectionHeadingMIIC']))
    story.append(make_table(
        ['Total', 'Draft', 'Scores submitted', 'Under review', 'Approved', 'Published', 'Locked'],
        [[workflow.get(key, 0) for key in ['total_summaries', 'draft', 'scores_submitted', 'under_review', 'approved', 'published', 'locked']]],
    ))

    story.append(Paragraph('Configured pass marks by education level', styles['SectionHeadingMIIC']))
    pass_rows = [
        [row.get('education_level_display', row.get('education_level', '')), f"{row.get('pass_mark', '40.00')}%"]
        for row in payload.get('pass_mark_by_education_level', [])
    ]
    story.append(make_table(['Education level', 'Pass mark'], pass_rows, widths=[75 * mm, 35 * mm]))

    story.append(Paragraph('Performance trend across terms', styles['SectionHeadingMIIC']))
    trend_rows = [
        [row.get('term_display_name', ''), row.get('student_count', 0),
         f"{row.get('mean_average', '0.00')}%", row.get('mean_gpa', '0.00'),
         f"{row.get('pass_rate_percentage', '0.00')}%"]
        for row in payload.get('term_performance_trend', [])
    ]
    story.append(make_table(['Term', 'Students', 'Mean average', 'Mean GPA', 'Pass rate'], trend_rows))

    story.append(Paragraph('Class performance comparison', styles['SectionHeadingMIIC']))
    class_rows = [
        [row.get('class_name', ''), row.get('student_term_records', row.get('student_count', 0)), f"{row.get('mean_average', '0.00')}%",
         row.get('mean_gpa', '0.00'), f"{row.get('pass_rate_percentage', '0.00')}%",
         f"{row.get('highest_average', '0.00')}%", f"{row.get('lowest_average', '0.00')}%"]
        for row in payload.get('class_performance_comparison', [])
    ]
    story.append(make_table(['Class', 'Student-term records', 'Mean average', 'Mean GPA', 'Pass rate', 'Highest', 'Lowest'], class_rows))

    story.append(Paragraph('Class-arm comparison', styles['SectionHeadingMIIC']))
    arm_rows = [
        [row.get('label', ''), row.get('student_term_records', row.get('student_count', 0)), f"{row.get('mean_average', '0.00')}%",
         row.get('mean_gpa', '0.00'), f"{row.get('pass_rate_percentage', '0.00')}%"]
        for row in payload.get('arm_performance_comparison', [])
    ]
    story.append(make_table(['Class / arm', 'Student-term records', 'Mean average', 'Mean GPA', 'Pass rate'], arm_rows))

    story.append(Paragraph('Grade distribution', styles['SectionHeadingMIIC']))
    grade_rows = [
        [row.get('grade', ''), row.get('count', 0), f"{row.get('percentage', '0.00')}%"]
        for row in payload.get('grade_distribution', [])
    ]
    story.append(make_table(['Grade', 'Subject-result count', 'Share'], grade_rows, widths=[45 * mm, 65 * mm, 45 * mm]))

    story.append(Paragraph('Subject performance', styles['SectionHeadingMIIC']))
    subject_rows = [
        [row.get('subject_code', ''), row.get('subject_name', ''), row.get('entries_count', 0),
         row.get('incomplete_count', 0), f"{row.get('mean_score', '0.00')}%",
         f"{row.get('pass_rate_percentage', '0.00')}%"]
        for row in payload.get('subject_performance_summary', [])
    ]
    story.append(make_table(['Code', 'Subject', 'Complete', 'Incomplete', 'Mean score', 'Pass rate'], subject_rows))

    story.append(Paragraph('Students needing academic support (up to 100 records)', styles['SectionHeadingMIIC']))
    support_rows = [
        [row.get('admission_number', ''), row.get('student_name', ''),
         f"{row.get('class_name', '')} / {row.get('class_arm_name', '')}",
         row.get('term_name', ''), f"{row.get('average_score', '0.00')}%",
         '; '.join(row.get('support_reasons', []))]
        for row in payload.get('students_needing_support', [])
    ]
    story.append(make_table(['Admission no.', 'Student', 'Class / arm', 'Term', 'Average', 'Support indicators'], support_rows))

    story.append(Paragraph('Teacher-subject outcomes', styles['SectionHeadingMIIC']))
    teacher_rows = [
        [row.get('staff_id', ''), row.get('teacher_name', ''), row.get('class_name', ''),
         row.get('class_arm_name', ''), row.get('subject_name', ''), row.get('complete_entries', 0),
         f"{row.get('mean_score', '0.00')}%", f"{row.get('pass_rate_percentage', '0.00')}%"]
        for row in payload.get('teacher_subject_performance', [])
    ]
    story.append(make_table(['Staff ID', 'Teacher', 'Class', 'Arm', 'Subject', 'Students', 'Mean score', 'Pass rate'], teacher_rows))

    story.append(Paragraph('Methodology and interpretation', styles['SectionHeadingMIIC']))
    for note in payload.get('methodology_notes', []):
        story.append(Paragraph(f'• {note}', styles['ReportSubtitle']))
        story.append(Spacer(1, 2))

    def draw_page_number(canvas, document):
        canvas.saveState()
        canvas.setFont('Helvetica', 7)
        canvas.setFillColor(colors.HexColor('#64748B'))
        canvas.drawRightString(landscape(A4)[0] - 12 * mm, 7 * mm, f'Page {document.page}')
        canvas.restoreState()

    doc.build(story, onFirstPage=draw_page_number, onLaterPages=draw_page_number)
    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    session_name = (context.get('session') or {}).get('name') or 'academic-results'
    response['Content-Disposition'] = f'attachment; filename="academic-performance-{slugify(session_name)}.pdf"'
    return response


def build_result_analytics_excel_response(payload):
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError as exc:
        raise RuntimeError('openpyxl is required for academic performance Excel exports.') from exc

    workbook = Workbook()
    summary_sheet = workbook.active
    summary_sheet.title = 'Executive Summary'
    context = payload.get('academic_context') or {}
    performance = payload.get('overall_performance') or {}
    workflow = payload.get('workflow_pipeline') or {}

    summary_rows = [
        ['Academic Performance & Results Management Report', ''],
        ['Academic session', (context.get('session') or {}).get('name', '')],
        ['Scope', 'All terms' if context.get('all_terms') else (context.get('term') or {}).get('display_name', '')],
        ['Computed student-term records', performance.get('total_evaluated_records', 0)],
        ['Incomplete student-term records', performance.get('incomplete_student_records', 0)],
        ['Mean student average (%)', performance.get('mean_average', '0.00')],
        ['Mean GPA', performance.get('mean_gpa', '0.00')],
        ['Highest student average (%)', performance.get('highest_average', '0.00')],
        ['Lowest student average (%)', performance.get('lowest_average', '0.00')],
        ['Student averages at/above configured pass mark', performance.get('students_passing_overall', 0)],
        ['Overall pass rate (%)', performance.get('overall_pass_rate_percentage', '0.00')],
        ['Students needing academic support', payload.get('students_needing_support_count', 0)],
        ['', ''],
        ['Workflow state', 'Student-term records'],
    ]
    for key, label in [
        ('total_summaries', 'Total'), ('draft', 'Draft'), ('scores_submitted', 'Scores submitted'),
        ('under_review', 'Under review'), ('approved', 'Approved'), ('published', 'Published'), ('locked', 'Locked'),
    ]:
        summary_rows.append([label, workflow.get(key, 0)])
    def safe_excel_value(value):
        if isinstance(value, str) and value.startswith(('=', '+', '-', '@')):
            return "'" + value
        return value

    for row in summary_rows:
        summary_sheet.append([safe_excel_value(value) for value in row])

    for row in payload.get('pass_mark_by_education_level', []):
        pass_sheet = workbook['Executive Summary']
        pass_sheet.append([f"Pass mark · {row.get('education_level_display', row.get('education_level', ''))}", row.get('pass_mark', '40.00')])

    sheets = [
        ('Term Trends', ['Term', 'Start date', 'Student-term records', 'Mean average (%)', 'Mean GPA', 'Pass rate (%)'], payload.get('term_performance_trend', []), ['term_display_name', 'start_date', 'student_count', 'mean_average', 'mean_gpa', 'pass_rate_percentage']),
        ('Class Comparison', ['Class', 'Education level', 'Student-term records', 'Mean average (%)', 'Mean GPA', 'Pass rate (%)', 'Highest average (%)', 'Lowest average (%)'], payload.get('class_performance_comparison', []), ['class_name', 'education_level', 'student_term_records', 'mean_average', 'mean_gpa', 'pass_rate_percentage', 'highest_average', 'lowest_average']),
        ('Arm Comparison', ['Class / arm', 'Student-term records', 'Mean average (%)', 'Mean GPA', 'Pass rate (%)'], payload.get('arm_performance_comparison', []), ['label', 'student_term_records', 'mean_average', 'mean_gpa', 'pass_rate_percentage']),
        ('Grade Distribution', ['Grade', 'Subject-result count', 'Share (%)'], payload.get('grade_distribution', []), ['grade', 'count', 'percentage']),
        ('Subject Performance', ['Subject code', 'Subject', 'Complete entries', 'Incomplete entries', 'Mean score (%)', 'Highest (%)', 'Lowest (%)', 'Pass rate (%)'], payload.get('subject_performance_summary', []), ['subject_code', 'subject_name', 'entries_count', 'incomplete_count', 'mean_score', 'highest_score', 'lowest_score', 'pass_rate_percentage']),
        ('Students Needing Support', ['Admission number', 'Student', 'Class', 'Arm', 'Term', 'Average (%)', 'Subjects passed', 'Subjects offered', 'Failed subjects', 'Incomplete subjects', 'Missing subjects', 'Support indicators'], payload.get('students_needing_support', []), ['admission_number', 'student_name', 'class_name', 'class_arm_name', 'term_name', 'average_score', 'subjects_passed', 'subjects_offered', 'failed_subject_count', 'incomplete_subject_count', 'missing_subject_count', 'support_reasons']),
        ('Teacher Subject Outcomes', ['Staff ID', 'Teacher', 'Class', 'Arm', 'Subject code', 'Subject', 'Complete entries', 'Incomplete entries', 'Mean score (%)', 'Passed', 'Pass rate (%)'], payload.get('teacher_subject_performance', []), ['staff_id', 'teacher_name', 'class_name', 'class_arm_name', 'subject_code', 'subject_name', 'complete_entries', 'incomplete_entries', 'mean_score', 'passed_count', 'pass_rate_percentage']),
    ]

    for title, headers, rows, fields in sheets:
        sheet = workbook.create_sheet(title)
        sheet.append(headers)
        for item in rows:
            values = []
            for field in fields:
                value = item.get(field, '')
                if isinstance(value, list):
                    value = '; '.join(str(part) for part in value)
                values.append(safe_excel_value(value if value is not None else ''))
            sheet.append(values)
        sheet.freeze_panes = 'A2'
        if sheet.max_row > 1:
            sheet.auto_filter.ref = sheet.dimensions

    header_fill = PatternFill('solid', fgColor='173B63')
    header_font = Font(color='FFFFFF', bold=True)
    for sheet in workbook.worksheets:
        for cell in sheet[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(vertical='center', wrap_text=True)
        sheet.row_dimensions[1].height = 28
        for column_cells in sheet.columns:
            max_length = max((len(str(cell.value or '')) for cell in column_cells), default=10)
            sheet.column_dimensions[get_column_letter(column_cells[0].column)].width = min(max(max_length + 2, 12), 42)
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = Alignment(vertical='top', wrap_text=True)

    buffer = BytesIO()
    workbook.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    session_name = (context.get('session') or {}).get('name') or 'academic-results'
    response['Content-Disposition'] = f'attachment; filename="academic-performance-{slugify(session_name)}.xlsx"'
    return response
