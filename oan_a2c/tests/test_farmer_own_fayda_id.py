"""A2C-563: a signed-in farmer can only look up, consent and apply for themselves.

The farmer's own Fayda ID is recorded on their User by the first registry lookup
that finds it. Any other ID is refused at search_farmer, request_otp and
create_application with one message, which is also the answer for an ID the
registry does not know. The Development Agent path (with a lead) is unchanged.
"""

from unittest.mock import patch

import frappe

from oan_a2c.a2c_marketplace.farmer_identity import (
	FAYDA_ID_FIELD,
	NOT_OWN_FAYDA_ID_MESSAGE,
	get_own_fayda_id,
)
from oan_a2c.a2c_marketplace.roles import FARMER_ROLE
from oan_a2c.api.auth import on_user_profile
from oan_a2c.api.v1.consent.consent import request_otp, search_farmer
from oan_a2c.api.v1.farmer.applications import create_application
from oan_a2c.tests.test_farmer_b2c import FarmerB2CFixtures

CLIENT = "oan_a2c.api.v1.consent.consent.OpenG2PClient"


class TestFarmerActsOnlyForThemselves(FarmerB2CFixtures):
	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		# search_farmer / request_otp are rate-limited per user.
		frappe.cache.delete_keys("oan_auth:user:oan_a2c.api.v1.consent.consent.")

		n = frappe.generate_hash(length=6)
		self.farmer = f"own-fayda-{n}@example.com"
		frappe.flags.in_import = True
		try:
			frappe.get_doc(
				{
					"doctype": "User",
					"email": self.farmer,
					"first_name": "Own",
					"roles": [{"role": FARMER_ROLE}],
				}
			).insert(ignore_permissions=True, ignore_mandatory=True)
		finally:
			frappe.flags.in_import = False

		digits = f"{int(n, 16):08d}"[-8:]
		self.own_id = f"1111{digits}"
		self.other_id = f"2222{digits}"

	def _bind(self, fayda_id=None):
		frappe.db.set_value("User", self.farmer, FAYDA_ID_FIELD, fayda_id or self.own_id)

	def _profile(self):
		return frappe.get_doc(
			{
				"doctype": "A2C Farmer Profile",
				"user": self.farmer,
				"first_name": "Own",
				"last_name": "Farmer",
			}
		).insert(ignore_permissions=True, ignore_mandatory=True)

	def _consent(self, fayda_id, status="Approved"):
		doc = frappe.get_doc(
			{
				"doctype": "A2C Consent Request",
				"farmer": "openg2p-own",
				"farmer_fayda_id": fayda_id,
				"status": status,
			}
		).insert(ignore_permissions=True, ignore_mandatory=True)
		# insert() stamps the session user as owner; the farmer raised this one.
		frappe.db.set_value("A2C Consent Request", doc.name, "owner", self.farmer)
		return doc

	@staticmethod
	def _registry(mock_client, name="Own Farmer"):
		inst = mock_client.return_value
		inst.lookup_beneficiary.return_value = {
			"internal_record_id": "REC-OWN",
			"record_name": name,
			"register_id": "farmer",
			"eligible": True,
		}
		inst.settings.partner_id = "DB-PARTNER-001"
		inst.create_otp_request.return_value = {
			"id": f"TXN-{frappe.generate_hash(length=6)}",
			"otp_channel": "091****1111",
			"purpose": {},
			"grants": [],
		}
		return inst

	def _assert_refused(self, res):
		self.assertEqual(res["status"], "error")
		self.assertEqual(res["code"], "NOT_OWN_FAYDA_ID")
		self.assertEqual(res["message"], NOT_OWN_FAYDA_ID_MESSAGE)
		self.assertFalse(res.get("data"), "a refusal carries no lookup result")

	# ── Farmer uses their own ID: allowed ─────────────────────────────────────

	def test_first_lookup_records_the_farmers_own_id(self):
		frappe.set_user(self.farmer)
		with patch(CLIENT) as client:
			self._registry(client)
			res = search_farmer(fayda_id=self.own_id)

		self.assertEqual(res["status"], "success")
		self.assertEqual(res["data"]["farmer"]["name"], "Own Farmer")
		self.assertEqual(frappe.db.get_value("User", self.farmer, FAYDA_ID_FIELD), self.own_id)

	def test_own_id_is_allowed_at_search_and_consent(self):
		self._bind()
		frappe.set_user(self.farmer)
		with patch(CLIENT) as client:
			inst = self._registry(client)
			# The registry's "FAN-" form of the same number is the same ID.
			search = search_farmer(fayda_id=f"FAN-{self.own_id}")
			otp = request_otp(fayda_id=self.own_id)

		self.assertEqual(search["status"], "success")
		self.assertEqual(otp["status"], "success")
		inst.create_otp_request.assert_called_once_with(self.own_id)
		self.assertEqual(
			frappe.db.get_value("A2C Consent Request", otp["data"]["consent_request"], "farmer_fayda_id"),
			self.own_id,
		)

	def test_own_approved_consent_is_allowed_at_application(self):
		self._bind()
		self._profile()
		consent = self._consent(self.own_id)

		frappe.set_user(self.farmer)
		res = create_application(
			loan_product=self.prod_1.name, requested_amount=300, consent_request=consent.name
		)
		self.assertEqual(res["status"], "success")

	def test_an_approved_consent_records_the_id_of_a_farmer_with_none_yet(self):
		"""The OTP proves the ID is the farmer's, so it becomes their own."""
		self._profile()
		consent = self._consent(self.own_id)

		frappe.set_user(self.farmer)
		res = create_application(
			loan_product=self.prod_1.name, requested_amount=300, consent_request=consent.name
		)
		self.assertEqual(res["status"], "success")
		self.assertEqual(frappe.db.get_value("User", self.farmer, FAYDA_ID_FIELD), self.own_id)

	def test_existing_farmer_profile_id_counts_as_their_own(self):
		"""Farmers who consented before A2C-563 have their ID on the profile only."""
		profile = self._profile()
		frappe.db.set_value("A2C Farmer Profile", profile.name, {"id_type": "uid", "id_number": self.own_id})

		self.assertEqual(get_own_fayda_id(self.farmer), self.own_id)
		self.assertEqual(frappe.db.get_value("User", self.farmer, FAYDA_ID_FIELD), self.own_id)

	def test_auth_me_carries_the_farmers_own_id(self):
		self._bind()
		_ns, data = on_user_profile(frappe.get_doc("User", self.farmer), [FARMER_ROLE])
		self.assertEqual(data["fayda_id"], self.own_id)

	# ── Farmer uses another ID: refused at search, consent and application ───

	def test_another_id_is_refused_at_search_without_asking_the_registry(self):
		self._bind()
		frappe.set_user(self.farmer)
		with patch(CLIENT) as client:
			inst = self._registry(client, name="Somebody Else")
			res = search_farmer(fayda_id=self.other_id)

		self._assert_refused(res)
		inst.lookup_beneficiary.assert_not_called()
		self.assertEqual(frappe.db.get_value("User", self.farmer, FAYDA_ID_FIELD), self.own_id)

	def test_an_unknown_id_gets_the_same_answer_as_someone_elses(self):
		"""No difference between "not yours" and "not found" reveals who exists."""
		frappe.set_user(self.farmer)
		with patch(CLIENT) as client:
			client.return_value.lookup_beneficiary.side_effect = frappe.DoesNotExistError(
				f"Farmer with Fayda ID '{self.other_id}' not found."
			)
			not_found = search_farmer(fayda_id=self.other_id)

		self._assert_refused(not_found)
		self.assertNotIn(self.other_id, not_found["message"])
		# A failed lookup records nothing.
		self.assertIsNone(frappe.db.get_value("User", self.farmer, FAYDA_ID_FIELD))

		self._bind()
		frappe.set_user(self.farmer)
		with patch(CLIENT) as client:
			self._registry(client)
			not_yours = search_farmer(fayda_id=self.other_id)

		self.assertEqual((not_found["code"], not_found["message"]), (not_yours["code"], not_yours["message"]))
		self.assertEqual(frappe.response.get("http_status_code"), 403)

	def test_another_id_is_refused_at_request_otp(self):
		self._bind()
		frappe.set_user(self.farmer)
		with patch(CLIENT) as client:
			inst = self._registry(client)
			res = request_otp(fayda_id=self.other_id)

		self._assert_refused(res)
		inst.create_otp_request.assert_not_called()
		self.assertFalse(frappe.db.exists("A2C Consent Request", {"farmer_fayda_id": self.other_id}))

	def test_request_otp_needs_the_farmers_own_id_on_record(self):
		frappe.set_user(self.farmer)
		with patch(CLIENT) as client:
			inst = self._registry(client)
			res = request_otp(fayda_id=self.other_id)

		self.assertEqual(res["status"], "error")
		self.assertEqual(res["code"], "VALIDATION_ERROR")
		inst.create_otp_request.assert_not_called()

	def test_another_persons_consent_is_refused_at_application(self):
		"""A consent raised for someone else (as the bug allowed) cannot carry an application."""
		self._bind()
		self._profile()
		foreign = self._consent(self.other_id)

		frappe.set_user(self.farmer)
		explicit = create_application(
			loan_product=self.prod_1.name, requested_amount=300, consent_request=foreign.name
		)
		self._assert_refused(explicit)

		# Also when the consent is only the one bound to the profile.
		frappe.set_user("Administrator")
		frappe.db.set_value("A2C Farmer Profile", {"user": self.farmer}, "consent_id", foreign.name)
		frappe.set_user(self.farmer)
		implicit = create_application(loan_product=self.prod_1.name, requested_amount=300)
		self._assert_refused(implicit)

		self.assertFalse(
			frappe.db.exists("A2C Loan Application", {"consent_id": foreign.name}),
			"no application was created for another person's consent",
		)

	# ── Development Agent path: unchanged ─────────────────────────────────────

	def test_development_agent_can_still_act_on_a_lead_for_any_farmer(self):
		frappe.set_user("Administrator")
		lead = frappe.get_doc(
			{
				"doctype": "A2C Lead",
				"status": "Active",
				"first_name": "Lead",
				"last_name": "Farmer",
				"phone_number": f"+2519{self.own_id[-8:]}",
			}
		).insert(ignore_permissions=True, ignore_mandatory=True)

		frappe.set_user(self.dev_agent)
		with patch(CLIENT) as client:
			inst = self._registry(client, name="Lead Farmer")
			search = search_farmer(fayda_id=self.other_id, lead_id=lead.name)
			otp = request_otp(fayda_id=self.other_id, lead_id=lead.name)

		self.assertEqual(search["status"], "success")
		self.assertEqual(search["data"]["farmer"]["name"], "Lead Farmer")
		self.assertEqual(otp["status"], "success")
		inst.lookup_beneficiary.assert_called_with(self.other_id)
		inst.create_otp_request.assert_called_once_with(self.other_id)
		self.assertIsNone(frappe.db.get_value("User", self.dev_agent, FAYDA_ID_FIELD))
