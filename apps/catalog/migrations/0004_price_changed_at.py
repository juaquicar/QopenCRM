from django.db import migrations, models
from django.db.models import F


def fill(apps, schema_editor):
    """Lo más cercano que se sabe: la última vez que se guardó el producto. Los de Stripe se fechan al sincronizar."""
    Product = apps.get_model("catalog", "Product")
    Product.objects.filter(price__isnull=False, stripe_product_id="").update(price_changed_at=F("updated_at"))


class Migration(migrations.Migration):
    dependencies = [("catalog", "0003_annual_discount")]

    operations = [
        migrations.AddField(model_name="product", name="price_changed_at",
                            field=models.DateTimeField(blank=True, editable=False, null=True, verbose_name="tarifa modificada el")),
        migrations.RunPython(fill, migrations.RunPython.noop),
    ]
