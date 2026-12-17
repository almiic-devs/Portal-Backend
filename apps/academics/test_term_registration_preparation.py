"""Integration regressions: run against a test DB, never the live database."""
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.academics.models import (
    AcademicSession, AcademicTerm, Class, ClassSubject, Subject,
    StagedTermRegistration, TermRegistrationPreparation, TermStudentRegistration,
    TermStudentSubject, TermSubjectOffering,
)
from apps.examinations.models import AssessmentComponent, StudentResult, StudentScore, StudentTermSummary
from apps.students.models import Student, StudentEnrollment, StudentEnrollmentSubject


class TermRegistrationPreparationTests(TestCase):
    def setUp(self):
        self.today = patch('apps.academics.term_registration_views.timezone.localdate', return_value=date(2026, 12, 15))
        self.today.start()
        self.addCleanup(self.today.stop)
        self.session = AcademicSession.objects.create(name='2026/2027', start_date=date(2026, 9, 1), end_date=date(2027, 7, 31))
        self.first = AcademicTerm.objects.create(session=self.session, name='FIRST', start_date=date(2026, 9, 1), end_date=date(2026, 12, 18), is_current=True)
        self.second = AcademicTerm.objects.create(session=self.session, name='SECOND', start_date=date(2027, 1, 11), end_date=date(2027, 4, 26))
        self.class_obj = Class.objects.create(name='JSS1', code='JSS1', education_level=Class.EducationLevel.JUNIOR_SECONDARY)
        self.maths = self.add_subject('Maths', is_compulsory=True)
        self.tech = self.add_subject('Basic Tech', is_compulsory=False)
        self.french = self.add_subject('French', is_compulsory=False)
        self.arabic = self.add_subject('Arabic', is_compulsory=False)
        self.history = self.add_subject('History', is_compulsory=True)
        self.admin = User.objects.create_user(login_id='STAGE-ADMIN', password='Test-admin-strong-123', is_superuser=True)
        self.client = APIClient()
        self.client.force_authenticate(self.admin)
        self.draft_url = reverse('academics:term-curriculum-draft')
        self.url = reverse('academics:term-registration-preparation')
        self.activation_url = reverse('academics:term-registration-activation')
        self.enrollment = self.enroll('STAGE-STUDENT')
        StudentEnrollmentSubject.objects.create(student_enrollment=self.enrollment, class_subject=self.french)
        StudentEnrollment.objects.filter(pk=self.enrollment.pk).update(subjects_confirmed=True, subjects_submitted=True)

    def add_subject(self, name, **kwargs):
        subject = Subject.objects.create(name=name, code=name.replace(' ', '')[:20])
        return ClassSubject.objects.create(academic_session=self.session, class_obj=self.class_obj, subject=subject, **kwargs)

    def enroll(self, login):
        user = User.objects.create_user(login_id=login, password='Test-student-strong-123')
        student = Student.objects.create(user=user, first_name='Test', last_name=login)
        return StudentEnrollment.objects.create(student=student, academic_session=self.session, class_obj=self.class_obj, enrollment_date=date(2026, 9, 1), academic_track='GENERAL')

    def scope(self, term=None):
        return {
            'academic_session': str(self.session.pk),
            'academic_term': str((term or self.second).pk),
            'class_obj': str(self.class_obj.pk),
        }

    def save_draft(self, term=None, update=None):
        response = self.client.get(self.draft_url, self.scope(term))
        self.assertEqual(response.status_code, 200, response.data)
        payload = {key: response.data[key] for key in ('academic_session', 'academic_term', 'class_obj', 'revision', 'minimum_subject_count', 'minimum_subjects_by_track', 'subject_rules')}
        for row in payload['subject_rules']:
            if row['subject'] == str(self.tech.subject_id):
                row.update(required_for_tracks=['GENERAL'], is_assessed=False)
            if row['subject'] == str(self.history.subject_id):
                row.update(is_offered=False, is_assessed=False)
            if row['subject'] in (str(self.french.subject_id), str(self.arabic.subject_id)):
                row.update(choice_group='Language', choice_group_min_select=1, choice_group_max_select=1)
        if update:
            update(payload)
        result = self.client.put(self.draft_url, payload, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        return result.data['revision']

    def generate(self, revision, term=None):
        return self.client.post(self.url, {**self.scope(term), 'draft_revision': revision}, format='json')

    def confirm(self, revision, row, subjects):
        return self.client.put(self.url, {**self.scope(), 'draft_revision': revision, 'enrollment': row['enrollment'], 'revision': row['revision'], 'selected_subjects': subjects}, format='json')

    def test_get_read_only_then_prepare_without_mutating_session_or_score(self):
        component = AssessmentComponent.objects.create(academic_session=self.session, academic_term=self.first, class_obj=self.class_obj, code='CA1', name='CA1', weight_percentage=Decimal('10.00'))
        score = StudentScore.objects.create(student_enrollment=self.enrollment, academic_term=self.first, subject=self.maths.subject, assessment_component=component, score=Decimal('8.00'), status='SUBMITTED')
        result = StudentResult.objects.create(student_enrollment=self.enrollment, academic_term=self.first, subject=self.maths.subject, total_score=Decimal('80.00'), status='PUBLISHED')
        summary = StudentTermSummary.objects.create(student_enrollment=self.enrollment, academic_term=self.first, status='PUBLISHED', average_score=Decimal('80.00'))
        before = list(self.enrollment.subject_registrations.values_list('id', 'class_subject_id'))
        revision = self.save_draft()
        self.assertEqual(self.client.get(self.url, self.scope()).status_code, 200)
        self.assertFalse(TermRegistrationPreparation.objects.exists())
        prepared = self.generate(revision)
        self.assertEqual(prepared.status_code, 200, prepared.data)
        row = prepared.data['students'][0]
        self.assertEqual(row['state'], 'NEEDS_REVIEW')
        self.assertEqual(set(row['selected_subjects']), {str(link.subject_id) for link in (self.maths, self.tech, self.french)})
        self.assertEqual(row['assessed_count'], 2)
        confirmation = self.confirm(revision, row, [str(link.subject_id) for link in (self.maths, self.tech, self.arabic)])
        self.assertEqual(confirmation.status_code, 200, confirmation.data)
        self.assertEqual(confirmation.data['students'][0]['state'], 'READY')
        refreshed = self.generate(revision)
        self.assertEqual(refreshed.data['students'][0], confirmation.data['students'][0])
        self.assertEqual(before, list(self.enrollment.subject_registrations.values_list('id', 'class_subject_id')))
        self.enrollment.refresh_from_db(); score.refresh_from_db(); result.refresh_from_db(); summary.refresh_from_db(); self.tech.refresh_from_db()
        self.assertTrue(self.enrollment.subjects_confirmed)
        self.assertTrue(self.enrollment.subjects_submitted)
        self.assertFalse(self.tech.is_compulsory)
        self.assertEqual(self.tech.required_for_tracks, [])
        self.assertEqual(score.status, 'SUBMITTED')
        self.assertEqual(score.score, Decimal('8.00'))
        self.assertEqual(result.status, 'PUBLISHED')
        self.assertEqual(result.total_score, Decimal('80.00'))
        self.assertEqual(summary.status, 'PUBLISHED')
        self.assertEqual(summary.average_score, Decimal('80.00'))
        self.assertEqual(StagedTermRegistration.objects.count(), 1)

    def test_activation_promotes_confirmed_staging_without_touching_legacy_or_scores(self):
        component = AssessmentComponent.objects.create(academic_session=self.session, academic_term=self.first, class_obj=self.class_obj, code='CA1', name='CA1', weight_percentage=Decimal('10.00'))
        score = StudentScore.objects.create(student_enrollment=self.enrollment, academic_term=self.first, subject=self.maths.subject, assessment_component=component, score=Decimal('8.00'), status='SUBMITTED')
        self.enrollment.refresh_from_db()
        legacy_before = list(self.enrollment.subject_registrations.values_list('id', 'class_subject_id'))
        legacy_confirmation_before = (
            self.enrollment.subjects_submitted,
            self.enrollment.subjects_confirmed,
        )
        revision = self.save_draft()
        prepared = self.generate(revision)
        row = prepared.data['students'][0]
        selected = [str(link.subject_id) for link in (self.maths, self.tech, self.french)]
        confirmed = self.confirm(revision, row, selected)
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        activated = self.client.post(self.activation_url, {**self.scope(), 'draft_revision': revision}, format='json')
        self.assertEqual(activated.status_code, 201, activated.data)
        self.assertTrue(activated.data['activated'])
        self.assertEqual(TermSubjectOffering.objects.filter(academic_term=self.second, class_obj=self.class_obj).count(), 4)
        live = TermStudentRegistration.objects.get(academic_term=self.second, student_enrollment=self.enrollment)
        self.assertEqual(live.status, TermStudentRegistration.Status.CONFIRMED)
        self.assertEqual(set(live.subjects.values_list('offering__subject_id', flat=True)), {self.maths.subject_id, self.tech.subject_id, self.french.subject_id})
        self.assertEqual(live.subjects.count(), 3)
        self.assertEqual(list(self.enrollment.subject_registrations.values_list('id', 'class_subject_id')), legacy_before)
        score.refresh_from_db()
        self.assertEqual(score.score, Decimal('8.00'))
        self.assertEqual(score.status, 'SUBMITTED')
        self.enrollment.refresh_from_db()
        self.assertEqual(
            (self.enrollment.subjects_submitted, self.enrollment.subjects_confirmed),
            legacy_confirmation_before,
            'Term activation must not alter legacy session-level confirmation flags.',
        )
        blocked_edit = self.confirm(revision, confirmed.data['students'][0], selected)
        self.assertEqual(blocked_edit.status_code, 409)
        blocked_refresh = self.generate(revision)
        self.assertEqual(blocked_refresh.status_code, 409)

    def test_activation_requires_every_student_to_be_confirmed(self):
        revision = self.save_draft()
        self.generate(revision)
        response = self.client.post(self.activation_url, {**self.scope(), 'draft_revision': revision}, format='json')
        self.assertEqual(response.status_code, 409)
        self.assertFalse(TermStudentRegistration.objects.filter(academic_term=self.second).exists())
        self.assertFalse(TermSubjectOffering.objects.filter(academic_term=self.second).exists())

    def test_current_or_assessed_term_cannot_prepare(self):
        revision = self.save_draft(self.first)
        self.assertEqual(self.generate(revision, self.first).status_code, 409)
        revision = self.save_draft()
        StudentResult.objects.create(student_enrollment=self.enrollment, academic_term=self.second, subject=self.maths.subject, status='DRAFT')
        self.assertEqual(self.generate(revision).status_code, 409)
        self.assertFalse(TermRegistrationPreparation.objects.exists())

    def test_cannot_bypass_required_or_group_limit_or_stale_revision(self):
        revision = self.save_draft()
        row = self.generate(revision).data['students'][0]
        self.assertEqual(self.confirm(revision, row, [str(self.maths.subject_id)]).status_code, 400)
        self.assertEqual(self.confirm(revision, row, [str(link.subject_id) for link in (self.maths, self.tech, self.french, self.arabic)]).status_code, 400)
        valid = [str(link.subject_id) for link in (self.maths, self.tech, self.french)]
        self.assertEqual(self.confirm(revision, row, valid).status_code, 200)
        self.assertEqual(self.confirm(revision, row, valid).status_code, 409)
        new_revision = self.save_draft()
        self.assertEqual(self.generate(revision).status_code, 409)
        self.assertEqual(self.generate(new_revision).status_code, 200)
        self.assertEqual(TermRegistrationPreparation.objects.count(), 2)
        self.assertEqual(StagedTermRegistration.objects.count(), 2)

    def test_new_enrollment_refresh_and_permissions(self):
        revision = self.save_draft()
        self.assertEqual(self.generate(revision).status_code, 200)
        new = self.enroll('NEW-STUDENT')
        result = self.client.get(self.url, self.scope())
        self.assertEqual(result.data['counts']['not_prepared'], 1)
        refreshed = self.generate(revision)
        self.assertEqual(refreshed.status_code, 200, refreshed.data)
        added = next(row for row in refreshed.data['students'] if row['enrollment'] == str(new.pk))
        self.assertIn(str(self.tech.subject_id), added['selected_subjects'])
        self.assertEqual(added['state'], 'NEEDS_REVIEW')
        self.assertEqual(StagedTermRegistration.objects.count(), 2)
        self.client.force_authenticate(new.student.user)
        self.assertEqual(self.client.get(self.url, self.scope()).status_code, 403)
        self.assertEqual(self.generate(revision).status_code, 403)

    def test_compulsory_only_preparation_auto_confirms_and_draft_score_locks(self):
        def compulsory_only(payload):
            for row in payload['subject_rules']:
                if row['subject'] in (str(self.french.subject_id), str(self.arabic.subject_id)):
                    row.update(is_offered=False, is_assessed=False, choice_group='', choice_group_min_select=0, choice_group_max_select=1)
        revision = self.save_draft(update=compulsory_only)
        response = self.generate(revision)
        self.assertEqual(response.status_code, 200, response.data)
        row = response.data['students'][0]
        self.assertEqual(row['state'], 'READY')
        self.assertEqual(set(row['selected_subjects']), {str(self.maths.subject_id), str(self.tech.subject_id)})
        component = AssessmentComponent.objects.create(academic_session=self.session, academic_term=self.second, class_obj=self.class_obj, code='CA1', name='CA1', weight_percentage=Decimal('10.00'))
        StudentScore.objects.create(student_enrollment=self.enrollment, academic_term=self.second, subject=self.maths.subject, assessment_component=component, score=Decimal('5.00'), status='DRAFT')
        self.assertEqual(self.generate(revision).status_code, 409)
        self.assertEqual(self.confirm(revision, row, row['selected_subjects']).status_code, 409)
