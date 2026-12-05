from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Avg, Count, Exists, F, Max, Min, OuterRef, Q, Subquery, Sum

from apps.academics.models import AcademicSession, AcademicTerm, Class, ClassArm, SchoolSettings
from apps.examinations.models import (
    PassMarkConfiguration,
    ResultWorkflowStatus,
    StudentResult,
    StudentTermSummary,
)
from apps.staff.models import TeacherAssignment


DEFAULT_PASS_MARK = Decimal('40.00')
COMPUTED_STATUSES = (
    ResultWorkflowStatus.UNDER_REVIEW,
    ResultWorkflowStatus.APPROVED,
    ResultWorkflowStatus.PUBLISHED,
    ResultWorkflowStatus.LOCKED,
)


def _decimal(value):
    return (value if isinstance(value, Decimal) else Decimal(str(value or 0))).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP
    )


def _percentage(numerator, denominator):
    if not denominator:
        return Decimal('0.00')
    return _decimal(Decimal(numerator) * Decimal('100.00') / Decimal(denominator))


def _pass_marks_for_session(session):
    configured = {}
    if session:
        configured = {
            level: Decimal(str(mark))
            for level, mark in PassMarkConfiguration.objects.filter(
                academic_session=session,
            ).values_list('education_level', 'pass_mark')
        }
    return {
        level: configured.get(level, DEFAULT_PASS_MARK)
        for level, _label in Class.EducationLevel.choices
    }


def _summary_pass_filter(pass_marks):
    condition = Q(pk__in=[])
    for education_level, pass_mark in pass_marks.items():
        condition |= Q(
            student_enrollment__class_obj__education_level=education_level,
            average_score__gte=pass_mark,
        )
    return condition


def _result_pass_filter(pass_marks):
    condition = Q(pk__in=[])
    for education_level, pass_mark in pass_marks.items():
        condition |= Q(
            student_enrollment__class_obj__education_level=education_level,
            total_score__gte=pass_mark,
        )
    return condition


def _result_fail_filter(pass_marks):
    condition = Q(pk__in=[])
    for education_level, pass_mark in pass_marks.items():
        condition |= Q(
            student_enrollment__class_obj__education_level=education_level,
            total_score__lt=pass_mark,
        )
    return condition


def _complete_summary_queryset(queryset):
    related_results = StudentResult.objects.filter(
        student_enrollment_id=OuterRef('student_enrollment_id'),
        academic_term_id=OuterRef('academic_term_id'),
    )
    result_count = related_results.values('student_enrollment_id').annotate(
        total=Count('id'),
    ).values('total')[:1]
    return queryset.annotate(
        analytics_has_incomplete_subject=Exists(related_results.filter(is_incomplete=True)),
        analytics_computed_subject_count=Subquery(result_count),
    ).filter(
        analytics_has_incomplete_subject=False,
        analytics_computed_subject_count__gte=F('subjects_offered'),
        subjects_offered__gt=0,
    )


def _empty_payload(session=None, term=None, class_id=None, class_arm_id=None, pass_marks=None):
    return {
        'academic_context': {
            'session': {'id': str(session.id), 'name': session.name} if session else None,
            'term': {
                'id': str(term.id),
                'name': term.name,
                'display_name': term.get_name_display(),
            } if term else None,
            'all_terms': term is None,
            'filtered_class_id': str(class_id) if class_id else None,
            'filtered_class_arm_id': str(class_arm_id) if class_arm_id else None,
        },
        'workflow_pipeline': {
            'total_summaries': 0,
            'draft': 0,
            'scores_submitted': 0,
            'under_review': 0,
            'approved': 0,
            'published': 0,
            'locked': 0,
        },
        'overall_performance': {
            'total_evaluated_records': 0,
            'incomplete_student_records': 0,
            'mean_average': '0.00',
            'mean_gpa': '0.00',
            'highest_average': '0.00',
            'lowest_average': '0.00',
            'students_passing_overall': 0,
            'overall_pass_rate_percentage': '0.00',
        },
        'pass_mark_by_education_level': [
            {
                'education_level': level,
                'education_level_display': label,
                'pass_mark': str((pass_marks or {}).get(level, DEFAULT_PASS_MARK)),
            }
            for level, label in Class.EducationLevel.choices
        ],
        'class_performance_comparison': [],
        'arm_performance_comparison': [],
        'term_performance_trend': [],
        'grade_distribution': [],
        'subject_performance_summary': [],
        'students_needing_support': [],
        'students_needing_support_count': 0,
        'teacher_subject_performance': [],
        'methodology_notes': [
            'Pass rates use the administrator-configured pass mark for each education level in the selected academic session; 40% is used only where no configuration exists.',
            'Incomplete subject results are excluded from grade and subject-score averages.',
            'Teacher-subject figures describe student outcomes within assigned teaching scopes; they are not a standalone measure of teacher effectiveness.',
        ],
    }


def build_result_analytics_payload(
    session_id=None,
    term_id=None,
    class_id=None,
    class_arm_id=None,
    all_terms=False,
):
    """Build enhanced admin result analytics from computed result records.

    The existing result-analytics endpoint is retained. This builder extends its
    response with term trends, class-arm comparisons, configured pass marks,
    student-support indicators, and assignment-scoped subject outcomes.
    """
    settings_obj = SchoolSettings.load()
    if session_id:
        target_session = AcademicSession.objects.filter(pk=session_id).first()
    else:
        target_session = settings_obj.current_session or AcademicSession.objects.order_by('-start_date').first()

    if not target_session:
        return _empty_payload(class_id=class_id, class_arm_id=class_arm_id)

    if term_id:
        target_term = AcademicTerm.objects.filter(pk=term_id, session=target_session).first()
    elif all_terms:
        target_term = None
    elif settings_obj.current_term_id and settings_obj.current_term.session_id == target_session.id:
        target_term = settings_obj.current_term
    else:
        target_term = AcademicTerm.objects.filter(session=target_session).order_by('start_date').first()

    pass_marks = _pass_marks_for_session(target_session)
    summary_pass = _summary_pass_filter(pass_marks)
    result_pass = _result_pass_filter(pass_marks)
    result_fail = _result_fail_filter(pass_marks)

    # Workflow counts include all states. Performance statistics use computed
    # states only so draft/uncomputed summaries do not distort school averages.
    session_summaries = StudentTermSummary.objects.filter(
        student_enrollment__academic_session=target_session,
    )
    session_results = StudentResult.objects.filter(
        student_enrollment__academic_session=target_session,
    )
    if class_id:
        session_summaries = session_summaries.filter(student_enrollment__class_obj_id=class_id)
        session_results = session_results.filter(student_enrollment__class_obj_id=class_id)
    if class_arm_id:
        session_summaries = session_summaries.filter(student_enrollment__class_arm_id=class_arm_id)
        session_results = session_results.filter(student_enrollment__class_arm_id=class_arm_id)

    scoped_summaries = session_summaries
    scoped_results = session_results
    if target_term:
        scoped_summaries = scoped_summaries.filter(academic_term=target_term)
        scoped_results = scoped_results.filter(academic_term=target_term)

    computed_summaries = scoped_summaries.filter(status__in=COMPUTED_STATUSES)
    computed_session_summaries = session_summaries.filter(status__in=COMPUTED_STATUSES)
    complete_summaries = _complete_summary_queryset(computed_summaries)
    complete_session_summaries = _complete_summary_queryset(computed_session_summaries)
    computed_results = scoped_results.filter(status__in=COMPUTED_STATUSES)
    complete_results = computed_results.filter(is_incomplete=False)

    workflow = scoped_summaries.aggregate(
        total_summaries=Count('id'),
        draft=Count('id', filter=Q(status=ResultWorkflowStatus.DRAFT)),
        scores_submitted=Count('id', filter=Q(status=ResultWorkflowStatus.SCORES_SUBMITTED)),
        under_review=Count('id', filter=Q(status=ResultWorkflowStatus.UNDER_REVIEW)),
        approved=Count('id', filter=Q(status=ResultWorkflowStatus.APPROVED)),
        published=Count('id', filter=Q(status=ResultWorkflowStatus.PUBLISHED)),
        locked=Count('id', filter=Q(status=ResultWorkflowStatus.LOCKED)),
    )

    overall = complete_summaries.aggregate(
        total=Count('id'),
        mean_average=Avg('average_score'),
        mean_gpa=Avg('gpa'),
        highest=Max('average_score'),
        lowest=Min('average_score'),
        passed=Count('id', filter=summary_pass),
    )
    overall_count = overall['total'] or 0
    incomplete_summary_count = max((computed_summaries.count() - overall_count), 0)

    class_rows = complete_summaries.values(
        'student_enrollment__class_obj__id',
        'student_enrollment__class_obj__name',
        'student_enrollment__class_obj__education_level',
    ).annotate(
        student_count=Count('student_enrollment__student_id', distinct=True),
        student_term_records=Count('id'),
        mean_average=Avg('average_score'),
        mean_gpa=Avg('gpa'),
        highest_average=Max('average_score'),
        lowest_average=Min('average_score'),
        passed_count=Count('id', filter=summary_pass),
        published_count=Count('id', filter=Q(status__in=[ResultWorkflowStatus.PUBLISHED, ResultWorkflowStatus.LOCKED])),
    ).order_by('student_enrollment__class_obj__display_order', 'student_enrollment__class_obj__name')

    class_performance = []
    for row in class_rows:
        student_count = row['student_count'] or 0
        record_count = row['student_term_records'] or 0
        level = row['student_enrollment__class_obj__education_level']
        class_performance.append({
            'class_id': str(row['student_enrollment__class_obj__id']),
            'class_name': row['student_enrollment__class_obj__name'],
            'education_level': level,
            'pass_mark': str(pass_marks.get(level, DEFAULT_PASS_MARK)),
            'student_count': student_count,
            'student_term_records': record_count,
            'mean_average': str(_decimal(row['mean_average'])),
            'mean_gpa': str(_decimal(row['mean_gpa'])),
            'highest_average': str(_decimal(row['highest_average'])),
            'lowest_average': str(_decimal(row['lowest_average'])),
            'passed_count': row['passed_count'] or 0,
            'pass_rate_percentage': str(_percentage(row['passed_count'] or 0, record_count)),
            'published_count': row['published_count'] or 0,
        })

    arm_rows = complete_summaries.values(
        'student_enrollment__class_obj__id',
        'student_enrollment__class_obj__name',
        'student_enrollment__class_obj__education_level',
        'student_enrollment__class_arm__id',
        'student_enrollment__class_arm__name',
    ).annotate(
        student_count=Count('student_enrollment__student_id', distinct=True),
        student_term_records=Count('id'),
        mean_average=Avg('average_score'),
        mean_gpa=Avg('gpa'),
        passed_count=Count('id', filter=summary_pass),
    ).order_by(
        'student_enrollment__class_obj__display_order',
        'student_enrollment__class_obj__name',
        'student_enrollment__class_arm__name',
    )
    arm_performance = []
    for row in arm_rows:
        student_count = row['student_count'] or 0
        record_count = row['student_term_records'] or 0
        level = row['student_enrollment__class_obj__education_level']
        arm_name = row['student_enrollment__class_arm__name'] or 'Unassigned arm'
        arm_performance.append({
            'class_id': str(row['student_enrollment__class_obj__id']),
            'class_name': row['student_enrollment__class_obj__name'],
            'class_arm_id': str(row['student_enrollment__class_arm__id']) if row['student_enrollment__class_arm__id'] else None,
            'class_arm_name': arm_name,
            'label': f"{row['student_enrollment__class_obj__name']} · {arm_name}",
            'education_level': level,
            'pass_mark': str(pass_marks.get(level, DEFAULT_PASS_MARK)),
            'student_count': student_count,
            'student_term_records': record_count,
            'mean_average': str(_decimal(row['mean_average'])),
            'mean_gpa': str(_decimal(row['mean_gpa'])),
            'passed_count': row['passed_count'] or 0,
            'pass_rate_percentage': str(_percentage(row['passed_count'] or 0, record_count)),
        })

    # Historical trend always spans every term in the selected session, even
    # when the headline KPIs are filtered to one term.
    trend_rows = complete_session_summaries.values(
        'academic_term_id',
        'academic_term__name',
        'academic_term__start_date',
    ).annotate(
        student_count=Count('id'),
        mean_average=Avg('average_score'),
        mean_gpa=Avg('gpa'),
        passed_count=Count('id', filter=summary_pass),
    ).order_by('academic_term__start_date')
    term_trend = []
    for row in trend_rows:
        count = row['student_count'] or 0
        term_trend.append({
            'term_id': str(row['academic_term_id']),
            'term_name': row['academic_term__name'],
            'term_display_name': dict(AcademicTerm.TermChoices.choices).get(row['academic_term__name'], row['academic_term__name']),
            'start_date': str(row['academic_term__start_date']),
            'student_count': count,
            'mean_average': str(_decimal(row['mean_average'])),
            'mean_gpa': str(_decimal(row['mean_gpa'])),
            'passed_count': row['passed_count'] or 0,
            'pass_rate_percentage': str(_percentage(row['passed_count'] or 0, count)),
        })

    grade_rows = complete_results.values('grade').annotate(count=Count('id')).order_by('grade')
    total_grade_rows = sum(row['count'] for row in grade_rows)
    grade_distribution = [
        {
            'grade': row['grade'] or 'UNGRADED',
            'count': row['count'],
            'percentage': str(_percentage(row['count'], total_grade_rows)),
        }
        for row in grade_rows
    ]

    subject_rows = computed_results.values(
        'subject__id', 'subject__name', 'subject__code',
    ).annotate(
        entries_count=Count('id', filter=Q(is_incomplete=False)),
        incomplete_count=Count('id', filter=Q(is_incomplete=True)),
        mean_score=Avg('total_score', filter=Q(is_incomplete=False)),
        highest_score=Max('total_score', filter=Q(is_incomplete=False)),
        lowest_score=Min('total_score', filter=Q(is_incomplete=False)),
        passed_count=Count('id', filter=Q(is_incomplete=False) & result_pass),
    ).order_by('subject__name')
    subject_performance = []
    for row in subject_rows:
        count = row['entries_count'] or 0
        subject_performance.append({
            'subject_id': str(row['subject__id']),
            'subject_name': row['subject__name'],
            'subject_code': row['subject__code'],
            'entries_count': count,
            'incomplete_count': row['incomplete_count'] or 0,
            'mean_score': str(_decimal(row['mean_score'])),
            'highest_score': str(_decimal(row['highest_score'])),
            'lowest_score': str(_decimal(row['lowest_score'])),
            'passed_count': row['passed_count'] or 0,
            'pass_rate_percentage': str(_percentage(row['passed_count'] or 0, count)),
        })

    # Per-student support indicators are calculated from grouped subject rows.
    # No individual student result rows are fetched one-by-one.
    issue_rows = computed_results.values(
        'student_enrollment_id', 'academic_term_id',
    ).annotate(
        record_count=Count('id'),
        failed_subject_count=Count('id', filter=Q(is_incomplete=False) & result_fail),
        incomplete_subject_count=Count('id', filter=Q(is_incomplete=True)),
    )
    issue_by_summary_key = {
        (row['student_enrollment_id'], row['academic_term_id']): row
        for row in issue_rows
    }

    support_rows = computed_summaries.values(
        'student_enrollment_id',
        'academic_term_id',
        'academic_term__name',
        'student_enrollment__student__first_name',
        'student_enrollment__student__last_name',
        'student_enrollment__student__user__login_id',
        'student_enrollment__class_obj__name',
        'student_enrollment__class_obj__education_level',
        'student_enrollment__class_arm__name',
        'average_score',
        'subjects_passed',
        'subjects_offered',
    )
    support_candidates = []
    for row in support_rows:
        level = row['student_enrollment__class_obj__education_level']
        pass_mark = pass_marks.get(level, DEFAULT_PASS_MARK)
        average = Decimal(str(row['average_score'] or 0))
        issue = issue_by_summary_key.get(
            (row['student_enrollment_id'], row['academic_term_id']),
            {'record_count': 0, 'failed_subject_count': 0, 'incomplete_subject_count': 0},
        )
        record_count = issue['record_count'] or 0
        failed_count = issue['failed_subject_count'] or 0
        incomplete_count = issue['incomplete_subject_count'] or 0
        missing_count = max((row['subjects_offered'] or 0) - record_count, 0)
        reasons = []
        if average < pass_mark:
            reasons.append(f'Average below configured pass mark ({pass_mark}%).')
        if failed_count:
            reasons.append(f'{failed_count} subject(s) below the configured pass mark.')
        if incomplete_count:
            reasons.append(f'{incomplete_count} incomplete subject result(s).')
        if missing_count:
            reasons.append(f'{missing_count} missing subject result record(s).')
        if reasons:
            support_candidates.append({
                'admission_number': row['student_enrollment__student__user__login_id'] or '',
                'student_name': f"{row['student_enrollment__student__first_name']} {row['student_enrollment__student__last_name']}".strip(),
                'class_name': row['student_enrollment__class_obj__name'],
                'class_arm_name': row['student_enrollment__class_arm__name'] or 'Unassigned arm',
                'term_name': dict(AcademicTerm.TermChoices.choices).get(row['academic_term__name'], row['academic_term__name']),
                'average_score': str(_decimal(average)),
                'subjects_passed': row['subjects_passed'] or 0,
                'subjects_offered': row['subjects_offered'] or 0,
                'failed_subject_count': failed_count,
                'incomplete_subject_count': incomplete_count,
                'missing_subject_count': missing_count,
                'support_reasons': reasons,
            })
    support_candidates.sort(
        key=lambda row: (
            -(row['incomplete_subject_count'] + row['missing_subject_count']),
            -row['failed_subject_count'],
            Decimal(row['average_score']),
            row['student_name'].lower(),
        )
    )
    support_total_count = len(support_candidates)

    # Teacher-subject outcomes are joined to active subject-teacher assignments.
    # They describe results in the assigned scope; they should not be interpreted
    # as a causal or standalone teacher-effectiveness score.
    filtered_arm_name = (
        ClassArm.objects.filter(pk=class_arm_id).values_list('name', flat=True).first()
        if class_arm_id else None
    )
    assignment_qs = TeacherAssignment.objects.filter(
        academic_session=target_session,
        assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
        subject__isnull=False,
    ).select_related('staff__user', 'class_obj', 'class_arm', 'subject')
    if class_id:
        assignment_qs = assignment_qs.filter(class_obj_id=class_id)
    if class_arm_id:
        assignment_qs = assignment_qs.filter(Q(class_arm__isnull=True) | Q(class_arm_id=class_arm_id))

    teacher_group_rows = computed_results.values(
        'student_enrollment__class_obj_id',
        'student_enrollment__class_arm_id',
        'subject_id',
    ).annotate(
        total_entries=Count('id'),
        complete_entries=Count('id', filter=Q(is_incomplete=False)),
        incomplete_entries=Count('id', filter=Q(is_incomplete=True)),
        score_sum=Sum('total_score', filter=Q(is_incomplete=False)),
        passed_count=Count('id', filter=Q(is_incomplete=False) & result_pass),
    )
    teacher_metrics_by_scope = defaultdict(list)
    for row in teacher_group_rows:
        key = (row['student_enrollment__class_obj_id'], row['subject_id'])
        teacher_metrics_by_scope[key].append((row['student_enrollment__class_arm_id'], row))

    teacher_performance = []
    for assignment in assignment_qs:
        candidates = teacher_metrics_by_scope.get((assignment.class_obj_id, assignment.subject_id), [])
        matching = [
            metrics for assigned_arm_id, metrics in candidates
            if not assignment.class_arm_id or assigned_arm_id == assignment.class_arm_id
        ]

        total_entries = sum(row['total_entries'] or 0 for row in matching)
        complete_entries = sum(row['complete_entries'] or 0 for row in matching)
        incomplete_entries = sum(row['incomplete_entries'] or 0 for row in matching)
        passed_count = sum(row['passed_count'] or 0 for row in matching)
        score_sum = sum((row['score_sum'] or Decimal('0.00') for row in matching), Decimal('0.00'))
        mean_score = _decimal(score_sum / Decimal(complete_entries)) if complete_entries else Decimal('0.00')
        pass_rate = _percentage(passed_count, complete_entries)
        staff_name = f'{assignment.staff.first_name} {assignment.staff.last_name}'.strip()
        teacher_performance.append({
            'assignment_id': str(assignment.id),
            'staff_id': assignment.staff.user.login_id if assignment.staff.user_id else '',
            'teacher_name': staff_name,
            'class_id': str(assignment.class_obj_id),
            'class_name': assignment.class_obj.name,
            'class_arm_id': str(assignment.class_arm_id) if assignment.class_arm_id else None,
            'class_arm_name': assignment.class_arm.name if assignment.class_arm_id else (filtered_arm_name or 'All arms'),
            'subject_id': str(assignment.subject_id),
            'subject_name': assignment.subject.name,
            'subject_code': assignment.subject.code,
            'entries_count': total_entries,
            'complete_entries': complete_entries,
            'incomplete_entries': incomplete_entries,
            'mean_score': str(mean_score),
            'passed_count': passed_count,
            'pass_rate_percentage': str(pass_rate),
        })

    return {
        'academic_context': {
            'session': {'id': str(target_session.id), 'name': target_session.name},
            'term': {
                'id': str(target_term.id),
                'name': target_term.name,
                'display_name': target_term.get_name_display(),
            } if target_term else None,
            'all_terms': target_term is None,
            'filtered_class_id': str(class_id) if class_id else None,
            'filtered_class_arm_id': str(class_arm_id) if class_arm_id else None,
        },
        'workflow_pipeline': {
            'total_summaries': workflow['total_summaries'] or 0,
            'draft': workflow['draft'] or 0,
            'scores_submitted': workflow['scores_submitted'] or 0,
            'under_review': workflow['under_review'] or 0,
            'approved': workflow['approved'] or 0,
            'published': workflow['published'] or 0,
            'locked': workflow['locked'] or 0,
        },
        'overall_performance': {
            'total_evaluated_records': overall_count,
            'incomplete_student_records': incomplete_summary_count,
            'mean_average': str(_decimal(overall['mean_average'])),
            'mean_gpa': str(_decimal(overall['mean_gpa'])),
            'highest_average': str(_decimal(overall['highest'])),
            'lowest_average': str(_decimal(overall['lowest'])),
            'students_passing_overall': overall['passed'] or 0,
            'overall_pass_rate_percentage': str(_percentage(overall['passed'] or 0, overall_count)),
        },
        'pass_mark_by_education_level': [
            {
                'education_level': level,
                'education_level_display': label,
                'pass_mark': str(pass_marks.get(level, DEFAULT_PASS_MARK)),
            }
            for level, label in Class.EducationLevel.choices
        ],
        'class_performance_comparison': class_performance,
        'arm_performance_comparison': arm_performance,
        'term_performance_trend': term_trend,
        'grade_distribution': grade_distribution,
        'subject_performance_summary': subject_performance,
        'students_needing_support': support_candidates[:100],
        'students_needing_support_count': support_total_count,
        'teacher_subject_performance': teacher_performance,
        'methodology_notes': [
            'Pass rates use the administrator-configured pass mark for each education level in the selected academic session; 40% is used only where no configuration exists.',
            'Incomplete subject results are excluded from grade and subject-score averages.',
            'Term trends always include all computed terms in the selected academic session, even when a single term is selected for the headline KPIs.',
            'Students needing support are flagged for a below-threshold average, one or more subjects below the configured pass mark, incomplete subject results, or missing subject-result records.',
            'Teacher-subject figures describe student outcomes within assigned teaching scopes; they are not a standalone measure of teacher effectiveness.',
        ],
    }
