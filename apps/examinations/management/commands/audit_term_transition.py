"""Phase 4E: read-only audit and before/after cutover evidence.

Never releases a class, changes the current term, publishes results, or
reconstructs historic records. Uses exact session + term codes, not guesses.
"""
from collections import Counter
import hashlib
import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.academics.models import (
    AcademicSession, AcademicTerm, Class, ClassSessionCurriculum, ClassSubject,
    SchoolSettings, TermCurriculumDraft, TermCurriculumRelease, TermRegistrationPreparation, TermStudentRegistration,
    TermStudentSubject, TermSubjectOffering,
)
from apps.examinations.management.commands.release_term_curriculum import check_release
from apps.examinations.models import (
    AssessmentComponent, GradingScale, PassMarkConfiguration, ReportCardVerificationRecord, ResultPublicationHold,
    ResultWorkflowAudit, ResultWorkflowStatus, ScoreCorrectionRequest,
    StudentResult, StudentScore, StudentTermSummary,
)
from apps.examinations.services import _load_grading_scales_for_scope, get_pass_mark_for_scope
from apps.examinations.term_subjects import ACTIVE_ENROLLMENT_STATUSES
from apps.staff.models import TeacherAssignment
from apps.students.models import StudentEnrollment, StudentEnrollmentSubject

SCHEMA_VERSION = 1
ISSUED = (ResultWorkflowStatus.PUBLISHED, ResultWorkflowStatus.LOCKED)


def fingerprint(queryset):
    """Hash exact stored fields in deterministic order without exporting marks or PII."""
    digest = hashlib.sha256()
    count = 0
    for row in queryset.order_by('pk').values().iterator(chunk_size=1000):
        digest.update(json.dumps(
            row, cls=DjangoJSONEncoder, sort_keys=True, ensure_ascii=False,
            separators=(',', ':'),
        ).encode('utf-8'))
        digest.update(b'\n')
        count += 1
    return {'rows': count, 'sha256': digest.hexdigest()}


def snapshot(session, source, target):
    """Cover source records, session-bound legacy rows, and target preparation."""
    term_scope = {'academic_term': source}
    legacy = {
        'session_enrollments': StudentEnrollment.objects.filter(academic_session=session),
        'session_student_subjects': StudentEnrollmentSubject.objects.filter(student_enrollment__academic_session=session),
        'session_class_subjects': ClassSubject.objects.filter(academic_session=session),
        'session_class_curricula': ClassSessionCurriculum.objects.filter(academic_session=session),
        'session_teacher_assignments': TeacherAssignment.objects.filter(academic_session=session),
        'applicable_grading_scales': GradingScale.objects.filter(Q(academic_session=session) | Q(academic_session__isnull=True)),
        'session_pass_marks': PassMarkConfiguration.objects.filter(academic_session=session),
    }
    source_rows = {
        'source_scores': StudentScore.objects.filter(**term_scope),
        'source_subject_results': StudentResult.objects.filter(**term_scope),
        'source_term_summaries': StudentTermSummary.objects.filter(**term_scope),
        'source_assessment_components': AssessmentComponent.objects.filter(**term_scope),
        'source_score_corrections': ScoreCorrectionRequest.objects.filter(student_score__academic_term=source),
        'source_publication_holds': ResultPublicationHold.objects.filter(**term_scope),
        'source_result_audits': ResultWorkflowAudit.objects.filter(**term_scope),
        'source_report_verification': ReportCardVerificationRecord.objects.filter(summary__academic_term=source),
        'source_term_offerings': TermSubjectOffering.objects.filter(**term_scope),
        'source_term_registrations': TermStudentRegistration.objects.filter(**term_scope),
        'source_term_selections': TermStudentSubject.objects.filter(registration__academic_term=source),
        'source_releases': TermCurriculumRelease.objects.filter(**term_scope),
        'source_curriculum_drafts': TermCurriculumDraft.objects.filter(**term_scope),
        'source_preparation_snapshots': TermRegistrationPreparation.objects.filter(draft__academic_term=source),
    }
    target_rows = {
        'target_term_offerings': TermSubjectOffering.objects.filter(academic_term=target),
        'target_term_registrations': TermStudentRegistration.objects.filter(academic_term=target),
        'target_term_selections': TermStudentSubject.objects.filter(registration__academic_term=target),
        'target_assessment_components': AssessmentComponent.objects.filter(academic_term=target),
        'target_releases': TermCurriculumRelease.objects.filter(academic_term=target),
        'target_curriculum_drafts': TermCurriculumDraft.objects.filter(academic_term=target),
        'target_preparation_snapshots': TermRegistrationPreparation.objects.filter(draft__academic_term=target),
    }
    return {key: fingerprint(qs) for key, qs in {**legacy, **source_rows, **target_rows}.items()}


def source_closure(source, enrollments):
    """Look at stored evidence, not today's potentially changed subject choices."""
    scoped = enrollments.filter(enrollment_date__lte=source.end_date)
    scores = StudentScore.objects.filter(academic_term=source)
    results = StudentResult.objects.filter(academic_term=source)
    summaries = StudentTermSummary.objects.filter(academic_term=source)
    # Historical rows remain checked even when the student's enrollment is
    # inactive. Missing summaries are assessed only for current active roster.
    published_counts = Counter(results.filter(status__in=ISSUED).values_list('student_enrollment_id', flat=True))
    summary_counts = list(summaries.filter(status__in=ISSUED).values_list('student_enrollment_id', 'subjects_offered'))
    saved_pairs = set(scores.values_list('student_enrollment_id', 'subject_id'))
    issued_pairs = set(results.filter(status__in=ISSUED).values_list('student_enrollment_id', 'subject_id'))
    issued_summary_ids = {enrollment_id for enrollment_id, _ in summary_counts}
    review = {
        'source_scored_pairs_without_issued_result': len(saved_pairs - issued_pairs),
        'source_issued_results_without_issued_summary': len({e for e, _ in issued_pairs} - issued_summary_ids),
        'active_source_enrollments': scoped.count(),
        'source_active_enrollments_without_issued_summary': scoped.exclude(
            pk__in=summaries.filter(status__in=ISSUED).values('student_enrollment_id')
        ).count(),
        'source_unsubmitted_score_rows': scores.exclude(status=StudentScore.ScoreSubmissionStatus.SUBMITTED).count(),
        'source_unissued_subject_results': results.exclude(status__in=ISSUED).count(),
        'source_unissued_term_summaries': summaries.exclude(status__in=ISSUED).count(),
        'source_incomplete_subject_results': results.filter(is_incomplete=True).count(),
        'source_issued_summary_subject_count_mismatches': sum(
            published_counts[enrollment_id] != count or count == 0
            for enrollment_id, count in summary_counts
        ),
        'source_pending_score_corrections': ScoreCorrectionRequest.objects.filter(
            student_score__academic_term=source, status=ScoreCorrectionRequest.Status.PENDING,
        ).count(),
        'source_scores_wrong_session': scores.exclude(student_enrollment__academic_session=source.session).count(),
        'source_results_wrong_session': results.exclude(student_enrollment__academic_session=source.session).count(),
        'source_summaries_wrong_session': summaries.exclude(student_enrollment__academic_session=source.session).count(),
        'source_scores_wrong_component_scope': scores.filter(
            ~Q(assessment_component__academic_term=source)
            | ~Q(assessment_component__academic_session=source.session)
            | (Q(assessment_component__class_obj__isnull=False)
               & ~Q(assessment_component__class_obj_id=F('student_enrollment__class_obj_id')))
        ).count(),
    }
    blockers = [key for key, value in review.items() if value and key != 'active_source_enrollments']
    return review, blockers


def load_baseline(path):
    try:
        # Windows PowerShell 5 may write redirected JSON as UTF-16; modern
        # PowerShell/bash generally write UTF-8. Accept BOMs for both formats.
        data = Path(path).read_bytes()
        encoding = 'utf-16' if data.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig'
        report = json.loads(data.decode(encoding))
        if not isinstance(report, dict):
            raise ValueError('Expected a JSON object.')
    except (OSError, ValueError, UnicodeError) as exc:
        raise CommandError(f'Cannot read baseline report: {exc}') from exc
    return report


def target_class_report(target, class_obj):
    """Reuse the same checks as the actual Phase 4C release operation."""
    release = TermCurriculumRelease.objects.filter(academic_term=target, class_obj=class_obj).first()
    counts, blockers, preparation = check_release(target, class_obj)
    blockers = list(blockers)
    if release:
        # Already-approved release markers can be re-audited after their term
        # starts. The no-new-target-scores/result checks are intentionally kept:
        # the post-cutover audit must run before opening target score entry.
        blockers = [key for key in blockers if key != 'term_is_current_or_has_started']
        if preparation is None or release.preparation_id != preparation.pk:
            blockers.append('release_preparation_mismatch')
    # No per-student identifiers should appear in the shareable audit output.
    codes = Counter(str(blocker).split(':', 1)[0] for blocker in blockers)
    status = (
        'BLOCKED' if codes else 'RELEASED_AND_READY' if release else 'READY_FOR_RELEASE_REVIEW'
    )
    return {
        'class': class_obj.name,
        'class_id': str(class_obj.pk),
        'release_id': str(release.pk) if release else None,
        'status': status,
        'counts': counts,
        'blockers': dict(sorted(codes.items())),
    }


def grading_readiness(session, levels):
    """Match the result service's scope fallbacks and check cent-level coverage."""
    rows = []
    for level in sorted(set(levels)):
        scales = _load_grading_scales_for_scope(session, level)
        covered = set()
        by_scope = {}
        invalid = overlaps = 0
        for scale in scales:
            low = int(scale.min_score * 100)
            high = int(scale.max_score * 100)
            if low < 0 or high > 10000 or low > high or not scale.grade_letter.strip():
                invalid += 1
                continue
            values = set(range(low, high + 1))
            scope_covered = by_scope.setdefault((scale.academic_session_id, scale.education_level), set())
            if scope_covered & values:
                overlaps += 1
            scope_covered.update(values)
            covered.update(values)
        pass_mark = get_pass_mark_for_scope(session, level)
        rows.append({
            'education_level': level,
            'applicable_active_grade_ranges': len(scales),
            'uncovered_hundredth_percent_values': 10001 - len(covered),
            'invalid_grade_ranges': invalid,
            'overlapping_ranges_in_same_scope': overlaps,
            'effective_pass_mark': str(pass_mark),
            'pass_mark_in_range': 0 <= pass_mark <= 100,
            'pass_mark_is_explicit': PassMarkConfiguration.objects.filter(
                academic_session=session, education_level=level,
            ).exists(),
        })
    return rows


def transition_report(session, source, target, phase, baseline):
    today = timezone.localdate()
    expected = source if phase == 'before' else target
    blockers = []
    if settings.DEBUG:
        blockers.append('debug_enabled_not_production_mode')
    if list(AcademicSession.objects.filter(is_current=True).values_list('pk', flat=True)) != [session.pk]:
        blockers.append('current_session_flag_mismatch')
    if list(AcademicTerm.objects.filter(is_current=True).values_list('pk', flat=True)) != [expected.pk]:
        blockers.append('current_term_flag_mismatch')
    settings_rows = list(SchoolSettings.objects.values_list('current_session_id', 'current_term_id'))
    if settings_rows != [(session.pk, expected.pk)]:
        blockers.append('school_settings_current_context_mismatch')
    if today <= source.end_date:
        blockers.append('source_term_has_not_ended')
    if today > target.end_date:
        blockers.append('target_term_has_ended')

    active = StudentEnrollment.objects.filter(academic_session=session, status__in=ACTIVE_ENROLLMENT_STATUSES)
    # Include active enrollments in inactive classes or with future-dated
    # admission too: report the anomaly instead of silently omitting it.
    classes = Class.objects.filter(pk__in=active.values('class_obj_id')).order_by('display_order', 'name', 'pk')
    class_rows = [target_class_report(target, c) for c in classes]
    grade_rows = grading_readiness(session, [c.education_level for c in classes])
    if any(row['uncovered_hundredth_percent_values'] or row['invalid_grade_ranges']
           or row['overlapping_ranges_in_same_scope'] or not row['pass_mark_in_range']
           for row in grade_rows):
        blockers.append('grading_policy_requires_review')
    if not class_rows:
        blockers.append('no_active_enrolled_classes')
    if any(row['status'] == 'BLOCKED' for row in class_rows):
        blockers.append('target_classes_require_review')
    if any(not row['release_id'] for row in class_rows):
        blockers.append('target_class_releases_missing')
    if active.filter(Q(class_arm__is_active=False) | (
        Q(class_arm__isnull=False) & ~Q(class_arm__class_obj_id=F('class_obj_id'))
    )).exists():
        blockers.append('active_enrollment_arm_mismatch_or_inactive')
    target_counts = {
        'scores': StudentScore.objects.filter(academic_term=target).count(),
        'subject_results': StudentResult.objects.filter(academic_term=target).count(),
        'term_summaries': StudentTermSummary.objects.filter(academic_term=target).count(),
        'wrong_session_registrations': TermStudentRegistration.objects.filter(academic_term=target).exclude(
            student_enrollment__academic_session=session
        ).count(),
    }
    if any(target_counts.values()):
        blockers.append('target_already_has_academic_records_or_wrong_session_registrations')
    closure, source_blockers = source_closure(source, active)
    blockers.extend(source_blockers)
    scope = {
        'session': session.name, 'session_id': str(session.pk),
        'from_term': source.name, 'from_term_id': str(source.pk),
        'to_term': target.name, 'to_term_id': str(target.pk),
    }
    evidence = snapshot(session, source, target)
    comparison = None
    if phase == 'after':
        if (
            baseline.get('schema_version') != SCHEMA_VERSION
            or baseline.get('phase') != 'before'
            or baseline.get('status') != 'READY_FOR_SWITCH_REVIEW'
            or baseline.get('scope') != scope
            or not isinstance(baseline.get('fingerprints'), dict)
            or set(baseline['fingerprints']) != set(evidence)
        ):
            raise CommandError('Use a READY_FOR_SWITCH_REVIEW baseline for the exact same session and terms.')
        changed = [key for key in sorted(evidence) if evidence[key] != baseline['fingerprints'][key]]
        comparison = {'matches': not changed, 'changed_sections': changed}
        if changed:
            blockers.append('protected_records_changed_since_baseline')
    status = (
        'REVIEW_REQUIRED' if blockers else
        'VERIFIED_AFTER_SWITCH' if phase == 'after' else 'READY_FOR_SWITCH_REVIEW'
    )
    return {
        'schema_version': SCHEMA_VERSION,
        'phase': phase,
        'status': status,
        'read_only': True,
        'scope': scope,
        'date_checked': str(today),
        'source_end_date': str(source.end_date),
        'target_start_date': str(target.start_date),
        'target_end_date': str(target.end_date),
        'global_blockers': sorted(set(blockers)),
        'source_closure': closure,
        'target_existing_records': target_counts,
        'target_classes': class_rows,
        'grading_policy': grade_rows,
        'fingerprints': evidence,
        'baseline_comparison': comparison,
        'notice': 'Read-only evidence, not automatic activation approval. Run during a maintenance window.',
    }


class Command(BaseCommand):
    help = 'Read-only school-wide term-transition audit and protected-record comparison.'

    def add_arguments(self, parser):
        parser.add_argument('--session', required=True, help='Exact session name, e.g. 2026/2027')
        parser.add_argument('--from-term', required=True, choices=['FIRST', 'SECOND'])
        parser.add_argument('--to-term', required=True, choices=['SECOND', 'THIRD'])
        parser.add_argument('--phase', choices=['before', 'after'], default='before')
        parser.add_argument('--baseline', help='Path to the final BEFORE JSON report; required for after')
        parser.add_argument('--require-ready', action='store_true', help='Exit nonzero when any review is needed.')

    def handle(self, *args, **options):
        phase = options['phase']
        if (phase == 'after') != bool(options.get('baseline')):
            raise CommandError('--baseline is required for after and must not be used for before.')
        if (options['from_term'], options['to_term']) not in {('FIRST', 'SECOND'), ('SECOND', 'THIRD')}:
            raise CommandError('Only an adjacent forward transition in the same session is supported.')
        baseline = load_baseline(options['baseline']) if phase == 'after' else None

        # Read a consistent PostgreSQL snapshot without allowing writes.
        # In a nested transaction (e.g. Django TestCase) the caller owns its
        # isolation level. The command itself only performs queries.
        outermost = not connection.in_atomic_block
        with transaction.atomic():
            if outermost and connection.vendor == 'postgresql':
                with connection.cursor() as cursor:
                    cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            try:
                session = AcademicSession.objects.get(name=options['session'])
                source = AcademicTerm.objects.get(session=session, name=options['from_term'])
                target = AcademicTerm.objects.get(session=session, name=options['to_term'])
            except (AcademicSession.DoesNotExist, AcademicTerm.DoesNotExist) as exc:
                raise CommandError('Exact session or term not found; no records changed.') from exc
            if source.end_date >= target.start_date:
                raise CommandError('Term dates overlap or are out of order; review academic calendar.')
            report = transition_report(session, source, target, phase, baseline)
        self.stdout.write(json.dumps(report, cls=DjangoJSONEncoder, indent=2, sort_keys=True))
        if report['status'] == 'REVIEW_REQUIRED' and options['require_ready']:
            raise CommandError('Transition review required. No records changed.')
