# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import json
from collections import defaultdict

import frappe
from frappe import _, bold
from frappe.model.document import Document
from frappe.query_builder import Order
from frappe.utils import cint, flt, format_datetime, get_link_to_form, now, parse_json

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
)


class StockLocationLedger(Document):
	pass


def make_stock_location_ledgers_from_sle(sle, allow_negative_stock=False):
	if cint(sle.get("is_cancelled")):
		cancel_stock_location_ledgers(
			sle.get("voucher_type"), sle.get("voucher_no"), allow_negative_stock=allow_negative_stock
		)
		return

	adopt_orphan_draft_ledgers(sle)

	if draft_ledgers_exist(sle):
		reconcile_draft_ledgers(sle)
		# validate_ledger_promotion already ran earlier, from post_process() during sle.submit(),
		# before set_warehouse_and_status_in_serial_nos had a chance to flip serial statuses -
		# see erpnext/stock/serial_batch_bundle.py.
		submit_stock_location_ledgers(
			sle.get("voucher_type"),
			sle.get("voucher_no"),
			sle.get("voucher_detail_no"),
			sle.get("warehouse"),
			sle.get("item_code"),
			allow_negative_stock=allow_negative_stock,
		)
	else:
		create_stock_location_ledgers(sle, allow_negative_stock=allow_negative_stock)


def validate_ledger_promotion(sle):
	"""Mirrors Serial and Batch Bundle.submit()'s re-validation (duplicate/already-delivered
	serial checks, future-entries checks) for SLL-native entries, which never create a bundle
	document to submit in the first place. Skipped when a real bundle exists - that path already
	gets this validation via StockLedgerEntry.on_submit()'s own bundle submission."""
	if sle.get("serial_and_batch_bundle") or not frappe.get_cached_value(
		"Item", sle.get("item_code"), "has_serial_no"
	):
		return

	entries = get_serial_batch_details(sle)
	serial_nos = [entry.serial_no for entry in entries if entry.get("serial_no")]
	if not serial_nos:
		return

	from erpnext.stock.serial_batch_bundle import SerialBatchCreation

	is_outward = 1 if flt(sle.get("actual_qty")) < 0 else 0
	creation = SerialBatchCreation(
		{
			"item_code": sle.get("item_code"),
			"warehouse": sle.get("warehouse"),
			"posting_datetime": sle.get("posting_datetime"),
			"voucher_type": sle.get("voucher_type"),
			"voucher_no": sle.get("voucher_no"),
			"voucher_detail_no": sle.get("voucher_detail_no"),
			"company": sle.get("company"),
			"type_of_transaction": "Outward" if is_outward else "Inward",
		}
	)
	doc = creation.build_ledger_bundle_doc(serial_nos=serial_nos)
	doc.docstatus = 1
	doc.validate_serial_nos_duplicate()
	doc.check_future_entries_exists()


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
	# A packed voucher can have multiple items sharing the same voucher_detail_no/warehouse
	# (the parent row's identifier), so item_code must discriminate here too.
	return bool(
		frappe.db.exists(
			"Stock Location Ledger",
			{
				"voucher_type": sle.get("voucher_type"),
				"voucher_no": sle.get("voucher_no"),
				"voucher_detail_no": sle.get("voucher_detail_no"),
				"warehouse": sle.get("warehouse"),
				"item_code": sle.get("item_code"),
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


def create_stock_location_ledgers(sle, allow_negative_stock=False):
	entries = get_serial_batch_details(sle)
	if not entries:
		return

	values = [build_location_values(sle, entry) for entry in entries]
	drop_stale_ledgers([value[0] for value in values])
	frappe.db.bulk_insert("Stock Location Ledger", list(SLL_INSERT_FIELDS), values, ignore_duplicates=True)

	seen = {}
	for e in entries:
		key = frappe._dict(
			{
				"item_code": sle.get("item_code"),
				"warehouse": sle.get("warehouse"),
				"serial_no": e.get("serial_no"),
				"batch_no": e.get("batch_no"),
			}
		)
		seen[(key.item_code, key.warehouse, key.serial_no, key.batch_no)] = key

	for key in seen.values():
		repost_location_balance(key)

	validate_no_negative_balance(list(seen.values()), allow_negative_stock=allow_negative_stock)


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
		}
	)
	values = [build_location_values(sle, entry, docstatus=0) for entry in entries]
	frappe.db.bulk_insert("Stock Location Ledger", list(SLL_INSERT_FIELDS), values, ignore_duplicates=True)


def delete_non_submitted_ledgers_for_voucher(voucher_type, voucher_no):
	"""Frappe blocks deleting a voucher that a non-cancelled Stock Location Ledger row still
	points to (voucher_no is a Dynamic Link). A submitted (docstatus=1) row is a real stock
	movement and should keep blocking deletion, but a draft row left behind by a promotion
	that never completed carries no stock effect and would otherwise wedge the voucher
	permanently. Called from on_trash, before that link check runs."""
	frappe.db.delete(
		"Stock Location Ledger",
		{"voucher_type": voucher_type, "voucher_no": voucher_no, "docstatus": ("in", [0, 2])},
	)


def delete_draft_ledgers(voucher_type, voucher_no, voucher_detail_no, warehouse, is_outward=None):
	filters = {
		"voucher_type": voucher_type,
		"voucher_no": voucher_no,
		"voucher_detail_no": voucher_detail_no,
		"warehouse": warehouse,
		"docstatus": 0,
	}
	# Stock Reconciliation keeps a "current" (is_outward=1) and "new" (is_outward=0) leg alive
	# side by side under the same voucher_detail_no - refreshing one must not delete the other.
	if is_outward is not None:
		filters["is_outward"] = cint(is_outward)

	frappe.db.delete("Stock Location Ledger", filters)


def upsert_draft_ledger_entries(
	entries,
	voucher_type,
	voucher_no,
	voucher_detail_no,
	warehouse,
	item_code,
	company=None,
	posting_datetime=None,
	is_outward=None,
):
	"""Direct-to-SLL replacement for creating/updating a draft Serial and Batch Bundle: persists
	the given (serial_no/batch_no/qty) composition as draft (docstatus=0) Stock Location Ledger
	rows, keyed by the voucher tuple, with no bundle document involved at any point. Rate fields
	are left at whatever the caller supplies (usually 0/unset) - the existing valuation pass at
	SLE submission time corrects them regardless of how the row was seeded, exactly as it already
	does for bundle-sourced entries. Pass is_outward when this voucher_detail_no can carry two
	coexisting legs (Stock Reconciliation's current vs new state) so refreshing one leaves the
	other alone."""
	if not voucher_no or not voucher_detail_no:
		return

	delete_draft_ledgers(voucher_type, voucher_no, voucher_detail_no, warehouse, is_outward=is_outward)
	if not entries:
		return

	sle = frappe._dict(
		{
			"item_code": item_code,
			"warehouse": warehouse,
			"company": company,
			"voucher_type": voucher_type,
			"voucher_no": voucher_no,
			"voucher_detail_no": voucher_detail_no,
			"posting_datetime": posting_datetime or now(),
		}
	)
	values = [build_location_values(sle, normalize_draft_entry(entry), docstatus=0) for entry in entries]
	frappe.db.bulk_insert("Stock Location Ledger", list(SLL_INSERT_FIELDS), values, ignore_duplicates=True)


def normalize_draft_entry(entry):
	qty = flt(entry.get("qty"))
	is_outward = 1 if qty < 0 else 0
	return frappe._dict(
		{
			"serial_no": entry.get("serial_no"),
			"batch_no": entry.get("batch_no"),
			"qty": qty,
			"incoming_rate": flt(entry.get("incoming_rate")),
			"outgoing_rate": flt(entry.get("outgoing_rate")),
			"stock_value_difference": flt(entry.get("stock_value_difference")),
			"is_outward": is_outward,
			"stock_queue": entry.get("stock_queue"),
			"type_of_transaction": "Outward" if is_outward else "Inward",
		}
	)


def has_bundled_entries(voucher_type, voucher_no, voucher_detail_no, warehouse, is_outward=None):
	return bool(
		get_voucher_entries(voucher_type, voucher_no, voucher_detail_no, warehouse, is_outward=is_outward)
	)


def duplicate_location_entries_for_transfer(sle):
	"""SLL-native equivalent of make_bundle_for_material_transfer: for a Stock Entry material
	transfer, the source leg's entries already exist for this voucher_detail_no; the target leg
	shares the same voucher_detail_no but a different warehouse and direction, and needs its own
	copy of the same composition with qty sign flipped."""
	is_outward = 1 if flt(sle.get("actual_qty")) < 0 else 0
	source_entries = get_voucher_entries(
		sle.get("voucher_type"),
		sle.get("voucher_no"),
		sle.get("voucher_detail_no"),
		fields=["serial_no", "batch_no", "qty"],
		is_outward=cint(not is_outward),
	)
	if not source_entries:
		return False

	entries = [
		{
			"serial_no": entry.serial_no,
			"batch_no": entry.batch_no,
			"qty": abs(flt(entry.qty)) * (-1 if is_outward else 1),
		}
		for entry in source_entries
	]
	upsert_draft_ledger_entries(
		entries,
		voucher_type=sle.get("voucher_type"),
		voucher_no=sle.get("voucher_no"),
		voucher_detail_no=sle.get("voucher_detail_no"),
		warehouse=sle.get("warehouse"),
		item_code=sle.get("item_code"),
		company=sle.get("company"),
		posting_datetime=sle.get("posting_datetime"),
	)
	return True


def reconcile_draft_ledgers(sle):
	# A Stock Reconciliation can pre-create drafts for both its reversal and new-state legs
	# under the same voucher tuple, so matching/cleanup here must stay scoped to this SLE's
	# own direction or it risks reconciling (and then discarding) the other leg's draft.
	is_outward = 1 if flt(sle.get("actual_qty")) < 0 else 0
	entries = get_serial_batch_details(sle)
	matched = set()
	for entry in entries:
		name = get_matching_draft_ledger(sle, entry, is_outward)
		if name:
			update_draft_valuation(name, entry)
			matched.add(name)
		else:
			values = [build_location_values(sle, entry, docstatus=0)]
			frappe.db.bulk_insert(
				"Stock Location Ledger", list(SLL_INSERT_FIELDS), values, ignore_duplicates=True
			)
			matched.add(values[0][0])

	remove_unmatched_draft_ledgers(sle, matched, is_outward)


def get_matching_draft_ledger(sle, entry, is_outward):
	# A packed voucher can have multiple items sharing the same voucher_detail_no/warehouse -
	# item_code must discriminate here too, or two items' entries can be mismatched.
	filters = {
		"voucher_type": sle.get("voucher_type"),
		"voucher_no": sle.get("voucher_no"),
		"voucher_detail_no": sle.get("voucher_detail_no"),
		"warehouse": sle.get("warehouse"),
		"item_code": sle.get("item_code"),
		"docstatus": 0,
		"is_outward": is_outward,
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


def get_voucher_child_table(voucher_type):
	parent_child_map = {
		"Asset Capitalization": "Asset Capitalization Stock Item",
		"Asset Repair": "Asset Repair Consumed Item",
		"Quotation": "Packed Item",
		"Stock Entry": "Stock Entry Detail",
	}
	return parent_child_map.get(voucher_type, f"{voucher_type} Item")


def get_return_against(voucher_type, voucher_no):
	if voucher_type not in (
		"Delivery Note",
		"Sales Invoice",
		"Purchase Invoice",
		"Purchase Receipt",
		"POS Invoice",
		"Subcontracting Receipt",
	):
		return None

	voucher_details = frappe.db.get_value(
		voucher_type, voucher_no, ["is_return", "return_against"], as_dict=True
	)
	if voucher_details and voucher_details.is_return and voucher_details.return_against:
		return voucher_details.return_against

	return None


def resolve_bundle_valuation(sle, prev_sle=None, is_outward=None):
	"""SLL-native replacement for Serial and Batch Bundle.set_incoming_rate/calculate_qty_and_amount:
	corrects each entry's incoming_rate/stock_value_difference/stock_queue in place on the Stock
	Location Ledger rows already created for this voucher (creation now always runs before
	valuation, so this works identically for the current posting and for a later repost), then
	returns the aggregate totals a valuation repost needs. Qty is never touched here — a repost
	must not rewrite physical quantities."""
	entries = get_voucher_entries(
		sle.get("voucher_type"),
		sle.get("voucher_no"),
		sle.get("voucher_detail_no"),
		sle.get("warehouse"),
		fields=[
			"name",
			"serial_no",
			"batch_no",
			"qty",
			"incoming_rate",
			"stock_value_difference",
			"stock_queue",
		],
		item_code=sle.get("item_code"),
		is_outward=is_outward,
	)
	if not entries:
		return 0.0, 0.0, 0.0

	return_against = get_return_against(sle.get("voucher_type"), sle.get("voucher_no"))
	if return_against:
		set_return_entry_valuation(sle, entries, return_against, prev_sle)
	else:
		set_inward_entry_valuation(sle, entries, prev_sle)

	resync_location_balance(sle.get("item_code"), sle.get("warehouse"), entries)

	return summarize_entry_valuation(entries)


def resync_location_balance(item_code, warehouse, entries):
	"""BatchNoValuation prices a batch off the running qty_after_transaction/stock_value
	carried on the most recent prior Stock Location Ledger row for that batch. Those running
	balances are seeded before valuation runs (see make_stock_location_ledgers_from_sle), so
	once valuation corrects an entry's stock_value_difference here, the running balance for
	this entry and everything chronologically after it must be recomputed - otherwise later
	entries would price off a stale (pre-valuation) stock_value."""
	keys = {
		(e.get("serial_no"), e.get("batch_no")) for e in entries if e.get("serial_no") or e.get("batch_no")
	}
	for serial_no, batch_no in keys:
		repost_location_balance(
			{
				"item_code": item_code,
				"warehouse": warehouse,
				"serial_no": serial_no,
				"batch_no": batch_no,
			}
		)


def summarize_entry_valuation(entries):
	total_amount = sum(flt(entry.get("qty")) * flt(entry.get("incoming_rate")) for entry in entries)
	total_qty = sum(flt(entry.get("qty")) for entry in entries)
	avg_rate = total_amount / total_qty if total_qty else 0.0
	return total_amount, total_qty, avg_rate


def set_return_entry_valuation(sle, entries, return_against, prev_sle=None):
	from erpnext.controllers.sales_and_purchase_return import get_warehouses_for_return
	from erpnext.stock.utils import get_valuation_method
	from erpnext.stock.valuation import FIFOValuation

	voucher_type = sle.get("voucher_type")
	field = {
		"Sales Invoice": "sales_invoice_item",
		"Purchase Invoice": "purchase_invoice_item",
		"Delivery Note": "dn_detail",
		"Purchase Receipt": "purchase_receipt_item",
	}.get(voucher_type)

	return_against_detail_no = None
	if field and sle.get("voucher_detail_no"):
		return_against_detail_no = frappe.db.get_value(
			get_voucher_child_table(voucher_type), sle.get("voucher_detail_no"), field
		)

	return_warehouse = None
	if voucher_type in ("Purchase Receipt", "Purchase Invoice"):
		warehouses = get_warehouses_for_return(voucher_type, return_against_detail_no)
		if sle.get("warehouse") in warehouses:
			return_warehouse = sle.get("warehouse")

	original_entries = get_serial_batch_valuation_details(
		voucher_type, return_against, return_against_detail_no, return_warehouse, sle.get("item_code")
	)
	serial_rates = {e.serial_no: e.incoming_rate for e in original_entries if e.serial_no}
	batch_rates = {}
	for e in original_entries:
		if e.batch_no and e.batch_no not in batch_rates:
			batch_rates[e.batch_no] = e.incoming_rate

	if not (serial_rates or batch_rates):
		set_inward_entry_valuation(sle, entries, None)
		return

	has_serial_no = any(entry.get("serial_no") for entry in entries)
	valuation_method = get_valuation_method(sle.get("item_code"), sle.get("company"))

	non_batchwise_batches = []
	stock_queue = []
	if not has_serial_no and valuation_method == "FIFO":
		non_batchwise_batches = frappe.get_all(
			"Batch",
			filters={
				"name": ("in", [e.get("batch_no") for e in entries if e.get("batch_no")]),
				"use_batchwise_valuation": 0,
			},
			pluck="name",
		)
		if non_batchwise_batches and prev_sle and prev_sle.get("stock_queue"):
			stock_queue = parse_json(prev_sle.get("stock_queue"))

	for entry in entries:
		if entry.get("serial_no"):
			rate = serial_rates.get(entry.get("serial_no"))
		else:
			rate = batch_rates.get(entry.get("batch_no"))

		entry["incoming_rate"] = flt(rate)
		entry["stock_value_difference"] = flt(entry.get("qty")) * flt(rate)

		if non_batchwise_batches and entry.get("batch_no") in non_batchwise_batches and rate is not None:
			qty = flt(entry.get("qty"))
			if qty > 0:
				stock_queue.append([qty, entry["incoming_rate"]])
			elif qty < 0:
				fifo_state = FIFOValuation(stock_queue)
				fifo_state.remove_stock(qty=abs(qty))
				stock_queue = fifo_state.state
			entry["stock_queue"] = json.dumps(stock_queue)

	update_ledger_valuation(entries)


def set_inward_entry_valuation(sle, entries, prev_sle):
	from erpnext.stock.serial_batch_bundle import is_rejected
	from erpnext.stock.utils import get_valuation_method

	voucher_type = sle.get("voucher_type")
	valuation_method = get_valuation_method(sle.get("item_code"), sle.get("company"))

	valuation_field = "valuation_rate"
	if voucher_type in ("Sales Invoice", "Delivery Note", "Quotation"):
		valuation_field = "incoming_rate"
	if voucher_type == "POS Invoice":
		valuation_field = "rate"

	child_table = get_voucher_child_table(voucher_type)
	if voucher_type == "Subcontracting Receipt":
		if not sle.get("voucher_detail_no"):
			return
		valuation_field = "rate"
		if frappe.db.exists("Subcontracting Receipt Supplied Item", sle.get("voucher_detail_no")):
			child_table = "Subcontracting Receipt Supplied Item"
		else:
			child_table = "Subcontracting Receipt Item"

	rate = None
	if sle.get("voucher_detail_no") and sle.get("voucher_no"):
		rate = frappe.db.get_value(child_table, sle.get("voucher_detail_no"), valuation_field)

	is_packed_item = False
	if rate is None and child_table in ("Delivery Note Item", "Sales Invoice Item"):
		rate = frappe.db.get_value(
			"Packed Item",
			{"parent_detail_docname": sle.get("voucher_detail_no"), "item_code": sle.get("item_code")},
			"incoming_rate",
		)
		if rate is None:
			rate = frappe.db.get_value("Packed Item", sle.get("voucher_detail_no"), "incoming_rate")
		if rate is not None:
			is_packed_item = True

	stock_queue = []
	batches = frappe.get_all(
		"Batch",
		filters={
			"name": ("in", [e.get("batch_no") for e in entries if e.get("batch_no")]),
			"use_batchwise_valuation": 0,
		},
		pluck="name",
	)
	if batches and valuation_method == "FIFO" and prev_sle and prev_sle.get("stock_queue"):
		stock_queue = parse_json(prev_sle.get("stock_queue")) or []

	set_valuation_rate_for_rejected_materials = frappe.db.get_single_value(
		"Buying Settings", "set_valuation_rate_for_rejected_materials"
	)
	rejected_entry = is_rejected(voucher_type, sle.get("voucher_detail_no"), sle.get("warehouse"))
	precision = frappe.get_precision("Stock Location Ledger", "incoming_rate")

	for entry in entries:
		fifo_batch_wise_val = not (valuation_method == "FIFO" and entry.get("batch_no") in batches)

		if rejected_entry and not set_valuation_rate_for_rejected_materials:
			entry_rate = 0.0
		elif (
			flt(entry.get("incoming_rate"), precision) == flt(rate, precision)
			and not stock_queue
			and fifo_batch_wise_val
			and entry.get("qty")
			and entry.get("stock_value_difference")
		):
			continue
		else:
			entry_rate = rate

		if is_packed_item and entry.get("incoming_rate"):
			entry_rate = entry.get("incoming_rate")

		entry["incoming_rate"] = flt(entry_rate)
		if entry.get("qty"):
			entry["stock_value_difference"] = flt(entry.get("qty")) * entry["incoming_rate"]

		if (
			valuation_method == "FIFO"
			and entry.get("batch_no") in batches
			and entry["incoming_rate"] is not None
		):
			stock_queue.append([entry.get("qty"), entry["incoming_rate"]])
			entry["stock_queue"] = json.dumps(stock_queue)

	update_ledger_valuation(entries)


def update_ledger_valuation(entries):
	# The Serial and Batch Bundle document still gets created alongside SLL in this phase, and
	# stays what other, not-yet-migrated code (and the doctype's own UI) reads directly - e.g.
	# Serial and Batch Bundle.avg_rate. Mirror every correction there too so it never goes stale
	# while it's still a live, user-facing document.
	for entry in entries:
		values = {
			"incoming_rate": flt(entry.get("incoming_rate")),
			"stock_value_difference": flt(entry.get("stock_value_difference")),
			"stock_queue": entry.get("stock_queue"),
		}
		frappe.db.set_value("Stock Location Ledger", entry.get("name"), values, update_modified=False)
		if frappe.db.exists("Serial and Batch Entry", entry.get("name")):
			frappe.db.set_value("Serial and Batch Entry", entry.get("name"), values, update_modified=False)


def remove_unmatched_draft_ledgers(sle, matched, is_outward):
	# A packed voucher can have multiple items sharing the same voucher_detail_no/warehouse -
	# item_code must discriminate here too, or this can delete a sibling item's still-pending draft.
	filters = {
		"voucher_type": sle.get("voucher_type"),
		"voucher_no": sle.get("voucher_no"),
		"voucher_detail_no": sle.get("voucher_detail_no"),
		"warehouse": sle.get("warehouse"),
		"item_code": sle.get("item_code"),
		"docstatus": 0,
		"is_outward": is_outward,
	}
	if matched:
		filters["name"] = ["not in", list(matched)]

	frappe.db.delete("Stock Location Ledger", filters)


def get_voucher_entries(
	voucher_type,
	voucher_no,
	voucher_detail_no=None,
	warehouse=None,
	fields=None,
	item_code=None,
	is_outward=None,
):
	table = frappe.qb.DocType("Stock Location Ledger")
	query = (
		frappe.qb.from_(table)
		.where(
			(table.voucher_type == voucher_type) & (table.voucher_no == voucher_no) & (table.docstatus < 2)
		)
		.orderby(table.idx, order=Order.asc)
	)

	if voucher_detail_no:
		query = query.where(table.voucher_detail_no == voucher_detail_no)
	if warehouse:
		query = query.where(table.warehouse == warehouse)
	if item_code:
		query = query.where(table.item_code == item_code)
	# A Stock Reconciliation posts a reversal leg and a new-state leg for the same voucher
	# tuple (differing only by direction), so callers identifying "this leg's own rows" must
	# pass is_outward to discriminate — otherwise the two legs' rows get mixed together.
	if is_outward is not None:
		query = query.where(table.is_outward == cint(is_outward))

	for field in fields or ["name"]:
		query = query.select(table[field])

	return query.run(as_dict=True)


def get_ledgers_from_stock_location_ledger(**kwargs) -> list:
	"""SLL-native sibling of get_ledgers_from_serial_batch_bundle: same kwarg-filtering
	convention (any Stock Location Ledger column, plus posting_datetime as a >= bound),
	sourced from the flat ledger directly instead of a Serial and Batch Bundle join."""
	table = frappe.qb.DocType("Stock Location Ledger")

	query = (
		frappe.qb.from_(table)
		.select(
			table.serial_no,
			table.warehouse,
			table.item_code,
			table.batch_no,
			table.qty,
			table.incoming_rate,
			table.voucher_detail_no,
			table.voucher_no,
			table.posting_datetime,
			table.is_outward,
		)
		.where(table.docstatus == 1)
		.orderby(table.posting_datetime)
	)

	valid_columns = (
		"name",
		"item_code",
		"warehouse",
		"voucher_no",
		"company",
		"voucher_detail_no",
		"voucher_type",
		"is_outward",
	)
	for key, val in kwargs.items():
		if val is None or key == "get_subcontracted_item":
			continue
		if not val and isinstance(val, list):
			return []
		if key == "posting_datetime":
			query = query.where(table.posting_datetime >= val)
		elif key in valid_columns:
			query = query.where(table[key].isin(val) if isinstance(val, list) else table[key] == val)

	return query.run(as_dict=True)


def get_voucher_wise_serial_batch_from_sll(**kwargs) -> dict:
	"""SLL-native sibling of get_voucher_wise_serial_batch_from_bundle: groups ledger rows by
	(item_code, warehouse, voucher_no) - or additionally by a subcontracted item code, when
	get_subcontracted_item=(doctype, field_name) is passed - into {serial_nos, batch_nos, item_row}."""
	data = get_ledgers_from_stock_location_ledger(**kwargs)
	if not data:
		return {}

	group_by_voucher = {}
	for row in data:
		key = (row.item_code, row.warehouse, row.voucher_no)
		if kwargs.get("get_subcontracted_item"):
			doctype, field_name = kwargs.get("get_subcontracted_item")
			subcontracted_item_code = frappe.get_cached_value(doctype, row.voucher_detail_no, field_name)
			key = (row.item_code, subcontracted_item_code, row.warehouse, row.voucher_no)

		if key not in group_by_voucher:
			group_by_voucher.setdefault(
				key,
				frappe._dict({"serial_nos": [], "batch_nos": defaultdict(float), "item_row": row}),
			)

		child_row = group_by_voucher[key]
		if row.serial_no:
			child_row["serial_nos"].append(row.serial_no)
			child_row["item_row"].qty = len(child_row["serial_nos"]) * (-1 if row.is_outward else 1)

		if row.batch_no:
			child_row["batch_nos"][row.batch_no] += row.qty

	return group_by_voucher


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
	voucher_type, voucher_no, voucher_detail_no=None, warehouse=None, item_code=None, is_outward=None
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
		is_outward=is_outward,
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

	return get_draft_ledger_entries(sle)


def get_draft_ledger_entries(sle):
	"""Entries already sitting as SLL rows for this voucher tuple with no bundle and no single
	legacy serial_no/batch_no field on the sle itself - the source for SLL-native creation paths
	(upsert_draft_ledger_entries), which never populate either. Reused by reconcile_draft_ledgers
	so those drafts get matched/promoted through the normal flow instead of being deleted as
	unmatched."""
	return get_voucher_entries(
		sle.get("voucher_type"),
		sle.get("voucher_no"),
		sle.get("voucher_detail_no"),
		sle.get("warehouse"),
		fields=[
			"name",
			"idx",
			"creation",
			"serial_no",
			"batch_no",
			"qty",
			"incoming_rate",
			"outgoing_rate",
			"stock_value_difference",
			"is_outward",
			"stock_queue",
			"type_of_transaction",
		],
	)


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
	)


def submit_stock_location_ledgers(
	voucher_type,
	voucher_no,
	voucher_detail_no=None,
	warehouse=None,
	item_code=None,
	allow_negative_stock=False,
):
	_set_docstatus(
		voucher_type,
		voucher_no,
		0,
		1,
		voucher_detail_no=voucher_detail_no,
		warehouse=warehouse,
		item_code=item_code,
	)
	keys = repost_qty_after_transaction_for_voucher(
		voucher_type, voucher_no, voucher_detail_no, warehouse, item_code
	)
	validate_no_negative_balance(keys, allow_negative_stock=allow_negative_stock)


def cancel_stock_location_ledgers(voucher_type, voucher_no, allow_negative_stock=False):
	_set_docstatus(voucher_type, voucher_no, 1, 2)
	keys = repost_qty_after_transaction_for_voucher(voucher_type, voucher_no, include_cancelled=True)
	validate_no_negative_balance(keys, allow_negative_stock=allow_negative_stock)


def _set_docstatus(
	voucher_type,
	voucher_no,
	from_docstatus,
	to_docstatus,
	voucher_detail_no=None,
	warehouse=None,
	item_code=None,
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
	if item_code:
		query = query.where(table.item_code == item_code)

	query.run()


def repost_qty_after_transaction_for_voucher(
	voucher_type, voucher_no, voucher_detail_no=None, warehouse=None, item_code=None, include_cancelled=False
):
	table = frappe.qb.DocType("Stock Location Ledger")
	condition = (table.voucher_type == voucher_type) & (table.voucher_no == voucher_no)
	if voucher_detail_no:
		condition = condition & (table.voucher_detail_no == voucher_detail_no)
	if warehouse:
		condition = condition & (table.warehouse == warehouse)
	if item_code:
		condition = condition & (table.item_code == item_code)
	if not include_cancelled:
		condition = condition & (table.docstatus != 2)

	rows = frappe.qb.from_(table).select(*LOCATION_KEY_FIELDS).where(condition).run(as_dict=True)

	seen = {}
	for row in rows:
		key = tuple(row.get(field) for field in LOCATION_KEY_FIELDS)
		if key in seen:
			continue
		seen[key] = row
		repost_location_balance(row)

	return list(seen.values())


def validate_no_negative_balance(keys, allow_negative_stock=False):
	"""Single home for serial/batch negative-stock enforcement, replacing the scattered
	bundle-era checks (bundle validate/cancel-time qty checks, the cached Batch.batch_qty
	counter, the Stock Ledger Entry.batch_no window-function scan). repost_location_balance
	already recomputed the *entire* chronological qty_after_transaction chain for each key
	before this runs, so a backdated entry that pushes a later, already-submitted row negative
	is caught here too - no separate future-lookahead bookkeeping needed."""
	if allow_negative_stock or not keys:
		return

	from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
		allow_negative_stock_for_batch,
		get_serial_no_reservation,
	)
	from erpnext.stock.stock_ledger import NegativeStockError, is_negative_stock_allowed

	table = frappe.qb.DocType("Stock Location Ledger")
	precision = cint(frappe.db.get_default("float_precision")) or 2

	for key in keys:
		item_code = key.get("item_code")
		warehouse = key.get("warehouse")
		serial_no = key.get("serial_no")
		batch_no = key.get("batch_no")

		if not (serial_no or batch_no):
			continue
		if is_negative_stock_allowed(item_code=item_code):
			continue
		if batch_no and allow_negative_stock_for_batch(batch_no):
			continue

		condition = (
			(table.item_code == item_code)
			& (table.warehouse == warehouse)
			& (table.docstatus == 1)
			& (table.qty_after_transaction < 0)
		)
		condition &= table.serial_no == serial_no if serial_no else table.serial_no.isnull()
		condition &= table.batch_no == batch_no if batch_no else table.batch_no.isnull()

		violation = (
			frappe.qb.from_(table)
			.select(
				table.qty_after_transaction,
				table.posting_datetime,
				table.voucher_type,
				table.voucher_no,
			)
			.where(condition)
			.orderby(table.posting_datetime)
			.orderby(table.creation)
			.limit(1)
		).run(as_dict=True)

		if not violation:
			continue

		deficit = flt(violation[0].qty_after_transaction, precision)
		if not (deficit < 0 and abs(deficit) > 0.0001):
			continue

		message = _("{0} units of {1} {2} needed in {3} on {4} for {5} to complete this transaction.").format(
			abs(deficit),
			_("Batch") if batch_no else _("Serial No"),
			bold(batch_no or serial_no),
			get_link_to_form("Warehouse", warehouse),
			format_datetime(violation[0].posting_datetime),
			get_link_to_form(violation[0].voucher_type, violation[0].voucher_no),
		)

		if serial_no:
			reservation = get_serial_no_reservation(item_code, serial_no, warehouse)
			if reservation:
				message += " " + _("Serial No {0} is reserved for {1} via {2}.").format(
					bold(serial_no),
					reservation.voucher_type,
					get_link_to_form(reservation.voucher_type, reservation.voucher_no),
				)

		frappe.throw(message, NegativeStockError, title=_("Insufficient Stock"))


def repost_location_balance(row):
	"""Recompute qty_after_transaction and stock_value for one location key (item +
	warehouse + serial/batch), carrying the running balance in posting order like Stock
	Ledger Entry. Recomputing the whole key keeps backdated and out-of-order entries
	correct, and keeps BatchNoValuation's previous-row rate lookup accurate.
	"""
	entries = get_location_entries(row)
	qty_balance = 0.0
	value_balance = 0.0
	for entry in entries:
		qty_balance += flt(entry.qty)
		value_balance += flt(entry.stock_value_difference)

		updates = {}
		if flt(entry.qty_after_transaction) != qty_balance:
			updates["qty_after_transaction"] = qty_balance
		if flt(entry.stock_value) != value_balance:
			updates["stock_value"] = value_balance

		if updates:
			frappe.db.set_value("Stock Location Ledger", entry.name, updates, update_modified=False)


def get_location_entries(row):
	table = frappe.qb.DocType("Stock Location Ledger")
	condition = (table.item_code == row.get("item_code")) & (table.docstatus == 1)
	for field in ("warehouse", "serial_no", "batch_no"):
		value = row.get(field)
		condition = condition & (table[field] == value if value else table[field].isnull())

	return (
		frappe.qb.from_(table)
		.select(
			table.name,
			table.qty,
			table.qty_after_transaction,
			table.stock_value_difference,
			table.stock_value,
		)
		.where(condition)
		.orderby(table.posting_datetime, order=Order.asc)
		.orderby(table.creation, order=Order.asc)
		.orderby(table.idx, order=Order.asc)
		.orderby(table.name, order=Order.asc)
		.run(as_dict=True)
	)
