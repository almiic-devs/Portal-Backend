from decimal import Decimal, ROUND_HALF_UP
from django.db import transaction
from django.db.models import Q, Avg, Max, Min, F, Count, OuterRef, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils import timezone
from apps.accounts.role_utils import has_role
from apps.accounts.profile_permissions import is_super_admin_account
from rest_framework.exceptions import ValidationError, PermissionDenied, NotFound

from apps.academics.models import AcademicSession, AcademicTerm, Class, ClassArm, ClassSubject, Subject
from .term_subjects import (
    term_curriculum_is_active, get_term_offering,
    get_confirmed_term_subject_enrollment_ids,
    get_confirmed_term_subject_rows,
    get_confirmed_term_registration_enrollment_ids,
    term_offering_available_for_track,
)
from apps.audit.models import AuditAction, AuditCategory
from apps.audit.services import log_audit_event
from apps.students.models import StudentEnrollment, StudentEnrollmentSubject
from apps.staff.models import TeacherAssignment
from .models import (
    AssessmentCategory,
    AssessmentComponent,
    GradingScale,
    PassMarkConfiguration,
    ResultWorkflowStatus,
    StudentScore,
    ScoreCorrectionRequest,
    StudentResult,
    StudentTermSummary,
    ResultWorkflowAudit,
    ResultPublicationWithdrawal,
)
from .report_card_utils import report_card_details_complete


def is_admin_user(user) -> bool:
    """Checks if the user holds administrative privileges."""
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    return user.roles.filter(name__in=['SUPER_ADMIN', 'ADMIN']).exists()


def _component_scope_query(academic_session, academic_term, class_obj=None):
    query = {
        'academic_term_id': academic_term.id,
        'student_enrollment__academic_session_id': academic_session.id,
    }
    if class_obj is not None:
        query['student_enrollment__class_obj_id'] = class_obj.id
    return query


def _ensure_component_configuration_scope_is_safe(academic_session, academic_term, class_obj=None):
    """Prevent assessment changes after score entry or after protected results exist."""
    score_query = _component_scope_query(academic_session, academic_term, class_obj)
    if StudentScore.objects.filter(**score_query).exists():
        raise ValidationError(
            'Assessment components cannot be added, changed or moved after score entry '
            'has begun for the affected class, session and term.'
        )

    result_query = _component_scope_query(academic_session, academic_term, class_obj)
    if StudentTermSummary.objects.filter(
        **result_query, status__in=LOCKED_RESULT_STATES
    ).exists() or StudentResult.objects.filter(
        **result_query, status__in=LOCKED_RESULT_STATES
    ).exists():
        raise ValidationError(
            'Assessment configuration cannot be changed while affected results are '
            'approved, published or locked.'
        )


def _invalidate_unapproved_results_for_component_scope(
    academic_session, academic_term, class_obj, user, reason
):
    """Invalidate editable computed results after an assessment configuration change."""
    query = _component_scope_query(academic_session, academic_term, class_obj)
    stale_states = [ResultWorkflowStatus.SCORES_SUBMITTED, ResultWorkflowStatus.UNDER_REVIEW]

    summary_groups = list(StudentTermSummary.objects.filter(
        **query, status__in=stale_states
    ).values_list(
        'student_enrollment__class_obj_id',
        'student_enrollment__class_arm_id',
        'status',
        'academic_term_id',
    ).distinct())
    result_groups = list(StudentResult.objects.filter(
        **query, status__in=stale_states
    ).values_list(
        'student_enrollment__class_obj_id',
        'student_enrollment__class_arm_id',
        'status',
        'academic_term_id',
    ).distinct())

    result_count = StudentResult.objects.filter(
        **query, status__in=stale_states
    ).update(status=ResultWorkflowStatus.DRAFT)
    summary_count = StudentTermSummary.objects.filter(
        **query, status__in=stale_states
    ).update(
        status=ResultWorkflowStatus.DRAFT,
        approved_by=None,
        approved_at=None,
        published_by=None,
        published_at=None,
    )

    for class_id, arm_id, previous_status, term_id in set(summary_groups + result_groups):
        ResultWorkflowAudit.objects.create(
            academic_session=academic_session,
            academic_term_id=term_id,
            class_obj_id=class_id,
            class_arm_id=arm_id,
            previous_status=previous_status,
            new_status=ResultWorkflowStatus.DRAFT,
            performed_by=user,
            reason=reason,
        )

    if result_count or summary_count:
        log_audit_event(
            action=AuditAction.UPDATE,
            category=AuditCategory.EXAMINATIONS,
            description=(
                f'Invalidated {result_count} subject result(s) and {summary_count} '
                'term summary record(s) after assessment-component configuration changed.'
            ),
            actor=user,
            metadata={
                'academic_session_id': str(academic_session.id),
                'academic_term_id': str(academic_term.id),
                'class_id': str(class_obj.id) if class_obj else None,
                'invalidated_subject_results': result_count,
                'invalidated_term_summaries': summary_count,
                'recompute_required': True,
            },
        )
    return result_count, summary_count


@transaction.atomic
def save_assessment_component_configuration(serializer, user, instance=None):
    """Save assessment configuration only before affected score entry has begun."""
    values = serializer.validated_data
    academic_session = values.get(
        'academic_session', instance.academic_session if instance else None
    )
    academic_term = values.get(
        'academic_term', instance.academic_term if instance else None
    )
    class_obj = values.get(
        'class_obj', instance.class_obj if instance else None
    )
    old_scope = (
        (instance.academic_session, instance.academic_term, instance.class_obj)
        if instance else None
    )
    new_scope = (academic_session, academic_term, class_obj)
    if instance is None:
        changed = True
    else:
        changed = any(
            getattr(instance, field) != value
            for field, value in (
                ('academic_session', academic_session),
                ('academic_term', academic_term),
                ('class_obj', class_obj),
                ('category', values.get('category', instance.category)),
                ('name', values.get('name', instance.name)),
                ('code', values.get('code', instance.code)),
                ('maximum_score', values.get('maximum_score', instance.maximum_score)),
                ('weight_percentage', values.get('weight_percentage', instance.weight_percentage)),
                ('display_order', values.get('display_order', instance.display_order)),
                ('is_active', values.get('is_active', instance.is_active)),
            )
        )

    if not changed:
        return instance

    scopes = [new_scope]
    if old_scope and old_scope != new_scope:
        scopes.append(old_scope)
    # Check all affected scopes before writing so the operation is atomic.
    seen = set()
    for scope_session, scope_term, scope_class in scopes:
        key = (scope_session.pk, scope_term.pk, scope_class.pk if scope_class else None)
        if key in seen:
            continue
        seen.add(key)
        _ensure_component_configuration_scope_is_safe(
            scope_session, scope_term, scope_class
        )

    previous_values = (
        {
            'name': instance.name,
            'code': instance.code,
            'maximum_score': str(instance.maximum_score),
            'weight_percentage': str(instance.weight_percentage),
            'is_active': instance.is_active,
        } if instance else {}
    )
    saved = serializer.save()
    for scope_session, scope_term, scope_class in scopes:
        _invalidate_unapproved_results_for_component_scope(
            scope_session,
            scope_term,
            scope_class,
            user,
            'Assessment-component configuration changed. Results must be recomputed.',
        )

    log_audit_event(
        action=AuditAction.UPDATE if instance else AuditAction.CREATE,
        category=AuditCategory.EXAMINATIONS,
        description=(
            f'Updated assessment component {saved.name}.' if instance
            else f'Created assessment component {saved.name}.'
        ),
        actor=user,
        affected_object=saved,
        previous_values=previous_values,
        new_values={
            'name': saved.name,
            'code': saved.code,
            'maximum_score': str(saved.maximum_score),
            'weight_percentage': str(saved.weight_percentage),
            'is_active': saved.is_active,
        },
        metadata={
            'academic_session_id': str(saved.academic_session_id),
            'academic_term_id': str(saved.academic_term_id),
            'class_id': str(saved.class_obj_id) if saved.class_obj_id else None,
        },
    )
    return saved


@transaction.atomic
def delete_assessment_component_configuration(instance, user):
    """Delete an assessment component only while no affected score entry exists."""
    academic_session = instance.academic_session
    academic_term = instance.academic_term
    class_obj = instance.class_obj
    _ensure_component_configuration_scope_is_safe(
        academic_session, academic_term, class_obj
    )
    component_id = instance.pk
    component_name = instance.name
    instance.delete()
    _invalidate_unapproved_results_for_component_scope(
        academic_session,
        academic_term,
        class_obj,
        user,
        'An assessment component was deleted. Results must be recomputed.',
    )
    log_audit_event(
        action=AuditAction.DELETE,
        category=AuditCategory.EXAMINATIONS,
        description=f'Deleted assessment component {component_name}.',
        actor=user,
        metadata={
            'assessment_component_id': str(component_id),
            'academic_session_id': str(academic_session.id),
            'academic_term_id': str(academic_term.id),
            'class_id': str(class_obj.id) if class_obj else None,
        },
    )


def _grading_scope_query(academic_session, education_level):
    query = {}
    if academic_session is not None:
        query['student_enrollment__academic_session_id'] = academic_session.id
    if education_level:
        query['student_enrollment__class_obj__education_level'] = education_level
    return query


def _ensure_grading_scale_scope_is_safe(academic_session, education_level):
    query = _grading_scope_query(academic_session, education_level)
    if StudentTermSummary.objects.filter(
        **query, status__in=LOCKED_RESULT_STATES
    ).exists() or StudentResult.objects.filter(
        **query, status__in=LOCKED_RESULT_STATES
    ).exists():
        raise ValidationError(
            'Grading policy cannot be changed while affected results are approved, published or locked.'
        )


def _invalidate_unapproved_results_for_grading_scope(
    academic_session, education_level, user, reason
):
    query = _grading_scope_query(academic_session, education_level)
    stale_states = [ResultWorkflowStatus.SCORES_SUBMITTED, ResultWorkflowStatus.UNDER_REVIEW]
    summary_groups = list(StudentTermSummary.objects.filter(
        **query, status__in=stale_states
    ).values_list(
        'student_enrollment__class_obj_id',
        'student_enrollment__class_arm_id',
        'status',
        'academic_term_id',
        'student_enrollment__academic_session_id',
    ).distinct())
    result_groups = list(StudentResult.objects.filter(
        **query, status__in=stale_states
    ).values_list(
        'student_enrollment__class_obj_id',
        'student_enrollment__class_arm_id',
        'status',
        'academic_term_id',
        'student_enrollment__academic_session_id',
    ).distinct())

    result_count = StudentResult.objects.filter(
        **query, status__in=stale_states
    ).update(status=ResultWorkflowStatus.DRAFT)
    summary_count = StudentTermSummary.objects.filter(
        **query, status__in=stale_states
    ).update(
        status=ResultWorkflowStatus.DRAFT,
        approved_by=None,
        approved_at=None,
        published_by=None,
        published_at=None,
    )
    for class_id, arm_id, previous_status, term_id, session_id in set(summary_groups + result_groups):
        ResultWorkflowAudit.objects.create(
            academic_session_id=session_id,
            academic_term_id=term_id,
            class_obj_id=class_id,
            class_arm_id=arm_id,
            previous_status=previous_status,
            new_status=ResultWorkflowStatus.DRAFT,
            performed_by=user,
            reason=reason,
        )
    if result_count or summary_count:
        log_audit_event(
            action=AuditAction.UPDATE,
            category=AuditCategory.EXAMINATIONS,
            description=(
                f'Invalidated {result_count} subject result(s) and {summary_count} '
                'term summary record(s) after grading-scale configuration changed.'
            ),
            actor=user,
            metadata={
                'academic_session_id': str(academic_session.id) if academic_session else None,
                'education_level': education_level,
                'invalidated_subject_results': result_count,
                'invalidated_term_summaries': summary_count,
                'recompute_required': True,
            },
        )
    return result_count, summary_count


@transaction.atomic
def save_grading_scale_configuration(serializer, user, instance=None):
    """Save grading policy and invalidate editable computed results in affected scopes."""
    values = serializer.validated_data
    new_session = values.get(
        'academic_session', instance.academic_session if instance else None
    )
    new_level = values.get(
        'education_level', instance.education_level if instance else None
    )
    old_scope = (instance.academic_session, instance.education_level) if instance else None
    new_scope = (new_session, new_level)
    if instance is None:
        changed = True
    else:
        changed = old_scope != new_scope or any(
            getattr(instance, field) != values.get(field, getattr(instance, field))
            for field in ('grade_letter', 'min_score', 'max_score', 'grade_point', 'remark', 'is_active')
        )
    if not changed:
        return instance

    scopes = [new_scope]
    if old_scope and old_scope != new_scope:
        scopes.append(old_scope)
    seen = set()
    for scope_session, scope_level in scopes:
        key = (scope_session.pk if scope_session else None, scope_level)
        if key in seen:
            continue
        seen.add(key)
        _ensure_grading_scale_scope_is_safe(scope_session, scope_level)

    previous_values = (
        {
            'grade_letter': instance.grade_letter,
            'min_score': str(instance.min_score),
            'max_score': str(instance.max_score),
            'grade_point': str(instance.grade_point),
            'remark': instance.remark,
            'is_active': instance.is_active,
        } if instance else {}
    )
    saved = serializer.save()
    for scope_session, scope_level in scopes:
        _invalidate_unapproved_results_for_grading_scope(
            scope_session,
            scope_level,
            user,
            'Grading-scale configuration changed. Results must be recomputed.',
        )
    log_audit_event(
        action=AuditAction.UPDATE if instance else AuditAction.CREATE,
        category=AuditCategory.EXAMINATIONS,
        description=(
            f'Updated grading scale {saved.grade_letter} ({saved.min_score}-{saved.max_score}).'
            if instance else
            f'Created grading scale {saved.grade_letter} ({saved.min_score}-{saved.max_score}).'
        ),
        actor=user,
        affected_object=saved,
        previous_values=previous_values,
        new_values={
            'grade_letter': saved.grade_letter,
            'min_score': str(saved.min_score),
            'max_score': str(saved.max_score),
            'grade_point': str(saved.grade_point),
            'remark': saved.remark,
            'is_active': saved.is_active,
        },
        metadata={
            'academic_session_id': str(saved.academic_session_id) if saved.academic_session_id else None,
            'education_level': saved.education_level,
        },
    )
    return saved


@transaction.atomic
def delete_grading_scale_configuration(instance, user):
    """Delete a grading scale only when affected results are not approved or published."""
    academic_session = instance.academic_session
    education_level = instance.education_level
    _ensure_grading_scale_scope_is_safe(academic_session, education_level)
    scale_id = instance.pk
    grade_letter = instance.grade_letter
    instance.delete()
    _invalidate_unapproved_results_for_grading_scope(
        academic_session,
        education_level,
        user,
        'A grading-scale entry was deleted. Results must be recomputed.',
    )
    log_audit_event(
        action=AuditAction.DELETE,
        category=AuditCategory.EXAMINATIONS,
        description=f'Deleted grading scale {grade_letter}.',
        actor=user,
        metadata={
            'grading_scale_id': str(scale_id),
            'academic_session_id': str(academic_session.id) if academic_session else None,
            'education_level': education_level,
        },
    )


def verify_teacher_subject_authority(user, academic_session, class_obj, subject, class_arm=None, *, historical=False):
    """Enforce the exact active subject-teacher assignment for every score-entry operation.

    Administrator privileges never grant access to a teacher score sheet. A user
    who also holds an administrator role may proceed only if they are an active
    STAFF account with their own matching subject-teacher assignment.

    A class-wide assignment (class_arm=None) can access any arm in the class.
    An arm-specific assignment must explicitly supply that arm; omitting the
    arm must never widen access to the whole class.
    """
    if not user or not user.is_authenticated or not has_role(user, 'STAFF') or not hasattr(user, 'staff_profile'):
        raise PermissionDenied(
            "Only an assigned teaching staff member can access or submit this score sheet."
        )

    if class_arm and class_arm.class_obj_id != class_obj.id:
        raise PermissionDenied("The selected class arm does not belong to the selected class.")

    assignment_qs = TeacherAssignment.objects.filter(
        staff=user.staff_profile,
        academic_session=academic_session,
        class_obj=class_obj,
        subject=subject,
        assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
        is_active=True,
        staff__user__is_active=True,
    )
    # Historical read-only gradebooks may refer to an inactive catalogue or
    # class/arm, but never to an inactive or revoked teacher assignment.
    if not historical:
        assignment_qs = assignment_qs.filter(
            class_obj__is_active=True, subject__is_active=True,
        ).filter(Q(class_arm__isnull=True) | Q(class_arm__is_active=True))

    if class_arm:
        assignment_qs = assignment_qs.filter(
            Q(class_arm=class_arm) | Q(class_arm__isnull=True)
        )
    else:
        # Only a genuinely class-wide assignment grants class-wide access.
        assignment_qs = assignment_qs.filter(class_arm__isnull=True)

    if not assignment_qs.exists():
        scope = f" in arm '{class_arm.name}'" if class_arm else " at whole-class level"
        raise PermissionDenied(
            f"You are not assigned to teach '{subject.name}' for "
            f"'{class_obj.name}'{scope} in '{academic_session.name}'."
        )
    return True


def lock_class_result_scope_for_score_change(
    *, academic_session_id, class_obj_id, academic_term_id
):
    """Lock and protect every result row for the class/session/term.

    Score changes invalidate class-wide result data. Checking only the
    selected arm would allow a teacher in an unpublished arm to invalidate a
    different arm that has already been approved or published. This helper
    deliberately checks every arm and uses the same lock order as the result
    workflow transition: term summaries first, then subject results.

    Callers must already be inside ``transaction.atomic``.
    """
    scope = {
        'student_enrollment__academic_session_id': academic_session_id,
        'student_enrollment__class_obj_id': class_obj_id,
        'academic_term_id': academic_term_id,
    }

    summary_statuses = list(
        StudentTermSummary.objects.select_for_update(of=('self',))
        .filter(**scope)
        .order_by('pk')
        .values_list('status', flat=True)
    )
    result_statuses = list(
        StudentResult.objects.select_for_update(of=('self',))
        .filter(**scope)
        .order_by('pk')
        .values_list('status', flat=True)
    )

    if any(status in LOCKED_RESULT_STATES for status in summary_statuses + result_statuses):
        raise ValidationError(
            'Scores for this class and term cannot be changed while results in any arm '
            'are approved, published or locked. Reopen the protected arm(s) first. '
            'A score change requires the class results to be recomputed.'
        )

    return summary_statuses, result_statuses


@transaction.atomic
def invalidate_results_after_score_change(enrollment, academic_term, user):
    """
    Invalidate computed class results whenever an underlying score changes.

    A score change affects class averages, subject statistics and rankings,
    so the complete class/session/term result set is marked DRAFT and must be
    recomputed before it can be approved or published.
    """
    summary_statuses, result_statuses = lock_class_result_scope_for_score_change(
        academic_session_id=enrollment.academic_session_id,
        class_obj_id=enrollment.class_obj_id,
        academic_term_id=academic_term.id,
    )
    class_scope = StudentEnrollment.objects.filter(
        academic_session=enrollment.academic_session,
        class_obj=enrollment.class_obj,
    )
    stale_states = [
        ResultWorkflowStatus.UNDER_REVIEW,
        ResultWorkflowStatus.APPROVED,
        ResultWorkflowStatus.PUBLISHED,
        ResultWorkflowStatus.LOCKED,
    ]

    # Protected states are rejected by the class-wide lock above. Keep them in
    # the defensive list so this function never silently strips publication
    # metadata if a future caller bypasses the normal score-edit checks.
    results_qs = StudentResult.objects.filter(
        student_enrollment__in=class_scope,
        academic_term=academic_term,
        status__in=stale_states,
    )
    summaries_qs = StudentTermSummary.objects.filter(
        student_enrollment__in=class_scope,
        academic_term=academic_term,
        status__in=stale_states,
    )

    result_count = results_qs.update(status=ResultWorkflowStatus.DRAFT)
    summary_count = summaries_qs.update(
        status=ResultWorkflowStatus.DRAFT,
        approved_by=None,
        approved_at=None,
        published_by=None,
        published_at=None,
    )

    if result_count or summary_count:
        previous_statuses = set(summary_statuses + result_statuses)
        for previous_status in sorted(previous_statuses):
            if previous_status not in stale_states:
                continue
            ResultWorkflowAudit.objects.create(
                academic_session=enrollment.academic_session,
                academic_term=academic_term,
                class_obj=enrollment.class_obj,
                class_arm=None,
                previous_status=previous_status,
                new_status=ResultWorkflowStatus.DRAFT,
                performed_by=user,
                reason=(
                    "Underlying assessment scores changed. The class result set was "
                    "invalidated and must be recomputed before approval or publication."
                ),
            )
        log_audit_event(
            action=AuditAction.UPDATE,
            category=AuditCategory.EXAMINATIONS,
            description=(
                f"Invalidated computed results for {enrollment.class_obj.name} "
                f"because an underlying score changed."
            ),
            actor=user,
            metadata={
                "academic_session_id": str(enrollment.academic_session_id),
                "academic_term_id": str(academic_term.id),
                "class_id": str(enrollment.class_obj_id),
                "invalidated_subject_results": result_count,
                "invalidated_term_summaries": summary_count,
                "previous_statuses": sorted(previous_statuses),
                "recompute_required": True,
            },
        )

    return {"subject_results": result_count, "term_summaries": summary_count}



@transaction.atomic
def request_score_correction(
    *, student_score_id, proposed_score, proposed_is_absent=False,
    proposed_is_exempted=False, reason, user,
):
    """Create a teacher-requested correction for an already-submitted score.

    The current score is snapshotted and never changed by this operation.
    Only the teacher assigned to the exact subject/class/arm may request it.
    """
    # Multi-role accounts (for example STAFF + SUPER_ADMIN) may submit a
    # correction only in their capacity as teaching staff. Administrative roles
    # do not grant a bypass: the exact active subject/class/session/arm assignment
    # is enforced immediately below by verify_teacher_subject_authority().
    if (
        not user
        or not user.is_authenticated
        or user.is_superuser
        or not has_role(user, 'STAFF')
        or not hasattr(user, 'staff_profile')
    ):
        raise PermissionDenied(
            'Only an assigned teaching staff member with a linked staff profile can request a score correction.'
        )

    if not reason or not str(reason).strip():
        raise ValidationError({'reason': 'A reason is required for every score correction request.'})
    if proposed_is_absent and proposed_is_exempted:
        raise ValidationError({'proposed_is_exempted': 'A student cannot be both absent and exempted.'})

    try:
        score = StudentScore.objects.select_for_update(of=('self',)).select_related(
            'student_enrollment__academic_session',
            'student_enrollment__class_obj',
            'student_enrollment__class_arm',
            'student_enrollment__student__user',
            'academic_term',
            'subject',
            'assessment_component',
        ).get(pk=student_score_id)
    except StudentScore.DoesNotExist as exc:
        raise NotFound('The submitted score record could not be found.') from exc

    if score.status != StudentScore.ScoreSubmissionStatus.SUBMITTED:
        raise ValidationError('Only submitted scores can be corrected through this request workflow.')

    enrollment = score.student_enrollment
    verify_teacher_subject_authority(
        user,
        enrollment.academic_session,
        enrollment.class_obj,
        score.subject,
        enrollment.class_arm,
    )

    if proposed_is_absent or proposed_is_exempted:
        proposed_score = None
    elif proposed_score is None:
        raise ValidationError({'proposed_score': 'A proposed numeric score is required.'})
    else:
        proposed_score = Decimal(str(proposed_score))
        maximum = score.max_score_snapshot or score.assessment_component.maximum_score
        if proposed_score < Decimal('0.00') or proposed_score > maximum:
            raise ValidationError({
                'proposed_score': f'Proposed score must be between 0 and {maximum}.'
            })

    if (
        score.score == proposed_score
        and score.is_absent == proposed_is_absent
        and score.is_exempted == proposed_is_exempted
    ):
        raise ValidationError('The proposed correction is identical to the currently submitted score.')

    if ScoreCorrectionRequest.objects.filter(
        student_score=score,
        status=ScoreCorrectionRequest.Status.PENDING,
    ).exists():
        raise ValidationError('A correction request for this score is already awaiting administrator review.')

    correction = ScoreCorrectionRequest.objects.create(
        student_score=score,
        original_score=score.score,
        original_is_absent=score.is_absent,
        original_is_exempted=score.is_exempted,
        proposed_score=proposed_score,
        proposed_is_absent=proposed_is_absent,
        proposed_is_exempted=proposed_is_exempted,
        reason=str(reason).strip(),
        requested_by=user,
    )

    log_audit_event(
        action=AuditAction.CREATE,
        category=AuditCategory.EXAMINATIONS,
        description=(
            f'Score correction requested for {enrollment.student} in '
            f'{score.subject.name} ({score.assessment_component.code}).'
        ),
        actor=user,
        affected_object=correction,
        previous_values={
            'score': score.score,
            'is_absent': score.is_absent,
            'is_exempted': score.is_exempted,
        },
        new_values={
            'score': proposed_score,
            'is_absent': proposed_is_absent,
            'is_exempted': proposed_is_exempted,
        },
        metadata={
            'correction_request_id': str(correction.id),
            'student_score_id': str(score.id),
            'academic_term_id': str(score.academic_term_id),
            'class_id': str(enrollment.class_obj_id),
            'class_arm_id': str(enrollment.class_arm_id) if enrollment.class_arm_id else None,
            'subject_id': str(score.subject_id),
            'assessment_component_id': str(score.assessment_component_id),
            'request_reason': correction.reason,
        },
    )
    return correction


def _assert_score_correction_context_reopened(score):
    """Protect published/approved results before a correction can be applied.

    The existing invalidation service recalculates class-wide averages and
    positions. Therefore the complete class/session/term must be reopened;
    changing one arm while another arm is locked could otherwise invalidate
    a published report card in that other arm.
    """
    enrollment = score.student_enrollment
    protected_statuses = [
        ResultWorkflowStatus.APPROVED,
        ResultWorkflowStatus.PUBLISHED,
        ResultWorkflowStatus.LOCKED,
    ]
    scope = {
        'student_enrollment__academic_session_id': enrollment.academic_session_id,
        'student_enrollment__class_obj_id': enrollment.class_obj_id,
        'academic_term_id': score.academic_term_id,
    }
    # Lock every existing result row in the class scope before checking its
    # status. This serializes correction approval against concurrent
    # approve/publish transitions, which also lock these rows.
    # Match the lock order used by transition_class_result_workflow
    # (summaries first, then subject results) to avoid lock-order deadlocks.
    summary_statuses = set(
        StudentTermSummary.objects.select_for_update(of=('self',))
        .filter(**scope).order_by('pk').values_list('status', flat=True)
    )
    result_statuses = set(
        StudentResult.objects.select_for_update(of=('self',))
        .filter(**scope).order_by('pk').values_list('status', flat=True)
    )
    if protected_statuses and (
        result_statuses.intersection(protected_statuses)
        or summary_statuses.intersection(protected_statuses)
    ):
        raise ValidationError(
            'This class has approved, published or locked results. An administrator must reopen '
            'the complete class results with an audit reason before approving this score correction.'
        )


@transaction.atomic
def approve_score_correction_request(correction_id, user, review_reason=''):
    """Approve and apply a pending correction, then invalidate computed results."""
    if not is_admin_user(user):
        raise PermissionDenied('Only administrators can approve score correction requests.')

    try:
        correction = ScoreCorrectionRequest.objects.select_for_update(of=('self',)).get(pk=correction_id)
    except ScoreCorrectionRequest.DoesNotExist as exc:
        raise NotFound('The score correction request could not be found.') from exc
    if correction.status != ScoreCorrectionRequest.Status.PENDING:
        raise ValidationError('Only pending score correction requests can be approved.')

    score = StudentScore.objects.select_for_update(of=('self',)).select_related(
        'student_enrollment__academic_session',
        'student_enrollment__class_obj',
        'student_enrollment__class_arm',
        'student_enrollment__student__user',
        'academic_term',
        'subject',
        'assessment_component',
    ).get(pk=correction.student_score_id)

    if score.status != StudentScore.ScoreSubmissionStatus.SUBMITTED:
        raise ValidationError('The submitted score is no longer in a correctable state.')

    if (
        score.score != correction.original_score
        or score.is_absent != correction.original_is_absent
        or score.is_exempted != correction.original_is_exempted
    ):
        raise ValidationError(
            'The score has changed since this request was submitted. Reject this stale request and submit a new correction request.'
        )

    _assert_score_correction_context_reopened(score)

    proposed_score = correction.proposed_score
    if correction.proposed_is_absent and correction.proposed_is_exempted:
        raise ValidationError('The proposed score cannot be both absent and exempted.')
    if correction.proposed_is_absent or correction.proposed_is_exempted:
        proposed_score = None
    else:
        maximum = score.max_score_snapshot or score.assessment_component.maximum_score
        if proposed_score is None or proposed_score < Decimal('0.00') or proposed_score > maximum:
            raise ValidationError(f'The proposed score must be between 0 and {maximum}.')

    previous_values = {
        'score': score.score,
        'is_absent': score.is_absent,
        'is_exempted': score.is_exempted,
    }
    score.score = proposed_score
    score.is_absent = correction.proposed_is_absent
    score.is_exempted = correction.proposed_is_exempted
    score.last_modified_by = user
    score.updated_at = timezone.now()
    score.save(update_fields=[
        'score', 'is_absent', 'is_exempted', 'last_modified_by', 'updated_at',
    ])

    now = timezone.now()
    correction.status = ScoreCorrectionRequest.Status.APPROVED
    correction.reviewed_by = user
    correction.reviewed_at = now
    correction.applied_at = now
    correction.review_reason = str(review_reason or '').strip()
    correction.save(update_fields=[
        'status', 'reviewed_by', 'reviewed_at', 'applied_at', 'review_reason', 'updated_at',
    ])

    invalidation = invalidate_results_after_score_change(
        score.student_enrollment, score.academic_term, user
    )

    log_audit_event(
        action=AuditAction.APPROVE,
        category=AuditCategory.EXAMINATIONS,
        description=(
            f'Approved score correction for {score.student_enrollment.student} in '
            f'{score.subject.name} ({score.assessment_component.code}).'
        ),
        actor=user,
        affected_object=correction,
        previous_values=previous_values,
        new_values={
            'score': score.score,
            'is_absent': score.is_absent,
            'is_exempted': score.is_exempted,
        },
        metadata={
            'correction_request_id': str(correction.id),
            'student_score_id': str(score.id),
            'request_reason': correction.reason,
            'review_reason': correction.review_reason,
            'invalidated_subject_results': invalidation['subject_results'],
            'invalidated_term_summaries': invalidation['term_summaries'],
            'recomputation_required': bool(
                invalidation['subject_results'] or invalidation['term_summaries']
            ),
        },
    )
    return correction


@transaction.atomic
def reject_score_correction_request(correction_id, user, review_reason):
    """Reject a pending correction without changing the submitted score."""
    if not is_admin_user(user):
        raise PermissionDenied('Only administrators can reject score correction requests.')
    if not review_reason or not str(review_reason).strip():
        raise ValidationError({'review_reason': 'A reason is required when rejecting a score correction request.'})

    try:
        correction = ScoreCorrectionRequest.objects.select_for_update(of=('self',)).get(pk=correction_id)
    except ScoreCorrectionRequest.DoesNotExist as exc:
        raise NotFound('The score correction request could not be found.') from exc
    if correction.status != ScoreCorrectionRequest.Status.PENDING:
        raise ValidationError('Only pending score correction requests can be rejected.')

    correction.status = ScoreCorrectionRequest.Status.REJECTED
    correction.reviewed_by = user
    correction.reviewed_at = timezone.now()
    correction.review_reason = str(review_reason).strip()
    correction.save(update_fields=[
        'status', 'reviewed_by', 'reviewed_at', 'review_reason', 'updated_at',
    ])

    log_audit_event(
        action=AuditAction.REJECT,
        category=AuditCategory.EXAMINATIONS,
        description='Rejected a student score correction request.',
        actor=user,
        affected_object=correction,
        metadata={
            'correction_request_id': str(correction.id),
            'student_score_id': str(correction.student_score_id),
            'request_reason': correction.reason,
            'review_reason': correction.review_reason,
        },
    )
    return correction

def get_applicable_components(academic_session, academic_term, class_obj):
    """
    Retrieves active assessment components for a specific session, term, and class.
    Prioritizes class-specific components if configured; otherwise falls back to global components.
    """
    class_specific = AssessmentComponent.objects.filter(
        academic_session=academic_session,
        academic_term=academic_term,
        class_obj=class_obj,
        is_active=True
    ).order_by('display_order', 'code')

    if class_specific.exists():
        return class_specific

    return AssessmentComponent.objects.filter(
        academic_session=academic_session,
        academic_term=academic_term,
        class_obj__isnull=True,
        is_active=True
    ).order_by('display_order', 'code')


LEGACY_DEFAULT_PASS_MARK = Decimal('40.00')
LOCKED_RESULT_STATES = [
    ResultWorkflowStatus.APPROVED,
    ResultWorkflowStatus.PUBLISHED,
    ResultWorkflowStatus.LOCKED,
]


def get_pass_mark_for_scope(academic_session, education_level: str) -> Decimal:
    """Return the configured pass mark for a session/level, or legacy 40%."""
    configured = PassMarkConfiguration.objects.filter(
        academic_session=academic_session,
        education_level=education_level,
    ).values_list('pass_mark', flat=True).first()
    return configured if configured is not None else LEGACY_DEFAULT_PASS_MARK


def _load_grading_scales_for_scope(academic_session, education_level: str):
    """Load all applicable grade boundaries in one query, including fallbacks."""
    session_id = academic_session.id
    return list(
        GradingScale.objects.filter(is_active=True).filter(
            Q(academic_session_id=session_id, education_level=education_level)
            | Q(academic_session_id=session_id, education_level__isnull=True)
            | Q(academic_session__isnull=True, education_level=education_level)
            | Q(academic_session__isnull=True, education_level__isnull=True)
        ).order_by('-min_score')
    )


def _resolve_grade_from_scales(score: Decimal, grading_scales, academic_session, education_level: str = None):
    """Resolve a grade from preloaded rows using the established scope priority."""
    rounded_score = score.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    session_id = academic_session.id
    scope_order = (
        (session_id, education_level),
        (session_id, None),
        (None, education_level),
        (None, None),
    )
    for scoped_session_id, scoped_level in scope_order:
        for scale in grading_scales:
            if (
                scale.academic_session_id == scoped_session_id
                and scale.education_level == scoped_level
                and scale.min_score <= rounded_score <= scale.max_score
            ):
                return scale
    return None


def resolve_grade_for_score(score: Decimal, academic_session: AcademicSession, education_level: str = None):
    """Find a grade using session+level, session default, level default, then global default."""
    scales = _load_grading_scales_for_scope(academic_session, education_level)
    return _resolve_grade_from_scales(score, scales, academic_session, education_level)


def _pass_mark_result_query(academic_session, education_level):
    return {
        'student_enrollment__academic_session': academic_session,
        'student_enrollment__class_obj__education_level': education_level,
    }


def _ensure_pass_mark_change_is_safe(academic_session, education_level):
    """Do not let a policy change silently alter already approved/published results."""
    scope = _pass_mark_result_query(academic_session, education_level)
    if StudentTermSummary.objects.filter(
        **scope, status__in=LOCKED_RESULT_STATES
    ).exists() or StudentResult.objects.filter(
        **scope, status__in=LOCKED_RESULT_STATES
    ).exists():
        raise ValidationError(
            'This pass mark cannot be changed while results for this academic session '
            'and education level are approved, published or locked. Reopen the affected '
            'results first.'
        )


def _invalidate_results_for_pass_mark_change(academic_session, education_level, user):
    """Mark unapproved results stale so they must be recomputed with the new pass mark."""
    scope = _pass_mark_result_query(academic_session, education_level)
    stale_states = [ResultWorkflowStatus.SCORES_SUBMITTED, ResultWorkflowStatus.UNDER_REVIEW]

    affected_groups = set()
    summary_groups = StudentTermSummary.objects.filter(
        **scope, status__in=stale_states
    ).values_list(
        'academic_term_id', 'student_enrollment__class_obj_id', 'status'
    ).distinct()
    affected_groups.update(summary_groups)

    result_groups = StudentResult.objects.filter(
        **scope, status__in=stale_states
    ).values_list(
        'academic_term_id', 'student_enrollment__class_obj_id', 'status'
    ).distinct()
    affected_groups.update(result_groups)

    result_count = StudentResult.objects.filter(
        **scope, status__in=stale_states
    ).update(status=ResultWorkflowStatus.DRAFT)
    summary_count = StudentTermSummary.objects.filter(
        **scope, status__in=stale_states
    ).update(
        status=ResultWorkflowStatus.DRAFT,
        approved_by=None,
        approved_at=None,
        published_by=None,
        published_at=None,
    )

    for term_id, class_id, previous_status in affected_groups:
        ResultWorkflowAudit.objects.create(
            academic_session=academic_session,
            academic_term_id=term_id,
            class_obj_id=class_id,
            class_arm=None,
            previous_status=previous_status,
            new_status=ResultWorkflowStatus.DRAFT,
            performed_by=user,
            reason=(
                f'Pass mark policy changed for {education_level} in '
                f'{academic_session.name}; results must be recomputed.'
            ),
        )

    if result_count or summary_count:
        log_audit_event(
            action=AuditAction.UPDATE,
            category=AuditCategory.EXAMINATIONS,
            description=(
                f'Invalidated {result_count} subject result(s) and {summary_count} '
                f'term summary record(s) after the {education_level} pass mark changed '
                f'for {academic_session.name}.'
            ),
            actor=user,
            metadata={
                'academic_session_id': str(academic_session.id),
                'education_level': education_level,
                'invalidated_subject_results': result_count,
                'invalidated_term_summaries': summary_count,
                'recompute_required': True,
            },
        )


@transaction.atomic
def save_pass_mark_configuration(serializer, user, instance=None):
    """Persist a pass mark and invalidate affected, still-editable results atomically."""
    values = serializer.validated_data
    academic_session = values.get(
        'academic_session', instance.academic_session if instance else None
    )
    education_level = values.get(
        'education_level', instance.education_level if instance else None
    )
    new_pass_mark = values.get(
        'pass_mark', instance.pass_mark if instance else LEGACY_DEFAULT_PASS_MARK
    )
    previous_pass_mark = (
        instance.pass_mark if instance
        else get_pass_mark_for_scope(academic_session, education_level)
    )
    changed = new_pass_mark != previous_pass_mark

    if changed:
        _ensure_pass_mark_change_is_safe(academic_session, education_level)

    configuration = serializer.save()
    if changed:
        _invalidate_results_for_pass_mark_change(
            academic_session, education_level, user
        )
    if changed or instance is None:
        log_audit_event(
            action=AuditAction.UPDATE if instance else AuditAction.CREATE,
            category=AuditCategory.EXAMINATIONS,
            description=(
                f'Configured the {education_level} pass mark for '
                f'{academic_session.name} at {new_pass_mark}%.'
            ),
            actor=user,
            metadata={
                'pass_mark_configuration_id': str(configuration.id),
                'academic_session_id': str(academic_session.id),
                'education_level': education_level,
                'previous_pass_mark': str(previous_pass_mark),
                'new_pass_mark': str(new_pass_mark),
            },
        )
    return configuration


@transaction.atomic
def delete_pass_mark_configuration(instance, user):
    """Delete a scoped pass mark, reverting to the legacy 40% default safely."""
    academic_session = instance.academic_session
    education_level = instance.education_level
    changed = instance.pass_mark != LEGACY_DEFAULT_PASS_MARK
    if changed:
        _ensure_pass_mark_change_is_safe(academic_session, education_level)
    previous_pass_mark = instance.pass_mark
    configuration_id = instance.id
    instance.delete()
    if changed:
        _invalidate_results_for_pass_mark_change(
            academic_session, education_level, user
        )
    log_audit_event(
        action=AuditAction.DELETE,
        category=AuditCategory.EXAMINATIONS,
        description=(
            f'Removed the {education_level} pass-mark override for '
            f'{academic_session.name}; the legacy 40.00% default now applies.'
        ),
        actor=user,
        metadata={
            'pass_mark_configuration_id': str(configuration_id),
            'academic_session_id': str(academic_session.id),
            'education_level': education_level,
            'previous_pass_mark': str(previous_pass_mark),
            'fallback_pass_mark': str(LEGACY_DEFAULT_PASS_MARK),
        },
    )


@transaction.atomic
def record_bulk_student_scores(validated_data, user):
    """Atomically validate and persist a score sheet using batched queries/writes.

    The original implementation performed one enrollment lookup, one score
    get_or_create and one save per student. This implementation resolves the
    full enrollment set and existing score set in two queries, then persists
    new and changed records with bulk_create/bulk_update. All business rules
    remain enforced before any write occurs.
    """
    academic_term = AcademicTerm.objects.select_related('session').get(
        pk=validated_data['academic_term']
    )
    academic_session = academic_term.session
    class_obj = Class.objects.get(pk=validated_data['class_obj'])
    class_arm = (
        ClassArm.objects.get(pk=validated_data['class_arm'])
        if validated_data.get('class_arm') else None
    )
    subject = Subject.objects.get(pk=validated_data['subject'])
    component = AssessmentComponent.objects.get(
        pk=validated_data['assessment_component']
    )
    scores_payload = validated_data['scores']

    if class_arm and class_arm.class_obj_id != class_obj.id:
        raise ValidationError({"class_arm": "The selected class arm does not belong to this class."})

    verify_teacher_subject_authority(
        user, academic_session, class_obj, subject, class_arm
    )

    if component.academic_term_id != academic_term.id:
        raise ValidationError({
            "assessment_component": "Component does not belong to the selected academic term."
        })
    if component.academic_session_id != academic_session.id:
        raise ValidationError({
            "assessment_component": "Component does not belong to the selected academic session."
        })
    if component.class_obj_id and component.class_obj_id != class_obj.id:
        raise ValidationError({
            "assessment_component": "Component is restricted to a different class."
        })
    if not component.is_active:
        raise ValidationError({"assessment_component": "Inactive assessment components cannot receive new scores."})
    if not get_applicable_components(
        academic_session, academic_term, class_obj
    ).filter(pk=component.pk).exists():
        raise ValidationError({
            "assessment_component": "This component is not active in the selected class/term assessment configuration."
        })

    use_term_registrations = term_curriculum_is_active(academic_term, class_obj)
    term_offering = get_term_offering(academic_term, class_obj, subject) if use_term_registrations else None
    class_subject = None
    if use_term_registrations:
        if term_offering is None:
            raise ValidationError({"subject": f"Subject '{subject.name}' is not offered in this class for the selected term."})
        if not term_offering.is_assessed:
            raise ValidationError({"subject": f"Subject '{subject.name}' is not enabled for assessment in this term."})
    else:
        class_subject = ClassSubject.objects.filter(
            academic_session=academic_session, class_obj=class_obj, subject=subject,
            is_active=True, subject__is_active=True,
        ).select_related('subject').first()
        if class_subject is None:
            raise ValidationError({"subject": f"Subject '{subject.name}' is not actively assigned to class '{class_obj.name}'."})

    # Result invalidation is class-wide, so every arm is checked and locked
    # even when this score sheet targets one selected arm.
    lock_class_result_scope_for_score_change(
        academic_session_id=academic_session.id,
        class_obj_id=class_obj.id,
        academic_term_id=academic_term.id,
    )

    active_enrollment_statuses = [
        StudentEnrollment.EnrollmentStatus.ENROLLED,
        StudentEnrollment.EnrollmentStatus.REPEATING,
    ]
    enrollment_ids = [item['student_enrollment'] for item in scores_payload]
    # Lock only the StudentEnrollment rows. class_arm is nullable, so the
    # select_related('class_arm') join is an OUTER JOIN; PostgreSQL rejects a
    # plain FOR UPDATE across the nullable side of that join. Restricting the
    # lock target to 'self' preserves the related-object prefetch while keeping
    # the enrollment rows protected for the duration of this transaction.
    enrollment_qs = StudentEnrollment.objects.select_for_update(of=('self',)).select_related(
        'student', 'student__user', 'class_obj', 'class_arm'
    ).filter(
        pk__in=enrollment_ids,
        academic_session=academic_session,
        class_obj=class_obj,
        status__in=active_enrollment_statuses,
    )
    if class_arm:
        enrollment_qs = enrollment_qs.filter(class_arm=class_arm)
    enrollments_by_id = {row.id: row for row in enrollment_qs}

    missing_ids = [str(enrollment_id) for enrollment_id in enrollment_ids
                   if enrollment_id not in enrollments_by_id]
    if missing_ids:
        raise ValidationError(
            "One or more student enrollments are not active for the selected "
            f"class/arm and academic session: {', '.join(missing_ids[:10])}."
        )

    if use_term_registrations:
        registered_enrollment_ids = get_confirmed_term_subject_enrollment_ids(
            academic_term, class_obj, term_offering, enrollment_ids=enrollment_ids,
        )
        ineligible_enrollments = [row for row in enrollments_by_id.values()
                                  if row.id not in registered_enrollment_ids]
    else:
        unconfirmed_enrollments = [row for row in enrollments_by_id.values()
                                   if not row.subjects_submitted or not row.subjects_confirmed]
        if unconfirmed_enrollments:
            names = ', '.join(str(row.student) for row in unconfirmed_enrollments[:5])
            raise ValidationError(
                f'{len(unconfirmed_enrollments)} selected student(s) have subject registrations '
                f'that have not been submitted and administrator-confirmed: {names}.'
            )
        registered_enrollment_ids = set(StudentEnrollmentSubject.objects.filter(
            class_subject=class_subject, student_enrollment_id__in=enrollment_ids,
        ).values_list('student_enrollment_id', flat=True))
        ineligible_enrollments = [row for row in enrollments_by_id.values()
                                  if row.id not in registered_enrollment_ids
                                  or not class_subject.is_available_for_track(row.academic_track)]
    if ineligible_enrollments:
        names = ', '.join(str(row.student) for row in ineligible_enrollments[:5])
        raise ValidationError(
            f"The subject '{subject.name}' is not registered or available for the academic track of "
            f'{len(ineligible_enrollments)} selected student(s): {names}.'
        )

    existing_scores = StudentScore.objects.select_for_update().filter(
        student_enrollment_id__in=enrollment_ids,
        academic_term=academic_term,
        subject=subject,
        assessment_component=component,
    )
    existing_by_enrollment = {
        score.student_enrollment_id: score for score in existing_scores
    }

    # Validate the entire batch before writing anything. This preserves the
    # all-or-nothing behaviour of the atomic service while avoiding per-row DB
    # lookups and per-row model saves.
    now = timezone.now()
    to_create = []
    to_update = []
    saved_ids = []
    for item in scores_payload:
        enrollment_id = item['student_enrollment']
        enrollment = enrollments_by_id[enrollment_id]
        raw_score = item.get('score')
        is_absent = item.get('is_absent', False)
        is_exempted = item.get('is_exempted', False)

        if is_absent and is_exempted:
            raise ValidationError(
                f"Student '{enrollment.student}' cannot be both absent and exempted."
            )
        if not is_absent and not is_exempted:
            if raw_score is None:
                raise ValidationError(
                    f"A numeric score is required for student '{enrollment.student}'."
                )
            if raw_score < 0 or raw_score > component.maximum_score:
                raise ValidationError(
                    f"Score {raw_score} for '{enrollment.student}' must be between 0 "
                    f"and {component.maximum_score} for {component.code}."
                )

        score_obj = existing_by_enrollment.get(enrollment_id)
        if score_obj is None:
            score_obj = StudentScore(
                student_enrollment=enrollment,
                academic_term=academic_term,
                subject=subject,
                assessment_component=component,
                score=None if (is_absent or is_exempted) else raw_score,
                is_absent=is_absent,
                is_exempted=is_exempted,
                max_score_snapshot=component.maximum_score,
                weight_snapshot=component.weight_percentage,
                entered_by=user,
                last_modified_by=user,
                remarks=item.get('remarks', ''),
            )
            to_create.append(score_obj)
        else:
            if (
                score_obj.status == StudentScore.ScoreSubmissionStatus.SUBMITTED
                and not is_admin_user(user)
            ):
                raise PermissionDenied(
                    f"Score for '{enrollment.student}' has already been submitted "
                    "and can only be changed by an administrator after reopening."
                )
            score_obj.score = None if (is_absent or is_exempted) else raw_score
            score_obj.is_absent = is_absent
            score_obj.is_exempted = is_exempted
            score_obj.last_modified_by = user
            score_obj.updated_at = now
            if 'remarks' in item:
                score_obj.remarks = item['remarks']
            to_update.append(score_obj)
        saved_ids.append(score_obj.pk)

    if to_create:
        StudentScore.objects.bulk_create(to_create, batch_size=500)
    if to_update:
        StudentScore.objects.bulk_update(
            to_update,
            fields=[
                'score', 'is_absent', 'is_exempted', 'last_modified_by',
                'remarks', 'updated_at',
            ],
            batch_size=500,
        )

    if saved_ids:
        invalidate_results_after_score_change(
            enrollments_by_id[enrollment_ids[0]], academic_term, user
        )

    log_audit_event(
        action=AuditAction.CREATE,
        category=AuditCategory.EXAMINATIONS,
        description=(
            f"Recorded/updated {len(saved_ids)} student score(s) "
            f"for component {component.code}."
        ),
        actor=user,
        metadata={
            "academic_term_id": str(academic_term.id),
            "class_id": str(class_obj.id),
            "class_arm_id": str(class_arm.id) if class_arm else None,
            "subject_id": str(subject.id),
            "component_id": str(component.id),
            "component_code": component.code,
            "scores_count": len(saved_ids),
            "created_count": len(to_create),
            "updated_count": len(to_update),
        },
    )

    # Re-fetch with all serializer relations preloaded to avoid response-time
    # N+1 queries after bulk_create/bulk_update.
    refreshed_by_id = {
        score.pk: score
        for score in StudentScore.objects.select_related(
            'student_enrollment__student__user',
            'student_enrollment__class_obj',
            'student_enrollment__class_arm',
            'academic_term', 'subject', 'assessment_component',
        ).filter(pk__in=saved_ids)
    }
    return [refreshed_by_id[score_id] for score_id in saved_ids]


@transaction.atomic
def submit_subject_scores(academic_term_id, class_id, subject_id, user, class_arm_id=None):
    """
    Submit a complete score sheet for one class/arm, subject and term.

    Every submitted and confirmed student registered for this subject must have
    a saved score/absence/exemption record for every applicable active component
    before any draft row changes state. Validation is performed server-side.
    """
    academic_term = AcademicTerm.objects.select_related('session').get(
        pk=academic_term_id
    )
    academic_session = academic_term.session
    class_obj = Class.objects.get(pk=class_id)
    class_arm = ClassArm.objects.get(pk=class_arm_id) if class_arm_id else None
    subject = Subject.objects.get(pk=subject_id)

    if class_arm and class_arm.class_obj_id != class_obj.id:
        raise ValidationError({"class_arm": "The selected class arm does not belong to this class."})

    verify_teacher_subject_authority(
        user, academic_session, class_obj, subject, class_arm
    )

    use_term_registrations = term_curriculum_is_active(academic_term, class_obj)
    term_offering = get_term_offering(academic_term, class_obj, subject) if use_term_registrations else None
    class_subject = None
    if use_term_registrations:
        if term_offering is None:
            raise ValidationError({"subject": "The selected subject is not offered for this class and term."})
        if not term_offering.is_assessed:
            raise ValidationError({"subject": "The selected subject is not enabled for assessment in this term."})
    else:
        class_subject = ClassSubject.objects.filter(
            academic_session=academic_session, class_obj=class_obj, subject=subject,
            is_active=True, subject__is_active=True,
        ).select_related('subject').first()
        if class_subject is None:
            raise ValidationError({"subject": "The selected subject is not active for this class."})

    locked_statuses = [
        ResultWorkflowStatus.APPROVED,
        ResultWorkflowStatus.PUBLISHED,
        ResultWorkflowStatus.LOCKED,
    ]
    locked_results = StudentResult.objects.filter(
        student_enrollment__academic_session=academic_session,
        student_enrollment__class_obj=class_obj,
        academic_term=academic_term,
        subject=subject,
        status__in=locked_statuses,
    )
    locked_summaries = StudentTermSummary.objects.filter(
        student_enrollment__academic_session=academic_session,
        student_enrollment__class_obj=class_obj,
        academic_term=academic_term,
        status__in=locked_statuses,
    )
    if class_arm:
        locked_results = locked_results.filter(student_enrollment__class_arm=class_arm)
        locked_summaries = locked_summaries.filter(student_enrollment__class_arm=class_arm)
    if locked_results.exists() or locked_summaries.exists():
        raise ValidationError(
            "Results are already approved, published or locked. Reopen the result workflow first."
        )

    components = list(get_applicable_components(
        academic_session, academic_term, class_obj
    ))
    if not components:
        raise ValidationError(
            "No active assessment components are configured for this class and term."
        )

    active_enrollment_statuses = [
        StudentEnrollment.EnrollmentStatus.ENROLLED,
        StudentEnrollment.EnrollmentStatus.REPEATING,
    ]
    enrollments_qs = StudentEnrollment.objects.filter(
        academic_session=academic_session, class_obj=class_obj,
        status__in=active_enrollment_statuses,
    )
    if class_arm:
        enrollments_qs = enrollments_qs.filter(class_arm=class_arm)
    if use_term_registrations:
        eligible_ids = get_confirmed_term_subject_enrollment_ids(
            academic_term, class_obj, term_offering,
        )
        enrollments = list(enrollments_qs.filter(pk__in=eligible_ids).select_related('student').distinct())
    else:
        enrollments_qs = enrollments_qs.filter(
            subjects_submitted=True, subjects_confirmed=True,
            subject_registrations__class_subject=class_subject,
        )
        enrollments = [
            enrollment for enrollment in enrollments_qs.select_related('student').distinct()
            if class_subject.is_available_for_track(enrollment.academic_track)
        ]

    if not enrollments:
        raise ValidationError(
            "No active, confirmed student registrations are eligible for this subject and class/arm."
        )

    component_ids = [component.id for component in components]
    existing_scores = StudentScore.objects.filter(
        student_enrollment__in=enrollments,
        academic_term=academic_term,
        subject=subject,
        assessment_component_id__in=component_ids,
    ).values_list('student_enrollment_id', 'assessment_component_id')

    saved_pairs = set(existing_scores)
    missing_pairs = [
        (enrollment.id, component.id)
        for enrollment in enrollments
        for component in components
        if (enrollment.id, component.id) not in saved_pairs
    ]
    if missing_pairs:
        sample = missing_pairs[:5]
        raise ValidationError({
            "score_sheet": (
                f"Score sheet is incomplete: {len(missing_pairs)} student/component "
                "entry or entries are missing. Save a score, absence or approved "
                "exemption for every active student and applicable component before submitting."
            ),
            "missing_count": len(missing_pairs),
            "sample_missing": [
                {
                    "student_enrollment": str(enrollment_id),
                    "assessment_component": str(component_id),
                }
                for enrollment_id, component_id in sample
            ],
        })

    scores_qs = StudentScore.objects.select_for_update().filter(
        student_enrollment__in=enrollments,
        academic_term=academic_term,
        subject=subject,
        assessment_component_id__in=component_ids,
    )
    now = timezone.now()
    updated_count = scores_qs.filter(
        status=StudentScore.ScoreSubmissionStatus.DRAFT
    ).update(
        status=StudentScore.ScoreSubmissionStatus.SUBMITTED,
        submitted_at=now,
        last_modified_by=user,
    )

    if updated_count == 0:
        raise ValidationError("No draft score records were found to submit for this class and subject.")

    ResultWorkflowAudit.objects.create(
        academic_session=academic_session,
        academic_term=academic_term,
        class_obj=class_obj,
        class_arm=class_arm,
        subject=subject,
        previous_status=ResultWorkflowStatus.DRAFT,
        new_status=ResultWorkflowStatus.SCORES_SUBMITTED,
        performed_by=user,
        reason=f"Submitted {updated_count} score record(s) for review."
    )

    log_audit_event(
        action=AuditAction.UPDATE,
        category=AuditCategory.EXAMINATIONS,
        description=(
            f"Submitted {updated_count} score record(s) for review "
            f"(Subject: {subject.name}, Class: {class_obj.name})."
        ),
        actor=user,
        metadata={
            "term_id": str(academic_term_id),
            "class_id": str(class_id),
            "class_arm_id": str(class_arm_id) if class_arm_id else None,
            "subject_id": str(subject_id),
            "submitted_count": updated_count,
            "components_count": len(components),
            "students_count": len(enrollments),
        },
    )
    return updated_count


def _assign_standard_rankings(records, score_field: str, position_field: str, persist=True):
    """Apply standard competition ranking (1, 2, 2, 4) in descending order.

    ``persist=False`` is used by the class computation path so all calculated
    rows can be written in batches rather than issuing one UPDATE per record.
    """
    sorted_records = sorted(
        records,
        key=lambda record: getattr(record, score_field),
        reverse=True,
    )
    current_rank = 0
    previous_score = None

    for index, record in enumerate(sorted_records, start=1):
        value = getattr(record, score_field)
        if value != previous_score:
            current_rank = index
            previous_score = value
        setattr(record, position_field, current_rank)
        if persist:
            record.save(update_fields=[position_field])


@transaction.atomic
def compute_class_term_results(academic_term_id, class_id, user, class_arm_id=None, allow_incomplete_assessments=False, enrollment_ids=None, write_audit=True):
    """Compute a class/term result set with batched reads and writes.

    Calculation rules are intentionally preserved:
    - ENROLLED and REPEATING students with submitted, administrator-confirmed subject registrations are included.
    - A subject result is created only for subjects registered and available to that student's academic track.
    - Missing/draft components and all-components-exempted subjects are incomplete.
    - Absence contributes zero; exemption redistributes the remaining weight.
    - Grade boundaries use the existing session/level fallback precedence.
    - Rankings use standard competition ranking and complete records only.
    - Subject pass counts use the independently configured session/level pass mark.

    The previous implementation queried scores and performed update_or_create
    inside student/subject loops. This version loads scores, existing results,
    summaries and grading scales once, computes in memory, then writes in batches.
    """
    if not is_admin_user(user):
        raise PermissionDenied(
            'Only administrators can trigger full class result computations.'
        )
    if allow_incomplete_assessments and not is_super_admin_account(user):
        raise PermissionDenied('Only SUPER_ADMIN can compute results with incomplete assessments.')

    academic_term = AcademicTerm.objects.select_related('session').get(
        pk=academic_term_id
    )
    academic_session = academic_term.session
    class_obj = Class.objects.get(pk=class_id)
    if term_curriculum_is_active(academic_term, class_obj):
        # Serialize the pilot roster snapshot with live term registration
        # confirmation and curriculum activation. Legacy computation is unchanged.
        class_obj = Class.objects.select_for_update().get(pk=class_id)
    class_arm = ClassArm.objects.get(pk=class_arm_id) if class_arm_id else None

    if class_arm and class_arm.class_obj_id != class_obj.id:
        raise ValidationError({'class_arm': 'The selected class arm does not belong to this class.'})

    pending_corrections = ScoreCorrectionRequest.objects.filter(
        student_score__academic_term=academic_term,
        student_score__student_enrollment__academic_session=academic_session,
        student_score__student_enrollment__class_obj=class_obj,
        status=ScoreCorrectionRequest.Status.PENDING,
    )
    # A correction can invalidate class-wide positions and averages, so any
    # pending request in any arm blocks computation for this class/term.
    pending_correction_count = pending_corrections.count()
    if pending_correction_count:
        raise ValidationError(
            f'{pending_correction_count} score correction request(s) are awaiting review. '
            'Approve or reject them before computing results.'
        )

    components = list(get_applicable_components(
        academic_session, academic_term, class_obj
    ))
    if not components:
        raise ValidationError(
            f"No active assessment components are configured for '{class_obj.name}' in '{academic_term}'."
        )

    total_weight = sum(
        (component.weight_percentage for component in components),
        Decimal('0.00'),
    )
    if total_weight != Decimal('100.00'):
        raise ValidationError(
            f"Active assessment component weights for '{class_obj.name}' sum to "
            f'{total_weight}%, but must equal 100.00%.'
        )

    use_term_registrations = term_curriculum_is_active(academic_term, class_obj)
    subject_links = []
    if not use_term_registrations:
        subject_links = list(class_obj.class_subjects.filter(
            academic_session=academic_session,
            is_active=True,
            subject__is_active=True,
        ).select_related('subject').order_by('display_order', 'subject__name'))

    active_enrollment_statuses = [
        StudentEnrollment.EnrollmentStatus.ENROLLED,
        StudentEnrollment.EnrollmentStatus.REPEATING,
    ]
    enrollments_qs = StudentEnrollment.objects.filter(
        academic_session=academic_session,
        class_obj=class_obj,
        status__in=active_enrollment_statuses,
    )
    if class_arm:
        enrollments_qs = enrollments_qs.filter(class_arm=class_arm)
    if enrollment_ids is not None:
        enrollments_qs = enrollments_qs.filter(pk__in=enrollment_ids)
    enrollments = list(enrollments_qs.select_related('student', 'class_arm'))
    if not enrollments:
        raise ValidationError('No active student enrollments found for the selected class/arm.')

    enrollment_ids = [enrollment.id for enrollment in enrollments]
    enrollment_by_id = {enrollment.id: enrollment for enrollment in enrollments}
    component_ids = [component.id for component in components]
    subjects_by_enrollment = {enrollment.id: [] for enrollment in enrollments}
    registered_pairs = set()
    subject_by_id = {}

    if use_term_registrations:
        confirmed_ids = get_confirmed_term_registration_enrollment_ids(
            academic_term, class_obj, enrollment_ids=enrollment_ids,
        )
        unconfirmed_enrollments = [
            enrollment for enrollment in enrollments if enrollment.id not in confirmed_ids
        ]
        if unconfirmed_enrollments:
            sample_names = ', '.join(str(enrollment.student) for enrollment in unconfirmed_enrollments[:5])
            raise ValidationError(
                f'Cannot compute class results because {len(unconfirmed_enrollments)} active student(s) '
                f'have not had their term subject registration confirmed. Pending: {sample_names}.'
            )
        term_rows = get_confirmed_term_subject_rows(
            academic_term, class_obj, enrollment_ids=enrollment_ids,
        )
        for selection in term_rows:
            enrollment = selection.registration.student_enrollment
            offering = selection.offering
            if not term_offering_available_for_track(class_obj, offering, selection.registration.academic_track):
                continue
            subject = offering.subject
            subject_by_id[subject.id] = subject
            subjects_by_enrollment[enrollment.id].append(subject)
            registered_pairs.add((enrollment.id, subject.id))
    else:
        unconfirmed_enrollments = [
            enrollment for enrollment in enrollments
            if not enrollment.subjects_submitted or not enrollment.subjects_confirmed
        ]
        if unconfirmed_enrollments:
            sample_names = ', '.join(str(enrollment.student) for enrollment in unconfirmed_enrollments[:5])
            raise ValidationError(
                f'Cannot compute class results because {len(unconfirmed_enrollments)} active student(s) '
                f'have not had their subject registration confirmed by an administrator. '
                f'enrollment(s) are still pending: {sample_names}.'
            )
        registered_rows = list(StudentEnrollmentSubject.objects.filter(
            student_enrollment_id__in=enrollment_ids,
            class_subject__academic_session=academic_session,
            class_subject__class_obj=class_obj,
            class_subject__is_active=True,
            class_subject__subject__is_active=True,
        ).select_related('class_subject__subject').order_by(
            'class_subject__display_order', 'class_subject__subject__name'
        ))
        subject_by_id = {link.subject_id: link.subject for link in subject_links}
        for registration in registered_rows:
            enrollment = enrollment_by_id[registration.student_enrollment_id]
            link = registration.class_subject
            if not link.is_available_for_track(enrollment.academic_track):
                continue
            subjects_by_enrollment[enrollment.id].append(link.subject)
            registered_pairs.add((enrollment.id, link.subject_id))

    empty_enrollments = [
        enrollment for enrollment in enrollments
        if not subjects_by_enrollment[enrollment.id]
    ]
    if empty_enrollments:
        sample_names = ', '.join(str(enrollment.student) for enrollment in empty_enrollments[:5])
        raise ValidationError(
            f'{len(empty_enrollments)} active student(s) have no eligible registered subjects. '
            f'Correct their term curriculum before computing results: {sample_names}.'
        )

    subject_ids = list(dict.fromkeys(subject_id for _, subject_id in registered_pairs))
    subjects = [subject_by_id[subject_id] for subject_id in subject_ids]
    if not subjects:
        raise ValidationError(f"No confirmed subject registrations are available for '{class_obj.name}'.")

    locked_summary_exists = StudentTermSummary.objects.filter(
        student_enrollment_id__in=enrollment_ids,
        academic_term=academic_term,
        status__in=LOCKED_RESULT_STATES,
    ).exists()
    locked_result_rows = StudentResult.objects.filter(
        student_enrollment_id__in=enrollment_ids,
        academic_term=academic_term,
        subject_id__in=subject_ids,
        status__in=LOCKED_RESULT_STATES,
    ).values_list('student_enrollment_id', 'subject_id')
    has_locked_registered_result = any(
        (enrollment_id, subject_id) in registered_pairs
        for enrollment_id, subject_id in locked_result_rows
    )
    if locked_summary_exists or has_locked_registered_result:
        raise ValidationError(
            'Cannot recompute results that are already APPROVED, PUBLISHED or LOCKED. '
            'Reopen the results first.'
        )

    draft_score_pairs = StudentScore.objects.filter(
        student_enrollment_id__in=enrollment_ids,
        academic_term=academic_term,
        subject_id__in=subject_ids,
        status=StudentScore.ScoreSubmissionStatus.DRAFT,
    ).values_list('student_enrollment_id', 'subject_id')
    draft_count = sum(
        1 for pair in draft_score_pairs if pair in registered_pairs
    )
    if draft_count and not allow_incomplete_assessments:
        raise ValidationError(
            f'Draft score records remain ({draft_count}). Submit all registered subject score sheets '
            'before computing class results. SUPER_ADMIN may explicitly override this assessment-completeness check.'
        )

    now = timezone.now()
    pass_mark = get_pass_mark_for_scope(academic_session, class_obj.education_level)
    grading_scales = _load_grading_scales_for_scope(
        academic_session, class_obj.education_level
    )

    # One score query for the complete class/arm, indexed in memory by the
    # enrollment, subject and assessment-component tuple.
    score_rows = StudentScore.objects.filter(
        student_enrollment_id__in=enrollment_ids,
        academic_term=academic_term,
        subject_id__in=subject_ids,
        assessment_component_id__in=component_ids,
    ).only(
        'id', 'student_enrollment_id', 'subject_id', 'assessment_component_id',
        'score', 'is_absent', 'is_exempted', 'status',
        'max_score_snapshot', 'weight_snapshot',
    )
    scores_by_enrollment = {}
    for score_row in score_rows:
        if (score_row.student_enrollment_id, score_row.subject_id) not in registered_pairs:
            continue
        scores_by_enrollment.setdefault(score_row.student_enrollment_id, {}).setdefault(
            score_row.subject_id, {}
        )[score_row.assessment_component_id] = score_row

    # Load current result rows once so we can update existing records and create
    # missing records without per-student update_or_create calls.
    existing_result_rows = list(StudentResult.objects.filter(
        student_enrollment_id__in=enrollment_ids,
        academic_term=academic_term,
        subject_id__in=subject_ids,
    ))
    existing_results_by_key = {
        (result.student_enrollment_id, result.subject_id): result
        for result in existing_result_rows
    }

    results_by_student = {}
    results_by_subject = {subject.id: [] for subject in subjects}
    all_results = []
    new_results = []
    updated_results = []

    for enrollment in enrollments:
        student_score_map = scores_by_enrollment.get(enrollment.id, {})
        student_results = []

        student_subjects = subjects_by_enrollment[enrollment.id]
        for subject in student_subjects:
            component_map = student_score_map.get(subject.id, {})
            ca_sum = Decimal('0.00')
            exam_sum = Decimal('0.00')
            exempted_weight = Decimal('0.00')
            is_incomplete = False

            for component in components:
                score_record = component_map.get(component.id)
                if score_record is None:
                    is_incomplete = True
                    continue
                if score_record.status != StudentScore.ScoreSubmissionStatus.SUBMITTED:
                    is_incomplete = True
                    continue
                if score_record.is_absent:
                    continue
                if score_record.is_exempted:
                    exempted_weight += score_record.weight_snapshot
                    continue
                if score_record.score is None:
                    is_incomplete = True
                    continue

                weighted = score_record.weighted_score
                if component.category == AssessmentCategory.EXAMINATION:
                    exam_sum += weighted
                else:
                    ca_sum += weighted

            raw_total = ca_sum + exam_sum
            remaining_weight = Decimal('100.00') - exempted_weight
            if remaining_weight <= Decimal('0.00'):
                is_incomplete = True
                final_total = raw_total.quantize(
                    Decimal('0.01'), rounding=ROUND_HALF_UP
                )
            elif exempted_weight > Decimal('0.00'):
                final_total = (
                    (raw_total / remaining_weight) * Decimal('100.00')
                ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            else:
                final_total = raw_total.quantize(
                    Decimal('0.01'), rounding=ROUND_HALF_UP
                )

            grade_scale = (
                _resolve_grade_from_scales(
                    final_total, grading_scales, academic_session,
                    class_obj.education_level,
                )
                if not is_incomplete else None
            )
            if not is_incomplete and grade_scale is None:
                raise ValidationError({
                    'grading_scale': (
                        f'No active grading-scale range covers {final_total:.2f}% for '
                        f'{enrollment.student} in {subject.name}.'
                    )
                })
            if not is_incomplete and (
                not (grade_scale.grade_letter or '').strip()
                or not (grade_scale.remark or '').strip()
            ):
                raise ValidationError({
                    'grading_scale': (
                        f'The grading-scale entry for {final_total:.2f}% must include '
                        'both a grade letter and a grading remark.'
                    )
                })

            key = (enrollment.id, subject.id)
            result = existing_results_by_key.get(key)
            is_new = result is None
            if is_new:
                result = StudentResult(
                    student_enrollment=enrollment,
                    academic_term=academic_term,
                    subject=subject,
                )

            result.ca_total = ca_sum.quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP
            )
            result.exam_score = exam_sum.quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP
            )
            result.total_score = final_total
            result.grade = grade_scale.grade_letter if grade_scale else None
            result.grade_point = (
                grade_scale.grade_point if grade_scale else Decimal('0.00')
            )
            result.remark = (
                grade_scale.remark if grade_scale
                else ('Incomplete assessment' if is_incomplete else '')
            )
            result.is_incomplete = is_incomplete
            result.status = ResultWorkflowStatus.UNDER_REVIEW
            result.computed_at = now
            if not is_new:
                result.updated_at = now
                updated_results.append(result)
            else:
                new_results.append(result)

            student_results.append(result)
            results_by_subject[subject.id].append(result)
            all_results.append(result)

        results_by_student[enrollment.id] = student_results

    # Subject statistics and rankings are calculated from the in-memory result
    # objects. A subject with no complete results receives zero statistics;
    # this also avoids the old uninitialised highest/lowest/average edge case.
    result_update_fields = [
        'ca_total', 'exam_score', 'total_score', 'grade', 'grade_point', 'remark',
        'is_incomplete', 'status', 'computed_at', 'class_highest', 'class_lowest',
        'class_average', 'subject_position', 'updated_at',
    ]
    for subject in subjects:
        subject_results = results_by_subject.get(subject.id, [])
        complete_results = [result for result in subject_results if not result.is_incomplete]

        if complete_results:
            scores = [result.total_score for result in complete_results]
            highest = max(scores).quantize(Decimal('0.01'))
            lowest = min(scores).quantize(Decimal('0.01'))
            average = (
                sum(scores, Decimal('0.00')) / Decimal(len(scores))
            ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            _assign_standard_rankings(
                complete_results, 'total_score', 'subject_position', persist=False
            )
        else:
            highest = Decimal('0.00')
            lowest = Decimal('0.00')
            average = Decimal('0.00')

        for result in subject_results:
            result.class_highest = highest
            result.class_lowest = lowest
            result.class_average = average
            if result.is_incomplete:
                result.subject_position = None

    # Prepare term summaries in memory, preserving existing remarks and workflow
    # metadata while replacing only computed fields.
    existing_summary_rows = list(StudentTermSummary.objects.filter(
        student_enrollment_id__in=enrollment_ids,
        academic_term=academic_term,
    ))
    existing_summaries_by_enrollment = {
        summary.student_enrollment_id: summary
        for summary in existing_summary_rows
    }
    new_summaries = []
    updated_summaries = []
    summaries = []
    complete_summaries = []
    total_students = len(enrollments)

    for enrollment in enrollments:
        student_results = results_by_student.get(enrollment.id, [])
        complete_results = [result for result in student_results if not result.is_incomplete]
        has_incomplete = len(complete_results) != len(student_results)
        overall_total = sum(
            (result.total_score for result in complete_results), Decimal('0.00')
        ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        if complete_results:
            overall_average = (
                overall_total / Decimal(len(complete_results))
            ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            overall_gpa = (
                sum(
                    (result.grade_point for result in complete_results),
                    Decimal('0.00'),
                ) / Decimal(len(complete_results))
            ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        else:
            overall_average = Decimal('0.00')
            overall_gpa = Decimal('0.00')

        # Pass mark is deliberately independent of the letter-grade ranges.
        passed_count = sum(
            1 for result in complete_results if result.total_score >= pass_mark
        )

        summary = existing_summaries_by_enrollment.get(enrollment.id)
        is_new = summary is None
        if is_new:
            summary = StudentTermSummary(
                student_enrollment=enrollment,
                academic_term=academic_term,
            )
        else:
            summary.updated_at = now

        summary.subjects_offered = len(student_results)
        summary.subjects_passed = passed_count
        summary.total_score = overall_total
        summary.average_score = overall_average
        summary.gpa = overall_gpa
        summary.total_students_in_class = total_students
        summary.class_position = None
        summary.arm_position = None
        summary.status = ResultWorkflowStatus.UNDER_REVIEW

        if is_new:
            new_summaries.append(summary)
        else:
            updated_summaries.append(summary)
        summaries.append(summary)
        if not has_incomplete:
            complete_summaries.append(summary)

    if class_arm:
        _assign_standard_rankings(
            complete_summaries, 'average_score', 'arm_position', persist=False
        )
    else:
        _assign_standard_rankings(
            complete_summaries, 'average_score', 'class_position', persist=False
        )
        # A whole-class computation produces both the class-wide position and
        # each student's position within their own arm. Group using the already
        # loaded enrollment map to avoid one database query per summary.
        summaries_by_arm = {}
        for summary in complete_summaries:
            arm_id = enrollment_by_id[summary.student_enrollment_id].class_arm_id
            summaries_by_arm.setdefault(arm_id, []).append(summary)
        for arm_summaries in summaries_by_arm.values():
            _assign_standard_rankings(
                arm_summaries, 'average_score', 'arm_position', persist=False
            )

    # The denominator shown on the report card reflects students with a
    # complete, rankable result in the selected computation scope.
    rankable_student_count = len(complete_summaries)
    for summary in summaries:
        summary.total_students_in_class = rankable_student_count

    # Persist in batches. StudentResult and StudentTermSummary do not implement
    # custom save hooks; all computed fields are assigned explicitly above.
    if new_results:
        StudentResult.objects.bulk_create(new_results, batch_size=500)
    if updated_results:
        StudentResult.objects.bulk_update(
            updated_results, result_update_fields, batch_size=500
        )

    summary_update_fields = [
        'subjects_offered', 'subjects_passed', 'total_score', 'average_score',
        'gpa', 'total_students_in_class', 'class_position', 'arm_position',
        'status', 'updated_at',
    ]
    if new_summaries:
        StudentTermSummary.objects.bulk_create(new_summaries, batch_size=500)
    if updated_summaries:
        StudentTermSummary.objects.bulk_update(
            updated_summaries, summary_update_fields, batch_size=500
        )

    if write_audit:
        ResultWorkflowAudit.objects.create(
            academic_session=academic_session,
            academic_term=academic_term,
            class_obj=class_obj,
            class_arm=class_arm,
            previous_status=ResultWorkflowStatus.SCORES_SUBMITTED,
            new_status=ResultWorkflowStatus.UNDER_REVIEW,
            performed_by=user,
            reason=(
                f'Computed term results for {len(summaries)} student(s); '
                f'{len(registered_pairs)} student-subject registration(s) across '
                f'{len(subjects)} distinct subject(s) were included. Pass mark: {pass_mark}%. '
                f'Incomplete-assessment override: {"YES" if allow_incomplete_assessments else "NO"}.'
            ),
        )

    incomplete_count = sum(1 for result in all_results if result.is_incomplete)
    if write_audit:
        log_audit_event(
            action=AuditAction.CREATE,
            category=AuditCategory.EXAMINATIONS,
            description=(
                f'Computed term results for {len(enrollments)} student(s) '
                f'in {class_obj.name}; {incomplete_count} subject result(s) are incomplete.'
            ),
            actor=user,
            metadata={
                'term_id': str(academic_term.id),
                'class_id': str(class_obj.id),
                'class_arm_id': str(class_arm.id) if class_arm else None,
                'computed_count': len(enrollments),
                'subjects_count': len(subjects),
                'registered_student_subject_pairs': len(registered_pairs),
                'incomplete_subject_results': incomplete_count,
                'incomplete_assessment_override': bool(allow_incomplete_assessments),
                'pass_mark': str(pass_mark),
                'education_level': class_obj.education_level,
                'created_subject_results': len(new_results),
                'updated_subject_results': len(updated_results),
                'created_term_summaries': len(new_summaries),
                'updated_term_summaries': len(updated_summaries),
            },
        )
    return summaries


@transaction.atomic
def reset_class_term_result_computation(*, academic_term_id, class_id, user, reason):
    """Reset unpublished computed results for an entire class/term; preserve source data."""
    if not user or not getattr(user, 'is_authenticated', False) or not is_super_admin_account(user):
        raise PermissionDenied('Only a SUPER_ADMIN can reset result computation.')
    if not reason or len(str(reason).strip()) < 10:
        raise ValidationError({'reason': 'Provide a detailed reset reason of at least 10 characters.'})

    academic_term = AcademicTerm.objects.select_related('session').filter(pk=academic_term_id).first()
    if academic_term is None:
        raise NotFound('The selected academic term does not exist.')
    class_obj = Class.objects.filter(pk=class_id).first()
    if class_obj is None:
        raise NotFound('The selected class does not exist.')

    summaries = list(StudentTermSummary.objects.select_for_update().filter(
        academic_term=academic_term,
        student_enrollment__academic_session=academic_term.session,
        student_enrollment__class_obj=class_obj,
    ).select_related('student_enrollment__student'))
    results = list(StudentResult.objects.select_for_update().filter(
        academic_term=academic_term,
        student_enrollment__academic_session=academic_term.session,
        student_enrollment__class_obj=class_obj,
    ))

    protected_states = {ResultWorkflowStatus.PUBLISHED, ResultWorkflowStatus.LOCKED}
    published_summary = any(
        summary.status in protected_states or summary.published_at is not None or summary.published_by_id is not None
        for summary in summaries
    )
    published_result = any(result.status in protected_states for result in results)
    was_previously_published = ResultWorkflowAudit.objects.filter(
        academic_session=academic_term.session,
        academic_term=academic_term,
        class_obj=class_obj,
        new_status__in=[ResultWorkflowStatus.PUBLISHED, ResultWorkflowStatus.LOCKED],
    ).exists()
    if published_summary or published_result or was_previously_published:
        raise ValidationError(
            'Computation cannot be reset because at least one result in this class/term '
            'has already been published or locked. Results that have ever been published '
            'must use the controlled reopening and correction workflow.'
        )

    previous_states = {
        row.status for row in summaries
    } | {
        row.status for row in results
    }
    # Prevent any queued/failed/in-flight job for any arm from recreating results
    # after the class-wide reset. select_for_update serializes this with batch workers.
    from .models import ResultProcessingJob
    recovery_jobs = ResultProcessingJob.objects.select_for_update().filter(
        academic_term=academic_term, class_obj=class_obj,
    ).exclude(status__in=[ResultProcessingJob.Status.COMPLETED, ResultProcessingJob.Status.CANCELLED])
    recovery_job_ids = list(recovery_jobs.values_list('pk', flat=True))
    ResultProcessingJob.objects.filter(pk__in=recovery_job_ids).update(
        status=ResultProcessingJob.Status.CANCELLED,
        failure_message=f'Cancelled during SUPER_ADMIN computation reset: {str(reason).strip()[:3500]}',
        completed_at=timezone.now(), updated_at=timezone.now(),
    )
    if not previous_states:
        previous_states = {ResultWorkflowStatus.DRAFT}

    deleted_subject_results = StudentResult.objects.filter(
        academic_term=academic_term,
        student_enrollment__academic_session=academic_term.session,
        student_enrollment__class_obj=class_obj,
    ).delete()[0]

    # Preserve non-computed report-card information (remarks, attendance,
    # affective/psychomotor ratings and examination link) for the next run.
    reset_summary_count = StudentTermSummary.objects.filter(
        academic_term=academic_term,
        student_enrollment__academic_session=academic_term.session,
        student_enrollment__class_obj=class_obj,
    ).update(
        subjects_offered=0,
        subjects_passed=0,
        total_score=Decimal('0.00'),
        average_score=Decimal('0.00'),
        gpa=Decimal('0.00'),
        class_position=None,
        arm_position=None,
        total_students_in_class=0,
        status=ResultWorkflowStatus.DRAFT,
        approved_by=None,
        approved_at=None,
        published_by=None,
        published_at=None,
        updated_at=timezone.now(),
    )

    clean_reason = str(reason).strip()
    for previous_state in previous_states:
        ResultWorkflowAudit.objects.create(
            academic_session=academic_term.session,
            academic_term=academic_term,
            class_obj=class_obj,
            class_arm=None,
            previous_status=previous_state,
            new_status=ResultWorkflowStatus.DRAFT,
            performed_by=user,
            reason=f'COMPUTATION RESET: {clean_reason}',
        )

    log_audit_event(
        action=AuditAction.DELETE,
        category=AuditCategory.EXAMINATIONS,
        description=(
            f'SUPER_ADMIN reset unpublished result computation for {class_obj.name} '
            f'({academic_term.session.name}, {academic_term.get_name_display()}). '
            f'{deleted_subject_results} computed subject result(s) were deleted and '
            f'{reset_summary_count} term summary record(s) were returned to DRAFT.'
        ),
        actor=user,
        affected_object=class_obj,
        previous_values={
            'workflow_statuses': sorted(previous_states),
            'subject_result_count': deleted_subject_results,
            'term_summary_count': reset_summary_count,
        },
        new_values={
            'subject_results': 'deleted',
            'term_summaries': 'DRAFT',
            'source_scores': 'preserved',
            'subject_registrations': 'preserved',
            'report_card_supplementary_data': 'preserved',
        },
        metadata={
            'academic_session_id': str(academic_term.session_id),
            'academic_term_id': str(academic_term.id),
            'class_id': str(class_obj.id),
            'scope': 'ALL_CLASS_ARMS',
            'deleted_subject_results': deleted_subject_results,
            'reset_term_summaries': reset_summary_count,
            'source_scores_preserved': True,
            'reason': clean_reason,
        },
    )
    return {
        'deleted_subject_results': deleted_subject_results,
        'reset_term_summaries': reset_summary_count,
        'preserved_source_scores': True,
        'preserved_subject_registrations': True,
    }


def notify_class_result_publication(*, academic_term, academic_session, class_obj, class_arm_id, active_enrollments, notification_key, now=None):
    """Queue publication notices only after the complete visible scope is released."""
    try:
        from apps.communications.models import NotificationCategory
        from apps.communications.services import notify_users
        from apps.students.models import StudentGuardian
        from .models import ResultPublicationHold
        now = now or timezone.now()
        held_student_ids = set(ResultPublicationHold.objects.filter(
            academic_term=academic_term,
            student_id__in=[item.student_id for item in active_enrollments],
            status=ResultPublicationHold.Status.ACTIVE,
        ).values_list('student_id', flat=True))
        held_enrollments = [item for item in active_enrollments if item.student_id in held_student_ids]
        available_enrollments = [item for item in active_enrollments if item.student_id not in held_student_ids]
        notice_message = f'Results for {academic_term.get_name_display()} ({academic_session.name}) have been published by the school.'
        available_student_ids = [str(item.student.user_id) for item in available_enrollments if item.student.user_id]
        available_guardian_ids = list(StudentGuardian.objects.filter(
            student_id__in=[item.student_id for item in available_enrollments],
            receives_notifications=True, guardian__is_active=True,
        ).values_list('guardian_id', flat=True))
        held_student_user_ids = [str(item.student.user_id) for item in held_enrollments if item.student.user_id]
        held_guardian_ids = list(StudentGuardian.objects.filter(
            student_id__in=[item.student_id for item in held_enrollments],
            receives_notifications=True, guardian__is_active=True,
        ).values_list('guardian_id', flat=True))
        notify_users(
            available_student_ids, event_type='RESULT_PUBLISHED', category=NotificationCategory.RESULTS,
            title='Your academic results are now available', message=notice_message, target_url='/student/results',
            payload={'academic_term_id': str(academic_term.pk)}, idempotency_prefix=notification_key,
        )
        notify_users(
            available_guardian_ids, event_type='RESULT_PUBLISHED', category=NotificationCategory.RESULTS,
            title='Your child’s academic results are now available', message=notice_message, target_url='/parent/results',
            payload={'academic_term_id': str(academic_term.pk)}, idempotency_prefix=notification_key,
        )
        withheld_message = f'Results for {academic_term.get_name_display()} ({academic_session.name}) have been processed, but access to this report is currently restricted. Please contact the school office.'
        notify_users(
            held_student_user_ids, event_type='RESULT_ACCESS_WITHHELD', category=NotificationCategory.RESULTS,
            title='Your result is not currently available', message=withheld_message, target_url='/student/results',
            payload={'academic_term_id': str(academic_term.pk)}, idempotency_prefix=f'{notification_key}:HELD',
        )
        notify_users(
            held_guardian_ids, event_type='RESULT_ACCESS_WITHHELD', category=NotificationCategory.RESULTS,
            title='A linked student’s result is not currently available', message=withheld_message, target_url='/parent/results',
            payload={'academic_term_id': str(academic_term.pk)}, idempotency_prefix=f'{notification_key}:HELD',
        )
        from apps.staff.models import TeacherAssignment
        staff_query = TeacherAssignment.objects.filter(
            academic_session=academic_session, class_obj=class_obj, is_active=True,
        )
        if class_arm_id:
            staff_query = staff_query.filter(Q(class_arm_id=class_arm_id) | Q(class_arm__isnull=True))
        staff_user_ids = list(staff_query.values_list('staff__user_id', flat=True).distinct())
        notify_users(
            staff_user_ids, event_type='RESULT_PUBLISHED', category=NotificationCategory.RESULTS,
            title='Class results published',
            message=f'Results for {class_obj.name} — {academic_term.get_name_display()} ({academic_session.name}) have been published.',
            target_url='/staff/class-teacher-reports',
            payload={'academic_term_id': str(academic_term.pk), 'class_id': str(class_obj.pk)},
            idempotency_prefix=notification_key,
        )
    except Exception:
        import logging
        logging.getLogger(__name__).exception('Unable to queue result publication notifications.')


@transaction.atomic
def transition_class_result_workflow(
    academic_term_id, class_id, target_status, user, class_arm_id=None, reason="", allow_incomplete_assessments=False, enrollment_ids=None, write_audit=True, notification_key=None
):
    """
    Enforce class/arm-wide result workflow transitions.

    Approval/publication is blocked until every active enrollment has a
    computed result for each confirmed, track-eligible registered subject and all
    results and term summaries reconcile with their source assessment records.
    Mixed workflow states cannot be transitioned as one batch.
    """
    if not is_admin_user(user):
        raise PermissionDenied(
            "Only authorized administrators can approve, publish, lock or reopen results."
        )
    if allow_incomplete_assessments and not is_super_admin_account(user):
        raise PermissionDenied('Only SUPER_ADMIN can approve or publish results with incomplete assessments.')

    academic_term = AcademicTerm.objects.select_related('session').get(
        pk=academic_term_id
    )
    academic_session = academic_term.session
    class_obj = Class.objects.get(pk=class_id)
    class_arm = ClassArm.objects.get(pk=class_arm_id) if class_arm_id else None

    if class_arm and class_arm.class_obj_id != class_obj.id:
        raise ValidationError({"class_arm": "The selected class arm does not belong to this class."})

    active_enrollment_statuses = [
        StudentEnrollment.EnrollmentStatus.ENROLLED,
        StudentEnrollment.EnrollmentStatus.REPEATING,
    ]
    enrollments_qs = StudentEnrollment.objects.filter(
        academic_session=academic_session,
        class_obj=class_obj,
        status__in=active_enrollment_statuses,
    )
    summaries_qs = StudentTermSummary.objects.select_for_update(of=('self',)).filter(
        student_enrollment__academic_session=academic_session,
        student_enrollment__class_obj=class_obj,
        student_enrollment__status__in=active_enrollment_statuses,
        academic_term=academic_term,
    )
    results_qs = StudentResult.objects.select_for_update(of=('self',)).filter(
        student_enrollment__academic_session=academic_session,
        student_enrollment__class_obj=class_obj,
        student_enrollment__status__in=active_enrollment_statuses,
        academic_term=academic_term,
    )
    scores_qs = StudentScore.objects.filter(
        student_enrollment__academic_session=academic_session,
        student_enrollment__class_obj=class_obj,
        student_enrollment__status__in=active_enrollment_statuses,
        academic_term=academic_term,
    )

    if class_arm:
        enrollments_qs = enrollments_qs.filter(class_arm=class_arm)
        summaries_qs = summaries_qs.filter(student_enrollment__class_arm=class_arm)
        results_qs = results_qs.filter(student_enrollment__class_arm=class_arm)
        scores_qs = scores_qs.filter(student_enrollment__class_arm=class_arm)
    scope_enrollment_ids = list(enrollments_qs.values_list('pk', flat=True))
    expected_scope_enrollment_count = len(scope_enrollment_ids)
    if enrollment_ids is not None:
        enrollments_qs = enrollments_qs.filter(pk__in=enrollment_ids)
        summaries_qs = summaries_qs.filter(student_enrollment_id__in=enrollment_ids)
        results_qs = results_qs.filter(student_enrollment_id__in=enrollment_ids)
        scores_qs = scores_qs.filter(student_enrollment_id__in=enrollment_ids)

    # Materialise and lock rows in a stable order. Score mutations use this
    # same summary-then-subject-result lock order, preventing a score save from
    # racing a publication transition and invalidating a newly published set.
    summary_rows = list(
        summaries_qs.select_related('examination', 'student_enrollment__student').order_by('pk')
    )
    result_rows = list(
        results_qs.select_related('subject').order_by('pk')
    )

    if not summary_rows:
        raise ValidationError(
            'No computed term summaries were found for this class and term. Run result computation first.'
        )

    statuses = {summary.status for summary in summary_rows}
    if len(statuses) != 1:
        raise ValidationError(
            'The selected class/arm contains mixed result workflow statuses. '
            'Reconcile the individual records before applying a class-wide transition.'
        )
    current_status = next(iter(statuses))
    result_statuses = {result.status for result in result_rows}
    if result_statuses and result_statuses != {current_status}:
        raise ValidationError(
            'Subject result records and student term summaries have inconsistent workflow statuses. '
            'Recompute or reconcile the affected records before continuing.'
        )

    valid_transitions = {
        ResultWorkflowStatus.UNDER_REVIEW: [ResultWorkflowStatus.APPROVED],
        ResultWorkflowStatus.APPROVED: [
            ResultWorkflowStatus.PUBLISHED,
            ResultWorkflowStatus.UNDER_REVIEW,
        ],
        ResultWorkflowStatus.PUBLISHED: [
            ResultWorkflowStatus.LOCKED,
            ResultWorkflowStatus.UNDER_REVIEW,
        ],
        ResultWorkflowStatus.LOCKED: [ResultWorkflowStatus.UNDER_REVIEW],
    }
    # Resumable REOPEN/WITHDRAW jobs may be retried after the target state
    # was already applied by an earlier request or administrative action.
    # In a batch (write_audit=False), UNDER_REVIEW -> UNDER_REVIEW is an
    # idempotent completion, not an invalid workflow transition. Continue
    # through the normal update path so stale approval/publication metadata is
    # also cleared and the caller can safely advance its persisted checkpoint.
    already_reopened_in_batch = (
        not write_audit
        and current_status == ResultWorkflowStatus.UNDER_REVIEW
        and target_status == ResultWorkflowStatus.UNDER_REVIEW
    )
    if (
        target_status not in valid_transitions.get(current_status, [])
        and not already_reopened_in_batch
    ):
        raise ValidationError(
            f"Invalid workflow transition from '{current_status}' to '{target_status}'."
        )

    if target_status == ResultWorkflowStatus.UNDER_REVIEW and current_status in [
        ResultWorkflowStatus.APPROVED,
        ResultWorkflowStatus.PUBLISHED,
        ResultWorkflowStatus.LOCKED,
    ] and not (reason and reason.strip()):
        raise ValidationError({
            'reason': 'A detailed audit reason is required when reopening approved or published results.'
        })

    if target_status in [
        ResultWorkflowStatus.APPROVED,
        ResultWorkflowStatus.PUBLISHED,
        ResultWorkflowStatus.LOCKED,
    ]:
        pending_corrections = ScoreCorrectionRequest.objects.filter(
            student_score__academic_term=academic_term,
            student_score__student_enrollment__academic_session=academic_session,
            student_score__student_enrollment__class_obj=class_obj,
            status=ScoreCorrectionRequest.Status.PENDING,
        )
        # Result rankings and correction invalidation are class-wide. Resolve
        # pending requests in every arm before approving any arm of this class.
        if pending_corrections.exists():
            raise ValidationError(
                'Resolve all pending score correction requests across every arm of this class before approving, publishing or locking results.'
            )

    active_enrollments = list(enrollments_qs.select_related('student', 'class_arm'))
    if not active_enrollments:
        raise ValidationError('No active student enrollments exist in the selected class/arm.')

    if target_status in [
        ResultWorkflowStatus.APPROVED,
        ResultWorkflowStatus.PUBLISHED,
    ]:
        use_term_registrations = term_curriculum_is_active(academic_term, class_obj)
        enrollment_ids = [item.id for item in active_enrollments]
        enrollment_by_id = {item.id: item for item in active_enrollments}
        expected_pairs = set()
        subjects_by_enrollment = {item.id: set() for item in active_enrollments}

        if use_term_registrations:
            confirmed_ids = get_confirmed_term_registration_enrollment_ids(
                academic_term, class_obj, enrollment_ids=enrollment_ids,
            )
            unconfirmed = [
                item for item in active_enrollments if item.id not in confirmed_ids
            ]
            if unconfirmed:
                sample = ', '.join(str(item.student) for item in unconfirmed[:5])
                raise ValidationError(
                    f'Cannot approve or publish results: {len(unconfirmed)} active student(s) '
                    f'have not had their term subject registration confirmed. {sample}.'
                )
            term_rows = get_confirmed_term_subject_rows(
                academic_term, class_obj, enrollment_ids=enrollment_ids,
            )
            for selection in term_rows:
                enrollment = selection.registration.student_enrollment
                offering = selection.offering
                if not term_offering_available_for_track(
                    class_obj, offering, selection.registration.academic_track
                ):
                    continue
                pair = (enrollment.id, offering.subject_id)
                expected_pairs.add(pair)
                subjects_by_enrollment[enrollment.id].add(offering.subject_id)
        else:
            unconfirmed = [
                enrollment for enrollment in active_enrollments
                if not enrollment.subjects_submitted or not enrollment.subjects_confirmed
            ]
            if unconfirmed:
                sample = ', '.join(str(item.student) for item in unconfirmed[:5])
                raise ValidationError(
                    f'Cannot approve or publish results: {len(unconfirmed)} active student(s) '
                    f'have not had their subject registration confirmed. {sample}.'
                )
            registered_rows = list(StudentEnrollmentSubject.objects.filter(
                student_enrollment_id__in=enrollment_ids,
                class_subject__academic_session=academic_session,
                class_subject__class_obj=class_obj,
                class_subject__is_active=True,
                class_subject__subject__is_active=True,
            ).select_related('class_subject__subject'))
            for registration in registered_rows:
                enrollment = enrollment_by_id[registration.student_enrollment_id]
                class_subject = registration.class_subject
                if not class_subject.is_available_for_track(enrollment.academic_track):
                    continue
                pair = (enrollment.id, class_subject.subject_id)
                expected_pairs.add(pair)
                subjects_by_enrollment[enrollment.id].add(class_subject.subject_id)

        empty_registrations = [
            item for item in active_enrollments if not subjects_by_enrollment[item.id]
        ]
        if empty_registrations:
            sample = ', '.join(str(item.student) for item in empty_registrations[:5])
            raise ValidationError(
                f'Cannot approve or publish results: {len(empty_registrations)} active student(s) '
                f'have no eligible confirmed subject registrations. {sample}.'
            )

        expected_summaries = len(active_enrollments)
        actual_summaries = len(summary_rows)
        if actual_summaries != expected_summaries:
            raise ValidationError({
                'results': (
                    f'Cannot approve or publish: {actual_summaries} of '
                    f'{expected_summaries} expected student summaries exist.'
                )
            })

        actual_pairs = {
            (row.student_enrollment_id, row.subject_id) for row in result_rows
        }
        missing_pairs = expected_pairs - actual_pairs
        unexpected_pairs = actual_pairs - expected_pairs
        if missing_pairs or unexpected_pairs:
            raise ValidationError({
                'results': (
                    'Computed subject results do not match confirmed student subject registrations: '
                    f'{len(missing_pairs)} expected student-subject result(s) are missing and '
                    f'{len(unexpected_pairs)} unexpected student-subject result(s) exist. '
                    'Recompute results after reconciling the confirmed subject combinations.'
                ),
                'missing_count': len(missing_pairs),
                'unexpected_count': len(unexpected_pairs),
            })

        result_by_pair = {
            (row.student_enrollment_id, row.subject_id): row for row in result_rows
        }
        incomplete_count = sum(1 for row in result_rows if row.is_incomplete)
        if incomplete_count and not allow_incomplete_assessments:
            raise ValidationError({
                'results': (
                    f'Cannot approve or publish while {incomplete_count} subject result(s) '
                    'are incomplete. Complete and submit the missing assessment entries, '
                    'then recompute results. SUPER_ADMIN may explicitly override this assessment-completeness check.'
                ),
                'incomplete_count': incomplete_count,
            })

        components = list(get_applicable_components(
            academic_session, academic_term, class_obj
        ))
        if not components:
            raise ValidationError('No active assessment components are configured for this class and term.')
        component_ids = [component.id for component in components]
        score_rows = list(scores_qs.select_related('assessment_component'))
        scores_by_pair = {}
        for score_row in score_rows:
            scores_by_pair.setdefault(
                (score_row.student_enrollment_id, score_row.subject_id), {}
            )[score_row.assessment_component_id] = score_row

        unexpected_score_pairs = {
            (row.student_enrollment_id, row.subject_id) for row in score_rows
        } - expected_pairs
        unexpected_component_scores = [
            row for row in score_rows if row.assessment_component_id not in component_ids
        ]
        if unexpected_component_scores:
            raise ValidationError({
                'scores': (
                    f'{len(unexpected_component_scores)} score record(s) reference inactive or '
                    'non-applicable assessment components. Reconcile these records before approval.'
                )
            })
        if unexpected_score_pairs:
            raise ValidationError({
                'scores': (
                    f'{len(unexpected_score_pairs)} score record student-subject combination(s) '
                    'do not match the confirmed subject registrations. Reconcile these records before approval.'
                )
            })

        draft_count = sum(
            1 for score_row in score_rows
            if score_row.status == StudentScore.ScoreSubmissionStatus.DRAFT
        )
        if draft_count and not allow_incomplete_assessments:
            raise ValidationError({
                'scores': f'Cannot approve or publish while {draft_count} draft score record(s) remain. SUPER_ADMIN may explicitly override this assessment-completeness check.'
            })

        grading_scales = _load_grading_scales_for_scope(
            academic_session, class_obj.education_level
        )
        pass_mark = get_pass_mark_for_scope(academic_session, class_obj.education_level)
        summaries_by_enrollment = {
            summary.student_enrollment_id: summary for summary in summary_rows
        }
        scope_incomplete_enrollment_ids = StudentResult.objects.filter(
            academic_term=academic_term,
            student_enrollment_id__in=scope_enrollment_ids,
            is_incomplete=True,
        ).values_list('student_enrollment_id', flat=True).distinct()
        rankable_summary_count = StudentTermSummary.objects.filter(
            academic_term=academic_term,
            student_enrollment_id__in=scope_enrollment_ids,
        ).exclude(student_enrollment_id__in=scope_incomplete_enrollment_ids).count()

        incomplete_report_cards = [
            summary for summary in summary_rows
            if not report_card_details_complete(summary)
        ]
        if incomplete_report_cards and not allow_incomplete_assessments:
            sample_names = ', '.join(
                str(item.student_enrollment.student)
                for item in incomplete_report_cards[:5]
            )
            raise ValidationError({
                'report_card_details': (
                    f'Cannot approve or publish results: {len(incomplete_report_cards)} '
                    'student report card(s) have incomplete supplementary details. '
                    'Complete attendance, all affective and psychomotor ratings, and '
                    f'class-teacher remarks before continuing. {sample_names}. '
                    'SUPER_ADMIN may explicitly override this completeness check.'
                ),
                'incomplete_count': len(incomplete_report_cards),
            })

        for enrollment in active_enrollments:
            student_pairs = [
                pair for pair in expected_pairs if pair[0] == enrollment.id
            ]
            student_results = [result_by_pair[pair] for pair in student_pairs]
            expected_subject_count = len(student_pairs)
            summary = summaries_by_enrollment.get(enrollment.id)
            if summary is None:
                raise ValidationError({
                    'results': f'Missing term summary for {enrollment.student}.'
                })
            if summary.subjects_offered != expected_subject_count:
                raise ValidationError({
                    'results': (
                        f'Term summary subject count does not reconcile for {enrollment.student}: '
                        f'expected {expected_subject_count}, found {summary.subjects_offered}.'
                    )
                })

            for result in student_results:
                # A SUPER_ADMIN override permits only records already identified as
                # incomplete to bypass score/grade reconciliation. Complete records
                # continue through every normal integrity check.
                if result.is_incomplete and allow_incomplete_assessments:
                    continue
                if not (result.grade or '').strip() or not (result.remark or '').strip():
                    raise ValidationError({
                        'grading_scale': (
                            f'{enrollment.student} has a complete {result.subject.name} result '
                            'without a grade letter or grading remark.'
                        )
                    })
                grade_scale = _resolve_grade_from_scales(
                    result.total_score, grading_scales, academic_session,
                    class_obj.education_level,
                )
                if grade_scale is None:
                    raise ValidationError({
                        'grading_scale': (
                            f'No active grading-scale range covers {result.total_score:.2f}% '
                            f'for {enrollment.student} in {result.subject.name}.'
                        )
                    })
                if (
                    result.grade != grade_scale.grade_letter
                    or result.grade_point != grade_scale.grade_point
                    or result.remark != grade_scale.remark
                ):
                    raise ValidationError({
                        'grading_scale': (
                            f'Grade details do not reconcile with the active grading policy for '
                            f'{enrollment.student} in {result.subject.name}. Recompute results.'
                        )
                    })

                pair_scores = scores_by_pair.get(
                    (enrollment.id, result.subject_id), {}
                )
                ca_total = Decimal('0.00')
                exam_total = Decimal('0.00')
                exempted_weight = Decimal('0.00')
                snapshot_weight_total = Decimal('0.00')
                missing_component = None
                for component in components:
                    score_record = pair_scores.get(component.id)
                    if score_record is None or score_record.status != StudentScore.ScoreSubmissionStatus.SUBMITTED:
                        missing_component = component.name
                        break
                    snapshot_weight_total += score_record.weight_snapshot
                    if score_record.is_absent and score_record.is_exempted:
                        raise ValidationError({
                            'scores': (
                                f'{enrollment.student} is marked both absent and exempted for '
                                f'{result.subject.name} / {component.name}.'
                            )
                        })
                    if score_record.is_absent:
                        continue
                    if score_record.is_exempted:
                        exempted_weight += score_record.weight_snapshot
                        continue
                    if score_record.score is None:
                        missing_component = component.name
                        break
                    if component.category == AssessmentCategory.EXAMINATION:
                        exam_total += score_record.weighted_score
                    else:
                        ca_total += score_record.weighted_score

                if missing_component:
                    raise ValidationError({
                        'scores': (
                            f'{enrollment.student} has no submitted score record for '
                            f'{result.subject.name} / {missing_component}.'
                        )
                    })
                if snapshot_weight_total != Decimal('100.00'):
                    raise ValidationError({
                        'scores': (
                            f'Assessment weight snapshots for {enrollment.student} in '
                            f'{result.subject.name} total {snapshot_weight_total}%, not 100%. '
                            'Reconcile the assessment configuration and score snapshots.'
                        )
                    })

                raw_total = ca_total + exam_total
                remaining_weight = Decimal('100.00') - exempted_weight
                if remaining_weight <= Decimal('0.00'):
                    raise ValidationError({
                        'scores': f'{enrollment.student} has no non-exempted assessment weight for {result.subject.name}.'
                    })
                expected_total = (
                    (raw_total / remaining_weight) * Decimal('100.00')
                    if exempted_weight > Decimal('0.00') else raw_total
                ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                expected_ca = ca_total.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                expected_exam = exam_total.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                if (
                    result.ca_total != expected_ca
                    or result.exam_score != expected_exam
                    or result.total_score != expected_total
                ):
                    raise ValidationError({
                        'results': (
                            f'Computed result totals do not reconcile with submitted assessment scores for '
                            f'{enrollment.student} in {result.subject.name}. Expected CA {expected_ca}, '
                            f'examination {expected_exam}, total {expected_total}; found CA '
                            f'{result.ca_total}, examination {result.exam_score}, total {result.total_score}. '
                            'Recompute results.'
                        )
                    })

            rankable_results = [
                result for result in student_results if not result.is_incomplete
            ]
            expected_total_score = sum(
                (result.total_score for result in rankable_results), Decimal('0.00')
            ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            expected_average = (
                expected_total_score / Decimal(len(rankable_results))
            ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP) if rankable_results else Decimal('0.00')
            expected_gpa = (
                sum((result.grade_point for result in rankable_results), Decimal('0.00'))
                / Decimal(len(rankable_results))
            ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP) if rankable_results else Decimal('0.00')
            expected_passed = sum(
                1 for result in rankable_results if result.total_score >= pass_mark
            )
            if (
                summary.total_score != expected_total_score
                or summary.average_score != expected_average
                or summary.gpa != expected_gpa
                or summary.subjects_passed != expected_passed
                or summary.total_students_in_class != rankable_summary_count
            ):
                raise ValidationError({
                    'results': (
                        f'Term summary totals do not reconcile with registered subject results for '
                        f'{enrollment.student}. Recompute the class results.'
                    )
                })

    now = timezone.now()
    update_kwargs = {"status": target_status}

    if target_status == ResultWorkflowStatus.APPROVED:
        update_kwargs.update({
            "approved_by": user,
            "approved_at": now,
            "published_by": None,
            "published_at": None,
        })
    elif target_status == ResultWorkflowStatus.PUBLISHED:
        update_kwargs.update({
            "published_by": user,
            "published_at": now,
        })
    elif target_status == ResultWorkflowStatus.UNDER_REVIEW:
        update_kwargs.update({
            "approved_by": None,
            "approved_at": None,
            "published_by": None,
            "published_at": None,
        })

    count = summaries_qs.update(**update_kwargs)
    results_qs.update(status=target_status)

    # A synchronous full-scope publication may safely release an earlier
    # withdrawal barrier. Resumable jobs pass write_audit=False and release
    # barriers only after their final student batch has committed.
    if target_status == ResultWorkflowStatus.PUBLISHED and write_audit:
        withdrawals = ResultPublicationWithdrawal.objects.select_for_update().filter(
            academic_term=academic_term, class_obj=class_obj, is_active=True,
        )
        if class_arm_id:
            withdrawals = withdrawals.filter(class_arm_id=class_arm_id)
        withdrawals.update(is_active=False, released_by=user, released_at=now, updated_at=now)

    if write_audit:
        ResultWorkflowAudit.objects.create(
            academic_session=academic_session,
            academic_term=academic_term,
            class_obj=class_obj,
            class_arm=class_arm,
            previous_status=current_status,
            new_status=target_status,
            performed_by=user,
            reason=(
                (reason.strip() if reason and reason.strip()
                 else f"Transitioned {count} student result(s) to {target_status}.")
                + (
                    f" SUPER_ADMIN incomplete-assessment override used ({incomplete_count} incomplete subject result(s))."
                    if target_status in [ResultWorkflowStatus.APPROVED, ResultWorkflowStatus.PUBLISHED]
                    and allow_incomplete_assessments else ""
                )
            ),
        )

    action_map = {
        ResultWorkflowStatus.APPROVED: AuditAction.APPROVE,
        ResultWorkflowStatus.PUBLISHED: AuditAction.PUBLISH,
        ResultWorkflowStatus.LOCKED: AuditAction.OTHER,
        ResultWorkflowStatus.UNDER_REVIEW: AuditAction.UNPUBLISH,
    }
    if write_audit:
        log_audit_event(
            action=action_map.get(target_status, AuditAction.UPDATE),
            category=AuditCategory.EXAMINATIONS,
            description=(
                f"Transitioned {count} student result summary record(s) "
                f"from '{current_status}' to '{target_status}'."
            ),
            actor=user,
            metadata={
                "term_id": str(academic_term_id),
                "class_id": str(class_id),
                "class_arm_id": str(class_arm_id) if class_arm_id else None,
                "previous_status": current_status,
                "target_status": target_status,
                "updated_count": count,
                "reason": reason,
                "incomplete_assessment_override": bool(
                    allow_incomplete_assessments
                    and target_status in [ResultWorkflowStatus.APPROVED, ResultWorkflowStatus.PUBLISHED]
                ),
                "incomplete_subject_results": (
                    incomplete_count
                    if target_status in [ResultWorkflowStatus.APPROVED, ResultWorkflowStatus.PUBLISHED]
                    else 0
                ),
            },
        )
    if target_status == ResultWorkflowStatus.PUBLISHED:
        withdrawal_qs = ResultPublicationWithdrawal.objects.filter(
            academic_term=academic_term, class_obj=class_obj, is_active=True,
        )
        if class_arm_id:
            withdrawal_qs = withdrawal_qs.filter(class_arm_id=class_arm_id)
        # During a withdrawal/revision cycle, keep publication notices silent
        # until the job has published every student and released the barrier.
        if not withdrawal_qs.exists():
            notice_key = notification_key or f'RESULT_PUBLISHED:{academic_term_id}:{class_id}:{class_arm_id or "ALL"}:{now.isoformat()}'
            notify_class_result_publication(
                academic_term=academic_term, academic_session=academic_session, class_obj=class_obj,
                class_arm_id=class_arm_id, active_enrollments=active_enrollments,
                notification_key=notice_key, now=now,
            )
    return count



@transaction.atomic
def finalize_batched_class_term_results(academic_term_id, class_id, user, class_arm_id=None, enrollment_ids=None):
    """Finalize class-wide ranks/statistics for one small student chunk."""
    academic_term = AcademicTerm.objects.select_related('session').get(pk=academic_term_id)
    academic_session = academic_term.session
    class_obj = Class.objects.get(pk=class_id)
    scope_qs = StudentEnrollment.objects.filter(
        academic_session=academic_session, class_obj=class_obj,
        status__in=[StudentEnrollment.EnrollmentStatus.ENROLLED, StudentEnrollment.EnrollmentStatus.REPEATING],
    )
    if class_arm_id:
        scope_qs = scope_qs.filter(class_arm_id=class_arm_id)
    scope_ids = list(scope_qs.values_list('pk', flat=True))
    if enrollment_ids is None:
        enrollment_ids = scope_ids
    summaries = list(StudentTermSummary.objects.filter(
        academic_term=academic_term, student_enrollment_id__in=enrollment_ids,
    ).select_related('student_enrollment').order_by('pk'))
    results = list(StudentResult.objects.filter(
        academic_term=academic_term, student_enrollment_id__in=enrollment_ids,
    ).order_by('pk'))
    incomplete_ids = set(StudentResult.objects.filter(
        academic_term=academic_term, student_enrollment_id__in=scope_ids, is_incomplete=True,
    ).values_list('student_enrollment_id', flat=True).distinct())
    complete_summary_qs = StudentTermSummary.objects.filter(
        academic_term=academic_term, student_enrollment_id__in=scope_ids,
    ).exclude(student_enrollment_id__in=incomplete_ids)
    rankable_count = complete_summary_qs.count()

    for summary in summaries:
        if summary.student_enrollment_id in incomplete_ids:
            summary.class_position = None
            summary.arm_position = None
            continue
        higher = complete_summary_qs.filter(average_score__gt=summary.average_score)
        if class_arm_id:
            summary.class_position = None
            summary.arm_position = higher.filter(
                student_enrollment__class_arm_id=summary.student_enrollment.class_arm_id,
            ).count() + 1
        else:
            summary.class_position = higher.count() + 1
            summary.arm_position = higher.filter(
                student_enrollment__class_arm_id=summary.student_enrollment.class_arm_id,
            ).count() + 1
        summary.total_students_in_class = rankable_count
    for summary in summaries:
        summary.total_students_in_class = rankable_count

    stats_rows = StudentResult.objects.filter(
        academic_term=academic_term, student_enrollment_id__in=scope_ids, is_incomplete=False,
    ).values('subject_id').annotate(
        highest=Max('total_score'), lowest=Min('total_score'), average=Avg('total_score'),
    )
    stats_by_subject = {row['subject_id']: row for row in stats_rows}
    higher_results = StudentResult.objects.filter(
        academic_term=academic_term, student_enrollment_id__in=scope_ids,
        subject_id=OuterRef('subject_id'), is_incomplete=False,
        total_score__gt=OuterRef('total_score'),
    ).order_by().values('subject_id').annotate(total=Count('pk')).values('total')[:1]
    subject_rank_rows = StudentResult.objects.filter(
        academic_term=academic_term, student_enrollment_id__in=enrollment_ids, is_incomplete=False,
    ).annotate(rank_value=Coalesce(Subquery(higher_results), Value(0)) + Value(1)).values_list('pk', 'rank_value')
    subject_rank_map = dict(subject_rank_rows)

    for result in results:
        stats = stats_by_subject.get(result.subject_id, {})
        result.class_highest = (stats.get('highest') or Decimal('0.00')).quantize(Decimal('0.01'))
        result.class_lowest = (stats.get('lowest') or Decimal('0.00')).quantize(Decimal('0.01'))
        result.class_average = (stats.get('average') or Decimal('0.00')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        result.subject_position = subject_rank_map.get(result.pk)
    if results:
        StudentResult.objects.bulk_update(results, ['class_highest', 'class_lowest', 'class_average', 'subject_position'], batch_size=100)
    if summaries:
        StudentTermSummary.objects.bulk_update(summaries, ['class_position', 'arm_position', 'total_students_in_class'], batch_size=100)
    return {'students': len(summaries), 'subject_results': len(results), 'rankable_students': rankable_count}
