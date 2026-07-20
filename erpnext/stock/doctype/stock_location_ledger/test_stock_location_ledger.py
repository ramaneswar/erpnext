# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe

from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import (
	cancel_stock_location_ledgers,
	submit_stock_location_ledgers,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestStockLocationLedger(ERPNextTestSuite):
	def make_draft_ledger(self, voucher_no, qty=1):
		doc = frappe.get_doc(
			{
				"doctype": "Stock Location Ledger",
				"item_code": self.item,
				"warehouse": "_Test Warehouse - _TC",
				"company": "_Test Company",
				"qty": qty,
				"voucher_type": "Stock Entry",
				"voucher_no": voucher_no,
				"voucher_detail_no": frappe.generate_hash(length=10),
				"posting_datetime": frappe.utils.now(),
			}
		)
		doc.insert(ignore_permissions=True)
		return doc

	def setUp(self):
		self.item = make_item(properties={"is_stock_item": 1}).name

	def test_qb_submit_and_cancel_transitions(self):
		voucher_no = frappe.generate_hash(length=10)
		rows = [self.make_draft_ledger(voucher_no) for _ in range(3)]

		for row in rows:
			self.assertEqual(frappe.db.get_value("Stock Location Ledger", row.name, "docstatus"), 0)

		submit_stock_location_ledgers("Stock Entry", voucher_no)
		for row in rows:
			self.assertEqual(frappe.db.get_value("Stock Location Ledger", row.name, "docstatus"), 1)

		cancel_stock_location_ledgers("Stock Entry", voucher_no)
		for row in rows:
			values = frappe.db.get_value(
				"Stock Location Ledger", row.name, ["docstatus", "is_cancelled"], as_dict=True
			)
			self.assertEqual(values.docstatus, 2)
			self.assertEqual(values.is_cancelled, 1)

	def test_transition_scoped_to_voucher(self):
		voucher_a = frappe.generate_hash(length=10)
		voucher_b = frappe.generate_hash(length=10)
		row_a = self.make_draft_ledger(voucher_a)
		row_b = self.make_draft_ledger(voucher_b)

		submit_stock_location_ledgers("Stock Entry", voucher_a)

		self.assertEqual(frappe.db.get_value("Stock Location Ledger", row_a.name, "docstatus"), 1)
		self.assertEqual(frappe.db.get_value("Stock Location Ledger", row_b.name, "docstatus"), 0)
