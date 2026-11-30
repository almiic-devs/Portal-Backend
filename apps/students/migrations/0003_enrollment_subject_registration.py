import uuid

from django.db import migrations, models
import django.db.models.deletion


def backfill_enrollment_subjects(apps, schema_editor):
    Enrollment = apps.get_model('students', 'StudentEnrollment')
    EnrollmentSubject = apps.get_model('students', 'StudentEnrollmentSubject')
    ClassSubject = apps.get_model('academics', 'ClassSubject')
    StudentScore = apps.get_model('examinations', 'StudentScore')
    StudentResult = apps.get_model('examinations', 'StudentResult')
    db_alias = schema_editor.connection.alias

    for enrollment in Enrollment.objects.using(db_alias).all().iterator():
        historical_subject_ids = set(
            StudentScore.objects.using(db_alias).filter(
                student_enrollment_id=enrollment.pk
            ).values_list('subject_id', flat=True)
        )
        historical_subject_ids.update(
            StudentResult.objects.using(db_alias).filter(
                student_enrollment_id=enrollment.pk
            ).values_list('subject_id', flat=True)
        )

        links = ClassSubject.objects.using(db_alias).filter(
            class_obj_id=enrollment.class_obj_id
        )
        selected_links = links.filter(
            models.Q(is_active=True, is_compulsory=True, subject__is_active=True)
            | models.Q(subject_id__in=historical_subject_ids)
        )
        EnrollmentSubject.objects.using(db_alias).bulk_create(
            [
                EnrollmentSubject(
                    student_enrollment_id=enrollment.pk,
                    class_subject_id=link.pk,
                )
                for link in selected_links.iterator()
            ],
            ignore_conflicts=True,
        )

        has_electives = links.filter(
            is_active=True,
            is_compulsory=False,
            subject__is_active=True,
        ).exists()
        Enrollment.objects.using(db_alias).filter(pk=enrollment.pk).update(
            subjects_confirmed=not has_electives
        )


def reverse_backfill(apps, schema_editor):
    EnrollmentSubject = apps.get_model('students', 'StudentEnrollmentSubject')
    EnrollmentSubject.objects.using(schema_editor.connection.alias).all().delete()


class Migration(migrations.Migration):
    dependencies = [
        ('academics', '0002_classsubject_choice_group'),
        ('students', '0002_studentpromotionlog'),
        ('examinations', '0001_initial'),
    ]

    operations = [
        migrations.AddField(
            model_name='studentenrollment',
            name='subjects_confirmed',
            field=models.BooleanField(
                default=False,
                help_text='Whether an administrator has confirmed this enrollment’s subject combination for the academic session.',
            ),
        ),
        migrations.CreateModel(
            name='StudentEnrollmentSubject',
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
                ('class_subject', models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name='student_registrations',
                    to='academics.classsubject',
                )),
                ('student_enrollment', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='subject_registrations',
                    to='students.studentenrollment',
                )),
            ],
            options={
                'verbose_name': 'Student Enrollment Subject',
                'verbose_name_plural': 'Student Enrollment Subjects',
                'ordering': ['class_subject__display_order', 'class_subject__subject__name'],
            },
        ),
        migrations.AddConstraint(
            model_name='studentenrollmentsubject',
            constraint=models.UniqueConstraint(
                fields=('student_enrollment', 'class_subject'),
                name='unique_enrollment_class_subject',
            ),
        ),
        migrations.RunPython(backfill_enrollment_subjects, reverse_backfill),
    ]
