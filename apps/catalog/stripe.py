"""Precios del catálogo leídos de Stripe.

Stripe es la fuente de verdad de lo que se cobra: cada producto con precio recurrente en euros
tiene un precio mensual y, si acaso, otro anual, con una cuota base y un precio por usuario que
puede bajar por tramos. Aquí se vuelcan al catálogo sin duplicar: se casa por id de Stripe, luego
por código y luego por nombre; solo se crea el producto si no existe de ninguna forma.

El código sale del metadato «code» del producto en Stripe o, si no lo tiene, de su nombre
(«Plataforma - Pro» → PLATAFORMA-PRO). Un nombre «<Familia> - <Plan>» coloca además el producto
en esa familia y, si el plan se llama View, Lite, Basic, Plus o Pro, le da su nivel.
"""
import hashlib
import json
import re
import urllib.parse
import urllib.request
from datetime import datetime, timezone as dt_timezone
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import BillingModel, Product, ProductFamily

TIER_LEVEL = {"VIEW": 0, "LITE": 1, "BASIC": 2, "PLUS": 3, "PRO": 4}
API = "https://api.stripe.com/v1/"


class StripeError(Exception):
    pass


def enabled():
    return bool(settings.STRIPE_SECRET_KEY)


def _request(path, params, post=False, idempotency_key=None):
    """Llama a Stripe. `params` es una lista de pares o un dict; en POST viaja en el cuerpo."""
    query = urllib.parse.urlencode(params, doseq=True)
    headers = {"Authorization": f"Bearer {settings.STRIPE_SECRET_KEY}"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    if post:
        request = urllib.request.Request(API + path, data=query.encode(), headers=headers, method="POST")
    else:
        request = urllib.request.Request(API + path + "?" + query, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.load(response)
    except urllib.error.HTTPError as err:
        try:
            message = json.load(err).get("error", {}).get("message")
        except Exception:
            message = None
        raise StripeError(message or f"Stripe respondió {err.code}") from err
    except OSError as err:
        raise StripeError(f"No se pudo conectar con Stripe: {err}") from err


def _get(path, params):
    return _request(path, params)


def _post(path, params, idempotency_key=None):
    return _request(path, params, post=True, idempotency_key=idempotency_key)


def fetch_prices():
    """Todos los precios recurrentes activos, con su producto y tramos."""
    prices, after = [], None
    while True:
        params = {"active": "true", "type": "recurring", "limit": 100, "expand[]": ["data.product", "data.tiers"]}
        if after:
            params["starting_after"] = after
        page = _get("prices", params)
        prices += page.get("data") or []
        if not page.get("has_more"):
            return prices
        after = prices[-1]["id"]


def _eur(cents):
    return None if cents is None else (Decimal(cents) / 100).quantize(Decimal("0.01"))


def catalog(prices):
    """{id de producto: {"product": {...}, "month": price, "year": price}} de los productos activos en euros."""
    found = {}
    for price in prices:
        product = price.get("product") or {}
        interval = (price.get("recurring") or {}).get("interval")
        if not (product.get("id") and (product.get("name") or "").strip() and product.get("active")
                and interval in ("month", "year") and price.get("currency") == "eur"):
            continue
        found.setdefault(product["id"], {"product": product})[interval] = price
    return found


def _code(product):
    """Código del catálogo: el metadato «code» de Stripe o el nombre en mayúsculas con guiones."""
    code = ((product.get("metadata") or {}).get("code") or "").strip()
    return (code or re.sub(r"[^A-Z0-9]+", "-", product["name"].upper()).strip("-"))[:40]


def _split(name):
    """«Plataforma - Pro» → ("Plataforma", "PRO"); sin guion no hay familia ni plan."""
    family, sep, tier = name.rpartition(" - ")
    return (family.strip(), tier.strip().upper()) if sep and family.strip() else ("", "")


def _base(price):
    """Cuota base del precio: importe fijo del primer tramo (o el unitario si no va por tramos)."""
    if not price:
        return None
    tiers = price.get("tiers") or []
    if tiers:
        return _eur(tiers[0].get("flat_amount") or tiers[0].get("unit_amount"))
    return _eur(price.get("unit_amount"))


def _user_tiers(month, year):
    rows = {}
    for interval, price in (("month", month), ("year", year)):
        for tier in (price or {}).get("tiers") or []:
            if tier.get("unit_amount"):
                rows.setdefault(tier.get("up_to"), {"up_to": tier.get("up_to")})[interval] = float(_eur(tier["unit_amount"]))
    return sorted(rows.values(), key=lambda r: (r["up_to"] is None, r["up_to"] or 0))


def _find(product):
    name = product["name"].strip()
    return (Product.objects.filter(stripe_product_id=product["id"]).first()
            or Product.objects.filter(stripe_product_id="", code__iexact=_code(product)).first()
            or Product.objects.filter(stripe_product_id="", name__iexact=name).first())


def _family(name):
    if not name:
        return None
    return ProductFamily.objects.filter(name__iexact=name).first() or ProductFamily.objects.create(name=name[:80])


@transaction.atomic
def sync(prices=None):
    """Vuelca los precios de Stripe al catálogo. Devuelve {"created": [...], "updated": [...], "same": [...]}."""
    if prices is None:
        if not enabled():
            raise StripeError("Falta STRIPE_SECRET_KEY en la configuración del servidor.")
        prices = fetch_prices()
    result = {"created": [], "updated": [], "same": []}
    now = timezone.now()
    for entry in sorted(catalog(prices).values(), key=lambda e: e["product"]["name"]):
        source = entry["product"]
        month, year = entry.get("month"), entry.get("year")
        values = {"price": _base(month), "price_annual": _base(year), "user_tiers": _user_tiers(month, year), "stripe_product_id": source["id"]}
        # la tarifa de un plan de Stripe data de cuando se creó allí su precio más reciente
        stamp = max((p["created"] for p in (month, year) if p and p.get("created")), default=None)
        stamp = datetime.fromtimestamp(stamp, tz=dt_timezone.utc) if stamp else now
        product = _find(source)
        if product is None:
            family, tier = _split(source["name"].strip())
            product = Product.objects.create(
                family=_family(family), code=_code(source), name=source["name"].strip()[:120],
                billing_model=BillingModel.MONTHLY, unit="mes", tier_level=TIER_LEVEL.get(tier), stripe_synced_at=now,
                description=source.get("description") or "", **values,
            )
            product.discount_from_annual()
            product.price_changed_at, product.keep_price_stamp = stamp, True
            product.save(update_fields=["annual_discount", "price_changed_at"])
            result["created"].append(product)
            continue
        changed = [k for k, v in values.items() if getattr(product, k) != v]
        for k in changed:
            setattr(product, k, values[k])
        product.discount_from_annual()
        product.stripe_synced_at = now
        if product.price_changed_at is None or set(changed) & set(Product.PRICE_FIELDS):
            product.price_changed_at = stamp
        product.keep_price_stamp = True
        product.save()
        result["updated" if changed else "same"].append(product)
    return result


# ------------------------------------------------------------------ subida de precios hacia Stripe
# En Stripe un precio no se edita: se crea otro, se pone por defecto en el producto y se archiva el
# anterior. Quien ya está suscrito sigue pagando el precio archivado hasta que se le migre.

def _raised(cents, factor):
    return None if cents is None else int((Decimal(cents) * factor).quantize(Decimal(1), ROUND_HALF_UP))


def plan_raise(product, factor):
    """Qué precios nuevos habría que crear en Stripe para subir `product` en `factor`. Solo lee.

    Devuelve {"product_id", "default_price", "prices": [{"old", "interval", "params", "rows"}], "token"}.
    """
    if not enabled():
        raise StripeError("Falta STRIPE_SECRET_KEY en la configuración del servidor.")
    if not product.stripe_product_id:
        raise StripeError("Este producto no está enlazado con Stripe.")
    page = _get("prices", {"product": product.stripe_product_id, "active": "true", "type": "recurring", "limit": 100,
                           "expand[]": ["data.product", "data.tiers"]})
    current = [p for p in page.get("data") or [] if p.get("currency") == "eur" and (p.get("recurring") or {}).get("interval") in ("month", "year")]
    if not current:
        raise StripeError("El producto no tiene precios recurrentes activos en Stripe.")
    plan = {"product_id": product.stripe_product_id, "default_price": None, "prices": []}
    for price in sorted(current, key=lambda p: p["recurring"]["interval"]):
        recurring, interval = price["recurring"], price["recurring"]["interval"]
        if any(row["interval"] == interval for row in plan["prices"]):
            raise StripeError(f"Hay más de un precio {'mensual' if interval == 'month' else 'anual'} activo en Stripe para este producto: archiva el que sobre antes de subirlo.")
        if recurring.get("usage_type") != "licensed" or price.get("transform_quantity") or price.get("custom_unit_amount") or price.get("currency_options"):
            raise StripeError("El precio de Stripe usa una modalidad (consumo medido, varias monedas…) que esta herramienta no sabe replicar: súbelo desde Stripe.")
        default = (price.get("product") or {}).get("default_price")
        plan["default_price"] = default["id"] if isinstance(default, dict) else default
        params = [("product", product.stripe_product_id), ("currency", "eur"), ("recurring[interval]", interval),
                  ("recurring[interval_count]", recurring.get("interval_count") or 1), ("billing_scheme", price.get("billing_scheme") or "per_unit"),
                  ("metadata[crm_replaces]", price["id"]), ("expand[]", "tiers")]
        params += [(f"metadata[{k}]", v) for k, v in (price.get("metadata") or {}).items() if k != "crm_replaces"]
        if price.get("nickname"):
            params.append(("nickname", price["nickname"]))
        if price.get("tax_behavior") in ("inclusive", "exclusive"):
            params.append(("tax_behavior", price["tax_behavior"]))
        label = "mes" if interval == "month" else "año"
        rows = []
        if price.get("billing_scheme") == "tiered":
            tiers = price.get("tiers") or []
            params.append(("tiers_mode", price["tiers_mode"]))
            for i, tier in enumerate(tiers):
                flat, unit = _raised(tier.get("flat_amount"), factor), _raised(tier.get("unit_amount"), factor)
                params.append((f"tiers[{i}][up_to]", tier["up_to"] or "inf"))
                if flat is not None:
                    params.append((f"tiers[{i}][flat_amount]", flat))
                if unit is not None:
                    params.append((f"tiers[{i}][unit_amount]", unit))
                if tier.get("unit_amount"):
                    rows.append({"label": f"Por usuario, {'hasta ' + str(tier['up_to']) if tier['up_to'] else 'más'} · {label}", "old": _eur(tier["unit_amount"]), "new": _eur(unit)})
            if tiers and (tiers[0].get("flat_amount") or tiers[0].get("unit_amount")):
                first = tiers[0]
                key = "flat_amount" if first.get("flat_amount") else "unit_amount"
                rows.insert(0, {"label": f"Cuota base · {label}", "old": _eur(first[key]), "new": _eur(_raised(first[key], factor))})
        else:
            unit = _raised(price.get("unit_amount"), factor)
            params.append(("unit_amount", unit))
            rows.append({"label": f"Precio · {label}", "old": _eur(price.get("unit_amount")), "new": _eur(unit)})
        plan["prices"].append({"old": price["id"], "interval": interval, "params": params, "rows": rows})
    # huella de lo que se va a crear: lo que el usuario confirma es exactamente lo que se aplica
    plan["token"] = hashlib.sha256(json.dumps([[p["old"], p["params"]] for p in plan["prices"]], sort_keys=True, default=str).encode()).hexdigest()[:32]
    return plan


def apply_raise(product, plan, nonce=""):
    """Publica en Stripe los precios de `plan` y deja el catálogo con lo que Stripe ha guardado.

    Primero crea todos los precios nuevos; solo si salen bien cambia el precio por defecto y archiva
    los anteriores. Si falla una creación, archiva lo que hubiera creado y no toca lo que había.
    """
    created = []
    try:
        for item in plan["prices"]:
            created.append(_post("prices", item["params"], idempotency_key=f"crm-raise-{plan['token']}-{nonce}-{item['interval']}"))
    except StripeError:
        for price in created:
            try:
                _post(f"prices/{price['id']}", {"active": "false"})
            except StripeError:
                pass
        raise
    by_interval = {item["interval"]: price for item, price in zip(plan["prices"], created)}
    replaced = {item["old"]: price["id"] for item, price in zip(plan["prices"], created)}
    try:
        if plan["default_price"] in replaced:  # un precio por defecto no se puede archivar: antes se releva
            _post(f"products/{plan['product_id']}", {"default_price": replaced[plan["default_price"]]})
        for old in replaced:
            _post(f"prices/{old}", {"active": "false"})
    except StripeError as err:
        raise StripeError(f"Los precios nuevos ya están creados en Stripe, pero no se pudieron archivar los anteriores ({err}). "
                          "Archívalos a mano en Stripe y pulsa «Precios de Stripe» para traer los nuevos.") from err
    month, year = by_interval.get("month"), by_interval.get("year")
    if month:
        product.price = _base(month)
    if year:
        product.price_annual = _base(year)
    product.user_tiers = _user_tiers(month, year)
    product.discount_from_annual()
    product.stripe_synced_at = timezone.now()
    return replaced
