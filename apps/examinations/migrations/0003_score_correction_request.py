# Generated for administrator-reviewed corrections to submitted student scores.

import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('examinations', '0002_pass_mark_configuration'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='ScoreCorrectionRequest',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, help_text='Unique UUID primary key', primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, help_text='Timestamp when the record was created')),
                ('updated_at', models.DateTimeField(auto_now=True, help_text='Timestamp when the record was last updated')),
                ('original_score', models.DecimalField(blank=True, decimal_places=2, max_digits=5, null=True)),
                ('original_is_absent', models.BooleanField(default=False)),
                ('original_is_exempted', models.BooleanField(default=False)),
                ('proposed_score', models.DecimalField(blank=True, decimal_places=2, max_digits=5, null=True)),
                ('proposed_is_absent', models.BooleanField(default=False)),
                ('proposed_is_exempted', models.BooleanField(default=False)),
                ('reason', models.TextField()),
                ('status', models.CharField(choices=[('PENDING', 'Pending review'), ('APPROVED', 'Approved and applied'), ('REJECTED', 'Rejected')], default='PENDING', max_length=12)),
                ('reviewed_at', models.DateTimeField(blank=True, null=True)),
                ('review_reason', models.TextField(blank=True, default='')),
                ('applied_at', models.DateTimeField(blank=True, null=True)),
                ('requested_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='requested_score_corrections', to=settings.AUTH_USER_MODEL)),
                ('reviewed_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='reviewed_score_corrections', to=settings.AUTH_USER_MODEL)),
                ('student_score', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='correction_requests', to='examinations.studentscore')),
            ],
            options={
                'verbose_name': 'Score Correction Request',
                'verbose_name_plural': 'Score Correction Requests',
                'ordering': ['-created_at'],
            },
        ),
        migrations.AddConstraint(
            model_name='scorecorrectionrequest',
            constraint=models.UniqueConstraint(condition=models.Q(('status', 'PENDING')), fields=('student_score',), name='uniq_pending_score_correction'),
        ),
        migrations.AddIndex(
            model_name='scorecorrectionrequest',
            index=models.Index(fields=['status', '-created_at'], name='exam_score_corr_status_idx'),
        ),
    ]
