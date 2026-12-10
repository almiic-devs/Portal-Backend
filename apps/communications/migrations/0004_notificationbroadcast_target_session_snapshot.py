from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('communications', '0003_notificationbroadcast_notification_broadcast'),
    ]

    operations = [
        migrations.AddField(
            model_name='notificationbroadcast',
            name='target_session_id',
            field=models.CharField(blank=True, default='', max_length=36),
        ),
        migrations.AddField(
            model_name='notificationbroadcast',
            name='target_session_name',
            field=models.CharField(blank=True, default='', max_length=20),
        ),
    ]
