import re
from rest_framework import serializers
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from rest_framework_simplejwt.tokens import RefreshToken
from .models import IdentitySettings, Role
from django.utils.crypto import get_random_string
from .utils import generate_login_id

User = get_user_model()


class RoleSerializer(serializers.ModelSerializer):
    class Meta:
        model = Role
        fields = ['id', 'name', 'description']



class UserSerializer(serializers.ModelSerializer):
    roles = RoleSerializer(many=True, read_only=True)
    role_names = serializers.ReadOnlyField()

    class Meta:
        model = User
        fields = ['id', 'login_id', 'phone_number', 'email', 'first_name', 'last_name', 'is_verified', 'is_active', 'is_superuser', 'must_change_password', 'roles', 'role_names']
        read_only_fields = ['id', 'login_id', 'phone_number', 'email', 'first_name', 'last_name', 'is_verified', 'is_active', 'is_superuser', 'must_change_password', 'roles', 'role_names']


class IdentitySettingsSerializer(serializers.ModelSerializer):
    """Read/update the configurable prefixes used for generated account IDs."""

    class Meta:
        model = IdentitySettings
        fields = [
            'student_prefix',
            'staff_prefix',
            'admin_prefix',
            'super_admin_prefix',
            'updated_at',
        ]
        read_only_fields = ['updated_at']

    def validate_student_prefix(self, value):
        return value.strip().upper()

    def validate_staff_prefix(self, value):
        return value.strip().upper()

    def validate_admin_prefix(self, value):
        return value.strip().upper()

    def validate_super_admin_prefix(self, value):
        return value.strip().upper()

    def validate(self, attrs):
        current = self.instance
        values = {
            'student_prefix': attrs.get('student_prefix', getattr(current, 'student_prefix', 'STU')),
            'staff_prefix': attrs.get('staff_prefix', getattr(current, 'staff_prefix', 'STF')),
            'admin_prefix': attrs.get('admin_prefix', getattr(current, 'admin_prefix', 'ADM')),
            'super_admin_prefix': attrs.get('super_admin_prefix', getattr(current, 'super_admin_prefix', 'SUP')),
        }
        if len(set(values.values())) != len(values):
            raise serializers.ValidationError('Student, staff, administrator and super administrator prefixes must be unique.')
        for field_name, value in values.items():
            if not re.fullmatch(r'[A-Z][A-Z0-9]{0,9}', value or ''):
                raise serializers.ValidationError({
                    field_name: 'Use 1–10 letters or numbers, starting with a letter.'
                })
        return attrs



class LoginSerializer(serializers.Serializer):
    username = serializers.CharField(required=True, help_text="Login ID (Students/Staff), phone number (Parents), or email address")
    password = serializers.CharField(required=True, write_only=True)

    def validate(self, attrs):
        username = attrs.get('username')
        password = attrs.get('password')

        request = self.context.get('request')
        user = authenticate(request=request, username=username, password=password)

        if not user:
            raise serializers.ValidationError('Invalid login credentials or inactive account.')

        if not user.is_active:
            raise serializers.ValidationError('This account has been disabled.')

        refresh = RefreshToken.for_user(user)

        attrs['user'] = user
        attrs['tokens'] = {
            'refresh': str(refresh),
            'access': str(refresh.access_token),
        }
        return attrs



class LogoutSerializer(serializers.Serializer):
    refresh = serializers.CharField(required=True, help_text="Refresh token to blacklist")

    def validate(self, attrs):
        self.token = attrs['refresh']
        return attrs

    def save(self, **kwargs):
        try:
            RefreshToken(self.token).blacklist()
        except Exception:
            raise serializers.ValidationError({'refresh': 'Invalid or expired refresh token.'})



class ChangePasswordSerializer(serializers.Serializer):
    old_password = serializers.CharField(required=True, write_only=True)
    new_password = serializers.CharField(required=True, write_only=True, min_length=10)

    def validate_old_password(self, value):
        user = self.context['request'].user
        if not user.check_password(value):
            raise serializers.ValidationError("Current password is incorrect.")
        return value

    def validate_new_password(self, value):
        user = self.context['request'].user
        try:
            validate_password(value, user=user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return value

    @transaction.atomic
    def save(self):
        user = self.context['request'].user
        user.set_password(self.validated_data['new_password'])
        user.must_change_password = False
        user.save(update_fields=['password', 'must_change_password', 'updated_at'])
        from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

        for outstanding_token in OutstandingToken.objects.filter(user=user):
            BlacklistedToken.objects.get_or_create(token=outstanding_token)
        return user




class AccountProvisioningSerializer(serializers.Serializer):
    role = serializers.ChoiceField(
        choices=Role.RoleChoices.choices,
        required=True,
        help_text='Use ADMIN or SUPER_ADMIN here. STUDENT, STAFF and PARENT accounts must use their profile-specific provisioning endpoints.',
    )
    first_name = serializers.CharField(max_length=150, required=True)
    last_name = serializers.CharField(max_length=150, required=True)
    email = serializers.EmailField(required=False, allow_blank=True, allow_null=True)

    def validate(self, attrs):
        role_name = attrs.get('role')
        email = attrs.get('email') or None
        attrs['email'] = email

        # Profile-bearing accounts and parent/guardian accounts use their
        # dedicated endpoints. Parent provisioning also handles guardian links
        # in the same transaction, preventing duplicate or incomplete workflows.
        dedicated_provisioning_endpoints = {
            Role.RoleChoices.STUDENT: '/api/v1/students/provision/',
            Role.RoleChoices.STAFF: '/api/v1/staff/provision/',
            Role.RoleChoices.PARENT: '/api/v1/parents/provision/',
        }
        if role_name in dedicated_provisioning_endpoints:
            endpoint = dedicated_provisioning_endpoints[role_name]
            detail = (
                'Use this endpoint to provision the parent account and optional student/guardian links atomically.'
                if role_name == Role.RoleChoices.PARENT
                else 'Use this endpoint to create the account and its profile together.'
            )
            raise serializers.ValidationError({'role': f'Use POST {endpoint}. {detail}'})

        # Only a SUPER_ADMIN may create accounts with administrative privileges.
        if role_name in {Role.RoleChoices.ADMIN, Role.RoleChoices.SUPER_ADMIN}:
            request = self.context.get('request')
            actor = getattr(request, 'user', None)
            is_super_admin = bool(
                actor
                and actor.is_authenticated
                and (
                    actor.is_superuser
                    or actor.roles.filter(name=Role.RoleChoices.SUPER_ADMIN).exists()
                )
            )
            if not is_super_admin:
                raise serializers.ValidationError({
                    'role': 'Only a SUPER_ADMIN can provision administrative accounts.'
                })

        # Administrative accounts require email. Parent accounts were handled above.
        if role_name in ['ADMIN', 'SUPER_ADMIN'] and not email:
            raise serializers.ValidationError({"email": "Email is required for Parents and Administrators."})
        
        if email and User.objects.filter(email__iexact=email).exists():
            raise serializers.ValidationError({"email": "A user with this email already exists."})

        return attrs

    @transaction.atomic
    def save(self):
        data = self.validated_data
        role_name = data['role']
        email = data.get('email')
        role_obj = Role.objects.get(name=role_name)
        
        # Generate login_id for students, staff, and admins; parents use email
        login_id = None
        if role_name in ['STUDENT', 'STAFF', 'ADMIN', 'SUPER_ADMIN']:
            login_id = generate_login_id(role_name)

        # Generate a secure random temporary password
        temp_password = get_random_string(length=16)

        user = User.objects.create_user(
            login_id=login_id,
            email=email,
            password=temp_password,
            first_name=data['first_name'],
            last_name=data['last_name'],
            is_active=True,
            is_verified=True if email else False,
            must_change_password=True,
        )

        # Assign role
        user.roles.add(role_obj)

        return user, temp_password