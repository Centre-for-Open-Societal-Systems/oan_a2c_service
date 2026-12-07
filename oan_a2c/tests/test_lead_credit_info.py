import unittest

import frappe

from oan_a2c.api.v1.leads import add_lead_credit_info, get_lead_credit_infos, get_lead_metadata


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
		frappe.db.commit()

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

	def test_4_get_lead_credit_infos_filtering(self):
		"""Verifies API correctly filters credit info listings to the target lead."""
		add_lead_credit_info(
			lead_id=self.lead_id,
			loan_type="Agricultural term loan",
			loan_amount=50000,
			purpose_message="Message 1",
			loan_product=self.test_product,
		)
		add_lead_credit_info(
			lead_id=self.lead_id,
			loan_type="Land loan",
			loan_amount=150000,
			purpose_message="Message 2",
			loan_product=self.test_product,
		)

		res = get_lead_credit_infos(lead_id=self.lead_id)
		self.assertEqual(res["status"], "success")
		self.assertEqual(len(res["data"]), 2)

		first = res["data"][0]
		self.assertEqual(float(first["loan_amount"]), 150000.00)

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

	def test_8_suspended_banks_product_rejected_with_clear_message(self):
		"""A2C-575: an Active product of a Suspended bank cannot be added as credit info."""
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
		self.assertFalse(frappe.db.exists("A2C Credit Information", {"lead": self.lead_id}))

	def test_9_doctype_rejects_suspended_banks_product(self):
		"""The doctype guard covers writes that bypass add_lead_credit_info."""
		doc = frappe.new_doc("A2C Credit Information")
		doc.lead = self.lead_id
		doc.loan_type = "Input loan (seeds, agrochemicals)"
		doc.loan_amount = 50000
		doc.purpose_message = "Product of a suspended bank"
		doc.loan_product = self.suspended_bank_product

		with self.assertRaisesRegex(frappe.ValidationError, "bank is not active"):
			doc.insert(ignore_permissions=True)

	def test_10_row_saved_before_suspension_is_not_wedged(self):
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

		doc.reload()
		doc.purpose_message = "Edited after the bank was suspended"
		doc.save(ignore_permissions=True)

		# Moving away and then picking the suspended bank's product again is a new
		# choice: refused.
		doc.reload()
		doc.loan_product = self.test_product
		doc.save(ignore_permissions=True)
		doc.loan_product = self.suspended_bank_product
		with self.assertRaisesRegex(frappe.ValidationError, "bank is not active"):
			doc.save(ignore_permissions=True)
