# Adds term-level attendance and behavioural assessment data to report cards.
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('examinations', '0003_score_correction_request'),
    ]

    operations = [
        migrations.AddField(
            model_name='studenttermsummary',
            name='attendance_total_school_days',
            field=models.PositiveSmallIntegerField(
                blank=True,
                help_text='Total possible attendance days for this student in the term.',
                null=True,
            ),
        ),
        migrations.AddField(
            model_name='studenttermsummary',
            name='attendance_days_present',
            field=models.PositiveSmallIntegerField(
                blank=True,
                help_text='Number of days the student was present during the term.',
                null=True,
            ),
        ),
        migrations.AddField(
            model_name='studenttermsummary',
            name='affective_assessment',
            field=models.JSONField(
                blank=True,
                default=dict,
                help_text='Map of report-card affective traits to school-defined rating labels.',
            ),
        ),
        migrations.AddField(
            model_name='studenttermsummary',
            name='psychomotor_assessment',
            field=models.JSONField(
                blank=True,
                default=dict,
                help_text='Map of report-card psychomotor traits to school-defined rating labels.',
            ),
        ),
        migrations.AddConstraint(
            model_name='studenttermsummary',
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(
                        attendance_total_school_days__isnull=True,
                        attendance_days_present__isnull=True,
                    )
                    | models.Q(
                        attendance_total_school_days__isnull=False,
                        attendance_days_present__isnull=False,
                        attendance_days_present__lte=models.F('attendance_total_school_days'),
                    )
                ),
                name='exam_report_attendance_days_valid',
            ),
        ),
    ]
