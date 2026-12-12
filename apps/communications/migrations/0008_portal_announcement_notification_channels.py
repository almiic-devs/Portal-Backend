from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('communications', '0007_portal_announcement_media_analytics'),
    ]

    operations = [
        migrations.AddField(
            model_name='portalannouncementbanner',
            name='notification_channels',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name='portalannouncementbanner',
            name='notification_dispatched_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
