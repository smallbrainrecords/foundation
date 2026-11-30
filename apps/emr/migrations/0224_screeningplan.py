# The screening module on Fit and well (2026-11-30): what the practice decided
# about one screening for one patient. One CreateModel per migration (MySQL DDL
# is not transactional; see CLAUDE.md "Migrations run automatically").

import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('emr', '0223_checkinresult'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='ScreeningPlan',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('screening', models.CharField(max_length=20)),
                ('risk', models.CharField(default='normal', max_length=10)),
                ('risk_set_at', models.DateTimeField(blank=True, null=True)),
                ('risk_factors', models.TextField(blank=True, default='')),
                ('next_due', models.DateField(blank=True, null=True)),
                ('next_due_set_at', models.DateTimeField(blank=True, null=True)),
                ('declined_on', models.DateField(blank=True, null=True)),
                ('not_appropriate_at', models.DateTimeField(blank=True, null=True)),
                ('not_appropriate_reason', models.CharField(blank=True, default='', max_length=255)),
                ('ordered_on', models.DateField(blank=True, null=True)),
                ('rule_version', models.PositiveSmallIntegerField(default=1)),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('declined_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('next_due_set_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('not_appropriate_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('ordered_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('patient', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='screening_plans', to=settings.AUTH_USER_MODEL)),
                ('risk_set_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('patient', 'screening'), name='emr_screeningplan_one')],
            },
        ),
    ]
