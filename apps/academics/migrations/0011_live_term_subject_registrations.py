import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('academics', '0010_term_registration_preparation'),
        ('students', '0012_alter_studentimportbatch_created_at_and_more'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='TermSubjectOffering',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, help_text='Unique UUID primary key', primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, help_text='Timestamp when the record was created')),
                ('updated_at', models.DateTimeField(auto_now=True, help_text='Timestamp when the record was last updated')),
                ('is_assessed', models.BooleanField(default=True)),
                ('is_compulsory', models.BooleanField(default=False)),
                ('available_tracks', models.JSONField(blank=True, default=list)),
                ('required_for_tracks', models.JSONField(blank=True, default=list)),
                ('choice_group', models.CharField(blank=True, default='', max_length=80)),
                ('choice_group_min_select', models.PositiveSmallIntegerField(default=0)),
                ('choice_group_max_select', models.PositiveSmallIntegerField(default=1)),
                ('display_order', models.PositiveIntegerField(default=0)),
                ('curriculum_revision', models.PositiveIntegerField(default=1)),
                ('is_active', models.BooleanField(default=True)),
                ('academic_term', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='subject_offerings', to='academics.academicterm')),
                ('class_obj', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='term_subject_offerings', to='academics.class')),
                ('subject', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='term_subject_offerings', to='academics.subject')),
            ],
            options={'ordering': ['academic_term', 'class_obj', 'display_order', 'subject__name']},
        ),
        migrations.AddConstraint(
            model_name='termsubjectoffering',
            constraint=models.UniqueConstraint(fields=('academic_term', 'class_obj', 'subject'), name='uniq_term_class_subject_offer'),
        ),
        migrations.AddIndex(
            model_name='termsubjectoffering',
            index=models.Index(fields=['academic_term', 'class_obj', 'is_active'], name='term_offer_scope_idx'),
        ),
        migrations.AddIndex(
            model_name='termsubjectoffering',
            index=models.Index(fields=['subject', 'academic_term', 'is_active'], name='term_offer_subject_idx'),
        ),
        migrations.CreateModel(
            name='TermStudentRegistration',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, help_text='Unique UUID primary key', primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, help_text='Timestamp when the record was created')),
                ('updated_at', models.DateTimeField(auto_now=True, help_text='Timestamp when the record was last updated')),
                ('academic_track', models.CharField(default='GENERAL', max_length=20)),
                ('status', models.CharField(choices=[('DRAFT', 'Draft'), ('SUBMITTED', 'Submitted'), ('CONFIRMED', 'Confirmed')], default='DRAFT', max_length=12)),
                ('submitted_at', models.DateTimeField(blank=True, null=True)),
                ('confirmed_at', models.DateTimeField(blank=True, null=True)),
                ('source', models.CharField(choices=[('CURRICULUM', 'Curriculum'), ('MIGRATION', 'Migration'), ('ADMIN', 'Administrator')], default='CURRICULUM', max_length=20)),
                ('academic_term', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='student_registrations', to='academics.academicterm')),
                ('confirmed_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('student_enrollment', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='term_subject_registrations', to='students.studentenrollment')),
            ],
        ),
        migrations.AddConstraint(
            model_name='termstudentregistration',
            constraint=models.UniqueConstraint(fields=('academic_term', 'student_enrollment'), name='uniq_term_student_registration'),
        ),
        migrations.AddIndex(
            model_name='termstudentregistration',
            index=models.Index(fields=['academic_term', 'status'], name='term_reg_status_idx'),
        ),
        migrations.AddIndex(
            model_name='termstudentregistration',
            index=models.Index(fields=['student_enrollment', 'academic_term'], name='term_reg_enr_term_idx'),
        ),
        migrations.CreateModel(
            name='TermStudentSubject',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, help_text='Unique UUID primary key', primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, help_text='Timestamp when the record was created')),
                ('updated_at', models.DateTimeField(auto_now=True, help_text='Timestamp when the record was last updated')),
                ('is_compulsory_snapshot', models.BooleanField(default=False)),
                ('offering', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='student_selections', to='academics.termsubjectoffering')),
                ('registration', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='subjects', to='academics.termstudentregistration')),
            ],
        ),
        migrations.AddConstraint(
            model_name='termstudentsubject',
            constraint=models.UniqueConstraint(fields=('registration', 'offering'), name='uniq_term_registration_subject'),
        ),
        migrations.AddIndex(
            model_name='termstudentsubject',
            index=models.Index(fields=['offering', 'registration'], name='term_subj_selection_idx'),
        ),
    ]
