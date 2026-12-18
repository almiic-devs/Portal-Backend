# Generated for the AL-MIIC enrollment-erasure workflow.
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("examinations", "0012_resultprocessingjob_withdraw_operation"),
    ]

    operations = [
        migrations.AlterField(
            model_name="reportcardverificationrecord",
            name="summary",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="verification_records",
                to="examinations.studenttermsummary",
            ),
        ),
    ]
