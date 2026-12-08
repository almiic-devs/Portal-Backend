from datetime import date
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from apps.accounts.models import Role, User
from apps.academics.models import AcademicSession, AcademicTerm, Class, Subject
from apps.examinations.models import (
    AssessmentCategory,
    AssessmentComponent,
    StudentResult,
    StudentScore,
    StudentTermSummary,
)
from apps.students.models import Student, StudentEnrollment


class StudentEnrollmentDeletionTests(TestCase):
    """Super Admin can remove an enrollment before computed results exist."""

    def setUp(self):
        self.super_admin_role, _ = Role.objects.get_or_create(
            name=Role.RoleChoices.SUPER_ADMIN,
        )
        self.admin_role, _ = Role.objects.get_or_create(
            name=Role.RoleChoices.ADMIN,
        )

        self.super_admin = User.objects.create_user(
            login_id="SUPER-ENROLL-DELETE-001",
            email="super-enroll-delete-001@example.invalid",
            password="Test-Password-123!",
        )
        self.super_admin.roles.add(self.super_admin_role)

        self.admin = User.objects.create_user(
            login_id="ADMIN-ENROLL-DELETE-001",
            email="admin-enroll-delete-001@example.invalid",
            password="Test-Password-123!",
        )
        self.admin.roles.add(self.admin_role)

        self.session = AcademicSession.objects.create(
            name="2026/2027",
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
        )
        self.term = AcademicTerm.objects.create(
            session=self.session,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 12, 18),
        )
        self.class_obj = Class.objects.create(
            name="JSS 1",
            code="JSS1-ENROLL-DELETE",
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.subject = Subject.objects.create(
            name="Enrollment Deletion Test Mathematics",
            code="ENR-DEL-MTH",
        )
        self.component = AssessmentComponent.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            category=AssessmentCategory.CA,
            name="First Test",
            code="TEST1",
            maximum_score=Decimal("10.00"),
            weight_percentage=Decimal("10.00"),
        )

        student_user = User.objects.create_user(
            login_id="STU-ENROLL-DELETE-001",
            email="student-enroll-delete-001@example.invalid",
            password="Test-Password-123!",
        )
        self.student = Student.objects.create(
            user=student_user,
            first_name="Test",
            last_name="Enrollment",
            date_of_birth=date(2010, 1, 1),
            admission_date=date(2026, 9, 1),
        )
        self.enrollment = self.create_enrollment()

        self.client = APIClient()
        self.url = reverse(
            "students:student-enrollment-detail",
            kwargs={"pk": self.enrollment.pk},
        )

    def create_enrollment(self):
        return StudentEnrollment.objects.create(
            student=self.student,
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            enrollment_date=date(2026, 9, 1),
            status=StudentEnrollment.EnrollmentStatus.ENROLLED,
            enrollment_type=StudentEnrollment.EnrollmentType.NEW_ADMISSION,
            academic_track=StudentEnrollment.AcademicTrack.GENERAL,
        )

    def add_raw_score(self):
        return StudentScore.objects.create(
            student_enrollment=self.enrollment,
            academic_term=self.term,
            subject=self.subject,
            assessment_component=self.component,
            score=Decimal("7.00"),
            max_score_snapshot=Decimal("10.00"),
            weight_snapshot=Decimal("10.00"),
            status=StudentScore.ScoreSubmissionStatus.SUBMITTED,
        )

    def test_super_admin_can_delete_enrollment_when_no_computed_result_exists(self):
        score = self.add_raw_score()

        self.client.force_authenticate(user=self.super_admin)
        response = self.client.delete(self.url)

        self.assertEqual(response.status_code, 204)
        self.assertFalse(
            StudentEnrollment.objects.filter(pk=self.enrollment.pk).exists()
        )
        # Raw assessment marks are removed with the enrollment only because
        # no computed result or term report card is attached.
        self.assertFalse(StudentScore.objects.filter(pk=score.pk).exists())
        self.assertTrue(Student.objects.filter(pk=self.student.pk).exists())

    def test_super_admin_cannot_delete_enrollment_with_a_computed_subject_result(self):
        result = StudentResult.objects.create(
            student_enrollment=self.enrollment,
            academic_term=self.term,
            subject=self.subject,
        )

        self.client.force_authenticate(user=self.super_admin)
        response = self.client.delete(self.url)

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.data["code"],
            "ENROLLMENT_HAS_ACADEMIC_RESULTS",
        )
        self.assertEqual(response.data["protected_records"]["subject_results"], 1)
        self.assertTrue(
            StudentEnrollment.objects.filter(pk=self.enrollment.pk).exists()
        )
        self.assertTrue(StudentResult.objects.filter(pk=result.pk).exists())

    def test_super_admin_cannot_delete_enrollment_with_a_term_report_card(self):
        summary = StudentTermSummary.objects.create(
            student_enrollment=self.enrollment,
            academic_term=self.term,
        )

        self.client.force_authenticate(user=self.super_admin)
        response = self.client.delete(self.url)

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["protected_records"]["term_summaries"], 1)
        self.assertTrue(
            StudentEnrollment.objects.filter(pk=self.enrollment.pk).exists()
        )
        self.assertTrue(StudentTermSummary.objects.filter(pk=summary.pk).exists())

    def test_admin_cannot_delete_enrollment(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.delete(self.url)

        self.assertEqual(response.status_code, 403)
        self.assertTrue(
            StudentEnrollment.objects.filter(pk=self.enrollment.pk).exists()
        )
