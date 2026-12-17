"""Safely copy current session subject offerings and student selections into First Term.

Dry-run by default. --apply writes only new TermSubjectOffering,
TermStudentRegistration and TermStudentSubject rows. It never edits legacy
registrations, scores, results, assessment components or teacher assignments.
Existing term records are skipped, making reruns non-destructive.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.academics.models import (
    AcademicSession, AcademicTerm, ClassSubject, Class,
    TermSubjectOffering, TermStudentRegistration, TermStudentSubject,
    TermCurriculumRelease, TermRegistrationPreparation,
)
from apps.students.models import StudentEnrollment
from apps.examinations.models import AssessmentComponent


def _protected_scope(term, class_obj):
    return (
        TermCurriculumRelease.objects.filter(academic_term=term, class_obj=class_obj).exists()
        or (
            TermRegistrationPreparation.objects.filter(
                draft__academic_term=term, draft__class_obj=class_obj,
            ).exists()
            and TermSubjectOffering.objects.filter(academic_term=term, class_obj=class_obj).exists()
        )
    )


class Command(BaseCommand):
    help = "Dry-run or migrate current-session subject registrations into First Term."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Persist the migration; default is dry-run.")
        parser.add_argument("--session", help="AcademicSession UUID; defaults to the current session.")
        parser.add_argument("--class-id", help="Optional class UUID to limit the migration.")

    def handle(self, *args, **options):
        session_qs = AcademicSession.objects.all()
        session = (session_qs.filter(pk=options["session"]).first()
                   if options.get("session") else session_qs.filter(is_current=True).first())
        if not session:
            raise CommandError("No current academic session found. Set one as current or pass --session.")
        term = AcademicTerm.objects.filter(
            session=session, name=AcademicTerm.TermChoices.FIRST
        ).first()
        if not term:
            raise CommandError(f"{session.name} has no configured First Term.")

        classes = session.session_class_subjects.filter(is_active=True).values_list("class_obj_id", flat=True).distinct()
        class_qs = Class.objects.filter(pk__in=classes, is_active=True).order_by("display_order", "name")
        if options.get("class_id"):
            class_qs = class_qs.filter(pk=options["class_id"])
            if not class_qs.exists():
                raise CommandError("The supplied class ID has no active session subject offerings in this session.")

        # AssessmentComponent is class-scoped (or school-wide), not subject-scoped.
        # Match the live score-sheet resolver: class-specific active components take
        # precedence; otherwise use active school-wide components. If neither exists,
        # the term offering starts as not assessed. This preserves the current First
        # Term score-sheet eligibility without inventing subject-level settings.
        active_components = AssessmentComponent.objects.filter(
            academic_session=session, academic_term=term, is_active=True,
        )
        class_component_ids = set(
            active_components.filter(class_obj__isnull=False)
            .values_list("class_obj_id", flat=True).distinct()
        )
        has_schoolwide_assessment = active_components.filter(class_obj__isnull=True).exists()

        totals = {
            "session": session.name, "term": term.get_name_display(), "classes_scanned": 0,
            "offerings_to_create": 0, "enrollments_scanned": 0,
            "registrations_to_create": 0, "student_subjects_to_create": 0,
            "existing_term_registrations_skipped": 0, "classes_without_subjects": 0,
            "offerings_assessed": 0, "offerings_not_assessed": 0,
            "existing_registrations_subjects_to_add": 0,
            "protected_prepared_or_released_classes_skipped": 0,
        }
        class_plans = []
        registration_plans = []

        for class_obj in class_qs:
            if _protected_scope(term, class_obj):
                totals["protected_prepared_or_released_classes_skipped"] += 1
                continue
            links = list(ClassSubject.objects.filter(
                academic_session=session, class_obj=class_obj,
                is_active=True, subject__is_active=True,
            ).select_related("subject").order_by("display_order", "subject__name", "id"))
            if not links:
                totals["classes_without_subjects"] += 1
                continue
            totals["classes_scanned"] += 1
            class_has_assessment = (
                class_obj.pk in class_component_ids
                if class_obj.pk in class_component_ids
                else has_schoolwide_assessment
            )
            totals["offerings_assessed"] += len(links) if class_has_assessment else 0
            totals["offerings_not_assessed"] += 0 if class_has_assessment else len(links)

            offering_by_subject = {}
            for link in links:
                existing_offering = TermSubjectOffering.objects.filter(
                    academic_term=term, class_obj=class_obj, subject_id=link.subject_id
                ).first()
                if existing_offering is None:
                    totals["offerings_to_create"] += 1
                offering_by_subject[link.subject_id] = existing_offering

            # Keep offering creation independent of student-registration state.
            # This is essential for safely completing a partially applied migration.
            class_plans.append((class_obj, links, class_has_assessment, offering_by_subject))

            enrollments = StudentEnrollment.objects.filter(
                academic_session=session, class_obj=class_obj,
                status__in=[StudentEnrollment.EnrollmentStatus.ENROLLED,
                            StudentEnrollment.EnrollmentStatus.REPEATING],
            ).prefetch_related("subject_registrations__class_subject")
            for enrollment in enrollments:
                totals["enrollments_scanned"] += 1
                existing_registration = TermStudentRegistration.objects.filter(
                    academic_term=term, student_enrollment=enrollment
                ).first()
                if existing_registration:
                    totals["existing_term_registrations_skipped"] += 1
                else:
                    totals["registrations_to_create"] += 1

                track = ("GENERAL" if class_obj.education_level == Class.EducationLevel.JUNIOR_SECONDARY
                         else enrollment.academic_track)
                eligible_links = [
                    link for link in links
                    if link.is_available_for_track(track)
                ]
                eligible_subject_ids = {link.subject_id for link in eligible_links}
                legacy_subject_ids = {
                    row.class_subject.subject_id
                    for row in enrollment.subject_registrations.all()
                    if row.class_subject_id and row.class_subject.subject_id in eligible_subject_ids
                }
                selected_ids = set(legacy_subject_ids)
                selected_ids.update(
                    link.subject_id for link in eligible_links
                    if link.is_required_for_track(track)
                )

                existing_subject_ids = set()
                if existing_registration:
                    existing_subject_ids = set(existing_registration.subjects.values_list(
                        "offering__subject_id", flat=True
                    ))
                missing_subject_ids = selected_ids - existing_subject_ids
                totals["student_subjects_to_create"] += len(missing_subject_ids)
                if existing_registration:
                    totals["existing_registrations_subjects_to_add"] += len(missing_subject_ids)

                registration_plans.append((
                    class_obj, enrollment, track, selected_ids, existing_registration
                ))

        if options["apply"]:
            with transaction.atomic():
                # Do not let a historical import extend a Phase 2 prepared or
                # production-released term curriculum with session subjects.
                for class_id in sorted({c.pk for c, *_ in class_plans}):
                    locked_class = Class.objects.select_for_update().get(pk=class_id)
                    if _protected_scope(term, locked_class):
                        raise CommandError("A class curriculum was prepared or released during the migration. No records changed; rerun the dry run.")
                # First create every missing offering, even when every student
                # already has a term registration from an earlier partial apply.
                for class_obj, links, class_has_assessment, offering_by_subject in class_plans:
                    for link in links:
                        defaults = {
                            "is_assessed": class_has_assessment,
                            "is_compulsory": link.is_compulsory,
                            "available_tracks": ([] if class_obj.education_level == Class.EducationLevel.JUNIOR_SECONDARY else (link.available_tracks or [])),
                            "required_for_tracks": (['GENERAL'] if class_obj.education_level == Class.EducationLevel.JUNIOR_SECONDARY and link.is_required_for_track('GENERAL') else (link.required_for_tracks or [])),
                            "choice_group": link.choice_group or "",
                            "choice_group_min_select": link.choice_group_min_select,
                            "choice_group_max_select": link.choice_group_max_select,
                            "display_order": link.display_order,
                            "curriculum_revision": 1,
                            "is_active": True,
                        }
                        offering, _ = TermSubjectOffering.objects.get_or_create(
                            academic_term=term, class_obj=class_obj, subject=link.subject,
                            defaults=defaults,
                        )
                        offering_by_subject[link.subject_id] = offering

                # Then create missing registrations and add only missing subject
                # links. Existing registration status, confirmation and selections
                # are preserved; no existing row is overwritten or deleted.
                for class_obj, enrollment, track, selected_ids, existing_registration in registration_plans:
                    registration, created = TermStudentRegistration.objects.get_or_create(
                        academic_term=term, student_enrollment=enrollment,
                        defaults={
                            "academic_track": track,
                            "status": (
                                TermStudentRegistration.Status.CONFIRMED if enrollment.subjects_confirmed
                                else TermStudentRegistration.Status.SUBMITTED if enrollment.subjects_submitted
                                else TermStudentRegistration.Status.DRAFT
                            ),
                            "source": "MIGRATION",
                        },
                    )
                    if existing_registration:
                        already_selected = set(registration.subjects.values_list(
                            "offering__subject_id", flat=True
                        ))
                    else:
                        already_selected = set()
                    missing_ids = selected_ids - already_selected
                    if not missing_ids:
                        continue
                    offerings = TermSubjectOffering.objects.filter(
                        academic_term=term, class_obj=class_obj, subject_id__in=missing_ids
                    )
                    offering_map = {offering.subject_id: offering for offering in offerings}
                    TermStudentSubject.objects.bulk_create([
                        TermStudentSubject(
                            registration=registration,
                            offering=offering_map[subject_id],
                            is_compulsory_snapshot=(
                                offering_map[subject_id].is_compulsory
                                or track in (offering_map[subject_id].required_for_tracks or [])
                            ),
                        )
                        for subject_id in missing_ids if subject_id in offering_map
                    ], ignore_conflicts=True)

        mode = "APPLIED" if options["apply"] else "DRY RUN — no database changes made"
        self.stdout.write(self.style.SUCCESS(f"{mode}: {totals}"))
        self.stdout.write(
            "Assessment rule: First Term offerings inherit the current live class-level "
            "assessment availability (class-specific components take precedence over "
            "school-wide components). AssessmentComponent is not subject-specific. "
            "Future terms can be configured independently by administrators."
        )
        if not options["apply"]:
            self.stdout.write("Review the counts before rerunning with --apply. Existing term registrations are preserved; missing offerings and subject links can still be added.")
