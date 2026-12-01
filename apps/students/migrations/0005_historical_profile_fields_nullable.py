from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('students', '0004_track_and_subject_submission')]

    operations = [
        migrations.AlterField(
            model_name='student', name='date_of_birth',
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name='student', name='gender',
            field=models.CharField(blank=True, null=True, max_length=10, choices=[('MALE', 'Male'), ('FEMALE', 'Female')]),
        ),
        migrations.AlterField(
            model_name='student', name='admission_date',
            field=models.DateField(blank=True, null=True),
        ),
    ]
