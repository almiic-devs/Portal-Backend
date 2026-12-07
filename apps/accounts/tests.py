from types import SimpleNamespace

from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from .models import Role
from .serializers import AccountProvisioningSerializer


class FakeRoleQuerySet:
    def filter(self, name=None):
        return self

    def exists(self):
        return False


class AccountProvisioningSecurityTests(SimpleTestCase):
    def test_student_and_staff_roles_must_use_dedicated_provisioning_endpoints(self):
        admin = SimpleNamespace(
            is_authenticated=True,
            is_superuser=False,
            roles=FakeRoleQuerySet(),
        )
        for role, endpoint in (
            (Role.RoleChoices.STUDENT, 'students/provision/'),
            (Role.RoleChoices.STAFF, 'staff/provision/'),
            (Role.RoleChoices.PARENT, 'parents/provision/'),
        ):
            serializer = AccountProvisioningSerializer(
                data={
                    'role': role,
                    'first_name': 'Test',
                    'last_name': 'User',
                },
                context={'request': SimpleNamespace(user=admin)},
            )

            with self.subTest(role=role), self.assertRaises(ValidationError) as error:
                serializer.is_valid(raise_exception=True)

            self.assertIn(endpoint, str(error.exception))

    def test_admin_cannot_provision_administrative_accounts(self):
        admin = SimpleNamespace(
            is_authenticated=True,
            is_superuser=False,
            roles=FakeRoleQuerySet(),
        )
        request = SimpleNamespace(user=admin)
        for role in (Role.RoleChoices.ADMIN, Role.RoleChoices.SUPER_ADMIN):
            serializer = AccountProvisioningSerializer(
                data={
                    'role': role,
                    'first_name': 'Test',
                    'last_name': 'Administrator',
                    'email': 'test-admin@example.invalid',
                },
                context={'request': request},
            )

            with self.subTest(role=role), self.assertRaises(ValidationError):
                serializer.is_valid(raise_exception=True)

import os
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.test import TestCase

from .models import User


class SuperuserSeedCommandTests(TestCase):
    def test_seed_creates_superuser_and_is_safe_to_rerun(self):
        environment = {
            'ADMIN_EMAIL': 'initial-admin@example.invalid',
            'ADMIN_PASSWORD': 'A-Strong-Test-Password-123',
            'ADMIN_LOGIN_ID': 'ADMIN-SEED-001',
        }
        with patch.dict(os.environ, environment):
            call_command('seed_superuser', verbosity=0)
            user = User.objects.get(login_id='ADMIN-SEED-001')
            original_password_hash = user.password
            call_command('seed_superuser', verbosity=0)

        user.refresh_from_db()
        self.assertTrue(user.is_superuser)
        self.assertTrue(user.is_staff)
        self.assertTrue(user.roles.filter(name=Role.RoleChoices.SUPER_ADMIN).exists())
        self.assertEqual(user.password, original_password_hash)

    def test_seed_does_not_promote_an_existing_ordinary_account(self):
        ordinary_user = User.objects.create_user(
            login_id='ADMIN-SEED-002',
            email='ordinary@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        environment = {
            'ADMIN_EMAIL': 'ordinary@example.invalid',
            'ADMIN_PASSWORD': 'A-Strong-Test-Password-123',
            'ADMIN_LOGIN_ID': 'ADMIN-SEED-002',
        }

        with patch.dict(os.environ, environment), self.assertRaises(CommandError):
            call_command('seed_superuser', verbosity=0)

        ordinary_user.refresh_from_db()
        self.assertFalse(ordinary_user.is_superuser)
        self.assertFalse(ordinary_user.roles.filter(name=Role.RoleChoices.SUPER_ADMIN).exists())

    def test_seed_ensures_role_for_an_existing_active_superuser(self):
        existing_user = User.objects.create_superuser(
            login_id='ADMIN-SEED-003',
            email='existing-superuser@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        environment = {
            'ADMIN_EMAIL': 'existing-superuser@example.invalid',
            'ADMIN_PASSWORD': 'A-Strong-Test-Password-123',
            'ADMIN_LOGIN_ID': 'ADMIN-SEED-003',
        }

        with patch.dict(os.environ, environment):
            call_command('seed_superuser', verbosity=0)

        existing_user.refresh_from_db()
        self.assertTrue(existing_user.roles.filter(name=Role.RoleChoices.SUPER_ADMIN).exists())

from types import SimpleNamespace
from .serializers import ChangePasswordSerializer
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken


class ChangePasswordPolicyTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            login_id='PASSWORD-TEST-001',
            email='password-test@example.invalid',
            password='Existing-Strong-Password-123',
        )
        self.context = {'request': SimpleNamespace(user=self.user)}

    def test_common_new_password_is_rejected(self):
        serializer = ChangePasswordSerializer(
            data={
                'old_password': 'Existing-Strong-Password-123',
                'new_password': 'password123',
            },
            context=self.context,
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn('new_password', serializer.errors)

    def test_valid_new_password_is_accepted_and_saved(self):
        new_password = 'N7!vQx2#pL9@rT4$'
        RefreshToken.for_user(self.user)
        serializer = ChangePasswordSerializer(
            data={
                'old_password': 'Existing-Strong-Password-123',
                'new_password': new_password,
            },
            context=self.context,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(new_password))
        self.assertFalse(self.user.must_change_password)
        outstanding_tokens = OutstandingToken.objects.filter(user=self.user)
        self.assertEqual(outstanding_tokens.count(), 1)
        self.assertEqual(BlacklistedToken.objects.filter(token__in=outstanding_tokens).count(), 1)


from rest_framework.test import APITestCase
from .models import User


class UserDirectoryPermissionTests(APITestCase):
    def setUp(self):
        self.admin_role, _ = Role.objects.get_or_create(
            name=Role.RoleChoices.ADMIN,
            defaults={'description': 'School administrator'},
        )
        self.super_role, _ = Role.objects.get_or_create(
            name=Role.RoleChoices.SUPER_ADMIN,
            defaults={'description': 'Super administrator'},
        )
        self.staff_role, _ = Role.objects.get_or_create(
            name=Role.RoleChoices.STAFF,
            defaults={'description': 'Staff member'},
        )
        self.admin = User.objects.create_user(
            login_id='DIRECTORY-ADMIN-001',
            email='directory-admin@example.invalid',
            password='Strong-Test-Password-123!',
        )
        self.admin.roles.add(self.admin_role)
        self.super_admin = User.objects.create_user(
            login_id='DIRECTORY-SUPER-001',
            email='directory-super@example.invalid',
            password='Strong-Test-Password-123!',
        )
        self.super_admin.roles.add(self.super_role)
        self.staff = User.objects.create_user(
            login_id='DIRECTORY-STAFF-001',
            email='directory-staff@example.invalid',
            password='Strong-Test-Password-123!',
        )
        self.staff.roles.add(self.staff_role)

    def test_admin_can_list_and_filter_user_directory(self):
        self.client.force_authenticate(self.admin)
        response = self.client.get('/api/v1/auth/users/?role=STAFF')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['id'], str(self.staff.id))

    def test_admin_cannot_edit_super_admin_account(self):
        self.client.force_authenticate(self.admin)
        response = self.client.patch(
            f'/api/v1/auth/users/{self.super_admin.id}/',
            {'first_name': 'Attempted Change'},
            format='json',
        )
        self.assertEqual(response.status_code, 403)
        self.super_admin.refresh_from_db()
        self.assertNotEqual(self.super_admin.first_name, 'Attempted Change')

    def test_super_admin_can_edit_super_admin_account(self):
        self.client.force_authenticate(self.super_admin)
        response = self.client.patch(
            f'/api/v1/auth/users/{self.admin.id}/',
            {'first_name': 'Updated by Super Admin'},
            format='json',
        )
        self.assertEqual(response.status_code, 200)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.first_name, 'Updated by Super Admin')
    def test_admin_can_reset_staff_password_and_requires_change_at_next_login(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            f'/api/v1/auth/users/{self.staff.id}/password/',
            {},
            format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.staff.refresh_from_db()
        temporary_password = response.data['data']['temporary_password']
        self.assertTrue(self.staff.check_password(temporary_password))
        self.assertTrue(self.staff.must_change_password)
        self.assertTrue(response.data['data']['must_change_password'])

    def test_admin_cannot_reset_super_admin_password(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            f'/api/v1/auth/users/{self.super_admin.id}/password/',
            {},
            format='json',
        )
        self.assertEqual(response.status_code, 403)



class ParentPhoneAuthenticationTests(TestCase):
    def test_parent_can_authenticate_with_normalized_phone_number(self):
        from .backends import MultiTypeAuthBackend
        parent_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.PARENT)
        parent = User.objects.create_user(
            phone_number='+2348012345678',
            password='Parent-Phone-Password-123!',
            first_name='Phone',
            last_name='Parent',
        )
        parent.roles.add(parent_role)

        authenticated = MultiTypeAuthBackend().authenticate(
            None,
            username='08012345678',
            password='Parent-Phone-Password-123!',
        )
        self.assertEqual(authenticated.pk, parent.pk)

    def test_non_parent_cannot_use_phone_as_parent_login_identifier(self):
        from .backends import MultiTypeAuthBackend
        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        staff = User.objects.create_user(
            login_id='PHONE-STAFF-001',
            phone_number='+2348012345679',
            password='Staff-Phone-Password-123!',
        )
        staff.roles.add(staff_role)

        authenticated = MultiTypeAuthBackend().authenticate(
            None,
            username='08012345679',
            password='Staff-Phone-Password-123!',
        )
        self.assertIsNone(authenticated)
