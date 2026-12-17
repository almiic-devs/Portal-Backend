"""Production-mode release regression; exercise the real Phase 2 API."""
from datetime import date
from decimal import Decimal
from io import StringIO
import json
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.exceptions import ValidationError

from apps.accounts.models import Role, User
from apps.academics import test_term_registration_preparation as phase2
from apps.academics.models import (
    AcademicTerm, Class, TermCurriculumRelease, TermStudentRegistration, TermStudentSubject, TermSubjectOffering,
)
from apps.examinations.models import AssessmentComponent, GradingScale, StudentScore, StudentResult, StudentTermSummary
from apps.examinations.services import compute_class_term_results, record_bulk_student_scores, submit_subject_scores
from apps.examinations.term_subjects import term_curriculum_is_active, unavailable_score_entry_terms
from apps.staff.models import Staff, TeacherAssignment


@override_settings(DEBUG=False, TERM_SUBJECT_SCORE_ENTRY_SCOPES=[])
class ControlledTermCurriculumReleaseTests(TestCase):
    add_subject = phase2.TermRegistrationPreparationTests.add_subject
    enroll = phase2.TermRegistrationPreparationTests.enroll
    scope = phase2.TermRegistrationPreparationTests.scope
    save_draft = phase2.TermRegistrationPreparationTests.save_draft
    generate = phase2.TermRegistrationPreparationTests.generate
    confirm = phase2.TermRegistrationPreparationTests.confirm

    def setUp(self):
        phase2.TermRegistrationPreparationTests.setUp(self)
        self.component = AssessmentComponent.objects.create(
            academic_session=self.session, academic_term=self.second, class_obj=self.class_obj,
            category='EXAMINATION', code='EXAM', name='Exam', maximum_score=100, weight_percentage=100,
        )
        self.first_component = AssessmentComponent.objects.create(
            academic_session=self.session, academic_term=self.first, class_obj=self.class_obj,
            category='EXAMINATION', code='EXAM1', name='Exam', maximum_score=100, weight_percentage=100,
        )
        self.teacher = User.objects.create_user(login_id='RELEASE-TEACHER', password='Release-Test-Password-123')
        role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        self.teacher.roles.add(role)
        staff = Staff.objects.create(user=self.teacher, first_name='Release', last_name='Teacher', gender='FEMALE')
        self.assignments = [TeacherAssignment.objects.create(
            staff=staff, academic_session=self.session, class_obj=self.class_obj,
            subject=link.subject, assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
        ) for link in (self.maths, self.arabic, self.french, self.tech, self.history)]
        self.revision = self.save_draft()
        prepared = self.generate(self.revision)
        response = self.confirm(self.revision, prepared.data['students'][0], [
            str(link.subject_id) for link in (self.maths, self.tech, self.arabic)
        ])
        self.assertEqual(response.status_code, 200, response.data)
        response = self.client.post(self.activation_url, {**self.scope(), 'draft_revision': self.revision}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['live_curriculum'], 'SESSION')
        self.confirmation = f'{self.second.pk}:{self.class_obj.pk}'

    def command(self, apply=False, term=None, **kwargs):
        out = StringIO()
        options = {'term': (term or self.second).pk, 'class_id': self.class_obj.pk, 'stdout': out}
        if apply:
            options.update(apply=True, confirm=self.confirmation, actor=self.admin.pk)
        options.update(kwargs)
        try:
            call_command('release_term_curriculum', **options)
        finally:
            self.output = out.getvalue()
        return json.loads(self.output)

    def test_dry_run_and_exact_scope_production_marker(self):
        self.assertFalse(term_curriculum_is_active(self.second, self.class_obj))
        before = list(TermStudentSubject.objects.values())
        self.assertEqual(self.command()['status'], 'READY_FOR_REVIEW')
        self.assertFalse(TermCurriculumRelease.objects.exists())
        self.assertEqual(before, list(TermStudentSubject.objects.values()))
        self.assertEqual(self.command(apply=True)['status'], 'RELEASED')
        self.assertEqual(self.command(apply=True)['status'], 'ALREADY_RELEASED')
        release = TermCurriculumRelease.objects.get()
        self.assertEqual(release.approved_by, self.admin)
        self.assertTrue(term_curriculum_is_active(self.second, self.class_obj))
        self.assertFalse(term_curriculum_is_active(self.first, self.class_obj))
        other = Class.objects.create(name='Other JSS', code='OTHER', education_level=Class.EducationLevel.JUNIOR_SECONDARY)
        self.assertFalse(term_curriculum_is_active(self.second, other))
        self.assertEqual(before, list(TermStudentSubject.objects.values()))
        unavailable = unavailable_score_entry_terms(self.assignments)
        self.assertEqual(unavailable[self.assignments[0].pk], [])
        self.assertEqual(unavailable[self.assignments[3].pk], [str(self.second.pk)])
        self.assertEqual(unavailable[self.assignments[4].pk], [str(self.second.pk)])
        data = self.client.get(self.draft_url, self.scope()).data
        self.assertEqual(data['live_curriculum'], 'TERM')
        payload = {key: data[key] for key in ('academic_session', 'academic_term', 'class_obj', 'revision', 'minimum_subject_count', 'minimum_subjects_by_track', 'subject_rules')}
        self.assertEqual(self.client.put(self.draft_url, payload, format='json').status_code, 409)
        with patch('django.utils.timezone.localdate', return_value=date(2027, 6, 1)):
            self.assertTrue(term_curriculum_is_active(self.second, self.class_obj))
            self.assertEqual(self.command(apply=True)['status'], 'ALREADY_RELEASED')

    def test_apply_requires_exact_confirmation_and_active_admin(self):
        for kwargs in ({'confirm': 'wrong'}, {'actor': self.teacher.pk}, {'actor': None}):
            with self.assertRaises(CommandError):
                self.command(apply=True, **kwargs)
        self.assertFalse(TermCurriculumRelease.objects.exists())

    def test_no_release_of_current_term_or_scope_with_any_score(self):
        with self.assertRaises(CommandError):
            self.command(term=self.first)
        self.assertIn('term_is_current_or_has_started', self.output)
        StudentScore.objects.create(
            academic_term=self.second, student_enrollment=self.enrollment, subject=self.maths.subject,
            assessment_component=self.component, score=Decimal('10.00'), status='DRAFT',
        )
        with self.assertRaises(CommandError):
            self.command(apply=True)
        self.assertIn('existing_teacher_scores', self.output)
        self.assertFalse(TermCurriculumRelease.objects.exists())
        self.assertEqual(StudentScore.objects.count(), 1)

    def test_draft_result_or_summary_alone_blocks(self):
        result = StudentResult.objects.create(academic_term=self.second, student_enrollment=self.enrollment,
            subject=self.maths.subject, status='DRAFT')
        with self.assertRaises(CommandError):
            self.command(apply=True)
        self.assertIn('existing_subject_results', self.output)
        result.delete()
        StudentTermSummary.objects.create(academic_term=self.second, student_enrollment=self.enrollment, status='DRAFT')
        with self.assertRaises(CommandError):
            self.command(apply=True)
        self.assertIn('existing_term_summaries', self.output)
        self.assertFalse(TermCurriculumRelease.objects.exists())

    def test_missing_teacher_and_changed_offering_block_release(self):
        self.assignments[1].is_active = False
        self.assignments[1].save(update_fields=['is_active'])
        TermSubjectOffering.objects.filter(academic_term=self.second, subject=self.arabic.subject).update(is_assessed=False)
        with self.assertRaises(CommandError):
            self.command(apply=True)
        self.assertIn('offering_differs_from_preparation', self.output)
        TermSubjectOffering.objects.filter(academic_term=self.second, subject=self.arabic.subject).update(is_assessed=True)
        with self.assertRaises(CommandError):
            self.command(apply=True)
        self.assertIn('pairs_without_teacher_assignment', self.output)
        self.assertFalse(TermCurriculumRelease.objects.exists())

    def test_invalid_choice_and_missing_registration_block(self):
        reg = TermStudentRegistration.objects.get(academic_term=self.second)
        TermStudentSubject.objects.filter(registration=reg, offering__subject=self.arabic.subject).delete()
        with self.assertRaises(CommandError):
            self.command(apply=True)
        self.assertIn('invalid_confirmed_selection', self.output)
        reg.delete()
        with self.assertRaises(CommandError):
            self.command(apply=True)
        self.assertIn('missing_registrations', self.output)
        self.assertFalse(TermCurriculumRelease.objects.exists())

    def test_release_score_submission_and_computation_preserve_history(self):
        previous = StudentScore.objects.create(
            academic_term=self.first, student_enrollment=self.enrollment, subject=self.french.subject,
            assessment_component=self.first_component, score=Decimal('87.00'), status='SUBMITTED',
        )
        result = StudentResult.objects.create(
            academic_term=self.first, student_enrollment=self.enrollment, subject=self.french.subject,
            total_score=Decimal('87.00'), status='PUBLISHED',
        )
        summary = StudentTermSummary.objects.create(academic_term=self.first, student_enrollment=self.enrollment,
            average_score=Decimal('87.00'), status='PUBLISHED', subjects_offered=1)
        before = list(self.enrollment.subject_registrations.values())
        self.enrollment.refresh_from_db()
        flags = (self.enrollment.subjects_confirmed, self.enrollment.subjects_submitted)
        snapshots = [model.objects.filter(pk=row.pk).values().get() for model, row in (
            (StudentScore, previous), (StudentResult, result), (StudentTermSummary, summary)
        )]
        def save(link):
            return record_bulk_student_scores({
                'academic_term': self.second.pk, 'class_obj': self.class_obj.pk,
                'subject': link.subject_id, 'assessment_component': self.component.pk,
                'scores': [{'student_enrollment': self.enrollment.pk, 'score': Decimal('81.00')}],
            }, self.teacher)
        self.command(apply=True)
        with self.assertRaises(ValidationError):
            save(self.french)
        with self.assertRaises(ValidationError):
            save(self.tech)
        for link in (self.maths, self.arabic):
            save(link)
            self.assertEqual(submit_subject_scores(self.second.pk, self.class_obj.pk, link.subject_id, self.teacher), 1)
        GradingScale.objects.create(
            grade_letter='A', min_score=Decimal('0'), max_score=Decimal('100'),
            grade_point=Decimal('5'), remark='Excellent', is_active=True,
        )
        compute_class_term_results(self.second.pk, self.class_obj.pk, self.admin)
        self.assertEqual(set(StudentResult.objects.filter(academic_term=self.second).values_list('subject_id', flat=True)),
            {self.maths.subject_id, self.arabic.subject_id})
        self.assertEqual(StudentTermSummary.objects.get(academic_term=self.second).subjects_offered, 2)
        self.assertEqual(snapshots, [model.objects.filter(pk=row.pk).values().get() for model, row in (
            (StudentScore, previous), (StudentResult, result), (StudentTermSummary, summary)
        )])
        self.assertEqual(before, list(self.enrollment.subject_registrations.values()))
        self.enrollment.refresh_from_db()
        self.assertEqual(flags, (self.enrollment.subjects_confirmed, self.enrollment.subjects_submitted))

    def test_new_admission_can_be_prepared_by_admin_without_early_student_writes(self):
        late = self.enroll('RELEASE-LATE')
        role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STUDENT)
        late.student.user.roles.add(role)
        url = reverse('academics:live-term-registration-detail', kwargs={'enrollment_id': late.pk})
        scope = {'academic_term': str(self.second.pk)}
        self.client.force_authenticate(late.student.user)
        student = self.client.get(url, scope).data
        self.assertFalse(student['editable'])
        self.assertEqual(self.client.post(url, {**scope, 'action': 'initialize', 'version': student['version']}, format='json').status_code, 409)
        self.client.force_authenticate(self.admin)
        data = self.client.get(url, scope).data
        self.assertTrue(data['pre_release_admin'])
        self.assertTrue(data['editable'])
        self.assertFalse(data['pilot_enabled'])
        response = self.client.post(url, {**scope, 'action': 'initialize', 'version': data['version']}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        data = response.data
        response = self.client.post(url, {**scope, 'action': 'submit', 'version': data['version'],
            'selected_subject_ids': [str(link.subject_id) for link in (self.maths, self.tech, self.arabic)]
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.client.post(url, {**scope, 'action': 'confirm', 'version': response.data['version']}, format='json').status_code, 200)
        self.assertFalse(term_curriculum_is_active(self.second, self.class_obj))
        self.assertEqual(self.command(apply=True)['status'], 'RELEASED')

    def test_historical_import_cannot_extend_prepared_or_released_first_term(self):
        # Make the prepared future term the First Term of this fixture session.
        AcademicTerm.objects.filter(pk=self.first.pk).update(name='THIRD')
        AcademicTerm.objects.filter(pk=self.second.pk).update(name='FIRST')
        self.second.refresh_from_db()
        offerings = list(TermSubjectOffering.objects.filter(academic_term=self.second).values())
        selections = list(TermStudentSubject.objects.values())
        for released in (False, True):
            if released:
                self.command(apply=True)
            output = StringIO()
            call_command('migrate_current_first_term_registrations', apply=True,
                session=str(self.session.pk), class_id=str(self.class_obj.pk), stdout=output)
            self.assertIn("'protected_prepared_or_released_classes_skipped': 1", output.getvalue())
            self.assertEqual(offerings, list(TermSubjectOffering.objects.filter(academic_term=self.second).values()))
            self.assertEqual(selections, list(TermStudentSubject.objects.values()))
