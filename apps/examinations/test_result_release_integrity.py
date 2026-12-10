from datetime import date
from decimal import Decimal
from io import BytesIO

from django.test import TestCase
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.accounts.models import Role, User
from apps.academics.models import AcademicSession, AcademicTerm, Class, ClassArm, ClassSubject, Subject, SchoolSettings
from apps.students.models import Student, StudentEnrollment, StudentEnrollmentSubject

from .models import (
    AssessmentComponent,
    GradingScale,
    ResultWorkflowStatus,
    StudentResult,
    StudentScore,
    StudentTermSummary,
    ResultWorkflowAudit,
)
from .reports import build_report_card_payload, _read_media_bytes
from .serializers import AssessmentComponentSerializer, GradingScaleSerializer
from .services import (
    compute_class_term_results,
    delete_assessment_component_configuration,
    save_assessment_component_configuration,
    save_grading_scale_configuration,
    transition_class_result_workflow,
    reset_class_term_result_computation,
)


class ResultReleaseFixture(TestCase):
    def setUp(self):
        self.session = AcademicSession.objects.create(
            name='2099/2100 Release Test',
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
            name='Release Test JSS 1',
            code='REL-JSS1',
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.arm_a = ClassArm.objects.create(class_obj=self.class_obj, name='A')
        self.arm_b = ClassArm.objects.create(class_obj=self.class_obj, name='B')
        self.subject = Subject.objects.create(name='Release Mathematics', code='REL-MTH')
        self.class_subject = ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.class_obj,
            subject=self.subject,
            is_compulsory=True,
            is_active=True,
        )
        self.component = AssessmentComponent.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            category='EXAMINATION',
            name='Final Examination',
            code='REL-EXAM',
            maximum_score=100,
            weight_percentage=100,
            is_active=True,
        )
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        self.admin_user = User.objects.create_user(
            login_id='ADM-REL-001',
            email='admin-release@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        self.admin_user.roles.add(admin_role)

    def create_enrollment(self, suffix, arm=None, *, confirm=True):
        user = User.objects.create_user(
            login_id=f'STU-REL-{suffix}',
            email=f'student-release-{suffix.lower()}@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        student = Student.objects.create(
            user=user,
            first_name=f'Student{suffix}',
            last_name='Release',
            date_of_birth=date(2012, 1, 1),
            gender='FEMALE',
            admission_date=date(2099, 9, 1),
        )
        enrollment = StudentEnrollment.objects.create(
            student=student,
            academic_session=self.session,
            class_obj=self.class_obj,
            class_arm=arm,
            enrollment_date=date(2099, 9, 1),
        )
        StudentEnrollmentSubject.objects.get_or_create(
            student_enrollment=enrollment,
            class_subject=self.class_subject,
        )
        if confirm:
            enrollment.subjects_submitted = True
            enrollment.subjects_confirmed = True
            enrollment.subjects_submitted_at = timezone.now()
            enrollment.save(update_fields=[
                'subjects_submitted', 'subjects_confirmed',
                'subjects_submitted_at', 'updated_at',
            ])
        return enrollment

    def create_score(self, enrollment, score, *, component=None, exempted=False):
        component = component or self.component
        return StudentScore.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subject=self.subject,
            assessment_component=component,
            score=None if exempted else Decimal(str(score)),
            is_exempted=exempted,
            status=StudentScore.ScoreSubmissionStatus.SUBMITTED,
            submitted_at=timezone.now(),
        )

    def create_global_grade(self, *, minimum='0.00', maximum='100.00'):
        return GradingScale.objects.create(
            academic_session=None,
            education_level=None,
            grade_letter='A',
            min_score=Decimal(minimum),
            max_score=Decimal(maximum),
            grade_point=Decimal('5.00'),
            remark='Excellent',
            is_active=True,
        )


class AssessmentConfigurationProtectionTests(ResultReleaseFixture):
    def test_assessment_component_cannot_be_changed_after_score_entry(self):
        enrollment = self.create_enrollment('CFG1', self.arm_a)
        self.create_score(enrollment, 80)

        serializer = AssessmentComponentSerializer(
            self.component,
            data={'name': 'Renamed Final Examination'},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

        with self.assertRaises(ValidationError) as context:
            save_assessment_component_configuration(
                serializer, self.admin_user, instance=self.component
            )

        self.assertIn('cannot be added, changed or moved', str(context.exception).lower())
        self.component.refresh_from_db()
        self.assertEqual(self.component.name, 'Final Examination')

    def test_assessment_component_cannot_be_deleted_after_score_entry(self):
        enrollment = self.create_enrollment('CFG2', self.arm_a)
        self.create_score(enrollment, 72)

        with self.assertRaises(ValidationError):
            delete_assessment_component_configuration(self.component, self.admin_user)

        self.assertTrue(AssessmentComponent.objects.filter(pk=self.component.pk).exists())

    def test_assessment_component_can_be_updated_before_score_entry(self):
        serializer = AssessmentComponentSerializer(
            self.component,
            data={'name': 'Updated Before Scores'},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        updated = save_assessment_component_configuration(
            serializer, self.admin_user, instance=self.component
        )
        self.assertEqual(updated.name, 'Updated Before Scores')


class GradingValidationTests(ResultReleaseFixture):
    def test_computation_rejects_a_complete_score_without_a_matching_grade(self):
        enrollment = self.create_enrollment('GRD1', self.arm_a)
        self.create_score(enrollment, 82)
        GradingScale.objects.create(
            academic_session=self.session,
            education_level=self.class_obj.education_level,
            grade_letter='F',
            min_score=Decimal('0.00'),
            max_score=Decimal('79.99'),
            grade_point=Decimal('0.00'),
            remark='Fail',
            is_active=True,
        )

        with self.assertRaises(ValidationError) as context:
            compute_class_term_results(
                academic_term_id=self.term.id,
                class_id=self.class_obj.id,
                user=self.admin_user,
            )

        self.assertIn('no active grading-scale range covers 82.00%', str(context.exception).lower())
        self.assertFalse(StudentResult.objects.filter(academic_term=self.term).exists())
        self.assertFalse(StudentTermSummary.objects.filter(academic_term=self.term).exists())

    def test_approval_rejects_complete_subject_result_without_grade(self):
        enrollment = self.create_enrollment('GRD2', self.arm_a)
        self.create_score(enrollment, 82)
        self.create_global_grade()
        StudentResult.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subject=self.subject,
            ca_total=0,
            exam_score=82,
            total_score=82,
            grade='',
            grade_point=Decimal('0.00'),
            remark='Excellent',
            is_incomplete=False,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )
        StudentTermSummary.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subjects_offered=1,
            subjects_passed=1,
            total_score=82,
            average_score=82,
            gpa=0,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )

        with self.assertRaises(ValidationError) as context:
            transition_class_result_workflow(
                academic_term_id=self.term.id,
                class_id=self.class_obj.id,
                target_status=ResultWorkflowStatus.APPROVED,
                user=self.admin_user,
            )

        self.assertIn('no grade letter or grading remark', str(context.exception).lower())

    def test_approval_rejects_result_totals_that_do_not_match_submitted_scores(self):
        enrollment = self.create_enrollment('GRD5', self.arm_a)
        self.create_score(enrollment, 82)
        self.create_global_grade()
        StudentResult.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subject=self.subject,
            ca_total=0,
            exam_score=82,
            total_score=90,
            grade='A',
            grade_point=Decimal('5.00'),
            remark='Excellent',
            is_incomplete=False,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )
        StudentTermSummary.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subjects_offered=1,
            subjects_passed=1,
            total_score=90,
            average_score=90,
            gpa=5,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )

        with self.assertRaises(ValidationError) as context:
            transition_class_result_workflow(
                academic_term_id=self.term.id,
                class_id=self.class_obj.id,
                target_status=ResultWorkflowStatus.APPROVED,
                user=self.admin_user,
            )

        self.assertIn('do not reconcile', str(context.exception).lower())

    def test_grading_policy_change_invalidates_unapproved_computed_results(self):
        enrollment = self.create_enrollment('GRD3', self.arm_a)
        result = StudentResult.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subject=self.subject,
            total_score=82,
            grade='A',
            grade_point=5,
            remark='Excellent',
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )
        summary = StudentTermSummary.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            average_score=82,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )
        serializer = GradingScaleSerializer(data={
            'academic_session': str(self.session.id),
            'education_level': self.class_obj.education_level,
            'grade_letter': 'B',
            'min_score': '80.00',
            'max_score': '100.00',
            'grade_point': '4.00',
            'remark': 'Very Good',
            'is_active': True,
        })
        self.assertTrue(serializer.is_valid(), serializer.errors)

        save_grading_scale_configuration(serializer, self.admin_user)
        result.refresh_from_db()
        summary.refresh_from_db()
        self.assertEqual(result.status, ResultWorkflowStatus.DRAFT)
        self.assertEqual(summary.status, ResultWorkflowStatus.DRAFT)

    def test_grading_policy_change_is_blocked_when_results_are_approved(self):
        enrollment = self.create_enrollment('GRD4', self.arm_a)
        StudentTermSummary.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            average_score=82,
            status=ResultWorkflowStatus.APPROVED,
        )
        serializer = GradingScaleSerializer(data={
            'academic_session': str(self.session.id),
            'education_level': self.class_obj.education_level,
            'grade_letter': 'B',
            'min_score': '80.00',
            'max_score': '100.00',
            'grade_point': '4.00',
            'remark': 'Very Good',
            'is_active': True,
        })
        self.assertTrue(serializer.is_valid(), serializer.errors)

        with self.assertRaises(ValidationError) as context:
            save_grading_scale_configuration(serializer, self.admin_user)

        self.assertIn('approved, published or locked', str(context.exception).lower())


class ResultRankingTests(ResultReleaseFixture):
    def setUp(self):
        super().setUp()
        self.create_global_grade()

    def test_classwide_computation_assigns_both_class_and_arm_positions(self):
        students = [
            (self.create_enrollment('R1', self.arm_a), 90),
            (self.create_enrollment('R2', self.arm_a), 80),
            (self.create_enrollment('R3', self.arm_b), 90),
            (self.create_enrollment('R4', self.arm_b), 60),
        ]
        incomplete = self.create_enrollment('R5', self.arm_a)
        for enrollment, score in students:
            self.create_score(enrollment, score)

        compute_class_term_results(
            academic_term_id=self.term.id,
            class_id=self.class_obj.id,
            user=self.admin_user,
        )

        summaries = {
            item.student_enrollment_id: item
            for item in StudentTermSummary.objects.filter(academic_term=self.term)
        }
        self.assertEqual(len(summaries), 5)
        self.assertEqual(summaries[students[0][0].id].class_position, 1)
        self.assertEqual(summaries[students[0][0].id].arm_position, 1)
        self.assertEqual(summaries[students[1][0].id].class_position, 3)
        self.assertEqual(summaries[students[1][0].id].arm_position, 2)
        self.assertEqual(summaries[students[2][0].id].class_position, 1)
        self.assertEqual(summaries[students[2][0].id].arm_position, 1)
        self.assertEqual(summaries[students[3][0].id].class_position, 4)
        self.assertEqual(summaries[students[3][0].id].arm_position, 2)
        self.assertEqual(summaries[students[0][0].id].total_students_in_class, 4)
        self.assertIsNone(summaries[incomplete.id].class_position)
        self.assertIsNone(summaries[incomplete.id].arm_position)

    def test_arm_scoped_computation_assigns_arm_position_only(self):
        enrollment_a1 = self.create_enrollment('RA1', self.arm_a)
        enrollment_a2 = self.create_enrollment('RA2', self.arm_a)
        enrollment_b1 = self.create_enrollment('RB1', self.arm_b)
        self.create_score(enrollment_a1, 90)
        self.create_score(enrollment_a2, 70)
        self.create_score(enrollment_b1, 80)

        compute_class_term_results(
            academic_term_id=self.term.id,
            class_id=self.class_obj.id,
            class_arm_id=self.arm_a.id,
            user=self.admin_user,
        )

        summary_a1 = StudentTermSummary.objects.get(
            student_enrollment=enrollment_a1, academic_term=self.term
        )
        self.assertEqual(summary_a1.arm_position, 1)
        self.assertIsNone(summary_a1.class_position)
        self.assertEqual(summary_a1.total_students_in_class, 2)
        self.assertFalse(StudentTermSummary.objects.filter(
            student_enrollment=enrollment_b1, academic_term=self.term
        ).exists())


class ReportCardReconciliationTests(ResultReleaseFixture):
    def test_exempted_component_is_reflected_in_displayed_ca_exam_and_total(self):
        ca_component = AssessmentComponent.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            category='CA',
            name='Continuous Assessment',
            code='REL-CA',
            maximum_score=30,
            weight_percentage=30,
            is_active=True,
        )
        self.component.weight_percentage = Decimal('70.00')
        self.component.maximum_score = Decimal('70.00')
        self.component.save(update_fields=['weight_percentage', 'maximum_score'])
        enrollment = self.create_enrollment('EXM1', self.arm_a)
        self.create_score(enrollment, 0, component=ca_component, exempted=True)
        self.create_score(enrollment, 56, component=self.component)
        historical_component = AssessmentComponent.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            category='CA',
            name='Inactive Historical Component',
            code='REL-OLD',
            maximum_score=20,
            weight_percentage=20,
            is_active=False,
        )
        self.create_score(enrollment, 20, component=historical_component)
        self.create_global_grade()

        StudentResult.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subject=self.subject,
            ca_total=Decimal('0.00'),
            exam_score=Decimal('56.00'),
            total_score=Decimal('80.00'),
            grade='A',
            grade_point=Decimal('5.00'),
            remark='Excellent',
            class_highest=Decimal('80.00'),
            class_lowest=Decimal('80.00'),
            class_average=Decimal('80.00'),
            is_incomplete=False,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )
        summary = StudentTermSummary.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subjects_offered=1,
            subjects_passed=1,
            total_score=Decimal('80.00'),
            average_score=Decimal('80.00'),
            gpa=Decimal('5.00'),
            class_position=1,
            arm_position=1,
            total_students_in_class=1,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )

        payload = build_report_card_payload(summary, settings_obj=SchoolSettings.load())
        subject_result = payload['subjects'][0]
        self.assertEqual(subject_result['ca_score'], '0.00')
        self.assertEqual(subject_result['exam_score'], '80.00')
        self.assertEqual(subject_result['total_score'], '80.00')
        self.assertTrue(subject_result['exemption_adjusted'])
        self.assertTrue(subject_result['breakdown_consistent'])
        self.assertEqual(len(subject_result['components']), 2)
        self.assertNotIn('REL-OLD', [item['component_code'] for item in subject_result['components']])
        self.assertTrue(payload['has_exemption_adjustment'])
        self.assertFalse(payload['has_reconciliation_warning'])
        self.assertEqual(payload['performance_summary']['rank_display'], 'Class 1/1 · Arm 1/1')

    def test_report_card_flags_a_saved_total_that_does_not_match_component_breakdown(self):
        enrollment = self.create_enrollment('EXM2', self.arm_a)
        self.create_score(enrollment, 82)
        StudentResult.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subject=self.subject,
            ca_total=0,
            exam_score=82,
            total_score=90,
            grade='A',
            grade_point=Decimal('5.00'),
            remark='Excellent',
            is_incomplete=False,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )
        summary = StudentTermSummary.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subjects_offered=1,
            subjects_passed=1,
            total_score=90,
            average_score=90,
            gpa=5,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )

        payload = build_report_card_payload(summary, settings_obj=SchoolSettings.load())
        self.assertFalse(payload['subjects'][0]['breakdown_consistent'])
        self.assertTrue(payload['has_reconciliation_warning'])


class StorageBackedMediaTests(TestCase):
    def test_remote_storage_field_is_read_without_requiring_a_local_path(self):
        class RemoteField:
            name = 'school/logo.png'

            def open(self, mode='rb'):
                self.assert_mode = mode
                return BytesIO(b'remote-image-bytes')

        source = RemoteField()
        self.assertEqual(_read_media_bytes(source), b'remote-image-bytes')
        self.assertEqual(source.assert_mode, 'rb')


class ResultComputationResetTests(ResultReleaseFixture):
    def setUp(self):
        super().setUp()
        super_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.SUPER_ADMIN)
        self.super_admin = User.objects.create_user(
            login_id='ROOT-RESET-001',
            email='root-reset@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        self.super_admin.roles.add(super_role)

    def create_computed_records(self, enrollment, status=ResultWorkflowStatus.UNDER_REVIEW):
        score = self.create_score(enrollment, 76)
        result = StudentResult.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subject=self.subject,
            ca_total=0,
            exam_score=76,
            total_score=76,
            grade='A',
            grade_point=Decimal('5.00'),
            remark='Excellent',
            status=status,
        )
        summary = StudentTermSummary.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subjects_offered=1,
            subjects_passed=1,
            total_score=76,
            average_score=76,
            gpa=5,
            class_position=1,
            arm_position=1,
            total_students_in_class=1,
            teacher_remarks='Teacher note to preserve',
            principal_remarks='Principal note to preserve',
            attendance_total_school_days=100,
            attendance_days_present=95,
            attendance_days_absent=5,
            affective_assessment={'punctuality': 4},
            psychomotor_assessment={'handwriting': 5},
            status=status,
        )
        return score, result, summary

    def test_super_admin_can_reset_under_review_computation_and_preserve_source_data(self):
        enrollment = self.create_enrollment('RESET1', self.arm_a)
        score, result, summary = self.create_computed_records(enrollment)

        outcome = reset_class_term_result_computation(
            academic_term_id=self.term.id,
            class_id=self.class_obj.id,
            user=self.super_admin,
            reason='Corrected a computation configuration before release.',
        )

        self.assertEqual(outcome['deleted_subject_results'], 1)
        self.assertEqual(outcome['reset_term_summaries'], 1)
        self.assertTrue(StudentScore.objects.filter(pk=score.pk).exists())
        self.assertTrue(StudentEnrollmentSubject.objects.filter(
            student_enrollment=enrollment, class_subject=self.class_subject
        ).exists())
        self.assertFalse(StudentResult.objects.filter(pk=result.pk).exists())

        summary.refresh_from_db()
        self.assertEqual(summary.status, ResultWorkflowStatus.DRAFT)
        self.assertEqual(summary.subjects_offered, 0)
        self.assertEqual(summary.subjects_passed, 0)
        self.assertEqual(summary.total_score, Decimal('0.00'))
        self.assertEqual(summary.average_score, Decimal('0.00'))
        self.assertEqual(summary.gpa, Decimal('0.00'))
        self.assertIsNone(summary.class_position)
        self.assertIsNone(summary.arm_position)
        self.assertEqual(summary.teacher_remarks, 'Teacher note to preserve')
        self.assertEqual(summary.principal_remarks, 'Principal note to preserve')
        self.assertEqual(summary.attendance_days_absent, 5)
        self.assertEqual(summary.affective_assessment, {'punctuality': 4})
        self.assertEqual(summary.psychomotor_assessment, {'handwriting': 5})
        self.assertTrue(ResultWorkflowAudit.objects.filter(
            class_obj=self.class_obj, reason__startswith='COMPUTATION RESET:'
        ).exists())

    def test_super_admin_can_reset_approved_but_unpublished_computation(self):
        enrollment = self.create_enrollment('RESET2', self.arm_a)
        self.create_computed_records(enrollment, ResultWorkflowStatus.APPROVED)

        outcome = reset_class_term_result_computation(
            academic_term_id=self.term.id,
            class_id=self.class_obj.id,
            user=self.super_admin,
            reason='Approved results require a full recalculation.',
        )

        self.assertEqual(outcome['deleted_subject_results'], 1)
        self.assertEqual(outcome['reset_term_summaries'], 1)
        self.assertEqual(
            StudentTermSummary.objects.get(student_enrollment=enrollment, academic_term=self.term).status,
            ResultWorkflowStatus.DRAFT,
        )

    def test_admin_cannot_reset_computation(self):
        enrollment = self.create_enrollment('RESET3', self.arm_a)
        self.create_computed_records(enrollment)

        with self.assertRaises(PermissionDenied):
            reset_class_term_result_computation(
                academic_term_id=self.term.id,
                class_id=self.class_obj.id,
                user=self.admin_user,
                reason='An administrator attempts to reset results.',
            )

    def test_published_computation_cannot_be_reset(self):
        enrollment = self.create_enrollment('RESET4', self.arm_a)
        self.create_computed_records(enrollment, ResultWorkflowStatus.PUBLISHED)

        with self.assertRaises(ValidationError) as context:
            reset_class_term_result_computation(
                academic_term_id=self.term.id,
                class_id=self.class_obj.id,
                user=self.super_admin,
                reason='Attempt to reset a published result.',
            )

        self.assertIn('already been published', str(context.exception).lower())
        self.assertEqual(StudentResult.objects.filter(academic_term=self.term).count(), 1)

    def test_reset_covers_every_arm_of_the_class(self):
        enrollment_a = self.create_enrollment('RESET5A', self.arm_a)
        enrollment_b = self.create_enrollment('RESET5B', self.arm_b)
        self.create_computed_records(enrollment_a)
        self.create_computed_records(enrollment_b)

        outcome = reset_class_term_result_computation(
            academic_term_id=self.term.id,
            class_id=self.class_obj.id,
            user=self.super_admin,
            reason='Reset the entire class across all arms.',
        )

        self.assertEqual(outcome['deleted_subject_results'], 2)
        self.assertEqual(outcome['reset_term_summaries'], 2)
        self.assertFalse(StudentResult.objects.filter(academic_term=self.term).exists())
        self.assertEqual(
            StudentTermSummary.objects.filter(academic_term=self.term, status=ResultWorkflowStatus.DRAFT).count(),
            2,
        )
    def test_previously_published_then_reopened_results_cannot_be_reset(self):
        enrollment = self.create_enrollment('RESET6', self.arm_a)
        self.create_computed_records(enrollment, ResultWorkflowStatus.UNDER_REVIEW)
        ResultWorkflowAudit.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            previous_status=ResultWorkflowStatus.APPROVED,
            new_status=ResultWorkflowStatus.PUBLISHED,
            performed_by=self.admin_user,
            reason='Historical publication before controlled reopening.',
        )

        with self.assertRaises(ValidationError) as context:
            reset_class_term_result_computation(
                academic_term_id=self.term.id,
                class_id=self.class_obj.id,
                user=self.super_admin,
                reason='Attempt reset after an earlier publication.',
            )

        self.assertIn('ever been published', str(context.exception).lower())
        self.assertEqual(StudentResult.objects.filter(academic_term=self.term).count(), 1)

