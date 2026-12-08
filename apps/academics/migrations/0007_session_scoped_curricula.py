import uuid

import django.db.models.deletion
from django.db import migrations, models

import apps.academics.models


def backfill_session_curricula(apps, schema_editor):
    db = schema_editor.connection.alias
    AcademicSession = apps.get_model('academics', 'AcademicSession')
    SchoolSettings = apps.get_model('academics', 'SchoolSettings')
    SchoolClass = apps.get_model('academics', 'Class')
    ClassSubject = apps.get_model('academics', 'ClassSubject')
    ClassSessionCurriculum = apps.get_model('academics', 'ClassSessionCurriculum')
    Enrollment = apps.get_model('students', 'StudentEnrollment')
    EnrollmentSubject = apps.get_model('students', 'StudentEnrollmentSubject')
    TeacherAssignment = apps.get_model('staff', 'TeacherAssignment')

    settings_obj = SchoolSettings.objects.using(db).order_by('created_at').first()
    current_session_id = (
        getattr(settings_obj, 'current_session_id', None)
        if settings_obj else None
    )
    if not current_session_id:
        current_session_id = AcademicSession.objects.using(db).filter(
            is_current=True
        ).order_by('-start_date').values_list('pk', flat=True).first()
    if not current_session_id:
        current_session_id = AcademicSession.objects.using(db).order_by(
            '-start_date'
        ).values_list('pk', flat=True).first()

    sessions_by_class = {}
    for row in Enrollment.objects.using(db).values(
        'class_obj_id', 'academic_session_id'
    ).distinct().iterator():
        sessions_by_class.setdefault(row['class_obj_id'], set()).add(
            row['academic_session_id']
        )

    # Keep every pre-existing teaching assignment valid under the new
    # session-aware subject validation, even when no active student enrollment
    # currently exists for that class/session pair.
    for row in TeacherAssignment.objects.using(db).values(
        'class_obj_id', 'academic_session_id'
    ).distinct().iterator():
        sessions_by_class.setdefault(row['class_obj_id'], set()).add(
            row['academic_session_id']
        )

    # Preserve any session represented by an existing subject registration,
    # even if an old import left the enrollment/class pair inconsistent.
    registration_pairs = EnrollmentSubject.objects.using(db).filter(
        class_subject__academic_session__isnull=True
    ).values(
        'class_subject_id',
        'student_enrollment__academic_session_id',
    ).distinct()
    registration_sessions_by_link = {}
    for row in registration_pairs.iterator():
        registration_sessions_by_link.setdefault(row['class_subject_id'], set()).add(
            row['student_enrollment__academic_session_id']
        )

    if current_session_id:
        for class_id in SchoolClass.objects.using(db).values_list('pk', flat=True):
            sessions_by_class.setdefault(class_id, set()).add(current_session_id)

    if registration_sessions_by_link:
        legacy_link_classes = dict(
            ClassSubject.objects.using(db).filter(
                pk__in=registration_sessions_by_link.keys()
            ).values_list('pk', 'class_obj_id')
        )
        for link_id, session_ids in registration_sessions_by_link.items():
            class_id = legacy_link_classes.get(link_id)
            if class_id:
                sessions_by_class.setdefault(class_id, set()).update(session_ids)

    class_subject_rows = list(
        ClassSubject.objects.using(db).filter(
            academic_session__isnull=True
        ).order_by('class_obj_id', 'subject_id', 'pk')
    )
    if class_subject_rows and not current_session_id:
        raise RuntimeError(
            'Cannot assign legacy class subjects to academic sessions: no academic session exists.'
        )

    # Ensure a session-level minimum-subject configuration exists for every
    # class/session pair represented by enrolments and for every class in the
    # current session. Legacy class values become initial defaults only.
    for class_id, session_ids in sessions_by_class.items():
        class_obj = SchoolClass.objects.using(db).filter(pk=class_id).first()
        if not class_obj:
            continue
        for session_id in session_ids:
            ClassSessionCurriculum.objects.using(db).get_or_create(
                class_obj_id=class_id,
                academic_session_id=session_id,
                defaults={
                    'minimum_subject_count': class_obj.minimum_subject_count,
                    'minimum_subjects_by_track': class_obj.minimum_subjects_by_track or {},
                },
            )

    # Each formerly global class-subject row is cloned into every session in
    # which the class had an enrolment, plus the current session. Existing
    # StudentEnrollmentSubject rows are then repointed to the matching clone.
    for old_link in class_subject_rows:
        target_sessions = set(sessions_by_class.get(old_link.class_obj_id, set()))
        target_sessions.update(
            registration_sessions_by_link.get(old_link.pk, set())
        )
        if current_session_id:
            target_sessions.add(current_session_id)
        target_sessions.discard(None)
        if not target_sessions:
            target_sessions.add(current_session_id)

        # Keep the existing primary key for the current session where possible;
        # otherwise retain it for the earliest session to minimise disruption.
        if current_session_id in target_sessions:
            original_session_id = current_session_id
        else:
            original_session_id = AcademicSession.objects.using(db).filter(
                pk__in=target_sessions
            ).order_by('start_date').values_list('pk', flat=True).first()

        old_link.academic_session_id = original_session_id
        old_link.save(using=db, update_fields=['academic_session'])

        link_by_session = {original_session_id: old_link.pk}
        for session_id in target_sessions:
            if session_id == original_session_id:
                continue
            duplicate = ClassSubject.objects.using(db).create(
                academic_session_id=session_id,
                class_obj_id=old_link.class_obj_id,
                subject_id=old_link.subject_id,
                is_compulsory=old_link.is_compulsory,
                choice_group=old_link.choice_group,
                choice_group_min_select=old_link.choice_group_min_select,
                choice_group_max_select=old_link.choice_group_max_select,
                available_tracks=old_link.available_tracks or [],
                required_for_tracks=old_link.required_for_tracks or [],
                display_order=old_link.display_order,
                is_active=old_link.is_active,
            )
            link_by_session[session_id] = duplicate.pk

        registrations = list(
            EnrollmentSubject.objects.using(db).filter(
                class_subject_id=old_link.pk
            ).select_related('student_enrollment')
        )
        changed = []
        for registration in registrations:
            target_id = link_by_session.get(
                registration.student_enrollment.academic_session_id
            )
            if target_id and target_id != registration.class_subject_id:
                registration.class_subject_id = target_id
                changed.append(registration)
        if changed:
            EnrollmentSubject.objects.using(db).bulk_update(
                changed, ['class_subject'], batch_size=500
            )


def reverse_backfill_session_curricula(apps, schema_editor):
    db = schema_editor.connection.alias
    ClassSubject = apps.get_model('academics', 'ClassSubject')
    EnrollmentSubject = apps.get_model('students', 'StudentEnrollmentSubject')
    SchoolSettings = apps.get_model('academics', 'SchoolSettings')

    settings_obj = SchoolSettings.objects.using(db).order_by('created_at').first()
    current_session_id = getattr(settings_obj, 'current_session_id', None) if settings_obj else None

    groups = {}
    for row in ClassSubject.objects.using(db).all().iterator():
        groups.setdefault((row.class_obj_id, row.subject_id), []).append(row)

    for links in groups.values():
        keeper = next(
            (link for link in links if link.academic_session_id == current_session_id),
            links[0],
        )
        duplicate_ids = [link.pk for link in links if link.pk != keeper.pk]
        if duplicate_ids:
            EnrollmentSubject.objects.using(db).filter(
                class_subject_id__in=duplicate_ids
            ).update(class_subject_id=keeper.pk)
            ClassSubject.objects.using(db).filter(pk__in=duplicate_ids).delete()
        keeper.academic_session_id = None
        keeper.save(using=db, update_fields=['academic_session'])


class Migration(migrations.Migration):
    dependencies = [
        ('academics', '0006_merge_20261201'),
        ('students', '0012_alter_studentimportbatch_created_at_and_more'),
        ('staff', '0002_teacher_assignment_query_indexes'),
    ]

    operations = [
        migrations.AddField(
            model_name='classsubject',
            name='academic_session',
            field=models.ForeignKey(
                blank=True,
                null=True,
                db_index=False,
                on_delete=django.db.models.deletion.PROTECT,
                related_name='session_class_subjects',
                to='academics.academicsession',
            ),
        ),
        migrations.AlterUniqueTogether(
            name='classsubject',
            unique_together=set(),
        ),
        migrations.AlterModelOptions(
            name='classsubject',
            options={
                'ordering': ['academic_session', 'class_obj', 'display_order'],
                'verbose_name': 'Class Subject',
                'verbose_name_plural': 'Class Subjects',
            },
        ),
        migrations.CreateModel(
            name='ClassSessionCurriculum',
            fields=[
                ('id', models.UUIDField(
                    default=uuid.uuid4,
                    editable=False,
                    help_text='Unique UUID primary key',
                    primary_key=True,
                    serialize=False,
                )),
                ('created_at', models.DateTimeField(
                    auto_now_add=True,
                    help_text='Timestamp when the record was created',
                )),
                ('updated_at', models.DateTimeField(
                    auto_now=True,
                    help_text='Timestamp when the record was last updated',
                )),
                ('minimum_subject_count', models.PositiveSmallIntegerField(default=1)),
                ('minimum_subjects_by_track', models.JSONField(
                    blank=True,
                    default=dict,
                    help_text='Session-specific minimum subject counts by academic track.',
                )),
                ('academic_session', models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name='class_curricula',
                    to='academics.academicsession',
                )),
                ('class_obj', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='session_curricula',
                    to='academics.class',
                )),
            ],
            options={
                'verbose_name': 'Class Session Curriculum',
                'verbose_name_plural': 'Class Session Curricula',
                'ordering': ['academic_session__start_date', 'class_obj__display_order'],
            },
        ),
        migrations.RunPython(backfill_session_curricula, reverse_backfill_session_curricula),
    ]
