# Add the phone-first parent login identifier to the central User model.
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0004_alter_identitysequence_id_alter_user_login_id'),
    ]

    operations = [
        migrations.AddField(
            model_name='user',
            name='phone_number',
            field=models.CharField(
                blank=True,
                help_text='Unique phone number in E.164 format; used as the primary parent login identifier.',
                max_length=16,
                null=True,
                unique=True,
            ),
        ),
    ]
