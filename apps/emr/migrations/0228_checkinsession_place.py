from django.db import migrations, models


class Migration(migrations.Migration):
    """Where the patient is in a check-in form, as the iPad last said
    (2026-12-03). One operation: a boot that dies here strands nothing."""

    dependencies = [
        ('emr', '0227_screeningtodo'),
    ]

    operations = [
        migrations.AddField(
            model_name='checkinsession',
            name='place',
            field=models.TextField(blank=True, default=''),
        ),
    ]
