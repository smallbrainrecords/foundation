# High-risk screening schedules (2026-12-15). One operation per migration:
# MySQL DDL is not transactional (see the app's CLAUDE.md).

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('emr', '0251_checkinplacestep'),
    ]

    operations = [
        migrations.AddField(
            model_name='screeningplan',
            name='risk_reason',
            field=models.CharField(blank=True, db_default='', default='', max_length=20),
        ),
    ]
