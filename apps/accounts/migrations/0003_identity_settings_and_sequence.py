import uuid

from django.db import migrations, models
import django.db.models.deletion


def create_default_identity_settings(apps, schema_editor):
    IdentitySettings = apps.get_model('accounts', 'IdentitySettings')
    IdentitySettings.objects.using(schema_editor.connection.alias).get_or_create(
        pk=1,
        defaults={
            'student_prefix': 'STU',
            'staff_prefix': 'STF',
            'admin_prefix': 'ADM',
            'super_admin_prefix': 'SUP',
        },
    )


class Migration(migrations.Migration):
    dependencies = [
        ('accounts', '0002_user_must_change_password'),
    ]

    operations = [
        migrations.CreateModel(
            name='IdentitySettings',
            fields=[
                ('id', models.PositiveSmallIntegerField(default=1, editable=False, primary_key=True, serialize=False)),
                ('student_prefix', models.CharField(default='STU', max_length=10)),
                ('staff_prefix', models.CharField(default='STF', max_length=10)),
                ('admin_prefix', models.CharField(default='ADM', max_length=10)),
                ('super_admin_prefix', models.CharField(default='SUP', max_length=10)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'verbose_name': 'Identity settings',
                'verbose_name_plural': 'Identity settings',
            },
        ),
        migrations.CreateModel(
            name='IdentitySequence',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, help_text='Timestamp when the record was created')),
                ('updated_at', models.DateTimeField(auto_now=True, help_text='Timestamp when the record was last updated')),
                ('role_name', models.CharField(choices=[('STUDENT', 'Student'), ('STAFF', 'Staff'), ('ADMIN', 'Administrator'), ('SUPER_ADMIN', 'Super Administrator')], max_length=20)),
                ('prefix', models.CharField(max_length=10)),
                ('year', models.PositiveSmallIntegerField()),
                ('next_value', models.PositiveIntegerField(default=1)),
            ],
            options={
                'verbose_name': 'Identity sequence',
                'verbose_name_plural': 'Identity sequences',
                'ordering': ['role_name', 'year', 'prefix'],
            },
        ),
        migrations.AddConstraint(
            model_name='identitysequence',
            constraint=models.UniqueConstraint(fields=('role_name', 'prefix', 'year'), name='unique_identity_sequence_role_prefix_year'),
        ),
        migrations.RunPython(create_default_identity_settings, migrations.RunPython.noop),
    ]
