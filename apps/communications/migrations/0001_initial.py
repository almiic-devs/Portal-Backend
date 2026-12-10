import uuid
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = [('accounts', '0005_user_phone_number')]
    operations = [
        migrations.CreateModel(
            name='Notification',
            fields=[('id', models.UUIDField(primary_key=True, serialize=False, editable=False, default=uuid.uuid4)), ('created_at', models.DateTimeField(auto_now_add=True)), ('updated_at', models.DateTimeField(auto_now=True)), ('event_type', models.CharField(max_length=60, db_index=True)), ('category', models.CharField(choices=[('RESULTS','Results and report cards'),('EXAMINATIONS','Examinations'),('ACADEMIC','Academic sessions'),('GENERAL','General announcements')], default='GENERAL', max_length=20, db_index=True)), ('title', models.CharField(max_length=160)), ('message', models.CharField(max_length=600)), ('target_url', models.CharField(blank=True, max_length=500)), ('payload', models.JSONField(blank=True, default=dict)), ('idempotency_key', models.CharField(blank=True, max_length=180)), ('show_in_app', models.BooleanField(db_index=True, default=True)), ('read_at', models.DateTimeField(blank=True, null=True, db_index=True)), ('recipient', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='portal_notifications', to=settings.AUTH_USER_MODEL))],
            options={'ordering':['-created_at']},
        ),
        migrations.CreateModel(
            name='PushSubscription',
            fields=[('id', models.UUIDField(primary_key=True, serialize=False, editable=False, default=uuid.uuid4)), ('created_at', models.DateTimeField(auto_now_add=True)), ('updated_at', models.DateTimeField(auto_now=True)), ('endpoint', models.URLField(max_length=2048, unique=True)), ('p256dh', models.CharField(max_length=255)), ('auth', models.CharField(max_length=255)), ('user_agent', models.CharField(blank=True, max_length=500)), ('is_active', models.BooleanField(db_index=True, default=True)), ('last_success_at', models.DateTimeField(blank=True, null=True)), ('last_error', models.CharField(blank=True, max_length=500)), ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='web_push_subscriptions', to=settings.AUTH_USER_MODEL))],
            options={'ordering':['-updated_at']},
        ),
        migrations.CreateModel(
            name='NotificationPreference',
            fields=[('id', models.UUIDField(primary_key=True, serialize=False, editable=False, default=uuid.uuid4)), ('created_at', models.DateTimeField(auto_now_add=True)), ('updated_at', models.DateTimeField(auto_now=True)), ('category', models.CharField(choices=[('RESULTS','Results and report cards'),('EXAMINATIONS','Examinations'),('ACADEMIC','Academic sessions'),('GENERAL','General announcements')], max_length=20)), ('in_app_enabled', models.BooleanField(default=True)), ('push_enabled', models.BooleanField(default=True)), ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='notification_preferences', to=settings.AUTH_USER_MODEL))],
        ),
        migrations.CreateModel(
            name='NotificationDelivery',
            fields=[('id', models.UUIDField(primary_key=True, serialize=False, editable=False, default=uuid.uuid4)), ('created_at', models.DateTimeField(auto_now_add=True)), ('updated_at', models.DateTimeField(auto_now=True)), ('status', models.CharField(choices=[('PENDING','Pending'),('PROCESSING','Processing'),('SENT','Sent'),('FAILED','Failed')], db_index=True, default='PENDING', max_length=12)), ('attempt_count', models.PositiveSmallIntegerField(default=0)), ('last_error', models.CharField(blank=True, max_length=500)), ('sent_at', models.DateTimeField(blank=True, null=True)), ('notification', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='push_deliveries', to='communications.notification')), ('subscription', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='deliveries', to='communications.pushsubscription'))],
        ),
        migrations.AddIndex(model_name='notification', index=models.Index(fields=['recipient','read_at','-created_at'], name='portal_notice_user_idx')),
        migrations.AddConstraint(model_name='notification', constraint=models.UniqueConstraint(condition=~models.Q(idempotency_key=''), fields=('recipient','idempotency_key'), name='uniq_portal_notice_idem')),
        migrations.AddIndex(model_name='pushsubscription', index=models.Index(fields=['user','is_active'], name='push_sub_user_active_idx')),
        migrations.AddConstraint(model_name='notificationpreference', constraint=models.UniqueConstraint(fields=('user','category'), name='uniq_notice_pref_user_cat')),
        migrations.AddConstraint(model_name='notificationdelivery', constraint=models.UniqueConstraint(fields=('notification','subscription'), name='uniq_notice_push_delivery')),
    ]
