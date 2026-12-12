# Every change in where a check-in iPad said the patient was (2026-12-11,
# form metrics step 1). One CreateModel (MySQL DDL is not transactional; see
# the app's CLAUDE.md).

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('emr', '0250_patientvalue'),
    ]

    operations = [
        migrations.CreateModel(
            name='CheckInPlaceStep',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('form_key', models.CharField(max_length=40)),
                ('screen', models.CharField(max_length=16)),
                ('key', models.CharField(blank=True, default='', max_length=80)),
                ('number', models.PositiveSmallIntegerField(blank=True, null=True)),
                ('count', models.PositiveSmallIntegerField(blank=True, null=True)),
                ('state', models.CharField(default='moving', max_length=8)),
                ('at', models.DateTimeField()),
                ('session', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='place_steps', to='emr.checkinsession')),
            ],
            options={
                'indexes': [models.Index(fields=['form_key', 'at'], name='emr_checkin_step_form_at')],
            },
        ),
    ]
