# Copyright (c) 2026, Designsmith and contributors
# For license information, please see license.txt
"""
Pemo "Ready for export" -> one draft Journal Entry per transaction.

The Journal Entry counterpart of pec_sync.py, for sites that book Pemo spend
straight into the ledger (Technomak) instead of through a Petty Expense Claim
(Designsmith). Pemo Settings -> Sync To picks which one runs.

Each JE is left as a draft (or moved to Pemo Settings' JE Workflow State) for
accounts to review, correct and submit. Nothing is submitted here.

Purchase:            Dr expense (net)  Dr input VAT   Cr Pemo wallet (gross)
Refund / cashback:   the same lines, sides swapped.

Order of writes per transaction: insert JE -> attach receipts -> commit ->
PATCH Pemo "markAsExported". A crash between commit and PATCH leaves the JE
in ERPNext and the record still "ready" in Pemo; the next run sees the id
already has a JE and just confirms it. Nothing is booked twice.
"""

import frappe
from frappe import _
from frappe.utils import flt, now_datetime
from frappe.utils.synchronization import LockTimeoutError, filelock

from pemo_sync import importer, posting
from pemo_sync.client import PemoClient

JE = "Journal Entry"


# --------------------------------------------------------------------------- #
# Entry points
# --------------------------------------------------------------------------- #
def enqueue_sync(user=None):
    frappe.enqueue(
        "pemo_sync.je_sync.run_sync",
        queue="long",
        timeout=3600,
        job_id="pemo_je_sync",
        deduplicate=True,
        enqueue_after_commit=True,
        user=user,
    )


def run_sync(user=None):
    """One sync pass. Never raises: the outcome goes to Pemo Settings' status fields."""
    try:
        with filelock("pemo_je_sync", timeout=1):
            status = _sync()
    except LockTimeoutError:
        status = "Skipped: a previous sync is still running."
    except Exception as e:
        frappe.db.rollback()
        frappe.log_error(frappe.get_traceback(), "Pemo → Journal Entry sync failed")
        status = f"ERROR: {str(e)[:400]}"

    frappe.db.set_single_value("Pemo Settings", {"last_sync_run": now_datetime(), "last_sync_status": status})
    frappe.db.commit()
    if user:
        frappe.publish_realtime("pemo_pec_sync_done", {"message": status}, user=user)
    return status


def check_settings(settings):
    missing = [
        label
        for field, label in (
            ("company", "Company"),
            ("pemo_account", "Pemo Wallet Account"),
            ("sync_from_date", "Sync From Date"),
            ("default_expense_account", "Default Expense Account"),
        )
        if not settings.get(field)
    ]
    if (settings.get("default_vat_applicable") == "Yes") and not settings.get("input_vat_account"):
        missing.append("Input VAT Account (Default VAT Applicable is Yes)")
    if missing:
        frappe.throw(_("Pemo Settings is missing: {0}").format(", ".join(missing)))


# --------------------------------------------------------------------------- #
# The pass
# --------------------------------------------------------------------------- #
def _sync():
    settings = frappe.get_single("Pemo Settings")
    check_settings(settings)
    client = PemoClient(settings)
    currency = frappe.get_cached_value("Company", settings.company, "default_currency")
    start_iso, end_iso = importer.utc_window(settings.sync_from_date, now_datetime().date())
    target_state = posting._target_workflow_state(settings)

    booked = _jes_by_transaction()
    in_imports = _ids_in_live_imports()
    counts = {"created": 0, "reconfirmed": 0, "skipped": 0, "held": 0, "failed": 0}
    notes = []

    for page in client.iter_transaction_pages(start_iso, end_iso, "readyToExport"):
        confirm = []
        for txn in page:
            txn_id = txn.get("id")
            if not txn_id or (txn.get("exportStatus") or "ready") != "ready":
                continue

            if txn_id in booked:
                je_name, receipts_pending = booked[txn_id]
                if receipts_pending and not _retry_receipts(je_name, txn):
                    counts["held"] += 1
                    continue
                counts["reconfirmed"] += 1
                confirm.append(txn_id)
                continue

            if txn_id in in_imports:
                counts["held"] += 1
                notes.append(f"{txn_id} ({txn.get('merchant')}): already in {in_imports[txn_id]}, not booked")
                continue

            reason = importer._skip_reason(txn, settings, currency)
            if reason:
                notes.append(f"{txn_id} ({txn.get('merchant') or txn.get('transactionType')}): {reason}")
                if "currency" in reason:
                    counts["held"] += 1  # left "ready" in Pemo for a person to handle
                else:
                    counts["skipped"] += 1
                    confirm.append(txn_id)  # declined / top-up: nothing to book, stop it recurring
                continue

            try:
                je_name, receipts_ok, row_notes = _create_journal_entry(txn, settings, currency, target_state)
                frappe.db.commit()
            except Exception as e:
                frappe.db.rollback()
                frappe.log_error(frappe.get_traceback(), f"Pemo transaction {txn_id} → Journal Entry failed")
                counts["failed"] += 1
                notes.append(f"{txn_id}: FAILED {str(e)[:160]}")
                continue

            booked[txn_id] = (je_name, not receipts_ok)
            counts["created"] += 1
            notes.extend(f"{je_name}: {n}" for n in row_notes)
            if receipts_ok:
                confirm.append(txn_id)
            else:
                counts["held"] += 1
                notes.append(f"{txn_id} → {je_name}: receipt download failed, retried next run")

        if confirm:
            client.mark_transactions_exported(confirm)

    status = (
        f"OK: {counts['created']} journal entr{'y' if counts['created'] == 1 else 'ies'} created (draft), "
        f"{counts['reconfirmed']} re-confirmed, {counts['skipped']} skipped, {counts['held']} held, {counts['failed']} failed"
    )
    if notes:
        status += "\n" + "\n".join(notes[:40]) + ("\n…" if len(notes) > 40 else "")
    return status


def _jes_by_transaction():
    """{Pemo transaction id: (JE name, receipts pending)} for draft and submitted JEs."""
    fields = ["name", "pemo_transaction_id"]
    has_pending = frappe.db.has_column(JE, "pemo_receipt_pending")
    if has_pending:
        fields.append("pemo_receipt_pending")
    rows = frappe.get_all(
        JE,
        filters={"pemo_transaction_id": ["is", "set"], "docstatus": ["<", 2]},
        fields=fields,
        order_by="creation asc",
    )
    return {r.pemo_transaction_id: (r.name, bool(has_pending and r.pemo_receipt_pending)) for r in rows}


def _ids_in_live_imports():
    rows = frappe.get_all(
        importer.ROW_DOCTYPE,
        filters={"parenttype": importer.IMPORT_DOCTYPE, "docstatus": ["<", 2], "pemo_transaction_id": ["is", "set"]},
        fields=["pemo_transaction_id", "parent"],
    )
    return {r.pemo_transaction_id: r.parent for r in rows}


# --------------------------------------------------------------------------- #
# Building a Journal Entry
# --------------------------------------------------------------------------- #
def _create_journal_entry(txn, settings, currency, target_state):
    """Insert a draft JE for txn. Returns (name, receipts_ok, notes)."""
    values, notes = journal_entry_values(txn, settings, currency)
    je = frappe.get_doc({"doctype": JE, **values})
    je.flags.ignore_permissions = True
    je.insert()
    if target_state and target_state != (je.get("workflow_state") or "Draft"):
        je.workflow_state = target_state
        je.save()

    receipts_ok = True
    if settings.download_receipts and txn.get("receipts"):
        _urls, failed = importer._store_receipts(je, txn)
        receipts_ok = not failed
        if failed and frappe.db.has_column(JE, "pemo_receipt_pending"):
            je.db_set("pemo_receipt_pending", 1, update_modified=False)
    return je.name, receipts_ok, notes


def journal_entry_values(txn, settings, currency):
    """(Journal Entry field values, notes) for one Pemo transaction."""
    rows = importer.build_rows(txn, settings.company, currency)
    first = rows[0]
    notes = []

    amount_note = importer.pemo_amount(txn)[1]
    if amount_note:
        notes.append(amount_note)
    if not all(r.get("expense_account") for r in rows):
        notes.append(f"no category in Pemo for {first.get('supplier') or first.get('merchant')}: booked to the default expense account")
    for r in rows:
        if r.get("project") and frappe.db.get_value("Project", r["project"], "company") != settings.company:
            notes.append(f"Pemo project {r['project']} belongs to another company, left off")
            r["project"] = None
    unmatched = {r.get("pemo_project") for r in rows if r.get("pemo_project") and not r.get("project")}
    if unmatched:
        notes.append("Pemo project not found in ERPNext: " + ", ".join(sorted(unmatched)))

    is_credit = bool(first.get("is_credit"))
    wallet_side, expense_side = ("debit", "credit") if is_credit else ("credit", "debit")
    default_rate = flt(settings.vat_rate) or 5
    accounts = []
    gross_total = 0.0
    for r in rows:
        gross = flt(r.get("amount_incl"), 2)
        vat_applicable = r.get("vat_applicable") or settings.get("default_vat_applicable") or "No"
        rate = flt(r.get("pemo_vat_rate")) or default_rate
        vat_account = r.get("vat_account") or settings.input_vat_account
        if vat_applicable == "Yes" and vat_account:
            net = flt(gross / (1 + rate / 100), 2)
            vat = flt(gross - net, 2)
        else:
            if vat_applicable == "Yes":
                notes.append("VAT applies but no Input VAT Account is set: booked gross")
            net, vat = gross, 0.0
        project = r.get("project")
        cost_center = posting._cost_center(project, settings, settings.company)
        remark = " | ".join(
            p for p in (r.get("supplier") or r.get("merchant"), r.get("memo"), r.get("remarks") if r.get("pemo_line_id") else "") if p
        )[:140]
        accounts.append(
            posting._line(r.get("expense_account") or settings.default_expense_account, expense_side, net, cost_center, project, remark)
        )
        if vat:
            accounts.append(posting._line(vat_account, expense_side, vat, cost_center, project, _("Input VAT")))
        gross_total += gross

    accounts.append(
        posting._line(
            settings.pemo_account,
            wallet_side,
            flt(gross_total, 2),
            posting._cost_center(None, settings, settings.company),
            None,
            _("Pemo card {0}").format(first.get("cardholder") or first.get("spender") or ""),
        )
    )

    reference = (first.get("pemo_reference") or txn.get("id") or "")[:140]
    values = {
        "voucher_type": "Journal Entry",
        "company": settings.company,
        "posting_date": first.get("date"),
        "cheque_no": reference or None,
        "cheque_date": first.get("date") if reference else None,
        "user_remark": _remark(first),
        "pemo_transaction_id": txn.get("id"),
        "accounts": accounts,
    }
    return values, notes


def _remark(r):
    parts = [
        _("Pemo {0}").format(r.get("transaction_type") or "transaction"),
        r.get("supplier") or r.get("merchant"),
        r.get("cardholder") or r.get("spender"),
        _("TRN {0}").format(r.get("supplier_trn")) if r.get("supplier_trn") else "",
        _("Inv {0}").format(r.get("invoice_no")) if r.get("invoice_no") else "",
        r.get("pemo_category"),
        r.get("memo"),
        r.get("pemo_reference") or r.get("pemo_transaction_id"),
    ]
    return " | ".join(p for p in parts if p)


def _retry_receipts(je_name, txn):
    """Re-download a JE's receipts after a failed first attempt. True when all succeeded."""
    for name in frappe.get_all(
        "File",
        filters={"attached_to_doctype": JE, "attached_to_name": je_name, "file_name": ["like", "pemo-%"]},
        pluck="name",
    ):
        frappe.delete_doc("File", name, ignore_permissions=True)
    failed = 0
    if txn.get("receipts"):
        _, failed = importer._store_receipts(frappe.get_doc(JE, je_name), txn)
    if not failed and frappe.db.has_column(JE, "pemo_receipt_pending"):
        frappe.db.set_value(JE, je_name, "pemo_receipt_pending", 0, update_modified=False)
    frappe.db.commit()
    return not failed
