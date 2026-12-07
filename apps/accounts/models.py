import uuid
from django.contrib.auth.models import AbstractUser
from django.db import models
from apps.core.models import TimeStampedUUIDModel
from .managers import UserManager

class Role(TimeStampedUUIDModel):
    """
    Represents system roles: SUPER_ADMIN, ADMIN, STUDENT, STAFF, PARENT.
    Enables flexible multi-role assignments per user.
    """
    class RoleChoices(models.TextChoices):
        SUPER_ADMIN = 'SUPER_ADMIN', 'Super Admin'
        ADMIN = 'ADMIN', 'Admin'
        STUDENT = 'STUDENT', 'Student'
        STAFF = 'STAFF', 'Staff'
        PARENT = 'PARENT', 'Parent'

    name = models.CharField(max_length=50, choices=RoleChoices.choices, unique=True)
    description = models.TextField(blank=True, null=True)

    class Meta:
        verbose_name = 'Role'
        verbose_name_plural = 'Roles'
        ordering = ['name']

    def __str__(self) -> str:
        return self.get_name_display()


class User(AbstractUser, TimeStampedUUIDModel):
    """
    Custom User model using UUID primary key and supporting role-aware authentication:
    - login_id for Students and Staff (e.g., STU/2026/0001)
    - phone_number as the primary identifier for Parents
    - email for Administrators and as an optional alternate parent identifier
    """
    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique UUID primary key"
    )
    
    # Override username to be nullable since authentication is handled via login_id or email
    username = models.CharField(max_length=150, unique=True, null=True, blank=True)
    
    # Authentication identifiers
    login_id = models.CharField(
        max_length=100,
        unique=True,
        null=True,
        blank=True,
        db_index=True,
        help_text="Generated ID for students and staff (e.g. STU/2026/0001)"
    )
    email = models.EmailField(
        unique=True,
        null=True,
        blank=True,
        db_index=True,
        help_text="Email address for administrators and optional alternate parent sign-in"
    )

    phone_number = models.CharField(
        max_length=16,
        unique=True,
        null=True,
        blank=True,
        help_text="Unique phone number in E.164 format; used as the primary parent login identifier."
    )

    # Account status flags
    is_verified = models.BooleanField(
        default=True,
        help_text="Designates whether this user has verified their email address."
    )
    must_change_password = models.BooleanField(
        default=False,
        help_text='Require the user to replace an initial or administrator-reset password before accessing the rest of the portal.'
    )
    
    # Roles M2M through UserRole
    roles = models.ManyToManyField(
        Role,
        through='UserRole',
        related_name='users',
        blank=True
    )

    # Resolve reverse accessor clashes with auth.User
    groups = models.ManyToManyField(
        'auth.Group',
        verbose_name='groups',
        blank=True,
        help_text='The groups this user belongs to.',
        related_name='custom_user_set',
        related_query_name='user',
    )
    user_permissions = models.ManyToManyField(
        'auth.Permission',
        verbose_name='user permissions',
        blank=True,
        help_text='Specific permissions for this user.',
        related_name='custom_user_permissions_set',
        related_query_name='user',
    )

    objects = UserManager()

    USERNAME_FIELD = 'login_id'
    REQUIRED_FIELDS = ['email']

    class Meta:
        verbose_name = 'User'
        verbose_name_plural = 'Users'
        indexes = [
            models.Index(fields=['login_id']),
            models.Index(fields=['email']),
        ]

    def __str__(self) -> str:
        return self.login_id or self.phone_number or self.email or str(self.id)

    def get_full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def role_names(self) -> list[str]:
        return list(self.roles.values_list('name', flat=True))


class UserRole(TimeStampedUUIDModel):
    """
    Through model connecting User and Role with audit timestamps.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='user_roles')
    role = models.ForeignKey(Role, on_delete=models.CASCADE, related_name='role_users')

    class Meta:
        verbose_name = 'User Role'
        verbose_name_plural = 'User Roles'
        unique_together = ('user', 'role')

    def __str__(self) -> str:
        return f"{self.user} -> {self.role.name}"

class IdentitySettings(models.Model):
    """Singleton identity-prefix configuration matching the applied migration."""

    id = models.PositiveSmallIntegerField(
        primary_key=True,
        default=1,
        editable=False,
    )
    student_prefix = models.CharField(max_length=10, default='STU')
    staff_prefix = models.CharField(max_length=10, default='STF')
    admin_prefix = models.CharField(max_length=10, default='ADM')
    super_admin_prefix = models.CharField(max_length=10, default='SUP')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Identity settings'
        verbose_name_plural = 'Identity settings'

    def clean(self):
        from django.core.exceptions import ValidationError
        import re

        for field in ('student_prefix', 'staff_prefix', 'admin_prefix', 'super_admin_prefix'):
            value = (getattr(self, field) or '').strip().upper()
            if not re.fullmatch(r'[A-Z][A-Z0-9]{1,9}', value):
                raise ValidationError({
                    field: 'Use 2–10 uppercase letters or numbers, beginning with a letter.'
                })
            setattr(self, field, value)

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        instance, _ = cls.objects.get_or_create(
            pk=1,
            defaults={
                'student_prefix': 'STU',
                'staff_prefix': 'STF',
                'admin_prefix': 'ADM',
                'super_admin_prefix': 'SUP',
            },
        )
        return instance


class IdentitySequence(TimeStampedUUIDModel):
    """Per-role, per-prefix, per-year counter matching the applied migration."""

    class RoleName(models.TextChoices):
        STUDENT = 'STUDENT', 'Student'
        STAFF = 'STAFF', 'Staff'
        ADMIN = 'ADMIN', 'Administrator'
        SUPER_ADMIN = 'SUPER_ADMIN', 'Super Administrator'

    role_name = models.CharField(max_length=20, choices=RoleName.choices)
    prefix = models.CharField(max_length=10)
    year = models.PositiveSmallIntegerField()
    next_value = models.PositiveIntegerField(default=1)

    class Meta:
        verbose_name = 'Identity sequence'
        verbose_name_plural = 'Identity sequences'
        ordering = ['role_name', 'year', 'prefix']
        constraints = [
            models.UniqueConstraint(
                fields=('role_name', 'prefix', 'year'),
                name='unique_identity_sequence_role_prefix_year',
            )
        ]

    def __str__(self):
        return f'{self.prefix}/{self.year} (next: {self.next_value})'
