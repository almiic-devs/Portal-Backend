"""Aggregated score-submission monitoring for the administrator result workflow.

The expected-entry calculation mirrors the examination workflow: active,
submitted and administrator-confirmed ENROLLED/REPEATING enrollments are paired
only with the active subjects registered and available for each student's track,
then expanded across the applicable assessment components.
"""

from django.db.models import Count, Max, Q, Exists, OuterRef

from apps.academics.models import (
    ClassArm, TermSubjectOffering,
)
from .term_subjects import (
    term_curriculum_is_active, get_confirmed_term_subject_enrollment_ids,
    get_confirmed_term_registration_enrollment_ids,
)
from apps.staff.models import TeacherAssignment
from apps.students.models import StudentEnrollment, StudentEnrollmentSubject

from .models import ResultWorkflowAudit, ResultWorkflowStatus, StudentScore
from .services import get_applicable_components


ACTIVE_ENROLLMENT_STATUSES = (
    StudentEnrollment.EnrollmentStatus.ENROLLED,
    StudentEnrollment.EnrollmentStatus.REPEATING,
)


def _entry_status(expected: int, saved: int, submitted: int, draft: int, *, has_components=True) -> str:
    if not has_components:
        return "NO_COMPONENTS"
    if expected == 0:
        return "NO_ACTIVE_STUDENTS"
    missing = max(expected - saved, 0)
    if missing:
        return "NOT_STARTED" if saved == 0 else "IN_PROGRESS"
    if submitted == expected:
        return "SUBMITTED"
    # The existing submit service submits every remaining DRAFT row once the
    # complete student/component matrix exists, even if some rows were already
    # submitted earlier. A complete mixed sheet is therefore ready to submit.
    if submitted + draft == expected and draft > 0:
        return "READY_TO_SUBMIT"
    return "REQUIRES_ATTENTION"


def _percentage(numerator: int, denominator: int) -> float:
    if denominator <= 0:
        return 0.0
    return round((numerator / denominator) * 100, 1)


def build_score_submission_monitor(academic_term, class_obj, class_arm=None) -> dict:
    """Build an aggregated submission-progress payload with bounded queries."""
    active_enrollments = StudentEnrollment.objects.filter(
        academic_session_id=academic_term.session_id,
        class_obj_id=class_obj.id,
        status__in=ACTIVE_ENROLLMENT_STATUSES,
    )
    if class_arm is not None:
        active_enrollments = active_enrollments.filter(class_arm_id=class_arm.id)

    active_enrollment_rows = list(active_enrollments.select_related('class_arm').prefetch_related(
        'subject_registrations__class_subject__subject'
    ))
    use_term_registrations = term_curriculum_is_active(academic_term, class_obj)
    enrollment_counts = {}
    for enrollment in active_enrollment_rows:
        enrollment_counts[enrollment.class_arm_id] = enrollment_counts.get(enrollment.class_arm_id, 0) + 1

    if class_arm is not None:
        arm_groups = [{
            "id": class_arm.id,
            "name": class_arm.name,
            "expected_students": enrollment_counts.get(class_arm.id, 0),
        }]
    else:
        all_arms = list(
            ClassArm.objects.filter(class_obj=class_obj).order_by("name")
        )
        # Include inactive arms only when historical active enrollments still
        # reference them; otherwise their score rows would be omitted from the
        # monitor even though the computation service still includes them.
        visible_arms = [
            arm for arm in all_arms
            if arm.is_active or enrollment_counts.get(arm.id, 0) > 0
        ]
        arm_groups = [
            {
                "id": arm.id,
                "name": arm.name,
                "expected_students": enrollment_counts.get(arm.id, 0),
            }
            for arm in visible_arms
        ]
        if None in enrollment_counts or not arm_groups:
            arm_groups.append({
                "id": None,
                "name": "No arm",
                "expected_students": enrollment_counts.get(None, 0),
            })

    if use_term_registrations:
        subject_links = list(
            TermSubjectOffering.objects.filter(
                academic_term=academic_term,
                class_obj=class_obj,
                is_active=True,
                is_assessed=True,
                subject__is_active=True,
            ).select_related("subject").order_by("display_order", "subject__name")
        )
    else:
        subject_links = list(
            class_obj.class_subjects.filter(
                academic_session=academic_term.session,
                is_active=True,
                subject__is_active=True,
            ).select_related("subject").order_by("display_order", "subject__name")
        )
    components = list(
        get_applicable_components(
            academic_term.session,
            academic_term,
            class_obj,
        ).select_related("class_obj")
    )

    eligible_enrollments_by_subject = {link.id: [] for link in subject_links}
    if use_term_registrations:
        enrollment_ids = {enrollment.id for enrollment in active_enrollment_rows}
        confirmed_ids = get_confirmed_term_registration_enrollment_ids(
            academic_term, class_obj, enrollment_ids=enrollment_ids,
        )
        # This is a class/arm-wide registration count, not a per-subject
        # eligibility count. Zero assessed offerings must not trigger a
        # fallback to legacy session confirmation flags.
        unconfirmed_students_count = len(enrollment_ids - confirmed_ids)
        for offering in subject_links:
            registered_ids = get_confirmed_term_subject_enrollment_ids(
                academic_term, class_obj, offering, enrollment_ids=enrollment_ids,
            )
            eligible_enrollments_by_subject[offering.id] = [
                enrollment for enrollment in active_enrollment_rows
                if enrollment.id in registered_ids
            ]
    else:
        unconfirmed_students_count = sum(
            1 for enrollment in active_enrollment_rows
            if not enrollment.subjects_submitted or not enrollment.subjects_confirmed
        )
        for enrollment in active_enrollment_rows:
            if not enrollment.subjects_submitted or not enrollment.subjects_confirmed:
                continue
            for registration in enrollment.subject_registrations.all():
                link = registration.class_subject
                if (
                    link.academic_session_id != academic_term.session_id
                    or link.class_obj_id != class_obj.id
                    or not link.is_active
                    or not link.subject.is_active
                    or not link.is_available_for_track(enrollment.academic_track)
                ):
                    continue
                if link.id in eligible_enrollments_by_subject:
                    eligible_enrollments_by_subject[link.id].append(enrollment)

    subject_ids = [link.subject_id for link in subject_links]
    component_ids = [component.id for component in components]

    score_aggregates = {}
    if subject_ids and component_ids:
        score_filters = {
            'student_enrollment__academic_session_id': academic_term.session_id,
            'student_enrollment__class_obj_id': class_obj.id,
            'student_enrollment__status__in': ACTIVE_ENROLLMENT_STATUSES,
            'academic_term_id': academic_term.id,
            'subject_id__in': subject_ids,
            'assessment_component_id__in': component_ids,
        }
        score_rows = StudentScore.objects.filter(**score_filters)
        if use_term_registrations:
            # Aggregate the exact same eligible student/subject pairs used
            # for expected entries, including the term registration's track
            # snapshot. Existing out-of-scope scores are retained but must
            # not inflate submission progress or mask missing entries.
            eligible_pairs = Q(pk__in=[])
            for offering in subject_links:
                eligible_ids = [
                    enrollment.id
                    for enrollment in eligible_enrollments_by_subject[offering.id]
                ]
                if eligible_ids:
                    eligible_pairs |= Q(
                        subject_id=offering.subject_id,
                        student_enrollment_id__in=eligible_ids,
                    )
            score_rows = score_rows.filter(eligible_pairs)
        else:
            registered_scope = StudentEnrollmentSubject.objects.filter(
                student_enrollment_id=OuterRef('student_enrollment_id'),
                class_subject__academic_session_id=academic_term.session_id,
                class_subject__class_obj_id=class_obj.id,
                class_subject__subject_id=OuterRef('subject_id'),
                class_subject__is_active=True,
                class_subject__subject__is_active=True,
            )
            score_rows = score_rows.filter(
                student_enrollment__subjects_submitted=True,
                student_enrollment__subjects_confirmed=True,
            ).annotate(
                _has_subject_registration=Exists(registered_scope)
            ).filter(_has_subject_registration=True)
        if class_arm is not None:
            score_rows = score_rows.filter(student_enrollment__class_arm_id=class_arm.id)

        aggregated = score_rows.values(
            "subject_id",
            "assessment_component_id",
            "student_enrollment__class_arm_id",
        ).annotate(
            saved_entries=Count("id"),
            draft_entries=Count(
                "id", filter=Q(status=StudentScore.ScoreSubmissionStatus.DRAFT)
            ),
            submitted_entries=Count(
                "id", filter=Q(status=StudentScore.ScoreSubmissionStatus.SUBMITTED)
            ),
            scored_entries=Count(
                "id",
                filter=Q(score__isnull=False, is_absent=False, is_exempted=False),
            ),
            absent_entries=Count("id", filter=Q(is_absent=True)),
            exempted_entries=Count("id", filter=Q(is_exempted=True)),
            last_submitted_at=Max(
                "submitted_at",
                filter=Q(status=StudentScore.ScoreSubmissionStatus.SUBMITTED),
            ),
        )
        score_aggregates = {
            (
                row["subject_id"],
                row["assessment_component_id"],
                row["student_enrollment__class_arm_id"],
            ): row
            for row in aggregated
        }

    audit_queryset = ResultWorkflowAudit.objects.filter(
        academic_term_id=academic_term.id,
        class_obj_id=class_obj.id,
        subject_id__in=subject_ids,
        new_status=ResultWorkflowStatus.SCORES_SUBMITTED,
    )
    if class_arm is not None:
        audit_queryset = audit_queryset.filter(
            Q(class_arm_id=class_arm.id) | Q(class_arm__isnull=True)
        )
    submission_audits = list(
        audit_queryset.select_related("performed_by").order_by("-created_at")
    ) if subject_ids else []
    audits_by_subject = {}
    for audit in submission_audits:
        audits_by_subject.setdefault(audit.subject_id, []).append(audit)

    assignments = list(
        TeacherAssignment.objects.filter(
            academic_session_id=academic_term.session_id,
            class_obj_id=class_obj.id,
            subject_id__in=subject_ids,
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
            is_active=True,
        ).select_related("staff__user", "class_arm").order_by(
            "staff__last_name", "staff__first_name"
        )
    ) if subject_ids else []
    assignments_by_subject = {}
    for assignment in assignments:
        assignments_by_subject.setdefault(assignment.subject_id, []).append(assignment)

    subject_rows = []
    totals = {
        "subject_sheets": 0,
        "submitted_subject_sheets": 0,
        "ready_to_submit_subject_sheets": 0,
        "in_progress_subject_sheets": 0,
        "not_started_subject_sheets": 0,
        "requires_attention_subject_sheets": 0,
        "no_active_students_subject_sheets": 0,
        "no_components_subject_sheets": 0,
        "expected_student_subject_pairs": 0,
        "expected_entries": 0,
        "saved_entries": 0,
        "submitted_entries": 0,
        "draft_entries": 0,
        "missing_entries": 0,
        "scored_entries": 0,
        "absent_entries": 0,
        "exempted_entries": 0,
    }

    for subject_link in subject_links:
        subject = subject_link.subject
        subject_assignments = assignments_by_subject.get(subject.id, [])

        eligible_subject_enrollments = eligible_enrollments_by_subject.get(subject_link.id, [])
        for arm_group in arm_groups:
            arm_id = arm_group["id"]
            expected_students = sum(
                1 for enrollment in eligible_subject_enrollments
                if enrollment.class_arm_id == arm_id
            )
            component_rows = []
            row_totals = {
                "expected_entries": expected_students * len(components),
                "saved_entries": 0,
                "submitted_entries": 0,
                "draft_entries": 0,
                "missing_entries": 0,
                "scored_entries": 0,
                "absent_entries": 0,
                "exempted_entries": 0,
            }
            last_submitted_at = None

            for component in components:
                aggregate = score_aggregates.get((subject.id, component.id, arm_id), {})
                saved = aggregate.get("saved_entries", 0)
                submitted = aggregate.get("submitted_entries", 0)
                draft = aggregate.get("draft_entries", 0)
                missing = max(expected_students - saved, 0)
                last_submitted = aggregate.get("last_submitted_at")
                if last_submitted and (last_submitted_at is None or last_submitted > last_submitted_at):
                    last_submitted_at = last_submitted

                component_status = _entry_status(
                    expected_students,
                    saved,
                    submitted,
                    draft,
                )
                component_row = {
                    "id": str(component.id),
                    "name": component.name,
                    "code": component.code,
                    "category": component.category,
                    "maximum_score": str(component.maximum_score),
                    "weight_percentage": str(component.weight_percentage),
                    "expected_entries": expected_students,
                    "saved_entries": saved,
                    "submitted_entries": submitted,
                    "draft_entries": draft,
                    "missing_entries": missing,
                    "scored_entries": aggregate.get("scored_entries", 0),
                    "absent_entries": aggregate.get("absent_entries", 0),
                    "exempted_entries": aggregate.get("exempted_entries", 0),
                    "completion_percentage": _percentage(saved, expected_students),
                    "status": component_status,
                }
                component_rows.append(component_row)
                for key in row_totals:
                    if key == "expected_entries":
                        continue
                    component_key = key
                    row_totals[key] += component_row.get(component_key, 0)

            status_value = _entry_status(
                row_totals["expected_entries"],
                row_totals["saved_entries"],
                row_totals["submitted_entries"],
                row_totals["draft_entries"],
                has_components=bool(components),
            )
            missing_total = max(
                row_totals["expected_entries"] - row_totals["saved_entries"], 0
            )
            row_totals["missing_entries"] = missing_total

            matching_audits = [
                audit for audit in audits_by_subject.get(subject.id, [])
                if audit.class_arm_id == arm_id
                or (arm_id is not None and audit.class_arm_id is None)
            ]
            latest_audit = matching_audits[0] if matching_audits else None
            last_submitted_by_name = None
            last_submitted_by_login_id = None
            if latest_audit and latest_audit.performed_by_id:
                performer = latest_audit.performed_by
                last_submitted_by_name = (
                    performer.get_full_name().strip()
                    or getattr(performer, "login_id", "")
                    or None
                )
                last_submitted_by_login_id = getattr(performer, "login_id", None)

            matching_assignments = [
                assignment for assignment in subject_assignments
                if assignment.class_arm_id is None or assignment.class_arm_id == arm_id
            ]
            teacher_by_id = {}
            for assignment in matching_assignments:
                staff = assignment.staff
                teacher_by_id[staff.id] = {
                    "staff_id": str(staff.id),
                    "name": f"{staff.last_name}, {staff.first_name}".strip(", "),
                    "login_id": staff.user.login_id if staff.user_id else "",
                    "scope": "All arms" if assignment.class_arm_id is None else arm_group["name"],
                }
            teachers = sorted(teacher_by_id.values(), key=lambda item: item["name"].casefold())

            subject_row = {
                "subject_id": str(subject.id),
                "subject_name": subject.name,
                "subject_code": subject.code,
                "class_arm_id": str(arm_id) if arm_id else None,
                "class_arm_name": arm_group["name"],
                "teachers": teachers,
                "expected_students": expected_students,
                **row_totals,
                "completion_percentage": _percentage(
                    row_totals["saved_entries"], row_totals["expected_entries"]
                ),
                "submission_percentage": _percentage(
                    row_totals["submitted_entries"], row_totals["expected_entries"]
                ),
                "last_submitted_at": last_submitted_at.isoformat() if last_submitted_at else None,
                "last_submitted_by_name": last_submitted_by_name,
                "last_submitted_by_login_id": last_submitted_by_login_id,
                "status": status_value,
                "components": component_rows,
            }
            subject_rows.append(subject_row)

            totals["subject_sheets"] += 1
            totals["expected_student_subject_pairs"] += expected_students
            for key in (
                "expected_entries", "saved_entries", "submitted_entries", "draft_entries",
                "missing_entries", "scored_entries", "absent_entries", "exempted_entries",
            ):
                totals[key] += subject_row[key]
            status_counter_key = {
                "SUBMITTED": "submitted_subject_sheets",
                "READY_TO_SUBMIT": "ready_to_submit_subject_sheets",
                "IN_PROGRESS": "in_progress_subject_sheets",
                "NOT_STARTED": "not_started_subject_sheets",
                "REQUIRES_ATTENTION": "requires_attention_subject_sheets",
                "NO_ACTIVE_STUDENTS": "no_active_students_subject_sheets",
                "NO_COMPONENTS": "no_components_subject_sheets",
            }.get(status_value)
            if status_counter_key:
                totals[status_counter_key] += 1

    return {
        "academic_session": str(academic_term.session_id),
        "academic_session_name": academic_term.session.name,
        "academic_term": str(academic_term.id),
        "term_name": academic_term.get_name_display(),
        "class_obj": str(class_obj.id),
        "class_name": class_obj.name,
        "selected_class_arm": str(class_arm.id) if class_arm else None,
        "selected_class_arm_name": class_arm.name if class_arm else None,
        "active_subjects_count": len(subject_links),
        "active_components_count": len(components),
        "active_students_count": sum(group["expected_students"] for group in arm_groups),
        "unconfirmed_students_count": unconfirmed_students_count,
        "totals": totals,
        "subjects": subject_rows,
    }
