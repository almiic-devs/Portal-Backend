import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('academics', '0009_term_curriculum_draft'),
        ('students', '0012_alter_studentimportbatch_created_at_and_more'),
    ]

    operations = [
        migrations.CreateModel(
            name='TermRegistrationPreparation',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, help_text='Unique UUID primary key', primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, help_text='Timestamp when the record was created')),
                ('updated_at', models.DateTimeField(auto_now=True, help_text='Timestamp when the record was last updated')),
                ('draft_revision', models.PositiveIntegerField()),
                ('minimum_subject_count', models.PositiveSmallIntegerField()),
                ('minimum_subjects_by_track', models.JSONField(blank=True, default=dict)),
                ('subject_rules', models.JSONField(blank=True, default=list)),
                ('draft', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='registration_preparations', to='academics.termcurriculumdraft')),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('draft', 'draft_revision'), name='uniq_term_prep_draft_revision')],
            },
        ),
        migrations.CreateModel(
            name='StagedTermRegistration',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, help_text='Unique UUID primary key', primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, help_text='Timestamp when the record was created')),
                ('updated_at', models.DateTimeField(auto_now=True, help_text='Timestamp when the record was last updated')),
                ('academic_track', models.CharField(max_length=20)),
                ('selected_subjects', models.JSONField(blank=True, default=list)),
                ('confirmed', models.BooleanField(default=False)),
                ('revision', models.PositiveIntegerField(default=1)),
                ('preparation', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='registrations', to='academics.termregistrationpreparation')),
                ('student_enrollment', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='staged_term_registrations', to='students.studentenrollment')),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('preparation', 'student_enrollment'), name='uniq_term_prep_enrollment')],
            },
        ),
    ]
