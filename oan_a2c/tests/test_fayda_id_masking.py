"""A2C-610: a Development Agent never receives a farmer's full Fayda ID.

Every reply to a Development Agent carries the ID masked, last 4 digits visible
(`••••••••3456`), including inside the stored registry message. Bank users and the
farmer still get the full value, and the agent's flow still works because the
server copies the ID itself (create_loan_application reads it from the consent).
"""

import json

import frappe

from oan_a2c.a2c_marketplace.farmer_identity import (
	FAYDA_MASK,
	fayda_id_for_caller,
	hides_fayda_id,
	mask_fayda_id,
	redact_fayda_ids,
)
from oan_a2c.api.v1.loan_applications import (
	create_loan_application,
	get_all_loans,
	get_basic_profile,
	get_full_profile,
)
from oan_a2c.tests.api_case import ApiTestCase, composite_message


class TestMaskFaydaId(ApiTestCase):
	"""The helpers on their own."""

	def test_shows_only_the_last_four_digits(self):
		self.assertEqual(mask_fayda_id("1234567890123456"), "••••••••3456")
		self.assertEqual(mask_fayda_id(1234567890123456), "••••••••3456")

	def test_prefix_and_spacing_are_dropped(self):
		self.assertEqual(mask_fayda_id(" FAN-1234 5678 9012 "), "••••••••9012")

	def test_mask_width_does_not_reveal_the_length(self):
		self.assertEqual(len(mask_fayda_id("12345678")), len(mask_fayda_id("1234567890123456")))

	def test_empty_values_are_returned_unchanged(self):
		self.assertIsNone(mask_fayda_id(None))
		self.assertEqual(mask_fayda_id(""), "")
		self.assertEqual(mask_fayda_id("   "), "")

	def test_short_id_is_masked_whole(self):
		self.assertEqual(mask_fayda_id("1234"), FAYDA_MASK)
		self.assertEqual(mask_fayda_id("ABC"), FAYDA_MASK)

	def test_masking_twice_changes_nothing(self):
		masked = mask_fayda_id("1234567890123456")
		self.assertEqual(mask_fayda_id(masked), masked)

	def test_redact_masks_every_occurrence_in_a_registry_message(self):
		fayda = "1234567890123456"
		message = composite_message(fayda, "Abebe", "Kebede", "+251911000000")
		message["data"]["farmer"]["record"]["notes"] = f"Checked FAN-{fayda} at the kebele"
		message["data"]["farmer"]["record"]["as_number"] = int(fayda)

		redacted = redact_fayda_ids(message, [fayda])

		self.assertNotIn(fayda, json.dumps(redacted))
		identifiers = redacted["data"]["farmer"]["record"]["farmer_personal_details"]["member_identifier"]
		self.assertEqual(identifiers[0], {"identifier_type": "UIN", "identifier_value": "••••••••3456"})
		self.assertEqual(
			redacted["data"]["farmer"]["record"]["notes"], "Checked FAN-••••••••3456 at the kebele"
		)
		self.assertEqual(redacted["data"]["farmer"]["record"]["as_number"], "••••••••3456")
		# Everything else is left as it was, and the input is not changed.
		self.assertEqual(redacted["data"]["farmer"]["record"]["family_details"], {"group_size": 4})
		self.assertIn(fayda, json.dumps(message))

	def test_redact_without_a_usable_id_returns_the_data(self):
		data = {"a": "1234"}
		self.assertIs(redact_fayda_ids(data, [None, "", "12"]), data)


class TestFaydaIdMaskedForDevelopmentAgent(ApiTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.h = frappe.generate_hash(length=6)
		digits = f"{int(cls.h, 16) % 100_000_000:08d}"
		cls.fayda = f"90{digits}123456"
		cls.masked = mask_fayda_id(cls.fayda)

		cls.bank = frappe.get_doc(
			{
				"doctype": "A2C Participating Bank",
				"bank_name": f"Fayda Mask Bank {cls.h}",
				"bank_code": f"FMB_{cls.h}",
				"registered_phone": f"+2519{digits}",
				"kyc_document": "/private/files/test_kyc.pdf",
				"gro_name": "Test GRO",
				"ops_name": "Test Ops",
				"status": "Active",
			}
		).insert(ignore_permissions=True, ignore_mandatory=True)
		frappe.db.set_value("A2C Participating Bank", cls.bank.name, "status", "Active")
		cls.submitted = frappe.db.get_value(
			"A2C Loan Status Stage", {"bank": cls.bank.name, "label": "Submitted"}, "stage_id"
		)

		cls.product = frappe.get_doc(
			{
				"doctype": "A2C Loan Product",
				"product_name": f"Fayda Mask Product {cls.h}",
				"bank": cls.bank.name,
				"min_interest_rate": 5,
				"max_amount": 50000,
				"tenure_months": 12,
				"status": "Active",
			}
		).insert(ignore_permissions=True, ignore_mandatory=True)
		frappe.db.set_value("A2C Loan Product", cls.product.name, "status", "Active")

		cls.dev_agent = cls.make_user(cls, f"fm_da_{cls.h}@test.com", ["A2C Development Agent"])
		cls.bank_admin = cls.make_user(cls, f"fm_ba_{cls.h}@test.com", ["A2C Bank Admin"])
		cls.bank_agent = cls.make_user(cls, f"fm_bg_{cls.h}@test.com", ["A2C Bank Agent"])
		for user in (cls.bank_admin, cls.bank_agent):
			frappe.get_doc(
				{
					"doctype": "User Permission",
					"user": user,
					"allow": "A2C Participating Bank",
					"for_value": cls.bank.name,
				}
			).insert(ignore_permissions=True)
		cls.farmer = cls.make_user(cls, f"fm_fa_{cls.h}@test.com", ["A2C Farmer"])

		cls.phone = f"+2519{digits}"
		cls.lead = frappe.get_doc(
			{
				"doctype": "A2C Lead",
				"phone_number": cls.phone,
				"lead_source": "Agent Entry",
				"status": "Active",
			}
		).insert(ignore_permissions=True)

		cls.consent = frappe.get_doc(
			{
				"doctype": "A2C Consent Request",
				"farmer": f"openg2p-fm-{cls.h}",
				"farmer_fayda_id": cls.fayda,
				"reference_doctype": "A2C Lead",
				"reference_name": cls.lead.name,
				"status": "Approved",
				"otp_verified_at": frappe.utils.now_datetime(),
				"data_fetched_at": frappe.utils.now_datetime(),
			}
		).insert(ignore_permissions=True, ignore_mandatory=True)

		cls.farmer_data = json.dumps(composite_message(cls.fayda, "Abebe", "Kebede", cls.phone))
		cls.profile = frappe.get_doc(
			{
				"doctype": "A2C Farmer Profile",
				"user": cls.farmer,
				"consent_id": cls.consent.name,
				"first_name": "Abebe",
				"last_name": "Kebede",
				"phone_number": cls.phone,
				"id_type": "uid",
				"id_number": cls.fayda,
				"farmer_data_json": cls.farmer_data,
			}
		).insert(ignore_permissions=True, ignore_mandatory=True)
		frappe.db.set_value(
			"A2C Lead",
			cls.lead.name,
			{
				"farmer_profile": cls.profile.name,
				"consent_id": cls.consent.name,
				"status": "Verified",
				"workflow_state": "Verified",
			},
		)

		# Agent-sourced and past Active: the agent, the bank and the farmer all see it.
		cls.app = frappe.get_doc(
			{
				"doctype": "A2C Loan Application",
				"application_source": "Agent",
				"lead_id": cls.lead.name,
				"farmer_profile": cls.profile.name,
				"consent_id": cls.consent.name,
				"bank": cls.bank.name,
				"loan_product": cls.product.name,
				"requested_amount": 1000,
				"loan_amount": 1000,
				"status": "In Transition",
				"stage_id": cls.submitted,
				"stage_label": "Submitted",
				"first_name": "Abebe",
				"last_name": "Kebede",
				"phone_number": cls.phone,
				"farmer_id": f"FR-TEST-{cls.h}",
				"id_type": "uid",
				"id_number": cls.fayda,
				"farmer_data_json": cls.farmer_data,
			}
		).insert(ignore_permissions=True)

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		# The base class rolls back only after the class; keep each test's writes to itself.
		frappe.db.savepoint("a2c_610_test")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point="a2c_610_test")
		super().tearDown()

	def assert_no_full_id(self, payload):
		self.assertNotIn(self.fayda, json.dumps(payload, default=str))

	def _list_row(self, **filters):
		res = get_all_loans(**filters)
		self.assertEqual(res["status"], "success", res)
		return next((r for r in res["data"] if r["application_id"] == self.app.name), None)

	# ── Who is masked ──────────────────────────────────────────────────────────

	def test_only_a_development_agent_is_masked(self):
		self.assertTrue(hides_fayda_id(self.dev_agent))
		for user in (self.bank_admin, self.bank_agent, self.farmer, "Administrator"):
			self.assertFalse(hides_fayda_id(user), user)

		frappe.set_user(self.dev_agent)
		self.assertEqual(fayda_id_for_caller(self.fayda), self.masked)
		frappe.set_user(self.bank_admin)
		self.assertEqual(fayda_id_for_caller(self.fayda), self.fayda)

	# ── Development Agent ──────────────────────────────────────────────────────

	def test_basic_profile_is_masked_for_the_agent(self):
		frappe.set_user(self.dev_agent)
		res = get_basic_profile(lead_id=self.lead.name, include_consent_data=1)

		self.assertEqual(res["status"], "success", res)
		self.assertEqual(res["data"]["consent_request"]["farmer_fayda_id"], self.masked)
		self.assert_no_full_id(res)
		# The registry data is still there, with the ID masked inside it.
		identifiers = res["data"]["farmer_data"]["data"]["farmer"]["record"]["farmer_personal_details"][
			"member_identifier"
		]
		self.assertIn({"identifier_type": "UIN", "identifier_value": self.masked}, identifiers)
		self.assertTrue(res["data"]["registry_view"]["registries"])

	def test_full_profile_is_masked_for_the_agent(self):
		frappe.set_user(self.dev_agent)
		res = get_full_profile(application_id=self.app.name)

		self.assertEqual(res["status"], "success", res)
		self.assertEqual(res["data"]["fayda_id"], self.masked)
		self.assertEqual(res["data"]["first_name"], "Abebe")
		self.assert_no_full_id(res)

	def test_full_profile_masks_the_profile_data_when_the_application_has_no_id(self):
		"""The registry data falls back to the profile's copy; the consent's ID still masks it."""
		frappe.db.set_value(
			"A2C Loan Application",
			self.app.name,
			{"id_type": None, "id_number": None, "farmer_data_json": None},
		)
		frappe.db.set_value("A2C Farmer Profile", self.profile.name, "farmer_data_json", self.farmer_data)
		frappe.set_user(self.dev_agent)
		res = get_full_profile(application_id=self.app.name)

		self.assertIsNone(res["data"]["fayda_id"])
		self.assert_no_full_id(res)

	def test_application_list_is_masked_for_the_agent(self):
		frappe.set_user(self.dev_agent)
		row = self._list_row(lead_id=self.lead.name)

		self.assertIsNotNone(row)
		self.assertEqual(row["fayda_id"], self.masked)
		self.assertEqual(row["id_number"], self.masked)
		self.assert_no_full_id(row)

	def test_agent_can_still_search_the_list_by_fayda_id(self):
		frappe.set_user(self.dev_agent)
		self.assertIsNotNone(self._list_row(fayda_id=self.fayda))
		self.assertIsNotNone(self._list_row(search_query=self.fayda))

	def test_basic_profile_over_http_is_masked_for_the_agent(self):
		"""What the browser's Network tab shows."""
		status, body = self.api(
			"GET",
			"/api/v1/loan-applications/basic-profile",
			query={"lead_id": self.lead.name},
			user=self.dev_agent,
		)

		self.assertEqual(status, 200, body)
		self.assertEqual(body["data"]["consent_request"]["farmer_fayda_id"], self.masked)
		self.assertNotIn(self.fayda, json.dumps(body))

	def test_agent_creates_an_application_with_the_full_id_stored(self):
		"""The agent never sends the ID: the server copies the full one from the profile."""
		# Credit information is added before verification (A2C-561), as in the real flow.
		frappe.db.set_value("A2C Lead", self.lead.name, {"status": "Active", "workflow_state": "Active"})
		frappe.get_doc(
			{
				"doctype": "A2C Credit Information",
				"lead": self.lead.name,
				"loan_type": "Input loan (seeds, agrochemicals)",
				"loan_amount": 1200,
				"purpose_message": "Seeds",
				"loan_product": self.product.name,
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value("A2C Lead", self.lead.name, {"status": "Verified", "workflow_state": "Verified"})
		frappe.db.set_value("A2C Loan Application", self.app.name, "lead_id", None)

		frappe.set_user(self.dev_agent)
		res = create_loan_application(lead_id=self.lead.name)
		self.assertEqual(res["status"], "success", res)
		app_id = res["data"]["application_id"]
		self.assert_no_full_id(res)

		frappe.set_user("Administrator")
		self.assertEqual(
			frappe.db.get_value("A2C Loan Application", app_id, ["id_type", "id_number"]), ("uid", self.fayda)
		)
		frappe.set_user(self.dev_agent)
		self.assertEqual(get_full_profile(application_id=app_id)["data"]["fayda_id"], self.masked)

	# ── Everyone else: unchanged ───────────────────────────────────────────────

	def test_bank_users_still_see_the_full_id(self):
		for user in (self.bank_admin, self.bank_agent):
			frappe.set_user(user)
			res = get_full_profile(application_id=self.app.name)
			self.assertEqual(res["status"], "success", (user, res))
			self.assertEqual(res["data"]["fayda_id"], self.fayda, user)
			self.assertIn(self.fayda, json.dumps(res["data"]["farmer_data"]), user)

			row = self._list_row()
			self.assertIsNotNone(row, user)
			self.assertEqual((row["fayda_id"], row["id_number"]), (self.fayda, self.fayda), user)

	def test_farmer_still_sees_their_own_full_id(self):
		frappe.set_user(self.farmer)
		res = get_full_profile(application_id=self.app.name)
		self.assertEqual(res["status"], "success", res)
		self.assertEqual(res["data"]["fayda_id"], self.fayda)

		res = get_basic_profile()
		self.assertEqual(res["status"], "success", res)
		self.assertEqual(res["data"]["consent_request"]["farmer_fayda_id"], self.fayda)

	def test_platform_admin_still_sees_the_full_id(self):
		res = get_basic_profile(lead_id=self.lead.name)
		self.assertEqual(res["data"]["consent_request"]["farmer_fayda_id"], self.fayda)
		self.assertIn(self.fayda, json.dumps(res["data"]["farmer_data"]))
