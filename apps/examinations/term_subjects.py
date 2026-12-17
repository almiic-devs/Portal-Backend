"""Term-scoped eligibility for controlled, class-specific curriculum releases.

Importing offerings alone must never switch a live class to a partially
migrated curriculum. A durable release or an explicit development-only pilot
selects the term pathway. Once selected, never fall back to session rows.
"""
from django.conf import settings

from apps.academics.models import (
    AcademicTerm, Class, TermCurriculumRelease, TermSubjectOffering, TermStudentRegistration, TermStudentSubject,
)
from apps.students.models import StudentEnrollment

ACTIVE_ENROLLMENT_STATUSES = (
    StudentEnrollment.EnrollmentStatus.ENROLLED,
    StudentEnrollment.EnrollmentStatus.REPEATING,
)


def term_curriculum_is_active(academic_term, class_obj):
    scope = f'{academic_term.pk}:{class_obj.pk}'
    if settings.DEBUG and scope in getattr(settings, 'TERM_SUBJECT_SCORE_ENTRY_SCOPES', ()):
        return True
    return TermCurriculumRelease.objects.filter(
        academic_term_id=academic_term.pk, class_obj_id=class_obj.pk,
    ).exists()


def get_term_offering(academic_term, class_obj, subject):
    return TermSubjectOffering.objects.filter(
        academic_term=academic_term,
        class_obj=class_obj,
        subject=subject,
        is_active=True,
        subject__is_active=True,
    ).first()


def term_offering_available_for_track(class_obj, offering, track):
    # Match the existing junior-secondary class-wide curriculum; senior
    # secondary uses the independent registration's track snapshot.
    if class_obj.education_level == Class.EducationLevel.JUNIOR_SECONDARY:
        return True
    return not offering.available_tracks or track in offering.available_tracks


def _active_enrollments(academic_term, class_obj, enrollment_ids=None):
    qs = StudentEnrollment.objects.filter(
        academic_session_id=academic_term.session_id,
        class_obj=class_obj,
        status__in=ACTIVE_ENROLLMENT_STATUSES,
    )
    if enrollment_ids is not None:
        qs = qs.filter(pk__in=enrollment_ids)
    return qs


def _offering_matches_scope(academic_term, class_obj, offering):
    return (
        offering is not None
        and offering.academic_term_id == academic_term.pk
        and offering.class_obj_id == class_obj.pk
        and offering.is_active
    )


def get_confirmed_term_subject_enrollment_ids(
    academic_term, class_obj, offering, enrollment_ids=None,
):
    if not _offering_matches_scope(academic_term, class_obj, offering):
        return set()
    selections = TermStudentSubject.objects.filter(
        offering=offering,
        offering__is_active=True,
        offering__subject__is_active=True,
        registration__academic_term=academic_term,
        registration__status=TermStudentRegistration.Status.CONFIRMED,
        registration__student_enrollment__in=_active_enrollments(
            academic_term, class_obj, enrollment_ids,
        ),
    ).values_list('registration__student_enrollment_id', 'registration__academic_track')
    return {
        enrollment_id for enrollment_id, track in selections
        if term_offering_available_for_track(class_obj, offering, track)
    }


def get_unconfirmed_term_subject_enrollment_ids(
    academic_term, class_obj, offering, enrollment_ids=None,
):
    """Count available-track students who still need registration/review.

    Include missing registrations and drafts without a selection, just as the
    session score sheet counts unconfirmed students before elective selection.
    """
    if not _offering_matches_scope(academic_term, class_obj, offering):
        return set()
    enrollments = _active_enrollments(academic_term, class_obj, enrollment_ids)
    registration_by_enrollment = {
        enrollment_id: (status, track)
        for enrollment_id, status, track in TermStudentRegistration.objects.filter(
            academic_term=academic_term,
            student_enrollment__in=enrollments,
        ).values_list('student_enrollment_id', 'status', 'academic_track')
    }
    pending = set()
    for enrollment_id, enrollment_track in enrollments.values_list('pk', 'academic_track'):
        status, track = registration_by_enrollment.get(enrollment_id, (None, enrollment_track))
        if status != TermStudentRegistration.Status.CONFIRMED and term_offering_available_for_track(
            class_obj, offering, track,
        ):
            pending.add(enrollment_id)
    return pending


def get_confirmed_term_subject_rows(academic_term, class_obj, enrollment_ids=None):
    """Return active, assessed term offerings selected by confirmed registrations.

    Each row is a TermStudentSubject with registration, enrollment, offering and
    subject preloaded. This is the canonical source for term-based computation
    and result-workflow reconciliation.
    """
    return list(
        TermStudentSubject.objects.filter(
            registration__academic_term=academic_term,
            registration__status=TermStudentRegistration.Status.CONFIRMED,
            registration__student_enrollment__in=_active_enrollments(
                academic_term, class_obj, enrollment_ids,
            ),
            offering__academic_term=academic_term,
            offering__class_obj=class_obj,
            offering__is_active=True,
            offering__is_assessed=True,
            offering__subject__is_active=True,
        ).select_related(
            'registration__student_enrollment',
            'offering__subject',
        ).order_by(
            'offering__display_order', 'offering__subject__name',
            'registration__student_enrollment_id',
        )
    )


def get_confirmed_term_registration_enrollment_ids(academic_term, class_obj, enrollment_ids=None):
    """Return active enrollments with a confirmed registration for this term."""
    return set(
        TermStudentRegistration.objects.filter(
            academic_term=academic_term,
            status=TermStudentRegistration.Status.CONFIRMED,
            student_enrollment__in=_active_enrollments(
                academic_term, class_obj, enrollment_ids,
            ),
        ).values_list('student_enrollment_id', flat=True)
    )



def unavailable_score_entry_terms(assignments):
    """Map each teacher assignment to its unavailable released/pilot term UUIDs.

    No restrictions are added to the legacy endpoint outside a released
    scope or explicit DEBUG pilot. The assignment itself is never removed: it may still be
    valid for another term of the same session. Queries are batched across
    the teacher's own assignments, not executed once per assignment/term.
    """
    assignments = list(assignments)
    unavailable = {assignment.pk: [] for assignment in assignments}
    if not assignments:
        return unavailable
    session_ids = {assignment.academic_session_id for assignment in assignments}
    releases = set(TermCurriculumRelease.objects.filter(
        academic_term__session_id__in=session_ids,
        class_obj_id__in={assignment.class_obj_id for assignment in assignments},
    ).values_list('academic_term_id', 'class_obj_id'))
    dev_scopes = set(getattr(settings, 'TERM_SUBJECT_SCORE_ENTRY_SCOPES', ())) if settings.DEBUG else set()
    if not releases and not dev_scopes:
        return unavailable

    terms_by_session = {}
    for term in AcademicTerm.objects.filter(
        session_id__in=session_ids,
    ).order_by('start_date', 'pk'):
        terms_by_session.setdefault(term.session_id, []).append(term)

    candidates = {
        assignment.pk: [
            term for term in terms_by_session.get(assignment.academic_session_id, [])
            if (term.pk, assignment.class_obj_id) in releases
            or f'{term.pk}:{assignment.class_obj_id}' in dev_scopes
        ]
        for assignment in assignments
    }
    term_ids = {term.pk for terms in candidates.values() for term in terms}
    assessed = set(TermSubjectOffering.objects.filter(
        academic_term_id__in=term_ids,
        class_obj_id__in={assignment.class_obj_id for assignment in assignments},
        subject_id__in={assignment.subject_id for assignment in assignments},
        is_active=True, is_assessed=True, subject__is_active=True,
    ).values_list('academic_term_id', 'class_obj_id', 'subject_id'))
    for assignment in assignments:
        unavailable[assignment.pk] = [
            str(term.pk) for term in candidates[assignment.pk]
            if (term.pk, assignment.class_obj_id, assignment.subject_id) not in assessed
        ]
    return unavailable
