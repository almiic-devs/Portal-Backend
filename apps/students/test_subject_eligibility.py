from datetime import date

from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from apps.accounts.models import Role, User
from apps.academics.models import AcademicSession, Class, ClassSubject, Subject
from .models import Student, StudentEnrollment


class EnrollmentSubjectEligibilityAPITests(TestCase):
    def setUp(self):
        self.session = AcademicSession.objects.create(
            name="2026/2027",
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
        )
        self.class_obj = Class.objects.create(
            name="SS1",
            code="SS1-ELIGIBILITY",
            education_level=Class.EducationLevel.SENIOR_SECONDARY,
            minimum_subject_count=1,
        )

        self.math = Subject.objects.create(name="Eligibility Mathematics", code="EL-MTH")
        self.physics = Subject.objects.create(name="Eligibility Physics", code="EL-PHY")
        self.economics = Subject.objects.create(name="Eligibility Economics", code="EL-ECO")
        self.inactive_catalogue_subject = Subject.objects.create(
            name="Inactive Catalogue Subject",
            code="EL-INACTIVE-CAT",
            is_active=False,
        )
        self.inactive_offering_subject = Subject.objects.create(
            name="Inactive Class Offering",
            code="EL-INACTIVE-OFFER",
        )

        ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.class_obj,
            subject=self.math,
            is_compulsory=False,
            available_tracks=["SCIENCE"],
            required_for_tracks=["SCIENCE"],
        )
        ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.class_obj,
            subject=self.physics,
            is_compulsory=False,
            available_tracks=["SCIENCE"],
        )
        ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.class_obj,
            subject=self.economics,
            is_compulsory=False,
            available_tracks=["ARTS"],
        )
        ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.class_obj,
            subject=self.inactive_catalogue_subject,
            is_compulsory=False,
        )
        ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.class_obj,
            subject=self.inactive_offering_subject,
            is_compulsory=False,
            is_active=False,
        )

        self.user = User.objects.create_user(
            login_id="SUBJECT-ELIGIBILITY-STUDENT",
            email="subject-eligibility-student@example.invalid",
            password="A-Strong-Test-Password-123",
        )
        student_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STUDENT)
        self.user.roles.add(student_role)
        self.student = Student.objects.create(
            user=self.user,
            first_name="Eligibility",
            last_name="Student",
            date_of_birth=date(2010, 1, 1),
            gender="FEMALE",
            admission_date=date(2026, 9, 1),
        )
        self.enrollment = StudentEnrollment.objects.create(
            student=self.student,
            academic_session=self.session,
            class_obj=self.class_obj,
            enrollment_date=date(2026, 9, 1),
            status=StudentEnrollment.EnrollmentStatus.ENROLLED,
            academic_track=StudentEnrollment.AcademicTrack.SCIENCE,
        )
        self.url = reverse(
            "students:student-enrollment-subjects",
            kwargs={"pk": self.enrollment.pk},
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def test_student_sees_all_class_offerings_with_track_and_activity_reasons(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200, response.data)
        rows = {row["subject_id"]: row for row in response.data["subjects"]}

        # Science offerings remain selectable and compulsory rules remain clear.
        math = rows[str(self.math.pk)]
        self.assertTrue(math["is_available_for_track"])
        self.assertTrue(math["is_compulsory"])
        self.assertTrue(math["is_active"])
        self.assertTrue(math["is_selected"])

        # An Arts-only offering is visible to a Science student, but explicitly unavailable.
        economics = rows[str(self.economics.pk)]
        self.assertFalse(economics["is_available_for_track"])
        self.assertFalse(economics["is_compulsory"])
        self.assertEqual(economics["available_tracks"], ["ARTS"])
        self.assertTrue(economics["is_active"])

        # Global catalogue inactivity and class-offering inactivity are distinguishable.
        inactive_catalogue = rows[str(self.inactive_catalogue_subject.pk)]
        self.assertFalse(inactive_catalogue["is_active"])
        self.assertTrue(inactive_catalogue["is_class_subject_active"])
        self.assertFalse(inactive_catalogue["is_subject_active"])

        inactive_offering = rows[str(self.inactive_offering_subject.pk)]
        self.assertFalse(inactive_offering["is_active"])
        self.assertFalse(inactive_offering["is_class_subject_active"])
        self.assertTrue(inactive_offering["is_subject_active"])

    def test_student_cannot_save_a_subject_unavailable_to_their_track(self):
        response = self.client.put(
            self.url,
            {
                "subject_ids": [
                    str(self.math.pk),
                    str(self.economics.pk),
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("subject_ids", response.data)
        self.assertTrue(
            self.enrollment.subject_registrations.filter(
                class_subject__subject=self.math,
            ).exists()
        )
        self.assertFalse(
            self.enrollment.subject_registrations.filter(
                class_subject__subject=self.economics,
            ).exists()
        )
