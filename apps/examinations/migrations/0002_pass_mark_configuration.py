# Generated for session- and education-level-specific pass marks.

import django.core.validators
import django.db.models.deletion
import uuid
from decimal import Decimal
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('examinations', '0001_initial'),
    ]

    operations = [
        migrations.CreateModel(
            name='PassMarkConfiguration',
            fields=[
                (
                    'id',
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        help_text='Unique UUID primary key',
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                (
                    'created_at',
                    models.DateTimeField(
                        auto_now_add=True,
                        help_text='Timestamp when the record was created',
                    ),
                ),
                (
                    'updated_at',
                    models.DateTimeField(
                        auto_now=True,
                        help_text='Timestamp when the record was last updated',
                    ),
                ),
                (
                    'education_level',
                    models.CharField(
                        choices=[
                            ('NURSERY', 'Nursery'),
                            ('PRIMARY', 'Primary'),
                            ('JUNIOR_SECONDARY', 'Junior Secondary'),
                            ('SENIOR_SECONDARY', 'Senior Secondary'),
                        ],
                        max_length=30,
                    ),
                ),
                (
                    'pass_mark',
                    models.DecimalField(
                        decimal_places=2,
                        default=Decimal('40.00'),
                        help_text='Minimum percentage score required for a subject to count as passed.',
                        max_digits=5,
                        validators=[
                            django.core.validators.MinValueValidator(Decimal('0.00')),
                            django.core.validators.MaxValueValidator(Decimal('100.00')),
                        ],
                    ),
                ),
                (
                    'academic_session',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name='pass_mark_configurations',
                        to='academics.academicsession',
                    ),
                ),
            ],
            options={
                'verbose_name': 'Pass Mark Configuration',
                'verbose_name_plural': 'Pass Mark Configurations',
                'ordering': ['academic_session__start_date', 'education_level'],
                'unique_together': {('academic_session', 'education_level')},
            },
        ),
    ]
