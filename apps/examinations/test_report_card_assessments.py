from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.accounts.models import Role, User
from apps.academics.models import AcademicSession, AcademicTerm, Class, ClassArm
from apps.students.models import Student, StudentEnrollment
from .models import ResultWorkflowStatus, StudentTermSummary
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
        affective = {trait: 'Good' for trait in AFFECTIVE_TRAITS}
        psychomotor = {trait: 'Very Good' for trait in PSYCHOMOTOR_TRAITS}
        response = self._patch({
            'attendance_total_school_days': 60,
            'attendance_days_present': 57,
            'affective_assessment': affective,
            'psychomotor_assessment': psychomotor,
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
        self.summary.affective_assessment = {trait: 'Good' for trait in AFFECTIVE_TRAITS}
        self.summary.psychomotor_assessment = {trait: 'Very Good' for trait in PSYCHOMOTOR_TRAITS}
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
        self.assertEqual(payload['affective_assessment'][0]['rating'], 'Good')
        self.assertEqual(payload['psychomotor_assessment'][0]['rating'], 'Very Good')
