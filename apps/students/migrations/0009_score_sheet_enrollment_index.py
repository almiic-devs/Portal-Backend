from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('students', '0008_database_driven_student_imports'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='studentenrollment',
            index=models.Index(
                fields=['academic_session', 'class_obj', 'status', 'class_arm'],
                name='enr_sess_class_status_arm',
            ),
        ),
    ]
