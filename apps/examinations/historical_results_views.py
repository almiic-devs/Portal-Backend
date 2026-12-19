import hashlib
import json
import re
import unicodedata
import uuid
import io
from decimal import Decimal, InvalidOperation
from xml.sax.saxutils import escape

from django.db import transaction, IntegrityError
from django.db.models import Prefetch
from django.conf import settings
from django.http import HttpResponse
from django.utils import timezone
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status, permissions
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser

from apps.accounts.role_utils import has_role
from apps.students.models import Student, StudentGuardian, StudentEnrollment
from apps.academics.models import SchoolSettings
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


def _json_safe(value):
    """Convert Decimal values recursively before storing nested data in JSONFields."""
    if isinstance(value, Decimal):
        # Keep the exact decimal representation; do not round scores through float.
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _validate_student_payload(item, student_lookup=None):
    if not isinstance(item, dict):
        raise ValueError("Each student item must be an object.")
    admission = str(item.get("portal_admission_no") or "").strip().upper()
    if not CANONICAL_ADMISSION_RE.fullmatch(admission):
        raise ValueError("portal_admission_no must use ALMIIC/YYYY/NNNN. Legacy admission numbers are not accepted as portal identities.")
    if student_lookup is not None:
        student = student_lookup.get(admission)
    else:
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
    """Normalize legacy AL-MIIC and known AMIIC-typo identifiers; always match an existing portal student."""
    raw = str(value or "").strip().upper()
    match = re.fullmatch(r"(?:AL[- ]?MIIC|AMIIC)[/\-](\d{2,4})[/\-](\d{1,4})", raw)
    if match:
        year, serial = match.groups()
        year = ("20" + year) if len(year) == 2 else year
        return f"ALMIIC/{year}/{int(serial):04d}"
    return None


def _normalize_identity_name(value):
    """Normalize a person's name for strict, order-independent exact matching."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    tokens = re.findall(r"[a-z0-9]+", text.casefold())
    return tuple(sorted(tokens))


def _build_excel_student_lookup(source_admissions):
    """
    Bulk-load canonical students and their first enrollment.

    Numeric-only legacy admission numbers are indexed as candidate lists,
    because the same serial may legitimately occur in different admission years.
    The source student's exact normalized full name is used only to disambiguate
    multiple candidates; fuzzy matching is deliberately not used.
    """
    canonical_inputs = set()
    numeric_inputs = set()
    for value in source_admissions:
        canonical = _canonical_from_legacy(value)
        if canonical:
            canonical_inputs.add(canonical)
        else:
            raw = str(value or "").strip()
            if raw.isdigit():
                numeric_inputs.add(f"{int(raw):04d}")

    if not canonical_inputs and not numeric_inputs:
        return {"canonical": {}, "numeric": {}}

    students = (
        Student.objects
        .filter(user__login_id__startswith="ALMIIC/")
        .select_related("user")
        .prefetch_related(Prefetch(
            "enrollments",
            queryset=StudentEnrollment.objects.select_related("academic_session").order_by(
                "academic_session__start_date", "enrollment_date", "created_at"
            ),
            to_attr="_historical_ordered_enrollments",
        ))
    )

    by_canonical = {}
    by_numeric = {}
    for student in students:
        login_id = str(student.user.login_id or "").strip().upper()
        match = re.fullmatch(r"ALMIIC/(\d{4})/(\d{4})", login_id)
        if not match:
            continue
        year, serial = match.groups()
        if login_id in canonical_inputs:
            by_canonical[login_id] = student

        if serial not in numeric_inputs:
            continue

        enrollments = getattr(student, "_historical_ordered_enrollments", [])
        if not enrollments:
            continue

        first = enrollments[0]
        session_name = str(getattr(first.academic_session, "name", "") or "")
        year_match = re.search(r"(20\d{2}|\d{2})", session_name)
        if year_match:
            first_year = year_match.group(1)
            first_year = ("20" + first_year) if len(first_year) == 2 else first_year
        else:
            start_date = getattr(first.academic_session, "start_date", None)
            first_year = str(start_date.year) if start_date else ""

        # Retain only records whose canonical year agrees with first enrollment.
        if first_year == year:
            by_numeric.setdefault(serial, []).append(student)

    return {"canonical": by_canonical, "numeric": by_numeric}


def _resolve_excel_student(source_admission, source_full_name="", student_lookup=None):
    canonical = _canonical_from_legacy(source_admission)
    raw = str(source_admission or "").strip()
    lookup = student_lookup or {"canonical": {}, "numeric": {}}

    if canonical:
        student = lookup.get("canonical", {}).get(canonical)
        if student:
            return student, student.user.login_id, ""
        return None, None, "No existing portal student has the normalized canonical admission number."

    if raw.isdigit():
        serial = f"{int(raw):04d}"
        candidates = lookup.get("numeric", {}).get(serial, [])
        if len(candidates) == 1:
            student = candidates[0]
            return student, student.user.login_id, ""

        if len(candidates) > 1:
            source_name = _normalize_identity_name(source_full_name)
            if source_name:
                exact_matches = []
                for candidate in candidates:
                    candidate_name = _normalize_identity_name(
                        " ".join(filter(None, [
                            candidate.first_name,
                            candidate.middle_name,
                            candidate.last_name,
                        ]))
                    )
                    if candidate_name == source_name:
                        exact_matches.append(candidate)
                if len(exact_matches) == 1:
                    student = exact_matches[0]
                    return student, student.user.login_id, ""
            return None, None, (
                f"Numeric serial {serial} matches {len(candidates)} portal students across admission years; "
                "the source full name did not uniquely identify one exact match."
            )

        return None, None, (
            f"No portal student with serial {serial} and a canonical year matching the student's first enrollment was found."
        )

    return None, None, "Admission number is neither a recognized formatted identifier nor a numeric-only serial."


def _read_historical_xlsx(upload):
    """Convert the extractor workbook using bulk identity resolution and linear grouping."""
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

    try:
        student_rows = {}
        for row in rows(wb["Students"]):
            sid = str(row.get("student_id") or "").strip()
            if not sid or str(row.get("extraction_status") or "").upper() != "SUCCESS":
                continue
            student_rows[sid] = row

        # Resolve all source admission numbers in one bulk lookup.
        student_lookup = _build_excel_student_lookup(
            row.get("admission_no") for row in student_rows.values()
        )

        summaries = {}
        for row in rows(wb["Term Summaries"]):
            sid = str(row.get("student_id") or "").strip()
            if sid not in student_rows:
                continue
            key = (sid, str(row.get("academic_session") or "").strip(), str(row.get("term") or "").strip())
            summaries[key] = row

        # Group by student first. The previous nested scan revisited every
        # historical result group for every student (O(students × result groups)).
        grouped_by_student = {}
        for row in rows(wb["Historical Results"]):
            sid = str(row.get("student_id") or "").strip()
            if sid not in student_rows:
                continue
            session = str(row.get("academic_session") or "").strip()
            term = str(row.get("term") or "").strip()
            subject_name = str(row.get("subject") or "").strip()
            if not (session and term and subject_name):
                continue
            key = (session, term)
            subject = {
                "subject": subject_name,
                "ca1": _decimal_or_none(row.get("ca1"), "ca1"),
                "ca2": _decimal_or_none(row.get("ca2"), "ca2"),
                "exam": _decimal_or_none(row.get("exam"), "exam"),
                "total": _decimal_or_none(row.get("total"), "total"),
                "record_status": str(row.get("record_status") or "AVAILABLE").upper(),
            }
            grouped_by_student.setdefault(sid, {}).setdefault(key, []).append(subject)

        payload = []
        unresolved = []
        for sid, source in student_rows.items():
            student, canonical, match_reason = _resolve_excel_student(source.get("admission_no"), source.get("full_name"), student_lookup)
            if not student:
                unresolved.append({
                    "student_id": sid,
                    "source_admission_no": str(source.get("admission_no") or ""),
                    "full_name": str(source.get("full_name") or ""),
                    "reason": match_reason
                })
                continue

            result_cards = []
            for (session, term), subjects in grouped_by_student.get(sid, {}).items():
                summary = summaries.get((sid, session, term), {})
                result_cards.append({
                    "academic_session": session,
                    "class_name": str(summary.get("class") or ""),
                    "term": term,
                    "original_total": summary.get("original_total"),
                    "original_maximum": summary.get("original_maximum"),
                    "subjects": subjects,
                })
            if result_cards:
                payload.append({
                    "portal_admission_no": canonical,
                    "source_student_id": sid,
                    "source_admission_no": str(source.get("admission_no") or ""),
                    "results": result_cards,
                })
        return payload, unresolved, len(student_rows)
    finally:
        wb.close()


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
            # Unmatched source students are deliberately skipped. Only students
            # confidently matched to existing portal identities enter the job.
            # Keep the unresolved identities in the creation response so the
            # SUPER_ADMIN can see exactly what was skipped; do not create accounts
            # or guess identities.
            if not students:
                return Response({
                    "success": False,
                    "message": "No historical results could be matched to existing portal students. No import job was created.",
                    "source_student_count": source_student_count,
                    "matched_student_count": 0,
                    "unmatched_students": unresolved[:500],
                    "unmatched_count": len(unresolved),
                }, status=400)
        else:
            students = request.data.get("students")
            if not isinstance(students, list) or not students:
                return Response({"success": False, "message": "Upload an Excel workbook using the file field."}, status=400)
        if len(students) > 10000:
            return Response({"success": False, "message": "Maximum 10,000 student entries per import job."}, status=400)
        validation_skipped = []
        valid_students = []
        seen = set()
        admission_numbers = {
            str(item.get("portal_admission_no") or "").strip().upper()
            for item in students if isinstance(item, dict)
        }
        validation_student_lookup = {
            str(student.user.login_id or "").strip().upper(): student
            for student in Student.objects.select_related("user").filter(
                user__login_id__in=admission_numbers
            )
        }
        for index, item in enumerate(students):
            try:
                student = _validate_student_payload(item, validation_student_lookup)
                if student.pk in seen:
                    raise ValueError("Duplicate portal student in this import payload.")
                seen.add(student.pk)
                valid_students.append(item)
            except (ValueError, TypeError, KeyError) as exc:
                validation_skipped.append({
                    "student_id": str(item.get("source_student_id") or "") if isinstance(item, dict) else "",
                    "source_admission_no": str(item.get("source_admission_no") or item.get("portal_admission_no") or "") if isinstance(item, dict) else "",
                    "full_name": str(item.get("full_name") or "") if isinstance(item, dict) else "",
                    "reason": str(exc),
                    "payload_index": index,
                })

        # Do not let one malformed or duplicate source row block the other
        # valid students. Each accepted student payload is still validated in
        # full before any job is created.
        if not valid_students:
            skipped_all = unresolved + validation_skipped
            return Response({
                "success": False,
                "message": "No valid matched student records remain after validation. No import job was created.",
                "source_student_count": source_student_count if uploaded else len(students),
                "matched_student_count": 0,
                "skipped_student_count": len(skipped_all),
                "skipped_students": skipped_all[:500],
                "unmatched_count": len(skipped_all),
            }, status=400)

        students = valid_students
        skipped_students = unresolved + validation_skipped
        job = HistoricalResultsImportJob.objects.create(
            source_name=str(request.data.get("source_name") or "Legacy platform")[:120],
            source_reference=str((uploaded.name if uploaded else request.data.get("source_reference")) or "")[:160],
            payload=_json_safe(students), total_students=len(students), created_by=request.user,
            chunk_size=3, status=HistoricalResultsImportJob.Status.READY,
        )
        response_data = {
            "success": True,
            "data": self.serialize(job),
        }
        if uploaded:
            response_data.update({
                "source_student_count": source_student_count,
                "matched_student_count": len(students),
                "skipped_student_count": len(skipped_students),
                "skipped_students": skipped_students[:500],
                "message": (
                    f"Import job created for {len(students)} valid matched students. "
                    f"{len(skipped_students)} unmatched or invalid student records were skipped."
                    if skipped_students else
                    f"Import job created for all {len(students)} matched students."
                ),
            })
        return Response(response_data, status=201)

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
                                subjects=_json_safe(normalized["subjects"]),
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
        response = Response({"success": True, "data": {
            "verification_reference": row.verification_reference,
            "status": "VERIFIED_HISTORICAL_IMPORT",
            "student_name": row.student.user.get_full_name(),
            "admission_no": row.canonical_admission_no,
            "academic_session": row.academic_session, "class_name": row.class_name,
            "term": row.term, "source_name": row.source_name,
            "imported_at": row.imported_at,
        }})
        response["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response["Pragma"] = "no-cache"
        return response


class MyHistoricalResultsView(APIView):
    """Return historical results belonging to the authenticated student or linked children."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        students = Student.objects.none()

        if _is_super_admin(user) or has_role(user, "ADMIN"):
            requested_student = request.query_params.get("student_id")
            students = Student.objects.all()
            if requested_student:
                students = students.filter(pk=requested_student)
        elif has_role(user, "STUDENT"):
            students = Student.objects.filter(user=user)
        elif has_role(user, "PARENT"):
            linked_ids = StudentGuardian.objects.filter(guardian=user).values_list("student_id", flat=True)
            students = Student.objects.filter(pk__in=linked_ids)
        else:
            return Response(
                {"success": False, "message": "You are not authorised to view historical results."},
                status=403,
            )

        records = (
            HistoricalStudentTermResult.objects
            .filter(student__in=students)
            .select_related("student", "student__user")
            .order_by("student__user__last_name", "student__user__first_name", "-academic_session", "term")
        )
        data = []
        for row in records:
            data.append({
                "id": str(row.pk),
                "student_id": str(row.student_id),
                "student_name": row.student.user.get_full_name(),
                "admission_no": row.canonical_admission_no,
                "academic_session": row.academic_session,
                "class_name": row.class_name,
                "term": row.term,
                "original_total": str(row.original_total) if row.original_total is not None else None,
                "original_maximum": str(row.original_maximum) if row.original_maximum is not None else None,
                "subjects": row.subjects,
                "source_name": row.source_name,
                "verification_reference": row.verification_reference,
                "imported_at": row.imported_at,
            })
        return Response({"success": True, "data": data})


class HistoricalResultDownloadView(APIView):
    """Generate a printable PDF snapshot for an authorised historical record."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, record_id):
        row = HistoricalStudentTermResult.objects.select_related(
            "student", "student__user"
        ).filter(pk=record_id).first()
        if not row:
            return Response({"success": False, "message": "Historical result not found."}, status=404)

        user = request.user
        allowed = _is_super_admin(user) or user.is_superuser
        if not allowed and has_role(user, "STUDENT"):
            allowed = getattr(user, "student_profile", None) == row.student
        if not allowed and has_role(user, "PARENT"):
            allowed = StudentGuardian.objects.filter(student=row.student, guardian=user).exists()
        if not allowed and has_role(user, "ADMIN"):
            allowed = True
        if not allowed:
            return Response({"success": False, "message": "You are not authorised to download this historical result."}, status=403)

        school_settings = SchoolSettings.objects.first()
        school_name = (getattr(school_settings, "school_name", "") or "Al-Mawrid Islamic International College").strip()
        school_address = (getattr(school_settings, "address", "") or "").strip()
        school_phone = (getattr(school_settings, "phone_number", "") or "").strip()
        school_email = (getattr(school_settings, "contact_email", "") or "").strip()
        school_logo_bytes = None
        logo_field = getattr(school_settings, "logo", None) if school_settings else None
        if logo_field:
            try:
                logo_field.open("rb")
                school_logo_bytes = logo_field.read()
                logo_field.close()
            except Exception:
                school_logo_bytes = None
        if not school_logo_bytes:
            try:
                from .reports import _report_card_school_logo_bytes
                school_logo_bytes = _report_card_school_logo_bytes()
            except Exception:
                school_logo_bytes = None

        try:
            from reportlab.lib import colors
            from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
            from reportlab.lib.pagesizes import A4
            from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
            from reportlab.lib.units import mm
            from reportlab.lib.utils import ImageReader
            from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image
            from reportlab.graphics.barcode.qr import QrCodeWidget
            from reportlab.graphics.shapes import Drawing
            import io

            public_base = str(getattr(settings, "PUBLIC_PORTAL_URL", None) or "https://portal.almawrid.com.ng").rstrip("/")
            verify_url = f"{public_base}/verify-historical-result/{row.verification_reference}"
            qr_widget = QrCodeWidget(verify_url, barLevel="Q")
            bounds = qr_widget.getBounds()
            qr_size = 29 * mm
            drawing = Drawing(qr_size, qr_size, transform=[qr_size/(bounds[2]-bounds[0]), 0, 0, qr_size/(bounds[3]-bounds[1]), 0, 0])
            drawing.add(qr_widget)

            buffer = io.BytesIO()
            doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=17*mm, leftMargin=17*mm, topMargin=16*mm, bottomMargin=16*mm)
            styles = getSampleStyleSheet()
            styles.add(ParagraphStyle(name="SchoolTitle", parent=styles["Title"], fontName="Helvetica-Bold", fontSize=15, leading=19, textColor=colors.HexColor("#17365D"), alignment=TA_CENTER, spaceAfter=3))
            styles.add(ParagraphStyle(name="SubTitle", parent=styles["Normal"], fontSize=9, leading=12, textColor=colors.HexColor("#64748B"), alignment=TA_CENTER))
            styles.add(ParagraphStyle(name="SectionHead", parent=styles["Heading2"], fontSize=10, leading=13, textColor=colors.HexColor("#17365D"), spaceBefore=10, spaceAfter=6))
            styles.add(ParagraphStyle(name="SchoolContact", parent=styles["Normal"], fontSize=7, leading=8.5, textColor=colors.HexColor("#64748B")))
            styles.add(ParagraphStyle(name="SmallMuted", parent=styles["Normal"], fontSize=7, leading=9, textColor=colors.HexColor("#64748B")))
            contact_lines = [value for value in (
                school_address,
                "  •  ".join(value for value in (
                    f"Tel: {school_phone}" if school_phone else "",
                    f"Email: {school_email}" if school_email else "",
                ) if value),
            ) if value]
            identity_content = [
                Paragraph(escape(school_name.upper()), styles["SchoolTitle"]),
                *[Paragraph(escape(line), styles["SchoolContact"]) for line in contact_lines],
                Paragraph("HISTORICAL ACADEMIC RESULT", styles["SubTitle"]),
            ]
            logo_content = Paragraph("<b>AL-MIIC</b>", styles["SubTitle"])
            if school_logo_bytes:
                try:
                    logo_image = Image(io.BytesIO(school_logo_bytes), width=22*mm, height=22*mm, kind="proportional")
                    logo_content = logo_image
                except Exception:
                    pass
            header = Table([[logo_content, identity_content]], colWidths=[27*mm, 149*mm])
            header.setStyle(TableStyle([
                ("VALIGN",(0,0),(-1,-1),"MIDDLE"),
                ("ALIGN",(0,0),(0,0),"CENTER"),
                ("LINEBELOW",(0,0),(-1,-1),1.2,colors.HexColor("#C6A34A")),
                ("BOTTOMPADDING",(0,0),(-1,-1),8),
                ("LEFTPADDING",(0,0),(-1,-1),4),
                ("RIGHTPADDING",(0,0),(-1,-1),4),
            ]))
            story = [header, Spacer(1, 8*mm)]
            student_name = row.student.user.get_full_name() or str(row.student)
            info = [
                ["Student", student_name, "Admission No.", row.canonical_admission_no],
                ["Academic Session", row.academic_session, "Term", row.term],
                ["Class", row.class_name or "—", "Record Type", "Historical archive"],
            ]
            info_table = Table(info, colWidths=[27*mm, 58*mm, 27*mm, 58*mm])
            info_table.setStyle(TableStyle([
                ("BACKGROUND",(0,0),(0,-1),colors.HexColor("#EEF3F8")),
                ("BACKGROUND",(2,0),(2,-1),colors.HexColor("#EEF3F8")),
                ("TEXTCOLOR",(0,0),(0,-1),colors.HexColor("#17365D")),
                ("TEXTCOLOR",(2,0),(2,-1),colors.HexColor("#17365D")),
                ("FONTNAME",(0,0),(0,-1),"Helvetica-Bold"),("FONTNAME",(2,0),(2,-1),"Helvetica-Bold"),
                ("FONTNAME",(1,0),(1,-1),"Helvetica"),("FONTNAME",(3,0),(3,-1),"Helvetica"),
                ("FONTSIZE",(0,0),(-1,-1),8),("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#D7E0EA")),
                ("VALIGN",(0,0),(-1,-1),"MIDDLE"),("TOPPADDING",(0,0),(-1,-1),7),("BOTTOMPADDING",(0,0),(-1,-1),7),
            ]))
            story.extend([info_table, Paragraph("SUBJECT PERFORMANCE", styles["SectionHead"])])
            subject_rows = [["Subject", "CA 1", "CA 2", "Examination", "Total"]]
            for subject in (row.subjects or []):
                subject_rows.append([
                    str(subject.get("subject") or subject.get("subject_name") or "—"),
                    str(subject.get("ca1") if subject.get("ca1") is not None else "—"),
                    str(subject.get("ca2") if subject.get("ca2") is not None else "—"),
                    str(subject.get("exam") if subject.get("exam") is not None else "—"),
                    str(subject.get("total") if subject.get("total") is not None else "—"),
                ])
            scores = Table(subject_rows, repeatRows=1, colWidths=[78*mm, 22*mm, 22*mm, 28*mm, 20*mm])
            scores.setStyle(TableStyle([
                ("BACKGROUND",(0,0),(-1,0),colors.HexColor("#17365D")),("TEXTCOLOR",(0,0),(-1,0),colors.white),
                ("FONTNAME",(0,0),(-1,0),"Helvetica-Bold"),("FONTNAME",(0,1),(-1,-1),"Helvetica"),
                ("FONTSIZE",(0,0),(-1,-1),8),("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#D7E0EA")),
                ("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#F5F8FB")]),
                ("ALIGN",(1,0),(-1,-1),"RIGHT"),("VALIGN",(0,0),(-1,-1),"MIDDLE"),
                ("TOPPADDING",(0,0),(-1,-1),6),("BOTTOMPADDING",(0,0),(-1,-1),6),
            ]))
            story.extend([scores, Spacer(1, 7*mm)])
            total_text = f"{row.original_total if row.original_total is not None else '—'} / {row.original_maximum if row.original_maximum is not None else '—'}"
            footer_data = [[
                Paragraph(f"<b>Original term total</b><br/>{total_text}<br/><br/><b>Verification reference</b><br/>{row.verification_reference}<br/><br/>Scan the QR code to verify that this record exists in the AL-MIIC historical archive.", styles["Normal"]),
                drawing,
            ]]
            footer = Table(footer_data, colWidths=[135*mm, 35*mm])
            footer.setStyle(TableStyle([("VALIGN",(0,0),(-1,-1),"MIDDLE"),("BOX",(0,0),(-1,-1),0.6,colors.HexColor("#C6A34A")),("BACKGROUND",(0,0),(-1,-1),colors.HexColor("#FFFCF3")),("LEFTPADDING",(0,0),(-1,-1),8),("RIGHTPADDING",(0,0),(-1,-1),8),("TOPPADDING",(0,0),(-1,-1),8),("BOTTOMPADDING",(0,0),(-1,-1),8)]))
            story.extend([footer, Spacer(1, 4*mm), Paragraph(
                "This is a historical record imported from a previous school results platform. QR verification confirms its presence in the AL-MIIC historical archive; it does not independently authenticate the original issuing platform's records.",
                styles["SmallMuted"]
            )])
            def draw_page_footer(canvas, document):
                canvas.saveState()
                canvas.setStrokeColor(colors.HexColor("#D7E0EA"))
                canvas.setLineWidth(0.5)
                canvas.line(17*mm, 12*mm, A4[0]-17*mm, 12*mm)
                canvas.setFont("Helvetica", 7)
                canvas.setFillColor(colors.HexColor("#64748B"))
                canvas.drawString(17*mm, 8*mm, school_name)
                canvas.drawRightString(A4[0]-17*mm, 8*mm, f"Page {document.page}")
                canvas.restoreState()
            doc.build(story, onFirstPage=draw_page_footer, onLaterPages=draw_page_footer)
            response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
            response["Content-Disposition"] = f'attachment; filename="Historical_Result_{row.canonical_admission_no.replace("/", "-")}_{row.academic_session.replace("/", "-")}_{row.term.replace(" ", "_")}.pdf"'
            response["Cache-Control"] = "no-store"
            return response
        except Exception as exc:
            return Response({"success": False, "message": "Unable to generate the historical result PDF.", "error": str(exc)}, status=500)
