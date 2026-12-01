from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('students', '0007_resumable_student_imports'),
    ]

    operations = [
        migrations.AlterField(
            model_name='studentimportbatch',
            name='status',
            field=models.CharField(
                max_length=20,
                choices=[
                    ('VALIDATED', 'Validated'),
                    ('QUEUED', 'Ready to process'),
                    ('PROCESSING', 'Processing'),
                    ('COMPLETED', 'Completed'),
                    ('FAILED', 'Failed'),
                ],
                default='COMPLETED',
            ),
        ),
        migrations.AddField(
            model_name='studentimportbatch',
            name='payload',
            field=models.JSONField(default=list, blank=True),
        ),
    ]
