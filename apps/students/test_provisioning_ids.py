from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.accounts.models import IdentitySettings, Role
from .serializers import StudentProvisioningSerializer

User = get_user_model()


class StudentProvisioningIdentifierTests(TestCase):
    def setUp(self):
        IdentitySettings.get_solo()
        Role.objects.get_or_create(name=Role.RoleChoices.STUDENT)

    def payload(self, **overrides):
        data = {
            'first_name': 'Ada',
            'last_name': 'Okafor',
            'date_of_birth': '2012-04-12',
            'gender': 'FEMALE',
        }
        data.update(overrides)
        return data

    def test_explicit_login_id_is_preserved(self):
        serializer = StudentProvisioningSerializer(data=self.payload(login_id='OLD/ADM-001-A'))
        self.assertTrue(serializer.is_valid(), serializer.errors)

        student, _ = serializer.save()

        self.assertEqual(student.user.login_id, 'OLD/ADM-001-A')

    def test_admission_number_alias_is_accepted(self):
        serializer = StudentProvisioningSerializer(data=self.payload(admission_number='LEGACY-0007'))
        self.assertTrue(serializer.is_valid(), serializer.errors)

        student, _ = serializer.save()

        self.assertEqual(student.user.login_id, 'LEGACY-0007')

    def test_missing_login_id_uses_configured_current_year_prefix(self):
        from django.utils import timezone
        settings = IdentitySettings.get_solo()
        settings.student_prefix = 'PUP'
        settings.save()

        serializer = StudentProvisioningSerializer(data=self.payload())
        self.assertTrue(serializer.is_valid(), serializer.errors)
        student, _ = serializer.save()

        self.assertEqual(student.user.login_id, f'PUP/{timezone.localdate().year}/0001')

    def test_duplicate_login_id_is_rejected_case_insensitively(self):
        User.objects.create_user(
            login_id='LEGACY-0009',
            email='legacy-existing@example.invalid',
            password='Strong-Test-Password-123!',
        )
        serializer = StudentProvisioningSerializer(data=self.payload(login_id='legacy-0009'))

        self.assertFalse(serializer.is_valid())
        self.assertIn('login_id', serializer.errors)

    def test_existing_account_identifier_is_not_overwritten(self):
        user = User.objects.create_user(
            login_id='KEEP-THIS-ID',
            email='existing-profile@example.invalid',
            password='Strong-Test-Password-123!',
            first_name='Ada',
            last_name='Okafor',
        )
        serializer = StudentProvisioningSerializer(data=self.payload(
            existing_user_id=str(user.pk),
            login_id='KEEP-THIS-ID',
        ))
        self.assertTrue(serializer.is_valid(), serializer.errors)

        student, temporary_password = serializer.save()

        user.refresh_from_db()
        self.assertEqual(user.login_id, 'KEEP-THIS-ID')
        self.assertIsNone(temporary_password)
        self.assertEqual(student.user_id, user.pk)

    def test_existing_account_rejects_a_different_explicit_identifier(self):
        user = User.objects.create_user(
            login_id='KEEP-THIS-ID-2',
            email='existing-profile-2@example.invalid',
            password='Strong-Test-Password-123!',
            first_name='Ada',
            last_name='Okafor',
        )
        serializer = StudentProvisioningSerializer(data=self.payload(
            existing_user_id=str(user.pk),
            login_id='REPLACE-THIS-ID',
        ))

        self.assertFalse(serializer.is_valid())
        self.assertIn('login_id', serializer.errors)
