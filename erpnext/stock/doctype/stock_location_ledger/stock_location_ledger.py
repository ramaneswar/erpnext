# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.query_builder import Order
from frappe.utils import cint, flt, now

LOCATION_KEY_FIELDS = ("item_code", "warehouse", "serial_no", "batch_no")

SLL_INSERT_FIELDS = (
	"name",
	"creation",
	"modified",
	"modified_by",
	"owner",
	"docstatus",
	"idx",
	"item_code",
	"serial_no",
	"batch_no",
	"warehouse",
	"company",
	"qty",
	"incoming_rate",
	"outgoing_rate",
	"stock_value_difference",
	"is_outward",
	"stock_queue",
	"voucher_type",
	"voucher_no",
	"voucher_detail_no",
	"posting_datetime",
	"type_of_transaction",
	"is_cancelled",
)


class StockLocationLedger(Document):
	pass


def make_stock_location_ledgers_from_sle(sle):
	if cint(sle.get("is_cancelled")):
		cancel_stock_location_ledgers(sle.get("voucher_type"), sle.get("voucher_no"))
		return

	adopt_orphan_draft_ledgers(sle)

	if draft_ledgers_exist(sle):
		reconcile_draft_ledgers(sle)
		submit_stock_location_ledgers(
			sle.get("voucher_type"),
			sle.get("voucher_no"),
			sle.get("voucher_detail_no"),
			sle.get("warehouse"),
		)
	else:
		create_stock_location_ledgers(sle)


def adopt_orphan_draft_ledgers(sle):
	"""A draft emitted from the bundle can carry a stale voucher_detail_no/warehouse — e.g. a
	packed row that make_packing_list regenerated after the bundle was pinned to it. The draft
	shares its name with the bundle entry, so re-point drafts by name onto this SLE, letting the
	normal reconcile+submit path adopt them instead of orphaning them under a dead detail no."""
	bundle = sle.get("serial_and_batch_bundle")
	if not bundle:
		return

	names = [entry.name for entry in get_bundle_entry_details(bundle) if entry.get("name")]
	if not names:
		return

	table = frappe.qb.DocType("Stock Location Ledger")
	(
		frappe.qb.update(table)
		.set(table.voucher_detail_no, sle.get("voucher_detail_no"))
		.set(table.warehouse, sle.get("warehouse"))
		.where((table.name.isin(names)) & (table.docstatus == 0))
		.run()
	)


def draft_ledgers_exist(sle):
	return bool(
		frappe.db.exists(
			"Stock Location Ledger",
			{
				"voucher_type": sle.get("voucher_type"),
				"voucher_no": sle.get("voucher_no"),
				"voucher_detail_no": sle.get("voucher_detail_no"),
				"warehouse": sle.get("warehouse"),
				"docstatus": 0,
			},
		)
	)


def drop_stale_ledgers(names):
	"""On the create path (no draft matched this SLE's voucher tuple), a pre-existing row
	sharing a name is stale: an orphaned draft adopt_orphan_draft_ledgers missed, or a
	cancelled row left behind by an internal cancel+resubmit cycle (e.g. a Landed Cost
	Voucher repost reuses the same bundle entries, so the new insert collides with the
	entry-derived name of the row it just cancelled). Drop it so ignore_duplicates does not
	skip the fresh insert; a currently-submitted (docstatus=1) row is left alone, since that
	would indicate a genuine duplicate submission rather than a stale leftover."""
	if names:
		frappe.db.delete("Stock Location Ledger", {"name": ("in", names), "docstatus": ("in", [0, 2])})


def create_stock_location_ledgers(sle):
	entries = get_serial_batch_details(sle)
	if not entries:
		return

	values = [build_location_values(sle, entry) for entry in entries]
	drop_stale_ledgers([value[0] for value in values])
	frappe.db.bulk_insert("Stock Location Ledger", list(SLL_INSERT_FIELDS), values, ignore_duplicates=True)

	keys = {
		(sle.get("item_code"), sle.get("warehouse"), e.get("serial_no"), e.get("batch_no")) for e in entries
	}
	for item_code, warehouse, serial_no, batch_no in keys:
		repost_location_balance(
			{"item_code": item_code, "warehouse": warehouse, "serial_no": serial_no, "batch_no": batch_no}
		)


def make_draft_ledgers_from_bundle(bundle):
	if bundle.docstatus != 0 or not bundle.voucher_no or not bundle.voucher_detail_no:
		return

	if frappe.db.exists(
		"Stock Ledger Entry",
		{"voucher_no": bundle.voucher_no, "voucher_detail_no": bundle.voucher_detail_no},
	):
		return

	delete_draft_ledgers(bundle.voucher_type, bundle.voucher_no, bundle.voucher_detail_no, bundle.warehouse)

	entries = get_bundle_entry_details(bundle.name)
	if not entries:
		return

	sle = frappe._dict(
		{
			"item_code": bundle.item_code,
			"warehouse": bundle.warehouse,
			"company": bundle.company,
			"voucher_type": bundle.voucher_type,
			"voucher_no": bundle.voucher_no,
			"voucher_detail_no": bundle.voucher_detail_no,
			"posting_datetime": bundle.posting_datetime,
			"is_cancelled": 0,
		}
	)
	values = [build_location_values(sle, entry, docstatus=0) for entry in entries]
	frappe.db.bulk_insert("Stock Location Ledger", list(SLL_INSERT_FIELDS), values, ignore_duplicates=True)


def delete_draft_ledgers(voucher_type, voucher_no, voucher_detail_no, warehouse):
	frappe.db.delete(
		"Stock Location Ledger",
		{
			"voucher_type": voucher_type,
			"voucher_no": voucher_no,
			"voucher_detail_no": voucher_detail_no,
			"warehouse": warehouse,
			"docstatus": 0,
		},
	)


def reconcile_draft_ledgers(sle):
	entries = get_serial_batch_details(sle)
	matched = set()
	for entry in entries:
		name = get_matching_draft_ledger(sle, entry)
		if name:
			update_draft_valuation(name, entry)
			matched.add(name)
		else:
			values = [build_location_values(sle, entry, docstatus=0)]
			frappe.db.bulk_insert(
				"Stock Location Ledger", list(SLL_INSERT_FIELDS), values, ignore_duplicates=True
			)

	remove_unmatched_draft_ledgers(sle, matched)


def get_matching_draft_ledger(sle, entry):
	filters = {
		"voucher_type": sle.get("voucher_type"),
		"voucher_no": sle.get("voucher_no"),
		"voucher_detail_no": sle.get("voucher_detail_no"),
		"warehouse": sle.get("warehouse"),
		"docstatus": 0,
		"serial_no": entry.get("serial_no") or ["is", "not set"],
		"batch_no": entry.get("batch_no") or ["is", "not set"],
	}
	return frappe.db.get_value("Stock Location Ledger", filters, "name")


def update_draft_valuation(name, entry):
	frappe.db.set_value(
		"Stock Location Ledger",
		name,
		{
			"qty": flt(entry.get("qty")),
			"incoming_rate": flt(entry.get("incoming_rate")),
			"outgoing_rate": flt(entry.get("outgoing_rate")),
			"stock_value_difference": flt(entry.get("stock_value_difference")),
			"stock_queue": entry.get("stock_queue"),
			"is_outward": cint(entry.get("is_outward")),
			"type_of_transaction": entry.get("type_of_transaction"),
		},
		update_modified=False,
	)


def resync_location_ledger_valuation(sle):
	"""A repost (Landed Cost Voucher, a backdated entry, or a manual Repost Item Valuation)
	recomputes this SLE's bundle rate without recreating the SLE, so the submitted ledger
	rows made at posting time never see the correction. Sync their valuation from the bundle;
	qty is never touched here since a repost must not rewrite physical quantities."""
	bundle = sle.get("serial_and_batch_bundle")
	if not bundle:
		return

	for entry in get_bundle_entry_details(bundle):
		name = get_matching_submitted_ledger(sle, entry)
		if name:
			update_ledger_rate(name, entry)


def get_matching_submitted_ledger(sle, entry):
	# A Stock Reconciliation posts a reversal leg and a new-state leg for the same voucher
	# tuple (differing only by direction), so is_outward must discriminate the match too —
	# otherwise this can silently overwrite the other leg's row instead of its own.
	filters = {
		"voucher_type": sle.get("voucher_type"),
		"voucher_no": sle.get("voucher_no"),
		"voucher_detail_no": sle.get("voucher_detail_no"),
		"warehouse": sle.get("warehouse"),
		"docstatus": 1,
		"is_outward": cint(entry.get("is_outward")),
		"serial_no": entry.get("serial_no") or ["is", "not set"],
		"batch_no": entry.get("batch_no") or ["is", "not set"],
	}
	return frappe.db.get_value("Stock Location Ledger", filters, "name")


def update_ledger_rate(name, entry):
	frappe.db.set_value(
		"Stock Location Ledger",
		name,
		{
			"incoming_rate": flt(entry.get("incoming_rate")),
			"outgoing_rate": flt(entry.get("outgoing_rate")),
			"stock_value_difference": flt(entry.get("stock_value_difference")),
			"stock_queue": entry.get("stock_queue"),
		},
		update_modified=False,
	)


def remove_unmatched_draft_ledgers(sle, matched):
	filters = {
		"voucher_type": sle.get("voucher_type"),
		"voucher_no": sle.get("voucher_no"),
		"voucher_detail_no": sle.get("voucher_detail_no"),
		"warehouse": sle.get("warehouse"),
		"docstatus": 0,
	}
	if matched:
		filters["name"] = ["not in", list(matched)]

	frappe.db.delete("Stock Location Ledger", filters)


def get_voucher_entries(
	voucher_type, voucher_no, voucher_detail_no=None, warehouse=None, fields=None, item_code=None
):
	table = frappe.qb.DocType("Stock Location Ledger")
	query = (
		frappe.qb.from_(table)
		.where(
			(table.voucher_type == voucher_type)
			& (table.voucher_no == voucher_no)
			& (table.is_cancelled == 0)
			& (table.docstatus < 2)
		)
		.orderby(table.idx, order=Order.asc)
	)

	if voucher_detail_no:
		query = query.where(table.voucher_detail_no == voucher_detail_no)
	if warehouse:
		query = query.where(table.warehouse == warehouse)
	if item_code:
		query = query.where(table.item_code == item_code)

	for field in fields or ["name"]:
		query = query.select(table[field])

	return query.run(as_dict=True)


def get_voucher_serial_batch_qty(voucher_type, voucher_no, voucher_detail_no=None, warehouse=None):
	"""Serial/batch composition (serial_no, batch_no, qty) of a voucher line, read
	independent of docstatus so it is available before the ledger is submitted and after
	it is cancelled. A voucher_no only ever holds one lifecycle state, so no duplication."""
	table = frappe.qb.DocType("Stock Location Ledger")
	query = (
		frappe.qb.from_(table)
		.select(table.serial_no, table.batch_no, table.qty)
		.where((table.voucher_type == voucher_type) & (table.voucher_no == voucher_no))
		.orderby(table.idx, order=Order.asc)
	)
	if voucher_detail_no:
		query = query.where(table.voucher_detail_no == voucher_detail_no)
	if warehouse:
		query = query.where(table.warehouse == warehouse)

	return query.run(as_dict=True)


def get_serial_nos_for_voucher(voucher_type, voucher_no, voucher_detail_no=None, warehouse=None):
	rows = get_voucher_entries(voucher_type, voucher_no, voucher_detail_no, warehouse, fields=["serial_no"])
	return [row.serial_no for row in rows if row.serial_no]


def get_batches_for_voucher(voucher_type, voucher_no, voucher_detail_no=None, warehouse=None):
	rows = get_voucher_entries(
		voucher_type, voucher_no, voucher_detail_no, warehouse, fields=["batch_no", "qty"]
	)
	batches = frappe._dict()
	for row in rows:
		if row.batch_no:
			batches[row.batch_no] = flt(batches.get(row.batch_no)) + flt(row.qty)

	return batches


def get_serial_batch_valuation_details(
	voucher_type, voucher_no, voucher_detail_no=None, warehouse=None, item_code=None
):
	"""Serial/batch valuation rows shaped like stock_ledger.get_serial_from_sabb
	(serial_no, batch_no, name, qty, incoming_rate), sourced from Stock Location Ledger.
	Scoped by item_code so packed-item vouchers (many items per voucher_detail_no) don't mix."""
	return get_voucher_entries(
		voucher_type,
		voucher_no,
		voucher_detail_no,
		warehouse,
		fields=["serial_no", "batch_no", "name", "qty", "incoming_rate"],
		item_code=item_code,
	)


def get_serial_batch_details(sle):
	if sle.get("serial_and_batch_bundle"):
		return get_bundle_entry_details(sle.get("serial_and_batch_bundle"))

	if sle.get("batch_no") or sle.get("serial_no"):
		is_outward = 1 if flt(sle.get("actual_qty")) < 0 else 0
		return [
			frappe._dict(
				{
					"serial_no": sle.get("serial_no"),
					"batch_no": sle.get("batch_no"),
					"qty": flt(sle.get("actual_qty")),
					"incoming_rate": flt(sle.get("incoming_rate")),
					"outgoing_rate": flt(sle.get("outgoing_rate")),
					"stock_value_difference": flt(sle.get("stock_value_difference")),
					"is_outward": is_outward,
					"stock_queue": None,
					"type_of_transaction": "Outward" if is_outward else "Inward",
					"creation": sle.get("creation"),
					"idx": 1,
				}
			)
		]

	return []


def get_bundle_entry_details(bundle):
	table = frappe.qb.DocType("Serial and Batch Entry")
	return (
		frappe.qb.from_(table)
		.select(
			table.name,
			table.idx,
			table.creation,
			table.serial_no,
			table.batch_no,
			table.qty,
			table.incoming_rate,
			table.outgoing_rate,
			table.stock_value_difference,
			table.is_outward,
			table.stock_queue,
			table.type_of_transaction,
		)
		.where(table.parent == bundle)
		.run(as_dict=True)
	)


def build_location_values(sle, entry, docstatus=1):
	from erpnext.stock.utils import get_combine_datetime

	timestamp = now()
	creation = entry.get("creation") or timestamp
	posting_datetime = sle.get("posting_datetime") or get_combine_datetime(
		sle.get("posting_date"), sle.get("posting_time")
	)
	name = entry.get("name") or frappe.generate_hash(
		f"{sle.get('voucher_no')}{sle.get('voucher_detail_no')}{entry.get('serial_no')}"
		f"{entry.get('batch_no')}{sle.get('warehouse')}",
		10,
	)

	return (
		name,
		creation,
		timestamp,
		frappe.session.user,
		frappe.session.user,
		docstatus,
		entry.get("idx") or 1,
		sle.get("item_code"),
		entry.get("serial_no"),
		entry.get("batch_no"),
		sle.get("warehouse"),
		sle.get("company"),
		flt(entry.get("qty")),
		flt(entry.get("incoming_rate")),
		flt(entry.get("outgoing_rate")),
		flt(entry.get("stock_value_difference")),
		cint(entry.get("is_outward")),
		entry.get("stock_queue"),
		sle.get("voucher_type"),
		sle.get("voucher_no"),
		sle.get("voucher_detail_no"),
		posting_datetime,
		entry.get("type_of_transaction"),
		cint(sle.get("is_cancelled")),
	)


def submit_stock_location_ledgers(voucher_type, voucher_no, voucher_detail_no=None, warehouse=None):
	_set_docstatus(voucher_type, voucher_no, 0, 1, voucher_detail_no=voucher_detail_no, warehouse=warehouse)
	repost_qty_after_transaction_for_voucher(voucher_type, voucher_no, voucher_detail_no, warehouse)


def cancel_stock_location_ledgers(voucher_type, voucher_no):
	_set_docstatus(voucher_type, voucher_no, 1, 2, is_cancelled=1)
	repost_qty_after_transaction_for_voucher(voucher_type, voucher_no, include_cancelled=True)


def _set_docstatus(
	voucher_type,
	voucher_no,
	from_docstatus,
	to_docstatus,
	is_cancelled=0,
	voucher_detail_no=None,
	warehouse=None,
):
	table = frappe.qb.DocType("Stock Location Ledger")
	query = (
		frappe.qb.update(table)
		.set(table.docstatus, to_docstatus)
		.set(table.modified, now())
		.set(table.modified_by, frappe.session.user)
		.where(
			(table.voucher_type == voucher_type)
			& (table.voucher_no == voucher_no)
			& (table.docstatus == from_docstatus)
		)
	)

	if voucher_detail_no:
		query = query.where(table.voucher_detail_no == voucher_detail_no)
	if warehouse:
		query = query.where(table.warehouse == warehouse)
	if is_cancelled:
		query = query.set(table.is_cancelled, 1)

	query.run()


def repost_qty_after_transaction_for_voucher(
	voucher_type, voucher_no, voucher_detail_no=None, warehouse=None, include_cancelled=False
):
	table = frappe.qb.DocType("Stock Location Ledger")
	condition = (table.voucher_type == voucher_type) & (table.voucher_no == voucher_no)
	if voucher_detail_no:
		condition = condition & (table.voucher_detail_no == voucher_detail_no)
	if warehouse:
		condition = condition & (table.warehouse == warehouse)
	if not include_cancelled:
		condition = condition & (table.is_cancelled == 0)

	rows = frappe.qb.from_(table).select(*LOCATION_KEY_FIELDS).where(condition).run(as_dict=True)

	seen = set()
	for row in rows:
		key = tuple(row.get(field) for field in LOCATION_KEY_FIELDS)
		if key in seen:
			continue
		seen.add(key)
		repost_location_balance(row)


def repost_location_balance(row):
	"""Recompute qty_after_transaction for one location key (item + warehouse +
	serial/batch), carrying the running balance in posting order like Stock Ledger
	Entry. Recomputing the whole key keeps backdated and out-of-order entries correct.
	"""
	entries = get_location_entries(row)
	balance = 0.0
	for entry in entries:
		balance += flt(entry.qty)
		if flt(entry.qty_after_transaction) != balance:
			frappe.db.set_value(
				"Stock Location Ledger",
				entry.name,
				"qty_after_transaction",
				balance,
				update_modified=False,
			)


def get_location_entries(row):
	table = frappe.qb.DocType("Stock Location Ledger")
	condition = (table.item_code == row.get("item_code")) & (table.is_cancelled == 0) & (table.docstatus == 1)
	for field in ("warehouse", "serial_no", "batch_no"):
		value = row.get(field)
		condition = condition & (table[field] == value if value else table[field].isnull())

	return (
		frappe.qb.from_(table)
		.select(table.name, table.qty, table.qty_after_transaction)
		.where(condition)
		.orderby(table.posting_datetime, order=Order.asc)
		.orderby(table.creation, order=Order.asc)
		.orderby(table.idx, order=Order.asc)
		.orderby(table.name, order=Order.asc)
		.run(as_dict=True)
	)
