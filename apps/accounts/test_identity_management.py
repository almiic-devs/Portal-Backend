from datetime import date

from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import Role
from apps.staff.models import Staff
from apps.students.models import Student

User = get_user_model()


class MultiRoleIdentityAPITests(APITestCase):
    def setUp(self):
        self.admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        self.super_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.SUPER_ADMIN)
        self.staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        self.student_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STUDENT)
        self.parent_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.PARENT)

        self.admin = User.objects.create_user(
            login_id="IDENTITY-ADMIN-001",
            email="identity-admin@example.invalid",
            password="Strong-Test-Password-123!",
            first_name="School",
            last_name="Admin",
        )
        self.admin.roles.add(self.admin_role)
        self.client.force_authenticate(self.admin)

        self.person = User.objects.create_user(
            email="multi-role@example.invalid",
            password="Strong-Test-Password-123!",
            first_name="Amina",
            last_name="Yusuf",
            is_active=True,
            is_verified=True,
        )

    def role_url(self):
        return f"/api/v1/auth/users/{self.person.pk}/roles/"

    def test_existing_user_can_become_staff_and_parent_without_duplicate_account(self):
        initial_count = User.objects.count()

        staff_response = self.client.post(self.role_url(), {
            "role": "STAFF",
            "gender": "FEMALE",
            "first_name": "Amina",
            "last_name": "Yusuf",
        }, format="json")
        self.assertEqual(staff_response.status_code, status.HTTP_201_CREATED, staff_response.data)

        parent_response = self.client.post(self.role_url(), {
            "role": "PARENT",
            "email": self.person.email,
        }, format="json")
        self.assertEqual(parent_response.status_code, status.HTTP_201_CREATED, parent_response.data)

        self.person.refresh_from_db()
        self.assertEqual(User.objects.count(), initial_count)
        self.assertTrue(self.person.roles.filter(name="STAFF").exists())
        self.assertTrue(self.person.roles.filter(name="PARENT").exists())
        self.assertTrue(Staff.objects.filter(user=self.person).exists())
        self.assertEqual(
            set(parent_response.data["data"]["available_portals"]),
            {"STAFF", "PARENT"},
        )

    def test_existing_user_can_receive_student_role_without_duplicate_account(self):
        initial_count = User.objects.count()
        response = self.client.post(self.role_url(), {
            "role": "STUDENT",
            "date_of_birth": "2011-04-12",
            "gender": "FEMALE",
        }, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.person.refresh_from_db()
        self.assertEqual(User.objects.count(), initial_count)
        self.assertTrue(self.person.roles.filter(name="STUDENT").exists())
        self.assertTrue(Student.objects.filter(user=self.person).exists())

    def test_role_state_endpoint_reports_profile_completeness(self):
        self.person.roles.add(self.staff_role)
        response = self.client.get(self.role_url())

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["data"]["profile_state"]["staff"]["role_assigned"])
        self.assertFalse(response.data["data"]["profile_state"]["staff"]["profile_exists"])

    def test_admin_cannot_assign_administrative_role(self):
        response = self.client.post(self.role_url(), {
            "role": "ADMIN",
        }, format="json")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(self.person.roles.filter(name="ADMIN").exists())

    def test_role_catalog_marks_admin_roles_unassignable_for_admin(self):
        response = self.client.get("/api/v1/auth/roles/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        roles = {item["name"]: item for item in response.data["data"]["roles"]}
        self.assertFalse(roles["ADMIN"]["assignable"])
        self.assertFalse(roles["SUPER_ADMIN"]["assignable"])
        self.assertTrue(roles["STAFF"]["assignable"])

    def test_parent_role_cannot_be_removed_while_guardian_links_exist(self):
        from apps.students.models import StudentGuardian
        student_user = User.objects.create_user(
            login_id="IDENTITY-STUDENT-001",
            password="Strong-Test-Password-123!",
            first_name="Child",
            last_name="Yusuf",
        )
        student_user.roles.add(self.student_role)
        student = Student.objects.create(
            user=student_user,
            first_name="Child",
            last_name="Yusuf",
            date_of_birth=date(2012, 2, 3),
            gender=Student.GenderChoices.FEMALE,
            admission_date=date(2025, 9, 1),
        )
        self.person.roles.add(self.parent_role)
        StudentGuardian.objects.create(
            guardian=self.person,
            student=student,
            relationship_type=StudentGuardian.RelationshipChoices.MOTHER,
        )

        response = self.client.delete(
            f"/api/v1/auth/users/{self.person.pk}/roles/PARENT/"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(self.person.roles.filter(name="PARENT").exists())
