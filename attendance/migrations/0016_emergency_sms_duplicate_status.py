from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('attendance', '0015_emergency_sms_campaign_queue'),
    ]

    operations = [
        migrations.AlterField(
            model_name='emergencysmsrecipient',
            name='status',
            field=models.CharField(
                choices=[
                    ('pending', 'Pending'),
                    ('sending', 'Sending'),
                    ('sent', 'Sent'),
                    ('failed', 'Failed'),
                    ('unknown', 'Delivery unknown - check provider'),
                    ('duplicate', 'Skipped duplicate number'),
                ],
                default='pending',
                max_length=10,
            ),
        ),
    ]
