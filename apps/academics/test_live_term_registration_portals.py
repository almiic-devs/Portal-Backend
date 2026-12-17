"""Phase 4B: independent portal workflow, against the isolated test database."""
from datetime import date
from decimal import Decimal

from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from apps.accounts.models import Role, User
from apps.academics.models import (
    AcademicSession, AcademicTerm, Class, ClassSubject, Subject, TermCurriculumDraft,
    TermRegistrationPreparation, TermStudentRegistration, TermStudentSubject,
    TermSubjectOffering,
)
from apps.students.models import Student, StudentEnrollment, StudentGuardian, StudentEnrollmentSubject
from apps.examinations.models import AssessmentComponent, StudentScore, StudentResult, StudentTermSummary


class LiveTermRegistrationPortalTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.session = AcademicSession.objects.create(
            name='2099/2100', start_date=date(2099, 9, 1), end_date=date(2100, 7, 31),
        )
        self.first = AcademicTerm.objects.create(
            session=self.session, name='FIRST', start_date=date(2099, 9, 1), end_date=date(2099, 12, 18),
        )
        self.term = AcademicTerm.objects.create(
            session=self.session, name='SECOND', start_date=date(2100, 1, 11), end_date=date(2100, 4, 26),
        )
        self.class_obj = Class.objects.create(
            name='Pilot JSS1', code='P4B-JSS1', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.admin = User.objects.create_user(login_id='P4B-ADMIN', password='Test-password-123', is_superuser=True)
        self.student = self.user('STUDENT', 'P4B-STUDENT')
        self.other = self.user('STUDENT', 'P4B-OTHER')
        self.parent = self.user('PARENT', 'P4B-PARENT')
        self.staff = self.user('STAFF', 'P4B-STAFF')
        self.enrollment = self.enroll(self.student)
        self.other_enrollment = self.enroll(self.other)
        StudentGuardian.objects.create(student=self.enrollment.student, guardian=self.parent, relationship_type='FATHER')
        self.maths = self.offering('Mathematics', is_compulsory=True)
        self.french = self.offering('French', choice_group='Language', choice_group_min_select=1)
        self.arabic = self.offering('Arabic', choice_group='Language', choice_group_min_select=1)
        self.non_assessed = self.offering('Club', is_assessed=False)
        self.legacy = ClassSubject.objects.create(
            academic_session=self.session, class_obj=self.class_obj, subject=self.maths.subject,
            is_compulsory=True,
        )
        StudentEnrollmentSubject.objects.get_or_create(student_enrollment=self.enrollment, class_subject=self.legacy)
        StudentEnrollment.objects.filter(pk=self.enrollment.pk).update(subjects_confirmed=True, subjects_submitted=True)
        self.draft = TermCurriculumDraft.objects.create(academic_term=self.term, class_obj=self.class_obj, revision=1)
        self.preparation = TermRegistrationPreparation.objects.create(
            draft=self.draft, draft_revision=1, minimum_subject_count=2,
            subject_rules=[{'subject': str(o.subject_id), 'is_offered': True}
                           for o in (self.maths, self.french, self.arabic, self.non_assessed)],
        )
        self.pilot = override_settings(DEBUG=True, TERM_SUBJECT_SCORE_ENTRY_SCOPES=[f'{self.term.pk}:{self.class_obj.pk}'])
        self.pilot.enable()
        self.addCleanup(self.pilot.disable)
        self.url = reverse('academics:live-term-registration-detail', kwargs={'enrollment_id': self.enrollment.pk})
        self.roster_url = reverse('academics:live-term-registration-roster')

    def user(self, role, login):
        user = User.objects.create_user(login_id=login, password='Test-password-123')
        role_obj, _ = Role.objects.get_or_create(name=role)
        user.roles.add(role_obj)
        return user

    def enroll(self, user):
        student = Student.objects.create(user=user, first_name='Test', last_name=user.login_id)
        return StudentEnrollment.objects.create(
            student=student, academic_session=self.session, class_obj=self.class_obj,
            enrollment_date=date(2099, 9, 1),
        )

    def offering(self, name, **kwargs):
        subject = Subject.objects.create(name=name, code='P4B-' + name)
        return TermSubjectOffering.objects.create(
            academic_term=self.term, class_obj=self.class_obj, subject=subject, curriculum_revision=1, **kwargs,
        )

    def get(self, actor, term=None, url=None):
        self.client.force_authenticate(actor)
        response = self.client.get(url or self.url, {'academic_term': str((term or self.term).pk)})
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def post(self, actor, action, version, selected=None, term=None):
        self.client.force_authenticate(actor)
        payload = {'academic_term': str((term or self.term).pk), 'version': version, 'action': action}
        if selected is not None:
            payload['selected_subject_ids'] = [str(s.subject_id) for s in selected]
        return self.client.post(self.url, payload, format='json')

    def initialize(self, actor=None):
        actor = actor or self.student
        data = self.get(actor)
        response = self.post(actor, 'initialize', data['version'])
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def score(self, term):
        component = AssessmentComponent.objects.create(
            academic_session=self.session, academic_term=term, class_obj=self.class_obj,
            code='EXAM', name='Exam', category='EXAMINATION', maximum_score=100, weight_percentage=100,
        )
        return StudentScore.objects.create(
            student_enrollment=self.enrollment, academic_term=term, subject=self.maths.subject,
            assessment_component=component, score=Decimal('71.00'), status='SUBMITTED',
        )

    def test_read_only_initial_load_and_pilot_disabled_writes(self):
        data = self.get(self.student)
        self.assertEqual(data['status'], 'NOT_PREPARED')
        self.assertEqual(data['selected_subject_ids'], [str(self.maths.subject_id)])
        self.assertEqual(data['minimum_subject_count'], 2)
        self.assertFalse(TermStudentRegistration.objects.exists())
        with override_settings(DEBUG=False):
            self.assertFalse(self.get(self.student)['editable'])
            self.assertEqual(self.post(self.student, 'initialize', data['version']).status_code, 409)
        self.assertFalse(TermStudentRegistration.objects.exists())

    def test_student_parent_admin_lifecycle_preserves_legacy_scores_and_results(self):
        score = self.score(self.first)
        result = StudentResult.objects.create(
            student_enrollment=self.enrollment, academic_term=self.first, subject=self.maths.subject,
            total_score=71, status='PUBLISHED',
        )
        summary = StudentTermSummary.objects.create(
            student_enrollment=self.enrollment, academic_term=self.first, average_score=71, status='PUBLISHED',
        )
        legacy = list(self.enrollment.subject_registrations.values())
        data = self.initialize()
        self.assertEqual(data['status'], 'DRAFT')
        stale = data['version']
        saved = self.post(self.parent, 'save', stale, [self.maths, self.french, self.non_assessed])
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(self.post(self.student, 'save', stale, [self.maths, self.arabic]).status_code, 409)
        submitted = self.post(self.student, 'submit', saved.data['version'], [self.maths, self.french, self.non_assessed])
        self.assertEqual(submitted.status_code, 200, submitted.data)
        self.assertEqual(submitted.data['status'], 'SUBMITTED')
        self.assertEqual(self.post(self.student, 'confirm', submitted.data['version']).status_code, 403)
        self.assertEqual(self.post(self.parent, 'save', submitted.data['version'], [self.maths, self.arabic]).status_code, 409)
        confirmed = self.post(self.admin, 'confirm', submitted.data['version'])
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        self.assertEqual(confirmed.data['status'], 'CONFIRMED')
        self.assertEqual(self.post(self.admin, 'reopen', confirmed.data['version']).status_code, 409)
        registration = TermStudentRegistration.objects.get(academic_term=self.term, student_enrollment=self.enrollment)
        self.assertEqual(registration.confirmed_by, self.admin)
        self.assertEqual(set(registration.subjects.values_list('offering__subject_id', flat=True)),
                         {self.maths.subject_id, self.french.subject_id, self.non_assessed.subject_id})
        self.assertEqual(legacy, list(self.enrollment.subject_registrations.values()))
        self.enrollment.refresh_from_db(); score.refresh_from_db(); result.refresh_from_db(); summary.refresh_from_db()
        self.assertTrue(self.enrollment.subjects_submitted and self.enrollment.subjects_confirmed)
        self.assertEqual(score.score, Decimal('71.00'))
        self.assertEqual(score.status, 'SUBMITTED')
        self.assertEqual(result.status, 'PUBLISHED')
        self.assertEqual(summary.status, 'PUBLISHED')

    def test_rejects_invalid_choice_groups_and_missing_compulsory(self):
        data = self.initialize()
        token = data['version']
        self.assertEqual(self.post(self.student, 'submit', token, [self.maths]).status_code, 400)
        self.assertEqual(self.post(self.student, 'save', token, [self.maths, self.french, self.arabic]).status_code, 400)
        self.assertEqual(self.post(self.student, 'save', token, [self.french]).status_code, 400)
        self.assertEqual(self.post(self.student, 'save', token, [self.maths, self.maths]).status_code, 400)
        self.assertEqual(self.get(self.student)['version'], token)

    def test_return_to_draft_only_by_admin(self):
        data = self.initialize()
        submitted = self.post(self.student, 'submit', data['version'], [self.maths, self.french])
        self.assertEqual(submitted.status_code, 200, submitted.data)
        self.assertEqual(self.post(self.parent, 'reopen', submitted.data['version']).status_code, 403)
        reopened = self.post(self.admin, 'reopen', submitted.data['version'])
        self.assertEqual(reopened.status_code, 200, reopened.data)
        self.assertEqual(reopened.data['status'], 'DRAFT')
        self.assertEqual(self.post(self.parent, 'submit', reopened.data['version'], [self.maths, self.arabic]).status_code, 200)

    def test_permissions_and_roster_filters(self):
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(self.url, {'academic_term': str(self.term.pk)}).status_code, 404)
        self.assertEqual(self.post(self.other, 'initialize', 'invalid').status_code, 404)
        self.client.force_authenticate(self.staff)
        self.assertEqual(self.client.get(self.roster_url, {'academic_term': str(self.term.pk)}).status_code, 403)
        self.client.force_authenticate(self.parent)
        roster = self.client.get(self.roster_url, {'academic_term': str(self.term.pk)})
        self.assertEqual(roster.status_code, 200, roster.data)
        self.assertEqual(roster.data['count'], 1)
        self.assertEqual(roster.data['results'][0]['enrollment_id'], str(self.enrollment.pk))
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get(self.roster_url, {'academic_term': str(self.term.pk)}).status_code, 400)
        roster = self.client.get(self.roster_url, {'academic_term': str(self.term.pk),
            'class_obj': str(self.class_obj.pk), 'status': 'PENDING'})
        self.assertEqual(roster.data['count'], 2)

    def test_unreleased_and_migrated_terms_read_only(self):
        first = self.get(self.student, term=self.first)
        self.assertFalse(first['editable'])
        self.assertEqual(self.post(self.student, 'initialize', first['version'], term=self.first).status_code, 409)
        self.preparation.delete()
        data = self.get(self.student)
        self.assertFalse(data['editable'])
        self.assertEqual(self.post(self.student, 'initialize', data['version']).status_code, 409)
        self.assertFalse(TermStudentRegistration.objects.exists())

    def test_existing_teacher_scores_and_class_results_lock_term_registration(self):
        score = self.score(self.term)
        data = self.get(self.student)
        self.assertFalse(data['editable'])
        self.assertEqual(self.post(self.student, 'initialize', data['version']).status_code, 409)
        self.assertEqual(StudentScore.objects.get(pk=score.pk).score, Decimal('71.00'))
        StudentTermSummary.objects.create(student_enrollment=self.other_enrollment, academic_term=self.term, status='UNDER_REVIEW')
        data = self.get(self.student)
        self.assertTrue(any('Computed results' in b for b in data['blockers']))
        self.assertFalse(TermStudentRegistration.objects.exists())

    def test_late_admission_compulsory_only_auto_confirmation(self):
        TermSubjectOffering.objects.filter(academic_term=self.term).exclude(pk=self.maths.pk).delete()
        self.preparation.subject_rules = [{'subject': str(self.maths.subject_id), 'is_offered': True}]
        self.preparation.minimum_subject_count = 1
        self.preparation.save()
        StudentEnrollment.objects.filter(pk=self.enrollment.pk).update(enrollment_date=date(2100, 1, 12))
        data = self.initialize(self.parent)
        self.assertEqual(data['status'], 'CONFIRMED')
        self.assertEqual(data['selected_subject_ids'], [str(self.maths.subject_id)])
        self.assertEqual(TermStudentSubject.objects.count(), 1)
        self.assertEqual(self.post(self.parent, 'initialize', data['version']).status_code, 409)

    def test_legacy_class_change_does_not_orphan_term_registrations(self):
        data = self.initialize()
        new_class = Class.objects.create(name='Pilot JSS2', code='P4B-JSS2', education_level=Class.EducationLevel.JUNIOR_SECONDARY)
        self.client.force_authenticate(self.admin)
        url = reverse('students:student-enrollment-detail', args=[self.enrollment.pk])
        response = self.client.patch(url, {'class_obj': str(new_class.pk)}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.enrollment.refresh_from_db()
        self.assertEqual(self.enrollment.class_obj_id, self.class_obj.pk)
        self.assertEqual(self.get(self.student)['version'], data['version'])
