from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('examinations', '0014_merge_0013_report_verification_and_historical_results'),
    ]

    operations = [
        migrations.AlterField(
            model_name='resultprocessingjob',
            name='status',
            field=models.CharField(
                choices=[
                    ('QUEUED', 'Queued'),
                    ('PROCESSING', 'Processing'),
                    ('COMPLETED', 'Completed'),
                    ('FAILED', 'Failed'),
                    ('CANCELLED', 'Cancelled'),
                ],
                default='QUEUED',
                max_length=20,
            ),
        ),
    ]
