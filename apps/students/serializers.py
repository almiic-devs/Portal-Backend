import json
from django.db import transaction
from django.db.models import Count
from rest_framework import serializers
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from apps.accounts.serializers import UserSerializer
from apps.accounts.phone_numbers import normalize_phone_number, PhoneNumberFormatError
from apps.academics.serializers import AcademicSessionSerializer, ClassSerializer, ClassArmSerializer
from apps.academics.models import AcademicSession, AcademicTerm, Class, ClassArm, SchoolSettings
from .models import Student, StudentGuardian, StudentEnrollment, StudentDocument
from .services import promote_students_service, provision_student_account

User = get_user_model()

class StudentGuardianSerializer(serializers.ModelSerializer):
    guardian_details = UserSerializer(source='guardian', read_only=True)
    guardian_id = serializers.UUIDField(write_only=True)

    class Meta:
        model = StudentGuardian
        fields = [
            'id', 'student', 'guardian_id', 'guardian_details',
            'relationship_type', 'is_primary', 'is_emergency_contact',
            'can_collect_student', 'receives_notifications', 'created_at'
        ]
        read_only_fields = ['id', 'student', 'created_at']


class StudentEnrollmentSerializer(serializers.ModelSerializer):
    academic_session_details = AcademicSessionSerializer(source='academic_session', read_only=True)
    class_details = ClassSerializer(source='class_obj', read_only=True)
    class_arm_details = ClassArmSerializer(source='class_arm', read_only=True)
    
    class_obj = serializers.UUIDField(write_only=True)
    class_arm = serializers.UUIDField(write_only=True, required=False, allow_null=True)

    class Meta:
        model = StudentEnrollment
        fields = [
            'id', 'student', 'academic_session', 'academic_session_details',
            'academic_term', 'class_obj', 'class_details', 'class_arm',
            'class_arm_details', 'enrollment_date', 'status', 'enrollment_type',
            'remarks', 'academic_track', 'subjects_submitted', 'subjects_submitted_at', 'subjects_confirmed', 'created_at'
        ]
        read_only_fields = ['id', 'student', 'academic_session', 'academic_track', 'subjects_submitted', 'subjects_submitted_at', 'subjects_confirmed', 'created_at']


class StudentDocumentSerializer(serializers.ModelSerializer):
    uploaded_by_name = serializers.ReadOnlyField(source='uploaded_by.get_full_name')

    class Meta:
        model = StudentDocument
        fields = ['id', 'student', 'document_type', 'file', 'description', 'uploaded_by', 'uploaded_by_name', 'created_at']
        read_only_fields = ['id', 'student', 'uploaded_by', 'created_at']

    def validate_file(self, value):
        max_size = 5 * 1024 * 1024  # 5MB limit
        if value.size > max_size:
            raise serializers.ValidationError("File size cannot exceed 5MB.")
        return value


class StudentSerializer(serializers.ModelSerializer):
    date_of_birth = serializers.DateField(required=True, allow_null=False)
    gender = serializers.ChoiceField(choices=Student.GenderChoices.choices, required=True, allow_null=False)
    admission_date = serializers.DateField(required=True, allow_null=False)
    user = UserSerializer(read_only=True)
    admission_number = serializers.CharField(source='user.login_id', read_only=True)
    email = serializers.EmailField(source='user.email', read_only=True)
    guardians = StudentGuardianSerializer(many=True, read_only=True)
    enrollments = StudentEnrollmentSerializer(many=True, read_only=True)
    documents = StudentDocumentSerializer(many=True, read_only=True)
    gender_display = serializers.CharField(source='get_gender_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = Student
        fields = [
            'id', 'user', 'admission_number', 'email', 'first_name', 'middle_name',
            'last_name', 'date_of_birth', 'gender', 'gender_display',
            'passport_photograph', 'nationality', 'state_of_origin', 'lga',
            'residential_address', 'admission_date', 'status', 'status_display',
            'medical_info', 'administrative_notes', 'guardians', 'enrollments',
            'documents', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'user', 'admission_number', 'email', 'created_at', 'updated_at']

    @transaction.atomic
    def update(self, instance, validated_data):
        first_name = validated_data.get('first_name', instance.first_name)
        last_name = validated_data.get('last_name', instance.last_name)
        student = super().update(instance, validated_data)
        user_updates = []
        if student.user.first_name != first_name:
            student.user.first_name = first_name
            user_updates.append('first_name')
        if student.user.last_name != last_name:
            student.user.last_name = last_name
            user_updates.append('last_name')
        if user_updates:
            student.user.save(update_fields=user_updates)
        return student


class StudentReadSerializer(StudentSerializer):
    """Read serializer for non-administrators; excludes internal admin notes."""

    class Meta(StudentSerializer.Meta):
        fields = [field for field in StudentSerializer.Meta.fields if field != 'administrative_notes']
        read_only_fields = fields


class StudentListSessionSerializer(serializers.ModelSerializer):
    """Small session representation used by student directory rows."""
    class Meta:
        model = AcademicSession
        fields = ['id', 'name']
        read_only_fields = fields


class StudentListClassSerializer(serializers.ModelSerializer):
    """Small class representation used by student directory rows."""
    class Meta:
        model = Class
        fields = ['id', 'name', 'code']
        read_only_fields = fields


class StudentListClassArmSerializer(serializers.ModelSerializer):
    class Meta:
        model = ClassArm
        fields = ['id', 'name']
        read_only_fields = fields


class StudentListEnrollmentSerializer(serializers.ModelSerializer):
    academic_session_details = StudentListSessionSerializer(source='academic_session', read_only=True)
    class_details = StudentListClassSerializer(source='class_obj', read_only=True)
    class_arm_details = StudentListClassArmSerializer(source='class_arm', read_only=True)

    class Meta:
        model = StudentEnrollment
        fields = [
            'id', 'academic_session', 'academic_session_details', 'class_obj',
            'class_details', 'class_arm', 'class_arm_details', 'enrollment_date', 'status'
        ]
        read_only_fields = fields


class StudentListUserSerializer(serializers.ModelSerializer):
    roles = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ['id', 'login_id', 'email', 'is_verified', 'is_active', 'is_superuser', 'roles']
        read_only_fields = fields

    def get_roles(self, obj):
        return [{'id': str(role.pk), 'name': role.name} for role in obj.roles.all()]


class StudentListSerializer(serializers.ModelSerializer):
    """Minimal student directory row. Full profile data remains on retrieve."""
    admission_number = serializers.CharField(source='user.login_id', read_only=True)
    email = serializers.EmailField(source='user.email', read_only=True)
    gender_display = serializers.CharField(source='get_gender_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    is_super_admin = serializers.SerializerMethodField()
    current_enrollment = serializers.SerializerMethodField()

    class Meta:
        model = Student
        fields = [
            'id', 'admission_number', 'email', 'first_name', 'middle_name',
            'last_name', 'gender', 'gender_display', 'passport_photograph',
            'admission_date', 'status', 'status_display', 'is_super_admin',
            'current_enrollment',
        ]
        read_only_fields = fields

    def get_is_super_admin(self, obj):
        user = obj.user
        if user.is_superuser:
            return True
        return any(role.name == 'SUPER_ADMIN' for role in user.roles.all())

    def get_current_enrollment(self, obj):
        # The view prefetches at most one enrollment and its three lookup relations.
        records = getattr(obj, '_list_enrollments', None) or []
        if not records:
            return None
        record = records[0]
        return {
            'id': str(record.pk),
            'academic_session_id': str(record.academic_session_id) if record.academic_session_id else None,
            'academic_session_name': record.academic_session.name if record.academic_session_id else None,
            'class_id': str(record.class_obj_id) if record.class_obj_id else None,
            'class_name': record.class_obj.name if record.class_obj_id else None,
            'class_code': record.class_obj.code if record.class_obj_id else None,
            'class_arm_id': str(record.class_arm_id) if record.class_arm_id else None,
            'class_arm_name': record.class_arm.name if record.class_arm_id else None,
            'enrollment_date': record.enrollment_date,
            'status': record.status,
        }


class InitialEnrollmentInputSerializer(serializers.Serializer):
    class_obj = serializers.PrimaryKeyRelatedField(queryset=Class.objects.filter(is_active=True), required=True)
    class_arm = serializers.PrimaryKeyRelatedField(queryset=ClassArm.objects.filter(is_active=True), required=False, allow_null=True)
    remarks = serializers.CharField(required=False, allow_blank=True)
    academic_track = serializers.ChoiceField(choices=StudentEnrollment.AcademicTrack.choices, required=False, default=StudentEnrollment.AcademicTrack.GENERAL)


class GuardianInputSerializer(serializers.Serializer):
    guardian = serializers.PrimaryKeyRelatedField(queryset=User.objects.filter(is_active=True), required=True)
    relationship_type = serializers.ChoiceField(choices=StudentGuardian.RelationshipChoices.choices, required=True)
    is_primary = serializers.BooleanField(default=False)
    is_emergency_contact = serializers.BooleanField(default=False)

    def validate_guardian(self, value):
        if not value.roles.filter(name='PARENT').exists():
            raise serializers.ValidationError('The selected account must have the PARENT role.')
        return value


class NewGuardianInputSerializer(serializers.Serializer):
    first_name = serializers.CharField(max_length=150, required=True, allow_blank=False)
    last_name = serializers.CharField(max_length=150, required=True, allow_blank=False)
    phone_number = serializers.CharField(max_length=32, required=True, allow_blank=False)
    email = serializers.EmailField(required=False, allow_blank=True, allow_null=True)
    relationship_type = serializers.ChoiceField(
        choices=StudentGuardian.RelationshipChoices.choices,
        default=StudentGuardian.RelationshipChoices.GUARDIAN,
    )
    is_primary = serializers.BooleanField(default=True)
    is_emergency_contact = serializers.BooleanField(default=True)

    def validate_phone_number(self, value):
        try:
            return normalize_phone_number(value)
        except PhoneNumberFormatError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate_email(self, value):
        return (value or '').strip() or None

    def validate(self, attrs):
        phone_number = attrs['phone_number']
        existing_phone = User.objects.filter(phone_number=phone_number).first()
        if existing_phone:
            if existing_phone.roles.filter(name='PARENT').exists():
                message = 'A parent account already uses this phone number. Search for and select the existing parent instead.'
            else:
                message = 'This phone number is already associated with another school account.'
            raise serializers.ValidationError({'phone_number': message})

        email = attrs.get('email')
        if email and User.objects.filter(email__iexact=email).exists():
            raise serializers.ValidationError({
                'email': 'An account already uses this email address. Use a different email or leave it blank.'
            })
        return attrs


class StudentProvisioningSerializer(serializers.Serializer):
    login_id = serializers.CharField(max_length=100, required=False, allow_blank=True, write_only=True)
    existing_user_id = serializers.PrimaryKeyRelatedField(
        source='existing_user',
        queryset=User.objects.all(),
        required=False,
        write_only=True,
    )
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    middle_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    email = serializers.EmailField(required=False, allow_blank=True, allow_null=True)
    date_of_birth = serializers.DateField(required=True)
    gender = serializers.ChoiceField(choices=Student.GenderChoices.choices, required=True)
    passport_photograph = serializers.ImageField(required=False, allow_null=True)
    nationality = serializers.CharField(max_length=100, default='Nigerian', required=False)
    state_of_origin = serializers.CharField(max_length=100, required=False, allow_blank=True)
    lga = serializers.CharField(max_length=100, required=False, allow_blank=True)
    residential_address = serializers.CharField(required=False, allow_blank=True)
    admission_date = serializers.DateField(required=True, allow_null=False)
    medical_info = serializers.CharField(required=False, allow_blank=True)
    administrative_notes = serializers.CharField(required=False, allow_blank=True)

    guardians = GuardianInputSerializer(many=True, required=False)
    new_guardian = NewGuardianInputSerializer(required=False, write_only=True)
    enrollment = InitialEnrollmentInputSerializer(required=False, allow_null=True)

    def to_internal_value(self, data):
        parsed = None
        if hasattr(data, 'items'):
            parsed = dict(data.items())
            for field in ('guardians', 'enrollment', 'new_guardian'):
                raw = parsed.get(field)
                if isinstance(raw, str):
                    try:
                        parsed[field] = json.loads(raw) if raw.strip() else ([] if field == 'guardians' else None)
                    except (TypeError, ValueError) as exc:
                        raise serializers.ValidationError({field: 'Provide valid JSON for this field.'}) from exc
            data = parsed
        return super().to_internal_value(data)

    def validate_email(self, value):
        if not value:
            return None
        existing_id = self.initial_data.get('existing_user_id') if hasattr(self.initial_data, 'get') else None
        existing = User.objects.filter(pk=existing_id).first() if existing_id else None
        if existing:
            if existing.email and existing.email.casefold() != value.casefold():
                raise serializers.ValidationError('The email must match the selected existing account.')
            if User.objects.filter(email__iexact=value).exclude(pk=existing.pk).exists():
                raise serializers.ValidationError('A user with this email address already exists.')
            return value
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError('A user with this email address already exists.')
        return value

    def validate(self, attrs):
        existing = attrs.get('existing_user')
        if existing:
            from apps.accounts.profile_permissions import assert_can_edit_user_profile
            request = self.context.get('request')
            if request:
                assert_can_edit_user_profile(request.user, existing)
            if not existing.is_active:
                raise serializers.ValidationError({'existing_user_id': 'The selected account is inactive.'})
            if hasattr(existing, 'student_profile'):
                raise serializers.ValidationError({
                    'existing_user_id': 'This account already has a Student profile. Use role management to restore its STUDENT role.'
                })
            attrs.setdefault('first_name', existing.first_name)
            attrs.setdefault('last_name', existing.last_name)
            if attrs.get('email') and existing.email and attrs['email'].casefold() != existing.email.casefold():
                raise serializers.ValidationError({'email': 'The email must match the selected existing account.'})

        supplied_login_id = (attrs.get('login_id') or '').strip()
        if supplied_login_id:
            from apps.accounts.utils import assert_login_id_available
            try:
                assert_login_id_available(supplied_login_id, exclude_user_id=existing.pk if existing else None)
            except ValueError as exc:
                raise serializers.ValidationError({'login_id': str(exc)}) from exc
        if not attrs.get('first_name'):
            raise serializers.ValidationError({'first_name': 'First name is required.'})
        if not attrs.get('last_name'):
            raise serializers.ValidationError({'last_name': 'Last name is required.'})

        new_guardian = attrs.get('new_guardian')
        if new_guardian:
            student_email = (attrs.get('email') or '').strip().casefold()
            parent_email = (new_guardian.get('email') or '').strip().casefold()
            if student_email and parent_email and student_email == parent_email:
                raise serializers.ValidationError({
                    'new_guardian': {'email': 'The student and parent cannot share the same account email address.'}
                })

        guardians = attrs.get('guardians', [])
        guardian_ids = [guardian['guardian'].pk for guardian in guardians]
        if len(guardian_ids) != len(set(guardian_ids)):
            raise serializers.ValidationError({'guardians': 'A guardian can only be linked once to a student.'})

        enrollment = attrs.get('enrollment')
        if enrollment:
            class_obj = enrollment['class_obj']
            class_arm = enrollment.get('class_arm')
            if class_arm and class_arm.class_obj_id != class_obj.id:
                raise serializers.ValidationError({
                    'enrollment': {'class_arm': 'The selected class arm does not belong to the selected class.'}
                })
            settings_obj = SchoolSettings.load()
            if not settings_obj.current_session:
                raise serializers.ValidationError({
                    'enrollment': 'Configure the current academic session before enrolling a new student.'
                })
            if settings_obj.current_term and settings_obj.current_term.session_id != settings_obj.current_session_id:
                raise serializers.ValidationError({
                    'enrollment': 'The current academic term must belong to the current academic session.'
                })
            if class_arm:
                active_count = StudentEnrollment.objects.filter(
                    academic_session=settings_obj.current_session,
                    class_arm=class_arm,
                    status__in=[
                        StudentEnrollment.EnrollmentStatus.ENROLLED,
                        StudentEnrollment.EnrollmentStatus.REPEATING,
                    ],
                ).count()
                if active_count >= class_arm.capacity:
                    raise serializers.ValidationError({
                        'enrollment': {'class_arm': 'The selected class arm has reached its enrolment capacity.'}
                    })
        return attrs

    def save(self, admin_user=None):
        try:
            student, temp_password, parent_credentials = provision_student_account(self.validated_data, admin_user)
        except DjangoValidationError as exc:
            detail = getattr(exc, 'message_dict', None) or exc.messages
            raise serializers.ValidationError(detail) from exc
        self.parent_credentials = parent_credentials
        return student, temp_password


class StudentPromotionSerializer(serializers.Serializer):
    source_session = serializers.PrimaryKeyRelatedField(queryset=AcademicSession.objects.all(), required=True)
    source_class = serializers.PrimaryKeyRelatedField(queryset=Class.objects.filter(is_active=True), required=False)
    source_class_arm = serializers.PrimaryKeyRelatedField(queryset=ClassArm.objects.filter(is_active=True), required=False, allow_null=True)
    destination_session = serializers.PrimaryKeyRelatedField(queryset=AcademicSession.objects.all(), required=True)
    # Resolve student UUIDs in one batched query during validate(), rather than
    # performing one PrimaryKeyRelatedField lookup per student.
    student_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=True,
        min_length=1,
        help_text="List of student UUIDs to promote",
    )
    destination_class = serializers.PrimaryKeyRelatedField(queryset=Class.objects.filter(is_active=True), required=True)
    destination_class_arm = serializers.PrimaryKeyRelatedField(queryset=ClassArm.objects.filter(is_active=True), required=False, allow_null=True)
    destination_arm_mapping = serializers.DictField(
        child=serializers.UUIDField(),
        required=False,
    )
    destination_track_mapping = serializers.DictField(
        child=serializers.ChoiceField(choices=StudentEnrollment.AcademicTrack.choices),
        required=False,
    )
    remarks = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        if attrs['source_session'].id == attrs['destination_session'].id:
            raise serializers.ValidationError("Source and destination academic sessions cannot be the same.")

        destination_class = attrs['destination_class']
        destination_arm = attrs.get('destination_class_arm')
        raw_arm_mapping = attrs.get('destination_arm_mapping') or {}
        if raw_arm_mapping and destination_arm:
            raise serializers.ValidationError({
                'destination_class_arm': 'Use either one destination arm or a source-to-destination arm mapping, not both.'
            })
        if destination_arm and (
            destination_arm.class_obj_id != destination_class.id or not destination_arm.is_active
        ):
            raise serializers.ValidationError({
                'destination_class_arm': 'The selected class arm must be active and belong to the destination class.'
            })

        # Resolve all destination arm IDs with one query, preserving the
        # source-arm-key -> ClassArm mapping expected by the promotion service.
        destination_arm_mapping = {}
        if raw_arm_mapping:
            mapping_arm_ids = set(raw_arm_mapping.values())
            arms_by_id = ClassArm.objects.filter(pk__in=mapping_arm_ids).in_bulk()
            missing_arm_ids = mapping_arm_ids - set(arms_by_id)
            if missing_arm_ids:
                raise serializers.ValidationError({
                    'destination_arm_mapping': 'One or more destination arms no longer exist.'
                })
            for source_key, arm_id in raw_arm_mapping.items():
                mapped_arm = arms_by_id[arm_id]
                if mapped_arm.class_obj_id != destination_class.id or not mapped_arm.is_active:
                    raise serializers.ValidationError({
                        'destination_arm_mapping': 'Every mapped destination arm must be active and belong to the selected destination class.'
                    })
                destination_arm_mapping[str(source_key)] = mapped_arm
        attrs['destination_arm_mapping'] = destination_arm_mapping

        student_ids = attrs['student_ids']
        if len(student_ids) != len(set(student_ids)):
            raise serializers.ValidationError({'student_ids': 'A student can only be included once in a promotion request.'})

        # One batched lookup replaces a per-student PrimaryKeyRelatedField query.
        students_by_id = Student.objects.select_related('user').filter(
            pk__in=student_ids
        ).in_bulk()
        missing_students = [str(student_id) for student_id in student_ids if student_id not in students_by_id]
        if missing_students:
            raise serializers.ValidationError({
                'student_ids': f'These student records do not exist: {", ".join(missing_students)}'
            })
        students = [students_by_id[student_id] for student_id in student_ids]
        inactive_students = [
            student.user.login_id or str(student.pk)
            for student in students
            if student.status != Student.StatusChoices.ACTIVE
        ]
        if inactive_students:
            raise serializers.ValidationError({
                'student_ids': f"Only active students can be promoted. Ineligible accounts: {', '.join(inactive_students)}"
            })

        active_statuses = [
            StudentEnrollment.EnrollmentStatus.ENROLLED,
            StudentEnrollment.EnrollmentStatus.REPEATING,
        ]
        student_id_set = set(student_ids)

        # Fetch all source enrolments once. This single result is reused for
        # source eligibility, source class/arm validation and arm mapping.
        source_enrollments = list(
            StudentEnrollment.objects.filter(
                student_id__in=student_id_set,
                academic_session=attrs['source_session'],
                status__in=active_statuses,
            ).select_related('class_obj', 'class_arm')
        )
        source_by_student = {row.student_id: row for row in source_enrollments}

        # Destination tracks are assigned per student, not per promotion job.
        # Unmapped students retain their source track except when entering
        # Senior Secondary, where an explicit stream choice is mandatory.
        destination_track_mapping = attrs.get('destination_track_mapping') or {}
        selected_id_strings = {str(student_id) for student_id in student_ids}
        unknown_track_ids = set(destination_track_mapping) - selected_id_strings
        if unknown_track_ids:
            raise serializers.ValidationError({
                'destination_track_mapping': (
                    'Track assignments contain students outside this promotion: '
                    + ', '.join(sorted(unknown_track_ids))
                )
            })

        if destination_class.education_level == Class.EducationLevel.SENIOR_SECONDARY:
            entering_senior_secondary_ids = {
                str(row.student_id)
                for row in source_enrollments
                if row.class_obj.education_level != Class.EducationLevel.SENIOR_SECONDARY
            }
            missing_track_ids = entering_senior_secondary_ids - set(destination_track_mapping)
            if missing_track_ids:
                raise serializers.ValidationError({
                    'destination_track_mapping': (
                        'Assign a destination academic track to every student entering Senior Secondary: '
                        + ', '.join(sorted(missing_track_ids))
                    )
                })
        attrs['destination_track_mapping'] = destination_track_mapping

        missing_source_ids = [
            str(student_id) for student_id in student_ids
            if student_id not in source_by_student
        ]
        if missing_source_ids:
            raise serializers.ValidationError({
                'student_ids': f'These students do not have an active source-session enrollment: {", ".join(missing_source_ids)}'
            })

        # Destination membership is checked in one query for the complete batch.
        already_promoted_ids = set(
            StudentEnrollment.objects.filter(
                student_id__in=student_id_set,
                academic_session=attrs['destination_session'],
            ).values_list('student_id', flat=True)
        )
        if already_promoted_ids:
            raise serializers.ValidationError({
                'student_ids': 'These students already have an enrollment record in the destination session: '
                + ', '.join(str(value) for value in already_promoted_ids)
            })

        source_class = attrs.get('source_class')
        source_class_arm = attrs.get('source_class_arm')
        if source_class_arm and not source_class:
            raise serializers.ValidationError({
                'source_class': 'Select a source class when filtering by source arm.'
            })
        if source_class_arm and source_class_arm.class_obj_id != source_class.id:
            raise serializers.ValidationError({
                'source_class_arm': 'The source arm does not belong to the selected source class.'
            })
        if source_class:
            outside_scope = [
                str(student_id)
                for student_id, enrollment in source_by_student.items()
                if enrollment.class_obj_id != source_class.id
                or (source_class_arm and enrollment.class_arm_id != source_class_arm.id)
            ]
            if outside_scope:
                raise serializers.ValidationError({
                    'student_ids': 'Some selected students do not belong to the selected source class/arm: '
                    + ', '.join(outside_scope)
                })

        # Validate mapping coverage and calculate destination arm occupancy
        # from the already-fetched source enrolments.
        mapped_counts = {}
        if destination_arm_mapping:
            source_keys = {
                str(row.class_arm_id) if row.class_arm_id else '__NO_ARM__'
                for row in source_enrollments
            }
            for source_enrollment in source_enrollments:
                source_key = str(source_enrollment.class_arm_id) if source_enrollment.class_arm_id else '__NO_ARM__'
                if source_key not in destination_arm_mapping:
                    raise serializers.ValidationError({
                        'destination_arm_mapping': f'Provide a destination arm for source arm {source_key}.'
                    })
                target_arm = destination_arm_mapping[source_key]
                mapped_counts[target_arm.id] = mapped_counts.get(target_arm.id, 0) + 1

            unused_keys = set(destination_arm_mapping) - source_keys
            if unused_keys:
                raise serializers.ValidationError({
                    'destination_arm_mapping': 'Remove mappings that do not correspond to a source arm in the selected student group.'
                })
        elif destination_arm:
            mapped_counts[destination_arm.id] = len(students)

        if mapped_counts:
            target_arm_ids = set(mapped_counts)
            target_arms = {arm.id: arm for arm in destination_arm_mapping.values()}
            if destination_arm:
                target_arms[destination_arm.id] = destination_arm
            existing_counts = dict(
                StudentEnrollment.objects.filter(
                    academic_session=attrs['destination_session'],
                    class_arm_id__in=target_arm_ids,
                    status__in=active_statuses,
                )
                .values('class_arm_id')
                .annotate(total=Count('id'))
                .values_list('class_arm_id', 'total')
            )
            for target_arm_id, group_count in mapped_counts.items():
                target_arm = target_arms[target_arm_id]
                if existing_counts.get(target_arm_id, 0) + group_count > target_arm.capacity:
                    field = 'destination_arm_mapping' if destination_arm_mapping else 'destination_class_arm'
                    raise serializers.ValidationError({
                        field: (
                            f'Destination arm {target_arm.name} does not have enough remaining capacity.'
                        )
                    })

        # The service receives resolved Student instances in the same order as
        # submitted IDs, but performs its own transactional locks and rechecks.
        attrs['student_ids'] = students
        return attrs

    def save(self, admin_user=None):
        try:
            return promote_students_service(self.validated_data, admin_user)
        except DjangoValidationError as exc:
            detail = getattr(exc, 'message_dict', None) or exc.messages
            raise serializers.ValidationError(detail) from exc

class StudentGuardianManagementSerializer(serializers.ModelSerializer):
    student = serializers.PrimaryKeyRelatedField(queryset=Student.objects.all(), write_only=True)
    guardian_id = serializers.PrimaryKeyRelatedField(source='guardian', queryset=User.objects.filter(is_active=True), write_only=True)
    guardian_details = UserSerializer(source='guardian', read_only=True)
    relationship_display = serializers.CharField(source='get_relationship_type_display', read_only=True)

    class Meta:
        model = StudentGuardian
        fields = [
            'id', 'student', 'guardian_id', 'guardian_details',
            'relationship_type', 'relationship_display', 'is_primary',
            'is_emergency_contact', 'can_collect_student',
            'receives_notifications', 'created_at'
        ]
        read_only_fields = ['id', 'created_at', 'subjects_submitted', 'subjects_submitted_at', 'subjects_confirmed']
        validators = []

    def validate_guardian_id(self, value):
        if not value.roles.filter(name='PARENT').exists():
            raise serializers.ValidationError('The selected account must have the PARENT role.')
        return value

    def validate(self, attrs):
        student = attrs.get('student', getattr(self.instance, 'student', None))
        guardian = attrs.get('guardian', getattr(self.instance, 'guardian', None))
        if student and guardian:
            duplicate = StudentGuardian.objects.filter(student=student, guardian=guardian)
            if self.instance:
                duplicate = duplicate.exclude(pk=self.instance.pk)
            if duplicate.exists():
                raise serializers.ValidationError({'guardian_id': 'This parent is already linked to the selected student.'})
        return attrs


class StudentEnrollmentManagementSerializer(serializers.ModelSerializer):
    student = serializers.PrimaryKeyRelatedField(queryset=Student.objects.all())
    student_name = serializers.SerializerMethodField()
    student_login_id = serializers.ReadOnlyField(source='student.user.login_id')
    academic_session = serializers.PrimaryKeyRelatedField(queryset=AcademicSession.objects.all())
    academic_term = serializers.PrimaryKeyRelatedField(queryset=AcademicTerm.objects.all(), required=False, allow_null=True)
    class_obj = serializers.PrimaryKeyRelatedField(queryset=Class.objects.filter(is_active=True))
    class_arm = serializers.PrimaryKeyRelatedField(queryset=ClassArm.objects.filter(is_active=True), required=False, allow_null=True)
    academic_session_details = AcademicSessionSerializer(source='academic_session', read_only=True)
    class_details = ClassSerializer(source='class_obj', read_only=True)
    class_arm_details = ClassArmSerializer(source='class_arm', read_only=True)

    class Meta:
        model = StudentEnrollment
        fields = [
            'id', 'student', 'student_name', 'student_login_id', 'academic_session', 'academic_session_details',
            'academic_term', 'class_obj', 'class_details', 'class_arm',
            'class_arm_details', 'enrollment_date', 'status',
            'enrollment_type', 'academic_track', 'remarks', 'subjects_submitted',
            'subjects_submitted_at', 'subjects_confirmed', 'created_at'
        ]
        read_only_fields = ['id', 'student_name', 'student_login_id', 'created_at', 'subjects_submitted', 'subjects_submitted_at', 'subjects_confirmed']
        validators = []

    def get_student_name(self, obj):
        return str(obj.student)

    def validate(self, attrs):
        instance = self.instance or StudentEnrollment()
        for field, value in attrs.items():
            setattr(instance, field, value)

        if instance.class_arm_id and instance.class_obj_id and instance.class_arm.class_obj_id != instance.class_obj_id:
            raise serializers.ValidationError({'class_arm': 'The selected class arm does not belong to the selected class.'})
        if instance.academic_term_id and instance.academic_session_id and instance.academic_term.session_id != instance.academic_session_id:
            raise serializers.ValidationError({'academic_term': 'The selected term does not belong to the selected academic session.'})

        active_statuses = [StudentEnrollment.EnrollmentStatus.ENROLLED, StudentEnrollment.EnrollmentStatus.REPEATING]
        if instance.class_arm_id and instance.status in active_statuses:
            capacity_query = StudentEnrollment.objects.filter(
                academic_session=instance.academic_session,
                class_arm=instance.class_arm,
                status__in=active_statuses,
            )
            if self.instance:
                capacity_query = capacity_query.exclude(pk=self.instance.pk)
            if capacity_query.count() >= instance.class_arm.capacity:
                raise serializers.ValidationError({'class_arm': 'The selected class arm has reached its enrolment capacity.'})

        duplicate = StudentEnrollment.objects.filter(student=instance.student, academic_session=instance.academic_session)
        if self.instance:
            duplicate = duplicate.exclude(pk=self.instance.pk)
        if duplicate.exists():
            raise serializers.ValidationError({'academic_session': 'This student already has an enrollment for the selected academic session.'})
        return attrs


class EnrollmentSubjectSelectionSerializer(serializers.Serializer):
    subject_ids = serializers.ListField(
        child=serializers.UUIDField(), allow_empty=False, required=True
    )

    def validate_subject_ids(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError('A subject can only be selected once.')
        return value
