from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('students', '0010_student_promotion_jobs'),
    ]

    operations = [
        migrations.AddField(
            model_name='studentpromotionjob',
            name='destination_track_mapping',
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
