"""Controlled writes to live term registrations, separate from legacy and staging.

Reads never create registrations. All writes use an exact term, an authorized
enrollment, the released curriculum revision and an optimistic version token.
Confirmed registrations and academic history are deliberately immutable here.
"""
import hashlib
import json

from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.examinations.models import StudentScore, StudentResult, StudentTermSummary
from apps.examinations.term_subjects import ACTIVE_ENROLLMENT_STATUSES, term_curriculum_is_active
from apps.students.models import StudentEnrollment, StudentEnrollmentSubject
from .models import (
    AcademicTerm, Class, SchoolSettings, TermRegistrationPreparation, TermStudentRegistration,
    TermStudentSubject, TermSubjectOffering,
)
from .term_curriculum import required_for_track
from .term_registration_rules import (
    automatic_confirmation, eligible_rules, selection_issues, suggested_selection,
)

REG = TermStudentRegistration.Status


def is_admin(user):
    return user.is_superuser or user.roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists()


def authorized_enrollments(user):
    qs = StudentEnrollment.objects.all()
    if is_admin(user):
        return qs
    roles = set(user.roles.values_list('name', flat=True))
    if not roles.intersection({'STUDENT', 'PARENT'}):
        raise PermissionDenied('Only student, linked parent and administrator accounts can access term registrations.')
    scope = Q(pk__in=[])
    if 'STUDENT' in roles:
        scope |= Q(student__user=user)
    if 'PARENT' in roles:
        # Use a subquery instead of DISTINCT, so detail writes can lock the
        # enrollment on PostgreSQL without FOR UPDATE / DISTINCT conflicts.
        from apps.students.models import StudentGuardian
        scope |= Q(student_id__in=StudentGuardian.objects.filter(guardian=user).values('student_id'))
    return qs.filter(scope)


def effective_track(enrollment):
    if enrollment.class_obj.education_level == Class.EducationLevel.JUNIOR_SECONDARY:
        return 'GENERAL'
    return enrollment.academic_track


class Scope(serializers.Serializer):
    academic_term = serializers.UUIDField()
    class_obj = serializers.UUIDField(required=False)


class Mutation(Scope):
    version = serializers.CharField(max_length=64)
    action = serializers.ChoiceField(choices=['initialize', 'save', 'submit', 'confirm', 'reopen'])
    selected_subject_ids = serializers.ListField(
        child=serializers.UUIDField(), max_length=500, required=False,
    )


class TermRosterPagination(PageNumberPagination):
    page_size = 20
    max_page_size = 20


def _row(enrollment, registration):
    return {
        'enrollment_id': str(enrollment.pk),
        'student_name': str(enrollment.student),
        'student_login_id': enrollment.student.user.login_id,
        'class_id': str(enrollment.class_obj_id),
        'class_name': enrollment.class_obj.name,
        'class_arm_name': enrollment.class_arm.name if enrollment.class_arm_id else '',
        'academic_track': registration.academic_track if registration else effective_track(enrollment),
        'status': registration.status if registration else 'NOT_PREPARED',
        'pilot_enabled': False,  # filled by the caller with the explicit term
    }


class LiveTermRegistrationRosterView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        serializer = Scope(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        qs = authorized_enrollments(request.user)
        term = get_object_or_404(AcademicTerm, pk=data['academic_term'])
        if is_admin(request.user) and not data.get('class_obj'):
            raise ValidationError({'class_obj': 'Select a class to review term registrations.'})
        registrations = TermStudentRegistration.objects.filter(academic_term=term)
        qs = qs.filter(academic_session_id=term.session_id).filter(
            Q(status__in=ACTIVE_ENROLLMENT_STATUSES, enrollment_date__lte=term.end_date)
            | Q(pk__in=registrations.values('student_enrollment_id')),
        )
        if data.get('class_obj'):
            qs = qs.filter(class_obj_id=data['class_obj'])
        filter_status = request.query_params.get('status', '')
        if filter_status == 'PENDING':
            qs = qs.exclude(pk__in=registrations.filter(status=REG.CONFIRMED).values('student_enrollment_id'))
        elif filter_status == 'CONFIRMED':
            qs = qs.filter(pk__in=registrations.filter(status=REG.CONFIRMED).values('student_enrollment_id'))
        elif filter_status:
            raise ValidationError({'status': 'Unknown registration filter.'})
        qs = qs.select_related('student__user', 'class_obj', 'class_arm').order_by(
            'class_obj__display_order', 'class_arm__name', 'student__last_name', 'student__first_name', 'pk',
        )
        paginator = TermRosterPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        by_enrollment = {r.student_enrollment_id: r for r in registrations.filter(
            student_enrollment_id__in=[e.pk for e in page],
        )}
        rows = []
        for enrollment in page:
            row = _row(enrollment, by_enrollment.get(enrollment.pk))
            row['pilot_enabled'] = term_curriculum_is_active(term, enrollment.class_obj)
            rows.append(row)
        return paginator.get_paginated_response(rows)


def _detail(term, enrollment, *, admin=False):
    registration = TermStudentRegistration.objects.filter(
        academic_term=term, student_enrollment=enrollment,
    ).first()
    track = effective_track(enrollment)
    offerings = list(TermSubjectOffering.objects.filter(
        academic_term=term, class_obj=enrollment.class_obj,
    ).select_related('subject').order_by('display_order', 'subject__name', 'pk'))
    selected_rows = list(registration.subjects.select_related('offering__subject').order_by(
        'offering__display_order', 'offering__subject__name', 'pk',
    )) if registration else []
    selected = [str(r.offering.subject_id) for r in selected_rows]
    revisions = {r.curriculum_revision for r in offerings}
    preparation = None
    if len(revisions) == 1:
        preparation = TermRegistrationPreparation.objects.filter(
            draft__academic_term=term, draft__class_obj=enrollment.class_obj,
            draft_revision=next(iter(revisions)),
        ).first()
    # Never infer a released term minimum from mutable session rules. The
    # imported First Term has no release snapshot and remains read-only.
    snapshot_ok = bool(preparation and offerings and
        {r['subject'] for r in preparation.subject_rules if r['is_offered']} ==
        {str(r.subject_id) for r in offerings if r.is_active and r.subject.is_active})
    minimum = preparation.minimum_subject_count if preparation else None
    overrides = preparation.minimum_subjects_by_track if preparation else {}
    rules = [
        {
            'subject': str(r.subject_id), 'subject_name': r.subject.name,
            'subject_code': r.subject.code,
            'is_offered': r.is_active and r.subject.is_active,
            'is_assessed': r.is_assessed, 'is_compulsory': r.is_compulsory,
            'available_tracks': [] if enrollment.class_obj.education_level == Class.EducationLevel.JUNIOR_SECONDARY else r.available_tracks,
            'required_for_tracks': r.required_for_tracks,
            'choice_group': r.choice_group,
            'choice_group_min_select': r.choice_group_min_select,
            'choice_group_max_select': r.choice_group_max_select,
        }
        for r in offerings
    ]
    eligible = eligible_rules(rules, track)
    allowed_ids = {r['subject'] for r in eligible}
    if registration is None and snapshot_ok:
        previous = StudentEnrollmentSubject.objects.filter(student_enrollment=enrollment).values_list(
            'class_subject__subject_id', flat=True,
        )
        selected = suggested_selection(rules, track, [str(v) for v in previous])
    issues = selection_issues(rules, track, selected, minimum, overrides) if snapshot_ok else []
    blockers = []
    pilot = term_curriculum_is_active(term, enrollment.class_obj)
    # If a student joins after Phase 2 promotion but before production
    # release, administrators can finish that student's independent roster.
    # This does not turn on the score/analytics/results pathway or give
    # student/parent accounts early write access.
    class_scope = dict(academic_term=term, student_enrollment__academic_session_id=term.session_id,
                       student_enrollment__class_obj_id=enrollment.class_obj_id)
    pre_release_admin = bool(
        not pilot and admin and snapshot_ok and not term.is_current
        and term.start_date > timezone.localdate()
        and preparation.draft.revision == preparation.draft_revision
        and preparation.registrations.filter(confirmed=True).exists()
        and not SchoolSettings.objects.filter(current_term=term).exists()
        and not StudentScore.objects.filter(**class_scope).exists()
    )
    if not pilot and not pre_release_admin:
        blockers.append('Term registration editing is disabled until this class and term are explicitly released.')
    if not snapshot_ok:
        blockers.append('No matching released term curriculum snapshot. Imported or unconfigured terms are read-only.')
    if term.end_date < timezone.localdate():
        blockers.append('This academic term has ended.')
    if (enrollment.status not in ACTIVE_ENROLLMENT_STATUSES or enrollment.enrollment_date > term.end_date
        or not enrollment.class_obj.is_active or (enrollment.class_arm_id and not enrollment.class_arm.is_active)):
        blockers.append('The enrollment is not active for this term.')
    if registration and (
        registration.academic_track != track
        or any(r.offering.class_obj_id != enrollment.class_obj_id or r.offering.academic_term_id != term.pk for r in selected_rows)
    ):
        blockers.append('The enrollment class or track differs from its existing term registration. Administrator reconciliation is required.')
    if registration and registration.status == REG.CONFIRMED:
        blockers.append('This registration is confirmed and locked.')
    if StudentScore.objects.filter(academic_term=term, student_enrollment=enrollment).exists():
        blockers.append('Teacher scores already exist for this student and term.')
    if StudentResult.objects.filter(**class_scope).exists() or StudentTermSummary.objects.filter(**class_scope).exists():
        blockers.append('Computed results already exist for this class and term. The roster cannot be changed here.')
    row = _row(enrollment, registration)
    # Include the complete scope, selection, rules and record revision in the
    # token. A stale browser cannot overwrite another parent/admin's changes.
    token = hashlib.sha256(json.dumps({
        'term': str(term.pk), 'enrollment': str(enrollment.pk), 'class': row['class_id'],
        'track': track, 'status': row['status'], 'selected': sorted(selected),
        'rules': rules, 'minimum': minimum, 'overrides': overrides,
        'revision': registration.updated_at.isoformat() if registration else None,
    }, sort_keys=True).encode()).hexdigest()
    response = {
        **row, 'academic_term': str(term.pk), 'academic_term_name': term.get_name_display(),
        'pilot_enabled': pilot, 'pre_release_admin': pre_release_admin, 'version': token, 'editable': not blockers,
        'blockers': blockers, 'minimum_subject_count': overrides.get(track, minimum),
        'selected_subject_ids': selected,
        'subjects': [
            {**r, 'eligible': r['subject'] in allowed_ids, 'required': required_for_track(r, track) and r['is_offered']}
            for r in rules
        ],
        'recorded_subjects': [
            {'subject': str(r.offering.subject_id), 'name': r.offering.subject.name,
             'code': r.offering.subject.code, 'is_assessed': r.offering.is_assessed}
            for r in selected_rows
        ],
        'validation_errors': issues,
    }
    return response, registration, offerings, rules, minimum, overrides, track


def _conflict(message):
    return Response({'detail': message}, status=status.HTTP_409_CONFLICT)


class LiveTermRegistrationDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, enrollment_id):
        serializer = Scope(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        term = get_object_or_404(AcademicTerm, pk=serializer.validated_data['academic_term'])
        enrollment = get_object_or_404(authorized_enrollments(request.user).select_related(
            'student__user', 'class_obj', 'class_arm',
        ), pk=enrollment_id, academic_session_id=term.session_id)
        return Response(_detail(term, enrollment, admin=is_admin(request.user))[0])

    @transaction.atomic
    def post(self, request, enrollment_id):
        serializer = Mutation(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        action = data['action']
        admin = is_admin(request.user)
        if action in ['confirm', 'reopen'] and not admin:
            raise PermissionDenied('Only administrators can confirm or return a term registration.')
        term = get_object_or_404(AcademicTerm, pk=data['academic_term'])
        candidate = get_object_or_404(authorized_enrollments(request.user), pk=enrollment_id,
                                      academic_session_id=term.session_id)
        # Coordinate with pilot result computation and curriculum activation.
        # Take the class lock before the enrollment lock.
        Class.objects.select_for_update().get(pk=candidate.class_obj_id)
        enrollment = get_object_or_404(authorized_enrollments(request.user).select_for_update(of=('self',)).select_related(
            'student__user', 'class_obj', 'class_arm',
        ), pk=enrollment_id, academic_session_id=term.session_id)
        if enrollment.class_obj_id != candidate.class_obj_id:
            return _conflict('The enrollment class changed. Refresh before proceeding.')
        response, registration, offerings, rules, minimum, overrides, track = _detail(term, enrollment, admin=admin)
        if response['blockers']:
            return _conflict(' '.join(response['blockers']))
        if data['version'] != response['version']:
            return _conflict('The term registration or curriculum changed. Refresh before trying again.')
        current = registration.status if registration else 'NOT_PREPARED'
        if action == 'initialize':
            if registration is not None:
                return _conflict('A registration already exists. Refresh before proceeding.')
            selected = response['selected_subject_ids']
        elif action in ['save', 'submit']:
            if current != REG.DRAFT:
                return _conflict('Only an initialized draft can be saved or submitted.')
            if 'selected_subject_ids' not in data:
                raise ValidationError({'selected_subject_ids': 'Provide the selected subjects.'})
            selected = [str(v) for v in data['selected_subject_ids']]
        elif action == 'confirm':
            if current != REG.SUBMITTED:
                return _conflict('Only a submitted term registration can be confirmed.')
            selected = response['selected_subject_ids']
        else:  # reopen
            if current != REG.SUBMITTED:
                return _conflict('Only an unconfirmed submitted registration can be returned.')
            registration.status = REG.DRAFT
            registration.submitted_at = None
            registration.save(update_fields=['status', 'submitted_at', 'updated_at'])
            return Response(_detail(term, enrollment, admin=admin)[0])

        if action in ['save', 'submit', 'confirm']:
            eligible = {r['subject']: r for r in eligible_rules(rules, track)}
            chosen = set(selected)
            if len(chosen) != len(selected) or chosen - set(eligible):
                raise ValidationError({'selected_subject_ids': 'Duplicate, inactive or ineligible term subject.'})
            if any(required_for_track(r, track) and sid not in chosen for sid, r in eligible.items()):
                raise ValidationError({'selected_subject_ids': 'All compulsory term subjects must be selected.'})
            groups = {}
            for r in eligible.values():
                if r['choice_group']:
                    groups.setdefault(r['choice_group'], []).append(r)
            for name, members in groups.items():
                limits = {(r['choice_group_min_select'], r['choice_group_max_select']) for r in members}
                if len(limits) != 1 or sum(r['subject'] in chosen for r in members) > next(iter(limits))[1]:
                    raise ValidationError({'selected_subject_ids': f'{name}: invalid choice-group selection.'})
        issues = selection_issues(rules, track, selected, minimum, overrides)
        if action in ['submit', 'confirm'] and issues:
            raise ValidationError({'selected_subject_ids': issues})

        now = timezone.now()
        if registration is None:
            registration = TermStudentRegistration(
                academic_term=term, student_enrollment=enrollment, academic_track=track,
            )
        if action == 'initialize' and automatic_confirmation(rules, track, selected, minimum, overrides):
            registration.status = REG.CONFIRMED
            registration.submitted_at = registration.confirmed_at = now
            registration.confirmed_by = None
        elif action == 'submit':
            registration.status = REG.SUBMITTED
            registration.submitted_at = now
        elif action == 'confirm':
            registration.status = REG.CONFIRMED
            registration.confirmed_at = now
            registration.confirmed_by = request.user
        registration.save()

        if action in ['initialize', 'save', 'submit']:
            # Delta-only writes within this unconfirmed term registration.
            by_subject = {str(r.subject_id): r for r in offerings}
            ids = {by_subject[sid].pk for sid in selected}
            registration.subjects.exclude(offering_id__in=ids).delete()
            existing = set(registration.subjects.values_list('offering_id', flat=True))
            TermStudentSubject.objects.bulk_create([
                TermStudentSubject(registration=registration, offering=by_subject[sid],
                    is_compulsory_snapshot=required_for_track(rule, track))
                for sid in selected for rule in rules
                if rule['subject'] == sid and by_subject[sid].pk not in existing
            ])
        return Response(_detail(term, enrollment, admin=admin)[0], status=201 if action == 'initialize' else 200)
