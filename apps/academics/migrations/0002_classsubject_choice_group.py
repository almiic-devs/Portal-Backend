from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('academics', '0001_initial'),
    ]

    operations = [
        migrations.AddField(
            model_name='classsubject',
            name='choice_group',
            field=models.CharField(
                blank=True,
                default='',
                help_text='Optional elective group. Students may select at most one active subject in each group.',
                max_length=80,
            ),
        ),
    ]
