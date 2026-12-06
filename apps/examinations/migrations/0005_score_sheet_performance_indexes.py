from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('examinations', '0004_report_card_supplementary_data'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='assessmentcomponent',
            index=models.Index(
                fields=['academic_session', 'academic_term', 'class_obj', 'is_active', 'display_order'],
                name='exam_comp_score_entry_idx',
            ),
        ),
        migrations.AddIndex(
            model_name='studentscore',
            index=models.Index(
                fields=['academic_term', 'subject', 'assessment_component', 'student_enrollment'],
                name='score_term_sub_comp_idx',
            ),
        ),
        migrations.AddIndex(
            model_name='scorecorrectionrequest',
            index=models.Index(
                fields=['student_score', '-created_at'],
                name='score_corr_student_created',
            ),
        ),
    ]
