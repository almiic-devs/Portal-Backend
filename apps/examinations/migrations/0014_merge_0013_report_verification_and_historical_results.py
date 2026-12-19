# Merge migration: combines the report-verification and historical-results branches.
# This migration intentionally performs no database operations.
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("examinations", "0013_detach_report_verification_on_summary_delete"),
        ("examinations", "0013_historical_results_archive"),
    ]

    operations = []
