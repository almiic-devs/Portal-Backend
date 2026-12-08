from datetime import date
from io import BytesIO

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.test import TestCase
from openpyxl import load_workbook
from rest_framework.test import APIClient

from apps.accounts.models import Role
from apps.academics.models import AcademicSession, Class, ClassArm
from .models import Student, StudentEnrollment, StudentGuardian

User = get_user_model()


class StudentExcelExportTests(TestCase):
    def setUp(self):
        self.admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        self.parent_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.PARENT)
        self.staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        self.admin = User.objects.create_user(
            login_id="EXPORT-ADMIN-001",
            email="export-admin@example.invalid",
            password="Strong-Password-123!",
        )
        self.admin.roles.add(self.admin_role)
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

        self.session_2025 = AcademicSession.objects.create(
            name="2025/2026",
            start_date=date(2025, 9, 1),
            end_date=date(2026, 7, 31),
        )
        self.session_2026 = AcademicSession.objects.create(
            name="2026/2027",
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
        )
        self.jss3 = Class.objects.create(
            name="JSS 3",
            code="JSS3",
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.arm_a = ClassArm.objects.create(
            class_obj=self.jss3,
            name="A",
            code="A",
            capacity=40,
        )
        self.arm_b = ClassArm.objects.create(
            class_obj=self.jss3,
            name="B",
            code="B",
            capacity=40,
        )

        student_user = User.objects.create_user(
            login_id="STU/2020/0001",
            email="student-export@example.invalid",
            password="Strong-Password-123!",
        )
        self.student = Student.objects.create(
            user=student_user,
            first_name="Ada",
            middle_name="Ngozi",
            last_name="Okafor",
            date_of_birth=date(2012, 3, 14),
            gender=Student.GenderChoices.FEMALE,
            state_of_origin="Anambra",
            lga="Awka South",
            admission_date=date(2020, 9, 1),
        )
        StudentEnrollment.objects.create(
            student=self.student,
            academic_session=self.session_2025,
            academic_term=None,
            class_obj=self.jss3,
            class_arm=self.arm_a,
            enrollment_date=date(2025, 9, 1),
            status=StudentEnrollment.EnrollmentStatus.COMPLETED,
            enrollment_type=StudentEnrollment.EnrollmentType.PROMOTION,
        )
        StudentEnrollment.objects.create(
            student=self.student,
            academic_session=self.session_2026,
            academic_term=None,
            class_obj=self.jss3,
            class_arm=self.arm_a,
            enrollment_date=date(2026, 9, 1),
            status=StudentEnrollment.EnrollmentStatus.ENROLLED,
            enrollment_type=StudentEnrollment.EnrollmentType.PROMOTION,
        )

        parent_user = User.objects.create_user(
            login_id=None,
            email="parent-export@example.invalid",
            phone_number="+2348012345678",
            password="Strong-Password-123!",
        )
        parent_user.roles.add(self.parent_role)
        StudentGuardian.objects.create(
            student=self.student,
            guardian=parent_user,
            relationship_type=StudentGuardian.RelationshipChoices.MOTHER,
            is_primary=True,
        )

    def test_enrolment_export_filters_to_selected_session_and_arm(self):
        response = self.client.get(
            reverse("students:student-enrolment-export"),
            {
                "academic_session": str(self.session_2026.pk),
                "class_obj": str(self.jss3.pk),
                "class_arm": str(self.arm_a.pk),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("enrollment_2026_2027_jss3_a.xlsx", response["Content-Disposition"])
        workbook = load_workbook(BytesIO(response.content), read_only=True)
        sheet = workbook["Enrolment List"]
        rows = list(sheet.values)
        self.assertEqual(rows[0], ("Admission Number", "First Name", "Last Name", "Middle Name"))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][0], "STU/2020/0001")

    def test_enrolment_export_requires_session(self):
        response = self.client.get(reverse("students:student-enrolment-export"))
        self.assertEqual(response.status_code, 400)

    def test_complete_records_export_keeps_all_history_for_filtered_students(self):
        response = self.client.get(
            reverse("students:student-records-export"),
            {
                "academic_session": str(self.session_2026.pk),
                "class_obj": str(self.jss3.pk),
                "class_arm": str(self.arm_a.pk),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("student_records_2026_2027_jss3_a.xlsx", response["Content-Disposition"])
        workbook = load_workbook(BytesIO(response.content), read_only=True)
        biodata = list(workbook["Student Biodata"].values)
        self.assertEqual(len(biodata), 2)
        self.assertEqual(biodata[1][0], "STU/2020/0001")
        self.assertEqual(biodata[1][15], "+2348012345678")

        history = list(workbook["Enrolment History"].values)
        self.assertEqual(len(history), 3)
        self.assertEqual({row[2] for row in history[1:]}, {"2025/2026", "2026/2027"})

    def test_exports_are_not_available_to_unauthorised_users(self):
        self.client.force_authenticate(user=None)
        response = self.client.get(
            reverse("students:student-enrolment-export"),
            {"academic_session": str(self.session_2026.pk)},
        )
        self.assertIn(response.status_code, (401, 403))

    def test_staff_cannot_export_sensitive_student_records(self):
        staff = User.objects.create_user(
            login_id="EXPORT-STAFF-001",
            email="export-staff@example.invalid",
            password="Strong-Password-123!",
        )
        staff.roles.add(self.staff_role)
        self.client.force_authenticate(user=staff)
        response = self.client.get(reverse("students:student-records-export"))
        self.assertEqual(response.status_code, 403)
