# Creates an immutable verification identity for each published report-card version.
import uuid
from django.db import migrations, models
import django.db.models.deletion
import apps.examinations.models


class Migration(migrations.Migration):

    dependencies = [
        ('examinations', '0008_alter_resultpublicationhold_created_at_and_more'),
    ]

    operations = [
        migrations.CreateModel(
            name='ReportCardVerificationRecord',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, help_text='Unique UUID primary key', primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, help_text='Timestamp when the record was created')),
                ('updated_at', models.DateTimeField(auto_now=True, help_text='Timestamp when the record was last updated')),
                ('published_at', models.DateTimeField()),
                ('serial_number', models.CharField(max_length=32, unique=True)),
                ('public_token', models.CharField(default=apps.examinations.models.generate_report_card_public_token, editable=False, max_length=48, unique=True)),
                ('record_fingerprint', models.CharField(max_length=64)),
                ('summary', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='verification_records', to='examinations.studenttermsummary')),
            ],
            options={
                'verbose_name': 'Report Card Verification Record',
                'verbose_name_plural': 'Report Card Verification Records',
                'ordering': ['-published_at'],
            },
        ),
        migrations.AddConstraint(
            model_name='reportcardverificationrecord',
            constraint=models.UniqueConstraint(fields=('summary', 'published_at'), name='uniq_report_card_verification_version'),
        ),
    ]
