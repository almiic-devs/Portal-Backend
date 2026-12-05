from datetime import date
from decimal import Decimal

from django.test import TestCase

from apps.accounts.models import User
from apps.academics.models import (
    AcademicSession,
    AcademicTerm,
    Class,
    ClassArm,
    ClassSubject,
    SchoolSettings,
    Subject,
)
from apps.dashboard.services.result_analytics import build_result_analytics_payload
from apps.examinations.models import (
    PassMarkConfiguration,
    ResultWorkflowStatus,
    StudentResult,
    StudentTermSummary,
)
from apps.staff.models import Staff, TeacherAssignment
from apps.students.models import Student, StudentEnrollment


class ResultAnalyticsServiceTests(TestCase):
    def setUp(self):
        self.session = AcademicSession.objects.create(
            name='2026/2027',
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
            is_current=True,
        )
        self.first_term = AcademicTerm.objects.create(
            session=self.session,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 12, 20),
            is_current=True,
        )
        self.second_term = AcademicTerm.objects.create(
            session=self.session,
            name=AcademicTerm.TermChoices.SECOND,
            start_date=date(2027, 1, 10),
            end_date=date(2027, 4, 10),
        )
        SchoolSettings.objects.create(
            school_name='Analytics Test School',
            school_code='ANALYTICS-TEST',
            current_session=self.session,
            current_term=self.first_term,
        )
        self.school_class = Class.objects.create(
            name='JSS 1',
            code='AN-JSS1',
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.arm_a = ClassArm.objects.create(class_obj=self.school_class, name='A')
        self.arm_b = ClassArm.objects.create(class_obj=self.school_class, name='B')
        self.subject = Subject.objects.create(name='Mathematics', code='AN-MTH')
        ClassSubject.objects.create(class_obj=self.school_class, subject=self.subject)
        PassMarkConfiguration.objects.create(
            academic_session=self.session,
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
            pass_mark=Decimal('50.00'),
        )

    def _make_enrollment(self, suffix, arm):
        user = User.objects.create_user(
            login_id=f'AN-STD-{suffix}',
            email=f'an-std-{suffix}@example.invalid',
            password='Test-Password-12345',
        )
        student = Student.objects.create(
            user=user,
            first_name=f'Student{suffix}',
            last_name='Analytics',
        )
        return StudentEnrollment.objects.create(
            student=student,
            academic_session=self.session,
            class_obj=self.school_class,
            class_arm=arm,
            enrollment_date=date(2026, 9, 1),
            status=StudentEnrollment.EnrollmentStatus.ENROLLED,
        )

    def _make_result(self, enrollment, term, score, incomplete=False):
        return StudentResult.objects.create(
            student_enrollment=enrollment,
            academic_term=term,
            subject=self.subject,
            ca_total=Decimal('0.00'),
            exam_score=Decimal(score),
            total_score=Decimal(score),
            grade='A' if Decimal(score) >= 70 else ('C' if Decimal(score) >= 50 else 'F'),
            grade_point=Decimal('5.00') if Decimal(score) >= 70 else Decimal('3.00'),
            remark='Complete' if not incomplete else 'Incomplete assessment',
            class_highest=Decimal('80.00'),
            class_lowest=Decimal('30.00'),
            class_average=Decimal('55.00'),
            is_incomplete=incomplete,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )

    def _make_summary(self, enrollment, term, average, *, offered=1, passed=1):
        return StudentTermSummary.objects.create(
            student_enrollment=enrollment,
            academic_term=term,
            subjects_offered=offered,
            subjects_passed=passed,
            total_score=Decimal(average),
            average_score=Decimal(average),
            gpa=Decimal('3.00'),
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )

    def test_pass_rates_use_configured_education_level_threshold(self):
        enrollment = self._make_enrollment('001', self.arm_a)
        self._make_result(enrollment, self.first_term, '45.00')
        self._make_summary(enrollment, self.first_term, '45.00', passed=0)

        payload = build_result_analytics_payload(
            session_id=self.session.id,
            term_id=self.first_term.id,
        )

        self.assertEqual(payload['pass_mark_by_education_level'][2]['pass_mark'], '50.00')
        self.assertEqual(payload['overall_performance']['overall_pass_rate_percentage'], '0.00')
        self.assertEqual(payload['subject_performance_summary'][0]['pass_rate_percentage'], '0.00')

    def test_incomplete_student_summary_is_excluded_from_performance_average_but_flagged_for_support(self):
        complete_enrollment = self._make_enrollment('002', self.arm_a)
        incomplete_enrollment = self._make_enrollment('003', self.arm_b)
        self._make_result(complete_enrollment, self.first_term, '80.00')
        self._make_summary(complete_enrollment, self.first_term, '80.00')
        self._make_result(incomplete_enrollment, self.first_term, '20.00', incomplete=True)
        self._make_summary(incomplete_enrollment, self.first_term, '20.00')

        payload = build_result_analytics_payload(
            session_id=self.session.id,
            term_id=self.first_term.id,
        )

        self.assertEqual(payload['overall_performance']['total_evaluated_records'], 1)
        self.assertEqual(payload['overall_performance']['incomplete_student_records'], 1)
        self.assertEqual(payload['overall_performance']['mean_average'], '80.00')
        self.assertEqual(payload['students_needing_support_count'], 1)
        self.assertEqual(payload['students_needing_support'][0]['admission_number'], 'AN-STD-003')

    def test_term_trend_includes_all_terms_even_when_headline_filter_selects_one_term(self):
        enrollment = self._make_enrollment('004', self.arm_a)
        self._make_result(enrollment, self.first_term, '70.00')
        self._make_summary(enrollment, self.first_term, '70.00')
        self._make_result(enrollment, self.second_term, '80.00')
        self._make_summary(enrollment, self.second_term, '80.00')

        payload = build_result_analytics_payload(
            session_id=self.session.id,
            term_id=self.first_term.id,
        )

        self.assertEqual(payload['academic_context']['term']['id'], str(self.first_term.id))
        self.assertEqual(len(payload['term_performance_trend']), 2)
        self.assertEqual(payload['term_performance_trend'][0]['mean_average'], '70.00')
        self.assertEqual(payload['term_performance_trend'][1]['mean_average'], '80.00')


    def test_missing_subject_result_records_are_flagged_for_support(self):
        enrollment = self._make_enrollment('006', self.arm_a)
        self._make_result(enrollment, self.first_term, '65.00')
        self._make_summary(enrollment, self.first_term, '65.00', offered=2, passed=1)

        payload = build_result_analytics_payload(
            session_id=self.session.id,
            term_id=self.first_term.id,
        )

        self.assertEqual(payload['overall_performance']['total_evaluated_records'], 0)
        self.assertEqual(payload['overall_performance']['incomplete_student_records'], 1)
        self.assertEqual(payload['students_needing_support_count'], 1)
        self.assertEqual(payload['students_needing_support'][0]['missing_subject_count'], 1)
        self.assertTrue(any('missing subject result' in reason for reason in payload['students_needing_support'][0]['support_reasons']))

    def test_teacher_subject_outcomes_follow_active_assignment_scope(self):
        enrollment = self._make_enrollment('005', self.arm_a)
        self._make_result(enrollment, self.first_term, '75.00')
        self._make_summary(enrollment, self.first_term, '75.00')

        teacher_user = User.objects.create_user(
            login_id='AN-STAFF-001',
            email='an-staff-001@example.invalid',
            password='Test-Password-12345',
        )
        staff = Staff.objects.create(
            user=teacher_user,
            first_name='Ada',
            last_name='Teacher',
            gender='FEMALE',
        )
        TeacherAssignment.objects.create(
            staff=staff,
            academic_session=self.session,
            class_obj=self.school_class,
            class_arm=self.arm_a,
            subject=self.subject,
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
            is_active=True,
        )

        payload = build_result_analytics_payload(
            session_id=self.session.id,
            term_id=self.first_term.id,
        )

        self.assertEqual(len(payload['teacher_subject_performance']), 1)
        self.assertEqual(payload['teacher_subject_performance'][0]['staff_id'], 'AN-STAFF-001')
        self.assertEqual(payload['teacher_subject_performance'][0]['mean_score'], '75.00')
