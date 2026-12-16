"""Seed safe First Term curriculum drafts from the current session curriculum.

This command DOES NOT activate term curriculum, alter live registrations, or touch scores/results.
Run without --apply for a dry run. Existing drafts are never overwritten.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.academics.models import (
    AcademicSession, AcademicTerm, AssessmentComponent,
    Class, ClassSessionCurriculum, ClassSubject, TermCurriculumDraft,
)


class Command(BaseCommand):
    help = "Seed First Term curriculum drafts from current session subjects (safe, non-live)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Persist drafts; without this flag, perform a dry run.")
        parser.add_argument("--session", help="Optional AcademicSession UUID; defaults to the configured current session.")

    def handle(self, *args, **options):
        session_qs = AcademicSession.objects.all()
        session = session_qs.filter(pk=options["session"]).first() if options.get("session") else session_qs.filter(is_current=True).first()
        if not session:
            raise CommandError("No current academic session was found. Configure the current session or pass --session.")
        term = AcademicTerm.objects.filter(session=session, name=AcademicTerm.TermChoices.FIRST).first()
        if not term:
            raise CommandError(f"{session.name} has no configured First Term. Create the term before seeding.")

        classes = Class.objects.filter(is_active=True).order_by("display_order", "name")
        assessment_scopes = set(AssessmentComponent.objects.filter(
            academic_session=session, academic_term=term, is_active=True,
        ).values_list("class_obj_id", flat=True))
        summary = {"session": session.name, "term": term.get_name_display(), "classes": 0, "created": 0, "skipped_existing": 0, "empty": 0, "subjects": 0}
        for class_obj in classes:
            if TermCurriculumDraft.objects.filter(academic_term=term, class_obj=class_obj).exists():
                summary["skipped_existing"] += 1
                continue
            links = list(ClassSubject.objects.filter(
                academic_session=session, class_obj=class_obj, is_active=True,
                subject__is_active=True,
            ).select_related("subject").order_by("display_order", "subject__name", "id"))
            if not links:
                summary["empty"] += 1
                continue
            curriculum = ClassSessionCurriculum.objects.filter(
                academic_session=session, class_obj=class_obj,
            ).first()
            rules = []
            for link in links:
                has_assessment = None in assessment_scopes or class_obj.pk in assessment_scopes
                rules.append({
                    "subject": str(link.subject_id),
                    "subject_name": link.subject.name,
                    "subject_code": link.subject.code,
                    "subject_category": link.subject.category,
                    "is_offered": True,
                    # A subject is marked assessed only when an active component exists
                    # for this class or school-wide term scope. No score records are changed.
                    "is_assessed": has_assessment,
                    "is_compulsory": link.is_compulsory,
                    "available_tracks": link.available_tracks or [],
                    "required_for_tracks": link.required_for_tracks or [],
                    "choice_group": link.choice_group or "",
                    "choice_group_min_select": link.choice_group_min_select,
                    "choice_group_max_select": link.choice_group_max_select,
                    "display_order": link.display_order,
                })
            summary["classes"] += 1
            summary["subjects"] += len(rules)
            if options["apply"]:
                with transaction.atomic():
                    TermCurriculumDraft.objects.get_or_create(
                        academic_term=term, class_obj=class_obj,
                        defaults={
                            "revision": 1,
                            "minimum_subject_count": curriculum.minimum_subject_count if curriculum else class_obj.minimum_subject_count,
                            "minimum_subjects_by_track": (curriculum.minimum_subjects_by_track if curriculum else class_obj.minimum_subjects_by_track) or {},
                            "subject_rules": rules,
                        },
                    )
                summary["created"] += 1
        mode = "APPLIED" if options["apply"] else "DRY RUN — no database changes made"
        self.stdout.write(self.style.SUCCESS(f"{mode}: {summary}"))

