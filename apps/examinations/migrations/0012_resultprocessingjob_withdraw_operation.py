from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('examinations', '0011_resultpublicationwithdrawal')]

    operations = [
        migrations.AlterField(
            model_name='resultprocessingjob',
            name='operation',
            field=models.CharField(choices=[('COMPUTE', 'Compute results'), ('APPROVE', 'Approve results'), ('PUBLISH', 'Publish results'), ('LOCK', 'Lock results'), ('REOPEN', 'Reopen results'), ('WITHDRAW', 'Withdraw published results')], max_length=12),
        ),
    ]
