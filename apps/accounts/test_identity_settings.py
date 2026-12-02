from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from .models import IdentitySettings, IdentitySequence, Role
from .utils import generate_login_id

User = get_user_model()


class IdentitySettingsTests(TestCase):
    def setUp(self):
        self.settings = IdentitySettings.get_solo()

    def test_default_prefixes_are_seeded(self):
        self.assertEqual(self.settings.student_prefix, 'STU')
        self.assertEqual(self.settings.staff_prefix, 'STF')
        self.assertEqual(self.settings.admin_prefix, 'ADM')
        self.assertEqual(self.settings.super_admin_prefix, 'SUP')

    def test_generator_uses_configured_prefix_and_lagos_calendar_year(self):
        self.settings.student_prefix = 'PUP'
        self.settings.save()

        generated = generate_login_id(Role.RoleChoices.STUDENT)

        self.assertEqual(generated, f'PUP/{timezone.localdate().year}/0001')

    def test_generator_continues_after_existing_ids_created_before_sequence_table(self):
        year = timezone.localdate().year
        User.objects.create_user(
            login_id=f'STU-{year}-0012',
            email='existing-id@example.invalid',
            password='Strong-Test-Password-123!',
        )

        self.assertEqual(generate_login_id(Role.RoleChoices.STUDENT), f'STU-{year}-0013')

    def test_admin_and_super_admin_generators_use_their_configured_prefixes(self):
        self.settings.admin_prefix = 'MGR'
        self.settings.super_admin_prefix = 'ROOT'
        self.settings.save()
        year = timezone.localdate().year

        self.assertEqual(generate_login_id(Role.RoleChoices.ADMIN), f'MGR/{year}/0001')
        self.assertEqual(generate_login_id(Role.RoleChoices.SUPER_ADMIN), f'ROOT/{year}/0001')

    def test_create_superuser_without_login_id_uses_configured_super_admin_prefix(self):
        self.settings.super_admin_prefix = 'ROOT'
        self.settings.save()
        year = timezone.localdate().year

        user = User.objects.create_superuser(
            email='generated-super@example.invalid',
            password='Strong-Test-Password-123!',
        )

        self.assertEqual(user.login_id, f'ROOT/{year}/0001')

    def test_generator_increments_sequence(self):
        year = timezone.localdate().year
        self.assertEqual(generate_login_id(Role.RoleChoices.STAFF), f'STF/{year}/0001')
        self.assertEqual(generate_login_id(Role.RoleChoices.STAFF), f'STF/{year}/0002')
        sequence = IdentitySequence.objects.get(role_name='STAFF', prefix='STF', year=year)
        self.assertEqual(sequence.next_value, 3)

    def test_admin_can_update_prefixes_without_changing_existing_users(self):
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        admin = User.objects.create_user(
            login_id='CONFIG-ADMIN-001',
            email='config-admin@example.invalid',
            password='Strong-Test-Password-123!',
        )
        admin.roles.add(admin_role)
        existing_id = f'STU-{timezone.localdate().year}-0001'
        existing = User.objects.create_user(
            login_id=existing_id,
            email='existing-student@example.invalid',
            password='Strong-Test-Password-123!',
        )
        client = APIClient()
        client.force_authenticate(admin)

        response = client.patch('/api/v1/auth/identity-settings/', {
            'student_prefix': 'LEARN',
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        existing.refresh_from_db()
        self.assertEqual(existing.login_id, existing_id)
        self.assertEqual(response.data['data']['student_prefix'], 'LEARN')

    def test_duplicate_prefixes_are_rejected(self):
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        admin = User.objects.create_user(
            login_id='CONFIG-ADMIN-002',
            email='config-admin-2@example.invalid',
            password='Strong-Test-Password-123!',
        )
        admin.roles.add(admin_role)
        client = APIClient()
        client.force_authenticate(admin)

        response = client.patch('/api/v1/auth/identity-settings/', {
            'student_prefix': 'STF',
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_non_admin_cannot_read_identity_settings(self):
        user = User.objects.create_user(
            login_id='ORDINARY-USER-001',
            email='ordinary-user@example.invalid',
            password='Strong-Test-Password-123!',
        )
        client = APIClient()
        client.force_authenticate(user)

        response = client.get('/api/v1/auth/identity-settings/')

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
