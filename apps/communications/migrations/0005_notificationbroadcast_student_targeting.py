from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('communications', '0004_notificationbroadcast_target_session_snapshot'),
    ]

    operations = [
        migrations.AddField(
            model_name='notificationbroadcast',
            name='audience_mode',
            field=models.CharField(choices=[('GROUPS', 'General audience groups'), ('STUDENT_SELECTION', 'Selected students and linked parents')], default='GROUPS', max_length=24),
        ),
        migrations.AddField(
            model_name='notificationbroadcast',
            name='target_scope',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name='notificationbroadcast',
            name='target_student_ids',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='notificationbroadcast',
            name='selected_student_count',
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name='notificationbroadcast',
            name='linked_parent_count',
            field=models.PositiveIntegerField(default=0),
        ),
    ]
