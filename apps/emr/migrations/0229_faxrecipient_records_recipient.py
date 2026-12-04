import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """Where requests for a directory entry's reports go (2026-12-03, SBR1
    PLAN_OUTSIDE_STUDY_REPORTS_2026-12.md). One operation: a boot that dies
    here strands nothing."""

    dependencies = [
        ('emr', '0228_checkinsession_place'),
    ]

    operations = [
        migrations.AddField(
            model_name='faxrecipient',
            name='records_recipient',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='emr.faxrecipient'),
        ),
    ]
