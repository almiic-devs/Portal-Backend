"""Additive, session-scoped repair of inherited compulsory subscriptions."""
from collections import defaultdict

from django.db import transaction
from django.utils import timezone

from .models import ClassSubject


@transaction.atomic
def reconcile_compulsory_registrations(class_obj, academic_session, *, dry_run=False):
    """Fill missing required registrations without editing scores or electives.

    Junior Secondary enrollments use GENERAL regardless of stale stored
    track values; Senior Secondary retains SCIENCE, ARTS, COMMERCIAL and
    GENERAL track-specific rules. Automatic approval is only for curricula
    with no elective
    decisions and enough compulsory subjects to satisfy the session minimum.
    """
    from apps.students.models import StudentEnrollment, StudentEnrollmentSubject

    enrollments = list(StudentEnrollment.objects.filter(
        academic_session=academic_session,
        class_obj=class_obj,
        status__in=[
            StudentEnrollment.EnrollmentStatus.ENROLLED,
            StudentEnrollment.EnrollmentStatus.REPEATING,
        ],
    ).select_for_update().order_by('pk'))
    links = list(ClassSubject.objects.filter(
        academic_session=academic_session,
        class_obj=class_obj,
        is_active=True,
        subject__is_active=True,
    ))
    # Junior Secondary has one curriculum: GENERAL. Some legacy or promoted
    # enrollment rows may still carry a senior-school track value, so never
    # let that stale value prevent a JSS student from inheriting a JSS
    # compulsory subject. Senior Secondary remains track-specific.
    is_junior = class_obj.education_level == class_obj.EducationLevel.JUNIOR_SECONDARY
    effective_tracks = {
        row.pk: ('GENERAL' if is_junior else row.academic_track)
        for row in enrollments
    }

    links_by_track = {}
    for track in set(effective_tracks.values()):
        available = [link for link in links if link.is_available_for_track(track)]
        required = [link for link in available if link.is_required_for_track(track)]
        required_ids = {link.pk for link in required}
        fully_compulsory = (
            bool(required_ids)
            and len(required) == len(available)
            and not any(link.choice_group for link in available)
            and len(required) >= class_obj.get_minimum_subject_count(track, academic_session)
        )
        links_by_track[track] = (required_ids, fully_compulsory)

    existing_by_enrollment = defaultdict(set)
    for enrollment_id, link_id in StudentEnrollmentSubject.objects.filter(
        student_enrollment_id__in=[row.pk for row in enrollments],
    ).values_list('student_enrollment_id', 'class_subject_id'):
        existing_by_enrollment[enrollment_id].add(link_id)

    missing = []
    auto_confirm = []
    pending = 0
    track_counts = defaultdict(int)
    for row in enrollments:
        effective_track = effective_tracks[row.pk]
        track_counts[effective_track] += 1
        required_ids, fully_compulsory = links_by_track[effective_track]
        current_ids = existing_by_enrollment[row.pk]
        missing_ids = required_ids - current_ids
        missing.extend(
            StudentEnrollmentSubject(student_enrollment_id=row.pk, class_subject_id=link_id)
            for link_id in missing_ids
        )

        if row.subjects_submitted and row.subjects_confirmed:
            continue
        # Do not automatically approve a student whose existing selections
        # contain any extra (possibly historical or ineligible) registration.
        if fully_compulsory and (current_ids | missing_ids) == required_ids:
            auto_confirm.append(row)
        else:
            pending += 1

    if not dry_run:
        StudentEnrollmentSubject.objects.bulk_create(
            missing, ignore_conflicts=True, batch_size=500,
        )
        if auto_confirm:
            now = timezone.now()
            for row in auto_confirm:
                row.subjects_submitted = True
                row.subjects_confirmed = True
                row.subjects_submitted_at = row.subjects_submitted_at or now
                row.updated_at = now
            StudentEnrollment.objects.bulk_update(
                auto_confirm,
                ['subjects_submitted', 'subjects_confirmed', 'subjects_submitted_at', 'updated_at'],
                batch_size=500,
            )
        if missing or auto_confirm:
            from apps.dashboard.cache import bump_dashboard_cache_version
            transaction.on_commit(bump_dashboard_cache_version, robust=True)

    return {
        'enrollments_checked': len(enrollments),
        'registrations_to_add' if dry_run else 'registrations_added': len(missing),
        'registrations_to_confirm' if dry_run else 'registrations_auto_confirmed': len(auto_confirm),
        'pending_review': pending,
        'enrollments_by_track': dict(track_counts),
    }
