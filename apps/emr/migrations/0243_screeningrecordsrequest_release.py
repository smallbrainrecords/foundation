# One operation (concurrent boots race `migrate`; CLAUDE.md).

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('emr', '0242_openemr_sync_item'),
    ]

    operations = [
        migrations.AddField(
            model_name='screeningrecordsrequest',
            name='release',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                    related_name='+', to='emr.consentrecord'),
        ),
    ]
