import hashlib
import json
import re
import uuid
import io
from decimal import Decimal, InvalidOperation

from django.db import transaction, IntegrityError
from django.utils import timezone
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status, permissions
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser

from apps.accounts.role_utils import has_role
from apps.students.models import Student, StudentGuardian, StudentEnrollment
from .models import HistoricalResultsImportJob, HistoricalStudentTermResult


CANONICAL_ADMISSION_RE = re.compile(r"^ALMIIC/(\d{4})/(\d{4})$")


def _is_super_admin(user):
    return bool(user and user.is_authenticated and (user.is_superuser or has_role(user, "SUPER_ADMIN")))


def _decimal_or_none(value, field):
    if value in (None, ""):
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"{field} must be a numeric value or null.")
    if not result.is_finite():
        raise ValueError(f"{field} must be finite.")
    return result


def _validate_student_payload(item):
    if not isinstance(item, dict):
        raise ValueError("Each student item must be an object.")
    admission = str(item.get("portal_admission_no") or "").strip().upper()
    if not CANONICAL_ADMISSION_RE.fullmatch(admission):
        raise ValueError("portal_admission_no must use ALMIIC/YYYY/NNNN. Legacy admission numbers are not accepted as portal identities.")
    student = Student.objects.select_related("user").filter(user__login_id=admission).first()
    if not student:
        raise ValueError(f"No existing AL-MIIC student matches canonical admission number {admission}.")
    report_cards = item.get("results")
    if not isinstance(report_cards, list) or not report_cards:
        raise ValueError(f"{admission}: results must be a non-empty list.")
    for card in report_cards:
        if not isinstance(card, dict):
            raise ValueError(f"{admission}: each result must be an object.")
        for required in ("academic_session", "term", "subjects"):
            if required not in card:
                raise ValueError(f"{admission}: each result requires {required}.")
        if not isinstance(card["subjects"], list):
            raise ValueError(f"{admission}: subjects must be a list.")
        for subject in card["subjects"]:
            if not isinstance(subject, dict) or not str(subject.get("subject") or "").strip():
                raise ValueError(f"{admission}: every subject row requires a subject name.")
            for field in ("ca1", "ca2", "exam", "total"):
                _decimal_or_none(subject.get(field), field)
    return student



def _canonical_from_legacy(value):
    """Normalize legacy AL-MIIC/YYYY/serial identifiers; never use as a student identity without matching."""
    raw = str(value or "").strip().upper()
    match = re.fullmatch(r"AL[- ]?MIIC[/\-](\d{2,4})[/\-](\d{1,4})", raw)
    if match:
        year, serial = match.groups()
        year = ("20" + year) if len(year) == 2 else year
        return f"ALMIIC/{year}/{int(serial):04d}"
    return None


def _resolve_excel_student(source_admission):
    canonical = _canonical_from_legacy(source_admission)
    if canonical:
        return Student.objects.select_related("user").filter(user__login_id=canonical).first(), canonical
    raw = str(source_admission or "").strip()
    if raw.isdigit():
        serial = int(raw)
        # Numeric-only legacy IDs use the student's first enrolled session year.
        candidates = Student.objects.select_related("user").filter(user__login_id__regex=rf"^ALMIIC/\d{{4}}/{serial:04d}$")
        matches = []
        for student in candidates:
            first = student.enrollments.select_related("academic_session").order_by("academic_session__start_date").first()
            if not first:
                continue
            session_name = str(first.academic_session.name or "")
            year_match = re.search(r"(20\d{2}|\d{2})", session_name)
            if not year_match:
                start_date = getattr(first.academic_session, "start_date", None)
                year = str(start_date.year) if start_date else ""
            else:
                year = year_match.group(1)
                year = ("20" + year) if len(year) == 2 else year
            if student.user.login_id == f"ALMIIC/{year}/{serial:04d}":
                matches.append(student)
        if len(matches) == 1:
            return matches[0], matches[0].user.login_id
    return None, None


def _read_historical_xlsx(upload):
    """Convert the extractor's four-sheet workbook to the normalized import payload."""
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise ValueError("Excel import requires openpyxl to be installed.") from exc
    try:
        wb = load_workbook(upload, read_only=True, data_only=True)
    except Exception as exc:
        raise ValueError(f"Could not read the Excel workbook: {exc}") from exc
    required = {"Students", "Historical Results", "Term Summaries"}
    if not required.issubset(set(wb.sheetnames)):
        raise ValueError("Workbook must contain Students, Historical Results and Term Summaries worksheets.")
    def rows(sheet):
        iterator = sheet.iter_rows(values_only=True)
        headers = [str(v or "").strip() for v in next(iterator, ())]
        for values in iterator:
            yield {headers[i]: values[i] if i < len(values) else None for i in range(len(headers))}
    student_rows = {}
    for row in rows(wb["Students"]):
        sid = str(row.get("student_id") or "").strip()
        if not sid or str(row.get("extraction_status") or "").upper() != "SUCCESS":
            continue
        student_rows[sid] = row
    summaries = {}
    for row in rows(wb["Term Summaries"]):
        sid = str(row.get("student_id") or "").strip()
        if sid not in student_rows:
            continue
        key = (sid, str(row.get("academic_session") or "").strip(), str(row.get("term") or "").strip())
        summaries[key] = row
    grouped = {}
    for row in rows(wb["Historical Results"]):
        sid = str(row.get("student_id") or "").strip()
        if sid not in student_rows:
            continue
        session = str(row.get("academic_session") or "").strip()
        term = str(row.get("term") or "").strip()
        subject_name = str(row.get("subject") or "").strip()
        if not (session and term and subject_name):
            continue
        key = (sid, session, term)
        subject = {
            "subject": subject_name,
            "ca1": _decimal_or_none(row.get("ca1"), "ca1"),
            "ca2": _decimal_or_none(row.get("ca2"), "ca2"),
            "exam": _decimal_or_none(row.get("exam"), "exam"),
            "total": _decimal_or_none(row.get("total"), "total"),
            "record_status": str(row.get("record_status") or "AVAILABLE").upper(),
        }
        grouped.setdefault(key, []).append(subject)
    payload_by_sid = {}
    unresolved = []
    for sid, source in student_rows.items():
        student, canonical = _resolve_excel_student(source.get("admission_no"))
        if not student:
            unresolved.append({
                "student_id": sid,
                "source_admission_no": str(source.get("admission_no") or ""),
                "full_name": str(source.get("full_name") or ""),
                "reason": "No unique existing portal student matched the canonical admission-number rule."
            })
            continue
        result_cards = []
        for key, subjects in grouped.items():
            if key[0] != sid:
                continue
            summary = summaries.get(key, {})
            result_cards.append({
                "academic_session": key[1],
                "class_name": str(summary.get("class") or ""),
                "term": key[2],
                "original_total": summary.get("original_total"),
                "original_maximum": summary.get("original_maximum"),
                "subjects": subjects,
            })
        if result_cards:
            payload_by_sid[sid] = {
                "portal_admission_no": canonical,
                "source_student_id": sid,
                "source_admission_no": str(source.get("admission_no") or ""),
                "results": result_cards,
            }
    wb.close()
    return list(payload_by_sid.values()), unresolved, len(student_rows)



class HistoricalResultsImportJobsView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get(self, request):
        if not _is_super_admin(request.user):
            return Response({"success": False, "message": "SUPER_ADMIN access required."}, status=403)
        jobs = HistoricalResultsImportJob.objects.all()[:100]
        return Response({"success": True, "results": [self.serialize(job) for job in jobs]})

    def post(self, request):
        if not _is_super_admin(request.user):
            return Response({"success": False, "message": "SUPER_ADMIN access required."}, status=403)
        uploaded = request.FILES.get("file")
        unresolved = []
        if uploaded:
            if not uploaded.name.lower().endswith(".xlsx"):
                return Response({"success": False, "message": "Upload an .xlsx workbook."}, status=400)
            if uploaded.size > 50 * 1024 * 1024:
                return Response({"success": False, "message": "Workbook exceeds the 50 MB upload limit."}, status=400)
            try:
                students, unresolved, source_student_count = _read_historical_xlsx(uploaded)
            except ValueError as exc:
                return Response({"success": False, "message": str(exc)}, status=400)
            if unresolved:
                return Response({
                    "success": False,
                    "message": "Some students could not be matched. Resolve these identities before importing; no job was created.",
                    "source_student_count": source_student_count,
                    "matched_student_count": len(students),
                    "unmatched_students": unresolved[:500],
                    "unmatched_count": len(unresolved),
                }, status=400)
            if not students:
                return Response({"success": False, "message": "No successful student records with historical results were found."}, status=400)
        else:
            students = request.data.get("students")
            if not isinstance(students, list) or not students:
                return Response({"success": False, "message": "Upload an Excel workbook using the file field."}, status=400)
        if len(students) > 10000:
            return Response({"success": False, "message": "Maximum 10,000 student entries per import job."}, status=400)
        errors = []
        seen = set()
        for index, item in enumerate(students):
            try:
                student = _validate_student_payload(item)
                if student.pk in seen:
                    raise ValueError("Duplicate portal student in this import payload.")
                seen.add(student.pk)
            except ValueError as exc:
                errors.append({"index": index, "message": str(exc)})
        if errors:
            return Response({"success": False, "message": "Import validation failed.", "errors": errors[:100]}, status=400)
        job = HistoricalResultsImportJob.objects.create(
            source_name=str(request.data.get("source_name") or "Legacy platform")[:120],
            source_reference=str((uploaded.name if uploaded else request.data.get("source_reference")) or "")[:160],
            payload=students, total_students=len(students), created_by=request.user,
            chunk_size=3, status=HistoricalResultsImportJob.Status.READY,
        )
        return Response({"success": True, "data": self.serialize(job)}, status=201)

    @staticmethod
    def serialize(job):
        return {
            "job_id": str(job.pk), "source_name": job.source_name,
            "status": job.status, "total_students": job.total_students,
            "processed_students": job.processed_students,
            "failed_students": job.failed_students,
            "remaining_students": max(0, job.total_students-job.processed_students-job.failed_students),
            "chunk_size": 3, "failure_message": job.failure_message,
            "created_at": job.created_at, "completed_at": job.completed_at,
        }


class HistoricalResultsImportJobProcessNextView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, job_id):
        if not _is_super_admin(request.user):
            return Response({"success": False, "message": "SUPER_ADMIN access required."}, status=403)
        with transaction.atomic():
            job = HistoricalResultsImportJob.objects.select_for_update().filter(pk=job_id).first()
            if not job:
                return Response({"success": False, "message": "Import job not found."}, status=404)
            if job.status == HistoricalResultsImportJob.Status.COMPLETED:
                return Response({"success": True, "data": HistoricalResultsImportJobsView.serialize(job)})
            start = job.processed_students + job.failed_students
            batch = job.payload[start:start + 3]
            if not batch:
                job.status = HistoricalResultsImportJob.Status.COMPLETED
                job.completed_at = timezone.now()
                job.save(update_fields=["status", "completed_at", "updated_at"])
                return Response({"success": True, "data": HistoricalResultsImportJobsView.serialize(job)})
            try:
                # Savepoint guarantees that a failed 3-student chunk commits no partial rows.
                with transaction.atomic():
                    for item in batch:
                        student = _validate_student_payload(item)
                        admission = student.user.login_id
                        for card in item["results"]:
                            normalized = {
                                "academic_session": str(card["academic_session"]).strip(),
                                "class_name": str(card.get("class_name") or "").strip(),
                                "term": str(card["term"]).strip(),
                                "subjects": card["subjects"],
                                "original_total": card.get("original_total"),
                                "original_maximum": card.get("original_maximum"),
                            }
                            digest = hashlib.sha256(
                                json.dumps(normalized, sort_keys=True, default=str).encode()
                            ).hexdigest()
                            existing = HistoricalStudentTermResult.objects.filter(
                                student=student,
                                academic_session=normalized["academic_session"],
                                term=normalized["term"],
                            ).first()
                            if existing:
                                if existing.source_record_hash != digest:
                                    raise ValueError(
                                        f"{admission} {normalized['academic_session']} {normalized['term']} "
                                        "already exists with different data. Resolve the conflict before retrying."
                                    )
                                continue
                            HistoricalStudentTermResult.objects.create(
                                student=student,
                                canonical_admission_no=admission,
                                source_student_id=str(item.get("source_student_id") or "")[:100],
                                source_admission_no=str(item.get("source_admission_no") or "")[:100],
                                academic_session=normalized["academic_session"],
                                class_name=normalized["class_name"],
                                term=normalized["term"],
                                original_total=_decimal_or_none(normalized["original_total"], "original_total"),
                                original_maximum=_decimal_or_none(normalized["original_maximum"], "original_maximum"),
                                subjects=normalized["subjects"],
                                source_name=job.source_name,
                                source_record_hash=digest,
                                verification_reference="HIST-" + uuid.uuid4().hex[:20].upper(),
                                imported_by=request.user,
                                import_job=job,
                            )
            except Exception as exc:
                job.status = HistoricalResultsImportJob.Status.FAILED
                job.failure_message = str(exc)[:4000]
                job.save(update_fields=["status", "failure_message", "updated_at"])
                return Response({
                    "success": False,
                    "message": "Historical result batch failed; no partial changes were committed.",
                    "data": HistoricalResultsImportJobsView.serialize(job),
                    "error": str(exc),
                }, status=400)

            job.processed_students += len(batch)
            job.status = (
                HistoricalResultsImportJob.Status.COMPLETED
                if job.processed_students + job.failed_students >= job.total_students
                else HistoricalResultsImportJob.Status.PROCESSING
            )
            job.failure_message = ""
            if job.status == HistoricalResultsImportJob.Status.COMPLETED:
                job.completed_at = timezone.now()
            job.save(update_fields=[
                "processed_students", "status", "failure_message", "completed_at", "updated_at"
            ])
        return Response({"success": True, "data": HistoricalResultsImportJobsView.serialize(job)})


class HistoricalResultsImportJobStatusView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, job_id):
        if not _is_super_admin(request.user):
            return Response({"success": False, "message": "SUPER_ADMIN access required."}, status=403)
        job = HistoricalResultsImportJob.objects.filter(pk=job_id).first()
        if not job:
            return Response({"success": False, "message": "Import job not found."}, status=404)
        return Response({"success": True, "data": HistoricalResultsImportJobsView.serialize(job)})


class StudentHistoricalResultsView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, student_id):
        student = Student.objects.select_related("user").filter(pk=student_id).first()
        if not student:
            return Response({"success": False, "message": "Student not found."}, status=404)
        user = request.user
        allowed = _is_super_admin(user) or user.is_superuser
        if not allowed and has_role(user, "STUDENT"):
            allowed = getattr(user, "student_profile", None) == student
        if not allowed and has_role(user, "PARENT"):
            allowed = StudentGuardian.objects.filter(student=student, guardian=user).exists()
        if not allowed and has_role(user, "ADMIN"):
            allowed = True
        if not allowed:
            return Response({"success": False, "message": "You are not authorised to view these historical results."}, status=403)
        records = HistoricalStudentTermResult.objects.filter(student=student).order_by("-academic_session", "term")
        return Response({"success": True, "data": [{
            "id": str(row.pk), "admission_no": row.canonical_admission_no,
            "academic_session": row.academic_session, "class_name": row.class_name,
            "term": row.term, "original_total": str(row.original_total) if row.original_total is not None else None,
            "original_maximum": str(row.original_maximum) if row.original_maximum is not None else None,
            "subjects": row.subjects, "source_name": row.source_name,
            "verification_reference": row.verification_reference,
            "imported_at": row.imported_at,
        } for row in records]})


class HistoricalResultPublicVerificationView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request, reference):
        row = HistoricalStudentTermResult.objects.select_related("student", "student__user").filter(verification_reference=reference).first()
        if not row:
            return Response({"success": False, "message": "Historical result not found."}, status=404)
        return Response({"success": True, "data": {
            "verification_reference": row.verification_reference,
            "status": "VERIFIED_HISTORICAL_IMPORT",
            "student_name": row.student.user.get_full_name(),
            "admission_no": row.canonical_admission_no,
            "academic_session": row.academic_session, "class_name": row.class_name,
            "term": row.term, "source_name": row.source_name,
            "imported_at": row.imported_at,
        }})
