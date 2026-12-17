"""Read-only preflight for one academic term, including different curricula.

This does not activate the pilot, create registrations, reconcile scores, or
authorize deployment. For a migrated historical term, run the separate
audit_term_score_entry command as well to compare legacy/term roster parity.
"""
import json
from collections import defaultdict
from decimal import Decimal
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from apps.academics.models import (
    AcademicTerm, Class, TermStudentRegistration, TermStudentSubject, TermSubjectOffering,
)
from apps.examinations.models import (
    ResultWorkflowStatus, ScoreCorrectionRequest, StudentResult, StudentScore, StudentTermSummary,
)
from apps.examinations.services import get_applicable_components
from apps.examinations.term_subjects import (
    ACTIVE_ENROLLMENT_STATUSES, term_curriculum_is_active, term_offering_available_for_track,
)
from apps.staff.models import TeacherAssignment
from apps.students.models import StudentEnrollment


class Command(BaseCommand):
    help = 'Read-only preflight of term rosters, score/result integrity, and assignment coverage.'

    def add_arguments(self, parser):
        parser.add_argument('--term', required=True, type=UUID, help='Exact academic term UUID')
        parser.add_argument('--class-id', type=UUID, help='Optional exact class UUID')

    def handle(self, *args, **options):
        term = AcademicTerm.objects.filter(pk=options['term']).select_related('session').first()
        if term is None:
            raise CommandError('Academic term not found.')
        if options.get('class_id'):
            classes = Class.objects.filter(pk=options['class_id'])
        else:
            # Include historical records even where the class or enrollment is
            # now inactive; never silently omit stored teacher scores.
            classes = Class.objects.filter(
                Q(pk__in=StudentEnrollment.objects.filter(
                    academic_session=term.session, status__in=ACTIVE_ENROLLMENT_STATUSES,
                ).values('class_obj_id'))
                | Q(pk__in=TermSubjectOffering.objects.filter(academic_term=term).values('class_obj_id'))
                | Q(pk__in=StudentScore.objects.filter(academic_term=term).values('student_enrollment__class_obj_id'))
                | Q(pk__in=StudentResult.objects.filter(academic_term=term).values('student_enrollment__class_obj_id'))
                | Q(pk__in=StudentTermSummary.objects.filter(academic_term=term).values('student_enrollment__class_obj_id'))
            )
        if not classes.exists():
            raise CommandError('No applicable classes found.')
        self.stdout.write(f'READ ONLY — {term.session.name} {term.get_name_display()} ({term.pk})')
        passed = reviewed = 0
        for class_obj in classes.order_by('display_order', 'name'):
            counts, blockers = self.audit_class(term, class_obj)
            if blockers:
                reviewed += 1
                state = 'REVIEW REQUIRED'
            else:
                passed += 1
                state = 'PREFLIGHT MATCH'
            self.stdout.write(json.dumps({
                'class': class_obj.name, 'class_id': str(class_obj.pk),
                'status': state, 'counts': counts, 'review': blockers,
            }, sort_keys=True))
        self.stdout.write(
            f'{passed} class(es) passed these checks; {reviewed} require review. '
            'No records changed. This report is NOT production activation approval.'
        )

    @staticmethod
    def audit_class(term, class_obj):
        all_enrollments = StudentEnrollment.objects.filter(
            academic_session=term.session, class_obj=class_obj,
        )
        enrollments = {
            enrollment.pk: enrollment
            for enrollment in all_enrollments.filter(status__in=ACTIVE_ENROLLMENT_STATUSES)
        }
        registrations = {
            row.student_enrollment_id: row
            for row in TermStudentRegistration.objects.filter(
                academic_term=term, student_enrollment_id__in=enrollments,
            )
        }
        confirmed = {
            enrollment_id for enrollment_id, row in registrations.items()
            if row.status == TermStudentRegistration.Status.CONFIRMED
        }
        offerings = {
            row.pk: row for row in TermSubjectOffering.objects.filter(
                academic_term=term, class_obj=class_obj,
                is_active=True, subject__is_active=True,
            )
        }
        assessed = {row.subject_id for row in offerings.values() if row.is_assessed}
        eligible_pairs = set()
        selected_by_enrollment = defaultdict(set)
        invalid_selections = 0
        for row in TermStudentSubject.objects.filter(
            registration__academic_term=term,
            registration__student_enrollment_id__in=enrollments,
        ).select_related('registration'):
            enrollment_id = row.registration.student_enrollment_id
            offering = offerings.get(row.offering_id)
            if offering is None or not term_offering_available_for_track(
                class_obj, offering, row.registration.academic_track,
            ):
                invalid_selections += 1
                continue
            selected_by_enrollment[enrollment_id].add(offering.pk)
            if enrollment_id in confirmed and offering.is_assessed:
                eligible_pairs.add((enrollment_id, offering.subject_id))

        no_assessed = confirmed - {enrollment_id for enrollment_id, _ in eligible_pairs}
        # The registration track is an intentional snapshot; differences
        # are reported, not overwritten with today's enrollment value.
        track_differences = sum(
            row.academic_track != (
                'GENERAL' if class_obj.education_level == Class.EducationLevel.JUNIOR_SECONDARY
                else enrollments[enrollment_id].academic_track
            )
            for enrollment_id, row in registrations.items()
        )
        missing_required = 0
        for enrollment_id in confirmed:
            track = registrations[enrollment_id].academic_track
            for offering in offerings.values():
                if not term_offering_available_for_track(class_obj, offering, track):
                    continue
                required = offering.is_compulsory or (
                    ('GENERAL' if class_obj.education_level == Class.EducationLevel.JUNIOR_SECONDARY else track)
                    in (offering.required_for_tracks or [])
                )
                if required and offering.pk not in selected_by_enrollment[enrollment_id]:
                    missing_required += 1

        components = list(get_applicable_components(term.session, term, class_obj))
        component_ids = {row.pk for row in components}
        total_weight = sum((row.weight_percentage for row in components), Decimal('0.00'))
        assignments = set(TeacherAssignment.objects.filter(
            academic_session=term.session, class_obj=class_obj,
            subject_id__in=assessed,
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
            is_active=True, staff__user__is_active=True, class_obj__is_active=True,
            subject__is_active=True,
        ).filter(Q(class_arm__isnull=True) | Q(class_arm__is_active=True))
            .values_list('subject_id', 'class_arm_id'))
        uncovered = sum(
            (subject_id, None) not in assignments
            and (subject_id, enrollments[enrollment_id].class_arm_id) not in assignments
            for enrollment_id, subject_id in eligible_pairs
        )

        score_scope = {'academic_term': term, 'student_enrollment__class_obj': class_obj}
        scores = list(StudentScore.objects.filter(**score_scope).values_list(
            'student_enrollment_id', 'subject_id', 'assessment_component_id',
        ))
        historical_scores = sum(enrollment_id not in enrollments for enrollment_id, _, _ in scores)
        inconsistent_scores = sum(
            enrollment_id in enrollments and (enrollment_id, subject_id) not in eligible_pairs
            for enrollment_id, subject_id, _ in scores
        )
        bad_components = sum(
            enrollment_id in enrollments and component_id not in component_ids
            for enrollment_id, _, component_id in scores
        )
        results = list(StudentResult.objects.filter(**score_scope).values_list(
            'student_enrollment_id', 'subject_id', 'status',
        ))
        summaries = list(StudentTermSummary.objects.filter(**score_scope).values_list(
            'student_enrollment_id', 'subjects_offered', 'status',
        ))
        issued = {ResultWorkflowStatus.PUBLISHED, ResultWorkflowStatus.LOCKED}
        result_pairs = {(e, s) for e, s, _ in results if e in enrollments}
        expected_by_enrollment = defaultdict(int)
        for enrollment_id, _ in eligible_pairs:
            expected_by_enrollment[enrollment_id] += 1
        counts = {
            'pilot_enabled': term_curriculum_is_active(term, class_obj),
            'active_enrollments': len(enrollments),
            'enrolled_after_term_end': sum(row.enrollment_date > term.end_date for row in enrollments.values()),
            'active_term_offerings': len(offerings),
            'assessed_offerings': len(assessed),
            'missing_registrations': len(set(enrollments) - set(registrations)),
            'pending_registrations': len(set(registrations) - confirmed),
            'confirmed_registrations': len(confirmed),
            'registration_track_differences': track_differences,
            'invalid_subject_selections': invalid_selections,
            'missing_required_subjects': missing_required,
            'confirmed_without_assessed_subjects': len(no_assessed),
            'eligible_student_subject_pairs': len(eligible_pairs),
            'pairs_without_teacher_assignment': uncovered,
            'active_component_weight_total': str(total_weight),
            'saved_score_rows': len(scores),
            'saved_scores_outside_active_roster': historical_scores,
            'active_scores_outside_term_subjects': inconsistent_scores,
            'active_scores_with_nonapplicable_component': bad_components,
            'pending_score_corrections': ScoreCorrectionRequest.objects.filter(
                student_score__academic_term=term,
                student_score__student_enrollment__class_obj=class_obj,
                status=ScoreCorrectionRequest.Status.PENDING,
            ).count(),
            'computed_subject_results': len(results),
            'published_or_locked_subject_results': sum(s in issued for _, _, s in results),
            'published_or_locked_summaries': sum(s in issued for _, _, s in summaries),
            'active_results_outside_term_subjects': len(result_pairs - eligible_pairs),
            'missing_computed_subjects': len(eligible_pairs - result_pairs) if results or summaries else 0,
            'active_summary_subject_count_mismatches': sum(
                e in enrollments and n != expected_by_enrollment[e] for e, n, _ in summaries
            ),
            'missing_active_summaries': len(set(enrollments) - {
                e for e, _, _ in summaries
            }) if results or summaries else 0,
        }
        keys = (
            'enrolled_after_term_end', 'missing_registrations', 'pending_registrations',
            'invalid_subject_selections', 'missing_required_subjects', 'confirmed_without_assessed_subjects',
            'pairs_without_teacher_assignment', 'saved_scores_outside_active_roster',
            'active_scores_outside_term_subjects', 'active_scores_with_nonapplicable_component',
            'pending_score_corrections', 'active_results_outside_term_subjects',
            'missing_computed_subjects', 'active_summary_subject_count_mismatches', 'missing_active_summaries',
        )
        blockers = [key for key in keys if counts[key]]
        if not class_obj.is_active:
            blockers.append('inactive_class')
        if not enrollments:
            blockers.append('no_active_enrollments')
        if not assessed:
            blockers.append('no_assessed_offerings')
        if not components or total_weight != Decimal('100.00'):
            blockers.append('invalid_assessment_component_weight_total')
        # A changed snapshot is not automatically invalid, but must be
        # reviewed before activation to avoid migrating a changed track.
        if track_differences:
            blockers.append('registration_track_differences')
        return counts, blockers
