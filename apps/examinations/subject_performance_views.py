from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
from math import sqrt
from statistics import median

from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.academics.models import AcademicTerm, Class, ClassArm, ClassSubject, Subject
from .term_subjects import (
    term_curriculum_is_active, get_term_offering,
    get_confirmed_term_subject_enrollment_ids,
    get_unconfirmed_term_subject_enrollment_ids,
)
from apps.students.models import StudentEnrollment, StudentEnrollmentSubject
from .models import (
    AssessmentCategory, AssessmentComponent,
    GradingScale,
    StudentResult,
    StudentScore,
    ResultWorkflowStatus,
)
from .services import (
    get_applicable_components,
    get_pass_mark_for_scope,
    verify_teacher_subject_authority,
)


TWO_PLACES = Decimal("0.01")
ACTIVE_ENROLLMENT_STATUSES = [
    StudentEnrollment.EnrollmentStatus.ENROLLED,
    StudentEnrollment.EnrollmentStatus.REPEATING,
]
COMPUTED_RESULT_STATES = {
    ResultWorkflowStatus.UNDER_REVIEW,
    ResultWorkflowStatus.APPROVED,
    ResultWorkflowStatus.PUBLISHED,
    ResultWorkflowStatus.LOCKED,
}


def _decimal(value):
    return Decimal(str(value or "0"))


def _as_number(value):
    return float(value) if value is not None else None


def _round(value):
    return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _grade_for_score(score, scales, session_id, education_level):
    """Use the same grading-scope precedence as the official result engine."""
    scope_order = (
        (session_id, education_level),
        (session_id, None),
        (None, education_level),
        (None, None),
    )
    for session_scope, level_scope in scope_order:
        for scale in scales:
            if (
                scale.academic_session_id == session_scope
                and scale.education_level == level_scope
                and scale.min_score <= score <= scale.max_score
            ):
                return scale
    return None


class SubjectPerformanceAnalyticsView(APIView):
    """
    Assignment-scoped subject gradebook and performance analytics for teachers.

    Only the authenticated teacher's active SUBJECT_TEACHER assignment is
    accepted. The response contains only eligible students registered for the
    requested subject and the assessment components applicable to that class.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        term_id = request.query_params.get("academic_term")
        class_id = request.query_params.get("class_obj")
        subject_id = request.query_params.get("subject")
        arm_id = request.query_params.get("class_arm") or None

        missing = [
            name for name, value in (
                ("academic_term", term_id),
                ("class_obj", class_id),
                ("subject", subject_id),
            ) if not value
        ]
        if missing:
            raise ValidationError({
                "detail": f"Missing required query parameter(s): {', '.join(missing)}."
            })

        term = get_object_or_404(
            AcademicTerm.objects.select_related("session"),
            pk=term_id,
        )
        class_obj = get_object_or_404(Class, pk=class_id)
        subject = get_object_or_404(Subject, pk=subject_id)
        class_arm = get_object_or_404(ClassArm, pk=arm_id) if arm_id else None

        if class_arm and class_arm.class_obj_id != class_obj.id:
            raise ValidationError({"class_arm": "The selected class arm does not belong to this class."})
        historical = request.query_params.get("historical") == "1"
        if historical and (term.is_current or term.end_date >= timezone.localdate()):
            raise ValidationError({"detail": "Recorded-history mode is only available after the term has ended and is no longer current."})
        if not historical and (not class_obj.is_active or not subject.is_active):
            raise ValidationError({"detail": "Only active classes and subjects can be analysed."})

        # This is the authoritative security boundary. A class teacher,
        # administrator, or subject teacher assigned elsewhere cannot widen
        # access by changing query-string identifiers.
        verify_teacher_subject_authority(
            request.user, term.session, class_obj, subject, class_arm, historical=historical
        )

        if historical:
            # Only recorded evidence, never current session selections or
            # confirmation flags. Restrict by the exact authorized enrollment
            # class, session and arm. Withdrawn/graduated students are included.
            enrollment_scope = StudentEnrollment.objects.filter(
                academic_session_id=term.session_id, class_obj=class_obj,
            )
            if class_arm:
                enrollment_scope = enrollment_scope.filter(class_arm=class_arm)
            score_evidence = StudentScore.objects.filter(
                student_enrollment__in=enrollment_scope, academic_term=term, subject=subject,
            )
            result_evidence = StudentResult.objects.filter(
                student_enrollment__in=enrollment_scope, academic_term=term, subject=subject,
            )
            eligible_enrollments = list(enrollment_scope.filter(
                Q(pk__in=score_evidence.values('student_enrollment_id'))
                | Q(pk__in=result_evidence.values('student_enrollment_id'))
            ).select_related('student__user', 'class_arm').order_by('student__last_name', 'student__first_name', 'pk'))
            if not eligible_enrollments:
                raise ValidationError({"detail": "There are no saved marks or results for this historical scope."})
            # Include even inactive components when they have actual saved
            # scores. Their per-score maximum and weight snapshots are used.
            components = list(AssessmentComponent.objects.filter(
                pk__in=score_evidence.values('assessment_component_id'),
            ).order_by('display_order', 'code'))
            component_weight_total = sum((c.weight_percentage for c in components), Decimal('0.00'))
            configuration_valid = component_weight_total == Decimal('100.00')
            unconfirmed_count = 0
        else:
            use_term_registrations = term_curriculum_is_active(term, class_obj)
            term_offering = None
            class_subject = None
            if use_term_registrations:
                term_offering = get_term_offering(term, class_obj, subject)
                if term_offering is None or not term_offering.is_assessed:
                    raise ValidationError({
                        "subject": "This subject is not an active assessed offering for the selected class and term."
                    })
            else:
                class_subject = ClassSubject.objects.filter(
                    academic_session=term.session,
                    class_obj=class_obj,
                    subject=subject,
                    is_active=True,
                    subject__is_active=True,
                ).first()
                if class_subject is None:
                    raise ValidationError({"subject": "This subject is not active for the selected class and session."})

            components = list(get_applicable_components(term.session, term, class_obj))
            if not components:
                raise ValidationError({
                    "detail": "No active assessment components are configured for this class and term."
                })

            component_weight_total = sum(
                (component.weight_percentage for component in components),
                Decimal("0.00"),
            )
            configuration_valid = component_weight_total == Decimal("100.00")

            enrollments_qs = StudentEnrollment.objects.filter(
                academic_session=term.session,
                class_obj=class_obj,
                status__in=ACTIVE_ENROLLMENT_STATUSES,
            ).select_related("student__user", "class_arm").order_by(
                "student__last_name", "student__first_name", "student__middle_name"
            )
            if class_arm:
                enrollments_qs = enrollments_qs.filter(class_arm=class_arm)
            all_enrollments = list(enrollments_qs)

            if not all_enrollments:
                raise ValidationError({"detail": "There are no active student enrolments in the selected class/arm."})

            enrollment_ids = [row.id for row in all_enrollments]
            if use_term_registrations:
                registered_ids = get_confirmed_term_subject_enrollment_ids(
                    term, class_obj, term_offering, enrollment_ids=enrollment_ids,
                )
                unconfirmed_ids = get_unconfirmed_term_subject_enrollment_ids(
                    term, class_obj, term_offering, enrollment_ids=enrollment_ids,
                )
                unconfirmed_count = len(unconfirmed_ids)
                eligible_enrollments = [
                    enrollment for enrollment in all_enrollments
                    if enrollment.id in registered_ids
                ]
            else:
                unconfirmed_count = sum(
                    1 for enrollment in all_enrollments
                    if class_subject.is_available_for_track(enrollment.academic_track)
                    and (not enrollment.subjects_submitted or not enrollment.subjects_confirmed)
                )
                registrations = StudentEnrollmentSubject.objects.filter(
                    student_enrollment_id__in=enrollment_ids,
                    class_subject=class_subject,
                ).values_list("student_enrollment_id", flat=True)
                registered_ids = set(registrations)
                eligible_enrollments = [
                    enrollment for enrollment in all_enrollments
                    if enrollment.subjects_submitted
                    and enrollment.subjects_confirmed
                    and enrollment.id in registered_ids
                    and class_subject.is_available_for_track(enrollment.academic_track)
                ]
            if not eligible_enrollments:
                raise ValidationError({
                    "detail": "No confirmed students are currently registered for this subject."
                })

        eligible_ids = [row.id for row in eligible_enrollments]
        component_ids = [row.id for row in components]
        score_rows = list(
            StudentScore.objects.filter(
                student_enrollment_id__in=eligible_ids,
                academic_term=term,
                subject=subject,
                assessment_component_id__in=component_ids,
            ).select_related("assessment_component")
        )
        scores_by_key = {
            (score.student_enrollment_id, score.assessment_component_id): score
            for score in score_rows
        }

        existing_results = {
            result.student_enrollment_id: result
            for result in StudentResult.objects.filter(
                student_enrollment_id__in=eligible_ids,
                academic_term=term,
                subject=subject,
            )
        }

        session_id = term.session_id
        education_level = class_obj.education_level
        pass_mark = get_pass_mark_for_scope(term.session, education_level)
        grading_scales = list(
            GradingScale.objects.filter(is_active=True).filter(
                Q(academic_session_id=session_id, education_level=education_level)
                | Q(academic_session_id=session_id, education_level__isnull=True)
                | Q(academic_session__isnull=True, education_level=education_level)
                | Q(academic_session__isnull=True, education_level__isnull=True)
            ).order_by("-min_score")
        )

        expected_entries = len(eligible_enrollments) * len(components)
        submitted_entries = 0
        draft_entries = 0
        missing_entries = 0
        absent_entries = 0
        exempted_entries = 0
        gradebook_rows = []
        component_stats = {
            component.id: {
                "scored_percentages": [],
                "submitted": 0,
                "draft": 0,
                "missing": 0,
                "absent": 0,
                "exempted": 0,
            }
            for component in components
        }

        for enrollment in eligible_enrollments:
            component_values = []
            ca_total = Decimal("0.00")
            exam_total = Decimal("0.00")
            exempted_weight = Decimal("0.00")
            snapshot_weight_total = Decimal("0.00")
            student_missing = []
            student_all_submitted = True
            student_has_any_score = False

            for component in components:
                score = scores_by_key.get((enrollment.id, component.id))
                stat = component_stats[component.id]

                if score is None:
                    missing_entries += 1
                    stat["missing"] += 1
                    student_missing.append(component.name)
                    student_all_submitted = False
                    component_values.append({
                        "component_id": str(component.id),
                        "code": component.code,
                        "name": component.name,
                        "category": component.category,
                        "raw_score": None,
                        "maximum_score": str(component.maximum_score),
                        "weight_percentage": str(component.weight_percentage),
                        "weighted_score": None,
                        "status": "MISSING",
                        "is_absent": False,
                        "is_exempted": False,
                    })
                    continue

                student_has_any_score = True
                snapshot_weight_total += score.weight_snapshot
                if score.status == StudentScore.ScoreSubmissionStatus.SUBMITTED:
                    submitted_entries += 1
                    stat["submitted"] += 1
                else:
                    draft_entries += 1
                    stat["draft"] += 1
                    student_all_submitted = False

                raw_percent = None
                weighted = Decimal("0.00")
                status_label = score.status

                if score.is_absent:
                    absent_entries += 1
                    stat["absent"] += 1
                    status_label = "ABSENT"
                    raw_percent = Decimal("0.00")
                elif score.is_exempted:
                    exempted_entries += 1
                    stat["exempted"] += 1
                    exempted_weight += score.weight_snapshot
                    status_label = "EXEMPTED"
                elif score.score is not None:
                    raw_percent = (
                        score.score / score.max_score_snapshot * Decimal("100.00")
                        if score.max_score_snapshot else None
                    )
                    weighted = score.weighted_score
                    if component.category == AssessmentCategory.EXAMINATION:
                        exam_total += weighted
                    else:
                        ca_total += weighted
                else:
                    student_all_submitted = False
                    student_missing.append(component.name)
                    status_label = "INCOMPLETE"

                if raw_percent is not None and score.status == StudentScore.ScoreSubmissionStatus.SUBMITTED:
                    stat["scored_percentages"].append(raw_percent)

                component_values.append({
                    "component_id": str(component.id),
                    "code": component.code,
                    "name": component.name,
                    "category": component.category,
                    "raw_score": str(score.score) if score.score is not None else None,
                    "maximum_score": str(score.max_score_snapshot),
                    "weight_percentage": str(score.weight_snapshot),
                    "weighted_score": str(_round(weighted)),
                    "status": status_label,
                    "is_absent": score.is_absent,
                    "is_exempted": score.is_exempted,
                })

            raw_total = ca_total + exam_total
            remaining_weight = Decimal("100.00") - exempted_weight
            calculable = (
                (configuration_valid or historical)
                and student_all_submitted
                and not student_missing
                and snapshot_weight_total == Decimal("100.00")
                and remaining_weight > Decimal("0.00")
            )
            total_score = None
            grade = None
            grade_point = None
            remark = None
            result_status = None
            result_source = "PROVISIONAL"
            official = existing_results.get(enrollment.id)

            if calculable:
                provisional_total = (
                    (raw_total / remaining_weight) * Decimal("100.00")
                    if exempted_weight > Decimal("0.00")
                    else raw_total
                )
                provisional_total = _round(provisional_total)
                scale = _grade_for_score(
                    provisional_total, grading_scales, session_id, education_level
                )
                if official and official.status in COMPUTED_RESULT_STATES and not official.is_incomplete:
                    total_score = official.total_score
                    grade = official.grade
                    grade_point = official.grade_point
                    remark = official.remark
                    result_status = official.status
                    result_source = "COMPUTED"
                else:
                    total_score = provisional_total
                    grade = scale.grade_letter if scale else None
                    grade_point = scale.grade_point if scale else None
                    remark = scale.remark if scale else None

            if historical and official and official.status in COMPUTED_RESULT_STATES:
                result_status = official.status
                result_source = "COMPUTED"
                if not official.is_incomplete:
                    total_score = official.total_score
                    grade = official.grade
                    grade_point = official.grade_point
                    remark = official.remark
                    ca_total = official.ca_total
                    exam_total = official.exam_score
                else:
                    total_score = grade = grade_point = remark = None

            passed = total_score is not None and total_score >= pass_mark
            row_status = (
                "COMPLETE" if total_score is not None
                else "INCOMPLETE" if student_all_submitted or student_has_any_score
                else "NOT_STARTED"
            )
            gradebook_rows.append({
                "student_enrollment_id": str(enrollment.id),
                "student_id": str(enrollment.student_id),
                "admission_number": enrollment.student.user.login_id,
                "student_name": (
                    f"{enrollment.student.last_name}, {enrollment.student.first_name} "
                    f"{enrollment.student.middle_name or ''}"
                ).strip(),
                "class_arm_name": enrollment.class_arm.name if enrollment.class_arm else "",
                "components": component_values,
                "ca_total": str(_round(ca_total)) if total_score is not None else None,
                "examination_total": str(_round(exam_total)) if total_score is not None else None,
                "total_score": str(total_score) if total_score is not None else None,
                "grade": grade,
                "grade_point": str(grade_point) if grade_point is not None else None,
                "remark": remark,
                "passed": passed if total_score is not None else None,
                "is_incomplete": total_score is None,
                "missing_components": student_missing,
                "status": row_status,
                "result_status": result_status,
                "result_source": result_source,
                "subject_position": official.subject_position if (
                    official and result_source == "COMPUTED"
                ) else None,
            })

        complete_rows = [row for row in gradebook_rows if row["total_score"] is not None]
        complete_scores = [_decimal(row["total_score"]) for row in complete_rows]
        complete_count = len(complete_rows)
        pass_count = sum(1 for row in complete_rows if row["passed"])
        fail_count = complete_count - pass_count
        average = (
            _round(sum(complete_scores, Decimal("0.00")) / Decimal(complete_count))
            if complete_count else None
        )
        median_score = _round(Decimal(str(median([float(value) for value in complete_scores])))) if complete_count else None
        highest = max(complete_scores) if complete_scores else None
        lowest = min(complete_scores) if complete_scores else None
        std_dev = (
            round(sqrt(sum((float(value) - float(average)) ** 2 for value in complete_scores) / complete_count), 2)
            if complete_count and average is not None else None
        )
        for row in gradebook_rows:
            if row["total_score"] is not None and row["subject_position"] is None:
                score_value = _decimal(row["total_score"])
                row["subject_position"] = 1 + sum(
                    1 for other in complete_scores if other > score_value
                )

        grade_counts = Counter(row["grade"] for row in complete_rows if row["grade"])
        grade_distribution = [
            {"grade": grade, "count": count}
            for grade, count in sorted(grade_counts.items())
        ]
        score_bands = [
            ("0–39.99", Decimal("0"), Decimal("39.99")),
            ("40–49.99", Decimal("40"), Decimal("49.99")),
            ("50–59.99", Decimal("50"), Decimal("59.99")),
            ("60–69.99", Decimal("60"), Decimal("69.99")),
            ("70–79.99", Decimal("70"), Decimal("79.99")),
            ("80–100", Decimal("80"), Decimal("100")),
        ]
        score_distribution = [
            {
                "band": label,
                "count": sum(1 for value in complete_scores if lower <= value <= upper),
            }
            for label, lower, upper in score_bands
        ]

        component_analysis = []
        for component in components:
            stats = component_stats[component.id]
            values = stats["scored_percentages"]
            component_analysis.append({
                "component_id": str(component.id),
                "code": component.code,
                "name": component.name,
                "category": component.category,
                "weight_percentage": str(component.weight_percentage),
                "expected_entries": len(eligible_enrollments),
                "submitted_entries": stats["submitted"],
                "draft_entries": stats["draft"],
                "missing_entries": stats["missing"],
                "absent_entries": stats["absent"],
                "exempted_entries": stats["exempted"],
                "average_percentage": str(_round(sum(values, Decimal("0.00")) / Decimal(len(values)))) if values else None,
                "highest_percentage": str(max(values)) if values else None,
                "lowest_percentage": str(min(values)) if values else None,
            })

        gradebook_rows.sort(
            key=lambda row: (
                row["total_score"] is None,
                -float(row["total_score"]) if row["total_score"] is not None else 0,
                row["student_name"].lower(),
            )
        )
        top_performers = [
            row for row in gradebook_rows if row["total_score"] is not None
        ][:5]
        support_students = [
            row for row in gradebook_rows
            if row["total_score"] is None or not row["passed"]
        ][:15]

        insights = []
        if complete_count:
            insights.append({
                "type": "positive" if average >= pass_mark else "warning",
                "title": "Class average",
                "message": (
                    f"The subject average is {average}%, "
                    f"{'above' if average >= pass_mark else 'below'} the configured pass mark of {pass_mark}%."
                ),
            })
            insights.append({
                "type": "positive" if pass_count >= fail_count else "warning",
                "title": "Pass and support balance",
                "message": f"{pass_count} of {complete_count} complete results passed; {fail_count} fell below the pass mark.",
            })
        if component_analysis:
            analysed = [row for row in component_analysis if row["average_percentage"] is not None]
            if analysed:
                weakest = min(analysed, key=lambda row: float(row["average_percentage"]))
                strongest = max(analysed, key=lambda row: float(row["average_percentage"]))
                insights.append({
                    "type": "warning",
                    "title": "Lowest-performing assessment",
                    "message": f"{weakest['name']} has the lowest mean percentage ({weakest['average_percentage']}%). Review the skills assessed in this component.",
                })
                insights.append({
                    "type": "positive",
                    "title": "Strongest assessment",
                    "message": f"{strongest['name']} has the highest mean percentage ({strongest['average_percentage']}%).",
                })
        if missing_entries or draft_entries:
            insights.append({
                "type": "warning",
                "title": "Score-sheet completeness",
                "message": f"{missing_entries} missing and {draft_entries} draft component entries remain in the selected subject scope.",
            })

        all_scores_submitted = expected_entries > 0 and submitted_entries == expected_entries
        computed_count = sum(
            1 for row in gradebook_rows if row["result_source"] == "COMPUTED"
        )
        result_stage = (
            "COMPUTED" if computed_count == len(eligible_enrollments)
            else "SUBMITTED" if all_scores_submitted
            else "IN_PROGRESS"
        )

        return Response({
            "success": True,
            "data": {
                "academic_context": {
                    "academic_term": str(term.id),
                    "historical": historical,
                    "term_name": term.get_name_display() if hasattr(term, "get_name_display") else str(term),
                    "academic_session": str(term.session_id),
                    "session_name": term.session.name,
                    "class_obj": str(class_obj.id),
                    "class_name": class_obj.name,
                    "class_arm": str(class_arm.id) if class_arm else None,
                    "class_arm_name": class_arm.name if class_arm else "All assigned arms",
                    "subject": str(subject.id),
                    "subject_name": subject.name,
                    "subject_code": subject.code,
                    "education_level": education_level,
                },
                "configuration": {
                    "valid": configuration_valid,
                    "component_weight_total": str(component_weight_total),
                    "pass_mark": str(pass_mark),
                    "grading_scale_configured": bool(grading_scales),
                },
                "workflow": {
                    "stage": result_stage,
                    "is_fully_submitted": all_scores_submitted,
                    "expected_entries": expected_entries,
                    "submitted_entries": submitted_entries,
                    "draft_entries": draft_entries,
                    "missing_entries": missing_entries,
                    "computed_student_results": computed_count,
                    "unconfirmed_enrollments": unconfirmed_count,
                },
                "summary": {
                    "registered_students": len(eligible_enrollments),
                    "complete_students": complete_count,
                    "incomplete_students": len(eligible_enrollments) - complete_count,
                    "pass_count": pass_count,
                    "fail_count": fail_count,
                    "pass_rate_percentage": str(_round(Decimal(pass_count * 100) / Decimal(complete_count))) if complete_count else None,
                    "fail_rate_percentage": str(_round(Decimal(fail_count * 100) / Decimal(complete_count))) if complete_count else None,
                    "average_score": str(average) if average is not None else None,
                    "median_score": str(median_score) if median_score is not None else None,
                    "highest_score": str(highest) if highest is not None else None,
                    "lowest_score": str(lowest) if lowest is not None else None,
                    "standard_deviation": std_dev,
                    "absent_entries": absent_entries,
                    "exempted_entries": exempted_entries,
                    "grade_distribution": grade_distribution,
                    "score_distribution": score_distribution,
                },
                "components": [
                    {
                        "id": str(component.id),
                        "name": component.name,
                        "code": component.code,
                        "category": component.category,
                        "maximum_score": str(component.maximum_score),
                        "weight_percentage": str(component.weight_percentage),
                    }
                    for component in components
                ],
                "component_analysis": component_analysis,
                "students": gradebook_rows,
                "top_performers": top_performers,
                "students_needing_support": support_students,
                "insights": insights,
            },
        }, status=status.HTTP_200_OK)
