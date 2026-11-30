# Generated for report-card signatory details.
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('academics', '0001_initial'),
    ]

    operations = [
        migrations.AddField(
            model_name='schoolsettings',
            name='principal_name',
            field=models.CharField(blank=True, default='', max_length=255),
        ),
        migrations.AddField(
            model_name='schoolsettings',
            name='principal_signature',
            field=models.ImageField(blank=True, null=True, upload_to='school/signatures/'),
        ),
        migrations.AddField(
            model_name='schoolsettings',
            name='examination_committee_chairman_name',
            field=models.CharField(blank=True, default='', max_length=255),
        ),
        migrations.AddField(
            model_name='schoolsettings',
            name='examination_committee_chairman_signature',
            field=models.ImageField(blank=True, null=True, upload_to='school/signatures/'),
        ),
    ]
