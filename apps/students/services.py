import datetime
from django.db import transaction
from django.contrib.auth import get_user_model
from django.utils.crypto import get_random_string
from apps.accounts.models import Role
from apps.academics.models import AcademicSession, SchoolSettings
from .models import Student, StudentGuardian, StudentEnrollment
from apps.academics.models import SchoolSettings, Class, ClassArm
from .models import StudentPromotionLog
from django.core.exceptions import ValidationError


User = get_user_model()


def generate_admission_number():
    """
    Atomically generates the next unique admission number for the current year.
    Format: STU-YYYY-XXXX (e.g., STU-2026-0001)
    Uses select_for_update() to lock database rows and prevent race conditions.
    """
    current_year = datetime.date.today().year
    prefix = f"STU-{current_year}-"
    
    with transaction.atomic():
        last_user = (
            User.objects.filter(login_id__startswith=prefix)
            .select_for_update()
            .order_by('login_id')
            .last()
        )
        
        if last_user and last_user.login_id:
            try:
                last_seq = int(last_user.login_id.split('-')[-1])
                new_seq = last_seq + 1
            except ValueError:
                new_seq = 1
        else:
            new_seq = 1
            
        return f"{prefix}{new_seq:04d}"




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
    enrollment_data = validated_data.pop('enrollment', None)
    existing_user = validated_data.pop('existing_user', None)

    if existing_user is not None:
        user = User.objects.select_for_update().get(pk=existing_user.pk)
        if not user.is_active:
            raise ValidationError({'existing_user_id': 'The selected account is inactive.'})
        if hasattr(user, 'student_profile'):
            raise ValidationError({
                'existing_user_id': 'This account already has a Student profile. Restore its STUDENT role through role management instead.'
            })

        updates = []
        if not user.login_id:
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
        admission_number = generate_admission_number()
        temp_password = get_random_string(length=12)
        user = User.objects.create_user(
            login_id=admission_number,
            email=validated_data.get('email'),
            password=temp_password,
            first_name=validated_data['first_name'],
            last_name=validated_data['last_name'],
            is_active=True,
            is_verified=True if validated_data.get('email') else False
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
        date_of_birth=validated_data['date_of_birth'],
        gender=validated_data['gender'],
        nationality=validated_data.get('nationality', 'Nigerian'),
        state_of_origin=validated_data.get('state_of_origin', ''),
        lga=validated_data.get('lga', ''),
        residential_address=validated_data.get('residential_address', ''),
        admission_date=validated_data.get('admission_date', datetime.date.today()),
        status='ACTIVE',
        medical_info=validated_data.get('medical_info', ''),
        administrative_notes=validated_data.get('administrative_notes', '')
    )

    if validated_data.get('passport_photograph'):
        student.passport_photograph = validated_data['passport_photograph']
        student.save(update_fields=['passport_photograph', 'updated_at'])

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
            remarks=enrollment_data.get('remarks', 'Initial admission enrollment.')
        )
        enrollment.full_clean()
        enrollment.save()

    return student, temp_password


@transaction.atomic
def promote_students_service(validated_data, admin_user=None):
    """
    Atomically promotes a list of students from a source session to a destination session/class:
    1. Validates source session, destination session, class, and optional arm.
    2. Ensures students have an enrollment in the source session.
    3. Prevents duplicate enrollments in the destination session.
    4. Creates new StudentEnrollment records with type 'PROMOTION'.
    5. Creates a StudentPromotionLog audit record.
    """
    source_session_value = validated_data['source_session']
    destination_session_value = validated_data['destination_session']
    student_values = validated_data['student_ids']
    destination_class_value = validated_data['destination_class']
    destination_arm_value = validated_data.get('destination_class_arm')
    remarks = validated_data.get('remarks', 'Promoted to new academic session.')

    # 1. Fetch related objects
    source_session = (
        source_session_value if isinstance(source_session_value, AcademicSession)
        else AcademicSession.objects.get(pk=source_session_value)
    )
    destination_session = (
        destination_session_value if isinstance(destination_session_value, AcademicSession)
        else AcademicSession.objects.get(pk=destination_session_value)
    )
    destination_class = (
        destination_class_value if isinstance(destination_class_value, Class)
        else Class.objects.get(pk=destination_class_value)
    )

    if source_session.id == destination_session.id:
        raise ValidationError('Source and destination academic sessions cannot be the same.')
    if not destination_class.is_active:
        raise ValidationError('The destination class is inactive.')

    student_ids_for_request = [
        student_value.pk if isinstance(student_value, Student) else student_value
        for student_value in student_values
    ]
    if len(student_ids_for_request) != len(set(student_ids_for_request)):
        raise ValidationError({'student_ids': 'A student can only be included once in a promotion request.'})
    
    destination_arm = None
    if destination_arm_value:
        destination_arm = (
            ClassArm.objects.select_for_update().get(
                pk=destination_arm_value.pk if isinstance(destination_arm_value, ClassArm) else destination_arm_value
            )
        )
        if destination_arm.class_obj != destination_class:
            raise ValidationError("The selected class arm does not belong to the destination class.")
        if not destination_arm.is_active:
            raise ValidationError('The destination class arm is inactive.')

        active_statuses = [
            StudentEnrollment.EnrollmentStatus.ENROLLED,
            StudentEnrollment.EnrollmentStatus.REPEATING,
        ]
        current_arm_count = StudentEnrollment.objects.filter(
            academic_session=destination_session,
            class_arm=destination_arm,
            status__in=active_statuses,
        ).count()
        already_in_destination_arm = StudentEnrollment.objects.filter(
            academic_session=destination_session,
            class_arm=destination_arm,
            student_id__in=student_ids_for_request,
            status__in=active_statuses,
        ).count()
        projected_count = current_arm_count + len(student_ids_for_request) - already_in_destination_arm
        if projected_count > destination_arm.capacity:
            raise ValidationError("The selected destination class arm does not have enough remaining capacity for this promotion.")

    promoted_count = 0
    today = datetime.date.today()

    for student_value in student_values:
        student = student_value if isinstance(student_value, Student) else Student.objects.get(pk=student_value)
        if student.status != Student.StatusChoices.ACTIVE:
            raise ValidationError({
                'student_ids': f'Student {student} is not active and cannot be promoted.'
            })

        # Verify student was enrolled in the source session
        source_enrollment = StudentEnrollment.objects.filter(
            student=student,
            academic_session=source_session,
            status__in=[
                StudentEnrollment.EnrollmentStatus.ENROLLED,
                StudentEnrollment.EnrollmentStatus.REPEATING,
            ],
        ).first()

        if not source_enrollment:
            raise ValidationError(f"Student {student} does not have an active enrollment in the source session ({source_session.name}).")

        # Mark source enrollment as completed
        source_enrollment.status = StudentEnrollment.EnrollmentStatus.COMPLETED
        source_enrollment.save(update_fields=['status'])

        # Check if already enrolled in destination session
        dest_enrollment, created = StudentEnrollment.objects.get_or_create(
            student=student,
            academic_session=destination_session,
            defaults={
                'academic_term': destination_session.terms.filter(name='FIRST').first() or destination_session.terms.first(),
                'class_obj': destination_class,
                'class_arm': destination_arm,
                'enrollment_date': today,
                'status': StudentEnrollment.EnrollmentStatus.ENROLLED,
                'enrollment_type': StudentEnrollment.EnrollmentType.PROMOTION,
                'remarks': remarks
            }
        )

        if not created:
            # Update existing destination enrollment if re-running or adjusting
            dest_enrollment.class_obj = destination_class
            dest_enrollment.class_arm = destination_arm
            dest_enrollment.status = StudentEnrollment.EnrollmentStatus.ENROLLED
            dest_enrollment.enrollment_type = StudentEnrollment.EnrollmentType.PROMOTION
            dest_enrollment.remarks = remarks

        dest_enrollment.full_clean()
        dest_enrollment.save()

        promoted_count += 1

    # 2. Create promotion audit log
    log = StudentPromotionLog.objects.create(
        source_session=source_session,
        destination_session=destination_session,
        destination_class=destination_class,
        destination_class_arm=destination_arm,
        promoted_students_count=promoted_count,
        promoted_by=admin_user,
        remarks=remarks
    )

    return log, promoted_count