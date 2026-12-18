from datetime import date
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from apps.accounts.models import Role, User
from apps.academics.models import AcademicSession, AcademicTerm, Class, Subject, TermStudentRegistration
from apps.examinations.models import (
    AssessmentCategory, AssessmentComponent, ScoreCorrectionRequest,
    StudentResult, StudentScore, StudentTermSummary,
)
from apps.students.models import Student, StudentEnrollment, StudentEnrollmentErasureJob


class StudentEnrollmentErasureJobTests(TestCase):
    def setUp(self):
        role, _ = Role.objects.get_or_create(name=Role.RoleChoices.SUPER_ADMIN)
        self.super_admin = User.objects.create_user(
            login_id='SUPER-ERASE-001', email='super-erase-001@example.invalid',
            password='Test-Password-123!',
        )
        self.super_admin.roles.add(role)
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        self.admin = User.objects.create_user(
            login_id='ADMIN-ERASE-001', email='admin-erase-001@example.invalid',
            password='Test-Password-123!',
        )
        self.admin.roles.add(admin_role)
        self.student_user = User.objects.create_user(
            login_id='STU-ERASE-001', email='student-erase-001@example.invalid',
            password='Test-Password-123!',
        )
        self.student = Student.objects.create(
            user=self.student_user, first_name='Test', last_name='Erase',
            date_of_birth=date(2010, 1, 1), admission_date=date(2026, 9, 1),
        )
        self.class_obj = Class.objects.create(
            name='JSS 1', code='JSS1-ERASE',
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.subject = Subject.objects.create(name='Erase Mathematics', code='ERASE-MTH')
        self.client = APIClient()
        self.sessions = []
        self.enrollments = []
        for index in (1, 2, 3, 4):
            session = AcademicSession.objects.create(
                name=f'202{index}/202{index + 1}',
                start_date=date(2025 + index, 9, 1),
                end_date=date(2026 + index, 7, 31),
            )
            term = AcademicTerm.objects.create(
                session=session, name=AcademicTerm.TermChoices.FIRST,
                start_date=date(2025 + index, 9, 1),
                end_date=date(2025 + index, 12, 18),
            )
            enrollment = StudentEnrollment.objects.create(
                student=self.student, academic_session=session, academic_term=term,
                class_obj=self.class_obj, enrollment_date=date(2025 + index, 9, 1),
                status=StudentEnrollment.EnrollmentStatus.ENROLLED,
                enrollment_type=StudentEnrollment.EnrollmentType.NEW_ADMISSION,
                academic_track=StudentEnrollment.AcademicTrack.GENERAL,
            )
            self.sessions.append(session)
            self.enrollments.append((enrollment, term))

    def test_super_admin_can_erase_multiple_sessions_and_all_enrollment_history(self):
        enrollment, term = self.enrollments[0]
        component = AssessmentComponent.objects.create(
            academic_session=self.sessions[0], academic_term=term,
            class_obj=self.class_obj, category=AssessmentCategory.CA,
            name='Test', code='ERASE-TEST', maximum_score=Decimal('10'),
            weight_percentage=Decimal('10'),
        )
        score = StudentScore.objects.create(
            student_enrollment=enrollment, academic_term=term, subject=self.subject,
            assessment_component=component, score=Decimal('8'),
            max_score_snapshot=Decimal('10'), weight_snapshot=Decimal('10'),
            status=StudentScore.ScoreSubmissionStatus.SUBMITTED,
        )
        correction = ScoreCorrectionRequest.objects.create(
            student_score=score, reason='Correction history to erase',
        )
        result = StudentResult.objects.create(
            student_enrollment=enrollment, academic_term=term, subject=self.subject,
        )
        summary = StudentTermSummary.objects.create(
            student_enrollment=enrollment, academic_term=term,
        )
        registration = TermStudentRegistration.objects.create(
            student_enrollment=enrollment, academic_term=term,
        )

        self.client.force_authenticate(self.super_admin)
        create_url = reverse('students:student-enrollment-erasure-jobs', kwargs={'student_id': self.student.pk})
        response = self.client.post(create_url, {
            'academic_session_ids': [str(item.pk) for item in self.sessions[:2]],
            'reason': 'Remove selected session enrollment history after administrative review.',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        job_id = response.data['data']['job_id']

        process_url = reverse('students:student-enrollment-erasure-job-process-next', kwargs={'job_id': job_id})
        processed = self.client.post(process_url, {}, format='json')
        self.assertEqual(processed.status_code, 200, processed.data)
        self.assertEqual(processed.data['data']['status'], StudentEnrollmentErasureJob.Status.COMPLETED)
        self.assertFalse(StudentEnrollment.objects.filter(pk__in=[item[0].pk for item in self.enrollments[:2]]).exists())
        self.assertEqual(StudentEnrollment.objects.filter(pk__in=[item[0].pk for item in self.enrollments[2:]]).count(), 2)
        self.assertFalse(StudentScore.objects.filter(pk=score.pk).exists())
        self.assertFalse(ScoreCorrectionRequest.objects.filter(pk=correction.pk).exists())
        self.assertFalse(StudentResult.objects.filter(pk=result.pk).exists())
        self.assertFalse(StudentTermSummary.objects.filter(pk=summary.pk).exists())
        self.assertFalse(TermStudentRegistration.objects.filter(pk=registration.pk).exists())
        self.assertTrue(Student.objects.filter(pk=self.student.pk).exists())

    def test_processing_uses_exactly_three_enrollments_per_batch_and_resumes(self):
        self.client.force_authenticate(self.super_admin)
        url = reverse('students:student-enrollment-erasure-jobs', kwargs={'student_id': self.student.pk})
        response = self.client.post(url, {
            'academic_session_ids': [str(item.pk) for item in self.sessions],
            'reason': 'Erase four selected session enrollments.',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        job_id = response.data['data']['job_id']
        process_url = reverse('students:student-enrollment-erasure-job-process-next', kwargs={'job_id': job_id})

        first = self.client.post(process_url, {}, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(first.data['data']['processed_enrollments'], 3)
        self.assertEqual(first.data['data']['status'], StudentEnrollmentErasureJob.Status.PROCESSING)
        self.assertEqual(StudentEnrollment.objects.filter(student=self.student).count(), 1)

        second = self.client.post(process_url, {}, format='json')
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(second.data['data']['processed_enrollments'], 4)
        self.assertEqual(second.data['data']['status'], StudentEnrollmentErasureJob.Status.COMPLETED)
        self.assertFalse(StudentEnrollment.objects.filter(student=self.student).exists())

    def test_non_super_admin_cannot_create_erasure_job(self):
        self.client.force_authenticate(self.admin)
        url = reverse('students:student-enrollment-erasure-jobs', kwargs={'student_id': self.student.pk})
        response = self.client.post(url, {
            'academic_session_ids': [str(self.sessions[0].pk)],
            'reason': 'This should be denied.',
        }, format='json')
        self.assertEqual(response.status_code, 403)
        self.assertTrue(StudentEnrollment.objects.filter(pk=self.enrollments[0][0].pk).exists())

    def test_failed_job_can_resume_from_last_successful_enrollment_offset(self):
        self.client.force_authenticate(self.super_admin)
        url = reverse('students:student-enrollment-erasure-jobs', kwargs={'student_id': self.student.pk})
        response = self.client.post(url, {
            'academic_session_ids': [str(self.sessions[0].pk)],
            'reason': 'Erase the first session enrollment.',
        }, format='json')
        job_id = response.data['data']['job_id']
        job = StudentEnrollmentErasureJob.objects.get(pk=job_id)
        job.status = StudentEnrollmentErasureJob.Status.FAILED
        job.failure_offset = 0
        job.failure_message = 'Simulated interruption'
        job.save()
        process_url = reverse('students:student-enrollment-erasure-job-process-next', kwargs={'job_id': job_id})
        resumed = self.client.post(process_url, {}, format='json')
        self.assertEqual(resumed.status_code, 200, resumed.data)
        self.assertEqual(resumed.data['data']['status'], StudentEnrollmentErasureJob.Status.COMPLETED)
