from decimal import ROUND_HALF_UP, Decimal

from django.db import migrations, models


def fill(apps, schema_editor):
    """Deduce el descuento de los precios que ya había; quien no tenía anual pasa a 12 mensualidades."""
    Product = apps.get_model("catalog", "Product")
    cent = Decimal("0.01")
    for product in Product.objects.filter(billing_model="monthly", price__isnull=False):
        if product.price and product.price_annual is not None:
            discount = (1 - product.price_annual / (product.price * 12)) * 100
            product.annual_discount = min(max(discount, Decimal(0)), Decimal(100)).quantize(cent, ROUND_HALF_UP)
            if discount < 0:  # anual más caro que 12 meses: se deja en 12 meses
                product.price_annual = (product.price * 12).quantize(cent)
        else:
            product.price_annual = (product.price * 12).quantize(cent)
        product.save(update_fields=["annual_discount", "price_annual"])


class Migration(migrations.Migration):
    dependencies = [("catalog", "0002_stripe_prices")]

    operations = [
        migrations.AddField(
            model_name="product", name="annual_discount",
            field=models.DecimalField(decimal_places=2, default=0, help_text="El precio anual es 12 meses menos este descuento.", max_digits=5,
                                      verbose_name="descuento por pago anual %"),
        ),
        migrations.RunPython(fill, migrations.RunPython.noop),
    ]
