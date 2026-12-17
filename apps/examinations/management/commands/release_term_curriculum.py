"""Explicit, one-way production release of a prepared future class/term.

Run dry-run first; stop application/worker writes during the actual release.
No score, result, legacy registration, or term-registration row is rewritten.
"""
import json
from collections import defaultdict
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.academics.models import (
    AcademicTerm, Class, SchoolSettings, TermCurriculumRelease,
    TermRegistrationPreparation, TermStudentRegistration, TermStudentSubject,
    TermSubjectOffering,
)
from apps.academics.term_registration_rules import selection_issues
from apps.examinations.models import StudentTermSummary
from apps.examinations.term_subjects import ACTIVE_ENROLLMENT_STATUSES
from apps.examinations.management.commands.audit_term_curriculum_readiness import Command as ReadinessAudit


def check_release(term, class_obj):
    counts, blockers = ReadinessAudit.audit_class(term, class_obj)
    if term.is_current or term.start_date <= timezone.localdate() or SchoolSettings.objects.filter(current_term=term).exists():
        blockers.append('term_is_current_or_has_started')
    # Even a draft result or a score that happens to match the new roster
    # blocks release. This command is intentionally not a historical migration.
    if counts['saved_score_rows']:
        blockers.append('existing_teacher_scores')
    if counts['computed_subject_results']:
        blockers.append('existing_subject_results')
    if StudentTermSummary.objects.filter(academic_term=term, student_enrollment__class_obj=class_obj).exists():
        blockers.append('existing_term_summaries')
    offerings = list(TermSubjectOffering.objects.filter(academic_term=term, class_obj=class_obj).select_related('subject'))
    revisions = {o.curriculum_revision for o in offerings}
    prep = None
    if len(revisions) == 1:
        prep = TermRegistrationPreparation.objects.filter(
            draft__academic_term=term, draft__class_obj=class_obj,
            draft_revision=next(iter(revisions)),
        ).select_related('draft').first()
    if prep is None:
        blockers.append('no_single_matching_prepared_curriculum')
        return counts, blockers, prep
    if prep.draft.revision != prep.draft_revision:
        blockers.append('prepared_curriculum_is_not_latest_draft')
    try:
        rules = {r['subject']: r for r in prep.subject_rules if r['is_offered']}
        if set(rules) != {str(o.subject_id) for o in offerings}:
            blockers.append('term_offering_set_differs_from_preparation')
        junior = class_obj.education_level == Class.EducationLevel.JUNIOR_SECONDARY
        for offering in offerings:
            rule = rules.get(str(offering.subject_id))
            if rule is None:
                continue
            available = [] if junior else rule['available_tracks'] or []
            required = (
                ['GENERAL'] if junior and ('GENERAL' in (rule['required_for_tracks'] or []) or rule['is_compulsory'])
                else rule['required_for_tracks'] or []
            )
            if (
                not offering.is_active or not offering.subject.is_active
                or any(getattr(offering, field) != rule[field] for field in (
                    'is_assessed', 'is_compulsory', 'choice_group_min_select',
                    'choice_group_max_select', 'display_order',
                ))
                or offering.choice_group != (rule['choice_group'] or '')
                or set(offering.available_tracks) != set(available)
                or set(offering.required_for_tracks) != set(required)
            ):
                blockers.append(f'offering_differs_from_preparation:{offering.subject_id}')
        registrations = list(TermStudentRegistration.objects.filter(
            academic_term=term, student_enrollment__class_obj=class_obj,
            student_enrollment__academic_session_id=term.session_id,
            student_enrollment__status__in=ACTIVE_ENROLLMENT_STATUSES,
            status=TermStudentRegistration.Status.CONFIRMED,
        ))
        selections = defaultdict(list)
        for reg_id, subject_id in TermStudentSubject.objects.filter(
            registration_id__in=[r.pk for r in registrations],
        ).values_list('registration_id', 'offering__subject_id'):
            selections[reg_id].append(str(subject_id))
        for reg in registrations:
            issues = selection_issues(
                prep.subject_rules, reg.academic_track, selections[reg.pk],
                prep.minimum_subject_count, prep.minimum_subjects_by_track,
            )
            if issues:
                blockers.append(f'invalid_confirmed_selection:{reg.student_enrollment_id}: ' + ' '.join(issues))
    except (KeyError, TypeError, ValueError, AttributeError):
        # Invalid or old partial snapshots must never be treated as approved.
        blockers.append('invalid_preparation_snapshot')
    return counts, blockers, prep


class Command(BaseCommand):
    help = 'Dry-run or explicitly release one future class/term. No global activation or rollback switch.'

    def add_arguments(self, parser):
        parser.add_argument('--term', type=UUID, required=True)
        parser.add_argument('--class-id', type=UUID, required=True)
        parser.add_argument('--apply', action='store_true', help='Create the durable release marker.')
        parser.add_argument('--confirm', help='Exact term UUID:class UUID, required with --apply.')
        parser.add_argument('--actor', type=UUID, help='Active approving administrator user UUID, required with --apply.')

    def handle(self, *args, **options):
        scope = f"{options['term']}:{options['class_id']}"
        if options['apply'] and (options.get('confirm') != scope or not options.get('actor')):
            raise CommandError('--apply requires --confirm with the exact term UUID:class UUID and --actor with an administrator user UUID.')
        if not options['apply'] and (options.get('confirm') or options.get('actor')):
            raise CommandError('--confirm and --actor are only used with --apply.')
        with transaction.atomic():
            classes = Class.objects.select_for_update() if options['apply'] else Class.objects.all()
            class_obj = classes.filter(pk=options['class_id']).first()
            term = AcademicTerm.objects.filter(pk=options['term']).select_related('session').first()
            if class_obj is None or term is None:
                raise CommandError('Class or academic term not found.')
            actor = None
            if options['apply']:
                actor = User.objects.filter(pk=options['actor'], is_active=True).first()
                if actor is None or not (actor.is_superuser or actor.roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists()):
                    raise CommandError('The approving actor must be an active administrator.')
            existing = TermCurriculumRelease.objects.filter(academic_term=term, class_obj=class_obj).first()
            info = {'scope': scope, 'class': class_obj.name, 'term': str(term), 'start_date': str(term.start_date)}
            if existing:
                self.stdout.write(json.dumps({
                    **info, 'status': 'ALREADY_RELEASED', 'release_id': str(existing.pk),
                    'released_at': existing.created_at.isoformat(), 'records_changed': False,
                }, sort_keys=True))
                return
            counts, blockers, prep = check_release(term, class_obj)
            info.update(counts=counts, blockers=blockers)
            if not options['apply'] or blockers:
                self.stdout.write(json.dumps({
                    **info, 'status': 'BLOCKED' if blockers else 'READY_FOR_REVIEW',
                    'records_changed': False,
                }, sort_keys=True))
                if blockers:
                    raise CommandError('Release checks failed. No records changed.')
                return
            release = TermCurriculumRelease.objects.create(
                academic_term=term, class_obj=class_obj, preparation=prep, approved_by=actor,
                approved_by_identifier=actor.email or actor.login_id or str(actor.pk),
            )
            self.stdout.write(json.dumps({
                **info, 'status': 'RELEASED', 'release_id': str(release.pk),
                'records_changed': True, 'only_change': 'one curriculum release marker',
            }, sort_keys=True))
