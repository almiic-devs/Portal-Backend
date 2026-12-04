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
    staff = serializers.PrimaryKeyRelatedField(queryset=Staff.objects.all(), required=True)
    department_details = DepartmentSerializer(source='department', read_only=True)
    designation_details = DesignationSerializer(source='designation', read_only=True)
    department = serializers.PrimaryKeyRelatedField(queryset=Department.objects.all(), write_only=True)
    designation = serializers.PrimaryKeyRelatedField(queryset=Designation.objects.all(), write_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = StaffEmployment
        fields = [
            'id', 'staff', 'department', 'department_details',
            'designation', 'designation_details', 'employment_type',
            'start_date', 'end_date', 'status', 'status_display',
            'remarks', 'created_at'
        ]
        read_only_fields = ['id', 'created_at']



class AssignmentNameSerializer(serializers.ModelSerializer):
    """Small related-object projection for the assignment table."""
    class Meta:
        fields = ("id", "name", "code")
        read_only_fields = fields


class TeacherAssignmentListSerializer(serializers.ModelSerializer):
    """Lean list payload; avoids serializing full class/session/subject graphs."""
    staff_name = serializers.ReadOnlyField(source="staff.__str__")
    staff_login_id = serializers.CharField(source="staff.user.login_id", read_only=True)
    academic_session_details = serializers.SerializerMethodField()
    class_details = serializers.SerializerMethodField()
    class_arm_details = serializers.SerializerMethodField()
    subject_details = serializers.SerializerMethodField()

    @staticmethod
    def _summary(obj):
        if not obj:
            return None
        result = {"id": str(obj.pk), "name": obj.name}
        if hasattr(obj, "code"):
            result["code"] = obj.code
        return result

    def get_academic_session_details(self, obj):
        return self._summary(obj.academic_session)

    def get_class_details(self, obj):
        return self._summary(obj.class_obj)

    def get_class_arm_details(self, obj):
        return self._summary(obj.class_arm)

    def get_subject_details(self, obj):
        return self._summary(obj.subject)

    class Meta:
        model = TeacherAssignment
        fields = [
            "id", "staff", "staff_name", "staff_login_id",
            "academic_session", "academic_session_details",
            "class_obj", "class_details", "class_arm", "class_arm_details",
            "subject", "subject_details", "assignment_type", "is_class_teacher",
            "is_active", "remarks", "created_at",
        ]
        read_only_fields = fields

class TeacherAssignmentSerializer(serializers.ModelSerializer):
    staff = serializers.PrimaryKeyRelatedField(queryset=Staff.objects.filter(user__is_active=True))
    academic_session_details = AcademicSessionSerializer(source='academic_session', read_only=True)
    class_details = ClassSerializer(source='class_obj', read_only=True)
    class_arm_details = ClassArmSerializer(source='class_arm', read_only=True)
    subject_details = SubjectSerializer(source='subject', read_only=True)
    staff_name = serializers.ReadOnlyField(source='staff.__str__')
    staff_login_id = serializers.CharField(source='staff.user.login_id', read_only=True)

    academic_session = serializers.PrimaryKeyRelatedField(queryset=AcademicSession.objects.all())
    class_obj = serializers.PrimaryKeyRelatedField(queryset=Class.objects.filter(is_active=True))
    class_arm = serializers.PrimaryKeyRelatedField(queryset=ClassArm.objects.filter(is_active=True), required=False, allow_null=True)
    subject = serializers.PrimaryKeyRelatedField(queryset=Subject.objects.filter(is_active=True), required=False, allow_null=True)

    class Meta:
        model = TeacherAssignment
        fields = [
            'id', 'staff', 'staff_name', 'staff_login_id', 'academic_session', 'academic_session_details',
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
    staff = serializers.PrimaryKeyRelatedField(queryset=Staff.objects.all(), required=True)

    class Meta:
        model = StaffQualification
        fields = [
            'id', 'staff', 'qualification_name', 'institution',
            'field_of_study', 'qualification_level', 'start_year',
            'completion_year', 'certificate_document', 'created_at'
        ]
        read_only_fields = ['id', 'created_at']


class StaffDocumentSerializer(serializers.ModelSerializer):
    staff = serializers.PrimaryKeyRelatedField(queryset=Staff.objects.all(), required=True)
    uploaded_by_name = serializers.ReadOnlyField(source='uploaded_by.get_full_name')

    class Meta:
        model = StaffDocument
        fields = ['id', 'staff', 'document_type', 'file', 'description', 'uploaded_by', 'uploaded_by_name', 'created_at']
        read_only_fields = ['id', 'uploaded_by', 'created_at']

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


class StaffListUserSerializer(serializers.ModelSerializer):
    """Small account summary required by the staff directory UI."""
    is_super_admin = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'login_id', 'email', 'is_verified',
            'is_active', 'is_superuser', 'is_super_admin',
        ]
        read_only_fields = fields

    def get_is_super_admin(self, obj):
        # StaffViewSet prefetches user__roles for list requests, so this
        # check uses the prefetched role collection rather than an N+1 query.
        return any(role.name == 'SUPER_ADMIN' for role in obj.roles.all())


class StaffListSerializer(serializers.ModelSerializer):
    """Compact staff directory row with account and latest-employment summaries."""
    user = StaffListUserSerializer(read_only=True)
    current_employment = serializers.SerializerMethodField()

    class Meta:
        model = Staff
        fields = [
            'id', 'user', 'first_name', 'middle_name', 'last_name',
            'gender', 'passport_photograph', 'phone_number',
            'current_employment',
        ]
        read_only_fields = fields

    def get_current_employment(self, obj):
        records = getattr(obj, '_list_employment_records', None) or []
        if not records:
            return None
        record = records[0]
        return {
            'department': {
                'id': str(record.department_id),
                'name': record.department.name,
            } if record.department_id else None,
            'designation': {
                'id': str(record.designation_id),
                'name': record.designation.name,
            } if record.designation_id else None,
            'employment_type': record.employment_type,
            'start_date': record.start_date,
            'end_date': record.end_date,
            'status': record.status,
            'status_display': record.get_status_display(),
        }


class StaffDetailSerializer(StaffSerializer):
    """Explicit full staff detail representation."""
    pass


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


class InitialQualificationInputSerializer(serializers.Serializer):
    qualification_name = serializers.CharField(max_length=255)
    institution = serializers.CharField(max_length=255)
    field_of_study = serializers.CharField(max_length=255, required=False, allow_blank=True)
    qualification_level = serializers.CharField(max_length=100)
    start_year = serializers.IntegerField(required=False, allow_null=True, min_value=1900, max_value=2100)
    completion_year = serializers.IntegerField(min_value=1900, max_value=2100)
    certificate_document = serializers.FileField(required=False, allow_null=True)

    def validate_certificate_document(self, value):
        if value and value.size > 5 * 1024 * 1024:
            raise serializers.ValidationError('Certificate file size cannot exceed 5MB.')
        return value


class InitialDocumentInputSerializer(serializers.Serializer):
    document_type = serializers.ChoiceField(choices=StaffDocument.DocumentType.choices)
    file = serializers.FileField()
    description = serializers.CharField(max_length=255, required=False, allow_blank=True)

    def validate_file(self, value):
        if value.size > 5 * 1024 * 1024:
            raise serializers.ValidationError('Document file size cannot exceed 5MB.')
        return value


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
    qualifications = InitialQualificationInputSerializer(many=True, required=False)
    documents = InitialDocumentInputSerializer(many=True, required=False)

    def to_internal_value(self, data):
        # Convert multipart QueryDict/MultiValueDict into a plain mapping before
        # passing nested JSON objects to DRF. Nested serializers treat QueryDict
        # as HTML form input and look for keys such as employment.department,
        # which would otherwise hide the JSON string stored under `employment`.
        # Keep uploaded file objects intact while normalising the mapping.
        mutable = {
            key: data.get(key)
            for key in data.keys()
        } if hasattr(data, 'keys') else dict(data)

        for field_name, expected_type in (('employment', dict), ('qualifications', list), ('documents', list)):
            raw_value = mutable.get(field_name)
            if isinstance(raw_value, str):
                if not raw_value.strip():
                    parsed = None if field_name == 'employment' else []
                else:
                    try:
                        parsed = json.loads(raw_value)
                    except (TypeError, ValueError) as exc:
                        raise serializers.ValidationError({
                            field_name: f'Provide valid JSON for the {field_name} field.'
                        }) from exc
                if parsed is not None and not isinstance(parsed, expected_type):
                    raise serializers.ValidationError({
                        field_name: f'The {field_name} field must contain a {expected_type.__name__}.'
                    })
                if field_name in ('qualifications', 'documents') and parsed:
                    parsed = [dict(item) for item in parsed]
                    for index, item in enumerate(parsed):
                        file_key = item.pop('file_key', None)
                        if file_key:
                            item['file' if field_name == 'documents' else 'certificate_document'] = mutable.get(file_key)
                mutable[field_name] = parsed
        return super().to_internal_value(mutable)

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
        if not attrs.get('employment'):
            raise serializers.ValidationError({
                'employment': 'An initial department, designation and employment record are required when creating a staff profile.'
            })
        return attrs

    def save(self, admin_user=None):
        try:
            staff, temp_password = provision_staff_account(dict(self.validated_data), admin_user)
        except DjangoValidationError as exc:
            detail = getattr(exc, 'message_dict', None) or exc.messages
            raise serializers.ValidationError(detail) from exc
        return staff, temp_password

