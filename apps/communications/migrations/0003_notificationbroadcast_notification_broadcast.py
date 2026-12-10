import uuid
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('communications', '0002_alter_notification_created_at_alter_notification_id_and_more'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='NotificationBroadcast',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, help_text='Unique UUID primary key', primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, help_text='Timestamp when the record was created')),
                ('updated_at', models.DateTimeField(auto_now=True, help_text='Timestamp when the record was last updated')),
                ('title', models.CharField(max_length=160)),
                ('message', models.CharField(max_length=600)),
                ('category', models.CharField(choices=[('RESULTS', 'Results and report cards'), ('EXAMINATIONS', 'Examinations'), ('ACADEMIC', 'Academic sessions'), ('GENERAL', 'General announcements')], default='GENERAL', max_length=20)),
                ('target_url', models.CharField(blank=True, max_length=500)),
                ('audience_roles', models.JSONField(blank=True, default=list)),
                ('channels', models.JSONField(blank=True, default=dict)),
                ('targeted_count', models.PositiveIntegerField(default=0)),
                ('recipient_count', models.PositiveIntegerField(default=0)),
                ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='created_notification_broadcasts', to=settings.AUTH_USER_MODEL)),
            ],
            options={'ordering': ['-created_at']},
        ),
        migrations.AddField(
            model_name='notification',
            name='broadcast',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='notifications', to='communications.notificationbroadcast'),
        ),
    ]
