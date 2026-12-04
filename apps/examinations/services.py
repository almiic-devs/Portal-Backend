from decimal import Decimal, ROUND_HALF_UP
from django.db import transaction
from django.db.models import Avg, Max, Min, Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError, PermissionDenied

from apps.academics.models import AcademicSession, AcademicTerm, Class, ClassArm, Subject
from apps.audit.models import AuditAction, AuditCategory
from apps.audit.services import log_audit_event
from apps.students.models import StudentEnrollment
from apps.staff.models import TeacherAssignment
from .models import (
    AssessmentCategory,
    AssessmentComponent,
    GradingScale,
    ResultWorkflowStatus,
    StudentScore,
    StudentResult,
    StudentTermSummary,
    ResultWorkflowAudit,
)


def is_admin_user(user) -> bool:
    """Checks if the user holds administrative privileges."""
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    return user.roles.filter(name__in=['SUPER_ADMIN', 'ADMIN']).exists()


def verify_teacher_subject_authority(user, academic_session, class_obj, subject, class_arm=None):
    """
    Enforce the exact teaching assignment tuple.

    A class-wide assignment (class_arm=None) can access any arm in the class.
    An arm-specific assignment must explicitly supply that arm; omitting the
    arm must never widen access to the whole class.
    """
    if is_admin_user(user):
        return True

    if not hasattr(user, 'staff_profile'):
        raise PermissionDenied(
            "Only authorized teaching staff or administrators can perform this operation."
        )

    if class_arm and class_arm.class_obj_id != class_obj.id:
        raise PermissionDenied("The selected class arm does not belong to the selected class.")

    assignment_qs = TeacherAssignment.objects.filter(
        staff=user.staff_profile,
        academic_session=academic_session,
        class_obj=class_obj,
        subject=subject,
        is_active=True,
    )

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


@transaction.atomic
def invalidate_results_after_score_change(enrollment, academic_term, user):
    """
    Invalidate computed class results whenever an underlying score changes.

    A score change affects class averages, subject statistics and rankings,
    so the complete class/session/term result set is marked DRAFT and must be
    recomputed before it can be approved or published.
    """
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

    # APPROVED/PUBLISHED/LOCKED should already be blocked by the caller. Keep
    # them in this defensive list so unexpected direct service use cannot
    # leave a stale published result after a score write.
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
        ResultWorkflowAudit.objects.create(
            academic_session=enrollment.academic_session,
            academic_term=academic_term,
            class_obj=enrollment.class_obj,
            class_arm=None,
            previous_status=ResultWorkflowStatus.UNDER_REVIEW,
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
                "recompute_required": True,
            },
        )

    return {"subject_results": result_count, "term_summaries": summary_count}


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


def resolve_grade_for_score(score: Decimal, academic_session: AcademicSession, education_level: str = None):
    """
    Finds the matching GradingScale record for a computed percentage score (0 - 100).
    Checks session + education_level -> session global -> default education_level -> default global.
    """
    rounded_score = score.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    search_scopes = [
        {'academic_session': academic_session, 'education_level': education_level},
        {'academic_session': academic_session, 'education_level__isnull': True},
        {'academic_session__isnull': True, 'education_level': education_level},
        {'academic_session__isnull': True, 'education_level__isnull': True},
    ]

    for scope in search_scopes:
        scale = GradingScale.objects.filter(
            is_active=True,
            min_score__lte=rounded_score,
            max_score__gte=rounded_score,
            **scope
        ).first()
        if scale:
            return scale

    return None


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

    if not class_obj.class_subjects.filter(
        subject=subject, is_active=True
    ).exists():
        raise ValidationError({
            "subject": f"Subject '{subject.name}' is not actively assigned to class '{class_obj.name}'."
        })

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
            "Results for this subject/class have already been approved or published. "
            "An administrator must reopen the result workflow before scores can be changed."
        )

    active_enrollment_statuses = [
        StudentEnrollment.EnrollmentStatus.ENROLLED,
        StudentEnrollment.EnrollmentStatus.REPEATING,
    ]
    enrollment_ids = [item['student_enrollment'] for item in scores_payload]
    enrollment_qs = StudentEnrollment.objects.select_for_update().select_related(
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

    Every active student must have a saved score/absence/exemption record for
    every applicable active assessment component before any draft row changes
    state. Validation is performed server-side, not only in the browser.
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

    if not class_obj.class_subjects.filter(
        subject=subject, is_active=True
    ).exists():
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
        academic_session=academic_session,
        class_obj=class_obj,
        status__in=active_enrollment_statuses,
    )
    if class_arm:
        enrollments_qs = enrollments_qs.filter(class_arm=class_arm)
    enrollments = list(enrollments_qs.select_related('student'))

    if not enrollments:
        raise ValidationError("No active student enrollments were found for the selected class/arm.")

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


def _assign_standard_rankings(records, score_field: str, position_field: str):
    """
    Applies standard competition ranking (1, 2, 2, 4) in descending order of score_field.
    """
    sorted_records = sorted(records, key=lambda r: getattr(r, score_field), reverse=True)
    current_rank = 0
    previous_score = None

    for idx, record in enumerate(sorted_records, start=1):
        val = getattr(record, score_field)
        if val != previous_score:
            current_rank = idx
            previous_score = val
        setattr(record, position_field, current_rank)
        record.save(update_fields=[position_field])


@transaction.atomic
def compute_class_term_results(academic_term_id, class_id, user, class_arm_id=None):
    """
    Compute a complete class/term result set.

    - Requires all saved score rows to have been submitted.
    - Includes ENROLLED and REPEATING students.
    - Creates a subject result for every active subject offered by the class,
      including subjects for which no score row exists yet.
    - Marks incomplete subjects and prevents their approval/publication.
    - Calculates subject and overall positions using complete records only.
    """
    if not is_admin_user(user):
        raise PermissionDenied(
            "Only administrators can trigger full class result computations."
        )

    academic_term = AcademicTerm.objects.select_related('session').get(
        pk=academic_term_id
    )
    academic_session = academic_term.session
    class_obj = Class.objects.get(pk=class_id)
    class_arm = ClassArm.objects.get(pk=class_arm_id) if class_arm_id else None

    if class_arm and class_arm.class_obj_id != class_obj.id:
        raise ValidationError({"class_arm": "The selected class arm does not belong to this class."})

    components = list(get_applicable_components(
        academic_session, academic_term, class_obj
    ))
    if not components:
        raise ValidationError(
            f"No active assessment components are configured for '{class_obj.name}' in '{academic_term}'."
        )

    total_weight = sum(
        (component.weight_percentage for component in components),
        Decimal('0.00')
    )
    if total_weight != Decimal('100.00'):
        raise ValidationError(
            f"Active assessment component weights for '{class_obj.name}' sum to "
            f"{total_weight}%, but must equal 100.00%."
        )

    subject_links = class_obj.class_subjects.filter(
        is_active=True,
        subject__is_active=True,
    ).select_related('subject').order_by('display_order', 'subject__name')
    subjects = [link.subject for link in subject_links]
    if not subjects:
        raise ValidationError(
            f"No active subjects are configured for '{class_obj.name}'."
        )
    subject_ids = [subject.id for subject in subjects]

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
    enrollments = list(enrollments_qs.select_related('student', 'class_arm'))

    if not enrollments:
        raise ValidationError(
            "No active student enrollments found for the selected class/arm."
        )

    locked_states = [
        ResultWorkflowStatus.APPROVED,
        ResultWorkflowStatus.PUBLISHED,
        ResultWorkflowStatus.LOCKED,
    ]
    if StudentTermSummary.objects.filter(
        student_enrollment__in=enrollments,
        academic_term=academic_term,
        status__in=locked_states,
    ).exists() or StudentResult.objects.filter(
        student_enrollment__in=enrollments,
        academic_term=academic_term,
        subject_id__in=subject_ids,
        status__in=locked_states,
    ).exists():
        raise ValidationError(
            "Cannot recompute results that are already APPROVED, PUBLISHED or LOCKED. "
            "Reopen the results first."
        )

    draft_scores = StudentScore.objects.filter(
        student_enrollment__in=enrollments,
        academic_term=academic_term,
        subject_id__in=subject_ids,
        status=StudentScore.ScoreSubmissionStatus.DRAFT,
    )
    draft_count = draft_scores.count()
    if draft_count:
        raise ValidationError(
            f"Draft score records remain ({draft_count}). Submit all subject score sheets "
            "before computing class results."
        )

    now = timezone.now()
    component_ids = [component.id for component in components]
    subject_results_by_student = {}

    # Step A: calculate every offered subject for every active enrollment.
    for enrollment in enrollments:
        score_rows = StudentScore.objects.filter(
            student_enrollment=enrollment,
            academic_term=academic_term,
            subject_id__in=subject_ids,
            assessment_component_id__in=component_ids,
        ).select_related('assessment_component', 'subject')
        scores_by_subject = {}
        for score_row in score_rows:
            scores_by_subject.setdefault(score_row.subject_id, {})[
                score_row.assessment_component_id
            ] = score_row

        student_results = []
        for subject in subjects:
            component_map = scores_by_subject.get(subject.id, {})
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
                # All components are exempted; there is no valid denominator
                # from which to derive a final percentage.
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
                resolve_grade_for_score(
                    final_total, academic_session, class_obj.education_level
                )
                if not is_incomplete else None
            )

            result, _ = StudentResult.objects.update_or_create(
                student_enrollment=enrollment,
                academic_term=academic_term,
                subject=subject,
                defaults={
                    'ca_total': ca_sum.quantize(
                        Decimal('0.01'), rounding=ROUND_HALF_UP
                    ),
                    'exam_score': exam_sum.quantize(
                        Decimal('0.01'), rounding=ROUND_HALF_UP
                    ),
                    'total_score': final_total,
                    'grade': grade_scale.grade_letter if grade_scale else None,
                    'grade_point': grade_scale.grade_point if grade_scale else Decimal('0.00'),
                    'remark': (
                        grade_scale.remark if grade_scale
                        else ('Incomplete assessment' if is_incomplete else '')
                    ),
                    'is_incomplete': is_incomplete,
                    'status': ResultWorkflowStatus.UNDER_REVIEW,
                    'computed_at': now,
                }
            )
            student_results.append(result)

        subject_results_by_student[enrollment.id] = student_results

    # Step B: subject statistics and rankings use complete subject records only.
    for subject in subjects:
        all_subject_results = list(StudentResult.objects.filter(
            student_enrollment__in=enrollments,
            academic_term=academic_term,
            subject=subject,
        ))
        complete_results = [
            result for result in all_subject_results if not result.is_incomplete
        ]

        if complete_results:
            complete_ids = [result.id for result in complete_results]
            stats = StudentResult.objects.filter(pk__in=complete_ids).aggregate(
                highest=Max('total_score'),
                lowest=Min('total_score'),
                average=Avg('total_score'),
            )
            highest = (stats['highest'] or Decimal('0.00')).quantize(Decimal('0.01'))
            lowest = (stats['lowest'] or Decimal('0.00')).quantize(Decimal('0.01'))
            average = (stats['average'] or Decimal('0.00')).quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP
            )
            StudentResult.objects.filter(pk__in=complete_ids).update(
                class_highest=highest,
                class_lowest=lowest,
                class_average=average,
            )
            complete_results = list(
                StudentResult.objects.filter(pk__in=complete_ids)
            )
            _assign_standard_rankings(
                complete_results, 'total_score', 'subject_position'
            )

        incomplete_ids = [
            result.id for result in all_subject_results if result.is_incomplete
        ]
        if incomplete_ids:
            StudentResult.objects.filter(pk__in=incomplete_ids).update(
                class_highest=highest if complete_results else Decimal('0.00'),
                class_lowest=lowest if complete_results else Decimal('0.00'),
                class_average=average if complete_results else Decimal('0.00'),
                subject_position=None,
            )

    # Step C: term summaries. Incomplete students are excluded from ranking.
    summaries = []
    complete_summaries = []
    total_students = len(enrollments)

    for enrollment in enrollments:
        student_results = subject_results_by_student.get(enrollment.id, [])
        complete_results = [
            result for result in student_results if not result.is_incomplete
        ]
        has_incomplete = len(complete_results) != len(subjects)

        overall_total = sum(
            (result.total_score for result in complete_results),
            Decimal('0.00')
        ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        if complete_results:
            overall_average = (
                overall_total / Decimal(len(complete_results))
            ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            overall_gpa = (
                sum(
                    (result.grade_point for result in complete_results),
                    Decimal('0.00')
                ) / Decimal(len(complete_results))
            ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        else:
            overall_average = Decimal('0.00')
            overall_gpa = Decimal('0.00')

        passed_count = sum(
            1 for result in complete_results
            if result.grade
            and result.grade.upper() != 'F'
            and result.total_score >= Decimal('40.00')
        )

        summary, _ = StudentTermSummary.objects.update_or_create(
            student_enrollment=enrollment,
            academic_term=academic_term,
            defaults={
                'subjects_offered': len(subjects),
                'subjects_passed': passed_count,
                'total_score': overall_total,
                'average_score': overall_average,
                'gpa': overall_gpa,
                'total_students_in_class': total_students,
                'class_position': None,
                'arm_position': None,
                'status': ResultWorkflowStatus.UNDER_REVIEW,
            }
        )
        summaries.append(summary)
        if not has_incomplete:
            complete_summaries.append(summary)

    # Step D: class/arm positions are assigned only to complete summaries.
    if class_arm:
        _assign_standard_rankings(
            complete_summaries, 'average_score', 'arm_position'
        )
    else:
        _assign_standard_rankings(
            complete_summaries, 'average_score', 'class_position'
        )

    ResultWorkflowAudit.objects.create(
        academic_session=academic_session,
        academic_term=academic_term,
        class_obj=class_obj,
        class_arm=class_arm,
        previous_status=ResultWorkflowStatus.SCORES_SUBMITTED,
        new_status=ResultWorkflowStatus.UNDER_REVIEW,
        performed_by=user,
        reason=(
            f"Computed term results for {len(summaries)} student(s); "
            f"{len(subjects)} subject(s) were included."
        ),
    )

    incomplete_count = StudentResult.objects.filter(
        student_enrollment__in=enrollments,
        academic_term=academic_term,
        subject_id__in=subject_ids,
        is_incomplete=True,
    ).count()

    log_audit_event(
        action=AuditAction.CREATE,
        category=AuditCategory.EXAMINATIONS,
        description=(
            f"Computed term results for {len(enrollments)} student(s) "
            f"in {class_obj.name}; {incomplete_count} subject result(s) are incomplete."
        ),
        actor=user,
        metadata={
            "term_id": str(academic_term.id),
            "class_id": str(class_obj.id),
            "class_arm_id": str(class_arm.id) if class_arm else None,
            "computed_count": len(enrollments),
            "subjects_count": len(subjects),
            "incomplete_subject_results": incomplete_count,
        },
    )
    return summaries


@transaction.atomic
def transition_class_result_workflow(
    academic_term_id, class_id, target_status, user, class_arm_id=None, reason=""
):
    """
    Enforce class/arm-wide result workflow transitions.

    Approval/publication is blocked until every active enrollment has a
    computed result for every active class subject and all results are complete.
    Mixed workflow states cannot be transitioned as one batch.
    """
    if not is_admin_user(user):
        raise PermissionDenied(
            "Only authorized administrators can approve, publish, lock or reopen results."
        )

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
    summaries_qs = StudentTermSummary.objects.select_for_update().filter(
        student_enrollment__academic_session=academic_session,
        student_enrollment__class_obj=class_obj,
        student_enrollment__status__in=active_enrollment_statuses,
        academic_term=academic_term,
    )
    results_qs = StudentResult.objects.select_for_update().filter(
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

    active_subject_ids = list(class_obj.class_subjects.filter(
        is_active=True, subject__is_active=True
    ).values_list('subject_id', flat=True))
    if not active_subject_ids:
        raise ValidationError("No active subjects are configured for the selected class.")
    results_qs = results_qs.filter(subject_id__in=active_subject_ids)
    scores_qs = scores_qs.filter(subject_id__in=active_subject_ids)

    if not summaries_qs.exists():
        raise ValidationError(
            "No computed term summaries were found for this class and term. Run result computation first."
        )

    statuses = set(summaries_qs.values_list('status', flat=True))
    if len(statuses) != 1:
        raise ValidationError(
            "The selected class/arm contains mixed result workflow statuses. "
            "Reconcile the individual records before applying a class-wide transition."
        )
    current_status = next(iter(statuses))
    result_statuses = set(results_qs.values_list('status', flat=True))
    if result_statuses and result_statuses != {current_status}:
        raise ValidationError(
            "Subject result records and student term summaries have inconsistent workflow statuses. "
            "Recompute or reconcile the affected records before continuing."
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
    if target_status not in valid_transitions.get(current_status, []):
        raise ValidationError(
            f"Invalid workflow transition from '{current_status}' to '{target_status}'."
        )

    if target_status == ResultWorkflowStatus.UNDER_REVIEW and current_status in [
        ResultWorkflowStatus.APPROVED,
        ResultWorkflowStatus.PUBLISHED,
        ResultWorkflowStatus.LOCKED,
    ]:
        if not reason or not reason.strip():
            raise ValidationError({
                "reason": "A detailed audit reason is required when reopening approved or published results."
            })

    if target_status in [
        ResultWorkflowStatus.APPROVED,
        ResultWorkflowStatus.PUBLISHED,
    ]:
        enrollments = list(enrollments_qs)
        subject_ids = active_subject_ids

        expected_summaries = len(enrollments)
        actual_summaries = summaries_qs.count()
        if actual_summaries != expected_summaries:
            raise ValidationError({
                "results": (
                    f"Cannot approve or publish: {actual_summaries} of "
                    f"{expected_summaries} expected student summaries exist."
                )
            })

        expected_results = expected_summaries * len(subject_ids)
        actual_results = results_qs.filter(subject_id__in=subject_ids).count()
        if actual_results != expected_results:
            raise ValidationError({
                "results": (
                    f"Cannot approve or publish: {actual_results} of "
                    f"{expected_results} expected subject results exist. "
                    "Recompute the class results after completing all score sheets."
                )
            })

        incomplete_count = results_qs.filter(
            subject_id__in=subject_ids, is_incomplete=True
        ).count()
        if incomplete_count:
            raise ValidationError({
                "results": (
                    f"Cannot approve or publish while {incomplete_count} subject result(s) "
                    "are incomplete. Complete and submit the missing assessment entries, "
                    "then recompute results."
                ),
                "incomplete_count": incomplete_count,
            })

        draft_count = scores_qs.filter(
            status=StudentScore.ScoreSubmissionStatus.DRAFT
        ).count()
        if draft_count:
            raise ValidationError({
                "scores": (
                    f"Cannot approve or publish while {draft_count} draft score record(s) remain."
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

    ResultWorkflowAudit.objects.create(
        academic_session=academic_session,
        academic_term=academic_term,
        class_obj=class_obj,
        class_arm=class_arm,
        previous_status=current_status,
        new_status=target_status,
        performed_by=user,
        reason=reason.strip() if reason and reason.strip()
        else f"Transitioned {count} student result(s) to {target_status}.",
    )

    action_map = {
        ResultWorkflowStatus.APPROVED: AuditAction.APPROVE,
        ResultWorkflowStatus.PUBLISHED: AuditAction.PUBLISH,
        ResultWorkflowStatus.LOCKED: AuditAction.OTHER,
        ResultWorkflowStatus.UNDER_REVIEW: AuditAction.UNPUBLISH,
    }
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
        },
    )
    return count

