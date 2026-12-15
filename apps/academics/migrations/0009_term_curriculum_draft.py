import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('academics', '0008_session_curriculum_constraints')]

    operations = [
        migrations.CreateModel(
            name='TermCurriculumDraft',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, help_text='Unique UUID primary key', primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, help_text='Timestamp when the record was created')),
                ('updated_at', models.DateTimeField(auto_now=True, help_text='Timestamp when the record was last updated')),
                ('revision', models.PositiveIntegerField(default=1)),
                ('minimum_subject_count', models.PositiveSmallIntegerField(default=1)),
                ('minimum_subjects_by_track', models.JSONField(blank=True, default=dict)),
                ('subject_rules', models.JSONField(blank=True, default=list)),
                ('academic_term', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='curriculum_drafts', to='academics.academicterm')),
                ('class_obj', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='term_curriculum_drafts', to='academics.class')),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('academic_term', 'class_obj'), name='uniq_term_curriculum_draft')],
            },
        ),
    ]
