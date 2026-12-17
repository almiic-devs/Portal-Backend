from datetime import date
from decimal import Decimal

from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate
from django.test import TestCase, override_settings

from apps.accounts.models import Role, User
from apps.academics.models import (
    AcademicSession, AcademicTerm, Class, ClassArm, ClassSubject, Subject,
    TermSubjectOffering, TermStudentRegistration, TermStudentSubject,
)
from apps.staff.models import Staff, TeacherAssignment
from apps.students.models import Student, StudentEnrollment, StudentEnrollmentSubject
from .models import AssessmentCategory, AssessmentComponent, GradingScale, StudentScore
from .subject_performance_views import SubjectPerformanceAnalyticsView


class SubjectPerformanceAnalyticsTests(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.session = AcademicSession.objects.create(
            name="2026/2027",
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
        )
        self.term = AcademicTerm.objects.create(
            session=self.session,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 12, 20),
        )
        self.class_obj = Class.objects.create(
            name="JSS 1",
            code="JSS1",
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.arm_a = ClassArm.objects.create(class_obj=self.class_obj, name="A")
        self.arm_b = ClassArm.objects.create(class_obj=self.class_obj, name="B")
        self.subject = Subject.objects.create(name="Mathematics", code="MTH")
        self.class_subject = ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.class_obj,
            subject=self.subject,
            is_compulsory=True,
            is_active=True,
        )

        self.teacher_user = User.objects.create_user(
            login_id="STF-ANALYTICS-001",
            email="analytics-teacher@example.invalid",
            password="Strong-Test-Password-123!",
        )
        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        self.teacher_user.roles.add(staff_role)
        self.staff = Staff.objects.create(
            user=self.teacher_user,
            first_name="Analytics",
            last_name="Teacher",
            gender="FEMALE",
        )
        TeacherAssignment.objects.create(
            staff=self.staff,
            academic_session=self.session,
            class_obj=self.class_obj,
            class_arm=self.arm_a,
            subject=self.subject,
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
            is_active=True,
        )

        self.ca = AssessmentComponent.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            category=AssessmentCategory.CA,
            name="Continuous Assessment",
            code="CA",
            maximum_score=40,
            weight_percentage=40,
        )
        self.exam = AssessmentComponent.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            category=AssessmentCategory.EXAMINATION,
            name="Final Examination",
            code="EXAM",
            maximum_score=60,
            weight_percentage=60,
        )
        GradingScale.objects.create(
            academic_session=self.session,
            education_level=self.class_obj.education_level,
            grade_letter="A",
            min_score=70,
            max_score=100,
            grade_point=5,
            remark="Excellent",
            is_active=True,
        )
        GradingScale.objects.create(
            academic_session=self.session,
            education_level=self.class_obj.education_level,
            grade_letter="B",
            min_score=40,
            max_score=69.99,
            grade_point=4,
            remark="Pass",
            is_active=True,
        )
        GradingScale.objects.create(
            academic_session=self.session,
            education_level=self.class_obj.education_level,
            grade_letter="F",
            min_score=0,
            max_score=39.99,
            grade_point=0,
            remark="Fail",
            is_active=True,
        )

        self.student_a = self.make_student("STU-ANALYTICS-A", "Amina", self.arm_a)
        self.student_b = self.make_student("STU-ANALYTICS-B", "Bola", self.arm_a)
        self.student_other_arm = self.make_student("STU-ANALYTICS-C", "Chidi", self.arm_b)

        self.add_score(self.student_a, self.ca, 32, 40, 40)
        self.add_score(self.student_a, self.exam, 48, 60, 60)
        self.add_score(self.student_b, self.ca, 12, 40, 40)
        self.add_score(self.student_b, self.exam, 18, 60, 60)
        self.add_score(self.student_other_arm, self.ca, 40, 40, 40)
        self.add_score(self.student_other_arm, self.exam, 60, 60, 60)

    def make_student(self, login_id, first_name, arm):
        user = User.objects.create_user(
            login_id=login_id,
            email=f"{login_id.lower()}@example.invalid",
            password="Strong-Test-Password-123!",
        )
        student = Student.objects.create(
            user=user,
            first_name=first_name,
            last_name="Learner",
            date_of_birth=date(2012, 1, 1),
            gender="FEMALE",
            admission_date=date(2026, 9, 1),
        )
        enrollment = StudentEnrollment.objects.create(
            student=student,
            academic_session=self.session,
            class_obj=self.class_obj,
            class_arm=arm,
            enrollment_date=date(2026, 9, 1),
        )
        StudentEnrollment.objects.filter(pk=enrollment.pk).update(
            subjects_submitted=True,
            subjects_confirmed=True,
        )
        StudentEnrollmentSubject.objects.get_or_create(
            student_enrollment=enrollment,
            class_subject=self.class_subject,
        )
        enrollment.refresh_from_db()
        return enrollment

    def add_score(self, enrollment, component, score, maximum, weight, *, status_value="SUBMITTED"):
        return StudentScore.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subject=self.subject,
            assessment_component=component,
            score=Decimal(str(score)),
            max_score_snapshot=Decimal(str(maximum)),
            weight_snapshot=Decimal(str(weight)),
            status=status_value,
            submitted_at=timezone.now() if status_value == "SUBMITTED" else None,
        )

    def request_gradebook(self, *, arm=None, user=None):
        params = {
            "academic_term": str(self.term.id),
            "class_obj": str(self.class_obj.id),
            "subject": str(self.subject.id),
        }
        if arm is not None:
            params["class_arm"] = str(arm.id)
        request = self.factory.get("/api/v1/examinations/scores/subject-gradebook/", params)
        force_authenticate(request, user=user or self.teacher_user)
        return SubjectPerformanceAnalyticsView.as_view()(request)

    def test_gradebook_aggregates_only_assigned_arm_and_uses_official_policy(self):
        response = self.request_gradebook(arm=self.arm_a)
        self.assertEqual(response.status_code, 200)
        data = response.data["data"]

        self.assertEqual(data["summary"]["registered_students"], 2)
        self.assertEqual(data["summary"]["complete_students"], 2)
        self.assertEqual(data["summary"]["pass_count"], 1)
        self.assertEqual(data["summary"]["fail_count"], 1)
        self.assertEqual(data["summary"]["average_score"], "55.00")
        self.assertEqual(data["summary"]["pass_rate_percentage"], "50.00")
        self.assertEqual(
            {row["admission_number"] for row in data["students"]},
            {"STU-ANALYTICS-A", "STU-ANALYTICS-B"},
        )
        self.assertTrue(data["workflow"]["is_fully_submitted"])
        self.assertEqual(data["workflow"]["stage"], "SUBMITTED")

    def test_term_gradebook_uses_confirmed_term_registration_without_legacy_flags(self):
        offering = TermSubjectOffering.objects.create(
            academic_term=self.term, class_obj=self.class_obj, subject=self.subject,
            is_assessed=True, is_compulsory=True,
        )
        for enrollment in (self.student_a, self.student_b):
            StudentEnrollment.objects.filter(pk=enrollment.pk).update(
                subjects_submitted=False, subjects_confirmed=False,
            )
            registration = TermStudentRegistration.objects.create(
                academic_term=self.term,
                student_enrollment=enrollment,
                academic_track=enrollment.academic_track,
                status=TermStudentRegistration.Status.CONFIRMED,
            )
            TermStudentSubject.objects.create(
                registration=registration, offering=offering,
                is_compulsory_snapshot=True,
            )

        scope = f'{self.term.pk}:{self.class_obj.pk}'
        with override_settings(DEBUG=True, TERM_SUBJECT_SCORE_ENTRY_SCOPES=[scope]):
            response = self.request_gradebook(arm=self.arm_a)

        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertEqual(data["summary"]["registered_students"], 2)
        self.assertEqual(data["summary"]["complete_students"], 2)
        self.assertEqual(
            {row["admission_number"] for row in data["students"]},
            {"STU-ANALYTICS-A", "STU-ANALYTICS-B"},
        )
        self.assertEqual(data["workflow"]["unconfirmed_enrollments"], 0)

    def test_teacher_cannot_request_another_arm(self):
        response = self.request_gradebook(arm=self.arm_b)
        self.assertEqual(response.status_code, 403)

    def test_incomplete_student_is_excluded_from_average_and_pass_rate(self):
        self.exam_score = StudentScore.objects.get(
            student_enrollment=self.student_b,
            assessment_component=self.exam,
        )
        self.exam_score.status = StudentScore.ScoreSubmissionStatus.DRAFT
        self.exam_score.submitted_at = None
        self.exam_score.save(update_fields=["status", "submitted_at", "updated_at"])

        response = self.request_gradebook(arm=self.arm_a)
        self.assertEqual(response.status_code, 200)
        data = response.data["data"]

        self.assertEqual(data["summary"]["complete_students"], 1)
        self.assertEqual(data["summary"]["incomplete_students"], 1)
        self.assertEqual(data["summary"]["average_score"], "80.00")
        self.assertEqual(data["summary"]["pass_rate_percentage"], "100.00")
        self.assertFalse(data["workflow"]["is_fully_submitted"])
        incomplete = next(row for row in data["students"] if row["admission_number"] == "STU-ANALYTICS-B")
        self.assertIsNone(incomplete["total_score"])
        self.assertEqual(incomplete["status"], "INCOMPLETE")
