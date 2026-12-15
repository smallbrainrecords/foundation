# High-risk screening schedules (2026-12-15). One operation per migration:
# MySQL DDL is not transactional (see the app's CLAUDE.md).

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('emr', '0253_screeningplan_risk_start_age'),
    ]

    operations = [
        migrations.AddField(
            model_name='screeningplan',
            name='risk_interval_years',
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
    ]
