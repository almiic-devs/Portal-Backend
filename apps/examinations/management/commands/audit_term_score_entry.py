"""Read-only comparison of the current First Term and session score rosters."""
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from apps.academics.models import (
    AcademicSession, AcademicTerm, ClassSubject, Class,
    TermSubjectOffering, TermStudentRegistration, TermStudentSubject,
)
from apps.examinations.models import StudentScore
from apps.examinations.services import get_applicable_components
from apps.examinations.term_subjects import (
    ACTIVE_ENROLLMENT_STATUSES, term_offering_available_for_track,
)
from apps.students.models import StudentEnrollment, StudentEnrollmentSubject


class Command(BaseCommand):
    help = 'Compare legacy and term score-entry eligibility. No data is modified.'

    def add_arguments(self, parser):
        parser.add_argument('--term', help='Term UUID; defaults to the current session First Term.')
        parser.add_argument('--class-id', help='Optional class UUID.')

    def handle(self, *args, **options):
        if options['term']:
            term = AcademicTerm.objects.filter(pk=options['term']).select_related('session').first()
        else:
            session = AcademicSession.objects.filter(is_current=True).first()
            term = AcademicTerm.objects.filter(
                session=session, name=AcademicTerm.TermChoices.FIRST,
            ).select_related('session').first() if session else None
        if term is None:
            raise CommandError('No academic term found. Pass --term with a valid term UUID.')

        classes = Class.objects.filter(is_active=True).filter(
            Q(class_subjects__academic_session=term.session, class_subjects__is_active=True)
            | Q(term_subject_offerings__academic_term=term, term_subject_offerings__is_active=True)
            | Q(pk__in=StudentEnrollment.objects.filter(
                academic_session=term.session, status__in=ACTIVE_ENROLLMENT_STATUSES,
            ).values('class_obj_id'))
            | Q(pk__in=StudentScore.objects.filter(
                academic_term=term,
            ).values('student_enrollment__class_obj_id'))
        ).distinct()
        if options['class_id']:
            classes = classes.filter(pk=options['class_id'])
        if not classes.exists():
            raise CommandError('No applicable classes found for the selected term.')

        self.stdout.write(f'READ ONLY — {term.session.name}, {term.get_name_display()}')
        all_ready = True
        for class_obj in classes.order_by('display_order', 'name'):
            counts = self.audit_class(term, class_obj)
            ready = not any(counts[key] for key in (
                'missing_offerings', 'extra_offerings', 'missing_registrations',
                'confirmation_mismatches', 'missing_assessed_offerings', 'missing_legacy_pairs',
                'extra_term_pairs', 'saved_score_rows_not_eligible',
            ))
            all_ready &= ready
            self.stdout.write(f'{class_obj.name}: {"MATCH" if ready else "REVIEW REQUIRED"} {counts}')
            if ready:
                self.stdout.write(f'  Local pilot scope: {term.pk}:{class_obj.pk}')
        if all_ready:
            self.stdout.write(self.style.SUCCESS('All scanned score-entry rosters match. Production remains session-based.'))
        else:
            self.stdout.write(self.style.WARNING(
                'Review differences before enabling a local pilot. Existing scores have not been modified.'
            ))

    @staticmethod
    def audit_class(term, class_obj):
        legacy = {o.pk: o for o in ClassSubject.objects.filter(
            academic_session=term.session, class_obj=class_obj,
            is_active=True, subject__is_active=True,
        ).select_related('class_obj')}
        offerings = {o.pk: o for o in TermSubjectOffering.objects.filter(
            academic_term=term, class_obj=class_obj,
            is_active=True, subject__is_active=True,
        )}
        enrollments = {e.pk: e for e in StudentEnrollment.objects.filter(
            academic_session=term.session, class_obj=class_obj,
            status__in=ACTIVE_ENROLLMENT_STATUSES,
        )}
        registrations = {r.pk: r for r in TermStudentRegistration.objects.filter(
            academic_term=term, student_enrollment_id__in=enrollments,
        )}
        confirmed_term_enrollments = {
            row.student_enrollment_id for row in registrations.values()
            if row.status == TermStudentRegistration.Status.CONFIRMED
        }
        confirmed_legacy_enrollments = {
            row.pk for row in enrollments.values()
            if row.subjects_submitted and row.subjects_confirmed
        }
        legacy_subjects = {row.subject_id for row in legacy.values()}
        term_subjects = {row.subject_id for row in offerings.values()}
        assessed_subjects = {row.subject_id for row in offerings.values() if row.is_assessed}
        has_components = get_applicable_components(term.session, term, class_obj).exists()
        legacy_pairs = set()
        if has_components:
            for enrollment_id, link_id in StudentEnrollmentSubject.objects.filter(
                student_enrollment_id__in=enrollments, class_subject_id__in=legacy,
            ).values_list('student_enrollment_id', 'class_subject_id'):
                enrollment, link = enrollments[enrollment_id], legacy[link_id]
                if (enrollment.subjects_submitted and enrollment.subjects_confirmed
                        and link.is_available_for_track(enrollment.academic_track)):
                    legacy_pairs.add((enrollment_id, link.subject_id))
        term_pairs = set()
        if has_components:
            for registration_id, offering_id in TermStudentSubject.objects.filter(
                registration_id__in=registrations, offering_id__in=offerings,
            ).values_list('registration_id', 'offering_id'):
                registration, offering = registrations[registration_id], offerings[offering_id]
                if (registration.status == TermStudentRegistration.Status.CONFIRMED
                        and offering.is_assessed
                        and term_offering_available_for_track(class_obj, offering, registration.academic_track)):
                    term_pairs.add((registration.student_enrollment_id, offering.subject_id))
        saved_pairs = list(StudentScore.objects.filter(
            academic_term=term, student_enrollment__class_obj=class_obj,
            student_enrollment_id__in=enrollments,
        ).values_list('student_enrollment_id', 'subject_id'))
        return {
            'active_enrollments': len(enrollments),
            'legacy_offerings': len(legacy),
            'term_offerings': len(offerings),
            'missing_offerings': len(legacy_subjects - term_subjects),
            'extra_offerings': len(term_subjects - legacy_subjects),
            'confirmation_mismatches': len(confirmed_legacy_enrollments ^ confirmed_term_enrollments),
            'missing_registrations': len(set(enrollments) - {
                row.student_enrollment_id for row in registrations.values()
            }),
            'missing_assessed_offerings': len(legacy_subjects - assessed_subjects) if has_components else 0,
            'legacy_eligible_student_subjects': len(legacy_pairs),
            'term_eligible_student_subjects': len(term_pairs),
            'missing_legacy_pairs': len(legacy_pairs - term_pairs),
            'extra_term_pairs': len(term_pairs - legacy_pairs),
            'saved_score_rows': len(saved_pairs),
            'saved_score_rows_not_eligible': sum(pair not in term_pairs for pair in saved_pairs),
        }
