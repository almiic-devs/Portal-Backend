from decimal import Decimal
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from django.core.management import call_command
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIRequestFactory

from apps.accounts.models import Role, User
from apps.academics.models import AcademicSession, AcademicTerm, Class, ClassArm, ClassSubject, Subject
from apps.staff.models import Staff, TeacherAssignment
from apps.students.models import Student, StudentEnrollment
from apps.students.permissions import get_staff_authorized_student_queryset
from .models import (
    Examination,
    AssessmentComponent,
    AssessmentCategory,
    GradingScale,
    ResultWorkflowAudit,
    ResultWorkflowStatus,
    StudentResult,
    StudentScore,
    StudentTermSummary,
)
from .permissions import IsTeacherOrExamAdmin, CanAccessResultRecord
from .serializers import (
    AssessmentComponentSerializer,
    BulkScoreEntrySerializer,
    ExaminationSerializer,
    GradingScaleSerializer,
)
from .services import (
    compute_class_term_results,
    record_bulk_student_scores,
    submit_subject_scores,
    verify_teacher_subject_authority,
    transition_class_result_workflow,
)
from .views import StudentResultViewSet, StudentScoreViewSet, StudentTermSummaryViewSet
from .filters import StudentTermSummaryFilter


class FakeRoleQuerySet:
    def __init__(self, role_names):
        self.role_names = set(role_names)

    def filter(self, name__in=None, name=None):
        if name is not None:
            return FakeRoleQuerySet(self.role_names.intersection({name}))
        if name__in is not None:
            return FakeRoleQuerySet(self.role_names.intersection(set(name__in)))
        return FakeRoleQuerySet(self.role_names)

    def exists(self):
        return bool(self.role_names)


class ExaminationPermissionTests(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()

    def make_user(self, *roles, is_superuser=False, staff_profile=True):
        user = SimpleNamespace(
            is_authenticated=True,
            is_superuser=is_superuser,
            roles=FakeRoleQuerySet(roles),
        )
        if staff_profile:
            user.staff_profile = object()
        return user

    def test_teacher_can_use_validated_actions_but_not_generic_score_crud(self):
        permission = IsTeacherOrExamAdmin()
        user = self.make_user('STAFF')

        cases = [
            ('get', 'list', True),
            ('post', 'bulk_entry', True),
            ('post', 'submit_scores', True),
            ('post', 'create', False),
            ('patch', 'partial_update', False),
            ('delete', 'destroy', False),
        ]
        for method, action, expected in cases:
            request = getattr(self.factory, method)('/api/v1/examinations/scores/', {})
            request.user = user
            view = SimpleNamespace(action=action)
            with self.subTest(method=method, action=action):
                self.assertEqual(permission.has_permission(request, view), expected)

    def test_non_admin_result_users_are_read_only(self):
        permission = CanAccessResultRecord()
        user = self.make_user('PARENT', staff_profile=False)
        get_request = self.factory.get('/api/v1/examinations/term-summaries/')
        get_request.user = user
        post_request = self.factory.post('/api/v1/examinations/term-summaries/', {})
        post_request.user = user

        self.assertTrue(permission.has_permission(get_request, None))
        self.assertFalse(permission.has_permission(post_request, None))

    def test_bulk_entry_rejects_absent_and_exempted_together(self):
        serializer = BulkScoreEntrySerializer(data={
            'academic_term': '11111111-1111-4111-8111-111111111111',
            'class_obj': '22222222-2222-4222-8222-222222222222',
            'subject': '33333333-3333-4333-8333-333333333333',
            'assessment_component': '44444444-4444-4444-8444-444444444444',
            'scores': [{
                'student_enrollment': '55555555-5555-4555-8555-555555555555',
                'is_absent': True,
                'is_exempted': True,
            }],
        })

        self.assertFalse(serializer.is_valid())
        self.assertIn('scores', serializer.errors)

    def test_bulk_entry_rejects_duplicate_student_enrollments(self):
        enrollment_id = '55555555-5555-4555-8555-555555555555'
        serializer = BulkScoreEntrySerializer(data={
            'academic_term': '11111111-1111-4111-8111-111111111111',
            'class_obj': '22222222-2222-4222-8222-222222222222',
            'subject': '33333333-3333-4333-8333-333333333333',
            'assessment_component': '44444444-4444-4444-8444-444444444444',
            'scores': [
                {'student_enrollment': enrollment_id, 'score': '8'},
                {'student_enrollment': enrollment_id, 'score': '9'},
            ],
        })

        self.assertFalse(serializer.is_valid())
        self.assertIn('scores', serializer.errors)

class SubmitSubjectScoresTests(TestCase):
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
        self.arm_a = ClassArm.objects.create(class_obj=self.class_obj, name='A')
        self.arm_b = ClassArm.objects.create(class_obj=self.class_obj, name='B')
        self.subject = Subject.objects.create(name='Mathematics', code='MTH')
        ClassSubject.objects.create(class_obj=self.class_obj, subject=self.subject, is_active=True)

        self.user = User.objects.create_user(
            login_id='STF-TEST-001',
            email='teacher@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        self.user.roles.add(staff_role)
        self.staff = Staff.objects.create(
            user=self.user,
            first_name='Test',
            last_name='Teacher',
            gender='FEMALE',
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

        self.score_a = self.create_score('STU-TEST-001', self.arm_a, 'Student A')
        self.score_b = self.create_score('STU-TEST-002', self.arm_b, 'Student B')

    def create_score(self, login_id, arm, first_name):
        student_user = User.objects.create_user(
            login_id=login_id,
            email=f'{login_id.lower()}@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        student = Student.objects.create(
            user=student_user,
            first_name=first_name,
            last_name='Learner',
            date_of_birth=date(2012, 1, 1),
            gender='FEMALE',
            admission_date=date(2026, 9, 1),
        )
        enrollment = StudentEnrollment.objects.create(
            student=student,
            academic_session=self.session,
            class_obj=self.class_obj,
            class_arm=arm,
            enrollment_date=date(2026, 9, 1),
        )
        return StudentScore.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subject=self.subject,
            assessment_component=self.component,
            score=8,
            max_score_snapshot=10,
            weight_snapshot=10,
        )

    @patch('apps.examinations.services.log_audit_event')
    def test_submission_updates_only_the_requested_class_arm(self, _log_audit_event):
        submitted_count = submit_subject_scores(
            academic_term_id=self.term.id,
            class_id=self.class_obj.id,
            subject_id=self.subject.id,
            user=self.user,
            class_arm_id=self.arm_a.id,
        )

        self.assertEqual(submitted_count, 1)
        self.score_a.refresh_from_db()
        self.score_b.refresh_from_db()
        self.assertEqual(self.score_a.status, StudentScore.ScoreSubmissionStatus.SUBMITTED)
        self.assertIsNotNone(self.score_a.submitted_at)
        self.assertEqual(self.score_b.status, StudentScore.ScoreSubmissionStatus.DRAFT)
        self.assertIsNone(self.score_b.submitted_at)
        self.assertEqual(ResultWorkflowAudit.objects.filter(class_arm=self.arm_a).count(), 1)
        self.assertEqual(ResultWorkflowAudit.objects.filter(class_arm=self.arm_b).count(), 0)

    @patch('apps.examinations.services.log_audit_event')
    def test_bulk_score_entry_batches_create_and_update(self, _log_audit_event):
        second_score = self.create_score('STU-TEST-003', self.arm_a, 'Student C')

        saved = record_bulk_student_scores({
            'academic_term': self.term.id,
            'class_obj': self.class_obj.id,
            'class_arm': self.arm_a.id,
            'subject': self.subject.id,
            'assessment_component': self.component.id,
            'scores': [
                {
                    'student_enrollment': self.score_a.student_enrollment_id,
                    'score': Decimal('9.00'),
                    'is_absent': False,
                    'is_exempted': False,
                },
                {
                    'student_enrollment': second_score.student_enrollment_id,
                    'score': Decimal('7.50'),
                    'is_absent': False,
                    'is_exempted': False,
                },
            ],
        }, self.user)

        self.assertEqual(len(saved), 2)
        self.score_a.refresh_from_db()
        second_score.refresh_from_db()
        self.assertEqual(self.score_a.score, Decimal('9.00'))
        self.assertEqual(second_score.score, Decimal('7.50'))
        self.assertEqual(
            StudentScore.objects.filter(
                student_enrollment__in=[self.score_a.student_enrollment, second_score.student_enrollment],
                academic_term=self.term,
                subject=self.subject,
                assessment_component=self.component,
            ).count(),
            2,
        )

    @patch('apps.examinations.services.log_audit_event')
    def test_score_changes_invalidate_previously_computed_class_results(self, _log_audit_event):
        result = StudentResult.objects.create(
            student_enrollment=self.score_a.student_enrollment,
            academic_term=self.term,
            subject=self.subject,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )
        summary = StudentTermSummary.objects.create(
            student_enrollment=self.score_a.student_enrollment,
            academic_term=self.term,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )

        record_bulk_student_scores({
            'academic_term': self.term.id,
            'class_obj': self.class_obj.id,
            'class_arm': self.arm_a.id,
            'subject': self.subject.id,
            'assessment_component': self.component.id,
            'scores': [{
                'student_enrollment': self.score_a.student_enrollment_id,
                'score': Decimal('9.00'),
                'is_absent': False,
                'is_exempted': False,
            }],
        }, self.user)

        result.refresh_from_db()
        summary.refresh_from_db()
        self.assertEqual(result.status, ResultWorkflowStatus.DRAFT)
        self.assertEqual(summary.status, ResultWorkflowStatus.DRAFT)

    def test_arm_assigned_teacher_cannot_omit_arm_to_access_whole_class(self):
        from rest_framework.exceptions import PermissionDenied

        with self.assertRaises(PermissionDenied):
            verify_teacher_subject_authority(
                self.user,
                self.session,
                self.class_obj,
                self.subject,
                class_arm=None,
            )

        with self.assertRaises(PermissionDenied):
            record_bulk_student_scores({
                'academic_term': self.term.id,
                'class_obj': self.class_obj.id,
                'class_arm': None,
                'subject': self.subject.id,
                'assessment_component': self.component.id,
                'scores': [{
                    'student_enrollment': self.score_b.student_enrollment_id,
                    'score': 8,
                }],
            }, self.user)

    @patch('apps.examinations.services.log_audit_event')
    def test_locked_results_block_score_submission_and_direct_score_mutation(self, _log_audit_event):
        StudentResult.objects.create(
            student_enrollment=self.score_a.student_enrollment,
            academic_term=self.term,
            subject=self.subject,
            status=ResultWorkflowStatus.PUBLISHED,
        )
        admin_user = User.objects.create_user(
            login_id='ADM-LOCK-001',
            email='admin-lock@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        admin_user.roles.add(admin_role)

        with self.assertRaises(ValidationError):
            submit_subject_scores(
                academic_term_id=self.term.id,
                class_id=self.class_obj.id,
                subject_id=self.subject.id,
                user=admin_user,
                class_arm_id=self.arm_a.id,
            )

        from apps.examinations.views import StudentScoreViewSet
        with self.assertRaises(ValidationError):
            StudentScoreViewSet._assert_score_context_editable(
                self.score_a.student_enrollment,
                self.term,
                self.subject,
            )

        self.score_a.refresh_from_db()
        self.assertEqual(self.score_a.status, StudentScore.ScoreSubmissionStatus.DRAFT)

    def test_teacher_score_queryset_does_not_cross_combine_assignments(self):
        # The teacher is assigned to (JSS 1, Mathematics) and (JSS 2, English).
        # The old independent class-ID and subject-ID filters also exposed the
        # invalid cross-pair (JSS 1, English).
        second_class = Class.objects.create(
            name='JSS 2',
            code='JSS2',
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        second_subject = Subject.objects.create(name='English', code='ENG')
        ClassSubject.objects.create(class_obj=self.class_obj, subject=second_subject, is_active=True)
        ClassSubject.objects.create(class_obj=second_class, subject=second_subject, is_active=True)
        TeacherAssignment.objects.create(
            staff=self.staff,
            academic_session=self.session,
            class_obj=second_class,
            subject=second_subject,
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
            is_active=True,
        )

        cross_component = AssessmentComponent.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            category='CA',
            name='English Test',
            code='ENG-CA1',
            maximum_score=10,
            weight_percentage=10,
        )
        cross_student_user = User.objects.create_user(
            login_id='STU-CROSS-001',
            email='cross@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        cross_student = Student.objects.create(
            user=cross_student_user,
            first_name='Cross',
            last_name='Pair',
            date_of_birth=date(2012, 1, 1),
            gender='MALE',
            admission_date=date(2026, 9, 1),
        )
        cross_enrollment = StudentEnrollment.objects.create(
            student=cross_student,
            academic_session=self.session,
            class_obj=self.class_obj,
            class_arm=self.arm_a,
            enrollment_date=date(2026, 9, 1),
        )
        cross_score = StudentScore.objects.create(
            student_enrollment=cross_enrollment,
            academic_term=self.term,
            subject=second_subject,
            assessment_component=cross_component,
            score=7,
            max_score_snapshot=10,
            weight_snapshot=10,
        )

        second_arm = ClassArm.objects.create(class_obj=second_class, name='A')
        assigned_student_user = User.objects.create_user(
            login_id='STU-ASSIGNED-001',
            email='assigned@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        assigned_student = Student.objects.create(
            user=assigned_student_user,
            first_name='Assigned',
            last_name='Learner',
            date_of_birth=date(2012, 1, 1),
            gender='FEMALE',
            admission_date=date(2026, 9, 1),
        )
        assigned_enrollment = StudentEnrollment.objects.create(
            student=assigned_student,
            academic_session=self.session,
            class_obj=second_class,
            class_arm=second_arm,
            enrollment_date=date(2026, 9, 1),
        )
        assigned_component = AssessmentComponent.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=second_class,
            category='CA',
            name='English Test',
            code='ENG-CA2',
            maximum_score=10,
            weight_percentage=10,
        )
        assigned_score = StudentScore.objects.create(
            student_enrollment=assigned_enrollment,
            academic_term=self.term,
            subject=second_subject,
            assessment_component=assigned_component,
            score=9,
            max_score_snapshot=10,
            weight_snapshot=10,
        )

        allowed_subject_result = StudentResult.objects.create(
            student_enrollment=assigned_enrollment,
            academic_term=self.term,
            subject=second_subject,
        )
        cross_subject_result = StudentResult.objects.create(
            student_enrollment=cross_enrollment,
            academic_term=self.term,
            subject=second_subject,
        )

        view = StudentScoreViewSet()
        view.request = SimpleNamespace(user=self.user)
        visible_ids = set(view.get_queryset().values_list('id', flat=True))

        self.assertIn(self.score_a.id, visible_ids)
        self.assertIn(assigned_score.id, visible_ids)
        self.assertNotIn(cross_score.id, visible_ids)

        authorized_student_ids = set(
            get_staff_authorized_student_queryset(self.user).values_list('id', flat=True)
        )
        self.assertIn(self.score_a.student_enrollment.student_id, authorized_student_ids)
        self.assertIn(assigned_enrollment.student_id, authorized_student_ids)
        self.assertNotIn(self.score_b.student_enrollment.student_id, authorized_student_ids)
        # Student profile access is class/arm-based, not subject-based: the
        # cross-subject record still belongs to the teacher's assigned arm.
        self.assertIn(cross_enrollment.student_id, authorized_student_ids)

        result_view = StudentResultViewSet()
        result_view.request = SimpleNamespace(user=self.user)
        visible_result_ids = set(result_view.get_queryset().values_list('id', flat=True))
        self.assertIn(allowed_subject_result.id, visible_result_ids)
        self.assertNotIn(cross_subject_result.id, visible_result_ids)

        result_request = APIRequestFactory().get('/api/v1/examinations/subject-results/')
        result_request.user = self.user
        result_permission = CanAccessResultRecord()
        self.assertTrue(result_permission.has_object_permission(result_request, result_view, allowed_subject_result))
        self.assertFalse(result_permission.has_object_permission(result_request, result_view, cross_subject_result))

        current_summary = StudentTermSummary.objects.create(
            student_enrollment=self.score_a.student_enrollment,
            academic_term=self.term,
        )
        next_session = AcademicSession.objects.create(
            name='2027/2028',
            start_date=date(2027, 9, 1),
            end_date=date(2028, 7, 31),
        )
        next_term = AcademicTerm.objects.create(
            session=next_session,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2027, 9, 1),
            end_date=date(2027, 12, 20),
        )
        next_student_user = User.objects.create_user(
            login_id='STU-NEXT-001',
            email='next-session@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        next_student = Student.objects.create(
            user=next_student_user,
            first_name='Next',
            last_name='Session',
            date_of_birth=date(2012, 1, 1),
            gender='FEMALE',
            admission_date=date(2027, 9, 1),
        )
        next_enrollment = StudentEnrollment.objects.create(
            student=next_student,
            academic_session=next_session,
            class_obj=self.class_obj,
            class_arm=self.arm_a,
            enrollment_date=date(2027, 9, 1),
        )
        unassigned_session_summary = StudentTermSummary.objects.create(
            student_enrollment=next_enrollment,
            academic_term=next_term,
        )
        summary_view = StudentTermSummaryViewSet()
        summary_view.request = SimpleNamespace(user=self.user)
        visible_summary_ids = set(summary_view.get_queryset().values_list('id', flat=True))
        self.assertIn(current_summary.id, visible_summary_ids)
        self.assertNotIn(unassigned_session_summary.id, visible_summary_ids)
        self.assertTrue(result_permission.has_object_permission(result_request, summary_view, current_summary))
        self.assertFalse(result_permission.has_object_permission(result_request, summary_view, unassigned_session_summary))

    @patch('apps.examinations.services.log_audit_event')
    def test_computation_creates_incomplete_results_for_subjects_without_scores(self, _log_audit_event):
        self.component.weight_percentage = 100
        self.component.save(update_fields=['weight_percentage'])
        english = Subject.objects.create(name='English Language', code='ENG-LANG')
        ClassSubject.objects.create(class_obj=self.class_obj, subject=english, is_active=True)

        StudentScore.objects.filter(pk__in=[self.score_a.pk, self.score_b.pk]).update(
            status=StudentScore.ScoreSubmissionStatus.SUBMITTED,
            submitted_at=timezone.now(),
        )
        repeating_enrollment = self.score_b.student_enrollment
        repeating_enrollment.status = StudentEnrollment.EnrollmentStatus.REPEATING
        repeating_enrollment.save(update_fields=['status'])

        admin_user = User.objects.create_user(
            login_id='ADM-TEST-001',
            email='admin-test@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        admin_user.roles.add(admin_role)

        summaries = compute_class_term_results(
            academic_term_id=self.term.id,
            class_id=self.class_obj.id,
            user=admin_user,
        )

        self.assertEqual(len(summaries), 2)
        self.assertEqual(
            StudentResult.objects.filter(
                student_enrollment__in=[self.score_a.student_enrollment, self.score_b.student_enrollment],
                academic_term=self.term,
            ).count(),
            4,
        )

        for score in (self.score_a, self.score_b):
            mathematics_result = StudentResult.objects.get(
                student_enrollment=score.student_enrollment,
                academic_term=self.term,
                subject=self.subject,
            )
            english_result = StudentResult.objects.get(
                student_enrollment=score.student_enrollment,
                academic_term=self.term,
                subject=english,
            )
            self.assertFalse(mathematics_result.is_incomplete)
            self.assertTrue(english_result.is_incomplete)

            summary = StudentTermSummary.objects.get(
                student_enrollment=score.student_enrollment,
                academic_term=self.term,
            )
            self.assertEqual(summary.subjects_offered, 2)

        # Incomplete subject results must never enter the approval workflow.
        with self.assertRaises(ValidationError) as approval_context:
            transition_class_result_workflow(
                academic_term_id=self.term.id,
                class_id=self.class_obj.id,
                target_status=ResultWorkflowStatus.APPROVED,
                user=admin_user,
            )
        self.assertIn('incomplete', str(approval_context.exception).lower())

    @patch('apps.examinations.services.log_audit_event')
    def test_computation_rejects_unsubmitted_draft_scores(self, _log_audit_event):
        self.component.weight_percentage = 100
        self.component.save(update_fields=['weight_percentage'])
        admin_user = User.objects.create_user(
            login_id='ADM-TEST-002',
            email='admin-test-2@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        admin_user.roles.add(admin_role)

        with self.assertRaises(ValidationError) as context:
            compute_class_term_results(
                academic_term_id=self.term.id,
                class_id=self.class_obj.id,
                user=admin_user,
            )

        self.assertIn('Draft score records remain', str(context.exception))
        self.assertFalse(StudentTermSummary.objects.filter(academic_term=self.term).exists())


    def test_submission_rejects_missing_component_entries_for_any_active_student(self):
        from rest_framework.exceptions import ValidationError

        second_component = AssessmentComponent.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            category='EXAMINATION',
            name='Final Examination',
            code='EXAM',
            maximum_score=70,
            weight_percentage=70,
        )
        with self.assertRaises(ValidationError) as context:
            submit_subject_scores(
                academic_term_id=self.term.id,
                class_id=self.class_obj.id,
                subject_id=self.subject.id,
                user=self.user,
                class_arm_id=self.arm_a.id,
            )

        self.assertIn('score_sheet', context.exception.detail)
        self.assertIn('missing_count', context.exception.detail)


class ExaminationConfigurationValidationTests(TestCase):
    def setUp(self):
        self.session_one = AcademicSession.objects.create(
            name='2026/2027',
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
        )
        self.session_two = AcademicSession.objects.create(
            name='2027/2028',
            start_date=date(2027, 9, 1),
            end_date=date(2028, 7, 31),
        )
        self.term_one = AcademicTerm.objects.create(
            session=self.session_one,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 12, 20),
        )
        self.class_obj = Class.objects.create(
            name='JSS 1', code='JSS1', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )

    def test_assessment_component_rejects_term_from_another_session(self):
        serializer = AssessmentComponentSerializer(data={
            'academic_session': str(self.session_two.id),
            'academic_term': str(self.term_one.id),
            'class_obj': str(self.class_obj.id),
            'category': 'CA',
            'name': 'First CA',
            'code': 'CA1',
            'maximum_score': '10.00',
            'weight_percentage': '10.00',
        })

        self.assertFalse(serializer.is_valid())
        self.assertIn('academic_term', serializer.errors)

    def test_examination_can_be_created_with_applicable_classes(self):
        second_class = Class.objects.create(
            name='JSS 2', code='JSS2', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        serializer = ExaminationSerializer(data={
            'name': 'First Term Examination',
            'examination_type': Examination.ExamType.FIRST_TERM,
            'academic_session': str(self.session_one.id),
            'academic_term': str(self.term_one.id),
            'applicable_classes': [str(self.class_obj.id), str(second_class.id)],
            'start_date': '2026-11-10',
            'end_date': '2026-11-20',
        })

        self.assertTrue(serializer.is_valid(), serializer.errors)
        examination = serializer.save()

        self.assertEqual(
            set(examination.applicable_classes.values_list('id', flat=True)),
            {self.class_obj.id, second_class.id},
        )

    def test_examination_rejects_start_date_after_end_date(self):
        serializer = ExaminationSerializer(data={
            'name': 'Invalid Date Examination',
            'examination_type': Examination.ExamType.FIRST_TERM,
            'academic_session': str(self.session_one.id),
            'academic_term': str(self.term_one.id),
            'start_date': '2026-12-10',
            'end_date': '2026-11-10',
        })

        self.assertFalse(serializer.is_valid())
        self.assertIn('end_date', serializer.errors)

    def test_grading_scale_rejects_reversed_score_range(self):
        serializer = GradingScaleSerializer(data={
            'academic_session': str(self.session_one.id),
            'education_level': Class.EducationLevel.JUNIOR_SECONDARY,
            'grade_letter': 'A',
            'min_score': '90.00',
            'max_score': '80.00',
            'grade_point': '5.00',
            'remark': 'Excellent',
        })

        self.assertFalse(serializer.is_valid())
        self.assertIn('min_score', serializer.errors)


class ExaminationSeedSafetyTests(TestCase):
    def test_examination_seed_preserves_existing_custom_weights_and_grades(self):
        session = AcademicSession.objects.create(
            name='2026/2027',
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
        )
        term = AcademicTerm.objects.create(
            session=session,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 12, 20),
        )
        custom_component = AssessmentComponent.objects.create(
            academic_session=session,
            academic_term=term,
            category=AssessmentCategory.CA,
            name='Custom First Assessment',
            code='CA1',
            maximum_score=10,
            weight_percentage=20,
        )
        custom_grade = GradingScale.objects.create(
            academic_session=None,
            education_level=None,
            grade_letter='A',
            min_score=95,
            max_score=100,
            grade_point=5,
            remark='Outstanding',
        )

        call_command('seed_examinations', session_id=str(session.id), all_terms=True, verbosity=0)

        custom_component.refresh_from_db()
        custom_grade.refresh_from_db()
        self.assertEqual(custom_component.name, 'Custom First Assessment')
        self.assertEqual(custom_component.weight_percentage, 20)
        self.assertEqual(custom_grade.min_score, 95)
        self.assertEqual(custom_grade.remark, 'Outstanding')


class StudentTermSummarySessionNameFilterTests(TestCase):
    def setUp(self):
        self.session_current = AcademicSession.objects.create(
            name='2026/2027',
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
        )
        self.term_current = AcademicTerm.objects.create(
            session=self.session_current,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 12, 20),
        )
        self.session_previous = AcademicSession.objects.create(
            name='2025/2026',
            start_date=date(2025, 9, 1),
            end_date=date(2026, 7, 31),
        )
        self.term_previous = AcademicTerm.objects.create(
            session=self.session_previous,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2025, 9, 1),
            end_date=date(2025, 12, 20),
        )
        self.class_obj = Class.objects.create(
            name='JSS 1',
            code='JSS1',
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        for index, (session, term) in enumerate((
            (self.session_current, self.term_current),
            (self.session_previous, self.term_previous),
        ), start=1):
            user = User.objects.create_user(
                login_id=f'STD-SESSION-{index}',
                email=f'student-session-{index}@example.invalid',
                password='A-Strong-Test-Password-123',
            )
            student = Student.objects.create(
                user=user,
                first_name=f'Test{index}',
                last_name='Student',
                date_of_birth=date(2010, 1, 1),
                gender=Student.GenderChoices.FEMALE,
                admission_date=date(2026, 9, 1),
            )
            enrollment = StudentEnrollment.objects.create(
                student=student,
                academic_session=session,
                academic_term=term,
                class_obj=self.class_obj,
                enrollment_date=date(2026, 9, 1),
            )
            StudentTermSummary.objects.create(
                student_enrollment=enrollment,
                academic_term=term,
                status=ResultWorkflowStatus.PUBLISHED,
            )

    def test_manual_session_name_filter_is_case_insensitive_and_exact(self):
        filtered = StudentTermSummaryFilter(
            data={'academic_session_name': '2026/2027'},
            queryset=StudentTermSummary.objects.all(),
        ).qs
        self.assertEqual(filtered.count(), 1)
        self.assertEqual(
            filtered.first().student_enrollment.academic_session.name,
            '2026/2027',
        )

    def test_blank_session_name_does_not_filter_out_results(self):
        filtered = StudentTermSummaryFilter(
            data={'academic_session_name': ''},
            queryset=StudentTermSummary.objects.all(),
        ).qs
        self.assertEqual(filtered.count(), 2)
