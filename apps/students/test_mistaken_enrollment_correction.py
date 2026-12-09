from datetime import date
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from apps.accounts.models import Role, User
from apps.audit.models import AuditLog
from apps.academics.models import AcademicSession, AcademicTerm, Class, ClassArm, Subject
from apps.examinations.models import (
    AssessmentCategory,
    AssessmentComponent,
    ResultWorkflowAudit,
    ResultWorkflowStatus,
    ScoreCorrectionRequest,
    StudentResult,
    StudentScore,
    StudentTermSummary,
)
from apps.students.models import Student, StudentEnrollment


class MistakenEnrollmentCorrectionTests(TestCase):
    def setUp(self):
        super_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.SUPER_ADMIN)
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)

        self.super_admin = User.objects.create_user(
            login_id="SUPER-MISTAKE-CORRECTION",
            email="super-mistake-correction@example.invalid",
            password="Test-Password-123!",
        )
        self.super_admin.roles.add(super_role)

        self.admin = User.objects.create_user(
            login_id="ADMIN-MISTAKE-CORRECTION",
            email="admin-mistake-correction@example.invalid",
            password="Test-Password-123!",
        )
        self.admin.roles.add(admin_role)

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
            code="JSS1-MISTAKE-CORRECTION",
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.arm_a = ClassArm.objects.create(
            class_obj=self.class_obj,
            name="A",
            code="A",
            capacity=35,
        )
        self.arm_b = ClassArm.objects.create(
            class_obj=self.class_obj,
            name="B",
            code="B",
            capacity=35,
        )
        self.subject = Subject.objects.create(
            name="Correction Test Mathematics",
            code="CORR-MTH",
        )
        self.component = AssessmentComponent.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            category=AssessmentCategory.CA,
            name="Continuous Assessment",
            code="CA1",
            maximum_score=Decimal("10.00"),
            weight_percentage=Decimal("10.00"),
        )
        self.client = APIClient()
        self.reason = "Student was mistakenly enrolled in the wrong class arm."

    def create_student_enrollment(self, suffix, arm):
        user = User.objects.create_user(
            login_id=f"STU-MISTAKE-{suffix}",
            email=f"student-mistake-{suffix}@example.invalid",
            password="Test-Password-123!",
        )
        student = Student.objects.create(
            user=user,
            first_name=f"Student{suffix}",
            last_name="Correction",
            date_of_birth=date(2011, 1, 1),
            gender=Student.GenderChoices.FEMALE,
            admission_date=date(2026, 9, 1),
        )
        enrollment = StudentEnrollment.objects.create(
            student=student,
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            class_arm=arm,
            enrollment_date=date(2026, 9, 1),
            status=StudentEnrollment.EnrollmentStatus.ENROLLED,
            enrollment_type=StudentEnrollment.EnrollmentType.NEW_ADMISSION,
            academic_track=StudentEnrollment.AcademicTrack.GENERAL,
        )
        return student, enrollment

    def add_computed_records(self, enrollment, score, *, arm_position=None, class_position=None):
        result = StudentResult.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subject=self.subject,
            total_score=Decimal(str(score)),
            ca_total=Decimal(str(score)),
            grade="A",
            grade_point=Decimal("5.00"),
            subject_position=arm_position or class_position,
            class_highest=Decimal("90.00"),
            class_lowest=Decimal("70.00"),
            class_average=Decimal("80.00"),
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )
        summary = StudentTermSummary.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subjects_offered=1,
            subjects_passed=1,
            total_score=Decimal(str(score)),
            average_score=Decimal(str(score)),
            gpa=Decimal("5.00"),
            class_position=class_position,
            arm_position=arm_position,
            total_students_in_class=3,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )
        return result, summary

    def add_score(self, enrollment):
        return StudentScore.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subject=self.subject,
            assessment_component=self.component,
            score=Decimal("8.00"),
            max_score_snapshot=Decimal("10.00"),
            weight_snapshot=Decimal("10.00"),
            status=StudentScore.ScoreSubmissionStatus.SUBMITTED,
        )

    def correction_url(self, enrollment):
        return reverse(
            "students:student-enrollment-correct-mistaken",
            kwargs={"pk": enrollment.pk},
        )

    def create_computation_audit(self, class_arm):
        return ResultWorkflowAudit.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            class_arm=class_arm,
            previous_status=ResultWorkflowStatus.SCORES_SUBMITTED,
            new_status=ResultWorkflowStatus.UNDER_REVIEW,
            performed_by=self.super_admin,
            reason="Computed results for test cohort.",
        )

    def test_super_admin_corrects_under_review_arm_enrollment_and_recalculates_remaining_students(self):
        target_student, target = self.create_student_enrollment("TARGET", self.arm_a)
        _, peer_one = self.create_student_enrollment("PEER1", self.arm_a)
        _, peer_two = self.create_student_enrollment("PEER2", self.arm_a)
        _, other_arm = self.create_student_enrollment("OTHERARM", self.arm_b)

        target_result, target_summary = self.add_computed_records(target, 70, arm_position=3)
        peer_one_result, peer_one_summary = self.add_computed_records(peer_one, 90, arm_position=1)
        peer_two_result, peer_two_summary = self.add_computed_records(peer_two, 80, arm_position=2)
        other_result, other_summary = self.add_computed_records(other_arm, 75, arm_position=1)
        target_score = self.add_score(target)
        self.create_computation_audit(self.arm_a)

        self.client.force_authenticate(user=self.super_admin)
        response = self.client.post(
            self.correction_url(target),
            {"reason": self.reason},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(StudentEnrollment.objects.filter(pk=target.pk).exists())
        self.assertTrue(Student.objects.filter(pk=target_student.pk).exists())
        self.assertFalse(StudentResult.objects.filter(pk=target_result.pk).exists())
        self.assertFalse(StudentTermSummary.objects.filter(pk=target_summary.pk).exists())
        self.assertFalse(StudentScore.objects.filter(pk=target_score.pk).exists())

        peer_one_result.refresh_from_db()
        peer_two_result.refresh_from_db()
        peer_one_summary.refresh_from_db()
        peer_two_summary.refresh_from_db()
        other_result.refresh_from_db()
        other_summary.refresh_from_db()

        self.assertEqual(peer_one_result.class_highest, Decimal("90.00"))
        self.assertEqual(peer_one_result.class_lowest, Decimal("80.00"))
        self.assertEqual(peer_one_result.class_average, Decimal("85.00"))
        self.assertEqual(peer_one_result.subject_position, 1)
        self.assertEqual(peer_two_result.subject_position, 2)
        self.assertEqual(peer_one_summary.total_students_in_class, 2)
        self.assertEqual(peer_one_summary.arm_position, 1)
        self.assertEqual(peer_two_summary.arm_position, 2)

        # The separate arm was not included in this arm-scoped recalculation.
        self.assertEqual(other_result.class_average, Decimal("80.00"))
        self.assertEqual(other_summary.total_students_in_class, 3)

        self.assertTrue(
            AuditLog.objects.filter(
                action="DELETE",
                category="STUDENTS",
                metadata__correction_type="MISTAKEN_ENROLLMENT",
                metadata__correction_reason=self.reason,
            ).exists()
        )

    def test_class_wide_computation_recalculates_class_positions(self):
        _, target = self.create_student_enrollment("CW-TARGET", self.arm_a)
        _, peer_one = self.create_student_enrollment("CW-PEER1", self.arm_a)
        _, peer_two = self.create_student_enrollment("CW-PEER2", self.arm_b)
        target_result, _ = self.add_computed_records(target, 60, class_position=3)
        peer_one_result, peer_one_summary = self.add_computed_records(peer_one, 90, class_position=1)
        peer_two_result, peer_two_summary = self.add_computed_records(peer_two, 80, class_position=2)
        self.create_computation_audit(None)

        self.client.force_authenticate(user=self.super_admin)
        response = self.client.post(
            self.correction_url(target),
            {"reason": self.reason},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        peer_one_result.refresh_from_db()
        peer_two_result.refresh_from_db()
        peer_one_summary.refresh_from_db()
        peer_two_summary.refresh_from_db()
        self.assertEqual(peer_one_result.class_average, Decimal("85.00"))
        self.assertEqual(peer_two_result.subject_position, 2)
        self.assertEqual(peer_one_summary.class_position, 1)
        self.assertEqual(peer_two_summary.class_position, 2)
        self.assertEqual(peer_one_summary.total_students_in_class, 2)

    def test_admin_cannot_correct_mistaken_enrollment(self):
        _, enrollment = self.create_student_enrollment("ADMIN-BLOCK", self.arm_a)
        self.client.force_authenticate(user=self.admin)
        response = self.client.post(
            self.correction_url(enrollment),
            {"reason": self.reason},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertTrue(StudentEnrollment.objects.filter(pk=enrollment.pk).exists())

    def test_reason_is_required(self):
        _, enrollment = self.create_student_enrollment("NO-REASON", self.arm_a)
        self.client.force_authenticate(user=self.super_admin)
        response = self.client.post(self.correction_url(enrollment), {}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertTrue(StudentEnrollment.objects.filter(pk=enrollment.pk).exists())

    def test_approved_target_result_is_protected(self):
        _, enrollment = self.create_student_enrollment("APPROVED", self.arm_a)
        result, _ = self.add_computed_records(enrollment, 70, arm_position=1)
        result.status = ResultWorkflowStatus.APPROVED
        result.save(update_fields=["status"])
        self.client.force_authenticate(user=self.super_admin)
        response = self.client.post(
            self.correction_url(enrollment),
            {"reason": self.reason},
            format="json",
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["code"], "ENROLLMENT_RESULTS_NOT_UNDER_REVIEW")
        self.assertTrue(StudentEnrollment.objects.filter(pk=enrollment.pk).exists())

    def test_approved_result_in_same_cohort_blocks_recalculation(self):
        _, target = self.create_student_enrollment("COHORT-TARGET", self.arm_a)
        _, peer = self.create_student_enrollment("COHORT-PEER", self.arm_a)
        self.add_computed_records(target, 70, arm_position=2)
        peer_result, _ = self.add_computed_records(peer, 90, arm_position=1)
        peer_result.status = ResultWorkflowStatus.APPROVED
        peer_result.save(update_fields=["status"])
        self.create_computation_audit(self.arm_a)

        self.client.force_authenticate(user=self.super_admin)
        response = self.client.post(
            self.correction_url(target),
            {"reason": self.reason},
            format="json",
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["code"], "RESULT_COHORT_NOT_UNDER_REVIEW")
        self.assertTrue(StudentEnrollment.objects.filter(pk=target.pk).exists())

    def test_score_correction_audit_blocks_deletion_and_is_preserved(self):
        _, enrollment = self.create_student_enrollment("CORRECTION-REQUEST", self.arm_a)
        score = self.add_score(enrollment)
        correction = ScoreCorrectionRequest.objects.create(
            student_score=score,
            original_score=Decimal("8.00"),
            proposed_score=Decimal("9.00"),
            reason="Teacher requested correction.",
        )

        self.client.force_authenticate(user=self.super_admin)
        response = self.client.post(
            self.correction_url(enrollment),
            {"reason": self.reason},
            format="json",
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["code"], "ENROLLMENT_HAS_SCORE_CORRECTION_AUDIT")
        self.assertTrue(StudentEnrollment.objects.filter(pk=enrollment.pk).exists())
        self.assertTrue(ScoreCorrectionRequest.objects.filter(pk=correction.pk).exists())

    def test_uncomputed_enrollment_can_be_removed_and_raw_scores_are_cleaned_up(self):
        _, enrollment = self.create_student_enrollment("RAW-ONLY", self.arm_a)
        score = self.add_score(enrollment)

        self.client.force_authenticate(user=self.super_admin)
        response = self.client.post(
            self.correction_url(enrollment),
            {"reason": self.reason},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(StudentEnrollment.objects.filter(pk=enrollment.pk).exists())
        self.assertFalse(StudentScore.objects.filter(pk=score.pk).exists())
