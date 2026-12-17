import uuid
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ('academics', '0012_term_curriculum_release'),
        ('examinations', '0009_reportcardverificationrecord'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(
            name='ResultProcessingJob',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, help_text='Unique UUID primary key', primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, help_text='Timestamp when the record was created')),
                ('updated_at', models.DateTimeField(auto_now=True, help_text='Timestamp when the record was last updated')),
                ('operation', models.CharField(choices=[('COMPUTE', 'Compute results'), ('APPROVE', 'Approve results'), ('PUBLISH', 'Publish results'), ('LOCK', 'Lock results'), ('REOPEN', 'Reopen results')], max_length=12)),
                ('target_status', models.CharField(blank=True, default='', max_length=20)),
                ('previous_status', models.CharField(blank=True, default='', max_length=20)),
                ('reason', models.TextField(blank=True, default='')),
                ('enrollment_ids', models.JSONField(default=list)),
                ('total_students', models.PositiveIntegerField(default=0)),
                ('processed_students', models.PositiveIntegerField(default=0)),
                ('finalized_students', models.PositiveIntegerField(default=0)),
                ('chunk_size', models.PositiveSmallIntegerField(default=3)),
                ('status', models.CharField(choices=[('QUEUED', 'Queued'), ('PROCESSING', 'Processing'), ('COMPLETED', 'Completed'), ('FAILED', 'Failed')], default='QUEUED', max_length=20)),
                ('failure_message', models.TextField(blank=True, default='')),
                ('started_at', models.DateTimeField(blank=True, null=True)),
                ('completed_at', models.DateTimeField(blank=True, null=True)),
                ('academic_term', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='result_processing_jobs', to='academics.academicterm')),
                ('class_arm', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='result_processing_jobs', to='academics.classarm')),
                ('class_obj', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='result_processing_jobs', to='academics.class')),
                ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='result_processing_jobs', to=settings.AUTH_USER_MODEL)),
            ],
            options={'ordering': ['-created_at']},
        ),
        migrations.AddIndex(model_name='resultprocessingjob', index=models.Index(fields=['status', 'created_at'], name='result_job_status_created')),
    ]
