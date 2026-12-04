import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """Requests for outside study reports by fax (2026-12-03, SBR1
    PLAN_OUTSIDE_STUDY_REPORTS_2026-12.md). One CreateModel: a boot that dies
    here strands nothing."""

    dependencies = [
        ('emr', '0229_faxrecipient_records_recipient'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='ScreeningRecordsRequest',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('screening', models.CharField(max_length=20)),
                ('test_type', models.CharField(blank=True, default='', max_length=30)),
                ('performed_on', models.DateField(blank=True, null=True)),
                ('reported_range', models.CharField(blank=True, default='', max_length=60)),
                ('recipient_name', models.CharField(max_length=255)),
                ('fax_number', models.CharField(max_length=16)),
                ('sent_count', models.PositiveSmallIntegerField(default=0)),
                ('basis', models.CharField(default='treatment', max_length=10)),
                ('status', models.CharField(default='sending', max_length=12)),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('sent_at', models.DateTimeField(blank=True, null=True)),
                ('resent_at', models.DateTimeField(blank=True, null=True)),
                ('closed_at', models.DateTimeField(blank=True, null=True)),
                ('error', models.TextField(blank=True, default='')),
                ('client_uuid', models.UUIDField(blank=True, null=True, unique=True)),
                ('answered_document', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='emr.document')),
                ('closed_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('event', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='records_requests', to='emr.screeningevent')),
                ('follow_up_todo', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='emr.todo')),
                ('patient', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='screening_records_requests', to=settings.AUTH_USER_MODEL)),
                ('physician', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('recipient', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='emr.faxrecipient')),
                ('requested_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('transmission', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='emr.faxtransmission')),
            ],
            options={
                'indexes': [models.Index(fields=['patient', 'screening', 'created_at'], name='emr_recordsreq_pat'), models.Index(fields=['status', 'sent_at'], name='emr_recordsreq_status')],
            },
        ),
    ]
