from django.db import migrations, models


def remove_duplicate_checkout_tokens(apps, schema_editor):
    """Remove duplicate orders with the same checkout_token.

    This function keeps the oldest order (by created_at) and deletes all other
    orders with the same non-empty checkout_token.
    """
    Order = apps.get_model("order", "Order")

    duplicate_tokens = (
        Order.objects
        .exclude(checkout_token="")
        .values("checkout_token")
        .annotate(token_count=models.Count("id"))
        .filter(token_count__gt=1)
        .values_list("checkout_token", flat=True)
    )

    for token in duplicate_tokens:
        orders = (
            Order.objects
            .filter(checkout_token=token)
            .order_by("created_at", "id")
        )
        if orders.exists():
            keep_order = orders.first()
            orders.exclude(pk=keep_order.pk).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0221_remove_digital_orderevents"),
    ]

    operations = [
        migrations.RunPython(
            remove_duplicate_checkout_tokens,
            reverse_code=migrations.RunPython.noop,
        ),
        migrations.AddConstraint(
            model_name="order",
            constraint=models.UniqueConstraint(
                fields=["checkout_token"],
                name="order_checkout_token_unique_idx",
                condition=~models.Q(checkout_token=""),
            ),
        ),
    ]
