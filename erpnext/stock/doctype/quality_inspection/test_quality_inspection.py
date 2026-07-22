# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors and Contributors
# See license.txt

import frappe
from frappe.utils import nowdate

from erpnext.stock.doctype.item.test_item import create_item
from erpnext.tests.utils import ERPNextTestSuite


class TestNonNumericAcceptance(ERPNextTestSuite):
	def test_acceptance_value_comparison_is_case_insensitive(self):
		create_quality_inspection_parameter("_Test Casefold Parameter")
		inspection = frappe.new_doc("Quality Inspection")
		reading = inspection.append(
			"readings",
			{
				"specification": "_Test Casefold Parameter",
				"numeric": 0,
				"value": "Yes",
				"reading_value": " yes ",
			},
		)

		# "yes" with different casing/whitespace passes a criteria of "Yes"
		inspection.set_status_based_on_acceptance_values(reading)
		self.assertEqual(reading.status, "Accepted")

		reading.reading_value = "no"
		inspection.set_status_based_on_acceptance_values(reading)
		self.assertEqual(reading.status, "Rejected")

		# an unrecorded reading is a draft in progress, not a rejection
		reading.reading_value = "  "
		reading.status = "Accepted"
		inspection.set_status_based_on_acceptance_values(reading)
		self.assertEqual(reading.status, "Accepted")


class TestManualUnitEntry(ERPNextTestSuite):
	def test_manual_unit_entry_keeps_its_status(self):
		create_quality_inspection_parameter("_Test Manual Unit Parameter")
		inspection = frappe.new_doc("Quality Inspection")
		for unit_no, manual in ((1, 1), (2, 0)):
			inspection.append(
				"unit_readings",
				{
					"unit_no": unit_no,
					"specification": "_Test Manual Unit Parameter",
					"numeric": 1,
					"min_value": 0,
					"max_value": 0.5,
					"reading_value": "0.9",
					"status": "Accepted",
					"manual_inspection": manual,
				},
			)

		inspection.evaluate_unit_entry_statuses()

		# a deviation-approved unit keeps its hand-set verdict, reading on record
		self.assertEqual(inspection.unit_readings[0].status, "Accepted")
		self.assertEqual(inspection.unit_readings[1].status, "Rejected")

	def test_manual_unit_entry_needs_no_reading(self):
		inspection = frappe.new_doc("Quality Inspection")
		inspection.inspection_basis = "Each Quantity"
		inspection.unit_quantity = 2
		inspection.append(
			"unit_readings",
			{
				"unit_no": 1,
				"specification": "_Test Manual Unit Parameter",
				"reading_value": "0.3",
				"status": "Accepted",
			},
		)
		inspection.append(
			"unit_readings",
			{
				"unit_no": 2,
				"specification": "_Test Manual Unit Parameter",
				"status": "Rejected",
				"manual_inspection": 1,
			},
		)
		inspection.validate_unit_readings_complete()

		# unchecked, the same blank row is an untouched unit and is refused
		inspection.unit_readings[1].manual_inspection = 0
		self.assertRaises(frappe.ValidationError, inspection.validate_unit_readings_complete)


class TestUnitAutoNumbering(ERPNextTestSuite):
	def test_rows_number_themselves_from_serials(self):
		inspection = frappe.new_doc("Quality Inspection")
		for specification, serial in (("P", "S-1"), ("Q", "S-1"), ("P", "S-2"), ("P", None)):
			inspection.append(
				"unit_readings",
				{"specification": specification, "serial_no": serial, "status": "Accepted"},
			)
		inspection.unit_readings[3].unit_no = 9

		inspection.assign_unit_numbers_from_serials()

		# same serial, same unit; a new serial takes the next free number;
		# a hand-numbered serial-less row keeps its number
		self.assertEqual([entry.unit_no for entry in inspection.unit_readings], [10, 10, 11, 9])


class TestSampleWithinDecided(ERPNextTestSuite):
	def test_oversized_sample_is_refused_on_save(self):
		inspection = frappe.new_doc("Quality Inspection")
		inspection.inspection_basis = "Sample"
		inspection.sample_size = 4
		inspection.decided_quantity = 3
		self.assertRaises(frappe.ValidationError, inspection.validate_sample_within_decided)

		inspection.decided_quantity = 4
		inspection.validate_sample_within_decided()


class TestQualityInspectionJobCardReference(ERPNextTestSuite):
	def test_qi_updates_job_card_reference(self):
		"""Submitting a QI with reference_type 'Job Card' writes its name onto the
		Job Card's quality_inspection field (the Job Card branch of
		QualityInspection.update_qc_reference)."""
		create_item("_Test Item")

		# Job Card whose production_item matches the QI item_code -> must be updated.
		matching_jc = make_minimal_job_card(production_item="_Test Item")
		# Job Card with a different production_item -> the production_item filter must
		# keep it untouched.
		other_item = create_item("_Test Item for QC " + frappe.utils.random_string(6)).name
		non_matching_jc = make_minimal_job_card(production_item=other_item)

		qa = create_quality_inspection(
			item_code="_Test Item",
			reference_type="Job Card",
			reference_name=matching_jc,
		)

		# The converted UPDATE wrote the QI name onto the matching Job Card.
		self.assertEqual(
			frappe.db.get_value("Job Card", matching_jc, "quality_inspection"),
			qa.name,
		)
		# The production_item filter excluded the Job Card with a different item.
		self.assertFalse(frappe.db.get_value("Job Card", non_matching_jc, "quality_inspection"))

	def test_qi_job_card_reference_respects_production_item(self):
		"""A QI referencing a Job Card whose production_item does not match the
		QI's item_code is refused outright, so the Job Card stays untouched."""
		create_item("_Test Item")
		mismatch_item = create_item("_Test Item Mismatch QC " + frappe.utils.random_string(6)).name

		# Job Card produces a different item than the QI's item_code.
		jc = make_minimal_job_card(production_item=mismatch_item)

		self.assertRaises(
			frappe.ValidationError,
			create_quality_inspection,
			item_code="_Test Item",
			reference_type="Job Card",
			reference_name=jc,
		)
		self.assertFalse(frappe.db.get_value("Job Card", jc, "quality_inspection"))


def make_minimal_job_card(production_item):
	"""db_insert a minimal submitted Job Card row carrying only the columns the
	converted UPDATE reads (name, production_item, quality_inspection, modified)."""
	jc = frappe.new_doc("Job Card")
	jc.name = "_T-Job Card-" + frappe.utils.random_string(10)
	jc.flags.name_set = True
	jc.production_item = production_item
	jc.company = "_Test Company"
	jc.for_quantity = 1
	jc.docstatus = 1
	jc.db_insert()
	return jc.name


def create_quality_inspection(**args):
	args = frappe._dict(args)
	qa = frappe.new_doc("Quality Inspection")
	qa.report_date = nowdate()
	qa.inspection_type = args.inspection_type or "Outgoing"
	qa.reference_type = args.reference_type
	qa.reference_name = args.reference_name
	qa.item_code = args.item_code or "_Test Item with QA"
	qa.sample_size = 1
	qa.inspected_by = frappe.session.user
	qa.status = args.status or "Accepted"

	if not args.readings:
		create_quality_inspection_parameter("Size")
		readings = {"specification": "Size", "numeric": 1, "min_value": 0, "max_value": 10, "reading_1": "5"}
		if args.status == "Rejected":
			readings["reading_1"] = "12"  # status is auto set in child on save
	else:
		readings = args.readings

	if isinstance(readings, list):
		for entry in readings:
			create_quality_inspection_parameter(entry["specification"])
			qa.append("readings", entry)
	else:
		qa.append("readings", readings)

	if not args.do_not_save:
		qa.save()
		if not args.do_not_submit:
			qa.submit()

	return qa


def create_quality_inspection_parameter(parameter):
	if not frappe.db.exists("Quality Inspection Parameter", parameter):
		frappe.get_doc(
			{"doctype": "Quality Inspection Parameter", "parameter": parameter, "description": parameter}
		).insert()
