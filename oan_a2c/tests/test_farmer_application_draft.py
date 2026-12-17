"""A farmer saves an incomplete self-service application as a draft and resumes it later.

The draft needs only the loan product: the amount and purpose may still be empty. The
consent the farmer completed (OTP verified) is linked to the draft, so resuming it does
not send them through the OTP again. Submitting is what requires the amount.
"""

from oan_a2c.tests.test_farmer_b2c import FarmerB2CFixtures


class TestFarmerApplicationDraft(FarmerB2CFixtures):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		import frappe

		cls.fayda_a = f"{int(cls.h, 16) % 10**10:010d}"
		cls.consent_a = cls._approved_consent(cls.farmer_a, cls.fayda_a)
		frappe.db.set_value("A2C Farmer Profile", cls.profile_a.name, "consent_id", cls.consent_a)

	@classmethod
	def _approved_consent(cls, owner, fayda_id, data_fetched=True):
		"""The state a completed OTP leaves behind: Approved, farmer data fetched."""
		import frappe
		from frappe.utils import now_datetime

		doc = frappe.get_doc(
			{
				"doctype": "A2C Consent Request",
				"farmer": f"openg2p-{frappe.generate_hash(length=6)}",
				"farmer_fayda_id": fayda_id,
				"status": "Approved",
				"data_fetched_at": now_datetime() if data_fetched else None,
			}
		).insert(ignore_permissions=True, ignore_mandatory=True)
		frappe.db.set_value("A2C Consent Request", doc.name, "owner", owner)
		return doc.name

	def setUp(self):
		super().setUp()
		import frappe

		# The fixtures are shared by the class; undo each test's writes.
		frappe.db.savepoint("draft_test")
		self.addCleanup(frappe.db.rollback, save_point="draft_test")

	def _create(self, **kwargs):
		import frappe

		from oan_a2c.api.v1.farmer.applications import create_application

		frappe.set_user(self.farmer_a)
		res = create_application(loan_product=self.prod_1.name, **kwargs)
		self.assertEqual(res["status"], "success", res)
		return res["data"]["application_id"]

	def _get(self, application_id):
		from oan_a2c.api.v1.farmer.applications import get_application

		res = get_application(application_id=application_id)
		self.assertEqual(res["status"], "success", res)
		return res["data"]

	# ── Saving a partial draft ────────────────────────────────────────────────

	def test_a_draft_needs_only_the_product(self):
		app_id = self._create()

		data = self._get(app_id)
		self.assertEqual(data["status"], "Active")
		self.assertEqual(data["loan_product"], self.prod_1.name)
		self.assertIsNone(data["requested_amount"])
		self.assertIsNone(data["loan_amount"])
		self.assertFalse(data["loan_reason"])

	def test_a_draft_keeps_a_purpose_without_an_amount(self):
		app_id = self._create(loan_reason="Seeds for the next season")

		data = self._get(app_id)
		self.assertIsNone(data["requested_amount"])
		self.assertEqual(data["loan_reason"], "Seeds for the next season")

	def test_a_draft_keeps_an_amount_without_a_purpose(self):
		app_id = self._create(requested_amount=400)

		data = self._get(app_id)
		self.assertEqual(data["requested_amount"], 400.0)
		self.assertFalse(data["loan_reason"])

	def test_an_explicit_zero_amount_is_still_refused(self):
		import frappe

		from oan_a2c.api.v1.farmer.applications import create_application

		frappe.set_user(self.farmer_a)
		res = create_application(loan_product=self.prod_1.name, requested_amount=0)
		self.assertEqual(res["status"], "error")
		self.assertEqual(res["code"], "VALIDATION_ERROR")

	def test_the_draft_is_listed_with_the_farmers_applications(self):
		from oan_a2c.api.v1.farmer.applications import list_applications

		app_id = self._create()

		rows = list_applications(page=1, page_size=100)["data"]
		draft = next((r for r in rows if r["application_id"] == app_id), None)
		self.assertIsNotNone(draft, "the saved draft must show in My Applications")
		self.assertEqual(draft["status"], "Active")
		self.assertIsNone(draft["requested_amount"])
		self.assertIsNone(draft["loan_amount"])

	def test_the_dashboard_reports_an_unentered_amount_as_null(self):
		from oan_a2c.api.v1.farmer.dashboard import get_dashboard_summary

		app_id = self._create()

		recent = get_dashboard_summary()["data"]["recent_applications"]
		draft = next((r for r in recent if r["application_id"] == app_id), None)
		self.assertIsNotNone(draft)
		self.assertIsNone(draft["requested_amount"])

	# ── One draft per product ────────────────────────────────────────────────

	def test_a_second_draft_for_the_same_product_is_refused(self):
		from oan_a2c.api.v1.farmer.applications import create_application

		app_id = self._create()

		res = create_application(loan_product=self.prod_1.name, requested_amount=300)
		self.assertEqual(res["status"], "error")
		self.assertEqual(res["code"], "DUPLICATE_ENTRY")
		self.assertIn("already have a draft", res["message"])
		# The UI resumes the existing draft with PATCH, so the error names it.
		self.assertEqual(res["details"], {"application_id": app_id})

	def test_a_draft_for_another_product_is_allowed(self):
		from oan_a2c.api.v1.farmer.applications import create_application

		first = self._create()

		res = create_application(loan_product=self.prod_2.name)
		self.assertEqual(res["status"], "success", res)
		self.assertNotEqual(res["data"]["application_id"], first)

	def test_a_new_draft_is_allowed_once_the_previous_one_is_submitted(self):
		from oan_a2c.api.v1.farmer.applications import submit_application

		first = self._create(requested_amount=500)
		self.assertEqual(submit_application(application_id=first)["status"], "success")

		second = self._create()
		self.assertNotEqual(second, first)

	def test_another_farmers_draft_does_not_block(self):
		import frappe

		from oan_a2c.api.v1.farmer.applications import create_application

		self._create()
		# farmer_b gets a filled profile with an approved consent of their own.
		consent_b = self._approved_consent(self.farmer_b, "8" * 10)
		frappe.db.set_value("A2C Farmer Profile", self.profile_b.name, "consent_id", consent_b)

		frappe.set_user(self.farmer_b)
		res = create_application(loan_product=self.prod_1.name)
		self.assertEqual(res["status"], "success", res)

	# ── Consent linked to the draft ──────────────────────────────────────────

	def test_the_profiles_verified_consent_is_linked_to_the_draft(self):
		app_id = self._create()

		data = self._get(app_id)
		self.assertEqual(data["consent_id"], self.consent_a)
		self.assertTrue(data["consent_verified"])

	def test_a_nominated_consent_is_linked_to_the_draft(self):
		nominated = self._approved_consent(self.farmer_a, self.fayda_a)

		app_id = self._create(consent_request=nominated)

		data = self._get(app_id)
		self.assertEqual(data["consent_id"], nominated)
		self.assertTrue(data["consent_verified"])

	def test_consent_verified_is_false_when_the_consent_is_not_approved(self):
		import frappe

		app_id = self._create()
		frappe.db.set_value("A2C Consent Request", self.consent_a, "status", "Expired")

		self.assertFalse(self._get(app_id)["consent_verified"])

	# ── Resuming the draft ───────────────────────────────────────────────────

	def test_resuming_restores_the_values_and_submits_without_a_new_otp(self):
		import frappe

		from oan_a2c.api.v1.farmer.applications import submit_application, update_application

		app_id = self._create(loan_reason="Fertiliser")

		# The farmer comes back later and finishes the form.
		res = update_application(application_id=app_id, requested_amount=600)
		self.assertEqual(res["status"], "success", res)

		data = self._get(app_id)
		self.assertEqual(data["requested_amount"], 600.0)
		self.assertEqual(data["loan_amount"], 600.0)
		self.assertEqual(data["loan_reason"], "Fertiliser")
		self.assertTrue(data["consent_verified"])

		res = submit_application(application_id=app_id)
		self.assertEqual(res["status"], "success", res)
		self.assertEqual(frappe.db.get_value("A2C Loan Application", app_id, "status"), "In Transition")

	def test_a_draft_without_an_amount_cannot_be_submitted(self):
		import frappe

		from oan_a2c.api.v1.farmer.applications import submit_application

		app_id = self._create(loan_reason="Fertiliser")

		res = submit_application(application_id=app_id)
		self.assertEqual(res["status"], "error")
		self.assertIn("loan amount", res["message"].lower())
		self.assertEqual(frappe.db.get_value("A2C Loan Application", app_id, "status"), "Active")

	def test_the_amount_added_on_resume_must_fit_the_product(self):
		from oan_a2c.api.v1.farmer.applications import update_application

		app_id = self._create()

		# prod_1 has max_amount = 1000.
		res = update_application(application_id=app_id, requested_amount=5000)
		self.assertEqual(res["status"], "error")
		self.assertIn("exceeds", res["message"].lower())
		self.assertIsNone(self._get(app_id)["requested_amount"])

	def test_a_draft_can_be_relinked_to_a_newer_consent(self):
		import frappe

		from oan_a2c.api.v1.farmer.applications import update_application

		app_id = self._create()
		frappe.db.set_value("A2C Consent Request", self.consent_a, "status", "Expired")
		newer = self._approved_consent(self.farmer_a, self.fayda_a)

		res = update_application(application_id=app_id, consent_request=newer)
		self.assertEqual(res["status"], "success", res)

		data = self._get(app_id)
		self.assertEqual(data["consent_id"], newer)
		self.assertTrue(data["consent_verified"])

	def test_a_draft_cannot_be_linked_to_another_farmers_consent(self):
		from oan_a2c.api.v1.farmer.applications import update_application

		foreign = self._approved_consent(self.farmer_b, self.fayda_a)
		app_id = self._create()

		res = update_application(application_id=app_id, consent_request=foreign)
		self.assertEqual(res["status"], "error")
		self.assertEqual(res["code"], "PERMISSION_DENIED")
		self.assertEqual(self._get(app_id)["consent_id"], self.consent_a)

	def test_a_draft_cannot_be_linked_to_a_consent_without_fetched_data(self):
		from oan_a2c.api.v1.farmer.applications import update_application

		pending = self._approved_consent(self.farmer_a, self.fayda_a, data_fetched=False)
		app_id = self._create()

		res = update_application(application_id=app_id, consent_request=pending)
		self.assertEqual(res["status"], "error")
		self.assertIn("not approved", res["message"].lower())
		self.assertEqual(self._get(app_id)["consent_id"], self.consent_a)

	def test_a_draft_cannot_be_linked_to_a_consent_for_another_fayda_id(self):
		from oan_a2c.a2c_marketplace.farmer_identity import NOT_OWN_FAYDA_ID_MESSAGE
		from oan_a2c.api.v1.farmer.applications import update_application

		app_id = self._create()  # binds fayda_a as the farmer's own ID
		other_id = self._approved_consent(self.farmer_a, "9" * 10)

		res = update_application(application_id=app_id, consent_request=other_id)
		self.assertEqual(res["status"], "error")
		self.assertEqual(res["message"], NOT_OWN_FAYDA_ID_MESSAGE)
		self.assertEqual(self._get(app_id)["consent_id"], self.consent_a)

	def test_relinking_retakes_the_farmers_details_from_the_newer_consent(self):
		import json

		import frappe

		from oan_a2c.api.v1.farmer.applications import update_application

		app_id = self._create()
		frappe.db.set_value("A2C Consent Request", self.consent_a, "status", "Expired")
		newer = self._approved_consent(self.farmer_a, self.fayda_a)
		# What the consent webhook writes to the profile when the newer consent completes.
		newer_data = {
			"data": {"farmer": {"record": {"name": "Renewed Farmer", "woreda": "Newer Woreda"}}},
			"sources": {"farmer": {"status": "ok"}},
		}
		frappe.db.set_value(
			"A2C Farmer Profile",
			self.profile_a.name,
			{
				"consent_id": newer,
				"first_name": "Renewed",
				"woreda": "Newer Woreda",
				"farmer_id": f"FR-NEW-{self.h}",
				"farmer_data_json": json.dumps(newer_data),
			},
		)

		res = update_application(application_id=app_id, consent_request=newer)
		self.assertEqual(res["status"], "success", res)

		doc = frappe.get_doc("A2C Loan Application", app_id)
		self.assertEqual(doc.first_name, "Renewed")
		self.assertEqual(doc.woreda, "Newer Woreda")
		self.assertEqual(doc.farmer_id, f"FR-NEW-{self.h}")
		self.assertEqual(json.loads(doc.farmer_data_json), newer_data)
		self.assertEqual(self._get(app_id)["farmer_data"], newer_data)

	def test_a_draft_of_a_product_no_longer_active_cannot_be_submitted(self):
		import frappe

		from oan_a2c.api.v1.farmer.applications import submit_application

		app_id = self._create(requested_amount=500)
		frappe.db.set_value("A2C Loan Product", self.prod_1.name, "status", "Pending Approval")

		res = submit_application(application_id=app_id)
		self.assertEqual(res["status"], "error")
		self.assertIn("is not active", res["message"])
		self.assertEqual(frappe.db.get_value("A2C Loan Application", app_id, "status"), "Active")

	def test_a_draft_cannot_be_submitted_while_the_bank_is_suspended(self):
		import frappe

		from oan_a2c.api.v1.farmer.applications import submit_application

		app_id = self._create(requested_amount=500)
		frappe.db.set_value("A2C Participating Bank", self.bank, "status", "Suspended")
		# set_value clears the cached bank status; a savepoint rollback alone would not.
		self.addCleanup(frappe.db.set_value, "A2C Participating Bank", self.bank, "status", "Active")

		res = submit_application(application_id=app_id)
		self.assertEqual(res["status"], "error")
		self.assertIn("bank is not active", res["message"])
		self.assertEqual(frappe.db.get_value("A2C Loan Application", app_id, "status"), "Active")
