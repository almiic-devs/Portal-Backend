from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.accounts.models import Role, User
from apps.academics.models import AcademicSession, AcademicTerm, Class, ClassArm
from apps.students.models import Student, StudentEnrollment
from .models import Examination, ResultWorkflowStatus, StudentTermSummary
from .reports import build_report_card_payload
from .views import StudentTermSummaryViewSet
from .report_card_constants import AFFECTIVE_TRAITS, PSYCHOMOTOR_TRAITS


class ReportCardSupplementaryAssessmentTests(TestCase):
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

        student_user = User.objects.create_user(
            login_id='STU-RCARD-001',
            email='student-report-card@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        self.student = Student.objects.create(
            user=student_user,
            first_name='Ada',
            last_name='Student',
            date_of_birth=date(2012, 1, 1),
            gender='FEMALE',
            admission_date=date(2026, 9, 1),
        )
        self.enrollment = StudentEnrollment.objects.create(
            student=self.student,
            academic_session=self.session,
            class_obj=self.class_obj,
            class_arm=self.arm,
            enrollment_date=date(2026, 9, 1),
        )
        self.summary = StudentTermSummary.objects.create(
            student_enrollment=self.enrollment,
            academic_term=self.term,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )

        self.admin = User.objects.create_user(
            login_id='ADM-RCARD-001',
            email='admin-report-card@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        self.admin.roles.add(admin_role)
        self.factory = APIRequestFactory()
        self.view = StudentTermSummaryViewSet.as_view({'patch': 'report_card_assessment'})
        self.bulk_view = StudentTermSummaryViewSet.as_view({'post': 'bulk_report_card_assessment'})

    def _patch(self, payload):
        request = self.factory.patch(
            f'/api/v1/examinations/term-summaries/{self.summary.pk}/report-card-assessment/',
            payload,
            format='json',
        )
        force_authenticate(request, user=self.admin)
        return self.view(request, pk=str(self.summary.pk))

    @patch('apps.examinations.views.log_audit_event')
    def test_admin_can_save_attendance_and_trait_ratings(self, audit_mock):
        affective = {trait: 4 for trait in AFFECTIVE_TRAITS}
        psychomotor = {trait: 5 for trait in PSYCHOMOTOR_TRAITS}
        response = self._patch({
            'attendance_total_school_days': 60,
            'attendance_days_present': 57,
            'affective_assessment': affective,
            'psychomotor_assessment': psychomotor,
            'teacher_remarks': 'A diligent learner who is making steady progress.',
        })

        self.assertEqual(response.status_code, 200, getattr(response, 'data', None))
        self.summary.refresh_from_db()
        self.assertEqual(self.summary.attendance_total_school_days, 60)
        self.assertEqual(self.summary.attendance_days_present, 57)
        self.assertEqual(self.summary.affective_assessment, affective)
        self.assertEqual(self.summary.psychomotor_assessment, psychomotor)
        self.assertEqual(response.data['data']['attendance']['days_absent'], 3)
        self.assertTrue(response.data['data']['report_card_details_complete'])
        audit_mock.assert_called_once()

    @patch('apps.examinations.views.log_audit_event')
    def test_days_present_cannot_exceed_total_school_days(self, audit_mock):
        response = self._patch({
            'attendance_total_school_days': 40,
            'attendance_days_present': 41,
        })
        self.assertEqual(response.status_code, 400)
        self.summary.refresh_from_db()
        self.assertIsNone(self.summary.attendance_total_school_days)
        audit_mock.assert_not_called()

    @patch('apps.examinations.views.log_audit_event')
    def test_published_results_must_be_reopened_before_report_card_edit(self, audit_mock):
        self.summary.status = ResultWorkflowStatus.PUBLISHED
        self.summary.save(update_fields=['status'])
        response = self._patch({
            'attendance_total_school_days': 40,
            'attendance_days_present': 38,
        })
        self.assertEqual(response.status_code, 400)
        self.summary.refresh_from_db()
        self.assertIsNone(self.summary.attendance_total_school_days)
        audit_mock.assert_not_called()

    def test_report_card_payload_uses_saved_attendance_and_ratings(self):
        self.summary.attendance_total_school_days = 60
        self.summary.attendance_days_present = 57
        self.summary.affective_assessment = {trait: 4 for trait in AFFECTIVE_TRAITS}
        self.summary.psychomotor_assessment = {trait: 5 for trait in PSYCHOMOTOR_TRAITS}
        self.summary.save()

        settings_obj = SimpleNamespace(
            school_name='Al-MIIC', address='', phone_number='', contact_email='',
            logo=None, principal_name='', principal_signature=None,
            examination_committee_chairman_name='', examination_committee_chairman_signature=None,
        )
        payload = build_report_card_payload(
            self.summary,
            settings_obj=settings_obj,
            subject_results=[],
            raw_scores=[],
            next_resumption_date=None,
            class_teacher='',
            grading_scales=[],
        )
        self.assertEqual(payload['attendance'], {
            'is_recorded': True,
            'total_school_days': 60,
            'days_present': 57,
            'days_absent': 3,
        })
        self.assertEqual(payload['affective_assessment'][0]['rating'], 4)
        self.assertEqual(payload['psychomotor_assessment'][0]['rating'], 5)



    def test_report_card_lists_each_active_assessment_component_and_masks_date_of_birth(self):
        components = [
            SimpleNamespace(id='component-ca', code='CA', name='C.A', category='CA', maximum_score=Decimal('10.00'), weight_percentage=Decimal('16.00')),
            SimpleNamespace(id='component-assignment', code='ASSIGN', name='Assignment', category='ASSIGNMENT', maximum_score=Decimal('10.00'), weight_percentage=Decimal('9.00')),
            SimpleNamespace(id='component-exam', code='EXAM', name='Examination', category='EXAMINATION', maximum_score=Decimal('70.00'), weight_percentage=Decimal('75.00')),
        ]
        scores = []
        for component, raw_score, weighted_score in zip(
            components,
            (Decimal('8.00'), Decimal('9.00'), Decimal('65.00')),
            (Decimal('16.00'), Decimal('9.00'), Decimal('65.00')),
        ):
            scores.append(SimpleNamespace(
                subject_id='subject-mathematics',
                assessment_component_id=component.id,
                assessment_component=component,
                score=raw_score,
                max_score_snapshot=component.maximum_score,
                weight_snapshot=component.weight_percentage,
                weighted_score=weighted_score,
                is_absent=False,
                is_exempted=False,
            ))

        subject = SimpleNamespace(name='Mathematics', code='MTH')
        result = SimpleNamespace(
            subject_id='subject-mathematics',
            subject=subject,
            ca_total=Decimal('25.00'),
            exam_score=Decimal('65.00'),
            total_score=Decimal('90.00'),
            is_incomplete=False,
            class_lowest=Decimal('45.00'),
            class_highest=Decimal('90.00'),
            grade='A',
            remark='Excellent',
            subject_position=1,
            class_average=Decimal('70.00'),
            grade_point=Decimal('5.00'),
        )
        settings_obj = SimpleNamespace(
            school_name='Al-MIIC', address='', phone_number='', contact_email='',
            logo=None, principal_name='', principal_signature=None,
            examination_committee_chairman_name='', examination_committee_chairman_signature=None,
        )

        payload = build_report_card_payload(
            self.summary,
            settings_obj=settings_obj,
            subject_results=[result],
            raw_scores=scores,
            next_resumption_date=None,
            class_teacher='',
            grading_scales=[],
            active_components=components,
        )

        self.assertEqual([item['name'] for item in payload['assessment_components']], ['C.A', 'Assignment', 'Examination'])
        self.assertEqual(
            [item['value'] for item in payload['subjects'][0]['component_scores']],
            ['8 / 10', '9 / 10', '65 / 70'],
        )
        self.assertEqual(payload['student_info']['date_of_birth'], 'NIL')
        self.assertEqual(payload['subjects'][0]['total_score'], '90.00')

    @patch('apps.examinations.views.log_audit_event')
    def test_single_report_update_uses_exam_school_days_and_editable_days_absent(self, audit_mock):
        examination = Examination.objects.create(
            name='2026/2027 First Term Examination',
            examination_type=Examination.ExamType.FIRST_TERM,
            academic_session=self.session,
            academic_term=self.term,
            start_date=date(2026, 11, 1),
            end_date=date(2026, 12, 10),
            total_school_days=60,
        )
        response = self._patch({
            'examination': str(examination.pk),
            'attendance_days_absent': 6,
            'affective_assessment': {trait: 3 for trait in AFFECTIVE_TRAITS},
            'psychomotor_assessment': {trait: 4 for trait in PSYCHOMOTOR_TRAITS},
            'teacher_remarks': 'A focused learner who is making steady progress.',
        })
        self.assertEqual(response.status_code, 200, getattr(response, 'data', None))
        self.summary.refresh_from_db()
        self.assertEqual(self.summary.examination_id, examination.pk)
        self.assertEqual(self.summary.attendance_total_school_days, 60)
        self.assertEqual(self.summary.attendance_days_absent, 6)
        self.assertEqual(self.summary.attendance_days_present, 54)
        self.assertEqual(response.data['data']['attendance']['days_present'], 54)
        self.assertEqual(response.data['data']['attendance']['days_absent'], 6)
        audit_mock.assert_called_once()

    @patch('apps.examinations.views.log_audit_event')
    def test_batch_report_saves_all_student_details_and_calculates_days_present(self, audit_mock):
        examination = Examination.objects.create(
            name='2026/2027 First Term Examination',
            examination_type=Examination.ExamType.FIRST_TERM,
            academic_session=self.session,
            academic_term=self.term,
            start_date=date(2026, 11, 1),
            end_date=date(2026, 12, 10),
            total_school_days=60,
        )
        payload = {
            'academic_term': str(self.term.pk),
            'class_obj': str(self.class_obj.pk),
            'examination': str(examination.pk),
            'students': [{
                'summary_id': str(self.summary.pk),
                'attendance_days_absent': 4,
                'affective_assessment': {trait: 4 for trait in AFFECTIVE_TRAITS},
                'psychomotor_assessment': {trait: 5 for trait in PSYCHOMOTOR_TRAITS},
                'teacher_remarks': 'A capable learner who should maintain this effort.',
            }],
        }
        request = self.factory.post(
            '/api/v1/examinations/term-summaries/bulk-report-card-assessment/',
            payload,
            format='json',
        )
        force_authenticate(request, user=self.admin)
        response = self.bulk_view(request)

        self.assertEqual(response.status_code, 200, getattr(response, 'data', None))
        self.summary.refresh_from_db()
        self.assertEqual(self.summary.examination_id, examination.pk)
        self.assertEqual(self.summary.attendance_total_school_days, 60)
        self.assertEqual(self.summary.attendance_days_absent, 4)
        self.assertEqual(self.summary.attendance_days_present, 56)
        self.assertEqual(self.summary.affective_assessment[AFFECTIVE_TRAITS[0]], 4)
        self.assertEqual(self.summary.psychomotor_assessment[PSYCHOMOTOR_TRAITS[0]], 5)
        self.assertEqual(response.data['data']['updated_count'], 1)
        self.assertEqual(audit_mock.call_count, 1)

    @patch('apps.examinations.views.log_audit_event')
    def test_batch_draft_saves_partial_details_and_preserves_result_workflow_status(self, audit_mock):
        examination = Examination.objects.create(
            name='2026/2027 First Term Examination',
            examination_type=Examination.ExamType.FIRST_TERM,
            academic_session=self.session,
            academic_term=self.term,
            start_date=date(2026, 11, 1),
            end_date=date(2026, 12, 10),
            total_school_days=60,
        )
        original_status = self.summary.status
        request = self.factory.post(
            '/api/v1/examinations/term-summaries/bulk-report-card-assessment/',
            {
                'academic_term': str(self.term.pk),
                'class_obj': str(self.class_obj.pk),
                'examination': str(examination.pk),
                'save_mode': 'DRAFT',
                'students': [{
                    'summary_id': str(self.summary.pk),
                    'attendance_days_absent': 0,
                    'affective_assessment': {AFFECTIVE_TRAITS[0]: 4},
                    'psychomotor_assessment': {PSYCHOMOTOR_TRAITS[0]: 3},
                    'teacher_remarks': '',
                }],
            },
            format='json',
        )
        force_authenticate(request, user=self.admin)
        response = self.bulk_view(request)

        self.assertEqual(response.status_code, 200, getattr(response, 'data', None))
        self.assertEqual(response.data['data']['updated_count'], 1)
        self.assertEqual(response.data['data']['save_mode'], 'DRAFT')
        self.summary.refresh_from_db()
        self.assertEqual(self.summary.attendance_days_absent, 0)
        self.assertEqual(self.summary.attendance_days_present, 60)
        self.assertEqual(self.summary.affective_assessment, {AFFECTIVE_TRAITS[0]: 4})
        self.assertEqual(self.summary.psychomotor_assessment, {PSYCHOMOTOR_TRAITS[0]: 3})
        self.assertEqual(self.summary.teacher_remarks, '')
        self.assertEqual(self.summary.status, original_status)
        audit_mock.assert_called_once()

    def test_complete_batch_rejects_incomplete_draft_values(self):
        examination = Examination.objects.create(
            name='2026/2027 First Term Examination',
            examination_type=Examination.ExamType.FIRST_TERM,
            academic_session=self.session,
            academic_term=self.term,
            start_date=date(2026, 11, 1),
            end_date=date(2026, 12, 10),
            total_school_days=60,
        )
        request = self.factory.post(
            '/api/v1/examinations/term-summaries/bulk-report-card-assessment/',
            {
                'academic_term': str(self.term.pk),
                'class_obj': str(self.class_obj.pk),
                'examination': str(examination.pk),
                'save_mode': 'COMPLETE',
                'students': [{
                    'summary_id': str(self.summary.pk),
                    'attendance_days_absent': 0,
                    'affective_assessment': {},
                    'psychomotor_assessment': {},
                    'teacher_remarks': '',
                }],
            },
            format='json',
        )
        force_authenticate(request, user=self.admin)
        response = self.bulk_view(request)
        self.assertEqual(response.status_code, 400)
        self.summary.refresh_from_db()
        self.assertIsNone(self.summary.examination_id)

    def test_batch_report_rejects_days_absent_above_exam_total(self):
        examination = Examination.objects.create(
            name='Short First Term Examination',
            examination_type=Examination.ExamType.FIRST_TERM,
            academic_session=self.session,
            academic_term=self.term,
            start_date=date(2026, 11, 1),
            end_date=date(2026, 12, 10),
            total_school_days=30,
        )
        request = self.factory.post(
            '/api/v1/examinations/term-summaries/bulk-report-card-assessment/',
            {
                'academic_term': str(self.term.pk),
                'class_obj': str(self.class_obj.pk),
                'examination': str(examination.pk),
                'students': [{
                    'summary_id': str(self.summary.pk),
                    'attendance_days_absent': 31,
                    'affective_assessment': {trait: 3 for trait in AFFECTIVE_TRAITS},
                    'psychomotor_assessment': {trait: 3 for trait in PSYCHOMOTOR_TRAITS},
                    'teacher_remarks': 'A good learner.',
                }],
            },
            format='json',
        )
        force_authenticate(request, user=self.admin)
        response = self.bulk_view(request)
        self.assertEqual(response.status_code, 400)
        self.summary.refresh_from_db()
        self.assertIsNone(self.summary.examination_id)

