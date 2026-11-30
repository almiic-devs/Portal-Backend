from decimal import Decimal
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from django.core.management import call_command
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIRequestFactory, APIClient

from apps.accounts.models import Role, User
from apps.academics.models import AcademicSession, AcademicTerm, Class, ClassArm, ClassSubject, Subject
from apps.staff.models import Staff, TeacherAssignment
from apps.students.models import Student, StudentEnrollment, StudentEnrollmentSubject, StudentGuardian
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
from apps.students.services import update_enrollment_subject_selection, submit_enrollment_subject_selection
from .views import StudentResultViewSet, StudentScoreViewSet, StudentTermSummaryViewSet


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
        english_link = ClassSubject.objects.create(class_obj=self.class_obj, subject=english, is_active=True)
        for enrollment in (self.score_a.student_enrollment, self.score_b.student_enrollment):
            StudentEnrollmentSubject.objects.create(
                student_enrollment=enrollment,
                class_subject=english_link,
            )
            enrollment.subjects_confirmed = True
            enrollment.save(update_fields=['subjects_confirmed', 'updated_at'])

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


class StudentSpecificSubjectComputationTests(TestCase):
    def setUp(self):
        self.session = AcademicSession.objects.create(
            name='2026/2027 SUBJECTS',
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
            name='SSS 2 COMBINED',
            code='SSS2-COMB',
            education_level=Class.EducationLevel.SENIOR_SECONDARY,
        )
        self.subjects = {
            'english': Subject.objects.create(name='English Language', code='ENG-SUB'),
            'mathematics': Subject.objects.create(name='Mathematics', code='MTH-SUB'),
            'chemistry': Subject.objects.create(name='Chemistry', code='CHE-SUB'),
            'physics': Subject.objects.create(name='Physics', code='PHY-SUB'),
            'economics': Subject.objects.create(name='Economics', code='ECO-SUB'),
            'marketing': Subject.objects.create(name='Marketing', code='MKT-SUB'),
        }
        self.links = {}
        for key in ('english', 'mathematics'):
            self.links[key] = ClassSubject.objects.create(
                class_obj=self.class_obj, subject=self.subjects[key], is_compulsory=True
            )
        self.links['chemistry'] = ClassSubject.objects.create(
            class_obj=self.class_obj, subject=self.subjects['chemistry'], is_compulsory=False,
            required_for_tracks=['SCIENCE'],
        )
        self.links['physics'] = ClassSubject.objects.create(
            class_obj=self.class_obj, subject=self.subjects['physics'], is_compulsory=False,
            required_for_tracks=['SCIENCE'],
        )
        self.links['economics'] = ClassSubject.objects.create(
            class_obj=self.class_obj, subject=self.subjects['economics'],
            is_compulsory=False, choice_group='Business option',
        )
        self.links['marketing'] = ClassSubject.objects.create(
            class_obj=self.class_obj, subject=self.subjects['marketing'],
            is_compulsory=False, choice_group='Business option',
        )
        self.component = AssessmentComponent.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            category=AssessmentCategory.EXAMINATION,
            name='Final Examination',
            code='FINAL',
            maximum_score=100,
            weight_percentage=100,
        )
        self.admin = User.objects.create_user(
            login_id='ADM-SUBJECT-001',
            email='admin-subjects@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        self.admin.roles.add(admin_role)

    def create_enrollment(self, login_id, first_name, academic_track='GENERAL'):
        user = User.objects.create_user(
            login_id=login_id,
            email=f'{login_id.lower()}@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        student = Student.objects.create(
            user=user,
            first_name=first_name,
            last_name='Learner',
            date_of_birth=date(2009, 1, 1),
            gender='FEMALE',
            admission_date=date(2026, 9, 1),
        )
        return StudentEnrollment.objects.create(
            student=student,
            academic_session=self.session,
            class_obj=self.class_obj,
            enrollment_date=date(2026, 9, 1),
            academic_track=academic_track,
        )

    def register_subjects(self, enrollment, subject_keys):
        update_enrollment_subject_selection(
            enrollment,
            [self.subjects[key].id for key in subject_keys],
            admin_user=self.admin,
        )

    def create_submitted_scores(self, enrollment, subject_keys):
        for key in subject_keys:
            StudentScore.objects.create(
                student_enrollment=enrollment,
                academic_term=self.term,
                subject=self.subjects[key],
                assessment_component=self.component,
                score=80,
                max_score_snapshot=100,
                weight_snapshot=100,
                status=StudentScore.ScoreSubmissionStatus.SUBMITTED,
                submitted_at=timezone.now(),
                entered_by=self.admin,
                last_modified_by=self.admin,
            )

    def test_elective_choice_group_rejects_multiple_selected_alternatives(self):
        arts = self.create_enrollment('STU-ART-GROUP-001', 'Arts Group')
        with self.assertRaises(ValidationError) as context:
            self.register_subjects(
                arts,
                ['english', 'mathematics', 'economics', 'marketing'],
            )
        self.assertIn('at most one', str(context.exception).lower())

    def test_independent_science_electives_can_be_selected_together(self):
        science = self.create_enrollment('STU-SCI-INDEPENDENT-001', 'Science Independent', 'SCIENCE')
        self.register_subjects(science, ['english', 'mathematics', 'chemistry', 'physics', 'economics'])
        selected = set(science.subject_registrations.values_list('class_subject__subject_id', flat=True))
        self.assertIn(self.subjects['chemistry'].id, selected)
        self.assertIn(self.subjects['physics'].id, selected)

    def test_track_specific_compulsory_subjects_are_not_required_for_other_tracks(self):
        science = self.create_enrollment('STU-SCI-TRACK-001', 'Science Track', 'SCIENCE')
        arts = self.create_enrollment('STU-ART-TRACK-001', 'Arts Track', 'ARTS')
        science_ids = set(science.subject_registrations.values_list('class_subject__subject_id', flat=True))
        arts_ids = set(arts.subject_registrations.values_list('class_subject__subject_id', flat=True))
        self.assertIn(self.subjects['chemistry'].id, science_ids)
        self.assertIn(self.subjects['physics'].id, science_ids)
        self.assertNotIn(self.subjects['chemistry'].id, arts_ids)
        self.assertNotIn(self.subjects['physics'].id, arts_ids)

    def test_student_cannot_submit_fewer_than_track_minimum_subjects(self):
        self.class_obj.minimum_subjects_by_track = {'ARTS': 4}
        self.class_obj.save()
        arts = self.create_enrollment('STU-ART-MIN-001', 'Arts Minimum', 'ARTS')
        update_enrollment_subject_selection(
            arts,
            [self.subjects['english'].id, self.subjects['mathematics'].id, self.subjects['economics'].id],
        )
        with self.assertRaises(ValidationError) as context:
            submit_enrollment_subject_selection(arts)
        self.assertIn('at least 4 subjects', str(context.exception).lower())

    def test_bulk_score_entry_rejects_a_subject_the_student_does_not_offer(self):
        arts = self.create_enrollment('STU-ART-SCORE-001', 'Arts Score')
        self.register_subjects(arts, ['english', 'mathematics', 'economics'])
        with self.assertRaises(ValidationError) as context:
            record_bulk_student_scores({
                'academic_term': self.term.id,
                'class_obj': self.class_obj.id,
                'subject': self.subjects['chemistry'].id,
                'assessment_component': self.component.id,
                'scores': [{
                    'student_enrollment': arts.id,
                    'score': Decimal('75.00'),
                    'is_absent': False,
                    'is_exempted': False,
                }],
            }, self.admin)
        self.assertIn('not registered', str(context.exception).lower())

    @patch('apps.examinations.services.log_audit_event')
    def test_computation_uses_each_students_registered_subjects(self, _log_audit_event):
        arts = self.create_enrollment('STU-ART-001', 'Arts')
        science = self.create_enrollment('STU-SCI-001', 'Science')

        arts_subjects = ['english', 'mathematics', 'economics']
        science_subjects = ['english', 'mathematics', 'chemistry', 'marketing']
        self.register_subjects(arts, arts_subjects)
        self.register_subjects(science, science_subjects)
        self.create_submitted_scores(arts, arts_subjects)
        self.create_submitted_scores(science, science_subjects)

        summaries = compute_class_term_results(
            academic_term_id=self.term.id,
            class_id=self.class_obj.id,
            user=self.admin,
        )

        self.assertEqual(len(summaries), 2)
        self.assertFalse(StudentResult.objects.filter(
            student_enrollment=arts,
            academic_term=self.term,
            subject=self.subjects['chemistry'],
        ).exists())
        self.assertTrue(StudentResult.objects.filter(
            student_enrollment=science,
            academic_term=self.term,
            subject=self.subjects['chemistry'],
            is_incomplete=False,
        ).exists())
        self.assertFalse(StudentResult.objects.filter(
            student_enrollment=arts,
            academic_term=self.term,
            subject=self.subjects['marketing'],
        ).exists())
        self.assertTrue(StudentResult.objects.filter(
            student_enrollment=science,
            academic_term=self.term,
            subject=self.subjects['marketing'],
            is_incomplete=False,
        ).exists())
        self.assertEqual(
            StudentTermSummary.objects.get(student_enrollment=arts, academic_term=self.term).subjects_offered,
            3,
        )
        self.assertEqual(
            StudentTermSummary.objects.get(student_enrollment=science, academic_term=self.term).subjects_offered,
            4,
        )

        transition_class_result_workflow(
            academic_term_id=self.term.id,
            class_id=self.class_obj.id,
            target_status=ResultWorkflowStatus.APPROVED,
            user=self.admin,
        )

class StudentEnrollmentSelfServiceApiTests(TestCase):
    def setUp(self):
        self.session = AcademicSession.objects.create(
            name='2026/2027 SELF SERVICE',
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
        )
        self.class_obj = Class.objects.create(
            name='SSS 1 SELF SERVICE',
            code='SSS1-SELF',
            education_level=Class.EducationLevel.SENIOR_SECONDARY,
            minimum_subject_count=2,
        )
        self.english = Subject.objects.create(name='English Self Service', code='ENG-SELF')
        self.chemistry = Subject.objects.create(name='Chemistry Self Service', code='CHE-SELF')
        self.physics = Subject.objects.create(name='Physics Self Service', code='PHY-SELF')
        ClassSubject.objects.create(class_obj=self.class_obj, subject=self.english, is_compulsory=True)
        ClassSubject.objects.create(class_obj=self.class_obj, subject=self.chemistry, is_compulsory=False)
        ClassSubject.objects.create(class_obj=self.class_obj, subject=self.physics, is_compulsory=False)

        self.student_user = User.objects.create_user(
            login_id='STU-SELF-001', email='student-self@example.invalid', password='Strong-Test-Password-123!'
        )
        self.student_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STUDENT)
        self.student_user.roles.add(self.student_role)
        self.student = Student.objects.create(
            user=self.student_user,
            first_name='Self Service', last_name='Student',
            date_of_birth=date(2009, 1, 1), gender='FEMALE', admission_date=date(2026, 9, 1),
        )
        self.enrollment = StudentEnrollment.objects.create(
            student=self.student, academic_session=self.session, class_obj=self.class_obj,
            enrollment_date=date(2026, 9, 1), academic_track='ARTS',
        )

        self.parent = User.objects.create_user(
            email='parent-self@example.invalid', password='Strong-Test-Password-123!'
        )
        self.parent_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.PARENT)
        self.parent.roles.add(self.parent_role)
        StudentGuardian.objects.create(student=self.student, guardian=self.parent)

        self.admin = User.objects.create_user(
            login_id='ADM-SELF-001', password='Strong-Test-Password-123!'
        )
        self.admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        self.admin.roles.add(self.admin_role)
        self.client = APIClient()
        self.subjects_url = f'/api/v1/students/enrollments/{self.enrollment.id}/subjects/'

    def test_student_can_save_and_submit_then_cannot_change_subjects(self):
        self.client.force_authenticate(self.student_user)
        response = self.client.get(self.subjects_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['academic_track'], 'ARTS')

        response = self.client.put(
            self.subjects_url,
            {'subject_ids': [str(self.english.id), str(self.chemistry.id)]},
            format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)

        response = self.client.post(f'{self.subjects_url}submit/', {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.enrollment.refresh_from_db()
        self.assertTrue(self.enrollment.subjects_submitted)
        self.assertFalse(self.enrollment.subjects_confirmed)

        response = self.client.put(
            self.subjects_url,
            {'subject_ids': [str(self.english.id), str(self.physics.id)]},
            format='json',
        )
        self.assertEqual(response.status_code, 400)

    def test_parent_can_access_linked_student_registration_but_not_another_student(self):
        self.client.force_authenticate(self.parent)
        response = self.client.get(self.subjects_url)
        self.assertEqual(response.status_code, 200)

        other_user = User.objects.create_user(login_id='STU-SELF-002', password='Strong-Test-Password-123!')
        other_student = Student.objects.create(
            user=other_user, first_name='Other', last_name='Student',
            date_of_birth=date(2009, 1, 1), gender='MALE', admission_date=date(2026, 9, 1),
        )
        other_enrollment = StudentEnrollment.objects.create(
            student=other_student, academic_session=self.session, class_obj=self.class_obj,
            enrollment_date=date(2026, 9, 1), academic_track='ARTS',
        )
        response = self.client.get(f'/api/v1/students/enrollments/{other_enrollment.id}/subjects/')
        self.assertEqual(response.status_code, 404)

    def test_administrator_can_correct_and_confirm_a_submitted_registration(self):
        self.client.force_authenticate(self.student_user)
        self.client.put(
            self.subjects_url,
            {'subject_ids': [str(self.english.id), str(self.chemistry.id)]},
            format='json',
        )
        self.client.post(f'{self.subjects_url}submit/', {}, format='json')

        self.client.force_authenticate(self.admin)
        response = self.client.put(
            self.subjects_url,
            {'subject_ids': [str(self.english.id), str(self.physics.id)]},
            format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data['subjects_confirmed'])

        response = self.client.post(f'{self.subjects_url}confirm/', {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.enrollment.refresh_from_db()
        self.assertTrue(self.enrollment.subjects_confirmed)

