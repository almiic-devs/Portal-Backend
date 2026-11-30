from django.db import migrations, models
from django.db.models import Q


def correct_legacy_science_elective_group(apps, schema_editor):
    ClassSubject = apps.get_model('academics', 'ClassSubject')
    db_alias = schema_editor.connection.alias
    # Chemistry and Physics are independent subjects in this school's senior
    # science combination, not mutually exclusive alternatives.
    ClassSubject.objects.using(db_alias).filter(
        choice_group__iexact='Science elective',
    ).filter(
        Q(subject__name__iexact='Chemistry') | Q(subject__name__iexact='Physics')
    ).update(
        choice_group='',
        choice_group_min_select=0,
        choice_group_max_select=1,
        required_for_tracks=['SCIENCE'],
    )


class Migration(migrations.Migration):
    dependencies = [
        ('academics', '0002_classsubject_choice_group'),
    ]

    operations = [
        migrations.AddField(
            model_name='class',
            name='minimum_subject_count',
            field=models.PositiveSmallIntegerField(
                default=1,
                help_text='Minimum number of subjects every student must register for this class unless a track-specific minimum overrides it.',
            ),
        ),
        migrations.AddField(
            model_name='class',
            name='minimum_subjects_by_track',
            field=models.JSONField(
                blank=True,
                default=dict,
                help_text='Optional minimum subject counts by academic track: SCIENCE, ARTS, COMMERCIAL or GENERAL.',
            ),
        ),
        migrations.AddField(
            model_name='classsubject',
            name='choice_group_min_select',
            field=models.PositiveSmallIntegerField(
                default=0,
                help_text='Minimum number of subjects a student must select from this choice group.',
            ),
        ),
        migrations.AddField(
            model_name='classsubject',
            name='choice_group_max_select',
            field=models.PositiveSmallIntegerField(
                default=1,
                help_text='Maximum number of subjects a student may select from this choice group.',
            ),
        ),
        migrations.AddField(
            model_name='classsubject',
            name='available_tracks',
            field=models.JSONField(
                blank=True,
                default=list,
                help_text='Academic tracks allowed to select this subject. An empty list means all tracks.',
            ),
        ),
        migrations.AddField(
            model_name='classsubject',
            name='required_for_tracks',
            field=models.JSONField(
                blank=True,
                default=list,
                help_text='Academic tracks for which this subject is compulsory. is_compulsory applies to every track.',
            ),
        ),
        migrations.RunPython(correct_legacy_science_elective_group, migrations.RunPython.noop),
    ]
