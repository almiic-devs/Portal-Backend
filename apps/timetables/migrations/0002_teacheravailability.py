import uuid
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ('staff', '0001_initial'),
        ('timetables', '0001_initial'),
    ]

    operations = [
        migrations.AddConstraint(
            model_name='timetableperiod',
            constraint=models.CheckConstraint(condition=models.Q(('period_number__gte', 1)), name='tt_period_number_positive'),
        ),
        migrations.CreateModel(
            name='TeacherAvailability',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, help_text='Unique UUID primary key', primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, help_text='Timestamp when the record was created')),
                ('updated_at', models.DateTimeField(auto_now=True, help_text='Timestamp when the record was updated')),
                ('day_of_week', models.PositiveSmallIntegerField(choices=[(1, 'Monday'), (2, 'Tuesday'), (3, 'Wednesday'), (4, 'Thursday'), (5, 'Friday'), (6, 'Saturday'), (7, 'Sunday')])),
                ('start_time', models.TimeField()),
                ('end_time', models.TimeField()),
                ('is_available', models.BooleanField(default=False, help_text='When true, this is an explicitly allowed time window; when false, it is blocked.')),
                ('notes', models.CharField(blank=True, max_length=255)),
                ('staff', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='timetable_availability', to='staff.staff')),
                ('timetable', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='teacher_availability', to='timetables.timetable')),
            ],
            options={'ordering': ['day_of_week', 'start_time']},
        ),
        migrations.AddConstraint(
            model_name='teacheravailability',
            constraint=models.CheckConstraint(condition=models.Q(('end_time__gt', models.F('start_time'))), name='tt_avail_end_after_start'),
        ),
        migrations.AddIndex(
            model_name='teacheravailability',
            index=models.Index(fields=['timetable', 'staff', 'day_of_week'], name='tt_avail_lookup_idx'),
        ),
    ]
