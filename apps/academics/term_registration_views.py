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
    Class, SchoolSettings, StagedTermRegistration, TermCurriculumDraft, TermCurriculumRelease,
    TermRegistrationPreparation, TermSubjectOffering, TermStudentRegistration,
    TermStudentSubject, Subject,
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


def _track_for_enrollment(class_obj, enrollment):
    # Junior Secondary uses one common curriculum across all arms/tracks.
    return 'GENERAL' if class_obj.education_level == Class.EducationLevel.JUNIOR_SECONDARY else enrollment.academic_track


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
            effective_track = _track_for_enrollment(class_obj, enrollment)
            issues = selection_issues(
                preparation.subject_rules, effective_track, selected,
                preparation.minimum_subject_count, preparation.minimum_subjects_by_track,
            )
            assessed = sum(r['is_assessed'] and r['subject'] in selected for r in preparation.subject_rules)
            if record.academic_track != effective_track:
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
            'track': _track_for_enrollment(class_obj, enrollment),
            'revision': record.revision if record else 0,
            'state': state,
            'selected_subjects': selected,
            'assessed_count': assessed,
            'issues': issues,
        })
    live_registrations = TermStudentRegistration.objects.filter(
        academic_term=term, student_enrollment__class_obj=class_obj,
    ).count()
    live_offerings = TermSubjectOffering.objects.filter(
        academic_term=term, class_obj=class_obj, is_active=True,
    ).count()
    return {
        'academic_session': str(term.session_id),
        'academic_term': str(term.pk),
        'class_obj': str(class_obj.pk),
        'class_name': class_obj.name,
        'term_name': term.get_name_display(),
        'draft_revision': draft.revision if draft else 0,
        'prepared': preparation is not None,
        'previous_preparation': prior and preparation is None,
        'live_curriculum': 'TERM' if TermCurriculumRelease.objects.filter(academic_term=term, class_obj=class_obj).exists() else 'SESSION',
        'live_registration_count': live_registrations,
        'live_offering_count': live_offerings,
        'activated': bool(live_registrations or live_offerings),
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
        if TermStudentRegistration.objects.filter(academic_term=term, student_enrollment__class_obj=class_obj).exists():
            return _conflict('Live term registrations already exist. Staged preparation cannot be refreshed after activation.')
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
            track = _track_for_enrollment(class_obj, enrollment)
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
        if TermStudentRegistration.objects.filter(academic_term=term, student_enrollment__class_obj=class_obj).exists():
            return _conflict('Live term registrations already exist. Staged selections are locked after activation.')
        preparation = _preparation(draft)
        enrollment = next((row for row in enrollments if row.pk == data['enrollment']), None)
        if not preparation or not enrollment:
            return _conflict('Student is not part of this preparation scope.')
        record = preparation.registrations.filter(student_enrollment=enrollment).first()
        if not record or record.academic_track != _track_for_enrollment(class_obj, enrollment) or record.revision != data['revision']:
            return _conflict('This student preparation changed. Refresh and review again.')
        selected = [str(value) for value in data['selected_subjects']]
        issues = selection_issues(
            preparation.subject_rules, _track_for_enrollment(class_obj, enrollment), selected,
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


class TermRegistrationActivationView(APIView):
    """Promote a fully reviewed preparation into live term registrations.

    This is deliberately separate from preparation and confirmation. It only
    creates term-scoped offerings/registrations and never edits legacy
    StudentEnrollmentSubject rows, teacher scores, results or session flags.
    """
    permission_classes = [IsAdminOrSuperAdmin]

    @transaction.atomic
    def post(self, request):
        serializer = PrepareSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        class_obj, term = _scope(data, lock=True)
        draft = _draft(class_obj, term, lock=True)
        if not draft or draft.revision != data['draft_revision']:
            return _conflict('The curriculum revision changed. Reload before activation.')
        enrollments = _enrollments(class_obj, term)
        blockers = _blockers(class_obj, term, draft, enrollments)
        if blockers:
            return _conflict(' '.join(blockers))
        preparation = _preparation(draft)
        if not preparation:
            return _conflict('Prepare student registrations before activation.')
        if not enrollments:
            return _conflict('There are no active student enrollments in this class and term to activate.')
        staged = list(preparation.registrations.select_related('student_enrollment').order_by('student_enrollment_id'))
        staged_by_id = {row.student_enrollment_id: row for row in staged}
        if len(staged_by_id) != len(enrollments) or set(staged_by_id) != {row.pk for row in enrollments}:
            return _conflict('The staged roster is incomplete. Refresh preparation before activation.')
        if any(not row.confirmed for row in staged):
            return _conflict('Every student must have a valid confirmed subject selection before activation.')
        if any(row.academic_track != _track_for_enrollment(class_obj, row.student_enrollment) for row in staged):
            return _conflict('A student academic track changed. Refresh and review the preparation before activation.')

        existing_regs = TermStudentRegistration.objects.filter(
            academic_term=term, student_enrollment__class_obj=class_obj,
        )
        if existing_regs.exists():
            return _conflict('Live term registrations already exist for this class and term. No records were changed; audit them before proceeding.')
        existing_offerings = TermSubjectOffering.objects.filter(academic_term=term, class_obj=class_obj)
        if existing_offerings.exists():
            return _conflict('Term subject offerings already exist for this class and term. Audit them before activation.')

        offered_rules = [row for row in preparation.subject_rules if row.get('is_offered')]
        subject_ids = {row['subject'] for row in offered_rules}
        subjects = {str(key): value for key, value in Subject.objects.in_bulk(subject_ids).items()}
        if len(subjects) != len(subject_ids) or any(not subjects[sid].is_active for sid in subject_ids):
            return _conflict('One or more curriculum subjects are missing or inactive. Reload and correct the curriculum.')

        registration_plans = []
        for enrollment in enrollments:
            staged_row = staged_by_id[enrollment.pk]
            selected = set(staged_row.selected_subjects)
            if not selected or selected - subject_ids:
                return _conflict(f'{enrollment.student} has an empty or invalid subject selection. No activation was completed.')
            issues = selection_issues(
                preparation.subject_rules, _track_for_enrollment(class_obj, enrollment),
                staged_row.selected_subjects, preparation.minimum_subject_count,
                preparation.minimum_subjects_by_track,
            )
            if issues:
                return _conflict(f'{enrollment.student}: ' + ' '.join(issues))
            registration_plans.append((enrollment, selected))

        offerings = {}
        for rule in offered_rules:
            subject_id = rule['subject']
            offering = TermSubjectOffering(
                academic_term=term,
                class_obj=class_obj,
                subject=subjects[subject_id],
                is_assessed=rule['is_assessed'],
                is_compulsory=rule['is_compulsory'],
                available_tracks=([] if class_obj.education_level == Class.EducationLevel.JUNIOR_SECONDARY else (rule['available_tracks'] or [])),
                required_for_tracks=(['GENERAL'] if class_obj.education_level == Class.EducationLevel.JUNIOR_SECONDARY and ('GENERAL' in (rule['required_for_tracks'] or []) or rule['is_compulsory']) else (rule['required_for_tracks'] or [])),
                choice_group=rule['choice_group'] or '',
                choice_group_min_select=rule['choice_group_min_select'],
                choice_group_max_select=rule['choice_group_max_select'],
                display_order=rule['display_order'],
                curriculum_revision=preparation.draft_revision,
                is_active=True,
            )
            offering.save()
            offerings[subject_id] = offering

        now = timezone.now()
        registrations = []
        for enrollment, selected in registration_plans:
            registration = TermStudentRegistration(
                academic_term=term,
                student_enrollment=enrollment,
                academic_track=_track_for_enrollment(class_obj, enrollment),
                status=TermStudentRegistration.Status.CONFIRMED,
                submitted_at=now,
                confirmed_at=now,
                confirmed_by=request.user,
                source='CURRICULUM',
            )
            registration.save()
            registrations.append((registration, selected))

        selections = []
        for registration, selected in registrations:
            for subject_id in selected:
                offering = offerings[subject_id]
                track = registration.academic_track
                if class_obj.education_level == Class.EducationLevel.JUNIOR_SECONDARY:
                    track = 'GENERAL'
                selections.append(TermStudentSubject(
                    registration=registration,
                    offering=offering,
                    is_compulsory_snapshot=(
                        offering.is_compulsory or track in (offering.required_for_tracks or [])
                    ),
                ))
        TermStudentSubject.objects.bulk_create(selections, batch_size=1000)

        response = _response(class_obj, term, draft, enrollments, [])
        response['activated'] = True
        response['live_registration_count'] = len(registrations)
        response['live_offering_count'] = len(offerings)
        response['activation_message'] = 'Term registrations prepared in live term tables. Production term score entry still requires a controlled release. Legacy session registrations, teacher scores and published results were not modified.'
        return Response(response, status=status.HTTP_201_CREATED)
