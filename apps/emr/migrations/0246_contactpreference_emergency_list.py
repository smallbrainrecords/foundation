# One operation (concurrent boots race `migrate`; CLAUDE.md).

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('emr', '0245_patientcoverage_kind'),
    ]

    operations = [
        migrations.AddField(
            model_name='contactpreference',
            name='emergency_list',
            field=models.TextField(blank=True, default=''),
        ),
    ]
