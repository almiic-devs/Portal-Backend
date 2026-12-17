"""End-to-end report-card regressions for the session-to-term curriculum pilot.

The report-card contract is deliberately based on saved student/term results,
not whichever curriculum is active when a card happens to be opened.
"""

from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.accounts.models import Role, User
from apps.academics.models import (
    AcademicSession, AcademicTerm, Class, ClassArm, ClassSubject, Subject,
    TermStudentRegistration, TermStudentSubject, TermSubjectOffering,
)
from apps.students.models import Student, StudentEnrollment, StudentGuardian

from .models import (
    AssessmentComponent, GradingScale, ReportCardVerificationRecord,
    ResultWorkflowStatus, StudentResult, StudentScore, StudentTermSummary,
)
from .public_verification_views import PublicReportCardVerificationView
from .report_card_constants import AFFECTIVE_TRAITS, PSYCHOMOTOR_TRAITS
from .report_card_verification import (
    build_report_card_verification, report_card_record_fingerprint,
)
from .reports import build_report_card_payload, generate_bulk_report_cards_pdf_response
from .services import compute_class_term_results, transition_class_result_workflow
from .views import StudentTermSummaryViewSet


@override_settings(TERM_SUBJECT_SCORE_ENTRY_SCOPES=[])
class TermReportCardIntegrationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.session = AcademicSession.objects.create(
            name='2097/2098', start_date=date(2097, 9, 1), end_date=date(2098, 7, 31),
        )
        cls.first_term = AcademicTerm.objects.create(
            session=cls.session, name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2097, 9, 1), end_date=date(2097, 12, 20),
        )
        cls.second_term = AcademicTerm.objects.create(
            session=cls.session, name=AcademicTerm.TermChoices.SECOND,
            start_date=date(2098, 1, 4), end_date=date(2098, 4, 10),
        )
        cls.class_obj = Class.objects.create(
            name='Report Pilot JSS 1', code='REPORT-PILOT-JSS1',
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        cls.arm = ClassArm.objects.create(class_obj=cls.class_obj, name='A')
        cls.math = Subject.objects.create(name='Mathematics', code='RP-MTH')
        cls.english = Subject.objects.create(name='English Language', code='RP-ENG')
        cls.ict = Subject.objects.create(name='Computer Studies', code='RP-ICT')
        cls.music = Subject.objects.create(name='Music', code='RP-MUS')
        for subject in (cls.math, cls.english):
            ClassSubject.objects.create(
                academic_session=cls.session, class_obj=cls.class_obj,
                subject=subject, is_compulsory=True,
            )

        cls.admin = cls.make_user('ADMIN', 'ADMIN')
        cls.student_a = cls.make_student('A', 'Ada')
        cls.student_b = cls.make_student('B', 'Bola')
        cls.parent = cls.make_user('PARENT', 'PARENT')
        StudentGuardian.objects.create(
            student=cls.student_a.student, guardian=cls.parent,
            relationship_type=StudentGuardian.RelationshipChoices.MOTHER,
        )

        GradingScale.objects.create(
            grade_letter='A', min_score=Decimal('0.00'), max_score=Decimal('100.00'),
            grade_point=Decimal('5.00'), remark='Excellent', is_active=True,
        )

        # Issue an actual session-curriculum first-term report before the term
        # curriculum is introduced. The same enrollment is reused in term two.
        first_exam = cls.make_component(
            cls.first_term, 'FIRST-EXAM', 'First Term Exam', 'EXAMINATION', 100, 1,
        )
        for enrollment, math_mark, english_mark in (
            (cls.student_a, 75, 65), (cls.student_b, 55, 60),
        ):
            cls.make_score(enrollment, cls.first_term, cls.math, first_exam, math_mark)
            cls.make_score(enrollment, cls.first_term, cls.english, first_exam, english_mark)
        cls.compute(cls.first_term)
        cls.complete_details(cls.first_term)
        cls.publish(cls.first_term)
        first_summary = cls.summary_for(cls.student_a, cls.first_term)
        cls.first_summary_id = first_summary.pk
        first_payload = build_report_card_payload(first_summary)
        cls.first_fingerprint = report_card_record_fingerprint(first_payload)
        verification, _ = build_report_card_verification(first_summary, first_payload)
        cls.first_serial = verification['serial_number']
        cls.first_scores = list(StudentScore.objects.filter(
            academic_term=cls.first_term,
        ).order_by('pk').values())
        cls.first_results = list(StudentResult.objects.filter(
            academic_term=cls.first_term,
        ).order_by('pk').values())
        cls.first_summaries = list(StudentTermSummary.objects.filter(
            academic_term=cls.first_term,
        ).order_by('pk').values())

        # Term two is intentionally different: English is legacy-only, ICT
        # exists only in the new curriculum, and Music is non-assessed.
        offerings = {}
        for subject, assessed in ((cls.math, True), (cls.ict, True), (cls.music, False)):
            offerings[subject.pk] = TermSubjectOffering.objects.create(
                academic_term=cls.second_term, class_obj=cls.class_obj,
                subject=subject, is_assessed=assessed,
            )
        for enrollment, selection in (
            (cls.student_a, (cls.math, cls.ict, cls.music)),
            (cls.student_b, (cls.ict, cls.music)),
        ):
            registration = TermStudentRegistration.objects.create(
                academic_term=cls.second_term, student_enrollment=enrollment,
                academic_track=enrollment.academic_track,
                status=TermStudentRegistration.Status.CONFIRMED,
            )
            for subject in selection:
                TermStudentSubject.objects.create(
                    registration=registration, offering=offerings[subject.pk],
                )
        # Independent term confirmation, without relying on legacy flags.
        StudentEnrollment.objects.filter(
            pk__in=(cls.student_a.pk, cls.student_b.pk),
        ).update(subjects_confirmed=False, subjects_submitted=False)

        cls.ca = cls.make_component(
            cls.second_term, 'SECOND-CA', 'Second Term CA', 'CA', 20, 1,
        )
        cls.exam = cls.make_component(
            cls.second_term, 'SECOND-EXAM', 'Second Term Exam', 'EXAMINATION', 80, 2,
        )
        for enrollment, subject, ca_mark, exam_mark in (
            (cls.student_a, cls.math, 16, 60),
            (cls.student_a, cls.ict, 18, 64),
            (cls.student_b, cls.ict, None, 56),
        ):
            cls.make_score(
                enrollment, cls.second_term, subject, cls.ca, ca_mark,
                exempted=(ca_mark is None),
            )
            cls.make_score(enrollment, cls.second_term, subject, cls.exam, exam_mark)

        cls.scope = f'{cls.second_term.pk}:{cls.class_obj.pk}'
        with override_settings(DEBUG=True, TERM_SUBJECT_SCORE_ENTRY_SCOPES=[cls.scope]):
            cls.compute(cls.second_term)
            cls.complete_details(cls.second_term)
        cls.second_a_id = cls.summary_for(cls.student_a, cls.second_term).pk
        cls.second_b_id = cls.summary_for(cls.student_b, cls.second_term).pk

    @classmethod
    def make_user(cls, suffix, role_name):
        role, _ = Role.objects.get_or_create(name=role_name)
        user = User.objects.create_user(
            login_id=f'RP-{suffix}', email=f'rp-{suffix.lower()}@example.invalid',
            password='Strong-Report-Test-Password-123!',
        )
        user.roles.add(role)
        return user

    @classmethod
    def make_student(cls, suffix, first_name):
        user = cls.make_user(suffix, 'STUDENT')
        student = Student.objects.create(
            user=user, first_name=first_name, last_name='Learner',
            date_of_birth=date(2012, 1, 1), gender='FEMALE',
            admission_date=cls.session.start_date,
        )
        return StudentEnrollment.objects.create(
            student=student, academic_session=cls.session,
            class_obj=cls.class_obj, class_arm=cls.arm,
            enrollment_date=cls.session.start_date,
        )

    @classmethod
    def make_component(cls, term, code, name, category, maximum, order):
        return AssessmentComponent.objects.create(
            academic_session=cls.session, academic_term=term,
            class_obj=cls.class_obj, category=category, code=code, name=name,
            maximum_score=Decimal(maximum), weight_percentage=Decimal(maximum),
            display_order=order,
        )

    @classmethod
    def make_score(cls, enrollment, term, subject, component, mark, *, exempted=False):
        return StudentScore.objects.create(
            student_enrollment=enrollment, academic_term=term, subject=subject,
            assessment_component=component,
            score=Decimal(mark) if mark is not None else None,
            max_score_snapshot=component.maximum_score,
            weight_snapshot=component.weight_percentage,
            is_exempted=exempted, status=StudentScore.ScoreSubmissionStatus.SUBMITTED,
            submitted_at=timezone.now(),
        )

    @classmethod
    def compute(cls, term):
        compute_class_term_results(term.pk, cls.class_obj.pk, cls.admin)

    @classmethod
    def complete_details(cls, term):
        StudentTermSummary.objects.filter(
            academic_term=term, student_enrollment__class_obj=cls.class_obj,
        ).update(
            attendance_total_school_days=60, attendance_days_present=57,
            attendance_days_absent=3,
            affective_assessment={trait: 4 for trait in AFFECTIVE_TRAITS},
            psychomotor_assessment={trait: 4 for trait in PSYCHOMOTOR_TRAITS},
            teacher_remarks='A diligent learner making steady progress.',
        )

    @classmethod
    def publish(cls, term):
        for status in (ResultWorkflowStatus.APPROVED, ResultWorkflowStatus.PUBLISHED):
            transition_class_result_workflow(term.pk, cls.class_obj.pk, status, cls.admin)

    @staticmethod
    def summary_for(enrollment, term):
        return StudentTermSummary.objects.get(student_enrollment=enrollment, academic_term=term)

    def report(self, summary_id, user=None, **params):
        request = APIRequestFactory().get(
            f'/api/v1/examinations/term-summaries/{summary_id}/report-card/', params,
        )
        force_authenticate(request, user=user or self.admin)
        return StudentTermSummaryViewSet.as_view({'get': 'report_card'})(
            request, pk=str(summary_id),
        )

    def assert_second_term_payload(self, payload_a, payload_b):
        self.assertEqual(payload_a['academic_context']['term'], 'Second Term')
        self.assertEqual(payload_b['academic_context']['term'], 'Second Term')
        rows_a = {row['subject_code']: row for row in payload_a['subjects']}
        rows_b = {row['subject_code']: row for row in payload_b['subjects']}
        self.assertEqual(set(rows_a), {'RP-MTH', 'RP-ICT'})
        self.assertEqual(set(rows_b), {'RP-ICT'})
        self.assertEqual(payload_a['performance_summary']['subjects_offered'], 2)
        self.assertEqual(payload_b['performance_summary']['subjects_offered'], 1)
        self.assertEqual(payload_a['performance_summary']['total_score'], '158.00')
        self.assertEqual(payload_a['performance_summary']['average_score'], '79.00')
        self.assertEqual(payload_b['performance_summary']['average_score'], '70.00')
        self.assertEqual(
            [component['id'] for component in payload_a['assessment_components']],
            [str(self.ca.pk), str(self.exam.pk)],
        )
        self.assertEqual(
            [item['value'] for item in rows_a['RP-MTH']['component_scores']], ['16', '60'],
        )
        self.assertEqual(
            [item['value'] for item in rows_b['RP-ICT']['component_scores']], ['EXM', '56'],
        )
        self.assertEqual(rows_b['RP-ICT']['total_score'], '70.00')
        self.assertTrue(rows_b['RP-ICT']['exemption_adjusted'])
        self.assertFalse(payload_a['has_reconciliation_warning'])
        self.assertFalse(payload_b['has_reconciliation_warning'])

    def test_single_report_json_uses_only_computed_term_subjects_with_pilot_on_or_off(self):
        for debug, scopes in ((True, [self.scope]), (False, [])):
            with self.subTest(debug=debug), override_settings(
                DEBUG=debug, TERM_SUBJECT_SCORE_ENTRY_SCOPES=scopes,
            ):
                response_a = self.report(self.second_a_id)
                response_b = self.report(self.second_b_id)
                for response in (response_a, response_b):
                    self.assertEqual(response.status_code, 200, getattr(response, 'data', None))
                    response.render()
                    self.assertNotIn('_media_files', response.data['data'])
                self.assert_second_term_payload(response_a.data['data'], response_b.data['data'])

    def test_summary_serializer_keeps_prefetched_subject_results_term_specific(self):
        for summary_id, expected_codes in (
            (self.first_summary_id, {'RP-ENG', 'RP-MTH'}),
            (self.second_a_id, {'RP-ICT', 'RP-MTH'}),
            (self.second_b_id, {'RP-ICT'}),
        ):
            request = APIRequestFactory().get('/api/v1/examinations/term-summaries/')
            force_authenticate(request, user=self.admin)
            response = StudentTermSummaryViewSet.as_view({'get': 'retrieve'})(
                request, pk=str(summary_id),
            )
            self.assertEqual(response.status_code, 200, getattr(response, 'data', None))
            # The generic retrieve action returns the serializer directly.
            data = response.data
            self.assertEqual({row['subject_code'] for row in data['subject_results']}, expected_codes)
            self.assertEqual(len(data['subject_results']), data['subjects_offered'])

    def test_html_and_single_pdf_use_same_term_report(self):
        html = self.report(self.second_b_id, export='html')
        self.assertEqual(html.status_code, 200)
        self.assertContains(html, 'Computer Studies')
        self.assertContains(html, 'EXM')
        self.assertNotContains(html, 'English Language')
        self.assertNotContains(html, 'Mathematics')
        for mode in ('colour', 'black_white'):
            with self.subTest(color_mode=mode):
                pdf = self.report(self.second_b_id, export='pdf', color_mode=mode)
                self.assertEqual(pdf.status_code, 200)
                self.assertEqual(pdf['Content-Type'], 'application/pdf')
                self.assertTrue(pdf.content.startswith(b'%PDF-'))
                self.assertEqual(pdf['X-Report-Card-Color-Mode'], mode)

    def test_bulk_review_pdf_matches_each_single_report_and_does_not_write_scores(self):
        scores_before = list(StudentScore.objects.order_by('pk').values())
        request = APIRequestFactory().get(
            '/api/v1/examinations/term-summaries/download-under-review/',
            {'academic_term': str(self.second_term.pk), 'class_obj': str(self.class_obj.pk),
             'class_arm': str(self.arm.pk), 'color_mode': 'black_white'},
        )
        force_authenticate(request, user=self.admin)
        with patch(
            'apps.examinations.views.generate_bulk_report_cards_pdf_response',
            wraps=generate_bulk_report_cards_pdf_response,
        ) as render:
            response = StudentTermSummaryViewSet.as_view({'get': 'download_under_review'})(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertTrue(response.content.startswith(b'%PDF-'))
        self.assertEqual(response['X-Report-Card-Count'], '2')
        render.assert_called_once()
        payloads = render.call_args.args[0]
        by_student = {item['student_info']['student_id']: item for item in payloads}
        self.assert_second_term_payload(
            by_student[str(self.student_a.student_id)], by_student[str(self.student_b.student_id)],
        )
        for summary_id, enrollment in ((self.second_a_id, self.student_a), (self.second_b_id, self.student_b)):
            single = self.report(summary_id).data['data']
            bulk = by_student[str(enrollment.student_id)]
            for key in ('subjects', 'assessment_components', 'performance_summary', 'attendance'):
                self.assertEqual(single[key], bulk[key])
        self.assertEqual(list(StudentScore.objects.order_by('pk').values()), scores_before)

    def test_older_published_card_and_verification_survive_term_curriculum_changes(self):
        # Even disabling a currently offered subject or an old session link
        # must not hide the subject rows already issued in an earlier term.
        TermSubjectOffering.objects.filter(
            academic_term=self.second_term, subject=self.math,
        ).update(is_active=False)
        ClassSubject.objects.filter(
            academic_session=self.session, class_obj=self.class_obj, subject=self.english,
        ).update(is_active=False)
        with override_settings(DEBUG=True, TERM_SUBJECT_SCORE_ENTRY_SCOPES=[self.scope]):
            response = self.report(self.first_summary_id, user=self.parent)
            self.assertEqual(response.status_code, 200, getattr(response, 'data', None))
            payload = response.data['data']
            self.assertEqual(payload['academic_context']['term'], 'First Term')
            self.assertEqual({row['subject_code'] for row in payload['subjects']}, {'RP-ENG', 'RP-MTH'})
            self.assertEqual(payload['performance_summary']['average_score'], '70.00')
            self.assertEqual(payload['verification']['serial_number'], self.first_serial)
            self.assertEqual(report_card_record_fingerprint(payload), self.first_fingerprint)

            request = APIRequestFactory().get(
                '/api/v1/examinations/public/verify-result/', {'serial': self.first_serial},
            )
            with patch.object(PublicReportCardVerificationView, 'throttle_classes', []):
                checked = PublicReportCardVerificationView.as_view()(request)

        self.assertEqual(checked.data['status'], 'AUTHENTIC')
        self.assertNotIn('subjects', checked.data['result'])
        self.assertNotIn('performance_summary', checked.data['result'])
        self.assertEqual(ReportCardVerificationRecord.objects.filter(summary_id=self.first_summary_id).count(), 1)
        self.assertEqual(list(StudentScore.objects.filter(
            academic_term=self.first_term,
        ).order_by('pk').values()), self.first_scores)
        self.assertEqual(list(StudentResult.objects.filter(
            academic_term=self.first_term,
        ).order_by('pk').values()), self.first_results)
        self.assertEqual(list(StudentTermSummary.objects.filter(
            academic_term=self.first_term,
        ).order_by('pk').values()), self.first_summaries)

    def test_term_result_publication_and_student_parent_access_still_enforced(self):
        self.assertEqual(self.report(self.second_a_id, user=self.student_a.student.user).status_code, 404)
        self.assertEqual(self.report(self.second_a_id, user=self.parent).status_code, 404)
        with override_settings(DEBUG=True, TERM_SUBJECT_SCORE_ENTRY_SCOPES=[self.scope]):
            self.publish(self.second_term)
        # Reading issued results does not depend on the pilot being enabled.
        with override_settings(DEBUG=False, TERM_SUBJECT_SCORE_ENTRY_SCOPES=[]):
            student_report = self.report(self.second_a_id, user=self.student_a.student.user)
            parent_report = self.report(self.second_a_id, user=self.parent)
            self.assertEqual(student_report.status_code, 200, getattr(student_report, 'data', None))
            self.assertEqual(parent_report.status_code, 200, getattr(parent_report, 'data', None))
            self.assertEqual(
                student_report.data['data']['verification']['serial_number'],
                parent_report.data['data']['verification']['serial_number'],
            )
            self.assertEqual(
                {row['subject_code'] for row in parent_report.data['data']['subjects']},
                {'RP-ICT', 'RP-MTH'},
            )
            self.assertEqual(self.report(self.second_b_id, user=self.parent).status_code, 404)
            self.assertEqual(self.report(self.second_b_id, user=self.student_a.student.user).status_code, 404)
