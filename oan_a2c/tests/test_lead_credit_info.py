import unittest

import frappe

from oan_a2c.api.v1.leads import (
	add_lead_credit_info,
	get_lead_credit_infos,
	get_lead_metadata,
	update_lead_credit_info,
)


class TestLeadCreditInfo(unittest.TestCase):
	"""
	Tests for the A2C Credit Information DocType, controller validations, and REST APIs.
	"""

	TEST_PHONE = "+251977000001"

	@classmethod
	def setUpClass(cls):
		frappe.set_user("Administrator")
		cls._clear_records()

		# Create a test Lead to link to
		cls.lead = frappe.new_doc("A2C Lead")
		cls.lead.phone_number = cls.TEST_PHONE
		cls.lead.lead_source = "Agent Entry"
		cls.lead.status = "Active"
		cls.lead.insert(ignore_permissions=True)
		cls.lead_id = cls.lead.name

		bank_name = f"TB_{frappe.generate_hash(length=6)}"
		bank_doc = frappe.get_doc(
			{
				"doctype": "A2C Participating Bank",
				"registered_city": "Test City",
				"kyc_document": "/private/files/test_kyc.pdf",
				"gro_name": "Test GRO",
				"ops_name": "Test Ops",
				"bank_name": f"Test Bank {bank_name}",
				"bank_code": bank_name,
				"status": "Active",
				"entity_type": "Commercial Bank",
				"registered_email": f"{bank_name.lower()}@test.com",
				"registered_phone": "+251911000000",
				"registered_region": "Addis Ababa",
				"registered_country": "Ethiopia",
			}
		).insert(ignore_permissions=True)
		cls.bank = bank_doc.name

		prod = (
			frappe.get_doc(
				{
					"doctype": "A2C Loan Product",
					"product_name": f"Test Product Active {bank_name}",
					"bank": cls.bank,
					"status": "Active",
					"min_interest_rate": 5,
					"min_amount": 1000,
					"max_amount": 200000,
					"tenure_months": 12,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)
		cls.test_product = prod

		cls.second_product = (
			frappe.get_doc(
				{
					"doctype": "A2C Loan Product",
					"product_name": f"Test Product Second {bank_name}",
					"bank": cls.bank,
					"status": "Active",
					"min_interest_rate": 5,
					"min_amount": 1000,
					"max_amount": 500000,
					"tenure_months": 24,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)

		archived_prod = (
			frappe.get_doc(
				{
					"doctype": "A2C Loan Product",
					"product_name": f"Test Product Archived {bank_name}",
					"bank": cls.bank,
					"status": "Archived",
					"min_interest_rate": 5,
					"min_amount": 1000,
					"max_amount": 200000,
					"tenure_months": 12,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)
		frappe.db.set_value("A2C Loan Product", archived_prod, "status", "Archived")
		cls.archived_product = archived_prod

		# A2C-575: an Active product whose bank is Suspended.
		suspended_code = f"TBS_{frappe.generate_hash(length=6)}"
		cls.suspended_bank = (
			frappe.get_doc(
				{
					"doctype": "A2C Participating Bank",
					"registered_city": "Test City",
					"kyc_document": "/private/files/test_kyc.pdf",
					"gro_name": "Test GRO",
					"ops_name": "Test Ops",
					"bank_name": f"Test Bank {suspended_code}",
					"bank_code": suspended_code,
					"status": "Active",
					"entity_type": "Commercial Bank",
					"registered_email": f"{suspended_code.lower()}@test.com",
					"registered_phone": "+251911000000",
					"registered_region": "Addis Ababa",
					"registered_country": "Ethiopia",
				}
			)
			.insert(ignore_permissions=True)
			.name
		)
		cls.suspended_bank_product = (
			frappe.get_doc(
				{
					"doctype": "A2C Loan Product",
					"product_name": f"Test Product Suspended Bank {suspended_code}",
					"bank": cls.suspended_bank,
					"status": "Active",
					"min_interest_rate": 5,
					"min_amount": 1000,
					"max_amount": 200000,
					"tenure_months": 12,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)
		frappe.db.set_value("A2C Participating Bank", cls.suspended_bank, "status", "Suspended")

		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		cls._clear_records()
		frappe.db.commit()

	@classmethod
	def _clear_records(cls):
		# Delete all Credit Information records
		for name in frappe.get_all("A2C Credit Information", pluck="name"):
			frappe.delete_doc("A2C Credit Information", name, ignore_permissions=True, force=True)

		# Delete our specific testing lead
		for name in frappe.get_all("A2C Lead", filters={"phone_number": cls.TEST_PHONE}, pluck="name"):
			frappe.delete_doc("A2C Lead", name, ignore_permissions=True, force=True)

	def setUp(self):
		frappe.set_user("Administrator")
		# The endpoints are called directly, so an earlier test's thrown message would
		# otherwise still be in message_log and be joined into this test's error.
		frappe.clear_messages()
		# Delete credit information records before each test
		for name in frappe.get_all("A2C Credit Information", pluck="name"):
			frappe.delete_doc("A2C Credit Information", name, ignore_permissions=True, force=True)
		frappe.db.delete("A2C Lead Audit Event", {"lead": self.lead_id})
		# Some tests move the shared lead along its workflow; start each one from Active.
		frappe.db.set_value("A2C Lead", self.lead_id, "status", "Active", update_modified=False)
		frappe.db.commit()

	def _add(self, loan_amount=50000, purpose_message="Seeds for the season"):
		res = add_lead_credit_info(
			lead_id=self.lead_id,
			loan_type="Input loan (seeds, agrochemicals)",
			loan_amount=loan_amount,
			purpose_message=purpose_message,
			loan_product=self.test_product,
		)
		self.assertEqual(res["status"], "success", res)
		return res["data"]["credit_info_id"]

	def test_1_create_credit_info_success(self):
		"""Verifies that a valid credit info document is created and inserts timeline comment."""
		res = add_lead_credit_info(
			lead_id=self.lead_id,
			loan_type="Input loan (seeds, agrochemicals)",
			loan_amount=90000,
			purpose_message="Seeds and fertilizer for next planting season.",
			loan_product=self.test_product,
		)

		self.assertEqual(res["status"], "success")
		self.assertTrue(res["data"]["credit_info_id"].startswith("LCR-"))

		# Verify DB values
		doc = frappe.get_doc("A2C Credit Information", res["data"]["credit_info_id"])
		self.assertEqual(doc.lead, self.lead_id)
		self.assertEqual(float(doc.loan_amount), 90000.00)
		self.assertEqual(doc.purpose_message, "Seeds and fertilizer for next planting season.")
		self.assertEqual(doc.created_by, "Administrator")

		# Verify lead timeline audit events
		events = frappe.get_all(
			"A2C Lead Audit Event", filters={"lead": self.lead_id}, fields=["event_description"]
		)
		self.assertTrue(any("Credit Information added" in e["event_description"] for e in events))

	def test_2_create_credit_info_invalid_amount_throws(self):
		"""Verifies that negative or zero amounts are rejected by the controller validation."""
		# Zero amount
		with self.assertRaises(frappe.ValidationError):
			doc = frappe.new_doc("A2C Credit Information")
			doc.lead = self.lead_id
			doc.loan_type = "Input loan (seeds, agrochemicals)"
			doc.loan_amount = 0
			doc.purpose_message = "Valid message"
			doc.loan_product = self.test_product
			doc.insert()

		# Negative amount
		with self.assertRaises(frappe.ValidationError):
			doc = frappe.new_doc("A2C Credit Information")
			doc.lead = self.lead_id
			doc.loan_type = "Input loan (seeds, agrochemicals)"
			doc.loan_amount = -500.50
			doc.purpose_message = "Valid message"
			doc.loan_product = self.test_product
			doc.insert()

	def test_3_create_credit_info_nonexistent_lead_throws(self):
		"""Verifies controller rejects linking to nonexistent lead."""
		with self.assertRaises(frappe.LinkValidationError):
			doc = frappe.new_doc("A2C Credit Information")
			doc.lead = "LEAD-NONEXISTENT-99999"
			doc.loan_type = "Input loan (seeds, agrochemicals)"
			doc.loan_amount = 1000
			doc.purpose_message = "Valid message"
			doc.loan_product = self.test_product
			doc.insert()

	def test_4_get_lead_credit_infos_returns_product(self):
		"""GET returns the lead's single entry with its product, for the edit form."""
		self._add(loan_amount=50000)

		res = get_lead_credit_infos(lead_id=self.lead_id)
		self.assertEqual(res["status"], "success")
		self.assertEqual(len(res["data"]), 1)

		row = res["data"][0]
		self.assertEqual(float(row["loan_amount"]), 50000.00)
		self.assertEqual(row["loan_product"], self.test_product)

	def test_5_archived_loan_product_rejected(self):
		"""Verifies that add_lead_credit_info rejects inactive/archived products."""
		res = add_lead_credit_info(
			lead_id=self.lead_id,
			loan_type="Input loan (seeds, agrochemicals)",
			loan_amount=50000,
			purpose_message="Trying to use archived product",
			loan_product=self.archived_product,
		)
		self.assertEqual(res["status"], "error")
		# One message for every path, without the product's status (A2C-575 review).
		self.assertEqual(res["message"], f"Loan Product {self.archived_product} is not active.")

	def test_6_loan_amount_exceeding_max_rejected(self):
		"""Verifies that loan amounts above product max_amount are rejected."""
		res = add_lead_credit_info(
			lead_id=self.lead_id,
			loan_type="Input loan (seeds, agrochemicals)",
			loan_amount=250000,  # Max is 200000
			purpose_message="Amount too high",
			loan_product=self.test_product,
		)
		self.assertEqual(res["status"], "error")

	def test_7_loan_amount_below_min_rejected(self):
		"""Verifies that loan amounts below product min_amount are rejected."""
		res = add_lead_credit_info(
			lead_id=self.lead_id,
			loan_type="Input loan (seeds, agrochemicals)",
			loan_amount=500,  # Min is 1000
			purpose_message="Amount too low",
			loan_product=self.test_product,
		)
		self.assertEqual(res["status"], "error")

	# ------------------------------------------------------------------
	# A2C-561: one credit entry per lead, edited in place, never deleted
	# ------------------------------------------------------------------

	def _credit_count(self):
		return frappe.db.count("A2C Credit Information", {"lead": self.lead_id})

	def _update(self, credit_info_id, **changes):
		return update_lead_credit_info(lead_id=self.lead_id, credit_info_id=credit_info_id, **changes)

	def test_8_second_add_rejected(self):
		self._add(loan_amount=50000)

		# An archived product too: the duplicate is reported before any product check.
		res = add_lead_credit_info(
			lead_id=self.lead_id,
			loan_type="Land loan",
			loan_amount=60000,
			purpose_message="Second entry",
			loan_product=self.archived_product,
		)

		self.assertEqual(res["status"], "error")
		self.assertIn("already exists for this lead", res["message"])
		self.assertEqual(self._credit_count(), 1)

	def test_9_second_insert_rejected_by_controller(self):
		"""The rule holds outside the API too (Desk, imports)."""
		self._add()

		doc = frappe.new_doc("A2C Credit Information")
		doc.lead = self.lead_id
		doc.loan_type = "Land loan"
		doc.loan_amount = 5000
		doc.purpose_message = "Second entry"
		doc.loan_product = self.test_product
		with self.assertRaises(frappe.DuplicateEntryError):
			doc.insert(ignore_permissions=True)
		self.assertEqual(self._credit_count(), 1)

	def test_10_add_rejected_once_lead_verified(self):
		frappe.db.set_value("A2C Lead", self.lead_id, "status", "Rejected", update_modified=False)

		doc = frappe.new_doc("A2C Credit Information")
		doc.lead = self.lead_id
		doc.loan_type = "Land loan"
		doc.loan_amount = 5000
		doc.purpose_message = "Too late"
		doc.loan_product = self.test_product
		with self.assertRaisesRegex(frappe.ValidationError, "already Rejected"):
			doc.insert(ignore_permissions=True)
		self.assertEqual(self._credit_count(), 0)

	def test_11_update_amount_and_purpose(self):
		credit_id = self._add(loan_amount=50000)

		res = self._update(credit_id, loan_amount=75000, purpose_message="<b>Fertilizer</b> and seeds")

		self.assertEqual(res["status"], "success", res)
		doc = frappe.get_doc("A2C Credit Information", credit_id)
		self.assertEqual(float(doc.loan_amount), 75000.0)
		self.assertEqual(doc.purpose_message, "Fertilizer and seeds")
		self.assertEqual(float(frappe.db.get_value("A2C Lead", self.lead_id, "loan_amount")), 75000.0)
		events = frappe.get_all(
			"A2C Lead Audit Event",
			filters={"lead": self.lead_id, "event_type": "Credit Info Updated"},
			pluck="event_description",
		)
		self.assertTrue(any("75,000.00" in e for e in events), events)

	def test_12_update_loan_product(self):
		credit_id = self._add(loan_amount=50000)

		res = self._update(credit_id, loan_product=self.second_product, loan_type="Land loan")

		self.assertEqual(res["status"], "success", res)
		doc = frappe.get_doc("A2C Credit Information", credit_id)
		self.assertEqual(doc.loan_product, self.second_product)
		self.assertEqual(doc.loan_type, "Land loan")
		self.assertEqual(self._credit_count(), 1)

	def test_12b_update_loan_product_derives_loan_type(self):
		"""Without a loan type, the controller takes it from the new product's Category term."""
		credit_id = self._add(loan_amount=50000)
		h = frappe.generate_hash(length=6)
		term = frappe.get_doc(
			{
				"doctype": "A2C Term",
				"term_id": f"land-{h}",
				"term_name": f"Land Loans {h}",
				"slug": f"land-{h}",
			}
		).insert(ignore_permissions=True, ignore_mandatory=True)
		category = frappe.get_doc({"doctype": "A2C Term Category", "term": term.name}).insert(
			ignore_permissions=True, ignore_mandatory=True
		)
		relation = frappe.get_doc(
			{
				"doctype": "A2C Term Relationship",
				"loan_product": self.second_product,
				"term_type": "Category",
				"term_category": category.name,
				"bank": self.bank,
			}
		).insert(ignore_permissions=True, ignore_mandatory=True)
		try:
			res = self._update(credit_id, loan_product=self.second_product)

			self.assertEqual(res["status"], "success", res)
			doc = frappe.get_doc("A2C Credit Information", credit_id)
			self.assertEqual(doc.loan_product, self.second_product)
			self.assertEqual(doc.loan_type, f"Land Loans {h}")
		finally:
			frappe.db.delete("A2C Term Relationship", {"name": relation.name})
			frappe.db.delete("A2C Term Category", {"name": category.name})
			frappe.db.delete("A2C Term", {"name": term.name})

	def test_13_update_amount_outside_product_range_rejected(self):
		credit_id = self._add(loan_amount=50000)

		res = self._update(credit_id, loan_amount=250000)  # max is 200000

		self.assertEqual(res["status"], "error")
		self.assertEqual(
			float(frappe.db.get_value("A2C Credit Information", credit_id, "loan_amount")), 50000.0
		)

	def test_14_update_unknown_credit_info_rejected(self):
		self._add()

		res = self._update("LCR-DOES-NOT-EXIST", loan_amount=60000)

		self.assertEqual(res["status"], "error")
		self.assertEqual(res["code"], "NOT_FOUND")

	def test_15_update_allowed_while_lead_verified(self):
		credit_id = self._add(loan_amount=50000)
		frappe.db.set_value("A2C Lead", self.lead_id, "status", "Verified", update_modified=False)

		res = self._update(credit_id, loan_amount=80000)

		self.assertEqual(res["status"], "success", res)

	def test_16_update_allowed_while_application_not_terminal(self):
		credit_id = self._add(loan_amount=50000)
		app = frappe.new_doc("A2C Loan Application")
		app.name = f"TEST-A2C561-{frappe.generate_hash(length=6)}"
		app.lead_id = self.lead_id
		app.db_insert()
		try:
			frappe.db.set_value("A2C Lead", self.lead_id, "status", "Loan In Review", update_modified=False)
			res = self._update(credit_id, loan_amount=80000)
			self.assertEqual(res["status"], "success", res)
			self.assertEqual(
				float(frappe.db.get_value("A2C Credit Information", credit_id, "loan_amount")), 80000.0
			)

			frappe.db.set_value("A2C Lead", self.lead_id, "status", "Loan Disbursed", update_modified=False)
			res_disbursed = self._update(credit_id, loan_amount=90000)
			self.assertEqual(res_disbursed["status"], "error")
			self.assertIn("Loan Disbursed", res_disbursed["message"])
			self.assertEqual(
				float(frappe.db.get_value("A2C Credit Information", credit_id, "loan_amount")), 80000.0
			)
		finally:
			frappe.db.delete("A2C Loan Application", {"name": app.name})

	def test_17_update_rejected_when_lead_rejected(self):
		credit_id = self._add(loan_amount=50000)
		frappe.db.set_value("A2C Lead", self.lead_id, "status", "Rejected", update_modified=False)

		res = self._update(credit_id, loan_amount=80000)

		self.assertEqual(res["status"], "error")
		self.assertIn("Rejected", res["message"])

	def test_18_update_without_change_is_a_no_op(self):
		credit_id = self._add(loan_amount=50000)

		res = self._update(credit_id, loan_amount=50000)

		self.assertEqual(res["status"], "success")
		self.assertEqual(res["message"], "Credit information is unchanged.")
		self.assertFalse(
			frappe.db.exists(
				"A2C Lead Audit Event", {"lead": self.lead_id, "event_type": "Credit Info Updated"}
			)
		)

	def test_19_update_requires_a_field(self):
		credit_id = self._add()

		res = self._update(credit_id)

		self.assertEqual(res["status"], "error")

	def test_20_dedupe_patch_keeps_newest_entry(self):
		from oan_a2c.patches.dedupe_lead_credit_information import execute

		# Leads from before A2C-561 may hold several rows; plant them past the guard.
		names = []
		for amount, created in ((10000, "2026-01-01 10:00:00"), (20000, "2026-01-02 10:00:00")):
			doc = frappe.new_doc("A2C Credit Information")
			doc.name = f"LCR-TEST561-{frappe.generate_hash(length=6)}"
			doc.lead = self.lead_id
			doc.loan_type = "Land loan"
			doc.loan_amount = amount
			doc.purpose_message = "Legacy entry"
			doc.loan_product = self.test_product
			doc.creation = doc.modified = created
			doc.db_insert()
			names.append(doc.name)

		execute()

		remaining = frappe.get_all("A2C Credit Information", filters={"lead": self.lead_id}, pluck="name")
		self.assertEqual(remaining, [names[1]])
		self.assertEqual(float(frappe.db.get_value("A2C Lead", self.lead_id, "loan_amount")), 20000.0)

	# ------------------------------------------------------------------
	# A2C-575: products of a bank that is not Active cannot be chosen
	# ------------------------------------------------------------------

	def test_21_suspended_banks_product_rejected_with_clear_message(self):
		"""An Active product of a Suspended bank cannot be added as credit info."""
		res = add_lead_credit_info(
			lead_id=self.lead_id,
			loan_type="Input loan (seeds, agrochemicals)",
			loan_amount=50000,
			purpose_message="Product of a suspended bank",
			loan_product=self.suspended_bank_product,
		)

		self.assertEqual(res["status"], "error")
		self.assertEqual(res["code"], "VALIDATION_ERROR")
		self.assertIn("bank is not active", res["message"])
		self.assertEqual(self._credit_count(), 0)

	def test_22_doctype_rejects_suspended_banks_product(self):
		"""The controller guard covers writes that bypass the API (Desk, imports)."""
		doc = frappe.new_doc("A2C Credit Information")
		doc.lead = self.lead_id
		doc.loan_type = "Input loan (seeds, agrochemicals)"
		doc.loan_amount = 50000
		doc.purpose_message = "Product of a suspended bank"
		doc.loan_product = self.suspended_bank_product

		with self.assertRaisesRegex(frappe.ValidationError, "bank is not active"):
			doc.insert(ignore_permissions=True)

	def test_23_row_saved_before_suspension_is_not_wedged(self):
		"""A row whose bank was suspended later still saves when its product is unchanged;
		create_loan_application is what stops it from going further."""
		frappe.db.set_value("A2C Participating Bank", self.suspended_bank, "status", "Active")
		try:
			doc = frappe.new_doc("A2C Credit Information")
			doc.lead = self.lead_id
			doc.loan_type = "Input loan (seeds, agrochemicals)"
			doc.loan_amount = 50000
			doc.purpose_message = "Saved while the bank was Active"
			doc.loan_product = self.suspended_bank_product
			doc.insert(ignore_permissions=True)
		finally:
			frappe.db.set_value("A2C Participating Bank", self.suspended_bank, "status", "Suspended")

		res = self._update(doc.name, purpose_message="Edited after the bank was suspended")
		self.assertEqual(res["status"], "success", res)

		# Moving away and then picking the suspended bank's product again is a new
		# choice: refused.
		# loan_type is passed so the update does not try to derive one from a product
		# category these fixtures do not have.
		res = self._update(doc.name, loan_product=self.test_product, loan_type="Land loan")
		self.assertEqual(res["status"], "success", res)
		res = self._update(doc.name, loan_product=self.suspended_bank_product, loan_type="Land loan")
		self.assertEqual(res["status"], "error")
		self.assertIn("bank is not active", res["message"])

	def test_24_update_to_suspended_banks_product_rejected(self):
		"""update_lead_credit_info (A2C-561) refuses a suspended bank's product too."""
		credit_id = self._add(loan_amount=50000)

		res = self._update(credit_id, loan_product=self.suspended_bank_product, loan_type="Land loan")

		self.assertEqual(res["status"], "error")
		self.assertIn("bank is not active", res["message"])
		self.assertEqual(
			frappe.db.get_value("A2C Credit Information", credit_id, "loan_product"), self.test_product
		)
