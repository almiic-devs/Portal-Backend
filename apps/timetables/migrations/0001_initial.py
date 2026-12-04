# Initial timetable foundation.
import uuid
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    initial = True
    dependencies = [
        ('academics', '0006_merge_20261201'),
        ('staff', '0001_initial'),
    ]
    operations = [
        migrations.CreateModel(
            name='Timetable',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, help_text='Unique UUID primary key', primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, help_text='Timestamp when the record was created')),
                ('updated_at', models.DateTimeField(auto_now=True, help_text='Timestamp when the record was updated')),
                ('name', models.CharField(default='School Timetable', max_length=120)),
                ('status', models.CharField(choices=[('DRAFT', 'Draft'), ('PUBLISHED', 'Published'), ('ARCHIVED', 'Archived')], db_index=True, default='DRAFT', max_length=12)),
                ('version', models.PositiveSmallIntegerField(default=1)),
                ('notes', models.TextField(blank=True)),
                ('session', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='timetables', to='academics.academicsession')),
                ('term', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='timetables', to='academics.academicterm')),
            ],
            options={'ordering': ['-created_at']},
        ),
        migrations.CreateModel(
            name='TimetablePeriod',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, help_text='Unique UUID primary key', primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, help_text='Timestamp when the record was created')),
                ('updated_at', models.DateTimeField(auto_now=True, help_text='Timestamp when the record was updated')),
                ('day_of_week', models.PositiveSmallIntegerField(choices=[(1, 'Monday'), (2, 'Tuesday'), (3, 'Wednesday'), (4, 'Thursday'), (5, 'Friday'), (6, 'Saturday'), (7, 'Sunday')])),
                ('period_number', models.PositiveSmallIntegerField()),
                ('label', models.CharField(blank=True, max_length=80)),
                ('start_time', models.TimeField()),
                ('end_time', models.TimeField()),
                ('kind', models.CharField(choices=[('LESSON', 'Lesson'), ('BREAK', 'Break'), ('ASSEMBLY', 'Assembly'), ('OTHER', 'Other activity')], default='LESSON', max_length=12)),
                ('timetable', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='periods', to='timetables.timetable')),
            ],
            options={'ordering': ['day_of_week', 'period_number']},
        ),
        migrations.CreateModel(
            name='LessonRequirement',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, help_text='Unique UUID primary key', primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, help_text='Timestamp when the record was created')),
                ('updated_at', models.DateTimeField(auto_now=True, help_text='Timestamp when the record was updated')),
                ('lessons_per_week', models.PositiveSmallIntegerField(default=1)),
                ('consecutive_periods', models.PositiveSmallIntegerField(default=1)),
                ('is_active', models.BooleanField(default=True)),
                ('notes', models.CharField(blank=True, max_length=255)),
                ('teacher_assignment', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='timetable_requirements', to='staff.teacherassignment')),
                ('timetable', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='lesson_requirements', to='timetables.timetable')),
            ],
            options={'ordering': ['teacher_assignment__class_obj__display_order', 'teacher_assignment__subject__name']},
        ),
        migrations.CreateModel(
            name='TimetableEntry',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, help_text='Unique UUID primary key', primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, help_text='Timestamp when the record was created')),
                ('updated_at', models.DateTimeField(auto_now=True, help_text='Timestamp when the record was updated')),
                ('period', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='entries', to='timetables.timetableperiod')),
                ('requirement', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='entries', to='timetables.lessonrequirement')),
            ],
            options={'ordering': ['period__day_of_week', 'period__period_number']},
        ),
        migrations.AddConstraint(model_name='timetable', constraint=models.UniqueConstraint(fields=('session', 'term', 'version'), name='uniq_timetable_session_term_version')),
        migrations.AddIndex(model_name='timetable', index=models.Index(fields=['session', 'term', 'status'], name='tt_session_term_status_idx')),
        migrations.AddConstraint(model_name='timetableperiod', constraint=models.UniqueConstraint(fields=('timetable', 'day_of_week', 'period_number'), name='uniq_tt_day_period')),
        migrations.AddConstraint(model_name='timetableperiod', constraint=models.CheckConstraint(condition=models.Q(('end_time__gt', models.F('start_time'))), name='tt_period_end_after_start')),
        migrations.AddIndex(model_name='timetableperiod', index=models.Index(fields=['timetable', 'day_of_week', 'period_number'], name='tt_period_lookup_idx')),
        migrations.AddConstraint(model_name='lessonrequirement', constraint=models.UniqueConstraint(fields=('timetable', 'teacher_assignment'), name='uniq_tt_assignment_requirement')),
        migrations.AddConstraint(model_name='lessonrequirement', constraint=models.CheckConstraint(condition=models.Q(('lessons_per_week__gte', 1)), name='tt_lessons_per_week_positive')),
        migrations.AddConstraint(model_name='lessonrequirement', constraint=models.CheckConstraint(condition=models.Q(('consecutive_periods__gte', 1)), name='tt_consecutive_periods_positive')),
        migrations.AddConstraint(model_name='timetableentry', constraint=models.UniqueConstraint(fields=('requirement', 'period'), name='uniq_tt_requirement_period')),
        migrations.AddIndex(model_name='timetableentry', index=models.Index(fields=['period'], name='tt_entry_period_idx')),
    ]
