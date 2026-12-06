import uuid
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ('academics', '0006_merge_20261201'),
        ('students', '0009_score_sheet_enrollment_index'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='StudentPromotionJob',
            fields=[
                ('id', models.UUIDField(primary_key=True, serialize=False, default=uuid.uuid4, editable=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('destination_arm_mapping', models.JSONField(default=dict, blank=True)),
                ('remarks', models.TextField(blank=True, null=True)),
                ('student_ids', models.JSONField(default=list)),
                ('total_students', models.PositiveIntegerField(default=0)),
                ('processed_students', models.PositiveIntegerField(default=0)),
                ('chunk_size', models.PositiveSmallIntegerField(default=10)),
                ('status', models.CharField(max_length=20, default='QUEUED', choices=[('QUEUED', 'Queued'), ('PROCESSING', 'Processing'), ('COMPLETED', 'Completed'), ('FAILED', 'Failed')])),
                ('failure_message', models.TextField(blank=True, default='')),
                ('failure_offset', models.PositiveIntegerField(default=0)),
                ('started_at', models.DateTimeField(null=True, blank=True)),
                ('completed_at', models.DateTimeField(null=True, blank=True)),
                ('created_by', models.ForeignKey(to=settings.AUTH_USER_MODEL, on_delete=django.db.models.deletion.SET_NULL, null=True, blank=True, related_name='student_promotion_jobs')),
                ('destination_class', models.ForeignKey(to='academics.class', on_delete=django.db.models.deletion.PROTECT, related_name='student_promotion_jobs_to')),
                ('destination_class_arm', models.ForeignKey(to='academics.classarm', on_delete=django.db.models.deletion.PROTECT, null=True, blank=True, related_name='student_promotion_jobs_to')),
                ('destination_session', models.ForeignKey(to='academics.academicsession', on_delete=django.db.models.deletion.PROTECT, related_name='student_promotion_jobs_to')),
                ('promotion_log', models.OneToOneField(to='students.studentpromotionlog', on_delete=django.db.models.deletion.CASCADE, related_name='promotion_job')),
                ('source_class', models.ForeignKey(to='academics.class', on_delete=django.db.models.deletion.PROTECT, null=True, blank=True, related_name='student_promotion_jobs_from')),
                ('source_class_arm', models.ForeignKey(to='academics.classarm', on_delete=django.db.models.deletion.PROTECT, null=True, blank=True, related_name='student_promotion_jobs_from')),
                ('source_session', models.ForeignKey(to='academics.academicsession', on_delete=django.db.models.deletion.PROTECT, related_name='student_promotion_jobs_from')),
            ],
            options={
                'verbose_name': 'Student promotion job',
                'verbose_name_plural': 'Student promotion jobs',
                'ordering': ['-created_at'],
            },
        ),
        migrations.AddIndex(
            model_name='studentpromotionjob',
            index=models.Index(fields=['status', 'created_at'], name='promo_job_status_created'),
        ),
    ]
