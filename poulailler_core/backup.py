import json

from django.core import serializers
from django.core.management.color import no_style
from django.db import connection, transaction
from django.utils import timezone

from .models import (
    Batch,
    Expense,
    ExpenseCategory,
    ExpenseFunding,
    FeedConsumption,
    FeedFormula,
    FeedFormulaItem,
    FeedInventory,
    FeedPreparation,
    FeedPreparationItem,
    Mortality,
    ProphylaxisProgram,
    Sale,
    TreatmentLog,
)

# Strict topological order for insertion (parents before children)
BACKUP_MODELS = [
    Batch,
    ExpenseCategory,
    ProphylaxisProgram,
    FeedFormula,
    FeedFormulaItem,
    Expense,
    ExpenseFunding,
    Mortality,
    FeedInventory,
    FeedConsumption,
    TreatmentLog,
    Sale,
    FeedPreparation,
    FeedPreparationItem,
]

# Strict topological order for deletion (children before parents)
DELETE_ORDER_MODELS = [
    FeedPreparationItem,
    FeedPreparation,
    FeedFormulaItem,
    FeedFormula,
    Sale,
    TreatmentLog,
    FeedConsumption,
    ExpenseFunding,
    FeedInventory,
    Mortality,
    Expense,
    ProphylaxisProgram,
    ExpenseCategory,
    Batch,
]

ALLOWED_MODEL_LABELS = {m._meta.label_lower for m in BACKUP_MODELS}


def get_current_data_counts():
    return [
        {"name": "Lots", "model": "Batch", "count": Batch.objects.count(), "icon": "bi-collection"},
        {"name": "Ventes", "model": "Sale", "count": Sale.objects.count(), "icon": "bi-cart-check"},
        {"name": "Dépenses", "model": "Expense", "count": Expense.objects.count(), "icon": "bi-wallet2"},
        {"name": "Financements / Prêteurs", "model": "ExpenseFunding", "count": ExpenseFunding.objects.count(), "icon": "bi-safe2"},
        {"name": "Réceptions Stocks", "model": "FeedInventory", "count": FeedInventory.objects.count(), "icon": "bi-box-seam"},
        {"name": "Distributions Aliment", "model": "FeedConsumption", "count": FeedConsumption.objects.count(), "icon": "bi-basket2"},
        {"name": "Mortalités", "model": "Mortality", "count": Mortality.objects.count(), "icon": "bi-heart-pulse"},
        {"name": "Programmes & Soins", "model": "TreatmentLog", "count": TreatmentLog.objects.count(), "icon": "bi-shield-plus"},
        {"name": "Formules & Provende", "model": "FeedPreparation", "count": FeedPreparation.objects.count(), "icon": "bi-sliders2"},
    ]


def export_farm_data_json():
    """Serialize all poulailler_core records in topological order to a UTF-8 JSON string."""
    all_records = []
    counts = {}

    for model in BACKUP_MODELS:
        qs = model.objects.all().order_by("pk")
        counts[model.__name__] = qs.count()
        serialized = json.loads(serializers.serialize("json", qs))
        all_records.extend(serialized)

    payload = {
        "app": "gestion_chair",
        "version": 1,
        "exported_at": timezone.now().isoformat(),
        "counts": counts,
        "records": all_records,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def import_farm_data_json(raw_text):
    """
    Atomically replace all poulailler_core tables with the contents of an exported JSON backup.
    User accounts (auth_user) and sessions are preserved untouched.
    Database sequences (PostgreSQL) are automatically reset after import.
    """
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Fichier JSON invalide : {exc}") from exc

    if isinstance(payload, dict) and payload.get("app") == "gestion_chair" and isinstance(payload.get("records"), list):
        records = payload["records"]
    elif isinstance(payload, list):
        records = payload
    else:
        raise ValueError("Format de sauvegarde non reconnu. Utilisez un fichier exporté depuis Gestion Chair.")

    # Filter & validate all records BEFORE modifying the database
    for idx, rec in enumerate(records):
        if not isinstance(rec, dict) or "model" not in rec or "fields" not in rec:
            raise ValueError(f"Entrée invalide à l'index {idx} dans le fichier de sauvegarde.")
        if rec["model"].lower() not in ALLOWED_MODEL_LABELS:
            raise ValueError(f"Modèle non autorisé dans la sauvegarde : {rec['model']}")

    # Sort records according to topological parent-first order
    order_index = {m._meta.label_lower: idx for idx, m in enumerate(BACKUP_MODELS)}
    records_sorted = sorted(records, key=lambda r: (order_index[r["model"].lower()], r.get("pk") or 0))

    deserialized_objects = list(serializers.deserialize("json", json.dumps(records_sorted)))

    imported_counts = {m.__name__: 0 for m in BACKUP_MODELS}

    with transaction.atomic():
        # Clear existing poulailler_core data in reverse FK order
        for model in DELETE_ORDER_MODELS:
            model.objects.all().delete()

        # Insert all records with raw=True (DeserializedObject.save() uses save_base(raw=True))
        for obj in deserialized_objects:
            obj.save()
            model_name = obj.object.__class__.__name__
            imported_counts[model_name] = imported_counts.get(model_name, 0) + 1

        # Reset DB primary key sequences (essential on PostgreSQL / Vercel)
        sequence_sql = connection.ops.sequence_reset_sql(no_style(), BACKUP_MODELS)
        if sequence_sql:
            with connection.cursor() as cursor:
                for sql in sequence_sql:
                    cursor.execute(sql)

    return imported_counts
