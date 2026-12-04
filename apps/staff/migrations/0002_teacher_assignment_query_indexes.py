from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('staff', '0001_initial'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='teacherassignment',
            index=models.Index(fields=['academic_session', 'is_active'], name='ta_session_active_idx'),
        ),
        migrations.AddIndex(
            model_name='teacherassignment',
            index=models.Index(fields=['staff', 'academic_session', 'is_active'], name='ta_staff_sess_act_idx'),
        ),
        migrations.AddIndex(
            model_name='teacherassignment',
            index=models.Index(fields=['class_obj', 'class_arm', 'academic_session', 'is_active'], name='ta_class_arm_sess_idx'),
        ),
        migrations.AddIndex(
            model_name='teacherassignment',
            index=models.Index(fields=['subject', 'academic_session', 'is_active'], name='ta_subject_sess_idx'),
        ),
    ]
