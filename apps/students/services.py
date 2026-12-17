import datetime
from django.db import transaction, IntegrityError
from django.contrib.auth import get_user_model
from django.utils import timezone
from apps.accounts.models import Role, IdentitySettings
from apps.accounts.utils import generate_login_id, assert_login_id_available
from apps.academics.models import AcademicSession, SchoolSettings
from .models import Student, StudentGuardian, StudentEnrollment
from apps.academics.models import SchoolSettings, Class, ClassArm
from .models import StudentPromotionLog
from django.core.exceptions import ValidationError


User = get_user_model()


def generate_admission_number():
    return generate_login_id(Role.RoleChoices.STUDENT)



@transaction.atomic
def provision_student_account(validated_data, admin_user=None):
    """
    Atomically creates a Student profile and STUDENT role.

    If an existing User is supplied, it is reused. Its login_id is preserved
    (a student admission number is generated only if the account has no login_id).
    Guardian links and initial enrollment are committed in the same transaction.
    """
    validated_data = dict(validated_data)
    guardians_data = validated_data.pop('guardians', [])
    new_guardian_data = validated_data.pop('new_guardian', None)
    enrollment_data = validated_data.pop('enrollment', None)
    existing_user = validated_data.pop('existing_user', None)
    supplied_login_id = (validated_data.pop('login_id', None) or '').strip()
    if supplied_login_id:
        IdentitySettings.objects.select_for_update().get(pk=1)

    if existing_user is not None:
        user = User.objects.select_for_update().get(pk=existing_user.pk)
        if not user.is_active:
            raise ValidationError({'existing_user_id': 'The selected account is inactive.'})
        if hasattr(user, 'student_profile'):
            raise ValidationError({
                'existing_user_id': 'This account already has a Student profile. Restore its STUDENT role through role management instead.'
            })

        updates = []
        if supplied_login_id and user.login_id and user.login_id.casefold() != supplied_login_id.casefold():
            raise ValidationError({'login_id': 'The supplied Login ID must match the selected existing account.'})
        if not user.login_id:
            if supplied_login_id:
                try:
                    user.login_id = assert_login_id_available(supplied_login_id)
                except ValueError as exc:
                    raise ValidationError({'login_id': str(exc)}) from exc
            else:
                user.login_id = generate_admission_number()
            updates.append('login_id')

        email = validated_data.get('email')
        if email:
            if user.email and user.email.casefold() != email.casefold():
                raise ValidationError({'email': 'The supplied email does not match the existing account.'})
            if not user.email:
                user.email = email
                updates.append('email')

        first_name = validated_data.get('first_name') or user.first_name
        last_name = validated_data.get('last_name') or user.last_name
        if not first_name or not last_name:
            raise ValidationError('First name and last name are required to create a Student profile.')
        if user.first_name != first_name:
            user.first_name = first_name
            updates.append('first_name')
        if user.last_name != last_name:
            user.last_name = last_name
            updates.append('last_name')
        if updates:
            user.save(update_fields=list(dict.fromkeys(updates + ['updated_at'])))
        temp_password = None
    else:
        if supplied_login_id:
            try:
                admission_number = assert_login_id_available(supplied_login_id)
            except ValueError as exc:
                raise ValidationError({'login_id': str(exc)}) from exc
        else:
            admission_number = generate_admission_number()
        temp_password = admission_number
        user = User.objects.create_user(
            login_id=admission_number,
            email=validated_data.get('email'),
            password=temp_password,
            first_name=validated_data['first_name'],
            last_name=validated_data['last_name'],
            is_active=True,
            is_verified=True if validated_data.get('email') else False,
            must_change_password=True,
        )

    student_role, _ = Role.objects.get_or_create(
        name=Role.RoleChoices.STUDENT,
        defaults={'description': 'Student with access to the student portal.'},
    )
    user.roles.add(student_role)

    student = Student.objects.create(
        user=user,
        first_name=validated_data.get('first_name') or user.first_name,
        middle_name=validated_data.get('middle_name', ''),
        last_name=validated_data.get('last_name') or user.last_name,
        date_of_birth=validated_data.get('date_of_birth'),
        gender=validated_data.get('gender'),
        nationality=validated_data.get('nationality', 'Nigerian'),
        state_of_origin=validated_data.get('state_of_origin', ''),
        lga=validated_data.get('lga', ''),
        residential_address=validated_data.get('residential_address', ''),
        admission_date=validated_data.get('admission_date'),
        status='ACTIVE',
        medical_info=validated_data.get('medical_info', ''),
        administrative_notes=validated_data.get('administrative_notes', '')
    )

    if validated_data.get('passport_photograph'):
        student.passport_photograph = validated_data['passport_photograph']
        student.save(update_fields=['passport_photograph', 'updated_at'])

    parent_credentials = None
    if new_guardian_data:
        parent_role, _ = Role.objects.get_or_create(
            name=Role.RoleChoices.PARENT,
            defaults={'description': 'Parent or guardian with access to linked student records.'},
        )
        parent_phone = new_guardian_data['phone_number']
        normalized_email = User.objects.normalize_email(new_guardian_data.get('email')) if new_guardian_data.get('email') else None
        try:
            # Keep the parent account and student admission in the same outer
            # transaction. The savepoint turns a concurrent unique-phone/email
            # collision into a validation error without leaving a partial student.
            with transaction.atomic():
                parent_user = User.objects.create_user(
                    phone_number=parent_phone,
                    email=normalized_email,
                    password=parent_phone,
                    first_name=new_guardian_data['first_name'].strip(),
                    last_name=new_guardian_data['last_name'].strip(),
                    is_active=True,
                    is_verified=bool(normalized_email),
                    must_change_password=True,
                )
        except IntegrityError as exc:
            raise ValidationError({
                'new_guardian': 'A school account already uses this parent phone number or email. Search for the existing account and select it instead.'
            }) from exc
        parent_user.roles.add(parent_role)
        parent_temp_password = parent_phone
        parent_credentials = {
            'phone_number': parent_phone,
            'temporary_password': parent_temp_password,
            'parent_name': f"{parent_user.first_name} {parent_user.last_name}".strip(),
        }
        guardians_data.append({
            'guardian': parent_user,
            'relationship_type': new_guardian_data.get('relationship_type', StudentGuardian.RelationshipChoices.GUARDIAN),
            'is_primary': new_guardian_data.get('is_primary', True),
            'is_emergency_contact': new_guardian_data.get('is_emergency_contact', True),
            'can_collect_student': True,
            'receives_notifications': True,
        })

    for guardian_info in guardians_data:
        guardian = guardian_info['guardian']
        if not hasattr(guardian, 'roles'):
            guardian = User.objects.get(pk=guardian)
        if not guardian.is_active or not guardian.roles.filter(name='PARENT').exists():
            raise ValidationError("Each linked guardian must be an active account with the PARENT role.")

        guardian_link = StudentGuardian(
            student=student,
            guardian=guardian,
            relationship_type=guardian_info.get('relationship_type', StudentGuardian.RelationshipChoices.FATHER),
            is_primary=guardian_info.get('is_primary', False),
            is_emergency_contact=guardian_info.get('is_emergency_contact', False),
            can_collect_student=guardian_info.get('can_collect_student', True),
            receives_notifications=guardian_info.get('receives_notifications', True)
        )
        guardian_link.full_clean()
        guardian_link.save()

    if enrollment_data:
        settings_obj = SchoolSettings.load()
        session = settings_obj.current_session
        term = settings_obj.current_term
        if not session:
            raise ValidationError("Cannot create an initial enrollment until a current academic session is configured.")
        if term and term.session_id != session.id:
            raise ValidationError("The current academic term does not belong to the current academic session.")

        class_value = enrollment_data.get('class_obj')
        class_instance = class_value if isinstance(class_value, Class) else Class.objects.get(pk=class_value)
        if not class_instance.is_active:
            raise ValidationError({'class_obj': 'The selected class is inactive.'})
        arm_value = enrollment_data.get('class_arm')
        class_arm_instance = (
            ClassArm.objects.select_for_update().get(pk=arm_value.pk if isinstance(arm_value, ClassArm) else arm_value)
            if arm_value else None
        )
        if class_arm_instance and class_arm_instance.class_obj_id != class_instance.id:
            raise ValidationError("The selected class arm does not belong to the selected class.")
        if class_arm_instance and not class_arm_instance.is_active:
            raise ValidationError({'class_arm': 'The selected class arm is inactive.'})
        if class_arm_instance:
            active_count = StudentEnrollment.objects.filter(
                academic_session=session,
                class_arm=class_arm_instance,
                status__in=[
                    StudentEnrollment.EnrollmentStatus.ENROLLED,
                    StudentEnrollment.EnrollmentStatus.REPEATING,
                ],
            ).count()
            if active_count >= class_arm_instance.capacity:
                raise ValidationError({
                    'class_arm': 'The selected class arm has reached its enrolment capacity.'
                })

        enrollment = StudentEnrollment(
            student=student,
            academic_session=session,
            academic_term=term,
            class_obj=class_instance,
            class_arm=class_arm_instance,
            enrollment_date=student.admission_date,
            status='ENROLLED',
            enrollment_type='NEW_ADMISSION',
            academic_track=enrollment_data.get('academic_track', StudentEnrollment.AcademicTrack.GENERAL),
            remarks=enrollment_data.get('remarks', 'Initial admission enrollment.')
        )
        enrollment.full_clean()
        enrollment.save()

    return student, temp_password, parent_credentials


@transaction.atomic
def promote_students_service(validated_data, admin_user=None, promotion_log=None):
    """
    Atomically promote a selected group using bounded bulk database operations.

    The implementation deliberately mirrors StudentEnrollment.save() for new
    enrolments (compulsory subject registration and automatic confirmation)
    while avoiding per-student save hooks and their repeated database queries.
    """
    from django.db.models import Count, F
    from apps.academics.models import ClassSubject
    from apps.students.models import StudentEnrollmentSubject
    from apps.audit.models import AuditLog, AuditAction, AuditCategory
    from django.contrib.contenttypes.models import ContentType
    from apps.audit.middleware import get_current_ip, get_current_user_agent
    from apps.audit.services import capture_model_state

    source_session = validated_data['source_session']
    destination_session = validated_data['destination_session']
    destination_class = validated_data['destination_class']
    destination_arm_value = validated_data.get('destination_class_arm')
    destination_arm_mapping = validated_data.get('destination_arm_mapping') or {}
    destination_track_mapping = {
        str(student_id): track
        for student_id, track in (validated_data.get('destination_track_mapping') or {}).items()
    }
    remarks = validated_data.get('remarks', 'Promoted to new academic session.')

    if source_session.pk == destination_session.pk:
        raise ValidationError('Source and destination academic sessions cannot be the same.')
    if not destination_class.is_active:
        raise ValidationError('The destination class is inactive.')

    supplied_students = validated_data['student_ids']
    student_ids = [
        value.pk if isinstance(value, Student) else value
        for value in supplied_students
    ]
    if len(student_ids) != len(set(student_ids)):
        raise ValidationError({'student_ids': 'A student can only be included once in a promotion request.'})

    # Lock the student rows once. This prevents two concurrent requests from
    # promoting the same student into different destination sessions.
    locked_students = list(
        Student.objects.select_for_update(of=('self',))
        .filter(pk__in=student_ids)
        .select_related('user')
    )
    students_by_id = {student.pk: student for student in locked_students}
    missing_students = [str(student_id) for student_id in student_ids if student_id not in students_by_id]
    if missing_students:
        raise ValidationError({'student_ids': f'Student records no longer exist: {", ".join(missing_students)}'})

    students = [students_by_id[student_id] for student_id in student_ids]
    inactive = [student.user.login_id or str(student.pk) for student in students
                if student.status != Student.StatusChoices.ACTIVE]
    if inactive:
        raise ValidationError({
            'student_ids': f'Inactive students cannot be promoted: {", ".join(inactive)}'
        })

    active_statuses = [
        StudentEnrollment.EnrollmentStatus.ENROLLED,
        StudentEnrollment.EnrollmentStatus.REPEATING,
    ]

    # Lock and fetch all source enrolments in one query.
    source_enrollments = list(
        StudentEnrollment.objects.select_for_update(of=('self',))
        .filter(
            student_id__in=student_ids,
            academic_session=source_session,
            status__in=active_statuses,
        )
        .select_related('student__user', 'academic_session', 'class_obj', 'class_arm')
    )
    source_by_student = {row.student_id: row for row in source_enrollments}
    missing = [str(student_id) for student_id in student_ids if student_id not in source_by_student]
    if missing:
        raise ValidationError({
            'student_ids': f'Students without an active source-session enrollment: {", ".join(missing)}'
        })

    unknown_track_ids = set(destination_track_mapping) - {str(student_id) for student_id in student_ids}
    if unknown_track_ids:
        raise ValidationError({
            'destination_track_mapping': 'Track assignments contain students outside this promotion.'
        })

    # Older in-flight jobs may have no stored mapping; they retain their source
    # track. New requests entering Senior Secondary are required by the serializer
    # to persist an explicit destination track for every selected student.
    destination_track_for_student = {
        student_id: destination_track_mapping.get(
            str(student_id), source_by_student[student_id].academic_track
        )
        for student_id in student_ids
    }

    # Recheck destination duplicates inside the transaction; serializer checks
    # alone are not sufficient when concurrent requests are possible.
    existing_destination_ids = set(
        StudentEnrollment.objects.filter(
            student_id__in=student_ids,
            academic_session=destination_session,
        ).values_list('student_id', flat=True)
    )
    if existing_destination_ids:
        raise ValidationError({
            'student_ids': 'These students already have an enrollment record in the destination session: '
            + ', '.join(str(value) for value in existing_destination_ids)
        })

    source_class = validated_data.get('source_class')
    source_arm = validated_data.get('source_class_arm')
    if source_arm and source_class and source_arm.class_obj_id != source_class.pk:
        raise ValidationError({'source_class_arm': 'The source arm does not belong to the selected source class.'})
    if source_arm and not source_class:
        raise ValidationError({'source_class': 'Select a source class when filtering by source arm.'})
    if source_class:
        outside = [
            str(student_id) for student_id, enrollment in source_by_student.items()
            if enrollment.class_obj_id != source_class.pk
            or (source_arm and enrollment.class_arm_id != source_arm.pk)
        ]
        if outside:
            raise ValidationError({
                'student_ids': f'Students outside the selected source class/arm: {", ".join(outside)}'
            })

    # Lock every destination arm in one query, then validate class ownership.
    target_arm_ids = set()
    if destination_arm_value:
        target_arm_ids.add(
            destination_arm_value.pk if isinstance(destination_arm_value, ClassArm)
            else destination_arm_value
        )
    for target_value in destination_arm_mapping.values():
        target_arm_ids.add(target_value.pk if isinstance(target_value, ClassArm) else target_value)

    locked_arms = {}
    if target_arm_ids:
        locked_arms = ClassArm.objects.select_for_update(of=('self',)).filter(
            pk__in=target_arm_ids
        ).select_related('class_obj').in_bulk()

    if len(locked_arms) != len(target_arm_ids):
        raise ValidationError({'destination_class_arm': 'One or more selected destination arms no longer exist.'})

    default_destination_arm = None
    if destination_arm_value:
        arm_id = destination_arm_value.pk if isinstance(destination_arm_value, ClassArm) else destination_arm_value
        default_destination_arm = locked_arms[arm_id]
        if default_destination_arm.class_obj_id != destination_class.pk or not default_destination_arm.is_active:
            raise ValidationError('The destination class arm is invalid or inactive.')

    destination_arms_by_source_key = {}
    if destination_arm_mapping:
        if default_destination_arm:
            raise ValidationError('Use either a single destination arm or an arm mapping, not both.')
        for source_key, target_value in destination_arm_mapping.items():
            arm_id = target_value.pk if isinstance(target_value, ClassArm) else target_value
            target_arm = locked_arms[arm_id]
            if target_arm.class_obj_id != destination_class.pk or not target_arm.is_active:
                raise ValidationError(f'Destination arm {target_arm} is not an active arm of the destination class.')
            destination_arms_by_source_key[str(source_key)] = target_arm

    destination_arm_for_student = {}
    grouped_target_counts = {}
    for student_id, source_enrollment in source_by_student.items():
        if destination_arms_by_source_key:
            source_key = str(source_enrollment.class_arm_id) if source_enrollment.class_arm_id else '__NO_ARM__'
            target_arm = destination_arms_by_source_key.get(source_key)
            if not target_arm:
                raise ValidationError({
                    'destination_arm_mapping': f'Missing destination arm mapping for source group {source_key}.'
                })
        else:
            target_arm = default_destination_arm
        destination_arm_for_student[student_id] = target_arm
        if target_arm:
            grouped_target_counts[target_arm.pk] = grouped_target_counts.get(target_arm.pk, 0) + 1

    # Aggregate destination occupancy once, after locking the arm rows. This
    # replaces one COUNT query and one model validation per student.
    if grouped_target_counts:
        existing_counts = dict(
            StudentEnrollment.objects.filter(
                academic_session=destination_session,
                class_arm_id__in=grouped_target_counts.keys(),
                status__in=active_statuses,
            )
            .values('class_arm_id')
            .annotate(total=Count('id'))
            .values_list('class_arm_id', 'total')
        )
        for target_arm_id, group_count in grouped_target_counts.items():
            target_arm = locked_arms[target_arm_id]
            if existing_counts.get(target_arm_id, 0) + group_count > target_arm.capacity:
                raise ValidationError({
                    'destination_class_arm': f'Destination arm {target_arm.name} does not have enough remaining capacity.'
                })

    # Resolve the destination term once, preserving the previous FIRST-term
    # preference and fallback to the session's first configured term.
    destination_terms = list(destination_session.terms.all())
    destination_term = next(
        (term for term in destination_terms if term.name == 'FIRST'),
        destination_terms[0] if destination_terms else None,
    )

    # Reproduce StudentEnrollment.save()'s automatic compulsory-subject
    # registration and auto-confirmation rules using one class-subject query.
    destination_class.get_or_create_session_curriculum(destination_session)
    class_subjects = list(
        ClassSubject.objects.filter(
            academic_session=destination_session,
            class_obj=destination_class,
            is_active=True,
            subject__is_active=True,
        ).select_related('subject').order_by('display_order', 'subject__name')
    )
    track_plans = {}
    for track in set(destination_track_for_student.values()):
        applicable_links = [link for link in class_subjects if link.is_available_for_track(track)]
        required_links = [link for link in applicable_links if link.is_required_for_track(track)]
        optional_count = sum(1 for link in applicable_links if not link.is_required_for_track(track))
        has_required_choice = any(
            link.choice_group and link.choice_group_min_select > 0
            for link in applicable_links
        )
        needs_student_selection = (
            optional_count > 0
            or has_required_choice
            or len(required_links) < destination_class.get_minimum_subject_count(track, destination_session)
        )
        track_plans[track] = (required_links, needs_student_selection)

    today = datetime.date.today()
    now = timezone.now()
    source_previous_status = {row.pk: row.status for row in source_enrollments}

    # Update source enrolments in one statement. bulk_update bypasses model
    # signals, so equivalent immutable audit records are written explicitly below.
    for source_enrollment in source_enrollments:
        source_enrollment.status = StudentEnrollment.EnrollmentStatus.COMPLETED
        source_enrollment.updated_at = now
    StudentEnrollment.objects.bulk_update(
        source_enrollments,
        ['status', 'updated_at'],
        batch_size=500,
    )

    destination_enrollments = []
    subject_registration_rows = []
    for student in students:
        source_enrollment = source_by_student[student.pk]
        target_arm = destination_arm_for_student[student.pk]
        destination_track = destination_track_for_student[student.pk]
        required_links, needs_student_selection = track_plans[destination_track]
        destination_enrollment = StudentEnrollment(
            student=student,
            academic_session=destination_session,
            academic_term=destination_term,
            class_obj=destination_class,
            class_arm=target_arm,
            enrollment_date=today,
            status=StudentEnrollment.EnrollmentStatus.ENROLLED,
            enrollment_type=StudentEnrollment.EnrollmentType.PROMOTION,
            academic_track=destination_track,
            remarks=remarks,
            subjects_submitted=not needs_student_selection,
            subjects_confirmed=not needs_student_selection,
            subjects_submitted_at=None if needs_student_selection else now,
        )
        destination_enrollments.append(destination_enrollment)

    StudentEnrollment.objects.bulk_create(destination_enrollments, batch_size=500)

    for enrollment in destination_enrollments:
        required_links, _needs_student_selection = track_plans[enrollment.academic_track]
        subject_registration_rows.extend(
            StudentEnrollmentSubject(
                student_enrollment=enrollment,
                class_subject=class_subject,
            )
            for class_subject in required_links
        )
    if subject_registration_rows:
        StudentEnrollmentSubject.objects.bulk_create(
            subject_registration_rows,
            batch_size=1000,
            ignore_conflicts=True,
        )

    log_remarks = remarks
    if destination_arms_by_source_key:
        mapping_labels = []
        for source_key, target_arm in destination_arms_by_source_key.items():
            source_label = 'No source arm' if source_key == '__NO_ARM__' else source_key
            mapping_labels.append(f'{source_label} -> {target_arm.name}')
        log_remarks = f'{remarks}\nArm mapping: {", ".join(mapping_labels)}'

    if promotion_log is None:
        promotion_log = StudentPromotionLog.objects.create(
            source_session=source_session,
            destination_session=destination_session,
            destination_class=destination_class,
            destination_class_arm=default_destination_arm if not destination_arms_by_source_key else None,
            promoted_students_count=len(students),
            promoted_by=admin_user,
            remarks=log_remarks,
        )
    else:
        # A resumable promotion job owns one audit log across all its chunks.
        # The job row is locked by the caller, and this update is in the same
        # transaction as the enrolment changes for the current chunk.
        if promotion_log.promoted_students_count == 0:
            promotion_log.remarks = log_remarks
            promotion_log.save(update_fields=['remarks', 'updated_at'])
        StudentPromotionLog.objects.filter(pk=promotion_log.pk).update(
            promoted_students_count=F('promoted_students_count') + len(students),
            updated_at=timezone.now(),
        )
        promotion_log.refresh_from_db(fields=['promoted_students_count'])

    # bulk_create/bulk_update intentionally bypass Django model signals. Write
    # equivalent per-enrolment audit rows in batches and invalidate dashboard
    # aggregates once after the transaction commits.
    content_type = ContentType.objects.get_for_model(StudentEnrollment)
    actor_identifier = (
        getattr(admin_user, 'login_id', None)
        or getattr(admin_user, 'email', None)
        or (str(admin_user.pk) if admin_user else 'SYSTEM')
    )
    ip_address = get_current_ip()
    user_agent = get_current_user_agent()
    audit_metadata = {
        'operation': 'bulk_student_promotion',
        'promotion_log_id': str(promotion_log.pk),
        'source_session_id': str(source_session.pk),
        'destination_session_id': str(destination_session.pk),
    }
    audit_rows = []
    for source_enrollment in source_enrollments:
        audit_rows.append(AuditLog(
            actor=admin_user,
            actor_identifier=actor_identifier,
            action=AuditAction.UPDATE,
            category=AuditCategory.STUDENTS,
            content_type=content_type,
            object_id=str(source_enrollment.pk),
            object_repr=str(source_enrollment)[:255],
            description=f'Updated Student Enrollment: {source_enrollment}',
            previous_values={'status': source_previous_status[source_enrollment.pk]},
            new_values={'status': StudentEnrollment.EnrollmentStatus.COMPLETED},
            metadata=audit_metadata,
            ip_address=ip_address,
            user_agent=user_agent,
        ))
    for enrollment in destination_enrollments:
        audit_rows.append(AuditLog(
            actor=admin_user,
            actor_identifier=actor_identifier,
            action=AuditAction.CREATE,
            category=AuditCategory.STUDENTS,
            content_type=content_type,
            object_id=str(enrollment.pk),
            object_repr=str(enrollment)[:255],
            description=f'Created Student Enrollment: {enrollment}',
            new_values=capture_model_state(enrollment),
            metadata=audit_metadata,
            ip_address=ip_address,
            user_agent=user_agent,
        ))
    if audit_rows:
        AuditLog.objects.bulk_create(audit_rows, batch_size=500)

    def invalidate_dashboard_cache():
        from apps.dashboard.cache import bump_dashboard_cache_version
        bump_dashboard_cache_version()

    transaction.on_commit(invalidate_dashboard_cache, robust=True)
    return promotion_log, len(students)

def validate_enrollment_subject_selection(enrollment, requested_ids, for_submission=False):
    """Validate a selection against the student's academic track and class rules."""
    from apps.academics.models import ClassSubject

    track = enrollment.academic_track
    active_links = list(
        ClassSubject.objects.filter(
            academic_session=enrollment.academic_session,
            class_obj=enrollment.class_obj,
            is_active=True,
            subject__is_active=True,
        ).select_related('subject').order_by('display_order', 'subject__name')
    )
    applicable_links = [link for link in active_links if link.is_available_for_track(track)]
    if not applicable_links:
        raise ValidationError('No active subjects are configured for this academic track.')

    requested_ids = set(requested_ids)
    applicable_by_subject = {link.subject_id: link for link in applicable_links}
    # An inactive subject already on the student's registration may be retained
    # for history, but it cannot be newly selected.
    current_links = list(
        enrollment.subject_registrations.select_related('class_subject__subject')
    )
    for row in current_links:
        link = row.class_subject
        if link.subject_id not in applicable_by_subject:
            applicable_by_subject[link.subject_id] = link
    unknown_ids = requested_ids - set(applicable_by_subject)
    if unknown_ids:
        raise ValidationError({
            'subject_ids': 'One or more selected subjects are not available for this student’s academic track.'
        })

    required_links = [link for link in applicable_links if link.is_required_for_track(track)]
    required_ids = {link.subject_id for link in required_links}
    missing_required = required_ids - requested_ids
    if missing_required:
        missing_names = [link.subject.name for link in required_links if link.subject_id in missing_required]
        raise ValidationError({
            'subject_ids': f'These subjects are compulsory for the {track.title()} track: {", ".join(missing_names)}.'
        })

    groups = {}
    for link in applicable_links:
        if not link.choice_group:
            continue
        group = groups.setdefault(link.choice_group, {
            'subject_ids': set(),
            'minimum': link.choice_group_min_select,
            'maximum': link.choice_group_max_select,
            'links': [],
        })
        if group['minimum'] != link.choice_group_min_select or group['maximum'] != link.choice_group_max_select:
            raise ValidationError({
                'choice_group': f'Class configuration error: all subjects in “{link.choice_group}” must use the same minimum and maximum selections.'
            })
        group['subject_ids'].add(link.subject_id)
        group['links'].append(link)

    for group_name, group in groups.items():
        selected_count = len(group['subject_ids'] & requested_ids)
        if selected_count > group['maximum']:
            if group['maximum'] == 1:
                message = f'Select at most one subject from the “{group_name}” choice group; {selected_count} are currently selected.'
            else:
                message = f'Select no more than {group["maximum"]} subject(s) from “{group_name}”; {selected_count} are currently selected.'
            raise ValidationError({'subject_ids': message})
        if for_submission and selected_count < group['minimum']:
            raise ValidationError({
                'subject_ids': (
                    f'Select at least {group["minimum"]} subject(s) from “{group_name}” before submitting.'
                )
            })
        if group['minimum'] > len(group['subject_ids']):
            raise ValidationError({
                'choice_group': f'Class configuration error: “{group_name}” requires more choices than are available to the {track.title()} track.'
            })

    minimum_count = enrollment.class_obj.get_minimum_subject_count(track, enrollment.academic_session)
    if minimum_count > len(applicable_links):
        raise ValidationError({
            'subject_ids': (
                f'Class configuration error: the {track.title()} track requires at least {minimum_count} subjects, '
                f'but only {len(applicable_links)} active subject(s) are available.'
            )
        })
    if for_submission and len(requested_ids) < minimum_count:
        raise ValidationError({
            'subject_ids': (
                f'This {track.title()} student must register at least {minimum_count} subjects. '
                f'{len(requested_ids)} subject(s) are currently selected.'
            )
        })

    return applicable_by_subject, requested_ids


def legacy_registration_is_read_only(enrollment):
    from apps.academics.models import TermCurriculumRelease
    return TermCurriculumRelease.objects.filter(
        class_obj_id=enrollment.class_obj_id,
        academic_term__session_id=enrollment.academic_session_id,
        academic_term__is_current=True,
    ).exists()


def assert_legacy_registration_writable(enrollment):
    if legacy_registration_is_read_only(enrollment):
        raise ValidationError(
            'The current class and term use independent term registrations. '
            'Use the Term registrations workspace; legacy session records are read-only.'
        )


@transaction.atomic
def update_enrollment_subject_selection(enrollment, subject_ids, admin_user=None, admin_override=False):
    """Save a draft selection or an administrator's post-submission correction."""
    assert_legacy_registration_writable(enrollment)
    admin_override = admin_override or admin_user is not None
    from apps.examinations.models import (
        ResultWorkflowStatus,
        StudentResult,
        StudentScore,
        StudentTermSummary,
    )
    from .models import StudentEnrollmentSubject

    active_statuses = [
        StudentEnrollment.EnrollmentStatus.ENROLLED,
        StudentEnrollment.EnrollmentStatus.REPEATING,
    ]
    if enrollment.status not in active_statuses:
        raise ValidationError('Subjects can only be changed for an active or repeating enrollment.')
    if enrollment.subjects_submitted and not admin_override:
        raise ValidationError('This subject registration has already been submitted. Only an administrator can make changes now.')

    selectable_by_subject, requested_ids = validate_enrollment_subject_selection(
        enrollment, subject_ids, for_submission=admin_override
    )
    current_rows = list(enrollment.subject_registrations.select_related('class_subject__subject'))
    current_by_subject = {row.class_subject.subject_id: row.class_subject for row in current_rows}

    removed_ids = set(current_by_subject) - requested_ids
    locked_statuses = [
        ResultWorkflowStatus.APPROVED,
        ResultWorkflowStatus.PUBLISHED,
        ResultWorkflowStatus.LOCKED,
    ]
    if StudentTermSummary.objects.filter(
        student_enrollment=enrollment, status__in=locked_statuses
    ).exists() or StudentResult.objects.filter(
        student_enrollment=enrollment, status__in=locked_statuses
    ).exists():
        raise ValidationError(
            'This student has approved, published or locked results. Reopen the results before changing the subject combination.'
        )

    for subject_id in removed_ids:
        if StudentScore.objects.filter(
            student_enrollment=enrollment, subject_id=subject_id
        ).exists() or StudentResult.objects.filter(
            student_enrollment=enrollment, subject_id=subject_id
        ).exists():
            link = current_by_subject[subject_id]
            raise ValidationError({
                'subject_ids': (
                    f'{link.subject.name} has score or result history and cannot be removed '
                    'from this academic-session enrollment.'
                )
            })

    changed = requested_ids != set(current_by_subject)
    if changed:
        enrollment.subject_registrations.filter(
            class_subject__subject_id__in=removed_ids
        ).delete()
        StudentEnrollmentSubject.objects.bulk_create(
            [
                StudentEnrollmentSubject(
                    student_enrollment=enrollment,
                    class_subject=selectable_by_subject[subject_id],
                )
                for subject_id in requested_ids - set(current_by_subject)
            ],
            ignore_conflicts=True,
        )

        # Computed results are derived data. Preserve raw score history and
        # force fresh computation after an administrator-approved correction.
        StudentResult.objects.filter(
            student_enrollment=enrollment,
            academic_term__session=enrollment.academic_session,
        ).delete()
        StudentTermSummary.objects.filter(
            student_enrollment=enrollment,
            academic_term__session=enrollment.academic_session,
        ).delete()

    update_fields = ['updated_at']
    if changed and admin_override:
        if enrollment.subjects_submitted:
            # Post-submission corrections require a fresh administrator confirmation.
            enrollment.subjects_confirmed = False
            update_fields.append('subjects_confirmed')
        else:
            # An administrator may complete and approve a draft registration directly.
            enrollment.subjects_submitted = True
            enrollment.subjects_submitted_at = timezone.now()
            enrollment.subjects_confirmed = True
            update_fields.extend(['subjects_submitted', 'subjects_submitted_at', 'subjects_confirmed'])
    elif changed and not admin_override:
        enrollment.subjects_confirmed = False
        update_fields.append('subjects_confirmed')
    enrollment.save(update_fields=update_fields)

    if changed and admin_user is not None:
        from apps.audit.models import AuditAction, AuditCategory
        from apps.audit.services import log_audit_event

        selected_names = [selectable_by_subject[subject_id].subject.name for subject_id in requested_ids]
        previous_names = [link.subject.name for link in current_by_subject.values()]
        log_audit_event(
            action=AuditAction.UPDATE,
            category=AuditCategory.STUDENTS,
            description=(
                f"Updated the subject combination for {enrollment.student} "
                f"in {enrollment.class_obj.name} ({enrollment.academic_session.name})."
            ),
            actor=admin_user,
            affected_object=enrollment,
            previous_values={'subjects': previous_names},
            new_values={'subjects': selected_names},
            metadata={
                'enrollment_id': str(enrollment.id),
                'student_id': str(enrollment.student_id),
                'academic_session_id': str(enrollment.academic_session_id),
                'class_id': str(enrollment.class_obj_id),
                'academic_track': enrollment.academic_track,
            },
        )
    return enrollment


@transaction.atomic
def submit_enrollment_subject_selection(enrollment, submitted_by=None):
    """Validate and lock a student/parent-submitted subject selection."""
    assert_legacy_registration_writable(enrollment)
    if enrollment.subjects_submitted:
        raise ValidationError('This subject registration has already been submitted.')
    if enrollment.status not in [
        StudentEnrollment.EnrollmentStatus.ENROLLED,
        StudentEnrollment.EnrollmentStatus.REPEATING,
    ]:
        raise ValidationError('Only active or repeating enrollments can submit subject registrations.')

    selected_ids = list(enrollment.subject_registrations.values_list('class_subject__subject_id', flat=True))
    validate_enrollment_subject_selection(enrollment, selected_ids, for_submission=True)
    enrollment.subjects_submitted = True
    enrollment.subjects_submitted_at = timezone.now()
    enrollment.subjects_confirmed = False
    enrollment.save(update_fields=[
        'subjects_submitted', 'subjects_submitted_at', 'subjects_confirmed', 'updated_at'
    ])
    return enrollment


@transaction.atomic
def confirm_enrollment_subject_selection(enrollment, admin_user=None):
    """Administrator-confirm a valid submitted, draft or system-inherited combination."""
    assert_legacy_registration_writable(enrollment)
    if enrollment.status not in [
        StudentEnrollment.EnrollmentStatus.ENROLLED,
        StudentEnrollment.EnrollmentStatus.REPEATING,
    ]:
        raise ValidationError('Only active or repeating enrollments can have subject registrations confirmed.')

    was_submitted = bool(enrollment.subjects_submitted)
    selected_ids = list(
        enrollment.subject_registrations.values_list(
            'class_subject__subject_id', flat=True
        )
    )
    # This is the same strict validation used for student submission. An
    # inherited-only combination can be confirmed when it already satisfies
    # compulsory subjects, track rules, choice-group minimums and class minimums.
    validate_enrollment_subject_selection(
        enrollment, selected_ids, for_submission=True
    )

    if not was_submitted:
        # The administrator is accepting the existing inherited/draft selection
        # on behalf of the student so it can enter the protected result workflow.
        enrollment.subjects_submitted = True
        enrollment.subjects_submitted_at = timezone.now()
    enrollment.subjects_confirmed = True
    enrollment.save(update_fields=[
        'subjects_submitted', 'subjects_submitted_at',
        'subjects_confirmed', 'updated_at',
    ])

    if admin_user is not None:
        from apps.audit.models import AuditAction, AuditCategory
        from apps.audit.services import log_audit_event
        log_audit_event(
            action=AuditAction.UPDATE,
            category=AuditCategory.STUDENTS,
            description=(
                f"Administrator confirmed the {'student-submitted' if was_submitted else 'inherited or unsubmitted'} "
                f"subject combination for {enrollment.student} in {enrollment.academic_session.name}."
            ),
            actor=admin_user,
            affected_object=enrollment,
            metadata={
                'enrollment_id': str(enrollment.id),
                'student_id': str(enrollment.student_id),
                'academic_track': enrollment.academic_track,
                'was_submitted_before_confirmation': was_submitted,
                'confirmation_source': (
                    'STUDENT_SUBMITTED' if was_submitted
                    else 'ADMIN_CONFIRMED_UNSUBMITTED'
                ),
                'selected_subject_ids': [str(value) for value in selected_ids],
            },
        )
    return enrollment

