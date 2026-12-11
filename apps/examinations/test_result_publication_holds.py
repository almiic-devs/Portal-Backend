from datetime import date
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient
from apps.accounts.models import Role
from apps.academics.models import AcademicSession, AcademicTerm, Class
from apps.students.models import Student, StudentEnrollment, StudentGuardian
from .models import ResultPublicationHold, ResultWorkflowStatus, StudentTermSummary

User = get_user_model()


class ResultPublicationHoldAccessTests(TestCase):
    def setUp(self):
        self.student_role, _ = Role.objects.get_or_create(name='STUDENT')
        self.parent_role, _ = Role.objects.get_or_create(name='PARENT')
        self.admin_role, _ = Role.objects.get_or_create(name='ADMIN')
        self.student_user = User.objects.create_user(login_id='HOLD/STU/001', password='StrongPassword!123')
        self.student_user.roles.add(self.student_role)
        self.parent_user = User.objects.create_user(login_id='HOLD/PAR/001', password='StrongPassword!123')
        self.parent_user.roles.add(self.parent_role)
        self.admin_user = User.objects.create_user(login_id='HOLD/ADM/001', password='StrongPassword!123')
        self.admin_user.roles.add(self.admin_role)
        self.student = Student.objects.create(user=self.student_user, first_name='Amina', last_name='Test')
        self.session = AcademicSession.objects.create(name='2026/2027', start_date=date(2026, 9, 1), end_date=date(2027, 7, 31))
        self.term = AcademicTerm.objects.create(session=self.session, name=AcademicTerm.TermChoices.FIRST, start_date=date(2026, 9, 1), end_date=date(2026, 12, 15))
        self.class_obj = Class.objects.create(name='JSS 1', code='JSS1-HOLD', education_level=Class.EducationLevel.JUNIOR_SECONDARY)
        self.enrollment = StudentEnrollment.objects.create(
            student=self.student, academic_session=self.session, academic_term=self.term,
            class_obj=self.class_obj, enrollment_date=date(2026, 9, 1),
            status=StudentEnrollment.EnrollmentStatus.ENROLLED,
        )
        StudentGuardian.objects.create(student=self.student, guardian=self.parent_user)
        self.summary = StudentTermSummary.objects.create(
            student_enrollment=self.enrollment, academic_term=self.term,
            status=ResultWorkflowStatus.PUBLISHED,
        )
        self.other_student_user = User.objects.create_user(login_id='HOLD/STU/002', password='StrongPassword!123')
        self.other_student = Student.objects.create(user=self.other_student_user, first_name='Bola', last_name='Other')
        self.other_enrollment = StudentEnrollment.objects.create(
            student=self.other_student, academic_session=self.session, academic_term=self.term,
            class_obj=self.class_obj, enrollment_date=date(2026, 9, 1),
            status=StudentEnrollment.EnrollmentStatus.ENROLLED,
        )
        StudentGuardian.objects.create(student=self.other_student, guardian=self.parent_user)
        self.other_summary = StudentTermSummary.objects.create(
            student_enrollment=self.other_enrollment, academic_term=self.term,
            status=ResultWorkflowStatus.PUBLISHED,
        )
        self.client = APIClient()

    def _summary_count(self, user):
        self.client.force_authenticate(user=user)
        response = self.client.get('/api/v1/examinations/term-summaries/')
        self.assertEqual(response.status_code, 200)
        payload = response.data
        return payload.get('count', len(payload.get('results', [])))

    def test_active_hold_hides_only_that_term_from_student_and_parent(self):
        self.assertEqual(self._summary_count(self.student_user), 1)
        self.assertEqual(self._summary_count(self.parent_user), 2)
        ResultPublicationHold.objects.create(
            student=self.student, academic_term=self.term,
            reason_code=ResultPublicationHold.ReasonCode.FINANCIAL,
            reason='School clearance pending.', placed_by=self.admin_user,
        )
        self.assertEqual(self._summary_count(self.student_user), 0)
        self.assertEqual(self._summary_count(self.parent_user), 1)
        self.assertTrue(StudentTermSummary.objects.filter(pk=self.summary.pk).exists(), 'A publication hold must not delete the academic result.')
        self.client.force_authenticate(user=self.student_user)
        report_response = self.client.get(f'/api/v1/examinations/term-summaries/{self.summary.pk}/report-card/')
        self.assertEqual(report_response.status_code, 404)


    def test_student_and_parent_can_read_their_active_hold_reason(self):
        hold = ResultPublicationHold.objects.create(
            student=self.student, academic_term=self.term,
            reason_code=ResultPublicationHold.ReasonCode.DOCUMENTATION,
            reason='Please submit the outstanding birth certificate.',
            administrative_notes='Private office note must not be exposed.',
            placed_by=self.admin_user,
        )
        self.client.force_authenticate(user=self.student_user)
        student_response = self.client.get('/api/v1/examinations/publication-holds/my-status/', {
            'academic_session_name': self.session.name,
        })
        self.assertEqual(student_response.status_code, 200, student_response.data)
        self.assertEqual(len(student_response.data['results']), 1)
        student_hold = student_response.data['results'][0]
        self.assertEqual(student_hold['id'], str(hold.pk))
        self.assertEqual(student_hold['reason_code_display'], 'Outstanding documentation')
        self.assertEqual(student_hold['reason'], 'Please submit the outstanding birth certificate.')
        self.assertNotIn('administrative_notes', student_hold)

        self.client.force_authenticate(user=self.parent_user)
        parent_response = self.client.get('/api/v1/examinations/publication-holds/my-status/', {
            'academic_session_name': self.session.name,
        })
        self.assertEqual(parent_response.status_code, 200, parent_response.data)
        self.assertEqual(len(parent_response.data['results']), 1)
        self.assertEqual(parent_response.data['results'][0]['student_id'], str(self.student.pk))

    def test_admin_retains_access_while_hold_is_active(self):
        ResultPublicationHold.objects.create(
            student=self.student, academic_term=self.term,
            reason_code=ResultPublicationHold.ReasonCode.ADMINISTRATIVE,
            reason='Administrative review.', placed_by=self.admin_user,
        )
        self.assertEqual(self._summary_count(self.admin_user), 2)

    def test_releasing_hold_restores_student_and_parent_access(self):
        hold = ResultPublicationHold.objects.create(
            student=self.student, academic_term=self.term,
            reason_code=ResultPublicationHold.ReasonCode.DOCUMENTATION,
            reason='Document check.', placed_by=self.admin_user,
        )
        hold.status = ResultPublicationHold.Status.RELEASED
        hold.released_by = self.admin_user
        hold.save(update_fields=['status', 'released_by', 'updated_at'])
        self.assertEqual(self._summary_count(self.student_user), 1)
        self.assertEqual(self._summary_count(self.parent_user), 2)

    def test_only_admin_roles_can_manage_publication_holds(self):
        payload = {
            'student': str(self.student.pk),
            'academic_term': str(self.term.pk),
            'reason_code': ResultPublicationHold.ReasonCode.ADMINISTRATIVE,
            'reason': 'Pending administrative clearance.',
        }
        self.client.force_authenticate(user=self.student_user)
        denied = self.client.post('/api/v1/examinations/publication-holds/', payload, format='json')
        self.assertEqual(denied.status_code, 403)

        self.client.force_authenticate(user=self.parent_user)
        parent_denied = self.client.get('/api/v1/examinations/publication-holds/')
        self.assertEqual(parent_denied.status_code, 403)

        self.client.force_authenticate(user=self.admin_user)
        created = self.client.post('/api/v1/examinations/publication-holds/', payload, format='json')
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.data['status'], ResultPublicationHold.Status.ACTIVE)

