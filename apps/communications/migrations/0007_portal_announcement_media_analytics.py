from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('communications', '0006_portal_announcement_banners'),
    ]

    operations = [
        migrations.AddField(
            model_name='portalannouncementbanner',
            name='subtitle',
            field=models.CharField(blank=True, max_length=240),
        ),
        migrations.AddField(
            model_name='portalannouncementbanner',
            name='template_style',
            field=models.CharField(choices=[('ILLUSTRATED', 'Illustrated'), ('PHOTO', 'Photo feature'), ('CLASSIC', 'Classic notice'), ('MINIMAL', 'Minimal')], default='ILLUSTRATED', max_length=16),
        ),
        migrations.AddField(
            model_name='portalannouncementbanner',
            name='background_color',
            field=models.CharField(default='#123C68', max_length=7),
        ),
        migrations.AddField(
            model_name='portalannouncementbanner',
            name='foreground_color',
            field=models.CharField(default='#FFFFFF', max_length=7),
        ),
        migrations.AddField(
            model_name='portalannouncementbanner',
            name='cover_image',
            field=models.ImageField(blank=True, null=True, upload_to='communications/portal-announcements/covers/'),
        ),
        migrations.AddField(
            model_name='portalannouncementbanner',
            name='attachment',
            field=models.FileField(blank=True, null=True, upload_to='communications/portal-announcements/attachments/'),
        ),
        migrations.AddField(
            model_name='portalannouncementbanner',
            name='remind_after_hours',
            field=models.PositiveSmallIntegerField(default=24),
        ),
        migrations.AddField(
            model_name='portalannouncementresponse',
            name='viewed_at',
            field=models.DateTimeField(blank=True, db_index=True, null=True),
        ),
    ]
