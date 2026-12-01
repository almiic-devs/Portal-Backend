from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('students', '0006_student_import_batch'),
    ]

    operations = [
        migrations.AlterField(
            model_name='studentimportbatch',
            name='status',
            field=models.CharField(
                max_length=20,
                default='COMPLETED',
                choices=[
                    ('PROCESSING', 'Processing'),
                    ('COMPLETED', 'Completed'),
                    ('FAILED', 'Failed'),
                ],
            ),
        ),
        migrations.AddField(
            model_name='studentimportbatch',
            name='processed_rows',
            field=models.PositiveIntegerField(default=0),
        ),
    ]
