import django.db.models.deletion
from django.db import migrations, models

import apps.academics.models


class Migration(migrations.Migration):
    dependencies = [
        ("academics", "0007_session_scoped_curricula"),
    ]

    operations = [
        # This runs in a separate migration transaction. The data backfill in
        # 0007 has committed, so PostgreSQL no longer has pending trigger
        # events when this ALTER TABLE is executed.
        migrations.AlterField(
            model_name="classsubject",
            name="academic_session",
            field=models.ForeignKey(
                default=apps.academics.models.get_default_academic_session_id,
                db_index=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="session_class_subjects",
                to="academics.academicsession",
            ),
        ),
        migrations.AddConstraint(
            model_name="classsubject",
            constraint=models.UniqueConstraint(
                fields=("academic_session", "class_obj", "subject"),
                name="unique_session_class_subject",
            ),
        ),
        migrations.AddIndex(
            model_name="classsubject",
            index=models.Index(
                fields=["academic_session", "class_obj", "is_active"],
                name="class_subj_sess_cls_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="classsessioncurriculum",
            constraint=models.UniqueConstraint(
                fields=("academic_session", "class_obj"),
                name="uniq_sess_class_curric",
            ),
        ),
    ]
