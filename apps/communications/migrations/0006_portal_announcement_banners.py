from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
import uuid
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [
        ('communications', '0005_notificationbroadcast_student_targeting'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(
            name='PortalAnnouncementBanner',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, primary_key=True, serialize=False, editable=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('title', models.CharField(max_length=160)),
                ('message', models.TextField(max_length=3000)),
                ('banner_type', models.CharField(choices=[('INFO','Information'),('IMPORTANT','Important'),('URGENT','Urgent'),('CELEBRATION','Celebration')], default='INFO', max_length=16)),
                ('audience_mode', models.CharField(choices=[('GROUPS','Account groups'),('STUDENT_SELECTION','Selected students and linked parents')], default='GROUPS', max_length=24)),
                ('audience_roles', models.JSONField(blank=True, default=list)),
                ('target_student_ids', models.JSONField(blank=True, default=list)),
                ('target_session_id', models.CharField(blank=True, default='', max_length=36)),
                ('target_session_name', models.CharField(blank=True, default='', max_length=20)),
                ('include_linked_parents', models.BooleanField(default=True)),
                ('target_url', models.CharField(blank=True, max_length=500)),
                ('action_label', models.CharField(blank=True, max_length=40)),
                ('dismissal_policy', models.CharField(choices=[('DISMISS_ONCE','Dismiss permanently for this user'),('REMIND_LATER','Remind again after 24 hours'),('ACKNOWLEDGEMENT','Require acknowledgement')], default='DISMISS_ONCE', max_length=20)),
                ('starts_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('expires_at', models.DateTimeField(blank=True, null=True)),
                ('status', models.CharField(choices=[('DRAFT','Draft'),('PUBLISHED','Published'),('ARCHIVED','Archived')], db_index=True, default='PUBLISHED', max_length=12)),
                ('created_by', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='created_portal_banners', to=settings.AUTH_USER_MODEL)),
            ],
            options={'ordering': ['-created_at']},
        ),
        migrations.AddIndex(model_name='portalannouncementbanner', index=models.Index(fields=['status','starts_at','expires_at'], name='portal_banner_live_idx')),
        migrations.CreateModel(
            name='PortalAnnouncementResponse',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, primary_key=True, serialize=False, editable=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('dismissed_at', models.DateTimeField(blank=True, null=True)),
                ('snoozed_until', models.DateTimeField(blank=True, null=True)),
                ('acknowledged_at', models.DateTimeField(blank=True, null=True)),
                ('banner', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='responses', to='communications.portalannouncementbanner')),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='portal_banner_responses', to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.AddConstraint(model_name='portalannouncementresponse', constraint=models.UniqueConstraint(fields=('banner','user'), name='uniq_portal_banner_user')),
    ]
