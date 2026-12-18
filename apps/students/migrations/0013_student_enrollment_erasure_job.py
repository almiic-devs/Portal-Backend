import uuid

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    # PostgreSQL runs this migration atomically. If a previous attempt failed,
    # its table creation is rolled back together with the migration.
    atomic = True

    dependencies = [
        ('students', '0012_alter_studentimportbatch_created_at_and_more'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='StudentEnrollmentErasureJob',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, help_text='Timestamp when the record was created')),
                ('updated_at', models.DateTimeField(auto_now=True, help_text='Timestamp when the record was last updated')),
                ('enrollment_snapshot', models.JSONField(blank=True, default=list)),
                ('enrollment_ids', models.JSONField(blank=True, default=list)),
                ('total_enrollments', models.PositiveIntegerField(default=0)),
                ('processed_enrollments', models.PositiveIntegerField(default=0)),
                ('chunk_size', models.PositiveSmallIntegerField(default=3)),
                ('status', models.CharField(choices=[('QUEUED', 'Queued'), ('PROCESSING', 'Processing'), ('FAILED', 'Failed'), ('COMPLETED', 'Completed')], default='QUEUED', max_length=16)),
                ('reason', models.TextField()),
                ('failure_message', models.TextField(blank=True, default='')),
                ('failure_offset', models.PositiveIntegerField(default=0)),
                ('removed_record_counts', models.JSONField(blank=True, default=dict)),
                ('started_at', models.DateTimeField(blank=True, null=True)),
                ('completed_at', models.DateTimeField(blank=True, null=True)),
                ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='student_enrollment_erasure_jobs_created', to=settings.AUTH_USER_MODEL)),
                ('student', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='enrollment_erasure_jobs', to='students.student')),
            ],
            options={
                'verbose_name': 'Student enrollment erasure job',
                'verbose_name_plural': 'Student enrollment erasure jobs',
                'ordering': ['-created_at'],
                # Define the index as part of CreateModel so migration state
                # never has to resolve a separate AddIndex operation.
                'indexes': [
                    models.Index(fields=['student', 'status', '-created_at'], name='enr_erase_stu_status_idx'),
                ],
            },
        ),
    ]
