import uuid
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('examinations', '0006_examination_attendance_and_summary_exam'),
        ('students', '0012_alter_studentimportbatch_created_at_and_more'),
        ('academics', '0008_session_curriculum_constraints'),
        ('accounts', '0005_user_phone_number'),
    ]
    operations = [
        migrations.CreateModel(
            name='ResultPublicationHold',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('reason_code', models.CharField(choices=[('FINANCIAL','Outstanding financial obligation'),('DISCIPLINARY','Disciplinary restriction'),('DOCUMENTATION','Outstanding documentation'),('ADMINISTRATIVE','Administrative review'),('OTHER','Other')], max_length=24)),
                ('reason', models.TextField(max_length=1000)),
                ('administrative_notes', models.TextField(blank=True)),
                ('status', models.CharField(choices=[('ACTIVE','Active'),('RELEASED','Released')], db_index=True, default='ACTIVE', max_length=12)),
                ('released_at', models.DateTimeField(blank=True, null=True)),
                ('academic_term', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='result_publication_holds', to='academics.academicterm')),
                ('placed_by', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='placed_result_publication_holds', to=settings.AUTH_USER_MODEL)),
                ('released_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='released_result_publication_holds', to=settings.AUTH_USER_MODEL)),
                ('student', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='result_publication_holds', to='students.student')),
            ],
            options={'ordering': ['-created_at']},
        ),
        migrations.AddConstraint(
            model_name='resultpublicationhold',
            constraint=models.UniqueConstraint(condition=models.Q(('status', 'ACTIVE')), fields=('student', 'academic_term'), name='uniq_active_student_term_result_hold'),
        ),
        migrations.AddIndex(
            model_name='resultpublicationhold',
            index=models.Index(fields=['academic_term', 'status'], name='result_hold_term_status_idx'),
        ),
    ]
