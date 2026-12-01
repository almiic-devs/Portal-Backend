from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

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
            'id', 'login_id', 'email', 'first_name', 'last_name',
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
        fields = ('id', 'email', 'first_name', 'last_name', 'is_active', 'role_names')
        read_only_fields = fields


class ParentDetailSerializer(ParentListSerializer):
    wards = ParentWardSerializer(many=True, read_only=True)

    class Meta(ParentListSerializer.Meta):
        fields = ParentListSerializer.Meta.fields + ('wards',)
        read_only_fields = fields


class ParentUpdateSerializer(UserDirectoryUpdateSerializer):
    class Meta(UserDirectoryUpdateSerializer.Meta):
        model = User
        fields = ('first_name', 'last_name', 'email', 'is_active')

    def validate_email(self, value):
        if not value:
            raise serializers.ValidationError('An email address is required for a parent account.')
        queryset = User.objects.filter(email__iexact=value).exclude(pk=self.instance.pk)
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
    """Creates a parent account, or adds the PARENT role to an explicitly selected existing account."""
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=False)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=False)
    email = serializers.EmailField(required=False)
    existing_user_id = serializers.PrimaryKeyRelatedField(
        source='existing_user', queryset=User.objects.all(), required=False, write_only=True,
        help_text='Supply this to add the PARENT role to an existing account instead of creating a duplicate user.',
    )
    wards = ParentWardInputSerializer(many=True, required=False)

    def validate(self, attrs):
        existing = attrs.get('existing_user')
        email = attrs.get('email')
        if existing:
            actor = self.context['request'].user
            from apps.accounts.profile_permissions import assert_can_edit_user_profile
            assert_can_edit_user_profile(actor, existing)
            if not existing.is_active:
                raise serializers.ValidationError({'existing_user_id': 'The selected account is inactive.'})
            if not email:
                raise serializers.ValidationError({'email': 'An email address is required when assigning the PARENT role.'})
            if existing.email and existing.email.casefold() != email.casefold():
                raise serializers.ValidationError({'email': 'The email must match the selected existing account.'})
            if not existing.email and User.objects.filter(email__iexact=email).exclude(pk=existing.pk).exists():
                raise serializers.ValidationError({'email': 'Another account already uses this email address.'})
        else:
            if not attrs.get('first_name'):
                raise serializers.ValidationError({'first_name': 'This field is required for a new parent account.'})
            if not attrs.get('last_name'):
                raise serializers.ValidationError({'last_name': 'This field is required for a new parent account.'})
            if not email:
                raise serializers.ValidationError({'email': 'An email address is required for a new parent account.'})
            if User.objects.filter(email__iexact=email).exists():
                raise serializers.ValidationError({
                    'email': 'An account with this email already exists. Supply existing_user_id to add the PARENT role to that account.'
                })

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
            if not parent.email:
                parent.email = data['email']
                parent.is_verified = False
                parent.save(update_fields=['email', 'is_verified', 'updated_at'])
            parent.roles.add(parent_role)
        else:
            normalized_email = User.objects.normalize_email(data['email'].strip())
            temporary_password = normalized_email
            parent = User.objects.create_user(
                email=normalized_email,
                password=temporary_password,
                first_name=data['first_name'],
                last_name=data['last_name'],
                is_active=True,
                is_verified=True,
                must_change_password=True,
            )
            parent.roles.add(parent_role)

        for ward_data in data.get('wards', []):
            link = StudentGuardian(guardian=parent, **ward_data)
            # Lock the student row so concurrent primary-guardian changes for
            # the same student are serialised on databases that support row locks.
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
