"""A2C-598: the Bank Admin's My Profile.

- GET /v1/me/profile returns the address the account was created with in
  `email_address`, and never the synthetic `<hash>@id.openagrinet.internal` id
  oan_auth_service names its users by (`employee_id` used to fall back to it).
- PATCH /v1/me/profile refuses a Bank Admin with 403 PROFILE_NOT_EDITABLE and
  saves nothing. Bank Agents can still edit their profile.
"""

import unittest

import frappe

from oan_a2c.a2c_marketplace.roles import BANK_ADMIN_ROLE, BANK_AGENT_ROLE, BANK_APPLICANT_ROLE
from oan_a2c.api.auth import get_user_profile, update_profile
from oan_a2c.tests.test_bank_registration_contact import _bank_doc, _random_phone

SYNTHETIC_DOMAIN = "@id.openagrinet.internal"
NOT_EDITABLE_MESSAGE = "Bank Admin profile cannot be edited."


def _account(role: str, email: str | None, *, bank: str | None = None, name: str = "Bank Admin") -> str:
	"""A user as oan_auth_service's create_account makes it: named by a synthetic id,
	with the address it signed up with in oan_login_email. Bound to `bank` if given."""
	user = f"{frappe.generate_hash(length=10)}{SYNTHETIC_DOMAIN}"
	frappe.get_doc(
		{
			"doctype": "User",
			"email": user,
			"oan_login_email": email,
			"first_name": name,
			"mobile_no": _random_phone(),
			"language": "en",
			"send_welcome_email": 0,
			"roles": [{"role": role}],
		}
	).insert(ignore_permissions=True)
	if bank:
		frappe.get_doc(
			{"doctype": "User Permission", "user": user, "allow": "A2C Participating Bank", "for_value": bank}
		).insert(ignore_permissions=True)
	return user


class TestBankAdminProfile(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.bank = _bank_doc(bank_name="Profile Test Bank").insert(ignore_permissions=True)
		self.email = f"admin-{frappe.generate_hash(length=6)}@bank.com"
		self.admin = _account(BANK_ADMIN_ROLE, self.email, bank=self.bank.name)
		frappe.local.message_log = []
		frappe.response["http_status_code"] = None

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.response["http_status_code"] = None
		frappe.db.rollback()

	def _profile_as(self, user) -> dict:
		frappe.set_user(user)
		try:
			res = get_user_profile()
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(res.get("status"), "success", res)
		return res["data"]

	def _patch_as(self, user, **payload) -> dict:
		frappe.set_user(user)
		try:
			return update_profile(**payload)
		finally:
			frappe.set_user("Administrator")

	def _stored(self, user) -> dict:
		return frappe.db.get_value(
			"User",
			user,
			["first_name", "last_name", "mobile_no", "language", "gender", "user_image", "modified"],
			as_dict=True,
		)

	# GET /v1/me/profile

	def test_profile_shows_the_registration_email_not_the_internal_id(self):
		data = self._profile_as(self.admin)

		self.assertEqual(data["personal_information"]["email_address"], self.email)
		self.assertEqual(data["account_information"]["employee_id"], self.email)
		self.assertEqual(data["account_information"]["user_role"], "Bank Admin")
		self.assertEqual(data["account_information"]["organization"], "Profile Test Bank")
		self.assertNotIn(SYNTHETIC_DOMAIN, frappe.as_json(data))

	def test_account_without_an_email_returns_none_not_the_internal_id(self):
		# Signed up with a phone number only: there is no address to show.
		user = _account(BANK_ADMIN_ROLE, None, bank=self.bank.name)

		data = self._profile_as(user)

		self.assertIsNone(data["personal_information"]["email_address"])
		self.assertIsNone(data["account_information"]["employee_id"])
		self.assertNotIn(SYNTHETIC_DOMAIN, frappe.as_json(data))

	def test_account_named_by_its_email_is_unchanged(self):
		# Team invites (create_user_account) name the user by the real address.
		email = f"agent-{frappe.generate_hash(length=6)}@bank.com"
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "Bank Agent",
				"send_welcome_email": 0,
				"roles": [{"role": BANK_AGENT_ROLE}],
			}
		).insert(ignore_permissions=True)

		data = self._profile_as(email)

		self.assertEqual(data["personal_information"]["email_address"], email)
		self.assertEqual(data["account_information"]["employee_id"], email)

	# PATCH /v1/me/profile

	def _assert_refused(self, res, user, before):
		self.assertEqual(frappe.response.get("http_status_code"), 403)
		self.assertEqual(res.get("status"), "error", res)
		self.assertEqual(res.get("code"), "PROFILE_NOT_EDITABLE")
		self.assertEqual(res.get("message"), NOT_EDITABLE_MESSAGE)
		self.assertEqual(self._stored(user), before)

	def test_bank_admin_cannot_change_full_name(self):
		before = self._stored(self.admin)

		res = self._patch_as(self.admin, full_name="Someone Else")

		self._assert_refused(res, self.admin, before)

	def test_bank_admin_cannot_change_any_field(self):
		before = self._stored(self.admin)

		for field, value in (
			("phone_number", _random_phone()),
			("language", "Amharic"),
			("gender", "Male"),
			("user_image", ""),
		):
			with self.subTest(field=field):
				frappe.response["http_status_code"] = None
				self._assert_refused(self._patch_as(self.admin, **{field: value}), self.admin, before)

	def test_bank_applicant_is_refused_too(self):
		# Before the bank is registered the user is already a "bank_admin" to the UI
		# (user_type claim), so the screen is read-only for them as well.
		applicant = _account(BANK_APPLICANT_ROLE, f"applicant-{frappe.generate_hash(length=6)}@bank.com")
		before = self._stored(applicant)

		res = self._patch_as(applicant, full_name="Someone Else")

		self._assert_refused(res, applicant, before)

	def test_bank_agent_can_still_edit(self):
		email = f"agent-{frappe.generate_hash(length=6)}@bank.com"
		agent = _account(BANK_AGENT_ROLE, email, bank=self.bank.name, name="Bank Agent")

		res = self._patch_as(agent, full_name="Renamed Agent", language="Amharic")

		self.assertEqual(res.get("status"), "success", res)
		self.assertEqual(frappe.db.get_value("User", agent, "first_name"), "Renamed Agent")
		self.assertEqual(res["data"]["personal_information"]["email_address"], email)
