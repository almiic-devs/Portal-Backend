from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.test import APIRequestFactory
from types import SimpleNamespace

from apps.accounts.models import Role, User
from apps.academics.models import AcademicSession, AcademicTerm, Class, ClassArm, ClassSubject, Subject
from apps.staff.models import Staff, TeacherAssignment
from apps.students.models import Student, StudentEnrollment
from .models import (
    AssessmentComponent,
    ResultWorkflowAudit,
    ResultWorkflowStatus,
    ScoreCorrectionRequest,
    StudentResult,
    StudentScore,
    StudentTermSummary,
)
from .services import (
    approve_score_correction_request,
    reject_score_correction_request,
    request_score_correction,
    compute_class_term_results,
    transition_class_result_workflow,
)
from .views import ResultWorkflowAuditPagination
from .permissions import IsTeachingStaff


class ScoreCorrectionWorkflowTests(TestCase):
    def setUp(self):
        self.session = AcademicSession.objects.create(
            name='2026/2027',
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
            name='JSS 1',
            code='JSS1',
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.arm = ClassArm.objects.create(class_obj=self.class_obj, name='A')
        self.subject = Subject.objects.create(name='Mathematics', code='MTH')
        ClassSubject.objects.create(class_obj=self.class_obj, subject=self.subject, is_active=True)

        self.teacher_user = User.objects.create_user(
            login_id='STF-CORR-001',
            email='teacher-correction@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        self.teacher_user.roles.add(staff_role)
        self.staff = Staff.objects.create(
            user=self.teacher_user,
            first_name='Test',
            last_name='Teacher',
            gender='FEMALE',
        )
        TeacherAssignment.objects.create(
            staff=self.staff,
            academic_session=self.session,
            class_obj=self.class_obj,
            class_arm=self.arm,
            subject=self.subject,
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
            is_active=True,
        )

        self.admin_user = User.objects.create_user(
            login_id='ADM-CORR-001',
            email='admin-correction@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        self.admin_user.roles.add(admin_role)

        self.component = AssessmentComponent.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            category='CA',
            name='First Test',
            code='CA1',
            maximum_score=10,
            weight_percentage=10,
        )
        student_user = User.objects.create_user(
            login_id='STU-CORR-001',
            email='student-correction@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        student = Student.objects.create(
            user=student_user,
            first_name='Student',
            last_name='Correction',
            date_of_birth=date(2012, 1, 1),
            gender='FEMALE',
            admission_date=date(2026, 9, 1),
        )
        self.enrollment = StudentEnrollment.objects.create(
            student=student,
            academic_session=self.session,
            class_obj=self.class_obj,
            class_arm=self.arm,
            enrollment_date=date(2026, 9, 1),
        )
        self.score = StudentScore.objects.create(
            student_enrollment=self.enrollment,
            academic_term=self.term,
            subject=self.subject,
            assessment_component=self.component,
            score=Decimal('6.00'),
            max_score_snapshot=Decimal('10.00'),
            weight_snapshot=Decimal('10.00'),
            status=StudentScore.ScoreSubmissionStatus.SUBMITTED,
            entered_by=self.teacher_user,
            last_modified_by=self.teacher_user,
            submitted_at=timezone.now(),
        )

    @patch('apps.examinations.services.log_audit_event')
    def test_staff_super_admin_can_request_correction_with_own_active_assignment(self, _audit):
        """A SUPER_ADMIN + STAFF account may act as a teacher only within its assignment."""
        super_admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.SUPER_ADMIN)
        self.teacher_user.roles.add(super_admin_role)

        # The DRF permission gate must not reject the account merely because it
        # also holds SUPER_ADMIN; it still requires STAFF and a staff profile.
        request = APIRequestFactory().post('/api/v1/examinations/score-corrections/')
        request.user = self.teacher_user
        self.assertTrue(
            IsTeachingStaff().has_permission(request, SimpleNamespace(action='create'))
        )

        # The service must then enforce the exact teaching assignment.
        correction = request_score_correction(
            student_score_id=self.score.id,
            proposed_score=Decimal('8.50'),
            proposed_is_absent=False,
            proposed_is_exempted=False,
            reason='Correcting a transcription error against the marked script.',
            user=self.teacher_user,
        )
        self.assertEqual(correction.status, ScoreCorrectionRequest.Status.PENDING)
        self.assertEqual(correction.requested_by_id, self.teacher_user.id)

    @patch('apps.examinations.services.log_audit_event')
    def test_teacher_request_snapshots_values_without_mutating_submitted_score(self, _audit):
        correction = request_score_correction(
            student_score_id=self.score.id,
            proposed_score=Decimal('8.50'),
            proposed_is_absent=False,
            proposed_is_exempted=False,
            reason='The mark was entered incorrectly from the marked script.',
            user=self.teacher_user,
        )

        self.score.refresh_from_db()
        self.assertEqual(correction.status, ScoreCorrectionRequest.Status.PENDING)
        self.assertEqual(correction.original_score, Decimal('6.00'))
        self.assertEqual(correction.proposed_score, Decimal('8.50'))
        self.assertEqual(self.score.score, Decimal('6.00'))
        self.assertEqual(self.score.status, StudentScore.ScoreSubmissionStatus.SUBMITTED)

    def test_teacher_cannot_request_correction_for_a_draft_score(self):
        self.score.status = StudentScore.ScoreSubmissionStatus.DRAFT
        self.score.save(update_fields=['status'])
        with self.assertRaises(ValidationError):
            request_score_correction(
                student_score_id=self.score.id,
                proposed_score=Decimal('8.00'),
                reason='The score needs to be corrected.',
                user=self.teacher_user,
            )

    def test_proposed_correction_cannot_exceed_the_saved_component_maximum(self):
        with self.assertRaises(ValidationError):
            request_score_correction(
                student_score_id=self.score.id,
                proposed_score=Decimal('10.01'),
                reason='The corrected score is above the saved maximum.',
                user=self.teacher_user,
            )

    @patch('apps.examinations.services.log_audit_event')
    def test_only_one_pending_correction_can_exist_for_a_score(self, _audit):
        request_score_correction(
            student_score_id=self.score.id,
            proposed_score=Decimal('8.00'),
            reason='The original score was transcribed incorrectly.',
            user=self.teacher_user,
        )
        with self.assertRaises(ValidationError):
            request_score_correction(
                student_score_id=self.score.id,
                proposed_score=Decimal('9.00'),
                reason='Another correction request.',
                user=self.teacher_user,
            )

    @patch('apps.examinations.services.log_audit_event')
    def test_approval_updates_score_and_invalidates_under_review_results(self, _audit):
        correction = request_score_correction(
            student_score_id=self.score.id,
            proposed_score=Decimal('9.00'),
            reason='The teacher omitted a mark from the marked script.',
            user=self.teacher_user,
        )
        subject_result = StudentResult.objects.create(
            student_enrollment=self.enrollment,
            academic_term=self.term,
            subject=self.subject,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )
        summary = StudentTermSummary.objects.create(
            student_enrollment=self.enrollment,
            academic_term=self.term,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )

        approved = approve_score_correction_request(correction.id, self.admin_user, 'Verified against the original script.')

        self.score.refresh_from_db()
        subject_result.refresh_from_db()
        summary.refresh_from_db()
        self.assertEqual(approved.status, ScoreCorrectionRequest.Status.APPROVED)
        self.assertEqual(self.score.score, Decimal('9.00'))
        self.assertEqual(self.score.status, StudentScore.ScoreSubmissionStatus.SUBMITTED)
        self.assertEqual(self.score.last_modified_by, self.admin_user)
        self.assertEqual(subject_result.status, ResultWorkflowStatus.DRAFT)
        self.assertEqual(summary.status, ResultWorkflowStatus.DRAFT)
        self.assertIsNotNone(approved.applied_at)

    @patch('apps.examinations.services.log_audit_event')
    def test_approval_is_blocked_until_published_class_results_are_reopened(self, _audit):
        correction = request_score_correction(
            student_score_id=self.score.id,
            proposed_score=Decimal('9.00'),
            reason='The entered score does not match the marked script.',
            user=self.teacher_user,
        )
        StudentTermSummary.objects.create(
            student_enrollment=self.enrollment,
            academic_term=self.term,
            status=ResultWorkflowStatus.PUBLISHED,
        )

        with self.assertRaises(ValidationError):
            approve_score_correction_request(correction.id, self.admin_user)

        self.score.refresh_from_db()
        correction.refresh_from_db()
        self.assertEqual(self.score.score, Decimal('6.00'))
        self.assertEqual(correction.status, ScoreCorrectionRequest.Status.PENDING)

    @patch('apps.examinations.services.log_audit_event')
    def test_rejection_does_not_change_submitted_score_and_requires_reason(self, _audit):
        correction = request_score_correction(
            student_score_id=self.score.id,
            proposed_score=Decimal('9.00'),
            reason='The submitted mark needs correction.',
            user=self.teacher_user,
        )
        with self.assertRaises(ValidationError):
            reject_score_correction_request(correction.id, self.admin_user, '')

        rejected = reject_score_correction_request(correction.id, self.admin_user, 'The source script confirms the original mark.')
        self.score.refresh_from_db()
        self.assertEqual(rejected.status, ScoreCorrectionRequest.Status.REJECTED)
        self.assertEqual(self.score.score, Decimal('6.00'))

    def test_unassigned_staff_cannot_request_a_score_correction(self):
        other_user = User.objects.create_user(
            login_id='STF-CORR-002',
            email='other-teacher@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        other_user.roles.add(staff_role)
        Staff.objects.create(
            user=other_user,
            first_name='Other',
            last_name='Teacher',
            gender='MALE',
        )
        with self.assertRaises(PermissionDenied):
            request_score_correction(
                student_score_id=self.score.id,
                proposed_score=Decimal('8.00'),
                reason='Trying to alter an unassigned subject score.',
                user=other_user,
            )

    @patch('apps.examinations.services.log_audit_event')
    def test_pending_correction_blocks_result_computation(self, _audit):
        request_score_correction(
            student_score_id=self.score.id,
            proposed_score=Decimal('8.00'),
            reason='The mark needs to be corrected before computation.',
            user=self.teacher_user,
        )
        with self.assertRaises(ValidationError):
            compute_class_term_results(
                academic_term_id=self.term.id,
                class_id=self.class_obj.id,
                user=self.admin_user,
                class_arm_id=self.arm.id,
            )

    @patch('apps.examinations.services.log_audit_event')
    def test_pending_correction_blocks_result_approval(self, _audit):
        request_score_correction(
            student_score_id=self.score.id,
            proposed_score=Decimal('8.00'),
            reason='The submitted mark needs administrator review.',
            user=self.teacher_user,
        )
        StudentTermSummary.objects.create(
            student_enrollment=self.enrollment,
            academic_term=self.term,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )
        with self.assertRaises(ValidationError):
            transition_class_result_workflow(
                academic_term_id=self.term.id,
                class_id=self.class_obj.id,
                target_status=ResultWorkflowStatus.APPROVED,
                user=self.admin_user,
                class_arm_id=self.arm.id,
            )

    def test_workflow_audit_pagination_is_fixed_at_15_records(self):
        for index in range(16):
            ResultWorkflowAudit.objects.create(
                academic_session=self.session,
                academic_term=self.term,
                class_obj=self.class_obj,
                class_arm=self.arm,
                subject=self.subject,
                previous_status=ResultWorkflowStatus.DRAFT,
                new_status=ResultWorkflowStatus.SCORES_SUBMITTED,
                performed_by=self.admin_user,
            )
        factory = APIRequestFactory()
        first_request = factory.get('/api/v1/examinations/audits/', {'page': 1, 'page_size': 100})
        second_request = factory.get('/api/v1/examinations/audits/', {'page': 2, 'page_size': 100})
        first_page = ResultWorkflowAuditPagination().paginate_queryset(ResultWorkflowAudit.objects.all(), first_request)
        second_page = ResultWorkflowAuditPagination().paginate_queryset(ResultWorkflowAudit.objects.all(), second_request)
        self.assertEqual(len(first_page), 15)
        self.assertEqual(len(second_page), 1)
