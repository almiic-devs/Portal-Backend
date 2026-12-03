from io import BytesIO

from django.http import HttpResponse
from rest_framework import permissions, status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password
from django.db import transaction
from django.db.models.functions import Lower
from datetime import date, datetime

from apps.accounts.permissions import IsAdminOrSuperAdmin
from .importers import (
    MAX_UPLOAD_BYTES, commit_enrolment_chunk, commit_student_master_chunk,
    file_fingerprint, serialise_preview, student_import_temporary_password,
    validate_enrolments, validate_student_master,
)
from .models import Student, StudentImportBatch
from openpyxl import Workbook


class AdminImportAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]
    parser_classes = [MultiPartParser, FormParser]

    def get_file(self, request):
        uploaded = request.FILES.get('file')
        if not uploaded:
            return None, Response({'success': False, 'message': 'Attach an .xlsx workbook in the file field.'}, status=status.HTTP_400_BAD_REQUEST)
        if uploaded.size > MAX_UPLOAD_BYTES:
            return None, Response({'success': False, 'message': 'The workbook exceeds the 10 MB upload limit.'}, status=status.HTTP_400_BAD_REQUEST)
        if not uploaded.name.lower().endswith('.xlsx'):
            return None, Response({'success': False, 'message': 'Only .xlsx workbooks are supported.'}, status=status.HTTP_400_BAD_REQUEST)
        content = uploaded.read()
        return (uploaded, content), None


class StudentImportTemplateView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    def get(self, request):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = 'Student Master'
        sheet.append([
            'S/N', 'Login ID / Admission Number', 'First Name', 'Middle Name', 'Last Name',
            'Date of Birth', 'Gender', 'State of Origin', 'Nationality', 'LGA',
            'Residential Address', 'Admission Date',
        ])
        return self._response(workbook, 'student_master_import_template.xlsx')

    @staticmethod
    def _response(workbook, filename):
        output = BytesIO()
        workbook.save(output)
        response = HttpResponse(
            output.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response


class EnrolmentImportTemplateView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    def get(self, request):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = 'Annual Enrolments'
        sheet.append([
            'S/N', 'Admission Number', 'Academic Session', 'Class', 'Section',
            'Academic Track', 'Enrolment Date',
        ])
        return StudentImportTemplateView._response(workbook, 'annual_enrolment_import_template.xlsx')


class StudentMasterImportPreviewView(AdminImportAPIView):
    """Validate once and persist the clean payload for a later one-click import."""

    @staticmethod
    def _payload(records):
        payload = []
        for source in records:
            row = {}
            for key, value in source.items():
                if isinstance(value, (date, datetime)):
                    row[key] = value.isoformat()
                elif key == 'errors':
                    row[key] = []
                else:
                    row[key] = value
            payload.append(row)
        return payload

    @staticmethod
    def _progress(batch):
        percent = round((batch.processed_rows / batch.total_rows) * 100, 1) if batch.total_rows else 0
        return {
            'batch_id': str(batch.pk), 'status': batch.status,
            'total_rows': batch.total_rows, 'processed_rows': batch.processed_rows,
            'created_count': batch.created_count, 'error_count': batch.error_count,
            'progress_percent': percent,
        }

    def post(self, request):
        uploaded_pair, error_response = self.get_file(request)
        if error_response:
            return error_response
        uploaded, content = uploaded_pair
        fingerprint = file_fingerprint(content)
        batch = StudentImportBatch.objects.filter(
            import_type=StudentImportBatch.ImportType.STUDENT_MASTER,
            fingerprint=fingerprint,
        ).first()
        processed_ids = (batch.summary or {}).get('processed_login_ids', []) if batch else []

        try:
            records = validate_student_master(content, allow_existing_login_ids=processed_ids)
            summary = serialise_preview(records, 'STUDENT_MASTER')
        except ValueError as exc:
            return Response({'success': False, 'message': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        if summary['error_count']:
            return Response({
                'success': True,
                'message': 'Validation found rows that need correction. No import job was created.',
                'fingerprint': fingerprint, 'filename': uploaded.name,
                'already_imported': False, 'data': summary,
            })

        User = get_user_model()
        completed_batch_is_still_present = False
        if batch and batch.status == StudentImportBatch.Status.COMPLETED:
            # Allow a deliberate test re-import only if all previously imported accounts
            # have actually been removed. Existing accounts remain protected from duplicates.
            completed_batch_is_still_present = (
                User.objects.annotate(normalized_login_id=Lower('login_id'))
                .filter(normalized_login_id__in=processed_ids).exists()
                if processed_ids else True
            )

        if batch and batch.status == StudentImportBatch.Status.COMPLETED and completed_batch_is_still_present:
            summary['can_commit'] = False
            return Response({
                'success': True,
                'message': 'This workbook has already been imported. Its student accounts still exist.',
                'fingerprint': fingerprint, 'filename': uploaded.name,
                'batch_id': str(batch.pk), 'already_imported': True,
                'import_progress': self._progress(batch), 'data': summary,
            })

        payload = self._payload(records)
        with transaction.atomic():
            if batch is None:
                batch = StudentImportBatch.objects.create(
                    import_type=StudentImportBatch.ImportType.STUDENT_MASTER,
                    filename=uploaded.name[:255], fingerprint=fingerprint,
                    status=StudentImportBatch.Status.VALIDATED,
                    total_rows=len(records), created_count=0, processed_rows=0,
                    error_count=0, payload=payload,
                    summary={'processed_login_ids': [], 'failure_message': ''},
                    uploaded_by=request.user,
                )
            else:
                batch = StudentImportBatch.objects.select_for_update().get(pk=batch.pk)
                if batch.status == StudentImportBatch.Status.COMPLETED and not completed_batch_is_still_present:
                    batch.status = StudentImportBatch.Status.VALIDATED
                    batch.processed_rows = 0
                    batch.created_count = 0
                    batch.error_count = 0
                    batch.summary = {'processed_login_ids': [], 'failure_message': ''}
                elif batch.processed_rows == 0 and batch.status in [
                    StudentImportBatch.Status.FAILED,
                    StudentImportBatch.Status.VALIDATED,
                ]:
                    batch.status = StudentImportBatch.Status.VALIDATED
                    batch.summary = {**(batch.summary or {}), 'processed_login_ids': [], 'failure_message': ''}
                batch.filename = uploaded.name[:255]
                batch.total_rows = len(records)
                batch.payload = payload
                batch.save(update_fields=[
                    'status', 'processed_rows', 'created_count', 'error_count',
                    'summary', 'filename', 'total_rows', 'payload', 'updated_at',
                ])

        return Response({
            'success': True,
            'message': 'Workbook validated and securely staged. No student accounts have been created yet.',
            'fingerprint': fingerprint, 'filename': uploaded.name,
            'batch_id': str(batch.pk), 'already_imported': False,
            'import_progress': self._progress(batch), 'data': summary,
        })


class StudentMasterImportCommitView(APIView):
    """Start/resume a staged import; the workbook is never uploaded a second time."""
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]
    parser_classes = [JSONParser, FormParser]

    @staticmethod
    def _progress(batch):
        percent = round((batch.processed_rows / batch.total_rows) * 100, 1) if batch.total_rows else 100
        return {
            'batch_id': str(batch.pk), 'status': batch.status,
            'total_rows': batch.total_rows, 'processed_rows': batch.processed_rows,
            'created_count': batch.created_count, 'error_count': batch.error_count,
            'progress_percent': percent,
            'complete': batch.status == StudentImportBatch.Status.COMPLETED,
            'next_offset': batch.processed_rows,
            'message': (batch.summary or {}).get('failure_message') or 'Import staged successfully.',
        }

    def post(self, request):
        batch_id = request.data.get('batch_id')
        fingerprint = str(request.data.get('fingerprint') or '')
        query = StudentImportBatch.objects.filter(
            import_type=StudentImportBatch.ImportType.STUDENT_MASTER,
        ).only(
            'id', 'import_type', 'fingerprint', 'status', 'total_rows',
            'processed_rows', 'created_count', 'error_count', 'summary',
        )
        batch = query.filter(pk=batch_id).first() if batch_id else query.filter(fingerprint=fingerprint).first()
        if not batch:
            return Response({'success': False, 'message': 'The validated import job was not found. Upload and validate the workbook again.'}, status=status.HTTP_404_NOT_FOUND)
        if fingerprint and batch.fingerprint != fingerprint:
            return Response({'success': False, 'message': 'The workbook fingerprint does not match this validated import job.'}, status=status.HTTP_409_CONFLICT)
        if batch.status == StudentImportBatch.Status.COMPLETED:
            return Response({'success': False, 'message': 'This import is already completed.', **self._progress(batch)}, status=status.HTTP_409_CONFLICT)
        if not batch.payload and batch.processed_rows < batch.total_rows:
            return Response({'success': False, 'message': 'The validated import payload is missing. Upload and validate the workbook again.'}, status=status.HTTP_409_CONFLICT)
        if batch.status in [StudentImportBatch.Status.VALIDATED, StudentImportBatch.Status.FAILED]:
            batch.status = StudentImportBatch.Status.QUEUED
            batch.error_count = 0
            batch.summary = {**(batch.summary or {}), 'failure_message': ''}
            batch.save(update_fields=['status', 'error_count', 'summary', 'updated_at'])
        return Response({'success': True, **self._progress(batch)}, status=status.HTTP_202_ACCEPTED)


class StudentMasterImportProcessChunkView(APIView):
    """Process one short chunk from the payload already stored in PostgreSQL."""
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]
    parser_classes = [JSONParser, FormParser]

    @staticmethod
    def _restore_dates(records):
        restored = []
        for source in records:
            row = dict(source)
            for field in ('date_of_birth', 'admission_date'):
                value = row.get(field)
                row[field] = date.fromisoformat(value) if value else None
            restored.append(row)
        return restored

    @staticmethod
    def _response(batch, message=None):
        percent = round((batch.processed_rows / batch.total_rows) * 100, 1) if batch.total_rows else 100
        complete = batch.status == StudentImportBatch.Status.COMPLETED
        return {
            'success': batch.status != StudentImportBatch.Status.FAILED,
            'batch_id': str(batch.pk), 'status': batch.status,
            'total_rows': batch.total_rows, 'processed_rows': batch.processed_rows,
            'created_count': batch.created_count, 'error_count': batch.error_count,
            'progress_percent': percent, 'complete': complete,
            'next_offset': batch.processed_rows,
            'message': message or (batch.summary or {}).get('failure_message') or (
                'Student import completed successfully.' if complete else 'Student records processed.'
            ),
        }

    def post(self, request, batch_id):
        try:
            chunk_size = int(request.data.get('chunk_size') or 3)
        except (TypeError, ValueError):
            chunk_size = 3
        if chunk_size < 1 or chunk_size > 5:
            return Response({'success': False, 'message': 'Student profile import chunk size must be between 1 and 5.'}, status=status.HTTP_400_BAD_REQUEST)

        batch = StudentImportBatch.objects.filter(
            pk=batch_id, import_type=StudentImportBatch.ImportType.STUDENT_MASTER,
        ).first()
        if not batch:
            return Response({'success': False, 'message': 'Student import batch was not found.'}, status=status.HTTP_404_NOT_FOUND)
        if batch.status == StudentImportBatch.Status.COMPLETED:
            return Response(self._response(batch))
        if batch.status == StudentImportBatch.Status.VALIDATED:
            return Response({'success': False, 'message': 'Confirm the import before processing records.'}, status=status.HTTP_409_CONFLICT)
        if not batch.payload:
            return Response({'success': False, 'message': 'The staged student payload is missing. Re-upload and validate the workbook.'}, status=status.HTTP_409_CONFLICT)

        # Mark the job active. The importer locks the identity sequence and batch row;
        # duplicate/replayed requests observe the persisted processed_rows offset.
        if batch.status in [StudentImportBatch.Status.QUEUED, StudentImportBatch.Status.FAILED]:
            StudentImportBatch.objects.filter(pk=batch.pk).update(status=StudentImportBatch.Status.PROCESSING)
            batch.refresh_from_db()

        try:
            records = self._restore_dates(batch.payload)
            updated, _created, progress = commit_student_master_chunk(
                records=records, filename=batch.filename, fingerprint=batch.fingerprint,
                uploaded_by=request.user, offset=batch.processed_rows, chunk_size=chunk_size,
            )
            if progress['complete']:
                updated.payload = []
                updated.save(update_fields=['payload', 'updated_at'])
            return Response(self._response(updated))
        except Exception as exc:
            failed = StudentImportBatch.objects.get(pk=batch.pk)
            if failed.status != StudentImportBatch.Status.COMPLETED:
                failed.status = StudentImportBatch.Status.FAILED
                failed.error_count = max(failed.error_count, 1)
                failed.summary = {**(failed.summary or {}), 'failure_message': str(exc)[:2000]}
                failed.save(update_fields=['status', 'error_count', 'summary', 'updated_at'])
            return Response(self._response(failed, str(exc)[:2000]))


class EnrolmentImportPreviewView(AdminImportAPIView):
    """Validate and stage annual enrolments for resumable database processing."""
    @staticmethod
    def _payload(records):
        # Process older academic sessions first so promotion/new-admission
        # classification is independent of the workbook's row ordering.
        ordered = sorted(
            records,
            key=lambda row: (row['session'].start_date, row['row_number']),
        )
        return [{
            'row_number': row['row_number'],
            'admission_number': row['admission_number'],
            'session_name': row['session_name'],
            'class_name': row['class_name'],
            'section': row['section'] or '',
            'academic_track': row['academic_track'],
            'enrollment_date': row['enrollment_date'].isoformat() if row['enrollment_date'] else None,
        } for row in ordered]

    def post(self, request):
        uploaded_pair, error_response = self.get_file(request)
        if error_response:
            return error_response
        uploaded, content = uploaded_pair
        fingerprint = file_fingerprint(content)
        try:
            records = validate_enrolments(content)
            summary = serialise_preview(records, 'ENROLMENT')
        except ValueError as exc:
            return Response({'success': False, 'message': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        batch = StudentImportBatch.objects.filter(
            import_type=StudentImportBatch.ImportType.ENROLMENT, fingerprint=fingerprint,
        ).first()
        if summary['error_count']:
            return Response({
                'success': True, 'message': 'Validation found rows that need correction. No import job was staged.',
                'fingerprint': fingerprint, 'filename': uploaded.name,
                'batch_id': str(batch.pk) if batch else None, 'already_imported': bool(batch and batch.status == StudentImportBatch.Status.COMPLETED),
                'import_progress': self._progress(batch) if batch else None, 'data': summary,
            })
        payload = self._payload(records)
        with transaction.atomic():
            if batch is None:
                batch = StudentImportBatch.objects.create(
                    import_type=StudentImportBatch.ImportType.ENROLMENT,
                    filename=uploaded.name[:255], fingerprint=fingerprint,
                    status=StudentImportBatch.Status.VALIDATED, total_rows=len(payload),
                    payload=payload, summary={'failure_message': ''}, uploaded_by=request.user,
                )
            else:
                batch = StudentImportBatch.objects.select_for_update().get(pk=batch.pk)
                if batch.status == StudentImportBatch.Status.COMPLETED:
                    summary['can_commit'] = False
                    return Response({
                        'success': True, 'message': 'This workbook has already been imported.',
                        'fingerprint': fingerprint, 'filename': uploaded.name,
                        'batch_id': str(batch.pk), 'already_imported': True,
                        'import_progress': self._progress(batch), 'data': summary,
                    })
                if batch.processed_rows == 0:
                    batch.status = StudentImportBatch.Status.VALIDATED
                    batch.total_rows = len(payload)
                    batch.payload = payload
                    batch.summary = {'failure_message': ''}
                    batch.save(update_fields=['status', 'total_rows', 'payload', 'summary', 'updated_at'])
        return Response({
            'success': True, 'message': 'Annual enrolment workbook validated and staged in PostgreSQL.',
            'fingerprint': fingerprint, 'filename': uploaded.name, 'batch_id': str(batch.pk),
            'already_imported': False, 'import_progress': self._progress(batch), 'data': summary,
        })

    @staticmethod
    def _progress(batch):
        percent = round((batch.processed_rows / batch.total_rows) * 100, 1) if batch.total_rows else 0
        return {
            'batch_id': str(batch.pk), 'status': batch.status, 'total_rows': batch.total_rows,
            'processed_rows': batch.processed_rows, 'created_count': batch.created_count,
            'error_count': batch.error_count, 'progress_percent': percent,
        }


class EnrolmentImportCommitView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]
    parser_classes = [JSONParser, FormParser]

    def post(self, request):
        batch_id = request.data.get('batch_id')
        fingerprint = str(request.data.get('fingerprint') or '')
        batch_query = StudentImportBatch.objects.filter(
            import_type=StudentImportBatch.ImportType.ENROLMENT,
        ).only(
            'id', 'import_type', 'fingerprint', 'status', 'total_rows',
            'processed_rows', 'created_count', 'error_count', 'summary',
        )
        batch = batch_query.filter(pk=batch_id).first() if batch_id else batch_query.filter(
            fingerprint=fingerprint,
        ).first()
        if not batch:
            return Response({'success': False, 'message': 'The validated annual enrolment job was not found.'}, status=status.HTTP_404_NOT_FOUND)
        if fingerprint and batch.fingerprint != fingerprint:
            return Response({'success': False, 'message': 'The workbook fingerprint does not match this staged job.'}, status=status.HTTP_409_CONFLICT)
        if batch.status == StudentImportBatch.Status.COMPLETED:
            return Response({'success': False, 'message': 'This import is already completed.', **self._progress(batch)}, status=status.HTTP_409_CONFLICT)
        if batch.status in [StudentImportBatch.Status.VALIDATED, StudentImportBatch.Status.FAILED]:
            batch.status = StudentImportBatch.Status.QUEUED
            batch.error_count = 0
            batch.summary = {**(batch.summary or {}), 'failure_message': ''}
            batch.save(update_fields=['status', 'error_count', 'summary', 'updated_at'])
        return Response({'success': True, **self._progress(batch)}, status=status.HTTP_202_ACCEPTED)

    @staticmethod
    def _progress(batch):
        percent = round((batch.processed_rows / batch.total_rows) * 100, 1) if batch.total_rows else 100
        return {
            'batch_id': str(batch.pk), 'status': batch.status, 'total_rows': batch.total_rows,
            'processed_rows': batch.processed_rows, 'created_count': batch.created_count,
            'error_count': batch.error_count, 'progress_percent': percent,
            'complete': batch.status == StudentImportBatch.Status.COMPLETED,
            'next_offset': batch.processed_rows,
            'message': (batch.summary or {}).get('failure_message') or 'Annual enrolment import staged successfully.',
        }


class EnrolmentImportProcessChunkView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]
    parser_classes = [JSONParser, FormParser]

    def post(self, request, batch_id):
        try:
            chunk_size = int(request.data.get('chunk_size') or 5)
        except (TypeError, ValueError):
            chunk_size = 5
        if chunk_size < 1 or chunk_size > 10:
            return Response({'success': False, 'message': 'Annual enrolment chunk size must be between 1 and 10.'}, status=status.HTTP_400_BAD_REQUEST)
        batch = StudentImportBatch.objects.filter(pk=batch_id, import_type=StudentImportBatch.ImportType.ENROLMENT).first()
        if not batch:
            return Response({'success': False, 'message': 'Annual enrolment batch was not found.'}, status=status.HTTP_404_NOT_FOUND)
        if batch.status == StudentImportBatch.Status.COMPLETED:
            return Response(self._response(batch))
        if not batch.payload:
            return Response({'success': False, 'message': 'The staged annual enrolment payload is missing.'}, status=status.HTTP_409_CONFLICT)
        if batch.status in [StudentImportBatch.Status.QUEUED, StudentImportBatch.Status.FAILED]:
            batch.status = StudentImportBatch.Status.PROCESSING
            batch.save(update_fields=['status', 'updated_at'])
        try:
            updated = commit_enrolment_chunk(
                payload=batch.payload, filename=batch.filename, fingerprint=batch.fingerprint,
                uploaded_by=request.user, offset=batch.processed_rows, chunk_size=chunk_size,
            )
            if updated.status == StudentImportBatch.Status.COMPLETED:
                updated.payload = []
                updated.save(update_fields=['payload', 'updated_at'])
            return Response(self._response(updated))
        except Exception as exc:
            failed = StudentImportBatch.objects.get(pk=batch.pk)
            failed.status = StudentImportBatch.Status.FAILED
            failed.error_count = max(failed.error_count, 1)
            failed.summary = {**(failed.summary or {}), 'failure_message': str(exc)[:2000]}
            failed.save(update_fields=['status', 'error_count', 'summary', 'updated_at'])
            return Response(self._response(failed, str(exc)[:2000]))

    @staticmethod
    def _response(batch, message=None):
        percent = round((batch.processed_rows / batch.total_rows) * 100, 1) if batch.total_rows else 100
        complete = batch.status == StudentImportBatch.Status.COMPLETED
        return {
            'success': batch.status != StudentImportBatch.Status.FAILED,
            'batch_id': str(batch.pk), 'status': batch.status, 'total_rows': batch.total_rows,
            'processed_rows': batch.processed_rows, 'created_count': batch.created_count,
            'error_count': batch.error_count, 'progress_percent': percent, 'complete': complete,
            'next_offset': batch.processed_rows,
            'message': message or (batch.summary or {}).get('failure_message') or ('Annual enrolment import completed successfully.' if complete else 'Annual enrolment records processed.'),
        }


class StudentImportCredentialsExportView(APIView):
    """Export imported student details and, for new batches, first-login credentials."""
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    def get(self, request, batch_id):
        batch = StudentImportBatch.objects.filter(
            pk=batch_id, import_type=StudentImportBatch.ImportType.STUDENT_MASTER,
        ).first()
        if not batch:
            return Response({'success': False, 'message': 'Student import batch was not found.'}, status=status.HTTP_404_NOT_FOUND)
        if batch.status != StudentImportBatch.Status.COMPLETED:
            return Response({'success': False, 'message': 'Student data can only be exported after the import is completed.'}, status=status.HTTP_409_CONFLICT)

        exported_rows = list((batch.summary or {}).get('imported_students', []))
        if not exported_rows:
            processed_ids = (batch.summary or {}).get('processed_login_ids', [])
            exported_rows = [
                {
                    'login_id': student.user.login_id,
                    'first_name': student.first_name,
                    'middle_name': student.middle_name or '',
                    'last_name': student.last_name,
                    'gender': student.gender or '',
                }
                for student in Student.objects.select_related('user').annotate(
                    normalized_login_id=Lower('user__login_id'),
                ).filter(normalized_login_id__in=processed_ids).order_by('user__login_id')
            ]

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = 'Imported Students'
        sheet.append([
            'Login ID / Student ID', 'First Name', 'Middle Name',
            'Last Name', 'Gender', 'Temporary Password',
        ])

        login_ids = [str(row.get('login_id') or '').strip() for row in exported_rows if row.get('login_id')]
        users_by_login = {
            user.login_id.casefold(): user
            for user in get_user_model().objects.filter(login_id__in=login_ids)
        }
        # The summary is case-preserving; use a case-insensitive fallback for
        # accounts whose login IDs were normalised after import.
        if len(users_by_login) != len(login_ids):
            users_by_login = {
                user.login_id.casefold(): user
                for user in get_user_model().objects.annotate(
                    normalized_login_id=Lower('login_id'),
                ).filter(normalized_login_id__in=[value.casefold() for value in login_ids])
            }

        has_recoverable_credentials = (
            (batch.summary or {}).get('student_import_credential_scheme') == 'HMAC_V1'
        )
        for row in exported_rows:
            login_id = str(row.get('login_id') or '').strip()
            user = users_by_login.get(login_id.casefold())
            temporary_password = ''
            if has_recoverable_credentials and user and getattr(user, 'must_change_password', False):
                candidate_password = student_import_temporary_password(user.pk, user.login_id)
                # Only export it if it still matches the stored hash. This avoids
                # showing a stale import password after an administrator reset.
                if check_password(candidate_password, user.password):
                    temporary_password = candidate_password
            sheet.append([
                login_id,
                row.get('first_name', ''),
                row.get('middle_name', ''),
                row.get('last_name', ''),
                row.get('gender', ''),
                temporary_password,
            ])

        notes = workbook.create_sheet('Read me')
        notes.append(['Important credential handling'])
        notes.append(['Temporary passwords are populated only for accounts created by the current secure-import version.'])
        notes.append(['Blank temporary password means this account predates the credential export change, is no longer awaiting first login, or could not be matched.'])
        notes.append(['Distribute this workbook only to authorised recipients and delete local copies after credentials have been delivered.'])
        notes.column_dimensions['A'].width = 110

        output = BytesIO()
        workbook.save(output)
        response = HttpResponse(
            output.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = f'attachment; filename="student_import_{batch.pk}_records_and_credentials.xlsx"'
        response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response['Pragma'] = 'no-cache'
        return response


class StudentImportBatchStatusView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    def get(self, request, batch_id):
        batch = StudentImportBatch.objects.filter(
            pk=batch_id, import_type=StudentImportBatch.ImportType.STUDENT_MASTER,
        ).first()
        if not batch:
            return Response({'success': False, 'message': 'Student import batch was not found.'}, status=status.HTTP_404_NOT_FOUND)
        percent = round((batch.processed_rows / batch.total_rows) * 100, 1) if batch.total_rows else 100
        return Response({
            'success': True, 'batch_id': str(batch.pk), 'status': batch.status,
            'total_rows': batch.total_rows, 'processed_rows': batch.processed_rows,
            'created_count': batch.created_count, 'error_count': batch.error_count,
            'progress_percent': percent,
            'complete': batch.status == StudentImportBatch.Status.COMPLETED,
            'message': (batch.summary or {}).get('failure_message') or 'Import status retrieved.',
        })


class StudentImportBatchListView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    def get(self, request):
        batches = StudentImportBatch.objects.select_related('uploaded_by').only(
            'id', 'import_type', 'filename', 'status', 'total_rows',
            'processed_rows', 'created_count', 'error_count', 'created_at',
            'summary', 'uploaded_by_id',
            'uploaded_by__id', 'uploaded_by__first_name', 'uploaded_by__last_name',
        ).order_by('-created_at')[:50]
        return Response({
            'count': len(batches),
            'results': [{
                'id': str(batch.pk), 'import_type': batch.import_type,
                'filename': batch.filename, 'status': batch.status,
                'total_rows': batch.total_rows, 'processed_rows': batch.processed_rows, 'created_count': batch.created_count,
                'resumable': (
                    batch.status != StudentImportBatch.Status.COMPLETED
                    and batch.processed_rows < batch.total_rows
                ),
                'error_count': batch.error_count, 'created_at': batch.created_at,
                'uploaded_by': batch.uploaded_by.get_full_name() if batch.uploaded_by else None,
                'summary': {'failure_message': (batch.summary or {}).get('failure_message', '')},
            } for batch in batches],
        })
