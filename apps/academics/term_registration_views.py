"""Admin-only preparation endpoints. No live registration or score writes."""
from collections import defaultdict

from django.db import transaction
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import IsAdminOrSuperAdmin
from apps.students.models import StudentEnrollment, StudentEnrollmentSubject
from apps.examinations.models import StudentScore, StudentResult, StudentTermSummary
from .models import (
    Class, SchoolSettings, StagedTermRegistration, TermCurriculumDraft,
    TermRegistrationPreparation,
)
from .term_curriculum import TRACKS, curriculum_summary
from .term_curriculum_views import ScopeSerializer, _scope, _source_rows
from .term_registration_rules import (
    automatic_confirmation, selection_issues, suggested_selection,
)


class PrepareSerializer(ScopeSerializer):
    draft_revision = serializers.IntegerField(min_value=1)


class ConfirmSerializer(PrepareSerializer):
    enrollment = serializers.UUIDField()
    revision = serializers.IntegerField(min_value=1)
    selected_subjects = serializers.ListField(child=serializers.UUIDField(), max_length=500)


def _enrollments(class_obj, term):
    return list(StudentEnrollment.objects.filter(
        academic_session_id=term.session_id, class_obj=class_obj,
        status__in=['ENROLLED', 'REPEATING'], enrollment_date__lte=term.end_date,
    ).select_related('student__user', 'class_arm').order_by(
        'student__last_name', 'student__first_name', 'id',
    ))


def _blockers(class_obj, term, draft, enrollments):
    blockers = []
    if term.is_current or term.start_date <= timezone.localdate() or SchoolSettings.objects.filter(current_term=term).exists():
        blockers.append('Only a future, not-yet-started term can be prepared. The current and previous terms remain unchanged.')
    score_scope = {'academic_term': term, 'student_enrollment__class_obj': class_obj}
    if any(model.objects.filter(**score_scope).exists() for model in (StudentScore, StudentResult, StudentTermSummary)):
        blockers.append('This class and term already have scores or results. Registration preparation is locked.')
    if not draft:
        blockers.append('Save a term curriculum draft first.')
        return blockers
    source = _source_rows(class_obj, term)
    for rule in draft.subject_rules:
        if rule['is_offered'] and not source.get(rule['subject'], {}).get('source_active'):
            blockers.append(f'{rule["subject_name"]}: the session offering is no longer active.')
    relevant = {enrollment.academic_track for enrollment in enrollments} | set(draft.minimum_subjects_by_track)
    if class_obj.education_level == Class.EducationLevel.SENIOR_SECONDARY:
        relevant.update(('SCIENCE', 'ARTS', 'COMMERCIAL'))
    else:
        relevant.add('GENERAL')
    if relevant - set(TRACKS):
        blockers.append('An enrollment has an unknown track.')
    summary = curriculum_summary(
        draft.subject_rules, draft.minimum_subject_count, draft.minimum_subjects_by_track,
        [track for track in TRACKS if track in relevant],
    )
    blockers.extend(summary['warnings'])
    return blockers


def _draft(class_obj, term, lock=False):
    queryset = TermCurriculumDraft.objects
    if lock:
        queryset = queryset.select_for_update()
    return queryset.filter(class_obj=class_obj, academic_term=term).first()


def _preparation(draft):
    if not draft:
        return None
    return TermRegistrationPreparation.objects.filter(draft=draft, draft_revision=draft.revision).first()


def _live_subjects(enrollments):
    selected = defaultdict(list)
    for enrollment_id, subject_id in StudentEnrollmentSubject.objects.filter(
        student_enrollment_id__in=[row.pk for row in enrollments],
        class_subject__is_active=True, class_subject__subject__is_active=True,
    ).values_list('student_enrollment_id', 'class_subject__subject_id'):
        selected[enrollment_id].append(str(subject_id))
    return selected


def _response(class_obj, term, draft, enrollments, blockers):
    preparation = _preparation(draft)
    prior = bool(draft and draft.registration_preparations.exists())
    staged = {r.student_enrollment_id: r for r in preparation.registrations.all()} if preparation else {}
    rows = []
    counts = {'ready': 0, 'needs_review': 0, 'not_prepared': 0, 'refresh_required': 0}
    for enrollment in enrollments:
        record = staged.get(enrollment.pk)
        state = 'NOT_PREPARED'
        issues = []
        selected = []
        assessed = 0
        if record:
            selected = record.selected_subjects
            issues = selection_issues(
                preparation.subject_rules, enrollment.academic_track, selected,
                preparation.minimum_subject_count, preparation.minimum_subjects_by_track,
            )
            assessed = sum(r['is_assessed'] and r['subject'] in selected for r in preparation.subject_rules)
            if record.academic_track != enrollment.academic_track:
                state = 'REFRESH_REQUIRED'
                issues.insert(0, 'Student track changed. Refresh the preparation before review.')
            else:
                state = 'READY' if record.confirmed and not issues else 'NEEDS_REVIEW'
        counts[state.lower()] += 1
        rows.append({
            'enrollment': str(enrollment.pk),
            'name': f'{enrollment.student.last_name}, {enrollment.student.first_name}',
            'admission_no': enrollment.student.user.login_id or '',
            'arm': enrollment.class_arm.name if enrollment.class_arm_id else '',
            'track': enrollment.academic_track,
            'revision': record.revision if record else 0,
            'state': state,
            'selected_subjects': selected,
            'assessed_count': assessed,
            'issues': issues,
        })
    return {
        'academic_session': str(term.session_id),
        'academic_term': str(term.pk),
        'class_obj': str(class_obj.pk),
        'class_name': class_obj.name,
        'term_name': term.get_name_display(),
        'draft_revision': draft.revision if draft else 0,
        'prepared': preparation is not None,
        'previous_preparation': prior and preparation is None,
        'live_curriculum': 'SESSION',
        'blockers': blockers,
        'counts': {**counts, 'total': len(rows)},
        'subject_rules': draft.subject_rules if draft else [],
        'minimum_subject_count': draft.minimum_subject_count if draft else 1,
        'minimum_subjects_by_track': draft.minimum_subjects_by_track if draft else {},
        'students': rows,
    }


def _conflict(message):
    return Response({'detail': message}, status=status.HTTP_409_CONFLICT)


class TermRegistrationPreparationView(APIView):
    permission_classes = [IsAdminOrSuperAdmin]

    def get(self, request):
        serializer = ScopeSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        class_obj, term = _scope(serializer.validated_data)
        draft = _draft(class_obj, term)
        enrollments = _enrollments(class_obj, term)
        return Response(_response(class_obj, term, draft, enrollments, _blockers(class_obj, term, draft, enrollments)))

    @transaction.atomic
    def post(self, request):
        serializer = PrepareSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        class_obj, term = _scope(data, lock=True)
        draft = _draft(class_obj, term, lock=True)
        if not draft or draft.revision != data['draft_revision']:
            return _conflict('The curriculum revision changed. Reload the workspace before preparing registrations.')
        enrollments = _enrollments(class_obj, term)
        blockers = _blockers(class_obj, term, draft, enrollments)
        if blockers:
            return _conflict(' '.join(blockers))
        # New revisions get independent snapshots, preserving earlier preparations.
        preparation, created = TermRegistrationPreparation.objects.get_or_create(
            draft=draft, draft_revision=draft.revision,
            defaults={
                'subject_rules': draft.subject_rules,
                'minimum_subject_count': draft.minimum_subject_count,
                'minimum_subjects_by_track': draft.minimum_subjects_by_track,
            },
        )
        existing = {r.student_enrollment_id: r for r in preparation.registrations.all()}
        live_subjects = _live_subjects(enrollments)
        previous = {}
        if created:
            previous_plan = draft.registration_preparations.filter(
                draft_revision__lt=draft.revision,
            ).order_by('-draft_revision').first()
            if previous_plan:
                previous = {r.student_enrollment_id: r.selected_subjects for r in previous_plan.registrations.all()}
        inserts = []
        changes = []
        for enrollment in enrollments:
            record = existing.get(enrollment.pk)
            track = enrollment.academic_track
            if record and record.academic_track == track:
                # Identical refresh must never overwrite an administrator's staged choices.
                continue
            seed = record.selected_subjects if record else previous.get(enrollment.pk, live_subjects[enrollment.pk])
            selected = suggested_selection(preparation.subject_rules, track, seed)
            confirmed = automatic_confirmation(
                preparation.subject_rules, track, selected,
                preparation.minimum_subject_count, preparation.minimum_subjects_by_track,
            )
            if record:
                record.selected_subjects = selected
                record.academic_track = track
                record.confirmed = confirmed
                record.revision += 1
                record.updated_at = timezone.now()
                changes.append(record)
            else:
                inserts.append(StagedTermRegistration(
                    preparation=preparation, student_enrollment=enrollment, academic_track=track,
                    selected_subjects=selected, confirmed=confirmed,
                ))
        StagedTermRegistration.objects.bulk_create(inserts, batch_size=500)
        if changes:
            StagedTermRegistration.objects.bulk_update(
                changes, ['selected_subjects', 'academic_track', 'confirmed', 'revision', 'updated_at'],
                batch_size=500,
            )
        return Response(_response(class_obj, term, draft, enrollments, []))

    @transaction.atomic
    def put(self, request):
        serializer = ConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        class_obj, term = _scope(data, lock=True)
        draft = _draft(class_obj, term, lock=True)
        if not draft or draft.revision != data['draft_revision']:
            return _conflict('The curriculum revision changed. Reload the workspace.')
        enrollments = _enrollments(class_obj, term)
        blockers = _blockers(class_obj, term, draft, enrollments)
        if blockers:
            return _conflict(' '.join(blockers))
        preparation = _preparation(draft)
        enrollment = next((row for row in enrollments if row.pk == data['enrollment']), None)
        if not preparation or not enrollment:
            return _conflict('Student is not part of this preparation scope.')
        record = preparation.registrations.filter(student_enrollment=enrollment).first()
        if not record or record.academic_track != enrollment.academic_track or record.revision != data['revision']:
            return _conflict('This student preparation changed. Refresh and review again.')
        selected = [str(value) for value in data['selected_subjects']]
        issues = selection_issues(
            preparation.subject_rules, enrollment.academic_track, selected,
            preparation.minimum_subject_count, preparation.minimum_subjects_by_track,
        )
        if issues:
            raise serializers.ValidationError({'selected_subjects': issues})
        # Stable ordering, without allowing a confirmation to invent subjects.
        selected_set = set(selected)
        record.selected_subjects = [row['subject'] for row in preparation.subject_rules if row['subject'] in selected_set]
        record.confirmed = True
        record.revision += 1
        record.save(update_fields=['selected_subjects', 'confirmed', 'revision', 'updated_at'])
        return Response(_response(class_obj, term, draft, enrollments, []))
