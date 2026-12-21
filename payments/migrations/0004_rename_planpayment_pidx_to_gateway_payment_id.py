from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("payments", "0003_organizationsubscription_planpayment"),
    ]

    operations = [
        migrations.RenameField(
            model_name="planpayment",
            old_name="pidx",
            new_name="gateway_payment_id",
        ),
    ]
