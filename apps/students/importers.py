"""Validated XLSX import services for student master records and annual enrolments.

The preview and commit endpoints use the same validation functions. A commit is
accepted only when its uploaded bytes match the file fingerprint returned by
preview. Missing academic sessions/classes/arms are reported; this module never
creates academic structure automatically.
"""
from __future__ import annotations

from datetime import date, datetime
from hashlib import sha256
import base64
import hmac
import os
from io import BytesIO
import re

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Lower
from django.contrib.auth.hashers import make_password
from django.utils import timezone
import uuid
from openpyxl import load_workbook

from apps.accounts.models import IdentitySettings, Role, UserRole
from apps.accounts.utils import generate_login_id
from apps.academics.models import AcademicSession, Class, ClassArm, ClassSubject
from .models import Student, StudentEnrollment, StudentEnrollmentSubject, StudentImportBatch

User = get_user_model()
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_IMPORT_ROWS = 5000




def student_import_temporary_password(user_id, login_id):
    """Return a stable, per-account temporary credential for a student import.

    The credential is derived with HMAC from a deployment secret and the
    immutable account identifier. It is never stored in plaintext, but an
    authorised import export can reproduce it while the account still
    requires its first password change.
    """
    secret = os.environ.get('STUDENT_IMPORT_CREDENTIAL_SECRET') or settings.SECRET_KEY
    message = f'almiic-student-import-v1:{user_id}:{str(login_id).strip().casefold()}'.encode('utf-8')
    digest = hmac.new(str(secret).encode('utf-8'), message, digestmod='sha256').digest()
    return base64.urlsafe_b64encode(digest).decode('ascii').rstrip('=')[:24]


def file_fingerprint(content: bytes) -> str:
    return sha256(content).hexdigest()


def _header_key(value) -> str:
    return re.sub(r'[^a-z0-9]+', '', str(value or '').strip().casefold())


def _read_xlsx(content: bytes):
    if not content:
        raise ValueError('The uploaded workbook is empty.')
    if len(content) > MAX_UPLOAD_BYTES:
        raise ValueError('The workbook exceeds the 10 MB upload limit.')
    try:
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:
        raise ValueError('The file is not a valid .xlsx workbook. Download the template and try again.') from exc
    worksheet = workbook.active
    iterator = worksheet.iter_rows(values_only=True)
    headers = next(iterator, None)
    if not headers:
        raise ValueError('The workbook has no header row.')
    index = {_header_key(value): position for position, value in enumerate(headers) if value not in (None, '')}
    rows = []
    for excel_row, values in enumerate(iterator, start=2):
        if not any(value not in (None, '') for value in values):
            continue
        row = {key: (values[position] if position < len(values) else None) for key, position in index.items()}
        rows.append((excel_row, row))
        if len(rows) > MAX_IMPORT_ROWS:
            raise ValueError(f'A maximum of {MAX_IMPORT_ROWS} data rows can be imported at a time.')
    if not rows:
        raise ValueError('The workbook contains no student records.')
    return rows, index


def _value(row, *names):
    for name in names:
        key = _header_key(name)
        if key in row:
            value = row[key]
            if value is not None and str(value).strip() != '':
                return value
    return None


def _text(value):
    return '' if value is None else str(value).strip()


def _parse_date(value, label, errors, required=False):
    if value in (None, ''):
        if required:
            errors.append(f'{label} is required.')
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%d-%m-%Y', '%m/%d/%Y', '%d.%m.%Y'):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            pass
    errors.append(f'{label} must be a valid date (YYYY-MM-DD or DD/MM/YYYY).')
    return None


def _normalise_gender(value, errors):
    raw = _text(value).casefold()
    if not raw:
        return None
    if raw in {'male', 'm', 'boy'}:
        return Student.GenderChoices.MALE
    if raw in {'female', 'f', 'girl'}:
        return Student.GenderChoices.FEMALE
    errors.append('Gender must be Male or Female, or left blank for a historical record.')
    return None


def validate_student_master(content: bytes, allow_existing_login_ids=None):
    rows, headers = _read_xlsx(content)
    required_headers = {'firstname', 'lastname'}
    missing_headers = sorted(required_headers - set(headers))
    if missing_headers:
        raise ValueError('Missing required column(s): ' + ', '.join(missing_headers) + '.')

    seen_ids = set()
    validated = []
    allow_existing = {str(value).strip().casefold() for value in (allow_existing_login_ids or [])}
    supplied_ids = [
        _text(_value(row, 'Login ID / Admission Number', 'Login ID', 'Admission Number', 'Admission No'))
        for _, row in rows
    ]
    supplied_keys = {value.casefold() for value in supplied_ids if value}
    existing_keys = set(
        User.objects.annotate(normalized_login_id=Lower('login_id'))
        .filter(normalized_login_id__in=supplied_keys)
        .values_list('normalized_login_id', flat=True)
    )
    for excel_row, row in rows:
        errors = []
        first_name = _text(_value(row, 'First Name'))
        middle_name = _text(_value(row, 'Middle Name'))
        last_name = _text(_value(row, 'Last Name'))
        if not first_name:
            errors.append('First Name is required. Use xxxx where the historical source has no first name.')
        if not last_name:
            errors.append('Last Name is required.')
        if len(first_name) > 150:
            errors.append('First Name cannot exceed 150 characters.')
        if len(middle_name) > 150:
            errors.append('Middle Name cannot exceed 150 characters.')
        if len(last_name) > 150:
            errors.append('Last Name cannot exceed 150 characters.')

        login_id = _text(_value(row, 'Login ID / Admission Number', 'Login ID', 'Admission Number', 'Admission No'))
        if len(login_id) > 100:
            errors.append('Login ID / Admission Number cannot exceed 100 characters.')
        if login_id:
            key = login_id.casefold()
            if key in seen_ids:
                errors.append(f'Login ID {login_id!r} occurs more than once in this workbook.')
            else:
                seen_ids.add(key)
            if key in existing_keys and key not in allow_existing:
                errors.append(f'Login ID {login_id!r} is already assigned to an account.')

        warnings = []
        dob = _parse_date(_value(row, 'Date of Birth', 'DOB'), 'Date of Birth', errors)
        # Excel serial date 1 (1900-01-01) is a common artefact when blank DOB cells
        # are exported as dates. Preserve it as NULL for historical student records.
        if dob == date(1900, 1, 1):
            dob = None
            warnings.append('Date of Birth was 1900-01-01 (Excel blank-date placeholder); it will be stored as blank.')
        if dob and dob > timezone.localdate():
            errors.append('Date of Birth cannot be in the future.')
        admission_date = _parse_date(_value(row, 'Admission Date'), 'Admission Date', errors)
        gender = _normalise_gender(_value(row, 'Gender'), errors)
        if dob and admission_date and admission_date < dob:
            errors.append('Admission Date cannot be earlier than Date of Birth.')

        nationality = _text(_value(row, 'Nationality')) or 'Nigerian'
        state_of_origin = _text(_value(row, 'State of Origin')) or None
        lga = _text(_value(row, 'LGA', 'Local Government Area')) or None
        if len(nationality) > 100:
            errors.append('Nationality cannot exceed 100 characters.')
        if state_of_origin and len(state_of_origin) > 100:
            errors.append('State of Origin cannot exceed 100 characters.')
        if lga and len(lga) > 100:
            errors.append('LGA cannot exceed 100 characters.')
        record = {
            'row_number': excel_row,
            'login_id': login_id or None,
            'first_name': first_name,
            'middle_name': middle_name or None,
            'last_name': last_name,
            'date_of_birth': dob,
            'gender': gender,
            'state_of_origin': state_of_origin,
            'nationality': nationality,
            'lga': lga,
            'residential_address': _text(_value(row, 'Residential Address', 'Address')) or None,
            'admission_date': admission_date,
            'warnings': warnings,
            'errors': errors,
        }
        validated.append(record)

    return validated


def _track_value(value, class_obj, errors):
    raw = _text(value).upper().replace(' ', '_')
    aliases = {'SCIENCE': 'SCIENCE', 'ARTS': 'ARTS', 'ART': 'ARTS', 'COMMERCIAL': 'COMMERCIAL', 'GENERAL': 'GENERAL', 'N/A': 'GENERAL'}
    if not raw:
        if class_obj.education_level == Class.EducationLevel.SENIOR_SECONDARY:
            errors.append('Academic Track is required for a senior secondary enrolment.')
        return StudentEnrollment.AcademicTrack.GENERAL
    result = aliases.get(raw)
    if result not in StudentEnrollment.AcademicTrack.values:
        errors.append('Academic Track must be Science, Arts, Commercial or General.')
        return StudentEnrollment.AcademicTrack.GENERAL
    return result


def validate_enrolments(content: bytes):
    rows, headers = _read_xlsx(content)
    required_headers = {'admissionnumber', 'academicsession', 'class'}
    missing_headers = sorted(required_headers - set(headers))
    if missing_headers:
        raise ValueError('Missing required column(s): ' + ', '.join(missing_headers) + '.')

    seen_pairs = set()
    arm_additions = {}
    validated = []
    for excel_row, row in rows:
        errors = []
        admission_number = _text(_value(row, 'Admission Number', 'Admission No', 'Login ID'))
        session_name = _text(_value(row, 'Academic Session', 'Session'))
        class_name = _text(_value(row, 'Class', 'Class Name'))
        section = _text(_value(row, 'Section', 'Class Arm', 'Arm'))
        if not admission_number:
            errors.append('Admission Number is required.')
        if not session_name:
            errors.append('Academic Session is required.')
        if not class_name:
            errors.append('Class is required.')

        student = Student.objects.select_related('user').filter(user__login_id__iexact=admission_number).first() if admission_number else None
        if admission_number and not student:
            errors.append(f'Student with admission number {admission_number!r} does not exist. Import the student profile first.')

        session = AcademicSession.objects.filter(name__iexact=session_name).first() if session_name else None
        if session_name and not session:
            errors.append(f'Academic session {session_name!r} does not exist. Create it in Academic Sessions before importing this row. No session was created.')

        class_obj = Class.objects.filter(Q(name__iexact=class_name) | Q(code__iexact=class_name)).first() if class_name else None
        if class_name and not class_obj:
            errors.append(f'Class {class_name!r} does not exist. Create it in Classes before importing this row.')
        elif class_obj and not class_obj.is_active:
            errors.append(f'Class {class_obj.name!r} is inactive.')

        arm = None
        if class_obj and section:
            arm = ClassArm.objects.filter(class_obj=class_obj).filter(Q(name__iexact=section) | Q(code__iexact=section)).first()
            if not arm:
                errors.append(f'Section/arm {section!r} does not exist under class {class_obj.name!r}.')
            elif not arm.is_active:
                errors.append(f'Section/arm {section!r} is inactive.')
        elif class_obj and not section and class_obj.arms.filter(is_active=True).exists():
            available = ', '.join(class_obj.arms.filter(is_active=True).values_list('name', flat=True))
            errors.append(f'Section is required for {class_obj.name}; available sections: {available}.')

        track = _track_value(_value(row, 'Academic Track', 'Track'), class_obj, errors) if class_obj else StudentEnrollment.AcademicTrack.GENERAL
        enrolment_date = _parse_date(_value(row, 'Enrolment Date', 'Enrollment Date'), 'Enrolment Date', errors)

        if student and session:
            pair = (str(student.pk), str(session.pk))
            if pair in seen_pairs:
                errors.append('This student appears more than once for the same academic session in this workbook.')
            else:
                seen_pairs.add(pair)
            if StudentEnrollment.objects.filter(student=student, academic_session=session).exists():
                errors.append(f'{admission_number} already has an enrolment in {session.name}.')

        if arm and session and student and class_obj and not errors:
            key = (str(arm.pk), str(session.pk))
            arm_additions[key] = arm_additions.get(key, 0) + 1
            existing_count = StudentEnrollment.objects.filter(
                class_arm=arm, academic_session=session,
                status__in=[StudentEnrollment.EnrollmentStatus.ENROLLED, StudentEnrollment.EnrollmentStatus.REPEATING],
            ).count()
            if existing_count + arm_additions[key] > arm.capacity:
                errors.append(f'Section {arm.name!r} exceeds its configured capacity of {arm.capacity} for {session.name}.')

        if class_obj and class_obj.education_level == Class.EducationLevel.JUNIOR_SECONDARY:
            applicable = list(ClassSubject.objects.filter(
                class_obj=class_obj, is_active=True, subject__is_active=True
            ).select_related('subject'))
            if not applicable:
                errors.append(f'No active subjects are assigned to {class_obj.name}. Configure its class subjects before importing enrolments.')

        record = {
            'row_number': excel_row,
            'admission_number': admission_number,
            'session_name': session_name,
            'session': session,
            'student': student,
            'class_name': class_name,
            'class_obj': class_obj,
            'section': section,
            'class_arm': arm,
            'academic_track': track,
            'enrollment_date': enrolment_date,
            'errors': errors,
        }
        validated.append(record)

    return validated


def serialise_preview(records, kind):
    preview = []
    errors = []
    warning_messages = []
    warning_count = 0
    for row in records:
        item = {
            'row_number': row['row_number'],
            'errors': list(row['errors']),
            'warnings': list(row.get('warnings', [])),
        }
        if kind == 'STUDENT_MASTER':
            item.update({
                'login_id': row['login_id'] or 'Generated on confirmation',
                'first_name': row['first_name'], 'middle_name': row['middle_name'] or '',
                'last_name': row['last_name'],
                'gender': row['gender'] or 'Blank (historical)',
                'date_of_birth': row['date_of_birth'].isoformat() if row['date_of_birth'] else 'Blank (historical)',
                'admission_date': row['admission_date'].isoformat() if row['admission_date'] else 'Blank (historical)',
            })
        else:
            item.update({
                'admission_number': row['admission_number'],
                'academic_session': row['session_name'],
                'class_name': row['class_obj'].name if row['class_obj'] else row['class_name'],
                'section': row['class_arm'].name if row['class_arm'] else (row['section'] or '—'),
                'academic_track': row['academic_track'],
                'enrollment_date': (row['enrollment_date'] or (row['session'].start_date if row['session'] else None)).isoformat() if (row['enrollment_date'] or (row['session'].start_date if row['session'] else None)) else '—',
            })
        # Student profile preview returns aggregate counts and error rows only.
        # Keep the full validated payload on the server-side import batch instead.
        if kind != 'STUDENT_MASTER':
            preview.append(item)
        if row['errors']:
            errors.append({'row_number': row['row_number'], 'identifier': row.get('login_id') or row.get('admission_number') or '', 'errors': list(row['errors'])})
        row_warnings = list(row.get('warnings', []))
        warning_count += len(row_warnings)
        for warning in row_warnings:
            if warning not in warning_messages:
                warning_messages.append(warning)
    return {
        'total_rows': len(records), 'valid_count': len(records) - len(errors),
        'error_count': len(errors), 'preview': preview[:200], 'errors': errors,
        'warning_count': warning_count, 'warnings': warning_messages,
        'can_commit': not errors,
    }



def _student_import_progress(batch):
    return {
        'batch_id': str(batch.pk),
        'status': batch.status,
        'total_rows': batch.total_rows,
        'processed_rows': batch.processed_rows,
        'created_count': batch.created_count,
        'next_offset': batch.processed_rows,
        'progress_percent': round((batch.processed_rows / batch.total_rows) * 100, 1) if batch.total_rows else 100,
        'complete': batch.status == StudentImportBatch.Status.COMPLETED,
    }


def commit_student_master_chunk(records, filename, fingerprint, uploaded_by, offset=0, chunk_size=3):
    """Commit one short, resumable chunk.

    Expensive password hashing is deliberately performed before the final
    database transaction so database locks are not held during PBKDF2 work.
    The batch offset is rechecked under lock before any rows are written,
    making concurrent/replayed requests safe.
    """
    # Resolve and reserve IDs in a short transaction. The identity sequence
    # helper also locks its sequence row, so generated IDs remain unique.
    with transaction.atomic():
        IdentitySettings.objects.get_or_create(
            pk=1,
            defaults={
                'student_prefix': 'STU',
                'staff_prefix': 'STF',
                'admin_prefix': 'ADM',
                'super_admin_prefix': 'SUP',
            },
        )
        IdentitySettings.objects.select_for_update().get(pk=1)

        batch = StudentImportBatch.objects.select_for_update().filter(
            import_type=StudentImportBatch.ImportType.STUDENT_MASTER,
            fingerprint=fingerprint,
        ).first()

        if batch and batch.status == StudentImportBatch.Status.COMPLETED:
            return batch, [], _student_import_progress(batch)
        if batch is None:
            batch = StudentImportBatch.objects.create(
                import_type=StudentImportBatch.ImportType.STUDENT_MASTER,
                filename=filename[:255],
                fingerprint=fingerprint,
                status=StudentImportBatch.Status.PROCESSING,
                total_rows=len(records),
                created_count=0,
                processed_rows=0,
                error_count=0,
                summary={'processed_login_ids': []},
                uploaded_by=uploaded_by,
            )
        elif batch.status == StudentImportBatch.Status.FAILED:
            raise ValueError('This import batch has failed. Review its history and resume it from Import History.')

        if offset < batch.processed_rows:
            return batch, [], _student_import_progress(batch)
        if offset > batch.processed_rows:
            raise ValueError(
                f'Import is awaiting chunk starting at row {batch.processed_rows + 1}; '
                f'the submitted chunk starts at row {offset + 1}.'
            )
        if offset >= len(records):
            batch.status = StudentImportBatch.Status.COMPLETED
            batch.save(update_fields=['status', 'updated_at'])
            return batch, [], _student_import_progress(batch)

        chunk = records[offset:offset + chunk_size]
        if not chunk:
            raise ValueError('There are no records in the requested import chunk.')

        supplied_ids = [row['login_id'] for row in records if row['login_id']]
        processed_ids = set((batch.summary or {}).get('processed_login_ids', []))
        role, _ = Role.objects.get_or_create(
            name=Role.RoleChoices.STUDENT,
            defaults={'description': 'Student with access to the student portal.'},
        )

        assigned = []
        for row in chunk:
            login_id = row['login_id'] or generate_login_id(
                Role.RoleChoices.STUDENT,
                reserved_ids=supplied_ids + [item['login_id'] for item in assigned],
            )
            assigned.append({'row': row, 'login_id': login_id})

        chunk_ids = [item['login_id'] for item in assigned]
        existing = set(
            User.objects.annotate(normalized_login_id=Lower('login_id'))
            .filter(normalized_login_id__in=[value.casefold() for value in chunk_ids])
            .values_list('normalized_login_id', flat=True)
        )
        conflicts = [
            value for value in chunk_ids
            if value.casefold() in existing and value.casefold() not in processed_ids
        ]
        if conflicts:
            raise ValueError(
                'These Login IDs became assigned after preview: ' + ', '.join(conflicts[:10])
                + '. No records in this chunk were created.'
            )

    # PBKDF2 is intentionally outside transaction.atomic. Each account still
    # receives a different, cryptographically derived temporary password.
    users = []
    for item in assigned:
        row = item['row']
        login_id = item['login_id']
        user = User(
            login_id=login_id,
            email=None,
            username=str(uuid.uuid4()),
            first_name=row['first_name'],
            last_name=row['last_name'],
            is_active=True,
            is_verified=False,
            must_change_password=True,
        )
        temporary_password = student_import_temporary_password(
            user_id=user.pk,
            login_id=login_id,
        )
        user.password = make_password(temporary_password)
        users.append(user)

    # Keep the actual writes and progress update atomic. Recheck the batch
    # offset and login IDs because another request may have won the race while
    # password hashes were being calculated.
    with transaction.atomic():
        batch = StudentImportBatch.objects.select_for_update().get(
            import_type=StudentImportBatch.ImportType.STUDENT_MASTER,
            fingerprint=fingerprint,
        )
        if batch.status == StudentImportBatch.Status.COMPLETED:
            return batch, [], _student_import_progress(batch)
        if offset < batch.processed_rows:
            return batch, [], _student_import_progress(batch)
        if offset > batch.processed_rows:
            raise ValueError(
                f'Import is awaiting chunk starting at row {batch.processed_rows + 1}; '
                f'the submitted chunk starts at row {offset + 1}.'
            )
        if batch.status == StudentImportBatch.Status.FAILED:
            raise ValueError('This import batch has failed. Resume it from Import History.')

        chunk_ids = [item['login_id'] for item in assigned]
        existing = set(
            User.objects.annotate(normalized_login_id=Lower('login_id'))
            .filter(normalized_login_id__in=[value.casefold() for value in chunk_ids])
            .values_list('normalized_login_id', flat=True)
        )
        processed_ids = set((batch.summary or {}).get('processed_login_ids', []))
        conflicts = [
            value for value in chunk_ids
            if value.casefold() in existing and value.casefold() not in processed_ids
        ]
        if conflicts:
            raise ValueError(
                'These Login IDs became assigned before this chunk committed: '
                + ', '.join(conflicts[:10]) + '. No records in this chunk were created.'
            )

        User.objects.bulk_create(users, batch_size=5)
        UserRole.objects.bulk_create(
            [UserRole(user_id=user.pk, role_id=role.pk) for user in users],
            batch_size=5,
        )

        students = []
        for item, user in zip(assigned, users):
            row = item['row']
            students.append(Student(
                user_id=user.pk,
                first_name=row['first_name'],
                middle_name=row['middle_name'],
                last_name=row['last_name'],
                date_of_birth=row['date_of_birth'],
                gender=row['gender'],
                nationality=row['nationality'],
                state_of_origin=row['state_of_origin'],
                lga=row['lga'],
                residential_address=row['residential_address'],
                admission_date=row['admission_date'],
                status=Student.StatusChoices.ACTIVE,
            ))
        Student.objects.bulk_create(students, batch_size=5)

        created = [
            {
                'row_number': item['row']['row_number'],
                'student_id': str(student.pk),
                'name': f"{student.first_name} {student.last_name}",
                'login_id': item['login_id'],
            }
            for item, student in zip(assigned, students)
        ]

        processed_ids.update(value.casefold() for value in chunk_ids)
        imported_students = list((batch.summary or {}).get('imported_students', []))
        imported_students.extend([
            {
                'login_id': item['login_id'],
                'first_name': item['row']['first_name'],
                'middle_name': item['row'].get('middle_name') or '',
                'last_name': item['row']['last_name'],
                'gender': item['row'].get('gender') or '',
            }
            for item in assigned
        ])
        batch.summary = {
            **(batch.summary or {}),
            'processed_login_ids': sorted(processed_ids),
            'imported_students': imported_students,
            'student_import_credential_scheme': 'HMAC_V1',
        }
        batch.processed_rows += len(chunk)
        batch.created_count += len(chunk)
        if batch.processed_rows >= batch.total_rows:
            batch.status = StudentImportBatch.Status.COMPLETED
        batch.save(update_fields=[
            'summary', 'processed_rows', 'created_count', 'status', 'updated_at',
        ])
        return batch, created, _student_import_progress(batch)


@transaction.atomic
def commit_enrolments(records, filename, fingerprint, uploaded_by):
    # Sort by session start date so a student's earlier historical enrolment is created first.
    ordered = sorted(records, key=lambda row: (row['session'].start_date, row['row_number']))
    created = []
    for row in ordered:
        session = row['session']
        student = row['student']
        class_obj = row['class_obj']
        arm = row['class_arm']
        earlier = StudentEnrollment.objects.filter(student=student, academic_session__start_date__lt=session.start_date).exists()
        enrollment = StudentEnrollment.objects.create(
            student=student, academic_session=session, academic_term=None,
            class_obj=class_obj, class_arm=arm,
            enrollment_date=row['enrollment_date'] or session.start_date,
            status=StudentEnrollment.EnrollmentStatus.ENROLLED,
            enrollment_type=StudentEnrollment.EnrollmentType.PROMOTION if earlier else StudentEnrollment.EnrollmentType.NEW_ADMISSION,
            academic_track=row['academic_track'],
            remarks='Imported from historical annual enrolment workbook.',
        )

        if class_obj.education_level == Class.EducationLevel.JUNIOR_SECONDARY:
            links = list(ClassSubject.objects.filter(
                class_obj=class_obj, is_active=True, subject__is_active=True
            ).select_related('subject'))
            StudentEnrollmentSubject.objects.bulk_create(
                [StudentEnrollmentSubject(student_enrollment=enrollment, class_subject=link) for link in links],
                ignore_conflicts=True,
            )
            StudentEnrollment.objects.filter(pk=enrollment.pk).update(
                subjects_submitted=True, subjects_confirmed=True,
            )
        created.append({
            'row_number': row['row_number'], 'admission_number': student.user.login_id,
            'student': f'{student.first_name} {student.last_name}', 'session': session.name,
            'class': class_obj.name, 'section': arm.name if arm else '',
        })

    batch = StudentImportBatch.objects.create(
        import_type=StudentImportBatch.ImportType.ENROLMENT,
        filename=filename[:255], fingerprint=fingerprint, status=StudentImportBatch.Status.COMPLETED,
        total_rows=len(records), created_count=len(created), error_count=0,
        summary={'created_count': len(created), 'enrollment_date_fallback': 'Academic session start date when the spreadsheet cell is blank.'},
        uploaded_by=uploaded_by,
    )
    return batch, created


@transaction.atomic
def commit_enrolment_chunk(payload, filename, fingerprint, uploaded_by, offset=0, chunk_size=20):
    """Commit one resumable annual-enrolment chunk from the staged JSON payload."""
    batch = StudentImportBatch.objects.select_for_update().filter(
        import_type=StudentImportBatch.ImportType.ENROLMENT, fingerprint=fingerprint,
    ).first()
    if batch is None:
        raise ValueError('The staged annual enrolment import was not found.')
    if batch.status == StudentImportBatch.Status.COMPLETED:
        return batch
    if batch.status == StudentImportBatch.Status.VALIDATED:
        raise ValueError('Confirm the annual enrolment import before processing records.')
    if offset < batch.processed_rows:
        return batch
    if offset > batch.processed_rows:
        raise ValueError(f'Import is awaiting chunk starting at row {batch.processed_rows + 1}.')

    chunk = payload[offset:offset + chunk_size]
    if not chunk:
        if batch.processed_rows >= batch.total_rows:
            batch.status = StudentImportBatch.Status.COMPLETED
            batch.save(update_fields=['status', 'updated_at'])
            return batch
        raise ValueError('There are no records in the requested annual enrolment chunk.')

    for item in chunk:
        admission_number = item['admission_number']
        student = Student.objects.select_related('user').filter(user__login_id__iexact=admission_number).first()
        session = AcademicSession.objects.filter(name__iexact=item['session_name']).first()
        class_obj = Class.objects.filter(Q(name__iexact=item['class_name']) | Q(code__iexact=item['class_name'])).first()
        if not student or not session or not class_obj or not class_obj.is_active:
            raise ValueError(f"The staged row for {admission_number} can no longer be matched to an active student, session and class. Revalidate the workbook.")
        section = item.get('section') or ''
        arm = None
        if section:
            arm = ClassArm.objects.filter(class_obj=class_obj).filter(Q(name__iexact=section) | Q(code__iexact=section)).first()
            if not arm or not arm.is_active:
                raise ValueError(f"Section {section!r} for {admission_number} is no longer active. Revalidate the workbook.")
        if StudentEnrollment.objects.filter(student=student, academic_session=session).exists():
            raise ValueError(f'{admission_number} already has an enrolment in {session.name}. No duplicate was created.')
        earlier = StudentEnrollment.objects.filter(
            student=student, academic_session__start_date__lt=session.start_date,
        ).exists()
        enrollment = StudentEnrollment.objects.create(
            student=student, academic_session=session, academic_term=None,
            class_obj=class_obj, class_arm=arm,
            enrollment_date=date.fromisoformat(item['enrollment_date']) if item.get('enrollment_date') else session.start_date,
            status=StudentEnrollment.EnrollmentStatus.ENROLLED,
            enrollment_type=StudentEnrollment.EnrollmentType.PROMOTION if earlier else StudentEnrollment.EnrollmentType.NEW_ADMISSION,
            academic_track=item.get('academic_track') or StudentEnrollment.AcademicTrack.GENERAL,
            remarks='Imported from historical annual enrolment workbook.',
        )
        if class_obj.education_level == Class.EducationLevel.JUNIOR_SECONDARY:
            links = list(ClassSubject.objects.filter(
                class_obj=class_obj, is_active=True, subject__is_active=True,
            ).select_related('subject'))
            StudentEnrollmentSubject.objects.bulk_create(
                [StudentEnrollmentSubject(student_enrollment=enrollment, class_subject=link) for link in links],
                ignore_conflicts=True,
            )
            StudentEnrollment.objects.filter(pk=enrollment.pk).update(subjects_submitted=True, subjects_confirmed=True)

    batch.processed_rows += len(chunk)
    batch.created_count += len(chunk)
    batch.status = StudentImportBatch.Status.COMPLETED if batch.processed_rows >= batch.total_rows else StudentImportBatch.Status.PROCESSING
    batch.save(update_fields=['processed_rows', 'created_count', 'status', 'updated_at'])
    return batch
