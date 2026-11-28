import os

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.management.base import BaseCommand, CommandError

from apps.accounts.models import Role

User = get_user_model()


class Command(BaseCommand):
    help = 'Ensures the initial SUPER_ADMIN account exists without promoting an unrelated existing user.'

    def handle(self, *args, **options):
        email = os.environ.get('ADMIN_EMAIL')
        login_id = os.environ.get('ADMIN_LOGIN_ID', 'ADMIN-INITIAL-001')
        password = os.environ.get('ADMIN_PASSWORD')

        if not email or not password:
            raise CommandError('ADMIN_EMAIL and ADMIN_PASSWORD must be configured before seeding the initial superuser.')
        try:
            validate_password(password)
        except DjangoValidationError as exc:
            raise CommandError(f"ADMIN_PASSWORD does not meet the configured password policy: {'; '.join(exc.messages)}") from exc

        email_user = User.objects.filter(email__iexact=email).first()
        login_user = User.objects.filter(login_id=login_id).first()
        if email_user and login_user and email_user.pk != login_user.pk:
            raise CommandError(
                'ADMIN_EMAIL and ADMIN_LOGIN_ID belong to different accounts. Resolve this conflict before continuing.'
            )

        existing_user = email_user or login_user
        super_admin_role, _ = Role.objects.get_or_create(
            name=Role.RoleChoices.SUPER_ADMIN,
            defaults={'description': 'Full system administrator with unrestricted permissions across all modules.'},
        )

        if existing_user:
            if not existing_user.is_superuser:
                raise CommandError(
                    f"The account '{existing_user.login_id}' already exists but is not a superuser. "
                    'The command will not promote an existing ordinary account automatically.'
                )
            if not existing_user.is_active:
                raise CommandError('The existing superuser account is inactive. Reactivate it deliberately before deployment.')

            changed = False
            if not existing_user.is_staff:
                existing_user.is_staff = True
                changed = True
            if changed:
                existing_user.save(update_fields=['is_staff'])
            existing_user.roles.add(super_admin_role)
            self.stdout.write(
                self.style.SUCCESS(
                    f"Existing superuser '{existing_user.login_id}' verified; SUPER_ADMIN role ensured. Password was not changed."
                )
            )
            return

        user = User.objects.create_superuser(
            login_id=login_id,
            email=email,
            password=password,
            first_name='System',
            last_name='Administrator',
        )
        user.roles.add(super_admin_role)

        self.stdout.write(
            self.style.SUCCESS(
                f"Successfully created initial superuser:\n"
                f"  - Login ID: {login_id}\n"
                f"  - Email: {email}\n"
                f"  - Role: SUPER_ADMIN"
            )
        )
