from collections import defaultdict
import copy
import json
from pathlib import Path

from django.conf import settings
from django.core import serializers
from django.core.management.color import no_style
from django.db import connections, transaction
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
MODEL_BY_LABEL = {m._meta.label_lower: m for m in BACKUP_MODELS}
ORDER_INDEX = {m._meta.label_lower: idx for idx, m in enumerate(BACKUP_MODELS)}

# Natural unique keys to avoid unique constraint collisions on concurrent creation
UNIQUE_KEY_FIELDS = {
    "poulailler_core.batch": ("name",),
    "poulailler_core.expensecategory": ("name",),
    "poulailler_core.feedformula": ("name",),
}

SNAPSHOT_PATH = Path(settings.BASE_DIR) / "last_sync_snapshot.json"
SYNC_LOGS_DIR = Path(settings.BASE_DIR) / "sync_logs"
SYNC_LOG_FILE = SYNC_LOGS_DIR / "sync.log"


def get_current_data_counts(using="default"):
    return [
        {"name": "Lots", "model": "Batch", "count": Batch.objects.using(using).count(), "icon": "bi-collection"},
        {"name": "Ventes", "model": "Sale", "count": Sale.objects.using(using).count(), "icon": "bi-cart-check"},
        {"name": "Dépenses", "model": "Expense", "count": Expense.objects.using(using).count(), "icon": "bi-wallet2"},
        {"name": "Financements / Prêteurs", "model": "ExpenseFunding", "count": ExpenseFunding.objects.using(using).count(), "icon": "bi-safe2"},
        {"name": "Réceptions Stocks", "model": "FeedInventory", "count": FeedInventory.objects.using(using).count(), "icon": "bi-box-seam"},
        {"name": "Distributions Aliment", "model": "FeedConsumption", "count": FeedConsumption.objects.using(using).count(), "icon": "bi-basket2"},
        {"name": "Mortalités", "model": "Mortality", "count": Mortality.objects.using(using).count(), "icon": "bi-heart-pulse"},
        {"name": "Programmes & Soins", "model": "TreatmentLog", "count": TreatmentLog.objects.using(using).count(), "icon": "bi-shield-plus"},
        {"name": "Formules & Provende", "model": "FeedPreparation", "count": FeedPreparation.objects.using(using).count(), "icon": "bi-sliders2"},
    ]


def export_farm_records(using="default"):
    """Serialize all poulailler_core records from a given DB alias to a list of dicts."""
    all_records = []
    counts = {}

    for model in BACKUP_MODELS:
        qs = model.objects.using(using).all().order_by("pk")
        counts[model.__name__] = qs.count()
        serialized = json.loads(serializers.serialize("json", qs))
        all_records.extend(serialized)

    return all_records, counts


def export_farm_data_json(using="default"):
    """Serialize all poulailler_core records in topological order to a UTF-8 JSON string."""
    all_records, counts = export_farm_records(using=using)
    payload = {
        "app": "gestion_chair",
        "version": 1,
        "exported_at": timezone.now().isoformat(),
        "counts": counts,
        "records": all_records,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def import_farm_records(records, using="default"):
    """
    Atomically and rapidly replace all poulailler_core tables on `using` DB alias.
    Uses TRUNCATE (on PostgreSQL) and bulk_create (1 SQL query per model).
    """
    for idx, rec in enumerate(records):
        if not isinstance(rec, dict) or "model" not in rec or "fields" not in rec:
            raise ValueError(f"Entrée invalide à l'index {idx} dans le fichier de sauvegarde.")
        if rec["model"].lower() not in ALLOWED_MODEL_LABELS:
            raise ValueError(f"Modèle non autorisé dans la sauvegarde : {rec['model']}")

    records_sorted = sorted(records, key=lambda r: (ORDER_INDEX[r["model"].lower()], r.get("pk") or 0))
    deserialized_objects = list(serializers.deserialize("json", json.dumps(records_sorted), using=using))

    instances_by_model = defaultdict(list)
    for deserialized in deserialized_objects:
        obj = deserialized.object
        instances_by_model[obj.__class__].append(obj)

    imported_counts = {m.__name__: 0 for m in BACKUP_MODELS}
    conn = connections[using]

    with transaction.atomic(using=using):
        if conn.vendor == "postgresql":
            quoted_tables = ", ".join(conn.ops.quote_name(m._meta.db_table) for m in BACKUP_MODELS)
            with conn.cursor() as cursor:
                cursor.execute(f"TRUNCATE TABLE {quoted_tables} RESTART IDENTITY CASCADE;")
        else:
            for model in DELETE_ORDER_MODELS:
                model.objects.using(using).all().delete()

        for model in BACKUP_MODELS:
            objs = instances_by_model.get(model)
            if objs:
                model.objects.using(using).bulk_create(objs, batch_size=500)
                imported_counts[model.__name__] = len(objs)

        sequence_sql = conn.ops.sequence_reset_sql(no_style(), BACKUP_MODELS)
        if sequence_sql:
            with conn.cursor() as cursor:
                for sql in sequence_sql:
                    cursor.execute(sql)

    return imported_counts


def import_farm_data_json(raw_text, using="default"):
    """Parse a JSON backup string and import it into the target DB alias."""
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

    return import_farm_records(records, using=using)


IGNORED_COMPARE_FIELDS = {"created_at"}


def _normalize_fields(fields):
    """Canonical representation for comparing record fields reliably across SQLite and PostgreSQL."""
    cleaned = {k: v for k, v in fields.items() if k not in IGNORED_COMPARE_FIELDS}
    return json.dumps(cleaned, sort_keys=True, ensure_ascii=False)


def _fk_relations_map():
    """Return {child_model_label: [(fk_field_name, parent_model_label), ...]} for BACKUP_MODELS."""
    rels = defaultdict(list)
    for model in BACKUP_MODELS:
        child_label = model._meta.label_lower
        for field in model._meta.concrete_fields:
            if field.is_relation and field.related_model in BACKUP_MODELS:
                rels[child_label].append((field.name, field.related_model._meta.label_lower))
    return rels


def three_way_merge_records(base_records, local_records, remote_records, prefer="local"):
    """
    Bidirectional 3-way merge between Local and Remote using the last-synced Base snapshot.
    Handles:
    - Additions on either side (with automatic PK collision remapping + child FK rewriting)
    - Modifications on either side
    - Deletions on either side (propagated cleanly without resurrecting deleted rows!)
    - Concurrent modifications on the same record (resolved by `prefer`: 'local' or 'remote')
    Returns (merged_records, stats_dict).
    """
    base_map = {(r["model"].lower(), r["pk"]): r for r in (base_records or [])}
    local_map = {(r["model"].lower(), r["pk"]): r for r in (local_records or [])}
    remote_map = {(r["model"].lower(), r["pk"]): r for r in (remote_records or [])}

    fk_map = _fk_relations_map()
    remapped_remote_pks = {}  # (model_label, old_remote_pk) -> new_pk

    merged_by_model = defaultdict(dict)  # model_label -> {pk: record}
    unique_index_by_model = defaultdict(dict)  # model_label -> {unique_tuple: pk}

    stats = {
        "added_from_local": 0,
        "added_from_remote": 0,
        "updated_from_local": 0,
        "updated_from_remote": 0,
        "deleted_from_local": 0,
        "deleted_from_remote": 0,
        "conflicts_resolved": 0,
        "pk_collisions_remapped": 0,
    }

    def _register_merged(model_label, rec):
        merged_by_model[model_label][rec["pk"]] = rec
        uk_fields = UNIQUE_KEY_FIELDS.get(model_label)
        if uk_fields:
            uk = tuple(rec["fields"].get(f) for f in uk_fields)
            unique_index_by_model[model_label][uk] = rec["pk"]

    def _rewrite_remote_fks(model_label, rec):
        rec_copy = copy.deepcopy(rec)
        for fk_field, parent_label in fk_map.get(model_label, []):
            val = rec_copy["fields"].get(fk_field)
            if val is not None and (parent_label, val) in remapped_remote_pks:
                rec_copy["fields"][fk_field] = remapped_remote_pks[(parent_label, val)]
        return rec_copy

    def _next_pk(model_label):
        pks = set(merged_by_model[model_label].keys())
        pks.update(pk for (m, pk) in local_map.keys() if m == model_label)
        pks.update(pk for (m, pk) in remote_map.keys() if m == model_label)
        pks.update(pk for (m, pk) in base_map.keys() if m == model_label)
        return (max(pks) if pks else 0) + 1

    # Process models in strict parent-first topological order so parent PK remaps propagate to children
    for model in BACKUP_MODELS:
        m_label = model._meta.label_lower
        base_pks = {pk for (m, pk) in base_map if m == m_label}
        local_pks = {pk for (m, pk) in local_map if m == m_label}
        remote_pks = {pk for (m, pk) in remote_map if m == m_label}

        # 1. Existing keys present in Base
        for pk in sorted(base_pks):
            b_rec = base_map[(m_label, pk)]
            l_rec = local_map.get((m_label, pk))
            r_rec = remote_map.get((m_label, pk))

            b_norm = _normalize_fields(b_rec["fields"])
            l_norm = _normalize_fields(l_rec["fields"]) if l_rec else None
            r_norm = _normalize_fields(r_rec["fields"]) if r_rec else None

            if l_rec and r_rec:
                if l_norm == r_norm:
                    _register_merged(m_label, copy.deepcopy(l_rec))
                elif l_norm == b_norm:
                    _register_merged(m_label, _rewrite_remote_fks(m_label, r_rec))
                    stats["updated_from_remote"] += 1
                elif r_norm == b_norm:
                    _register_merged(m_label, copy.deepcopy(l_rec))
                    stats["updated_from_local"] += 1
                else:
                    # Both modified the same existing record
                    stats["conflicts_resolved"] += 1
                    chosen = copy.deepcopy(l_rec) if prefer == "local" else _rewrite_remote_fks(m_label, r_rec)
                    _register_merged(m_label, chosen)
            elif l_rec and not r_rec:
                # Deleted on Remote
                if l_norm == b_norm:
                    stats["deleted_from_remote"] += 1
                else:
                    # Modified locally while deleted remotely -> preserve the edit
                    stats["conflicts_resolved"] += 1
                    _register_merged(m_label, copy.deepcopy(l_rec))
            elif r_rec and not l_rec:
                # Deleted on Local
                if r_norm == b_norm:
                    stats["deleted_from_local"] += 1
                else:
                    # Modified remotely while deleted locally -> preserve the edit
                    stats["conflicts_resolved"] += 1
                    _register_merged(m_label, _rewrite_remote_fks(m_label, r_rec))
            else:
                # Deleted on both sides -> stays deleted
                pass

        # 2. Newly added records on Local (not in Base)
        new_local_pks = sorted(local_pks - base_pks)
        for pk in new_local_pks:
            l_rec = copy.deepcopy(local_map[(m_label, pk)])
            _register_merged(m_label, l_rec)
            # Only count as added from local if not identically present on remote
            r_same = remote_map.get((m_label, pk))
            if not r_same or _normalize_fields(r_same["fields"]) != _normalize_fields(l_rec["fields"]):
                stats["added_from_local"] += 1

        # 3. Newly added records on Remote (not in Base)
        new_remote_pks = sorted(remote_pks - base_pks)
        for pk in new_remote_pks:
            r_rec = _rewrite_remote_fks(m_label, remote_map[(m_label, pk)])

            # Check if identical record already exists at same PK from Local (e.g. first sync without base)
            existing_same_pk = merged_by_model[m_label].get(pk)
            if existing_same_pk and _normalize_fields(existing_same_pk["fields"]) == _normalize_fields(r_rec["fields"]):
                continue

            # Check natural unique key collision (e.g. same ExpenseCategory name created on both sides)
            uk_fields = UNIQUE_KEY_FIELDS.get(m_label)
            if uk_fields:
                uk = tuple(r_rec["fields"].get(f) for f in uk_fields)
                if uk in unique_index_by_model[m_label]:
                    target_pk = unique_index_by_model[m_label][uk]
                    if target_pk != pk:
                        remapped_remote_pks[(m_label, pk)] = target_pk
                    continue

            # Check PK collision with a different record added on Local -> remap Remote record to next free PK!
            if pk in merged_by_model[m_label]:
                new_pk = _next_pk(m_label)
                remapped_remote_pks[(m_label, pk)] = new_pk
                r_rec["pk"] = new_pk
                stats["pk_collisions_remapped"] += 1

            _register_merged(m_label, r_rec)
            stats["added_from_remote"] += 1

    # Prune any orphaned child records whose parent was deleted on the other side
    # (in strict parent-first order)
    valid_pks_by_model = {m: set(recs.keys()) for m, recs in merged_by_model.items()}
    for model in BACKUP_MODELS:
        m_label = model._meta.label_lower
        fks = fk_map.get(m_label, [])
        if not fks:
            continue
        to_remove = []
        for pk, rec in merged_by_model[m_label].items():
            for fk_field, parent_label in fks:
                val = rec["fields"].get(fk_field)
                if val is not None and val not in valid_pks_by_model.get(parent_label, set()):
                    field_obj = model._meta.get_field(fk_field)
                    if field_obj.null:
                        rec["fields"][fk_field] = None
                    else:
                        to_remove.append(pk)
                        break
        for pk in to_remove:
            merged_by_model[m_label].pop(pk, None)
            valid_pks_by_model[m_label].discard(pk)

    # Deduplicate TreatmentLog unique constraint (batch, program, target_day) if needed
    seen_treatments = set()
    dup_t_pks = []
    for pk, rec in list(merged_by_model.get("poulailler_core.treatmentlog", {}).items()):
        key = (rec["fields"].get("batch"), rec["fields"].get("program"), rec["fields"].get("target_day"))
        if key[1] is not None:
            if key in seen_treatments:
                dup_t_pks.append(pk)
            else:
                seen_treatments.add(key)
    for pk in dup_t_pks:
        merged_by_model["poulailler_core.treatmentlog"].pop(pk, None)

    merged_records = []
    for model in BACKUP_MODELS:
        m_label = model._meta.label_lower
        for pk in sorted(merged_by_model[m_label].keys()):
            merged_records.append(merged_by_model[m_label][pk])

    return merged_records, stats


def _records_signature(records):
    sorted_recs = sorted(records, key=lambda r: (ORDER_INDEX[r["model"].lower()], r.get("pk") or 0))
    normalized = [
        {
            "model": r["model"].lower(),
            "pk": r["pk"],
            "fields": {k: v for k, v in r["fields"].items() if k not in IGNORED_COMPARE_FIELDS},
        }
        for r in sorted_recs
    ]
    return json.dumps(normalized, sort_keys=True, ensure_ascii=False)


def _append_sync_log(message):
    try:
        SYNC_LOGS_DIR.mkdir(parents=True, exist_ok=True)
        ts = timezone.localtime().strftime("%Y-%m-%d %H:%M:%S")
        with SYNC_LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {message}\n")
    except Exception:
        pass


def get_recent_sync_logs(limit=10):
    if not SYNC_LOG_FILE.exists():
        return []
    try:
        lines = SYNC_LOG_FILE.read_text(encoding="utf-8").splitlines()
        return list(reversed(lines[-limit:]))
    except Exception:
        return []


def sync_local_and_remote(prefer="local", direction="both"):
    """
    Synchronize local SQLite ('default') and remote Supabase PostgreSQL ('remote').
    - direction='both': true 3-way bidirectional merge (adds, edits, deletes in both directions)
    - direction='push': force local -> remote
    - direction='pull': force remote -> local
    """
    if "remote" not in settings.DATABASES:
        raise RuntimeError(
            "La variable REMOTE_DATABASE_URL n'est pas configurée dans le fichier .env."
        )

    local_records, _ = export_farm_records(using="default")
    remote_records, _ = export_farm_records(using="remote")

    local_sig = _records_signature(local_records)
    remote_sig = _records_signature(remote_records)

    base_records = None
    if SNAPSHOT_PATH.exists():
        try:
            snap_data = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
            base_records = snap_data.get("records", [])
        except Exception:
            base_records = None

    if direction == "push":
        merged_records = local_records
        stats = {"mode": "push"}
    elif direction == "pull":
        merged_records = remote_records
        stats = {"mode": "pull"}
    else:
        if local_sig == remote_sig:
            # Already 100% identical! Just ensure baseline snapshot is saved.
            _save_snapshot(local_records)
            _append_sync_log("Synchronisation vérifiée : local et en ligne déjà identiques (0 modification).")
            return {
                "changed": False,
                "local_updated": False,
                "remote_updated": False,
                "total_records": len(local_records),
                "stats": {},
            }
        merged_records, stats = three_way_merge_records(
            base_records=base_records or [],
            local_records=local_records,
            remote_records=remote_records,
            prefer=prefer,
        )

    merged_sig = _records_signature(merged_records)
    local_needs_update = (merged_sig != local_sig)
    remote_needs_update = (merged_sig != remote_sig)

    # Save rolling pre-sync safety snapshots before writing anything
    if local_needs_update or remote_needs_update:
        SYNC_LOGS_DIR.mkdir(parents=True, exist_ok=True)
        (SYNC_LOGS_DIR / "last_local_before_sync.json").write_text(
            json.dumps({"app": "gestion_chair", "records": local_records}, ensure_ascii=False),
            encoding="utf-8",
        )
        (SYNC_LOGS_DIR / "last_remote_before_sync.json").write_text(
            json.dumps({"app": "gestion_chair", "records": remote_records}, ensure_ascii=False),
            encoding="utf-8",
        )

    if remote_needs_update:
        import_farm_records(merged_records, using="remote")
    if local_needs_update:
        import_farm_records(merged_records, using="default")

    _save_snapshot(merged_records)

    summary_msg = (
        f"Synchro réussie ({direction}) · {len(merged_records)} enregistrements "
        f"| Local mis à jour: {'Oui' if local_needs_update else 'Non'} "
        f"| En ligne mis à jour: {'Oui' if remote_needs_update else 'Non'} "
        f"| Détails: {stats}"
    )
    _append_sync_log(summary_msg)

    return {
        "changed": local_needs_update or remote_needs_update,
        "local_updated": local_needs_update,
        "remote_updated": remote_needs_update,
        "total_records": len(merged_records),
        "stats": stats,
    }


def _save_snapshot(records):
    SNAPSHOT_PATH.write_text(
        json.dumps(
            {
                "app": "gestion_chair",
                "version": 1,
                "synced_at": timezone.now().isoformat(),
                "records": records,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
