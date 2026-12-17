from decimal import Decimal

from django.core.validators import MinValueValidator
from django.db import models


class Region(models.TextChoices):
    TEL_AVIV = "tel_aviv", "תל אביב"
    JERUSALEM = "jerusalem", "ירושלים"
    HAIFA = "haifa", "חיפה"
    SOUTH = "south", "דרום"
    NORTH = "north", "צפון"
    CENTER = "center", "מרכז"


class Unit(models.TextChoices):
    KG = "kg", "ק\"ג"
    GRAM = "gram", "גרם"
    UNIT = "unit", "יחידה"
    BOX = "box", "ארגז"
    BUNDLE = "bundle", "אגודה"
    PACK = "pack", "חבילה"


class Product(models.Model):
    name = models.CharField(max_length=100, unique=True)
    unit = models.CharField(max_length=10, choices=Unit.choices, default=Unit.KG)

    def __str__(self):
        return f"{self.name} ({self.get_unit_display()})"


class ProductAlias(models.Model):
    """
    Admin-managed synonym for a catalog product, e.g. "בצל לבן" -> the
    canonical "בצל יבש". Consulted by apps/catalog/product_matcher.py
    alongside the static data/product_aliases.json file (this table wins on
    a conflict, since it's the one an admin can actually change without a
    deploy).
    """
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="aliases")
    alias = models.CharField(max_length=100, unique=True)

    def __str__(self):
        return f"{self.alias} -> {self.product.name}"


class Supplier(models.Model):
    name = models.CharField(max_length=255)
    phone = models.CharField(max_length=20, unique=True)
    whatsapp_number = models.CharField(max_length=20, unique=True)
    region = models.CharField(max_length=50, choices=Region.choices)
    minimum_order = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(Decimal("0"))],
    )
    blocked_until = models.DateTimeField(
        null=True, blank=True,
        help_text="Excluded from new order assignment/reroute until this time "
                   "(e.g. after cancelling an order) — set automatically, not by an admin form.",
    )

    def __str__(self):
        return self.name


class SupplierProduct(models.Model):
    supplier = models.ForeignKey(Supplier, on_delete=models.CASCADE, related_name="products")
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="supplier_prices")
    price_per_unit = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("supplier", "product")

    def __str__(self):
        return f"{self.supplier.name} - {self.product.name}: ₪{self.price_per_unit}"


class ProductRequest(models.Model):
    """
    A supplier named a product that is not in the catalog and said it is new. Nothing is created until the
    admin approves it on WhatsApp (see apps/catalog/product_requests.py): then the product is added and the
    supplier's price for it is set.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "ממתין"
        APPROVED = "approved", "אושר"
        REJECTED = "rejected", "נדחה"

    supplier = models.ForeignKey(Supplier, on_delete=models.CASCADE, related_name="product_requests")
    name = models.CharField(max_length=100, help_text="As the supplier wrote it")
    price = models.DecimalField(max_digits=10, decimal_places=2)
    unit = models.CharField(max_length=10, choices=Unit.choices, default=Unit.KG)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    final_name = models.CharField(max_length=100, blank=True, help_text="The name the admin approved")
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.name} ({self.supplier}) — {self.get_status_display()}"
