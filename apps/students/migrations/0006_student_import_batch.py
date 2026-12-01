import uuid
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ('students', '0005_historical_profile_fields_nullable'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='StudentImportBatch',
            fields=[
                ('id', models.UUIDField(primary_key=True, serialize=False, default=uuid.uuid4, editable=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('import_type', models.CharField(max_length=20, choices=[('STUDENT_MASTER', 'Student master import'), ('ENROLMENT', 'Annual enrolment import')])),
                ('filename', models.CharField(max_length=255)),
                ('fingerprint', models.CharField(max_length=64)),
                ('status', models.CharField(max_length=20, default='COMPLETED', choices=[('COMPLETED', 'Completed'), ('FAILED', 'Failed')])),
                ('total_rows', models.PositiveIntegerField(default=0)),
                ('created_count', models.PositiveIntegerField(default=0)),
                ('error_count', models.PositiveIntegerField(default=0)),
                ('summary', models.JSONField(default=dict, blank=True)),
                ('uploaded_by', models.ForeignKey(to=settings.AUTH_USER_MODEL, on_delete=django.db.models.deletion.SET_NULL, null=True, blank=True, related_name='student_import_batches')),
            ],
            options={'ordering': ['-created_at'], 'verbose_name': 'Student import batch', 'verbose_name_plural': 'Student import batches'},
        ),
    ]
