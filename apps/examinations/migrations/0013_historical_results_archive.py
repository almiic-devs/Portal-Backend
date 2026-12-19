import uuid
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [
        ("examinations", "0012_resultprocessingjob_withdraw_operation"),
        ("students", "0013_student_enrollment_erasure_job"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="HistoricalResultsImportJob",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("source_name", models.CharField(default="Legacy platform", max_length=120)),
                ("source_reference", models.CharField(blank=True, default="", max_length=160)),
                ("payload", models.JSONField(default=list)),
                ("total_students", models.PositiveIntegerField(default=0)),
                ("processed_students", models.PositiveIntegerField(default=0)),
                ("failed_students", models.PositiveIntegerField(default=0)),
                ("chunk_size", models.PositiveSmallIntegerField(default=3)),
                ("status", models.CharField(choices=[("VALIDATING", "Validating"), ("READY", "Ready"), ("PROCESSING", "Processing"), ("COMPLETED", "Completed"), ("FAILED", "Failed")], default="READY", max_length=20)),
                ("failure_message", models.TextField(blank=True, default="")),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
                ("created_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="historical_result_import_jobs", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["-created_at"]},
        ),
        migrations.CreateModel(
            name="HistoricalStudentTermResult",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("canonical_admission_no", models.CharField(db_index=True, max_length=100)),
                ("source_student_id", models.CharField(blank=True, default="", max_length=100)),
                ("source_admission_no", models.CharField(blank=True, default="", max_length=100)),
                ("academic_session", models.CharField(db_index=True, max_length=20)),
                ("class_name", models.CharField(blank=True, default="", max_length=80)),
                ("term", models.CharField(max_length=30)),
                ("original_total", models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True)),
                ("original_maximum", models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True)),
                ("subjects", models.JSONField(default=list)),
                ("source_name", models.CharField(default="Legacy platform", max_length=120)),
                ("source_record_hash", models.CharField(max_length=64)),
                ("verification_reference", models.CharField(max_length=40, unique=True)),
                ("imported_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("imported_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="historical_results_imported", to=settings.AUTH_USER_MODEL)),
                ("import_job", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="historical_records", to="examinations.historicalresultsimportjob")),
                ("student", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="historical_term_results", to="students.student")),
            ],
            options={"ordering": ["-academic_session", "term"]},
        ),
        migrations.AddConstraint(
            model_name="historicalstudenttermresult",
            constraint=models.UniqueConstraint(fields=("student", "academic_session", "term"), name="uniq_hist_student_session_term"),
        ),
        migrations.AddIndex(
            model_name="historicalstudenttermresult",
            index=models.Index(fields=["student", "academic_session"], name="hist_student_session_idx"),
        ),
    ]
