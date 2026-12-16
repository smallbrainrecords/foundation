# One operation on purpose: a boot that dies part way through a migration
# leaves it unrecorded and every later boot fails (CLAUDE.md, "Migrations run
# automatically").

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('emr', '0255_screeningriskchange'),
    ]

    operations = [
        migrations.AddField(
            model_name='commonproblem',
            name='icd10_code',
            field=models.CharField(blank=True, default='', max_length=15),
        ),
    ]
