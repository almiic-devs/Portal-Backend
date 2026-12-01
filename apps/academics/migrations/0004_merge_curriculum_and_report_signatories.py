from django.db import migrations


class Migration(migrations.Migration):
    # Preserve the already-released signatory migration name while merging it
    # with the restored track-aware curriculum migration branch.
    dependencies = [
        ('academics', '0002_schoolsettings_report_signatories'),
        ('academics', '0003_track_aware_subject_rules'),
    ]

    operations = []
