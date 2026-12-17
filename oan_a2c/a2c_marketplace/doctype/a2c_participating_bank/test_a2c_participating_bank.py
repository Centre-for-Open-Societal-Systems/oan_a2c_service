# Copyright (c) 2026, OpenAgriNet and Contributors
# See license.txt

import frappe
from frappe.tests import IntegrationTestCase

# On IntegrationTestCase, the doctype test records and all
# link-field test record dependencies are recursively loaded
# Use these module variables to add/remove to/from that list
EXTRA_TEST_RECORD_DEPENDENCIES = []  # eg. ["User"]
IGNORE_TEST_RECORD_DEPENDENCIES = []  # eg. ["User"]


class IntegrationTestA2CParticipatingBank(IntegrationTestCase):
	"""
	Integration tests for A2CParticipatingBank.
	Use this class for testing interactions between multiple components.
	"""

	def setUp(self):
		frappe.set_user("Administrator")
		suffix = frappe.generate_hash(length=6)
		self.bank = frappe.get_doc(
			{
				"doctype": "A2C Participating Bank",
				"registered_city": "Test City",
				"kyc_document": "/private/files/test_kyc.pdf",
				"gro_name": "Test GRO",
				"ops_name": "Test Ops",
				"bank_name": f"Suspend Bank {suffix}",
				"bank_code": f"TEST_SUSPEND_{suffix}",
				"status": "Active",
				"entity_type": "Commercial Bank",
				"registered_email": f"suspend_{suffix}@test.com",
				"registered_phone": "+251911000576",
				"registered_region": "Addis Ababa",
				"registered_country": "Ethiopia",
			}
		).insert(ignore_permissions=True)

	def _product(self, label: str, status: str):
		doc = frappe.get_doc(
			{
				"doctype": "A2C Loan Product",
				"product_name": f"A2C-576 {label}",
				"bank": self.bank.name,
				"min_interest_rate": 5,
				"max_amount": 1000,
				"tenure_months": 12,
			}
		).insert(ignore_permissions=True)
		# Administrator inserts as a bank admin, so the product starts Active.
		if status != doc.status:
			doc.db_set("status", status)
		return doc.name

	def _status(self, product: str) -> str:
		return frappe.db.get_value("A2C Loan Product", product, "status")

	def _set_bank_status(self, status: str):
		from oan_a2c.api.v1.seller.onboarding import update_bank_status

		res = update_bank_status(bank_code=self.bank.bank_code, new_status=status)
		self.assertEqual(res.get("status"), "success", res)

	def test_reactivated_bank_does_not_bring_products_back(self):
		active = self._product("Active", "Active")

		self._set_bank_status("Suspended")
		self.assertEqual(self._status(active), "Pending Approval")

		self._set_bank_status("Active")
		self.assertEqual(self._status(active), "Pending Approval")
		self.assertEqual(
			frappe.db.get_value(
				"A2C Loan Product Lookup", {"loan_product": active}, "accepting_applications"
			),
			0,
		)

	def test_suspension_records_audit_event(self):
		active = self._product("Audited", "Active")

		self._set_bank_status("Suspended")

		event = frappe.get_all(
			"A2C Loan Product Audit Event",
			filters={"loan_product": active, "event_type": "Status Changed"},
			fields=["from_status", "to_status", "reason"],
			order_by="creation desc",
			limit=1,
		)
		self.assertTrue(event, "suspension should leave an audit trail on the product")
		self.assertEqual(event[0].from_status, "Active")
		self.assertEqual(event[0].to_status, "Pending Approval")
		self.assertIn("Bank suspended", event[0].reason or "")

	def test_suspension_leaves_other_statuses_alone(self):
		products = {
			status: self._product(status, status) for status in ("Pending Approval", "Rejected", "Archived")
		}

		self._set_bank_status("Suspended")

		for status, name in products.items():
			self.assertEqual(self._status(name), status)

	def test_suspension_does_not_touch_other_banks(self):
		other = frappe.copy_doc(self.bank)
		other.bank_name = f"{self.bank.bank_name} other"
		other.bank_code = f"{self.bank.bank_code}_O"
		other.registered_email = f"other_{self.bank.registered_email}"
		other.insert(ignore_permissions=True)
		elsewhere = frappe.get_doc(
			{
				"doctype": "A2C Loan Product",
				"product_name": "A2C-576 Elsewhere",
				"bank": other.name,
				"min_interest_rate": 5,
				"max_amount": 1000,
				"tenure_months": 12,
			}
		).insert(ignore_permissions=True)

		self._set_bank_status("Suspended")

		self.assertEqual(self._status(elsewhere.name), "Active")

	def test_patch_withdraws_products_of_banks_suspended_before_the_fix(self):
		from oan_a2c.patches.withdraw_products_of_suspended_banks import execute

		active = self._product("Pre-fix", "Active")
		rejected = self._product("Pre-fix rejected", "Rejected")
		# Suspended the way it happened before the fix: the status changed, the
		# products did not.
		self.bank.db_set("status", "Suspended")
		self.assertEqual(self._status(active), "Active")

		execute()

		self.assertEqual(self._status(active), "Pending Approval")
		self.assertEqual(self._status(rejected), "Rejected")
		self._set_bank_status("Active")
		self.assertEqual(self._status(active), "Pending Approval")

	def test_patch_leaves_active_banks_alone(self):
		from oan_a2c.patches.withdraw_products_of_suspended_banks import execute

		active = self._product("Live bank", "Active")

		execute()

		self.assertEqual(self._status(active), "Active")
