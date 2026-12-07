from datetime import date

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import Role
from apps.students.models import Student, StudentGuardian

User = get_user_model()


class ParentAPITests(APITestCase):
    def setUp(self):
        self.admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        self.super_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.SUPER_ADMIN)
        self.parent_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.PARENT)
        self.student_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STUDENT)

        self.admin = User.objects.create_user(
            login_id='ADMIN-PARENT-TEST', email='admin-parent-test@example.invalid',
            password='Test-Admin-Password-123!', first_name='School', last_name='Admin',
        )
        self.admin.roles.add(self.admin_role)
        self.client.force_authenticate(self.admin)

        self.student_user = User.objects.create_user(
            login_id='STU-PARENT-TEST-001', password='Test-Student-Password-123!',
            first_name='Ada', last_name='Student',
        )
        self.student_user.roles.add(self.student_role)
        self.student = Student.objects.create(
            user=self.student_user,
            first_name='Ada',
            middle_name='Ngozi',
            last_name='Student',
            date_of_birth=date(2012, 4, 10),
            gender=Student.GenderChoices.FEMALE,
            admission_date=date(2025, 9, 1),
        )

    def create_parent(self, email='parent@example.invalid', first_name='Pat', last_name='Parent'):
        parent = User.objects.create_user(
            email=email,
            password='Test-Parent-Password-123!',
            first_name=first_name,
            last_name=last_name,
            is_active=True,
            is_verified=True,
        )
        parent.roles.add(self.parent_role)
        return parent

    def test_admin_can_list_only_parent_role_accounts(self):
        parent = self.create_parent()
        User.objects.create_user(
            login_id='STAFF-NOT-PARENT', email='staff@example.invalid',
            password='Test-Staff-Password-123!',
        )
        response = self.client.get(reverse('parent-list'))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['id'], str(parent.pk))
        self.assertEqual(response.data['results'][0]['wards_count'], 0)

    def test_provision_creates_parent_account_and_links_wards_atomically(self):
        response = self.client.post(reverse('parent-provision'), {
            'first_name': 'Grace',
            'last_name': 'Guardian',
            'email': 'grace.guardian@example.invalid',
            'phone_number': '08012345678',
            'wards': [{
                'student_id': str(self.student.pk),
                'relationship_type': 'MOTHER',
                'is_primary': True,
                'is_emergency_contact': True,
            }],
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        parent_data = response.data['data']['parent']
        parent = User.objects.get(pk=parent_data['id'])
        self.assertTrue(parent.roles.filter(name='PARENT').exists())
        self.assertEqual(response.data['data']['temporary_password'], '+2348012345678')
        self.assertTrue(parent.check_password('+2348012345678'))
        self.assertTrue(parent.must_change_password)
        self.assertEqual(parent.wards.count(), 1)
        self.assertEqual(parent_data['wards_count'], 1)
        self.assertEqual(parent_data['wards'][0]['admission_number'], 'STU-PARENT-TEST-001')

    def test_duplicate_email_is_rejected_without_creating_duplicate_user(self):
        parent = self.create_parent()
        before = User.objects.count()
        response = self.client.post(reverse('parent-provision'), {
            'first_name': 'Another', 'last_name': 'Parent', 'email': parent.email, 'phone_number': '08012345679',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(User.objects.count(), before)

    def test_existing_account_can_receive_parent_role_without_duplicate_identity(self):
        existing = User.objects.create_user(
            login_id='STAFF-ALSO-PARENT', email='staff-parent@example.invalid',
            password='Test-Staff-Password-123!', first_name='Alex', last_name='Staff',
        )
        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        existing.roles.add(staff_role)
        before = User.objects.count()

        response = self.client.post(reverse('parent-provision'), {
            'existing_user_id': str(existing.pk),
            'email': existing.email,
            'phone_number': '08012345680',
            'wards': [{'student_id': str(self.student.pk), 'relationship_type': 'GUARDIAN'}],
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(User.objects.count(), before)
        existing.refresh_from_db()
        self.assertTrue(existing.roles.filter(name='STAFF').exists())
        self.assertTrue(existing.roles.filter(name='PARENT').exists())
        self.assertIsNone(response.data['data']['temporary_password'])
        self.assertFalse(response.data['data']['account_created'])

    def test_new_parent_can_be_created_with_phone_only_and_phone_is_normalized(self):
        response = self.client.post(reverse('parent-provision'), {
            'first_name': 'Phone',
            'last_name': 'Only',
            'phone_number': '08012345681',
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        parent = User.objects.get(pk=response.data['data']['parent']['id'])
        self.assertEqual(parent.phone_number, '+2348012345681')
        self.assertIsNone(parent.email)
        self.assertTrue(parent.roles.filter(name='PARENT').exists())
        self.assertEqual(response.data['data']['temporary_password'], '+2348012345681')
        self.assertTrue(parent.check_password('+2348012345681'))
        self.assertTrue(parent.must_change_password)

        from apps.accounts.backends import MultiTypeAuthBackend
        authenticated = MultiTypeAuthBackend().authenticate(
            None, username='08012345681',
            password='+2348012345681',
        )
        self.assertEqual(authenticated.pk, parent.pk)

    def test_duplicate_parent_phone_number_is_rejected(self):
        self.create_parent()
        first = self.client.post(reverse('parent-provision'), {
            'first_name': 'First', 'last_name': 'Parent',
            'phone_number': '08012345678',
        }, format='json')
        self.assertEqual(first.status_code, status.HTTP_201_CREATED, first.data)
        duplicate = self.client.post(reverse('parent-provision'), {
            'first_name': 'Second', 'last_name': 'Parent',
            'phone_number': '+2348012345678',
        }, format='json')
        self.assertEqual(duplicate.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('phone_number', duplicate.data['errors'])

    def test_existing_account_can_receive_phone_and_parent_role(self):
        existing = User.objects.create_user(
            login_id='EXISTING-PHONE-PARENT',
            password='Existing-Password-123!',
            first_name='Existing',
            last_name='Account',
        )
        response = self.client.post(reverse('parent-provision'), {
            'existing_user_id': str(existing.pk),
            'phone_number': '08012345682',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        existing.refresh_from_db()
        self.assertEqual(existing.phone_number, '+2348012345682')
        self.assertTrue(existing.roles.filter(name='PARENT').exists())
        self.assertIsNone(response.data['data']['temporary_password'])

    def test_admin_can_update_parent_but_cannot_edit_super_admin_profile(self):
        parent = self.create_parent()
        response = self.client.patch(reverse('parent-detail', kwargs={'pk': parent.pk}), {
            'first_name': 'Updated',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        parent.refresh_from_db()
        self.assertEqual(parent.first_name, 'Updated')

        protected = self.create_parent('protected@example.invalid', 'Protected', 'Admin')
        protected.roles.add(self.super_role)
        denied = self.client.patch(reverse('parent-detail', kwargs={'pk': protected.pk}), {
            'first_name': 'Should Not Change',
        }, format='json')
        self.assertEqual(denied.status_code, status.HTTP_403_FORBIDDEN)

    def test_parent_cannot_access_administrative_parent_directory(self):
        parent = self.create_parent()
        self.client.force_authenticate(parent)
        response = self.client.get(reverse('parent-list'))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_parent_can_only_read_own_relationships(self):
        parent = self.create_parent()
        other_parent = self.create_parent('other-parent@example.invalid', 'Other', 'Parent')
        own_link = StudentGuardian.objects.create(
            guardian=parent, student=self.student,
            relationship_type=StudentGuardian.RelationshipChoices.MOTHER,
        )
        other_student_user = User.objects.create_user(
            login_id='STU-PARENT-TEST-002', password='Test-Student-Password-123!',
            first_name='Ben', last_name='Student',
        )
        other_student_user.roles.add(self.student_role)
        other_student = Student.objects.create(
            user=other_student_user, first_name='Ben', last_name='Student',
            date_of_birth=date(2013, 2, 2), gender=Student.GenderChoices.MALE,
            admission_date=date(2025, 9, 1),
        )
        other_link = StudentGuardian.objects.create(
            guardian=other_parent, student=other_student,
            relationship_type=StudentGuardian.RelationshipChoices.FATHER,
        )

        self.client.force_authenticate(parent)
        response = self.client.get(reverse('parent-relationship-list'))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['id'], str(own_link.pk))

        hidden = self.client.get(reverse('parent-relationship-detail', kwargs={'pk': other_link.pk}))
        self.assertEqual(hidden.status_code, status.HTTP_404_NOT_FOUND)

    def test_parent_account_cannot_be_hard_deleted(self):
        parent = self.create_parent()
        response = self.client.delete(reverse('parent-detail', kwargs={'pk': parent.pk}))
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertTrue(User.objects.filter(pk=parent.pk).exists())

    def test_admin_cannot_create_relationship_for_super_admin_account(self):
        protected_parent = self.create_parent('protected-guardian@example.invalid', 'Protected', 'Guardian')
        protected_parent.roles.add(self.super_role)
        response = self.client.post(reverse('parent-relationship-list'), {
            'guardian_id': str(protected_parent.pk),
            'student_id': str(self.student.pk),
            'relationship_type': 'GUARDIAN',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(StudentGuardian.objects.filter(guardian=protected_parent, student=self.student).exists())

    def test_setting_new_primary_guardian_clears_previous_primary(self):
        first_parent = self.create_parent('first@example.invalid', 'First', 'Parent')
        second_parent = self.create_parent('second@example.invalid', 'Second', 'Parent')
        first_link = StudentGuardian.objects.create(
            guardian=first_parent, student=self.student,
            relationship_type=StudentGuardian.RelationshipChoices.FATHER,
            is_primary=True,
        )
        response = self.client.post(reverse('parent-relationship-list'), {
            'guardian_id': str(second_parent.pk),
            'student_id': str(self.student.pk),
            'relationship_type': 'MOTHER',
            'is_primary': True,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        first_link.refresh_from_db()
        self.assertFalse(first_link.is_primary)
        self.assertTrue(StudentGuardian.objects.get(pk=response.data['id']).is_primary)
