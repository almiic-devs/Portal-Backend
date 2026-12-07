from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from apps.accounts.phone_numbers import normalize_phone_number, PhoneNumberFormatError

from apps.accounts.models import Role
from apps.accounts.serializers import RoleSerializer
from apps.accounts.directory import UserDirectoryUpdateSerializer
from apps.students.models import Student, StudentGuardian

User = get_user_model()


class ParentWardSerializer(serializers.ModelSerializer):
    student_id = serializers.UUIDField(read_only=True)
    admission_number = serializers.CharField(source='student.user.login_id', read_only=True, allow_null=True)
    first_name = serializers.CharField(source='student.first_name', read_only=True)
    middle_name = serializers.CharField(source='student.middle_name', read_only=True, allow_null=True)
    last_name = serializers.CharField(source='student.last_name', read_only=True)
    full_name = serializers.SerializerMethodField()
    gender = serializers.CharField(source='student.gender', read_only=True)
    student_status = serializers.CharField(source='student.status', read_only=True)
    relationship_display = serializers.CharField(source='get_relationship_type_display', read_only=True)

    class Meta:
        model = StudentGuardian
        fields = (
            'id', 'student_id', 'admission_number', 'first_name', 'middle_name',
            'last_name', 'full_name', 'gender', 'student_status',
            'relationship_type', 'relationship_display', 'is_primary',
            'is_emergency_contact', 'can_collect_student',
            'receives_notifications', 'created_at', 'updated_at',
        )
        read_only_fields = fields

    def get_full_name(self, obj):
        student = obj.student
        return ' '.join(part for part in (student.first_name, student.middle_name, student.last_name) if part)


class ParentListSerializer(serializers.ModelSerializer):
    roles = RoleSerializer(many=True, read_only=True)
    role_names = serializers.ReadOnlyField()
    wards_count = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            'id', 'login_id', 'phone_number', 'email', 'first_name', 'last_name',
            'is_active', 'is_verified', 'roles', 'role_names',
            'wards_count', 'date_joined', 'last_login', 'created_at', 'updated_at',
        )
        read_only_fields = fields

    def get_wards_count(self, obj):
        # ParentViewSet prefetches `wards`, so this does not issue an extra query.
        return len(obj.wards.all())


class ParentAccountSummarySerializer(serializers.ModelSerializer):
    role_names = serializers.ReadOnlyField()

    class Meta:
        model = User
        fields = ('id', 'phone_number', 'email', 'first_name', 'last_name', 'is_active', 'role_names')
        read_only_fields = fields


class ParentDetailSerializer(ParentListSerializer):
    wards = ParentWardSerializer(many=True, read_only=True)

    class Meta(ParentListSerializer.Meta):
        fields = ParentListSerializer.Meta.fields + ('wards',)
        read_only_fields = fields


class ParentUpdateSerializer(UserDirectoryUpdateSerializer):
    phone_number = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=32)

    class Meta(UserDirectoryUpdateSerializer.Meta):
        model = User
        fields = ('first_name', 'last_name', 'phone_number', 'email', 'is_active')

    def validate_phone_number(self, value):
        if value is None or not value.strip():
            if self.instance.phone_number:
                raise serializers.ValidationError(
                    'A parent phone number is required because it is the primary login identifier.'
                )
            return None
        try:
            normalized = normalize_phone_number(value)
        except PhoneNumberFormatError as exc:
            raise serializers.ValidationError(str(exc)) from exc
        if User.objects.filter(phone_number=normalized).exclude(pk=self.instance.pk).exists():
            raise serializers.ValidationError('Another account already uses this phone number.')
        return normalized

    def validate_email(self, value):
        value = (value or '').strip() or None
        queryset = User.objects.filter(email__iexact=value).exclude(pk=self.instance.pk) if value else User.objects.none()
        if queryset.exists():
            raise serializers.ValidationError('A user with this email address already exists.')
        return value


class ParentWardInputSerializer(serializers.Serializer):
    student_id = serializers.PrimaryKeyRelatedField(source='student', queryset=Student.objects.all())
    relationship_type = serializers.ChoiceField(
        choices=StudentGuardian.RelationshipChoices.choices,
        default=StudentGuardian.RelationshipChoices.GUARDIAN,
    )
    is_primary = serializers.BooleanField(default=False)
    is_emergency_contact = serializers.BooleanField(default=False)
    can_collect_student = serializers.BooleanField(default=True)
    receives_notifications = serializers.BooleanField(default=True)


class ParentProvisionSerializer(serializers.Serializer):
    """Create a phone-first parent account or add PARENT role to an existing account."""
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=False)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=False)
    phone_number = serializers.CharField(max_length=32, required=True, allow_blank=False)
    email = serializers.EmailField(required=False, allow_blank=True, allow_null=True)
    existing_user_id = serializers.PrimaryKeyRelatedField(
        source='existing_user', queryset=User.objects.all(), required=False, write_only=True,
        help_text='Supply this to add the PARENT role to an existing account instead of creating a duplicate user.',
    )
    wards = ParentWardInputSerializer(many=True, required=False)

    def validate_phone_number(self, value):
        try:
            return normalize_phone_number(value)
        except PhoneNumberFormatError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate_email(self, value):
        return (value or '').strip() or None

    def validate(self, attrs):
        existing = attrs.get('existing_user')
        phone_number = attrs['phone_number']
        email = attrs.get('email')

        duplicate_phone = User.objects.filter(phone_number=phone_number)
        if existing:
            duplicate_phone = duplicate_phone.exclude(pk=existing.pk)
        if duplicate_phone.exists():
            raise serializers.ValidationError({
                'phone_number': 'An account already uses this phone number. Use the existing account instead.'
            })

        if email:
            email_matches = User.objects.filter(email__iexact=email)
            if existing:
                email_matches = email_matches.exclude(pk=existing.pk)
            if email_matches.exists():
                raise serializers.ValidationError({
                    'email': 'An account with this email already exists. Select the existing account instead.'
                })

        if existing:
            actor = self.context['request'].user
            from apps.accounts.profile_permissions import assert_can_edit_user_profile
            assert_can_edit_user_profile(actor, existing)
            if not existing.is_active:
                raise serializers.ValidationError({'existing_user_id': 'The selected account is inactive.'})
            if existing.phone_number and existing.phone_number != phone_number:
                raise serializers.ValidationError({
                    'phone_number': 'The selected account already has a different phone number. Edit the account first if this number needs to change.'
                })
            if existing.email and email and existing.email.casefold() != email.casefold():
                raise serializers.ValidationError({'email': 'The email must match the selected existing account.'})
        else:
            if not attrs.get('first_name'):
                raise serializers.ValidationError({'first_name': 'This field is required for a new parent account.'})
            if not attrs.get('last_name'):
                raise serializers.ValidationError({'last_name': 'This field is required for a new parent account.'})

        wards = attrs.get('wards', [])
        student_ids = [item['student'].pk for item in wards]
        if len(student_ids) != len(set(student_ids)):
            raise serializers.ValidationError({'wards': 'A student can only be included once in a parent provisioning request.'})
        if existing:
            already_linked = set(StudentGuardian.objects.filter(
                guardian=existing, student_id__in=student_ids
            ).values_list('student_id', flat=True))
            if already_linked:
                raise serializers.ValidationError({'wards': 'One or more selected students are already linked to this account.'})
        return attrs

    @transaction.atomic
    def save(self, **kwargs):
        data = self.validated_data
        existing = data.get('existing_user')
        account_created = existing is None
        temporary_password = None

        parent_role, _ = Role.objects.get_or_create(
            name=Role.RoleChoices.PARENT,
            defaults={'description': 'Parent or guardian with access to linked student records.'},
        )

        if existing:
            parent = existing
            update_fields = []
            if not parent.phone_number:
                parent.phone_number = data['phone_number']
                update_fields.append('phone_number')
            if data.get('email') and not parent.email:
                parent.email = User.objects.normalize_email(data['email'])
                update_fields.append('email')
                parent.is_verified = True
                update_fields.append('is_verified')
            if update_fields:
                parent.save(update_fields=[*update_fields, 'updated_at'])
            parent.roles.add(parent_role)
        else:
            # The validated phone_number is already normalized to E.164 (+234... for Nigerian numbers).
            # Use it as the one-time initial password; must_change_password forces replacement at first sign-in.
            temporary_password = data['phone_number']
            normalized_email = User.objects.normalize_email(data['email']) if data.get('email') else None
            parent = User.objects.create_user(
                phone_number=data['phone_number'],
                email=normalized_email,
                password=temporary_password,
                first_name=data['first_name'],
                last_name=data['last_name'],
                is_active=True,
                is_verified=bool(normalized_email),
                must_change_password=True,
            )
            parent.roles.add(parent_role)

        for ward_data in data.get('wards', []):
            link = StudentGuardian(guardian=parent, **ward_data)
            Student.objects.select_for_update().get(pk=link.student_id)
            if link.is_primary:
                StudentGuardian.objects.filter(student=link.student, is_primary=True).exclude(
                    guardian=parent
                ).update(is_primary=False)
            try:
                link.full_clean()
            except DjangoValidationError as exc:
                detail = getattr(exc, 'message_dict', None) or exc.messages
                raise ValidationError(detail) from exc
            link.save()

        return parent, temporary_password, account_created


class ParentRelationshipSerializer(serializers.ModelSerializer):
    guardian_id = serializers.PrimaryKeyRelatedField(
        source='guardian', queryset=User.objects.filter(is_active=True), write_only=True,
    )
    student_id = serializers.PrimaryKeyRelatedField(
        source='student', queryset=Student.objects.select_related('user').all(), write_only=True,
    )
    parent_details = ParentAccountSummarySerializer(source='guardian', read_only=True)
    student_details = serializers.SerializerMethodField()
    relationship_display = serializers.CharField(source='get_relationship_type_display', read_only=True)

    class Meta:
        model = StudentGuardian
        fields = (
            'id', 'guardian_id', 'parent_details', 'student_id', 'student_details',
            'relationship_type', 'relationship_display', 'is_primary',
            'is_emergency_contact', 'can_collect_student', 'receives_notifications',
            'created_at', 'updated_at',
        )
        read_only_fields = ('id', 'parent_details', 'student_details', 'relationship_display', 'created_at', 'updated_at')
        validators = []

    def get_student_details(self, obj):
        student = obj.student
        return {
            'id': str(student.pk),
            'admission_number': student.user.login_id if student.user_id else None,
            'first_name': student.first_name,
            'middle_name': student.middle_name,
            'last_name': student.last_name,
            'full_name': ' '.join(part for part in (student.first_name, student.middle_name, student.last_name) if part),
            'status': student.status,
        }

    def validate_guardian_id(self, value):
        if not value.roles.filter(name=Role.RoleChoices.PARENT).exists():
            raise serializers.ValidationError('The selected account does not have the PARENT role.')
        return value

    def validate(self, attrs):
        guardian = attrs.get('guardian', getattr(self.instance, 'guardian', None))
        student = attrs.get('student', getattr(self.instance, 'student', None))
        if guardian and not guardian.is_active:
            raise serializers.ValidationError({'guardian_id': 'The parent account is inactive.'})
        if guardian and not guardian.roles.filter(name=Role.RoleChoices.PARENT).exists():
            raise serializers.ValidationError({'guardian_id': 'The selected account does not have the PARENT role.'})
        if guardian and self.context.get('request'):
            from apps.accounts.profile_permissions import assert_can_edit_user_profile
            assert_can_edit_user_profile(self.context['request'].user, guardian)
        if guardian and student:
            duplicate = StudentGuardian.objects.filter(guardian=guardian, student=student)
            if self.instance:
                duplicate = duplicate.exclude(pk=self.instance.pk)
            if duplicate.exists():
                raise serializers.ValidationError({'student_id': 'This parent is already linked to the selected student.'})
        return attrs

    def _validate_model(self, instance):
        try:
            instance.full_clean()
        except DjangoValidationError as exc:
            detail = getattr(exc, 'message_dict', None) or exc.messages
            raise ValidationError(detail) from exc

    @transaction.atomic
    def create(self, validated_data):
        link = StudentGuardian(**validated_data)
        Student.objects.select_for_update().get(pk=link.student_id)
        if link.is_primary:
            StudentGuardian.objects.filter(student=link.student, is_primary=True).exclude(
                guardian=link.guardian
            ).update(is_primary=False)
        self._validate_model(link)
        link.save()
        return link

    @transaction.atomic
    def update(self, instance, validated_data):
        for field, value in validated_data.items():
            setattr(instance, field, value)
        Student.objects.select_for_update().get(pk=instance.student_id)
        if instance.is_primary:
            StudentGuardian.objects.filter(student=instance.student, is_primary=True).exclude(
                pk=instance.pk
            ).update(is_primary=False)
        self._validate_model(instance)
        instance.save()
        return instance
