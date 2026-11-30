from django.db import migrations, models
import django.utils.timezone


def mark_existing_confirmed_registrations_submitted(apps, schema_editor):
    Enrollment = apps.get_model('students', 'StudentEnrollment')
    db_alias = schema_editor.connection.alias
    Enrollment.objects.using(db_alias).filter(subjects_confirmed=True).update(
        subjects_submitted=True,
        subjects_submitted_at=django.utils.timezone.now(),
    )


class Migration(migrations.Migration):
    dependencies = [
        ('academics', '0003_track_aware_subject_rules'),
        ('students', '0003_enrollment_subject_registration'),
    ]

    operations = [
        migrations.AddField(
            model_name='studentenrollment',
            name='academic_track',
            field=models.CharField(
                choices=[('SCIENCE', 'Science'), ('ARTS', 'Arts'), ('COMMERCIAL', 'Commercial'), ('GENERAL', 'General / Not specified')],
                default='GENERAL',
                help_text='Student academic track for track-specific subject availability and requirements.',
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name='studentenrollment',
            name='subjects_submitted',
            field=models.BooleanField(
                default=False,
                help_text='Whether the student or linked parent has submitted the subject registration for administrator review.',
            ),
        ),
        migrations.AddField(
            model_name='studentenrollment',
            name='subjects_submitted_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(mark_existing_confirmed_registrations_submitted, migrations.RunPython.noop),
    ]
