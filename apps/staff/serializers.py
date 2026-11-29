import json

from rest_framework import serializers
from drf_spectacular.utils import extend_schema_field
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from apps.accounts.serializers import UserSerializer
from apps.academics.serializers import AcademicSessionSerializer, ClassSerializer, ClassArmSerializer, SubjectSerializer
from apps.academics.models import AcademicSession, Class, ClassArm, Subject
from .models import (
    Department,
    Designation,
    Staff,
    StaffEmployment,
    TeacherAssignment,
    StaffQualification,
    StaffDocument
)
from .services import provision_staff_account

User = get_user_model()


class DepartmentSerializer(serializers.ModelSerializer):
    head_name = serializers.SerializerMethodField()
    head_staff_id = serializers.CharField(source='head.user.login_id', read_only=True, allow_null=True)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_head_name(self, obj):
        if not obj.head_id:
            return None
        return f'{obj.head.first_name} {obj.head.last_name}'.strip()

    class Meta:
        model = Department
        fields = ['id', 'name', 'code', 'description', 'head', 'head_name', 'head_staff_id', 'is_active', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']


class DesignationSerializer(serializers.ModelSerializer):
    category_display = serializers.CharField(source='get_category_display', read_only=True)

    class Meta:
        model = Designation
        fields = ['id', 'name', 'code', 'category', 'category_display', 'description', 'is_active', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']


class StaffEmploymentSerializer(serializers.ModelSerializer):
    department_details = DepartmentSerializer(source='department', read_only=True)
    designation_details = DesignationSerializer(source='designation', read_only=True)
    department = serializers.UUIDField(write_only=True)
    designation = serializers.UUIDField(write_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = StaffEmployment
        fields = [
            'id', 'staff', 'department', 'department_details',
            'designation', 'designation_details', 'employment_type',
            'start_date', 'end_date', 'status', 'status_display',
            'remarks', 'created_at'
        ]
        read_only_fields = ['id', 'staff', 'created_at']


class TeacherAssignmentSerializer(serializers.ModelSerializer):
    staff = serializers.PrimaryKeyRelatedField(queryset=Staff.objects.filter(user__is_active=True))
    academic_session_details = AcademicSessionSerializer(source='academic_session', read_only=True)
    class_details = ClassSerializer(source='class_obj', read_only=True)
    class_arm_details = ClassArmSerializer(source='class_arm', read_only=True)
    subject_details = SubjectSerializer(source='subject', read_only=True)
    staff_name = serializers.ReadOnlyField(source='staff.__str__')

    academic_session = serializers.PrimaryKeyRelatedField(queryset=AcademicSession.objects.all(), write_only=True)
    class_obj = serializers.PrimaryKeyRelatedField(queryset=Class.objects.filter(is_active=True), write_only=True)
    class_arm = serializers.PrimaryKeyRelatedField(queryset=ClassArm.objects.filter(is_active=True), write_only=True, required=False, allow_null=True)
    subject = serializers.PrimaryKeyRelatedField(queryset=Subject.objects.filter(is_active=True), write_only=True, required=False, allow_null=True)

    class Meta:
        model = TeacherAssignment
        fields = [
            'id', 'staff', 'staff_name', 'academic_session', 'academic_session_details',
            'class_obj', 'class_details', 'class_arm', 'class_arm_details',
            'subject', 'subject_details', 'assignment_type', 'is_class_teacher',
            'is_active', 'remarks', 'created_at'
        ]
        read_only_fields = ['id', 'created_at']

    def validate(self, attrs):
        instance = self.instance.__class__.objects.get(pk=self.instance.pk) if self.instance else TeacherAssignment()
        for field, value in attrs.items():
            setattr(instance, field, value)

        if instance.assignment_type == TeacherAssignment.AssignmentType.SUBJECT_TEACHER and not instance.subject:
            raise serializers.ValidationError({
                'subject': 'A subject is required for a subject-teacher assignment.'
            })

        try:
            instance.clean()
        except DjangoValidationError as exc:
            detail = getattr(exc, 'message_dict', None) or exc.messages
            raise serializers.ValidationError(detail) from exc

        return attrs


class StaffQualificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = StaffQualification
        fields = [
            'id', 'staff', 'qualification_name', 'institution',
            'field_of_study', 'qualification_level', 'start_year',
            'completion_year', 'certificate_document', 'created_at'
        ]
        read_only_fields = ['id', 'staff', 'created_at']


class StaffDocumentSerializer(serializers.ModelSerializer):
    uploaded_by_name = serializers.ReadOnlyField(source='uploaded_by.get_full_name')

    class Meta:
        model = StaffDocument
        fields = ['id', 'staff', 'document_type', 'file', 'description', 'uploaded_by', 'uploaded_by_name', 'created_at']
        read_only_fields = ['id', 'staff', 'uploaded_by', 'created_at']

    def validate_file(self, value):
        max_size = 5 * 1024 * 1024  # 5MB limit
        if value.size > max_size:
            raise serializers.ValidationError("File size cannot exceed 5MB.")
        return value


class StaffSerializer(serializers.ModelSerializer):
    user = UserSerializer(read_only=True)
    staff_id = serializers.CharField(source='user.login_id', read_only=True)
    email = serializers.EmailField(source='user.email', read_only=True)
    employment_records = StaffEmploymentSerializer(many=True, read_only=True)
    teaching_assignments = TeacherAssignmentSerializer(many=True, read_only=True)
    qualifications = StaffQualificationSerializer(many=True, read_only=True)
    documents = StaffDocumentSerializer(many=True, read_only=True)

    class Meta:
        model = Staff
        fields = [
            'id', 'user', 'staff_id', 'email', 'first_name', 'middle_name',
            'last_name', 'date_of_birth', 'gender', 'passport_photograph',
            'nationality', 'state_of_origin', 'lga', 'residential_address',
            'phone_number', 'emergency_contact_name', 'emergency_contact_phone',
            'emergency_contact_relationship', 'bio', 'administrative_notes',
            'employment_records', 'teaching_assignments', 'qualifications',
            'documents', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'user', 'staff_id', 'email', 'created_at', 'updated_at']


class StaffReadSerializer(StaffSerializer):
    """Read serializer for staff self-access; excludes internal admin notes."""

    class Meta(StaffSerializer.Meta):
        fields = [field for field in StaffSerializer.Meta.fields if field != 'administrative_notes']
        read_only_fields = fields


class InitialEmploymentInputSerializer(serializers.Serializer):
    department = serializers.PrimaryKeyRelatedField(queryset=Department.objects.filter(is_active=True), required=True)
    designation = serializers.PrimaryKeyRelatedField(queryset=Designation.objects.filter(is_active=True), required=True)
    employment_type = serializers.ChoiceField(choices=StaffEmployment.EmploymentType.choices, default=StaffEmployment.EmploymentType.FULL_TIME, required=False)
    start_date = serializers.DateField(required=False)
    remarks = serializers.CharField(required=False, allow_blank=True)


class StaffProvisioningSerializer(serializers.Serializer):
    # When present, provision the Staff profile against this existing User.
    # When absent, retain the existing new-account provisioning behaviour.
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
    date_of_birth = serializers.DateField(required=False, allow_null=True)
    gender = serializers.ChoiceField(choices=[('MALE', 'Male'), ('FEMALE', 'Female')], required=True)
    passport_photograph = serializers.ImageField(required=False, allow_null=True)
    nationality = serializers.CharField(max_length=100, default='Nigerian', required=False)
    state_of_origin = serializers.CharField(max_length=100, required=False, allow_blank=True)
    lga = serializers.CharField(max_length=100, required=False, allow_blank=True)
    residential_address = serializers.CharField(required=False, allow_blank=True)
    phone_number = serializers.CharField(max_length=20, required=False, allow_blank=True)
    emergency_contact_name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    emergency_contact_phone = serializers.CharField(max_length=20, required=False, allow_blank=True)
    emergency_contact_relationship = serializers.CharField(max_length=100, required=False, allow_blank=True)
    bio = serializers.CharField(required=False, allow_blank=True)
    administrative_notes = serializers.CharField(required=False, allow_blank=True)

    employment = InitialEmploymentInputSerializer(required=False, allow_null=True)

    def to_internal_value(self, data):
        raw_employment = data.get('employment') if hasattr(data, 'get') else None
        if isinstance(raw_employment, str):
            if not raw_employment.strip():
                parsed_employment = None
            else:
                try:
                    parsed_employment = json.loads(raw_employment)
                except (TypeError, ValueError) as exc:
                    raise serializers.ValidationError({
                        'employment': 'Provide a valid JSON object for the employment field.'
                    }) from exc
                if parsed_employment is not None and not isinstance(parsed_employment, dict):
                    raise serializers.ValidationError({
                        'employment': 'The employment field must be a JSON object or null.'
                    })
            data = dict(data.items())
            data['employment'] = parsed_employment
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
            if hasattr(existing, 'staff_profile'):
                raise serializers.ValidationError({
                    'existing_user_id': 'This account already has a Staff profile. Use role management to restore its STAFF role.'
                })
            attrs.setdefault('first_name', existing.first_name)
            attrs.setdefault('last_name', existing.last_name)
            if attrs.get('email') and existing.email and attrs['email'].casefold() != existing.email.casefold():
                raise serializers.ValidationError({'email': 'The email must match the selected existing account.'})
        if not attrs.get('first_name'):
            raise serializers.ValidationError({'first_name': 'First name is required.'})
        if not attrs.get('last_name'):
            raise serializers.ValidationError({'last_name': 'Last name is required.'})
        return attrs

    def save(self, admin_user=None):
        try:
            staff, temp_password = provision_staff_account(dict(self.validated_data), admin_user)
        except DjangoValidationError as exc:
            detail = getattr(exc, 'message_dict', None) or exc.messages
            raise serializers.ValidationError(detail) from exc
        return staff, temp_password

