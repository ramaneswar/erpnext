import frappe
from frappe.query_builder.functions import Coalesce

from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import repost_location_balance

BATCH_SIZE = 5000

SLL_FIELDS = [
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
	"delivered_qty",
	"incoming_rate",
	"outgoing_rate",
	"stock_value_difference",
	"is_outward",
	"stock_queue",
	"reference_for_reservation",
	"voucher_type",
	"voucher_no",
	"voucher_detail_no",
	"posting_datetime",
	"type_of_transaction",
	"is_cancelled",
]


def execute():
	if not frappe.db.table_exists("Serial and Batch Entry"):
		return

	migrated_keys = set()
	start = 0
	while rows := get_entry_batch(start):
		values = [to_values(row) for row in rows]
		frappe.db.bulk_insert("Stock Location Ledger", SLL_FIELDS, values, ignore_duplicates=True)
		migrated_keys.update((row.item_code, row.warehouse, row.serial_no, row.batch_no) for row in rows)
		start += BATCH_SIZE

	repost_migrated_balances(migrated_keys)


def get_entry_batch(start):
	entry = frappe.qb.DocType("Serial and Batch Entry")
	bundle = frappe.qb.DocType("Serial and Batch Bundle")
	return (
		frappe.qb.from_(entry)
		.inner_join(bundle)
		.on(entry.parent == bundle.name)
		.select(
			entry.name,
			entry.idx,
			entry.creation,
			entry.modified,
			entry.modified_by,
			entry.owner,
			bundle.docstatus.as_("docstatus"),
			bundle.company.as_("company"),
			Coalesce(entry.item_code, bundle.item_code).as_("item_code"),
			entry.serial_no,
			entry.batch_no,
			Coalesce(entry.warehouse, bundle.warehouse).as_("warehouse"),
			entry.qty,
			entry.delivered_qty,
			entry.incoming_rate,
			entry.outgoing_rate,
			entry.stock_value_difference,
			entry.is_outward,
			entry.stock_queue,
			entry.reference_for_reservation,
			Coalesce(entry.voucher_type, bundle.voucher_type).as_("voucher_type"),
			Coalesce(entry.voucher_no, bundle.voucher_no).as_("voucher_no"),
			Coalesce(entry.voucher_detail_no, bundle.voucher_detail_no).as_("voucher_detail_no"),
			Coalesce(entry.posting_datetime, bundle.posting_datetime).as_("posting_datetime"),
			Coalesce(entry.type_of_transaction, bundle.type_of_transaction).as_("type_of_transaction"),
			entry.is_cancelled,
		)
		.orderby(entry.name)
		.limit(BATCH_SIZE)
		.offset(start)
		.run(as_dict=True)
	)


def to_values(row):
	return (
		row.name,
		row.creation,
		row.modified,
		row.modified_by,
		row.owner,
		row.docstatus,
		row.idx,
		row.item_code,
		row.serial_no,
		row.batch_no,
		row.warehouse,
		row.company,
		row.qty,
		row.delivered_qty,
		row.incoming_rate,
		row.outgoing_rate,
		row.stock_value_difference,
		row.is_outward,
		row.stock_queue,
		row.reference_for_reservation,
		row.voucher_type,
		row.voucher_no,
		row.voucher_detail_no,
		row.posting_datetime,
		row.type_of_transaction,
		row.is_cancelled,
	)


def repost_migrated_balances(keys):
	for item_code, warehouse, serial_no, batch_no in keys:
		repost_location_balance(
			{
				"item_code": item_code,
				"warehouse": warehouse,
				"serial_no": serial_no,
				"batch_no": batch_no,
			}
		)
