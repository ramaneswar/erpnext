# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe

from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import (
	cancel_stock_location_ledgers,
	repost_location_balance,
	submit_stock_location_ledgers,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestStockLocationLedger(ERPNextTestSuite):
	def make_draft_ledger(self, voucher_no, qty=1, batch_no=None, posting_datetime=None, submit=False):
		doc = frappe.get_doc(
			{
				"doctype": "Stock Location Ledger",
				"item_code": self.item,
				"warehouse": "_Test Warehouse - _TC",
				"company": "_Test Company",
				"qty": qty,
				"batch_no": batch_no,
				"is_outward": 1 if qty < 0 else 0,
				"voucher_type": "Stock Entry",
				"voucher_no": voucher_no,
				"voucher_detail_no": frappe.generate_hash(length=10),
				"posting_datetime": posting_datetime or frappe.utils.now(),
			}
		)
		doc.flags.ignore_links = True
		doc.insert(ignore_permissions=True)
		if submit:
			frappe.db.set_value("Stock Location Ledger", doc.name, "docstatus", 1)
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
			self.assertEqual(frappe.db.get_value("Stock Location Ledger", row.name, "docstatus"), 2)

	def test_transition_scoped_to_voucher(self):
		voucher_a = frappe.generate_hash(length=10)
		voucher_b = frappe.generate_hash(length=10)
		row_a = self.make_draft_ledger(voucher_a)
		row_b = self.make_draft_ledger(voucher_b)

		submit_stock_location_ledgers("Stock Entry", voucher_a)

		self.assertEqual(frappe.db.get_value("Stock Location Ledger", row_a.name, "docstatus"), 1)
		self.assertEqual(frappe.db.get_value("Stock Location Ledger", row_b.name, "docstatus"), 0)

	def qty_after(self, name):
		return frappe.db.get_value("Stock Location Ledger", name, "qty_after_transaction")

	def test_running_balance_maintained_in_posting_order(self):
		batch = frappe.generate_hash(length=10)
		r1 = self.make_draft_ledger(frappe.generate_hash(length=10), qty=10, batch_no=batch, submit=True)
		r2 = self.make_draft_ledger(frappe.generate_hash(length=10), qty=-4, batch_no=batch, submit=True)
		r3 = self.make_draft_ledger(frappe.generate_hash(length=10), qty=6, batch_no=batch, submit=True)

		repost_location_balance(
			{"item_code": self.item, "warehouse": "_Test Warehouse - _TC", "batch_no": batch}
		)

		self.assertEqual(self.qty_after(r1.name), 10)
		self.assertEqual(self.qty_after(r2.name), 6)
		self.assertEqual(self.qty_after(r3.name), 12)

	def test_draft_rows_excluded_from_balance_until_submitted(self):
		batch = frappe.generate_hash(length=10)
		submitted = self.make_draft_ledger(
			frappe.generate_hash(length=10), qty=10, batch_no=batch, submit=True
		)
		draft = self.make_draft_ledger(frappe.generate_hash(length=10), qty=-4, batch_no=batch)

		repost_location_balance(
			{"item_code": self.item, "warehouse": "_Test Warehouse - _TC", "batch_no": batch}
		)

		self.assertEqual(self.qty_after(submitted.name), 10)
		self.assertEqual(self.qty_after(draft.name), 0)

		frappe.db.set_value("Stock Location Ledger", draft.name, "docstatus", 1)
		repost_location_balance(
			{"item_code": self.item, "warehouse": "_Test Warehouse - _TC", "batch_no": batch}
		)
		self.assertEqual(self.qty_after(draft.name), 6)

	def test_draft_ledgers_reconciled_with_valuation_on_posting(self):
		from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import (
			make_stock_location_ledgers_from_sle,
		)

		batch = frappe.generate_hash(length=10)
		voucher_no = frappe.generate_hash(length=10)
		detail_no = frappe.generate_hash(length=10)

		draft = self.make_draft_ledger(voucher_no, qty=8, batch_no=batch)
		frappe.db.set_value("Stock Location Ledger", draft.name, "voucher_detail_no", detail_no)
		self.assertEqual(frappe.db.get_value("Stock Location Ledger", draft.name, "incoming_rate"), 0)

		sle = frappe._dict(
			{
				"item_code": self.item,
				"warehouse": "_Test Warehouse - _TC",
				"company": "_Test Company",
				"batch_no": batch,
				"actual_qty": 8,
				"incoming_rate": 100,
				"voucher_type": "Stock Entry",
				"voucher_no": voucher_no,
				"voucher_detail_no": detail_no,
				"posting_datetime": frappe.utils.now(),
				"is_cancelled": 0,
			}
		)
		make_stock_location_ledgers_from_sle(sle)

		row = frappe.db.get_value(
			"Stock Location Ledger",
			{"voucher_no": voucher_no, "batch_no": batch},
			["name", "docstatus", "incoming_rate", "qty_after_transaction"],
			as_dict=True,
		)
		self.assertEqual(row.name, draft.name)
		self.assertEqual(row.docstatus, 1)
		self.assertEqual(row.incoming_rate, 100)
		self.assertEqual(row.qty_after_transaction, 8)

	def test_backdated_entry_recomputes_following_balances(self):
		batch = frappe.generate_hash(length=10)
		later = self.make_draft_ledger(
			frappe.generate_hash(length=10),
			qty=10,
			batch_no=batch,
			posting_datetime="2026-07-10 10:00:00",
			submit=True,
		)
		repost_location_balance(
			{"item_code": self.item, "warehouse": "_Test Warehouse - _TC", "batch_no": batch}
		)
		self.assertEqual(self.qty_after(later.name), 10)

		# insert an entry dated BEFORE the existing one
		earlier = self.make_draft_ledger(
			frappe.generate_hash(length=10),
			qty=3,
			batch_no=batch,
			posting_datetime="2026-07-05 10:00:00",
			submit=True,
		)
		repost_location_balance(
			{"item_code": self.item, "warehouse": "_Test Warehouse - _TC", "batch_no": batch}
		)

		self.assertEqual(self.qty_after(earlier.name), 3)
		self.assertEqual(self.qty_after(later.name), 13)

	def test_balance_isolated_per_batch(self):
		batch_a = frappe.generate_hash(length=10)
		batch_b = frappe.generate_hash(length=10)
		a = self.make_draft_ledger(frappe.generate_hash(length=10), qty=7, batch_no=batch_a, submit=True)
		b = self.make_draft_ledger(frappe.generate_hash(length=10), qty=5, batch_no=batch_b, submit=True)

		for batch in (batch_a, batch_b):
			repost_location_balance(
				{"item_code": self.item, "warehouse": "_Test Warehouse - _TC", "batch_no": batch}
			)

		self.assertEqual(self.qty_after(a.name), 7)
		self.assertEqual(self.qty_after(b.name), 5)

	def test_ledger_created_from_stock_ledger_entry(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		batch_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "SLL-BCH-.####",
				"valuation_rate": 100,
			}
		).name

		se = make_stock_entry(item_code=batch_item, target="_Test Warehouse - _TC", qty=8, basic_rate=100)

		rows = frappe.get_all(
			"Stock Location Ledger",
			filters={"voucher_no": se.name, "docstatus": 1},
			fields=["batch_no", "qty", "qty_after_transaction", "docstatus", "warehouse"],
		)
		self.assertTrue(rows)
		self.assertEqual(sum(r.qty for r in rows), 8)
		self.assertEqual(rows[0].docstatus, 1)
		self.assertEqual(rows[0].qty_after_transaction, 8)

		se.cancel()
		cancelled = frappe.db.count("Stock Location Ledger", {"voucher_no": se.name, "docstatus": 2})
		self.assertTrue(cancelled)

	def test_voucher_reader_returns_batches(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
		from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import (
			get_batches_for_voucher,
		)

		batch_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "SLL-RD-.####",
				"valuation_rate": 100,
			}
		).name
		se = make_stock_entry(item_code=batch_item, target="_Test Warehouse - _TC", qty=6, basic_rate=100)

		from_ledger = get_batches_for_voucher(se.doctype, se.name, se.items[0].name, "_Test Warehouse - _TC")

		self.assertEqual(sum(from_ledger.values()), 6)

	def test_voucher_reader_returns_serial_nos(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
		from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import (
			get_serial_nos_for_voucher,
		)

		serial_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "SLL-SN-.####",
				"valuation_rate": 100,
			}
		).name
		se = make_stock_entry(item_code=serial_item, target="_Test Warehouse - _TC", qty=3, basic_rate=100)

		from_ledger = get_serial_nos_for_voucher(
			se.doctype, se.name, se.items[0].name, "_Test Warehouse - _TC"
		)

		self.assertEqual(len(from_ledger), 3)
