# Store attendance configuration once per examination and link report summaries to it.
from django.db import migrations, models
import django.core.validators
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('examinations', '0005_score_sheet_performance_indexes'),
    ]

    operations = [
        migrations.AddField(
            model_name='examination',
            name='total_school_days',
            field=models.PositiveSmallIntegerField(
                blank=True,
                null=True,
                validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(366)],
                help_text='Total number of instructional days covered by this examination/reporting period.',
            ),
        ),
        migrations.AddField(
            model_name='studenttermsummary',
            name='examination',
            field=models.ForeignKey(
                blank=True,
                help_text='Examination configuration used for this report card, including total school days.',
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='student_term_summaries',
                to='examinations.examination',
            ),
        ),
        migrations.AddField(
            model_name='studenttermsummary',
            name='attendance_days_absent',
            field=models.PositiveSmallIntegerField(
                blank=True,
                help_text='Teacher-entered number of days absent for the linked examination.',
                null=True,
            ),
        ),
    ]
