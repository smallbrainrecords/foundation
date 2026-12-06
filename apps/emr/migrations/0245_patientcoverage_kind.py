# One operation (concurrent boots race `migrate`; CLAUDE.md).

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('emr', '0244_deleteddocument'),
    ]

    operations = [
        migrations.AddField(
            model_name='patientcoverage',
            name='kind',
            field=models.CharField(blank=True, default='', max_length=12),
        ),
    ]
