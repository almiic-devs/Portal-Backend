"""Read-only archived gradebook scoping from actual score/result evidence."""
from collections import defaultdict

from django.db.models import Q
from django.utils import timezone

from .models import StudentResult, StudentScore


def historical_gradebook_terms(assignments):
    """Batch exact teacher assignment scopes; never grant a broader assignment."""
    assignments = list(assignments)
    result = {a.pk: [] for a in assignments}
    if not assignments:
        return result
    scope = Q(pk__in=[])
    for a in assignments:
        clause = Q(student_enrollment__academic_session_id=a.academic_session_id,
                   student_enrollment__class_obj_id=a.class_obj_id, subject_id=a.subject_id)
        if a.class_arm_id:
            clause &= Q(student_enrollment__class_arm_id=a.class_arm_id)
        scope |= clause
    rows = set()
    for model in (StudentScore, StudentResult):
        rows.update(model.objects.filter(
            scope, academic_term__end_date__lt=timezone.localdate(), academic_term__is_current=False,
        ).order_by().values_list(
            'student_enrollment__academic_session_id', 'student_enrollment__class_obj_id',
            'student_enrollment__class_arm_id', 'subject_id', 'academic_term_id',
            'academic_term__session_id',
        ).distinct())
    terms = defaultdict(set)
    for session, cls, arm, subject, term, term_session in rows:
        if session != term_session:
            continue
        terms[(session, cls, arm, subject)].add(str(term))
        terms[(session, cls, None, subject)].add(str(term))
    for a in assignments:
        result[a.pk] = sorted(terms[(a.academic_session_id, a.class_obj_id, a.class_arm_id, a.subject_id)])
    return result
