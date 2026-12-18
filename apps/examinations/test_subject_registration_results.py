from datetime import date
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.accounts.models import Role, User
from apps.academics.models import (
    AcademicSession, AcademicTerm, Class, ClassSubject, Subject,
    TermSubjectOffering, TermStudentRegistration, TermStudentSubject,
)
from apps.staff.models import Staff, TeacherAssignment
from apps.students.models import Student, StudentEnrollment, StudentEnrollmentSubject

from .models import (
    AssessmentComponent,
    GradingScale,
    StudentResult,
    StudentScore,
    StudentTermSummary,
    ResultWorkflowStatus,
)
from .services import (
    compute_class_term_results,
    record_bulk_student_scores,
    submit_subject_scores,
    transition_class_result_workflow,
)
from .views import StudentScoreViewSet
from .report_card_constants import AFFECTIVE_TRAITS, PSYCHOMOTOR_TRAITS


class SubjectRegistrationResultWorkflowTests(TestCase):
    def setUp(self):
        self.session = AcademicSession.objects.create(
            name='2099/2100',
            start_date=date(2099, 9, 1),
            end_date=date(2100, 7, 31),
        )
        self.term = AcademicTerm.objects.create(
            session=self.session,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2099, 9, 1),
            end_date=date(2099, 12, 20),
        )
        self.class_obj = Class.objects.create(
            name='Registration JSS 1',
            code='REG-JSS1',
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.math = Subject.objects.create(name='Mathematics', code='REG-MTH')
        self.english = Subject.objects.create(name='English Language', code='REG-ENG')
        self.math_link = ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.class_obj,
            subject=self.math,
            is_compulsory=True,
            is_active=True,
        )
        self.english_link = ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.class_obj,
            subject=self.english,
            is_compulsory=False,
            is_active=True,
        )
        self.component = AssessmentComponent.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            category='EXAMINATION',
            name='Final Examination',
            code='REG-EXAM',
            maximum_score=100,
            weight_percentage=100,
            is_active=True,
        )
        GradingScale.objects.create(
            academic_session=None,
            education_level=None,
            grade_letter='A',
            min_score=Decimal('0.00'),
            max_score=Decimal('100.00'),
            grade_point=Decimal('5.00'),
            remark='Excellent',
            is_active=True,
        )

        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        self.teacher_user = User.objects.create_user(
            login_id='STF-REG-001',
            email='registration-teacher@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        self.teacher_user.roles.add(staff_role)
        self.teacher = Staff.objects.create(
            user=self.teacher_user,
            first_name='Result',
            last_name='Teacher',
            gender='FEMALE',
        )
        for subject in (self.math, self.english):
            TeacherAssignment.objects.create(
                staff=self.teacher,
                academic_session=self.session,
                class_obj=self.class_obj,
                class_arm=None,
                subject=subject,
                assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
                is_active=True,
            )

        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        self.admin_user = User.objects.create_user(
            login_id='ADM-REG-001',
            email='registration-admin@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        self.admin_user.roles.add(admin_role)

        self.enrollment_a = self.create_enrollment('REG-STU-001', 'Ada')
        self.enrollment_b = self.create_enrollment('REG-STU-002', 'Bola')

        # Both enrollments automatically receive compulsory Mathematics.
        # Only Ada selects the optional English Language subject.
        StudentEnrollmentSubject.objects.create(
            student_enrollment=self.enrollment_a,
            class_subject=self.english_link,
        )
        for enrollment in (self.enrollment_a, self.enrollment_b):
            enrollment.subjects_submitted = True
            enrollment.subjects_confirmed = True
            enrollment.subjects_submitted_at = timezone.now()
            enrollment.save(update_fields=[
                'subjects_submitted', 'subjects_confirmed', 'subjects_submitted_at', 'updated_at',
            ])

    def create_enrollment(self, login_id, first_name):
        user = User.objects.create_user(
            login_id=login_id,
            email=f'{login_id.lower()}@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        student = Student.objects.create(
            user=user,
            first_name=first_name,
            last_name='Learner',
            date_of_birth=date(2012, 1, 1),
            gender='FEMALE',
            admission_date=date(2099, 9, 1),
        )
        return StudentEnrollment.objects.create(
            student=student,
            academic_session=self.session,
            class_obj=self.class_obj,
            enrollment_date=date(2099, 9, 1),
        )

    def create_score(self, enrollment, subject, score, status=StudentScore.ScoreSubmissionStatus.SUBMITTED):
        return StudentScore.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subject=subject,
            assessment_component=self.component,
            score=Decimal(str(score)),
            max_score_snapshot=Decimal('100.00'),
            weight_snapshot=Decimal('100.00'),
            status=status,
            submitted_at=timezone.now() if status == StudentScore.ScoreSubmissionStatus.SUBMITTED else None,
        )

    def complete_report_card_details(self):
        for summary in StudentTermSummary.objects.filter(
            academic_term=self.term,
            student_enrollment__class_obj=self.class_obj,
        ):
            summary.attendance_total_school_days = 60
            summary.attendance_days_present = 57
            summary.attendance_days_absent = 3
            summary.affective_assessment = {trait: 4 for trait in AFFECTIVE_TRAITS}
            summary.psychomotor_assessment = {trait: 4 for trait in PSYCHOMOTOR_TRAITS}
            summary.teacher_remarks = 'A diligent learner making steady progress.'
            summary.save(update_fields=[
                'attendance_total_school_days', 'attendance_days_present',
                'attendance_days_absent', 'affective_assessment',
                'psychomotor_assessment', 'teacher_remarks', 'updated_at',
            ])

    def test_score_sheet_only_returns_students_registered_for_selected_subject(self):
        request = APIRequestFactory().get('/api/v1/examinations/scores/score-sheet/', {
            'academic_term': str(self.term.id),
            'class_obj': str(self.class_obj.id),
            'subject': str(self.english.id),
            'assessment_component': str(self.component.id),
        })
        force_authenticate(request, user=self.teacher_user)
        response = StudentScoreViewSet.as_view({'get': 'score_sheet'})(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [row['student_enrollment'] for row in response.data['data']['rows']],
            [str(self.enrollment_a.id)],
        )

    def test_bulk_score_entry_rejects_a_student_not_registered_for_subject(self):
        with self.assertRaises(ValidationError) as context:
            record_bulk_student_scores({
                'academic_term': self.term.id,
                'class_obj': self.class_obj.id,
                'subject': self.english.id,
                'assessment_component': self.component.id,
                'scores': [{
                    'student_enrollment': self.enrollment_b.id,
                    'score': Decimal('65.00'),
                    'is_absent': False,
                    'is_exempted': False,
                }],
            }, self.teacher_user)

        self.assertIn('not registered', str(context.exception).lower())
        self.assertFalse(StudentScore.objects.filter(
            student_enrollment=self.enrollment_b,
            subject=self.english,
            academic_term=self.term,
        ).exists())

    def test_subject_submission_checks_only_confirmed_registrants(self):
        score = self.create_score(
            self.enrollment_a,
            self.english,
            74,
            status=StudentScore.ScoreSubmissionStatus.DRAFT,
        )

        submitted_count = submit_subject_scores(
            academic_term_id=self.term.id,
            class_id=self.class_obj.id,
            subject_id=self.english.id,
            user=self.teacher_user,
        )

        score.refresh_from_db()
        self.assertEqual(submitted_count, 1)
        self.assertEqual(score.status, StudentScore.ScoreSubmissionStatus.SUBMITTED)
        self.assertIsNotNone(score.submitted_at)
        self.assertFalse(StudentScore.objects.filter(
            student_enrollment=self.enrollment_b,
            subject=self.english,
            academic_term=self.term,
        ).exists())

    def test_computation_creates_results_only_for_each_students_registered_subjects(self):
        self.create_score(self.enrollment_a, self.math, 80)
        self.create_score(self.enrollment_a, self.english, 90)
        self.create_score(self.enrollment_b, self.math, 70)

        summaries = compute_class_term_results(
            academic_term_id=self.term.id,
            class_id=self.class_obj.id,
            user=self.admin_user,
        )

        self.assertEqual(len(summaries), 2)
        self.assertEqual(StudentResult.objects.filter(academic_term=self.term).count(), 3)
        self.assertEqual(
            set(StudentResult.objects.filter(
                student_enrollment=self.enrollment_a,
                academic_term=self.term,
            ).values_list('subject_id', flat=True)),
            {self.math.id, self.english.id},
        )
        self.assertEqual(
            set(StudentResult.objects.filter(
                student_enrollment=self.enrollment_b,
                academic_term=self.term,
            ).values_list('subject_id', flat=True)),
            {self.math.id},
        )

        summary_a = StudentTermSummary.objects.get(
            student_enrollment=self.enrollment_a,
            academic_term=self.term,
        )
        summary_b = StudentTermSummary.objects.get(
            student_enrollment=self.enrollment_b,
            academic_term=self.term,
        )
        self.assertEqual(summary_a.subjects_offered, 2)
        self.assertEqual(summary_b.subjects_offered, 1)
        self.assertEqual(summary_a.average_score, Decimal('85.00'))
        self.assertEqual(summary_b.average_score, Decimal('70.00'))

    def test_term_registration_drives_computation_and_approval_without_legacy_flags(self):
        math_offering = TermSubjectOffering.objects.create(
            academic_term=self.term, class_obj=self.class_obj, subject=self.math,
            is_assessed=True, is_compulsory=True,
        )
        english_offering = TermSubjectOffering.objects.create(
            academic_term=self.term, class_obj=self.class_obj, subject=self.english,
            is_assessed=True, is_compulsory=False,
        )
        registrations = {}
        for enrollment in (self.enrollment_a, self.enrollment_b):
            enrollment.subjects_submitted = False
            enrollment.subjects_confirmed = False
            enrollment.save(update_fields=[
                'subjects_submitted', 'subjects_confirmed', 'updated_at',
            ])
            registrations[enrollment.id] = TermStudentRegistration.objects.create(
                academic_term=self.term,
                student_enrollment=enrollment,
                academic_track=enrollment.academic_track,
                status=TermStudentRegistration.Status.CONFIRMED,
            )
            TermStudentSubject.objects.create(
                registration=registrations[enrollment.id],
                offering=math_offering,
                is_compulsory_snapshot=True,
            )
        TermStudentSubject.objects.create(
            registration=registrations[self.enrollment_a.id],
            offering=english_offering,
        )

        self.create_score(self.enrollment_a, self.math, 80)
        self.create_score(self.enrollment_a, self.english, 90)
        self.create_score(self.enrollment_b, self.math, 70)

        scope = f'{self.term.pk}:{self.class_obj.pk}'
        with override_settings(DEBUG=True, TERM_SUBJECT_SCORE_ENTRY_SCOPES=[scope]):
            summaries = compute_class_term_results(
                academic_term_id=self.term.id,
                class_id=self.class_obj.id,
                user=self.admin_user,
            )
            self.assertEqual(len(summaries), 2)
            self.assertEqual(StudentResult.objects.filter(academic_term=self.term).count(), 3)
            self.assertEqual(
                set(StudentResult.objects.filter(
                    student_enrollment=self.enrollment_a,
                    academic_term=self.term,
                ).values_list('subject_id', flat=True)),
                {self.math.id, self.english.id},
            )
            self.assertEqual(
                set(StudentResult.objects.filter(
                    student_enrollment=self.enrollment_b,
                    academic_term=self.term,
                ).values_list('subject_id', flat=True)),
                {self.math.id},
            )

            self.complete_report_card_details()
            approved_count = transition_class_result_workflow(
                academic_term_id=self.term.id,
                class_id=self.class_obj.id,
                target_status=ResultWorkflowStatus.APPROVED,
                user=self.admin_user,
            )

        self.assertEqual(approved_count, 2)
        self.assertEqual(
            StudentTermSummary.objects.filter(
                academic_term=self.term,
                status=ResultWorkflowStatus.APPROVED,
            ).count(),
            2,
        )

    def test_batched_reopen_is_idempotent_when_results_are_already_under_review(self):
        self.create_score(self.enrollment_a, self.math, 80)
        self.create_score(self.enrollment_a, self.english, 90)
        self.create_score(self.enrollment_b, self.math, 70)

        scope = f'{self.term.pk}:{self.class_obj.pk}'
        with override_settings(DEBUG=True, TERM_SUBJECT_SCORE_ENTRY_SCOPES=[scope]):
            compute_class_term_results(
                academic_term_id=self.term.id,
                class_id=self.class_obj.id,
                user=self.admin_user,
            )

            # A retried REOPEN batch must accept records that have already
            # reached the requested target state and advance its checkpoint.
            reopened_count = transition_class_result_workflow(
                academic_term_id=self.term.id,
                class_id=self.class_obj.id,
                target_status=ResultWorkflowStatus.UNDER_REVIEW,
                user=self.admin_user,
                reason='Retrying an interrupted resumable reopen operation.',
                enrollment_ids=[self.enrollment_a.id, self.enrollment_b.id],
                write_audit=False,
            )

        self.assertEqual(reopened_count, 2)
        self.assertEqual(
            StudentTermSummary.objects.filter(
                academic_term=self.term,
                student_enrollment__in=[self.enrollment_a, self.enrollment_b],
                status=ResultWorkflowStatus.UNDER_REVIEW,
            ).count(),
            2,
        )
        self.assertFalse(
            StudentResult.objects.filter(
                academic_term=self.term,
                student_enrollment__in=[self.enrollment_a, self.enrollment_b],
            ).exclude(status=ResultWorkflowStatus.UNDER_REVIEW).exists()
        )

    def test_result_approval_accepts_different_confirmed_subject_combinations(self):
        self.create_score(self.enrollment_a, self.math, 80)
        self.create_score(self.enrollment_a, self.english, 90)
        self.create_score(self.enrollment_b, self.math, 70)

        compute_class_term_results(
            academic_term_id=self.term.id,
            class_id=self.class_obj.id,
            user=self.admin_user,
        )
        self.complete_report_card_details()

        approved_count = transition_class_result_workflow(
            academic_term_id=self.term.id,
            class_id=self.class_obj.id,
            target_status=ResultWorkflowStatus.APPROVED,
            user=self.admin_user,
        )

        self.assertEqual(approved_count, 2)
        summary_a = StudentTermSummary.objects.get(
            student_enrollment=self.enrollment_a, academic_term=self.term
        )
        summary_b = StudentTermSummary.objects.get(
            student_enrollment=self.enrollment_b, academic_term=self.term
        )
        self.assertEqual(summary_a.status, ResultWorkflowStatus.APPROVED)
        self.assertEqual(summary_b.status, ResultWorkflowStatus.APPROVED)
        self.assertEqual(summary_a.subjects_offered, 2)
        self.assertEqual(summary_b.subjects_offered, 1)

    def test_result_approval_rejects_incomplete_supplementary_report_card_details(self):
        self.create_score(self.enrollment_a, self.math, 80)
        self.create_score(self.enrollment_a, self.english, 90)
        self.create_score(self.enrollment_b, self.math, 70)
        compute_class_term_results(
            academic_term_id=self.term.id,
            class_id=self.class_obj.id,
            user=self.admin_user,
        )

        with self.assertRaises(ValidationError) as context:
            transition_class_result_workflow(
                academic_term_id=self.term.id,
                class_id=self.class_obj.id,
                target_status=ResultWorkflowStatus.APPROVED,
                user=self.admin_user,
            )

        self.assertIn('incomplete supplementary details', str(context.exception).lower())
        self.assertEqual(
            StudentTermSummary.objects.filter(
                academic_term=self.term,
                student_enrollment__class_obj=self.class_obj,
                status=ResultWorkflowStatus.UNDER_REVIEW,
            ).count(),
            2,
        )

    def test_result_approval_rejects_subject_results_not_in_confirmed_registration(self):
        self.create_score(self.enrollment_a, self.math, 80)
        self.create_score(self.enrollment_a, self.english, 90)
        self.create_score(self.enrollment_b, self.math, 70)
        compute_class_term_results(
            academic_term_id=self.term.id,
            class_id=self.class_obj.id,
            user=self.admin_user,
        )
        StudentResult.objects.create(
            student_enrollment=self.enrollment_b,
            academic_term=self.term,
            subject=self.english,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )

        with self.assertRaises(ValidationError) as context:
            transition_class_result_workflow(
                academic_term_id=self.term.id,
                class_id=self.class_obj.id,
                target_status=ResultWorkflowStatus.APPROVED,
                user=self.admin_user,
            )

        self.assertIn('do not match', str(context.exception).lower())

    def test_computation_blocks_when_any_active_enrollment_is_unconfirmed(self):
        unconfirmed_enrollment = self.create_enrollment('REG-STU-003', 'Chika')
        self.assertFalse(unconfirmed_enrollment.subjects_confirmed)

        with self.assertRaises(ValidationError) as context:
            compute_class_term_results(
                academic_term_id=self.term.id,
                class_id=self.class_obj.id,
                user=self.admin_user,
            )

        self.assertIn('not had their subject registration confirmed', str(context.exception).lower())
        self.assertFalse(StudentTermSummary.objects.filter(academic_term=self.term).exists())
