from datetime import date

from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from apps.accounts.models import Role, User
from apps.academics.models import AcademicSession, Class, ClassSubject, Subject
from .models import Student, StudentEnrollment


class AdminSubjectRegistrationApprovalQueueTests(TestCase):
    def setUp(self):
        self.session = AcademicSession.objects.create(
            name="2026/2027",
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
        )
        self.admin = User.objects.create_user(
            login_id="SUBJECT-APPROVAL-ADMIN",
            email="subject-approval-admin@example.invalid",
            password="A-Strong-Test-Password-123",
        )
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        self.admin.roles.add(admin_role)

        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)
        self.queue_url = reverse("students:student-enrollment-subject-approval-queue")
        self.bulk_confirm_url = reverse("students:student-enrollment-bulk-confirm-subjects")

        self.valid_class = Class.objects.create(
            name="SS1 Inherited Approval",
            code="SS1-INHERITED-APPROVAL",
            education_level=Class.EducationLevel.SENIOR_SECONDARY,
            minimum_subject_count=1,
        )
        self.required_math = Subject.objects.create(
            name="Approval Mathematics",
            code="APP-MTH",
        )
        self.optional_physics = Subject.objects.create(
            name="Approval Physics",
            code="APP-PHY",
        )
        ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.valid_class,
            subject=self.required_math,
            is_compulsory=False,
            available_tracks=["SCIENCE"],
            required_for_tracks=["SCIENCE"],
        )
        ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.valid_class,
            subject=self.optional_physics,
            is_compulsory=False,
            available_tracks=["SCIENCE"],
        )
        self.inherited_enrollment = self.create_enrollment(
            "INHERITED-VALID",
            "Inherited",
            self.valid_class,
        )

        self.choice_class = Class.objects.create(
            name="SS1 Required Choice",
            code="SS1-REQUIRED-CHOICE",
            education_level=Class.EducationLevel.SENIOR_SECONDARY,
            minimum_subject_count=1,
        )
        self.required_english = Subject.objects.create(
            name="Approval English",
            code="APP-ENG",
        )
        self.choice_french = Subject.objects.create(
            name="Approval French",
            code="APP-FRE",
        )
        ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.choice_class,
            subject=self.required_english,
            is_compulsory=False,
            available_tracks=["SCIENCE"],
            required_for_tracks=["SCIENCE"],
        )
        ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.choice_class,
            subject=self.choice_french,
            is_compulsory=False,
            available_tracks=["SCIENCE"],
            choice_group="Second Language",
            choice_group_min_select=1,
            choice_group_max_select=1,
        )
        self.incomplete_enrollment = self.create_enrollment(
            "INHERITED-INCOMPLETE",
            "Incomplete",
            self.choice_class,
        )

    def create_enrollment(self, suffix, first_name, class_obj):
        user = User.objects.create_user(
            login_id=f"SUBJECT-APPROVAL-{suffix}",
            email=f"subject-approval-{suffix.lower()}@example.invalid",
            password="A-Strong-Test-Password-123",
        )
        student = Student.objects.create(
            user=user,
            first_name=first_name,
            last_name="Approval",
            date_of_birth=date(2010, 1, 1),
            gender="FEMALE",
            admission_date=date(2026, 9, 1),
        )
        return StudentEnrollment.objects.create(
            student=student,
            academic_session=self.session,
            class_obj=class_obj,
            enrollment_date=date(2026, 9, 1),
            status=StudentEnrollment.EnrollmentStatus.ENROLLED,
            academic_track="SCIENCE",
        )

    def test_queue_includes_unsubmitted_inherited_subjects_and_full_track_curriculum(self):
        response = self.client.get(
            self.queue_url,
            {"academic_session": str(self.session.pk)},
        )

        self.assertEqual(response.status_code, 200, response.data)
        rows = {
            row["enrollment_id"]: row
            for row in response.data["results"]
        }
        inherited = rows[str(self.inherited_enrollment.pk)]

        self.assertFalse(inherited["subjects_submitted"])
        self.assertFalse(inherited["subjects_confirmed"])
        self.assertEqual(inherited["registration_source"], "SYSTEM_INHERITED")
        self.assertTrue(inherited["is_valid"])
        self.assertEqual(inherited["subjects"], ["Approval Mathematics"])

        curriculum = {
            row["name"]: row
            for row in inherited["curriculum_subjects"]
        }
        self.assertTrue(curriculum["Approval Mathematics"]["is_selected"])
        self.assertTrue(curriculum["Approval Mathematics"]["is_compulsory"])
        self.assertFalse(curriculum["Approval Physics"]["is_selected"])
        self.assertTrue(curriculum["Approval Physics"]["is_available_for_track"])

    def test_bulk_admin_confirmation_accepts_valid_inherited_subjects_without_student_submission(self):
        response = self.client.post(
            self.bulk_confirm_url,
            {"academic_session": str(self.session.pk)},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["confirmed_count"], 1)
        self.assertEqual(response.data["exception_count"], 1)

        self.inherited_enrollment.refresh_from_db()
        self.assertTrue(self.inherited_enrollment.subjects_submitted)
        self.assertTrue(self.inherited_enrollment.subjects_confirmed)
        self.assertIsNotNone(self.inherited_enrollment.subjects_submitted_at)

        self.incomplete_enrollment.refresh_from_db()
        self.assertFalse(self.incomplete_enrollment.subjects_submitted)
        self.assertFalse(self.incomplete_enrollment.subjects_confirmed)

        self.assertIn(
            "Second Language",
            " ".join(response.data["exceptions"][0]["errors"]),
        )
