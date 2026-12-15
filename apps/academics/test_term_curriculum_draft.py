from datetime import date
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.academics.models import (
    AcademicSession, AcademicTerm, Class, ClassSubject, Subject, TermCurriculumDraft,
)
from apps.examinations.models import StudentResult, StudentTermSummary
from apps.students.models import Student, StudentEnrollment


class TermCurriculumDraftTests(TestCase):
    def setUp(self):
        self.session = AcademicSession.objects.create(
            name='2026/2027', start_date=date(2026, 9, 1), end_date=date(2027, 7, 31),
        )
        self.first = AcademicTerm.objects.create(
            session=self.session, name='FIRST',
            start_date=date(2026, 9, 1), end_date=date(2026, 12, 18),
        )
        self.second = AcademicTerm.objects.create(
            session=self.session, name='SECOND',
            start_date=date(2027, 1, 11), end_date=date(2027, 4, 26),
        )
        self.class_obj = Class.objects.create(
            name='JSS1', code='JSS1', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.subject = Subject.objects.create(name='Basic Technology', code='BTECH')
        self.link = ClassSubject.objects.create(
            academic_session=self.session, class_obj=self.class_obj, subject=self.subject,
            is_compulsory=False, available_tracks=['GENERAL'], required_for_tracks=['GENERAL'],
        )
        self.admin = User.objects.create_user(login_id='TERM-ADMIN', password='Test-admin-strong-123', is_superuser=True)
        self.client = APIClient()
        self.client.force_authenticate(self.admin)
        self.url = reverse('academics:term-curriculum-draft')

    def scope(self, term=None):
        return {
            'academic_session': str(self.session.pk),
            'academic_term': str((term or self.second).pk),
            'class_obj': str(self.class_obj.pk),
        }

    def get_plan(self, term=None):
        response = self.client.get(self.url, self.scope(term))
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def payload(self, plan):
        return {key: plan[key] for key in (
            'academic_session', 'academic_term', 'class_obj', 'revision',
            'minimum_subject_count', 'minimum_subjects_by_track', 'subject_rules',
        )}

    def test_get_is_read_only_and_copies_session_defaults(self):
        plan = self.get_plan()
        self.assertEqual(plan['revision'], 0)
        self.assertEqual(plan['status'], 'NOT_SAVED')
        self.assertEqual(plan['live_curriculum'], 'SESSION')
        self.assertTrue(plan['subject_rules'][0]['is_assessed'])
        self.assertEqual(plan['subject_rules'][0]['required_for_tracks'], ['GENERAL'])
        self.assertFalse(TermCurriculumDraft.objects.exists())

    def test_second_term_draft_is_independent_and_does_not_change_live_records(self):
        user = User.objects.create_user(login_id='TERM-STUDENT', password='Test-student-strong-123')
        student = Student.objects.create(user=user, first_name='Term', last_name='Student')
        enrollment = StudentEnrollment.objects.create(
            student=student, academic_session=self.session, class_obj=self.class_obj,
            enrollment_date=date(2026, 9, 1), academic_track='GENERAL',
        )
        result = StudentResult.objects.create(
            student_enrollment=enrollment, academic_term=self.first, subject=self.subject,
            total_score=Decimal('80.00'), status='PUBLISHED',
        )
        summary = StudentTermSummary.objects.create(
            student_enrollment=enrollment, academic_term=self.first,
            subjects_offered=1, average_score=Decimal('80.00'), status='PUBLISHED',
        )
        before = list(enrollment.subject_registrations.values_list('id', 'class_subject_id'))
        first = self.get_plan(self.first)
        self.assertTrue(first['has_assessment_records'])
        second = self.payload(self.get_plan())
        second['subject_rules'][0]['is_assessed'] = False
        second['subject_rules'][0]['required_for_tracks'] = []
        response = self.client.put(self.url, second, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['revision'], 1)
        self.assertFalse(self.get_plan()['subject_rules'][0]['is_assessed'])
        self.assertTrue(self.get_plan(self.first)['subject_rules'][0]['is_assessed'])
        self.assertEqual(self.get_plan(self.first)['subject_rules'][0]['required_for_tracks'], ['GENERAL'])
        self.link.refresh_from_db()
        self.assertEqual(self.link.required_for_tracks, ['GENERAL'])
        self.assertEqual(before, list(enrollment.subject_registrations.values_list('id', 'class_subject_id')))
        result.refresh_from_db(); summary.refresh_from_db()
        self.assertEqual(result.status, 'PUBLISHED')
        self.assertEqual(result.total_score, Decimal('80.00'))
        self.assertEqual(summary.status, 'PUBLISHED')
        self.assertEqual(summary.average_score, Decimal('80.00'))

    def test_stale_revision_rejected_without_overwriting(self):
        original = self.payload(self.get_plan())
        self.assertEqual(self.client.put(self.url, original, format='json').status_code, 200)
        original['subject_rules'][0]['is_offered'] = False
        original['subject_rules'][0]['is_assessed'] = False
        response = self.client.put(self.url, original, format='json')
        self.assertEqual(response.status_code, 409)
        self.assertTrue(self.get_plan()['subject_rules'][0]['is_offered'])

    def test_excluded_subject_cannot_be_assessed(self):
        payload = self.payload(self.get_plan())
        payload['subject_rules'][0]['is_offered'] = False
        response = self.client.put(self.url, payload, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(TermCurriculumDraft.objects.exists())

    def test_required_tracks_must_be_available_and_duplicate_subjects_fail(self):
        payload = self.payload(self.get_plan())
        payload['subject_rules'][0]['required_for_tracks'] = ['SCIENCE']
        self.assertEqual(self.client.put(self.url, payload, format='json').status_code, 400)
        payload = self.payload(self.get_plan())
        payload['subject_rules'].append(payload['subject_rules'][0])
        self.assertEqual(self.client.put(self.url, payload, format='json').status_code, 400)

    def test_new_session_subject_is_importable_not_silently_inserted(self):
        self.assertEqual(self.client.put(self.url, self.payload(self.get_plan()), format='json').status_code, 200)
        other = Subject.objects.create(name='History', code='HIST')
        ClassSubject.objects.create(academic_session=self.session, class_obj=self.class_obj, subject=other)
        plan = self.get_plan()
        self.assertEqual(len(plan['subject_rules']), 1)
        self.assertEqual([row['subject'] for row in plan['available_to_import']], [str(other.pk)])

    def test_admin_only_and_wrong_term_scope_rejected(self):
        other_session = AcademicSession.objects.create(
            name='2027/2028', start_date=date(2027, 9, 1), end_date=date(2028, 7, 31),
        )
        wrong = self.scope()
        wrong['academic_session'] = str(other_session.pk)
        self.assertEqual(self.client.get(self.url, wrong).status_code, 400)
        normal_user = User.objects.create_user(login_id='TERM-NONADMIN', password='Test-strong-123')
        self.client.force_authenticate(normal_user)
        self.assertEqual(self.client.get(self.url, self.scope()).status_code, 403)
        self.assertEqual(self.client.put(self.url, self.scope(), format='json').status_code, 403)

    def test_inactive_session_source_cannot_be_saved_as_offered(self):
        self.assertEqual(self.client.put(self.url, self.payload(self.get_plan()), format='json').status_code, 200)
        ClassSubject.objects.filter(pk=self.link.pk).update(is_active=False)
        plan = self.get_plan()
        self.assertFalse(plan['subject_rules'][0]['source_active'])
        self.assertEqual(self.client.put(self.url, self.payload(plan), format='json').status_code, 400)
        payload = self.payload(plan)
        payload['subject_rules'][0].update(is_offered=False, is_assessed=False)
        self.assertEqual(self.client.put(self.url, payload, format='json').status_code, 200)
