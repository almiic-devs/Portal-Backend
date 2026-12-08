from __future__ import annotations

import re
import unicodedata
from io import BytesIO
from uuid import UUID as PythonUUID

from django.http import HttpResponse
from django.utils import timezone
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Prefetch
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from openpyxl import Workbook
from openpyxl.drawing.image import Image as ExcelImage
from openpyxl.styles import Alignment, Font, PatternFill, Border, Side
from openpyxl.utils import get_column_letter
from PIL import Image as PILImage, ImageOps

from apps.accounts.permissions import IsAdminOrSuperAdmin
from apps.academics.models import AcademicSession, Class, ClassArm
from .models import (
    Student,
    StudentDocument,
    StudentEnrollment,
    StudentEnrollmentSubject,
    StudentGuardian,
)


XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
def _normalise_filename_part(value: str, fallback: str) -> str:
    value = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
    value = re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_").lower()
    return value or fallback


def _compact_filename_part(value: str, fallback: str) -> str:
    value = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
    value = re.sub(r"[^A-Za-z0-9]+", "", value).lower()
    return value or fallback


def _build_filename(export_type: str, session=None, class_obj=None, class_arm=None) -> str:
    session_part = _normalise_filename_part(session.name, "unknown_session") if session else "all_sessions"
    if class_obj:
        class_part = _compact_filename_part(class_obj.code or class_obj.name, "class")
        if class_arm:
            arm_label = class_arm.name or class_arm.code
            arm_label = re.sub(r"^\s*arm[\s_-]*", "", str(arm_label), flags=re.IGNORECASE)
            arm_part = _compact_filename_part(arm_label, "arm")
        else:
            arm_part = "all_arms"
    else:
        class_part = "all_classes"
        arm_part = "all_arms"
    return f"{export_type}_{session_part}_{class_part}_{arm_part}.xlsx"


def _resolve_optional(model, raw_value, field_name):
    if not raw_value:
        return None
    try:
        PythonUUID(str(raw_value))
    except (TypeError, ValueError, AttributeError):
        raise ValidationError({field_name: "Provide a valid record ID."})
    try:
        return model.objects.filter(pk=raw_value).first()
    except (DjangoValidationError, ValueError, TypeError):
        return None


def _resolve_scope(request, *, require_session: bool):
    session_value = request.query_params.get("academic_session")
    class_value = request.query_params.get("class_obj")
    arm_value = request.query_params.get("class_arm")

    if require_session and not session_value:
        raise ValidationError({"academic_session": "Select an academic session before exporting enrolments."})
    if arm_value and not class_value:
        raise ValidationError({"class_arm": "Select a class before selecting one of its arms."})

    session = _resolve_optional(AcademicSession, session_value, "academic_session")
    class_obj = _resolve_optional(Class, class_value, "class_obj")
    class_arm = _resolve_optional(ClassArm, arm_value, "class_arm")

    if session_value and session is None:
        raise NotFound("The selected academic session could not be found.")
    if class_value and class_obj is None:
        raise NotFound("The selected class could not be found.")
    if arm_value and class_arm is None:
        raise NotFound("The selected class arm could not be found.")
    if class_arm and class_obj and class_arm.class_obj_id != class_obj.pk:
        raise ValidationError({"class_arm": "The selected arm does not belong to the selected class."})

    return session, class_obj, class_arm


def _style_worksheet(ws, *, widths=None):
    header_fill = PatternFill("solid", fgColor="173B57")
    header_font = Font(name="Aptos", bold=True, color="FFFFFF", size=10)
    thin = Side(style="thin", color="DCE5EC")
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        cell.border = Border(bottom=thin)
    ws.row_dimensions[1].height = 30
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    if widths:
        for column, width in widths.items():
            ws.column_dimensions[column].width = width
    else:
        for index, column_cells in enumerate(ws.columns, start=1):
            longest = max((len(str(cell.value or "")) for cell in list(column_cells)[:200]), default=10)
            ws.column_dimensions[get_column_letter(index)].width = min(max(longest + 2, 14), 42)


def _append_row(ws, values):
    ws.append(values)
    row_index = ws.max_row
    for cell in ws[row_index]:
        cell.alignment = Alignment(vertical="top", wrap_text=True)
        if isinstance(cell.value, str):
            # Force text storage so imported user-entered text is never treated as
            # an Excel formula (e.g. names or notes beginning with '=').
            cell.data_type = "s"
    return row_index


def _add_date_formats(ws, columns):
    for column in columns:
        for row in range(2, ws.max_row + 1):
            ws.cell(row=row, column=column).number_format = "yyyy-mm-dd"


def _file_url(file_field, request):
    if not file_field:
        return ""
    try:
        url = file_field.url
    except Exception:
        return ""
    return request.build_absolute_uri(url) if url.startswith("/") else url


def _excel_datetime(value):
    if value is None:
        return None
    if timezone.is_aware(value):
        return timezone.localtime(value).replace(tzinfo=None)
    return value


def _make_response(workbook, filename):
    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    response = HttpResponse(buffer.getvalue(), content_type=XLSX_CONTENT_TYPE)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Content-Length"] = str(len(response.content))
    response["Cache-Control"] = "private, no-store"
    return response


class StudentEnrolmentExportView(APIView):
    """Export a selected academic session's class enrolment register."""

    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]

    def get(self, request):
        session, class_obj, class_arm = _resolve_scope(request, require_session=True)
        queryset = StudentEnrollment.objects.filter(
            academic_session=session,
        ).select_related(
            "student__user", "academic_session", "class_obj", "class_arm"
        )
        if class_obj:
            queryset = queryset.filter(class_obj=class_obj)
        if class_arm:
            queryset = queryset.filter(class_arm=class_arm)

        queryset = queryset.order_by(
            "class_obj__display_order",
            "class_obj__name",
            "class_arm__name",
            "student__last_name",
            "student__first_name",
            "student__middle_name",
            "student__user__login_id",
        )

        workbook = Workbook()
        ws = workbook.active
        ws.title = "Enrolment List"
        ws.append(["Admission Number", "First Name", "Last Name", "Middle Name"])

        for enrollment in queryset.iterator(chunk_size=500):
            student = enrollment.student
            _append_row(ws, [
                student.user.login_id or "",
                student.first_name or "",
                student.last_name or "",
                student.middle_name or "",
            ])

        _style_worksheet(ws, widths={"A": 24, "B": 22, "C": 22, "D": 22})
        filename = _build_filename("enrollment", session, class_obj, class_arm)
        return _make_response(workbook, filename)


class StudentRecordsExportView(APIView):
    """Export student biodata plus guardian, enrolment, subject and document history."""

    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]

    def get(self, request):
        session, class_obj, class_arm = _resolve_scope(request, require_session=False)

        enrollment_filter = StudentEnrollment.objects.all()
        if session:
            enrollment_filter = enrollment_filter.filter(academic_session=session)
        if class_obj:
            enrollment_filter = enrollment_filter.filter(class_obj=class_obj)
        if class_arm:
            enrollment_filter = enrollment_filter.filter(class_arm=class_arm)

        students = Student.objects.select_related("user")
        if session or class_obj or class_arm:
            students = students.filter(
                pk__in=enrollment_filter.values("student_id")
            )

        enrollment_rows = StudentEnrollment.objects.select_related(
            "academic_session", "academic_term", "class_obj", "class_arm"
        ).prefetch_related(
            Prefetch(
                "subject_registrations",
                queryset=StudentEnrollmentSubject.objects.select_related(
                    "class_subject__subject"
                ).order_by(
                    "class_subject__display_order",
                    "class_subject__subject__name",
                ),
                to_attr="_export_subject_registrations",
            )
        ).order_by(
            "academic_session__start_date",
            "class_obj__display_order",
            "class_arm__name",
        )

        guardian_rows = StudentGuardian.objects.select_related("guardian").order_by(
            "-is_primary", "-is_emergency_contact", "relationship_type"
        )
        document_rows = StudentDocument.objects.select_related("uploaded_by").order_by("-created_at")

        students = students.prefetch_related(
            Prefetch("guardians", queryset=guardian_rows, to_attr="_export_guardians"),
            Prefetch("enrollments", queryset=enrollment_rows, to_attr="_export_enrollments"),
            Prefetch("documents", queryset=document_rows, to_attr="_export_documents"),
        ).order_by("last_name", "first_name", "middle_name", "user__login_id").distinct()

        workbook = Workbook()
        info = workbook.active
        info.title = "Export Information"
        info.append(["Field", "Value"])
        _append_row(info, ["Export Type", "Complete Student Records"])
        _append_row(info, ["Exported At", timezone.localtime().strftime("%Y-%m-%d %H:%M:%S %Z")])
        _append_row(info, ["Exported By", request.user.get_full_name() or request.user.login_id or request.user.email or "Administrator"])
        _append_row(info, ["Academic Session Filter", session.name if session else "All sessions"])
        _append_row(info, ["Class Filter", class_obj.name if class_obj else "All classes"])
        _append_row(info, ["Class Arm Filter", class_arm.name if class_arm else "All arms"])
        _append_row(info, ["Confidentiality", "CONFIDENTIAL — contains personal, guardian and potentially medical information. Store and share securely."])

        biodata = workbook.create_sheet("Student Biodata")
        biodata.append([
            "Admission Number", "First Name", "Last Name", "Middle Name",
            "Date of Birth", "Gender", "Nationality", "State of Origin", "LGA",
            "Residential Address", "Admission Date", "Student Status",
            "Email", "Account Phone", "Primary Parent/Guardian",
            "Parent Phone Number", "Parent Email", "Medical Information",
            "Administrative Notes", "Photograph", "Photograph URL",
            "Account Active", "Email Verified", "Profile Created", "Profile Updated",
        ])

        guardians_ws = workbook.create_sheet("Parents & Guardians")
        guardians_ws.append([
            "Admission Number", "Student Name", "Parent/Guardian Name",
            "Phone Number", "Email", "Login ID", "Relationship",
            "Primary Contact", "Emergency Contact", "Can Collect Student",
            "Receives Notifications", "Account Active",
        ])

        enrolments_ws = workbook.create_sheet("Enrolment History")
        enrolments_ws.append([
            "Admission Number", "Student Name", "Academic Session", "Academic Term",
            "Class", "Class Arm", "Academic Track", "Enrolment Date",
            "Enrolment Status", "Enrolment Type", "Remarks",
            "Subjects Submitted", "Subjects Submitted At", "Subjects Confirmed",
            "Registered Subjects",
        ])

        subjects_ws = workbook.create_sheet("Registered Subjects")
        subjects_ws.append([
            "Admission Number", "Student Name", "Academic Session",
            "Class", "Class Arm", "Academic Track", "Subject Code", "Subject Name",
        ])

        documents_ws = workbook.create_sheet("Student Documents")
        documents_ws.append([
            "Admission Number", "Student Name", "Document Type",
            "Description", "File URL", "Uploaded By", "Uploaded At",
        ])

        photo_streams = []
        student_count = 0

        for student in students.iterator(chunk_size=200):
            student_count += 1
            user = student.user
            student_name = " ".join(part for part in [student.first_name, student.middle_name, student.last_name] if part)
            guardian_links = getattr(student, "_export_guardians", [])
            primary_guardian_link = next(
                (item for item in guardian_links if item.is_primary),
                guardian_links[0] if guardian_links else None,
            )
            primary_guardian = primary_guardian_link.guardian if primary_guardian_link else None
            parent_phone = (
                (primary_guardian.phone_number or "")
                if primary_guardian else ""
            )
            if not parent_phone:
                parent_phone = next(
                    (item.guardian.phone_number for item in guardian_links if item.guardian.phone_number),
                    "",
                )
            parent_email = (
                (primary_guardian.email or "")
                if primary_guardian else ""
            )
            if not parent_email:
                parent_email = next(
                    (item.guardian.email for item in guardian_links if item.guardian.email),
                    "",
                )

            photo_url = _file_url(student.passport_photograph, request)
            row_index = _append_row(biodata, [
                user.login_id or "",
                student.first_name or "",
                student.last_name or "",
                student.middle_name or "",
                student.date_of_birth,
                student.get_gender_display() if student.gender else "",
                student.nationality or "",
                student.state_of_origin or "",
                student.lga or "",
                student.residential_address or "",
                student.admission_date,
                student.get_status_display(),
                user.email or "",
                user.phone_number or "",
                primary_guardian.get_full_name() if primary_guardian else "",
                parent_phone,
                parent_email,
                student.medical_info or "",
                student.administrative_notes or "",
                "",
                photo_url,
                user.is_active,
                user.is_verified,
                _excel_datetime(student.created_at),
                _excel_datetime(student.updated_at),
            ])
            biodata.row_dimensions[row_index].height = 54
            if photo_url:
                photo_cell = biodata.cell(row=row_index, column=21)
                photo_cell.hyperlink = photo_url
                photo_cell.style = "Hyperlink"

            if student.passport_photograph:
                try:
                    with student.passport_photograph.open("rb") as source:
                        raw_image = source.read()
                    with PILImage.open(BytesIO(raw_image)) as source_image:
                        image = ImageOps.exif_transpose(source_image).convert("RGB")
                        image.thumbnail((72, 72))
                        image_stream = BytesIO()
                        image.save(image_stream, format="JPEG", quality=72, optimize=True)
                        image_stream.seek(0)
                    excel_image = ExcelImage(image_stream)
                    excel_image.width = 64
                    excel_image.height = 64
                    biodata.add_image(excel_image, f"T{row_index}")
                    photo_streams.append(image_stream)
                except Exception:
                    # Some remote storage providers permit URL access but not
                    # direct reads. Keep the photo hyperlink rather than failing
                    # the complete export.
                    pass

            for guardian_link in guardian_links:
                guardian = guardian_link.guardian
                _append_row(guardians_ws, [
                    user.login_id or "",
                    student_name,
                    guardian.get_full_name() or guardian.login_id or "",
                    guardian.phone_number or "",
                    guardian.email or "",
                    guardian.login_id or "",
                    guardian_link.get_relationship_type_display(),
                    guardian_link.is_primary,
                    guardian_link.is_emergency_contact,
                    guardian_link.can_collect_student,
                    guardian_link.receives_notifications,
                    guardian.is_active,
                ])

            for enrollment in getattr(student, "_export_enrollments", []):
                registered_subjects = getattr(enrollment, "_export_subject_registrations", [])
                subject_names = [
                    registration.class_subject.subject.name
                    for registration in registered_subjects
                ]
                _append_row(enrolments_ws, [
                    user.login_id or "",
                    student_name,
                    enrollment.academic_session.name,
                    enrollment.academic_term.get_name_display() if enrollment.academic_term else "",
                    enrollment.class_obj.name,
                    enrollment.class_arm.name if enrollment.class_arm else "",
                    enrollment.academic_track,
                    enrollment.enrollment_date,
                    enrollment.get_status_display(),
                    enrollment.get_enrollment_type_display(),
                    enrollment.remarks or "",
                    enrollment.subjects_submitted,
                    _excel_datetime(enrollment.subjects_submitted_at),
                    enrollment.subjects_confirmed,
                    ", ".join(subject_names),
                ])
                for registration in registered_subjects:
                    subject = registration.class_subject.subject
                    _append_row(subjects_ws, [
                        user.login_id or "",
                        student_name,
                        enrollment.academic_session.name,
                        enrollment.class_obj.name,
                        enrollment.class_arm.name if enrollment.class_arm else "",
                        enrollment.academic_track,
                        subject.code,
                        subject.name,
                    ])

            for document in getattr(student, "_export_documents", []):
                _append_row(documents_ws, [
                    user.login_id or "",
                    student_name,
                    document.get_document_type_display(),
                    document.description or "",
                    _file_url(document.file, request),
                    document.uploaded_by.get_full_name() if document.uploaded_by else "",
                    _excel_datetime(document.created_at),
                ])

        _append_row(info, ["Students Included", student_count])
        _style_worksheet(info, widths={"A": 30, "B": 90})
        _style_worksheet(biodata, widths={
            "A": 22, "B": 18, "C": 18, "D": 18, "E": 14, "F": 12,
            "G": 16, "H": 18, "I": 18, "J": 34, "K": 14, "L": 18,
            "M": 30, "N": 18, "O": 26, "P": 20, "Q": 30, "R": 38,
            "S": 38, "T": 14, "U": 42, "V": 14, "W": 14, "X": 20, "Y": 20,
        })
        biodata.column_dimensions["T"].width = 12
        _add_date_formats(biodata, [5, 11, 24, 25])
        _style_worksheet(guardians_ws)
        _style_worksheet(enrolments_ws)
        _add_date_formats(enrolments_ws, [8])
        for row in range(2, enrolments_ws.max_row + 1):
            enrolments_ws.cell(row=row, column=13).number_format = "yyyy-mm-dd hh:mm"
        _style_worksheet(subjects_ws)
        _style_worksheet(documents_ws)
        for row in range(2, documents_ws.max_row + 1):
            file_cell = documents_ws.cell(row=row, column=5)
            if file_cell.value:
                file_cell.hyperlink = file_cell.value
                file_cell.style = "Hyperlink"
            documents_ws.cell(row=row, column=7).number_format = "yyyy-mm-dd hh:mm"

        filename = _build_filename("student_records", session, class_obj, class_arm)
        return _make_response(workbook, filename)
