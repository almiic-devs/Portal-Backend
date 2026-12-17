"""Integration tests: read-only evidence, partial releases and actual context switch."""
from datetime import date
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.academics.models import Class, SchoolSettings, TermCurriculumRelease, TermStudentRegistration, TermSubjectOffering
from apps.academics import test_controlled_term_curriculum_release as fixtures
from apps.examinations.models import GradingScale, StudentResult, StudentScore, StudentTermSummary
from apps.students.models import StudentEnrollment


@override_settings(DEBUG=False, TERM_SUBJECT_SCORE_ENTRY_SCOPES=[])
class TermTransitionAuditTests(TestCase):
    fixture = fixtures.ControlledTermCurriculumReleaseTests
    add_subject = fixture.add_subject
    enroll = fixture.enroll
    scope = fixture.scope
    save_draft = fixture.save_draft
    generate = fixture.generate
    confirm = fixture.confirm
    command = fixture.command

    def setUp(self):
        self.fixture.setUp(self)
        self.settings_row = SchoolSettings.objects.create(current_session=self.session, current_term=self.first)
        self.grading = GradingScale.objects.create(
            academic_session=self.session, education_level=self.class_obj.education_level,
            grade_letter='A', min_score=0, max_score=100, grade_point=5, remark='Test grade',
        )
        self.score = StudentScore.objects.create(
            academic_term=self.first, student_enrollment=self.enrollment, subject=self.french.subject,
            assessment_component=self.first_component, score=Decimal('87.00'), status='SUBMITTED',
        )
        self.result = StudentResult.objects.create(
            academic_term=self.first, student_enrollment=self.enrollment, subject=self.french.subject,
            total_score=Decimal('87.00'), status='PUBLISHED',
        )
        self.summary = StudentTermSummary.objects.create(
            academic_term=self.first, student_enrollment=self.enrollment, average_score=Decimal('87.00'),
            subjects_offered=1, status='PUBLISHED',
        )
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.baseline = Path(self.tmp.name) / 'baseline.json'

    def audit(self, **kwargs):
        output = StringIO()
        options = dict(session=self.session.name, from_term='FIRST', to_term='SECOND', stdout=output)
        options.update(kwargs)
        try:
            call_command('audit_term_transition', **options)
        finally:
            self.audit_output = output.getvalue()
        return json.loads(self.audit_output)

    def ready_baseline(self, encoding='utf-8'):
        self.command(apply=True)
        with patch('django.utils.timezone.localdate', return_value=date(2027, 1, 10)):
            report = self.audit(require_ready=True)
        self.assertEqual(report['status'], 'READY_FOR_SWITCH_REVIEW')
        self.baseline.write_text(json.dumps(report), encoding=encoding)
        return report

    def switch(self):
        self.settings_row.current_term = self.second
        self.settings_row.save()

    def post(self, **kwargs):
        with patch('django.utils.timezone.localdate', return_value=date(2027, 1, 11)):
            return self.audit(phase='after', baseline=str(self.baseline), **kwargs)

    def test_planning_audit_is_read_only_and_requires_release(self):
        initial = list(TermStudentRegistration.objects.values())
        report = self.audit()
        self.assertTrue(report['read_only'])
        self.assertEqual(report['status'], 'REVIEW_REQUIRED')
        self.assertIn('source_term_has_not_ended', report['global_blockers'])
        self.assertIn('target_class_releases_missing', report['global_blockers'])
        self.assertEqual(report['target_classes'][0]['status'], 'READY_FOR_RELEASE_REVIEW')
        self.assertFalse(TermCurriculumRelease.objects.exists())
        self.assertEqual(initial, list(TermStudentRegistration.objects.values()))
        self.assertEqual(self.audit()['fingerprints'], report['fingerprints'])
        with self.assertRaises(CommandError):
            self.audit(require_ready=True)
        self.settings_row.refresh_from_db()
        self.assertEqual(self.settings_row.current_term_id, self.first.pk)

    def test_real_settings_switch_and_exact_history_comparison(self):
        before = self.ready_baseline(encoding='utf-16')
        self.switch()
        after = self.post(require_ready=True)
        self.assertEqual(after['status'], 'VERIFIED_AFTER_SWITCH')
        self.assertTrue(after['baseline_comparison']['matches'])
        self.assertEqual(before['fingerprints'], after['fingerprints'])
        self.score.refresh_from_db()
        self.assertEqual(self.score.score, Decimal('87.00'))
        self.assertEqual(self.result.total_score, Decimal('87.00'))
        self.enrollment.refresh_from_db()
        self.assertTrue(self.enrollment.subjects_confirmed)
        url = reverse('academics:curriculum-navigation')
        self.assertEqual(self.client.get(url, self.scope(self.first)).data['mode'], 'SESSION')
        self.assertEqual(self.client.get(url, self.scope(self.second)).data['mode'], 'TERM')

    def test_modified_score_same_count_fails_post_comparison(self):
        self.ready_baseline()
        self.switch()
        StudentScore.objects.filter(pk=self.score.pk).update(score=Decimal('86.00'))
        report = self.post()
        self.assertEqual(report['status'], 'REVIEW_REQUIRED')
        self.assertIn('source_scores', report['baseline_comparison']['changed_sections'])
        self.assertIn('protected_records_changed_since_baseline', report['global_blockers'])
        with self.assertRaises(CommandError):
            self.post(require_ready=True)

    def test_baseline_wrong_scope_or_unready_rejected(self):
        self.ready_baseline()
        self.switch()
        baseline = json.loads(self.baseline.read_text())
        baseline['scope']['session_id'] = 'unrelated-session'
        self.baseline.write_text(json.dumps(baseline))
        with self.assertRaisesMessage(CommandError, 'exact same session'):
            self.post()
        with self.assertRaises(CommandError):
            self.audit(phase='after')
        with self.assertRaises(CommandError):
            self.audit(session='2025/2026')
        with self.assertRaises(CommandError):
            self.audit(to_term='THIRD')

    def test_partial_school_release_cannot_pass(self):
        self.command(apply=True)
        other = Class.objects.create(name='Other Class', code='OTHER4E', education_level=Class.EducationLevel.JUNIOR_SECONDARY)
        other_enrollment = self.enroll('PHASE4E-OTHER')
        StudentEnrollment.objects.filter(pk=other_enrollment.pk).update(class_obj=other)
        with patch('django.utils.timezone.localdate', return_value=date(2027, 1, 10)):
            report = self.audit()
        rows = {row['class_id']: row for row in report['target_classes']}
        self.assertEqual(rows[str(self.class_obj.pk)]['status'], 'RELEASED_AND_READY')
        self.assertEqual(rows[str(other.pk)]['status'], 'BLOCKED')
        self.assertIn('target_class_releases_missing', report['global_blockers'])

    def test_already_released_class_is_revalidated(self):
        self.command(apply=True)
        self.assignments[0].is_active = False
        self.assignments[0].save(update_fields=['is_active'])
        TermSubjectOffering.objects.filter(academic_term=self.second, subject=self.arabic.subject).update(is_assessed=False)
        report = self.audit()
        row = report['target_classes'][0]
        self.assertEqual(row['status'], 'BLOCKED')
        self.assertTrue(row['release_id'])
        self.assertIn('offering_differs_from_preparation', row['blockers'])
        self.assertIn('pairs_without_teacher_assignment', row['blockers'])

    def test_unfinished_source_and_unexpected_target_scores_are_reported(self):
        self.command(apply=True)
        StudentScore.objects.filter(pk=self.score.pk).update(status='DRAFT')
        StudentTermSummary.objects.filter(pk=self.summary.pk).update(status='UNDER_REVIEW')
        StudentResult.objects.filter(pk=self.result.pk).update(status='UNDER_REVIEW')
        StudentScore.objects.create(
            academic_term=self.second, student_enrollment=self.enrollment, subject=self.maths.subject,
            assessment_component=self.component, score=Decimal('10.00'), status='DRAFT',
        )
        report = self.audit()
        self.assertEqual(report['source_closure']['source_unsubmitted_score_rows'], 1)
        self.assertEqual(report['source_closure']['source_active_enrollments_without_issued_summary'], 1)
        self.assertEqual(report['source_closure']['source_scored_pairs_without_issued_result'], 1)
        self.assertEqual(report['target_existing_records']['scores'], 1)
        self.assertIn('target_already_has_academic_records_or_wrong_session_registrations', report['global_blockers'])
        self.assertEqual(StudentScore.objects.count(), 2)

    def test_after_requires_actual_current_term_switch(self):
        self.ready_baseline()
        report = self.post()
        self.assertIn('current_term_flag_mismatch', report['global_blockers'])
        self.assertIn('school_settings_current_context_mismatch', report['global_blockers'])
        self.assertTrue(report['baseline_comparison']['matches'])

    def test_grading_gaps_and_debug_are_reported(self):
        GradingScale.objects.filter(pk=self.grading.pk).update(min_score=40)
        report = self.audit()
        self.assertIn('grading_policy_requires_review', report['global_blockers'])
        self.assertEqual(report['grading_policy'][0]['uncovered_hundredth_percent_values'], 4000)
        self.assertEqual(report['grading_policy'][0]['effective_pass_mark'], '40.00')
        with override_settings(DEBUG=True):
            report = self.audit()
        self.assertIn('debug_enabled_not_production_mode', report['global_blockers'])
