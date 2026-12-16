from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('attendance', '0014_sms_status_performance_indexes')]

    operations = [
        migrations.CreateModel(
            name='EmergencySmsCampaign',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('message', models.TextField()),
                ('target_type', models.CharField(max_length=32)),
                ('target_label', models.CharField(blank=True, default='', max_length=120)),
                ('total_recipients', models.PositiveIntegerField(default=0)),
                ('skipped_no_phone', models.PositiveIntegerField(default=0)),
                ('sms_segments_per_recipient', models.PositiveIntegerField(default=1)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
            ],
            options={'ordering': ['-created_at']},
        ),
        migrations.CreateModel(
            name='EmergencySmsRecipient',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('phone_number', models.CharField(max_length=20)),
                ('recipient_type', models.CharField(max_length=12)),
                ('recipient_id', models.PositiveBigIntegerField(blank=True, null=True)),
                ('status', models.CharField(choices=[('pending', 'Pending'), ('sending', 'Sending'), ('sent', 'Sent'), ('failed', 'Failed'), ('unknown', 'Delivery unknown - check provider')], default='pending', max_length=10)),
                ('attempts', models.PositiveIntegerField(default=0)),
                ('next_attempt_at', models.DateTimeField(blank=True, null=True)),
                ('last_error', models.TextField(blank=True, default='')),
                ('provider_response', models.TextField(blank=True, default='')),
                ('sms_segments', models.PositiveIntegerField(default=1)),
                ('sent_at', models.DateTimeField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('campaign', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='recipients', to='attendance.emergencysmscampaign')),
            ],
            options={'ordering': ['created_at']},
        ),
        migrations.AddIndex(
            model_name='emergencysmsrecipient',
            index=models.Index(fields=['status', 'next_attempt_at'], name='emergency_queue_idx'),
        ),
        migrations.AddIndex(
            model_name='emergencysmsrecipient',
            index=models.Index(fields=['campaign', 'status'], name='emergency_campaign_status_idx'),
        ),
    ]
