# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.query_builder import Order
from frappe.utils import flt

LOCATION_KEY_FIELDS = ("item_code", "warehouse", "serial_no", "batch_no")


class StockLocationLedger(Document):
	pass


def submit_stock_location_ledgers(voucher_type, voucher_no):
	_set_docstatus(voucher_type, voucher_no, from_docstatus=0, to_docstatus=1)
	repost_qty_after_transaction_for_voucher(voucher_type, voucher_no)


def cancel_stock_location_ledgers(voucher_type, voucher_no):
	_set_docstatus(voucher_type, voucher_no, from_docstatus=1, to_docstatus=2, is_cancelled=1)
	repost_qty_after_transaction_for_voucher(voucher_type, voucher_no, include_cancelled=True)


def _set_docstatus(voucher_type, voucher_no, from_docstatus, to_docstatus, is_cancelled=0):
	table = frappe.qb.DocType("Stock Location Ledger")
	query = (
		frappe.qb.update(table)
		.set(table.docstatus, to_docstatus)
		.set(table.modified, frappe.utils.now())
		.set(table.modified_by, frappe.session.user)
		.where(
			(table.voucher_type == voucher_type)
			& (table.voucher_no == voucher_no)
			& (table.docstatus == from_docstatus)
		)
	)

	if is_cancelled:
		query = query.set(table.is_cancelled, 1)

	query.run()


def repost_qty_after_transaction_for_voucher(voucher_type, voucher_no, include_cancelled=False):
	table = frappe.qb.DocType("Stock Location Ledger")
	condition = (table.voucher_type == voucher_type) & (table.voucher_no == voucher_no)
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
	condition = (table.item_code == row.get("item_code")) & (table.is_cancelled == 0)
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
