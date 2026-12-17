"""A2C-598: My Profile is read-only, and the real account email is used everywhere.

- GET /v1/me/profile returns the address the account was created with in
  `email_address`, and never the synthetic `<hash>@id.openagrinet.internal` id
  oan_auth_service names its users by (`employee_id` used to fall back to it).
- PATCH /v1/me/profile refuses every user with 403 PERMISSION_DENIED and saves
  nothing (review of PR #215: bank staff are the only local users, and Farmer and
  Development Agent profiles do not come from oan_a2c).
- Team list, invite, member update / password reset and create_user_account find
  an account by its real address too (`user_by_email`), so an account
  oan_auth_service created is neither listed under its synthetic id nor duplicated.
"""

import unittest
from unittest.mock import patch

import frappe

from oan_a2c.a2c_marketplace.roles import (
	BANK_ADMIN_ROLE,
	BANK_AGENT_ROLE,
	BANK_APPLICANT_ROLE,
	DEVELOPMENT_AGENT_ROLE,
	FARMER_ROLE,
)
from oan_a2c.api.auth import get_user_profile, update_profile, user_by_email
from oan_a2c.api.v1.auth import create_user_account
from oan_a2c.api.v1.seller.onboarding import (
	invite_team_member,
	list_users,
	reset_member_password,
	update_user,
)
from oan_a2c.tests.test_bank_registration_contact import _bank_doc, _random_phone
from oan_a2c.tests.test_users_api import _agent_details, _ensure_genders

SYNTHETIC_DOMAIN = "@id.openagrinet.internal"
NOT_EDITABLE_MESSAGE = "Profile cannot be edited."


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


def _new_email(prefix: str) -> str:
	return f"{prefix}-{frappe.generate_hash(length=6)}@bank.com"


class TestMyProfile(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.bank = _bank_doc(bank_name="Profile Test Bank").insert(ignore_permissions=True)
		self.email = _new_email("admin")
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
		email = _new_email("agent")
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
		self.assertEqual(res.get("code"), "PERMISSION_DENIED")
		self.assertEqual(res.get("message"), NOT_EDITABLE_MESSAGE)
		self.assertEqual(self._stored(user), before)

	def test_no_role_can_edit_the_profile(self):
		users = {
			"Bank Admin": self.admin,
			# Before the bank is registered: "bank_admin" to the UI as well.
			"Bank Applicant": _account(BANK_APPLICANT_ROLE, _new_email("applicant")),
			"Bank Agent": _account(BANK_AGENT_ROLE, _new_email("agent"), bank=self.bank.name),
			"Development Agent": _account(DEVELOPMENT_AGENT_ROLE, _new_email("da")),
			"Farmer": _account(FARMER_ROLE, None),
		}
		for label, user in users.items():
			with self.subTest(role=label):
				frappe.response["http_status_code"] = None
				before = self._stored(user)

				res = self._patch_as(user, full_name="Someone Else")

				self._assert_refused(res, user, before)

	def test_every_field_is_refused(self):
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

	def test_body_is_not_validated_first(self):
		# Refused whatever is sent: no 400 for a body the old endpoint would have rejected.
		before = self._stored(self.admin)

		for payload in ({}, {"full_name": ""}, {"gender": "Unknown"}, {"unexpected": "x"}):
			with self.subTest(payload=payload):
				frappe.response["http_status_code"] = None
				self._assert_refused(self._patch_as(self.admin, **payload), self.admin, before)


class TestAccountEmailLookups(unittest.TestCase):
	"""Team list, invite, member update / reset and create_user_account, for an account
	oan_auth_service created (synthetic docname, real address in oan_login_email).

	Fixtures are committed and removed afterwards: invite_team_member rolls the
	transaction back on its failure paths."""

	def setUp(self):
		frappe.set_user("Administrator")
		frappe.local.response = frappe._dict()
		_ensure_genders("Male", "Female", "Other")
		self._users: list[str] = []
		self.addCleanup(self._cleanup)

		self.bank = _bank_doc(bank_name="Lookup Test Bank").insert(ignore_permissions=True).name
		# Only an Active bank may invite (A2C-574); set directly to skip the KYC check.
		frappe.db.set_value("A2C Participating Bank", self.bank, "status", "Active")
		self.admin = self._track(_account(BANK_ADMIN_ROLE, _new_email("admin"), bank=self.bank))
		self.member_email = _new_email("member")
		self.member = self._track(
			_account(BANK_AGENT_ROLE, self.member_email, bank=self.bank, name="Synthetic Member")
		)
		self.phone_only = self._track(_account(BANK_AGENT_ROLE, None, bank=self.bank, name="Phone Member"))
		# Committed so invite_team_member's rollback on a failure path keeps them; _cleanup removes them.
		frappe.db.commit()  # nosemgrep

	def _track(self, user: str) -> str:
		self._users.append(user)
		return user

	def _cleanup(self):
		frappe.set_user("Administrator")
		frappe.cache().delete_value(f"rl:reset_member_pwd:{self.admin}")
		# A background job may still be updating a new user's Contact; MariaDB then
		# refuses the delete ("Record has changed since last read"). Start over.
		for attempt in range(3):
			frappe.db.rollback()
			try:
				self._delete_fixtures()
				# The fixtures were committed in setUp, so their removal has to be too.
				frappe.db.commit()  # nosemgrep
				return
			except frappe.QueryDeadlockError:
				if attempt == 2:
					raise

	def _delete_fixtures(self):
		for user in self._users:
			frappe.db.delete("OAN User Refresh Token", {"user": user})
			frappe.db.delete("User Permission", {"user": user})
			if frappe.db.exists("User", user):
				frappe.delete_doc("User", user, force=True, ignore_permissions=True)
		if frappe.db.exists("A2C Participating Bank", self.bank):
			frappe.delete_doc("A2C Participating Bank", self.bank, force=True, ignore_permissions=True)

	def test_user_by_email(self):
		self.assertEqual(user_by_email(self.member_email), self.member)
		self.assertEqual(user_by_email(f"  {self.member_email.upper()} "), self.member)
		self.assertEqual(user_by_email(self.member), self.member)
		self.assertIsNone(user_by_email(_new_email("nobody")))
		self.assertIsNone(user_by_email(""))
		self.assertIsNone(user_by_email(None))

	def test_team_list_shows_real_addresses(self):
		frappe.set_user(self.admin)

		res = list_users()

		self.assertEqual(res.get("status"), "success", res)
		emails = {u["name"]: u["email"] for u in res["data"]["users"]}
		self.assertEqual(emails[self.member], self.member_email)
		# No address at all: the account name, so the client still has a key and an id.
		self.assertEqual(emails[self.phone_only], self.phone_only)
		self.assertNotIn("oan_login_email", res["data"]["users"][0])

	def test_update_and_reset_accept_the_real_address(self):
		frappe.set_user(self.admin)

		res = update_user(email=self.member_email, enabled=False)
		self.assertEqual(res.get("status"), "success", res)
		self.assertEqual(frappe.db.get_value("User", self.member, "enabled"), 0)

		res = reset_member_password(email=self.member_email, password="ReIssued99")
		self.assertEqual(res.get("status"), "success", res)
		self.assertEqual(frappe.db.get_value("User", self.member, "oan_must_change_password"), 1)

	def test_invite_with_the_address_of_an_auth_service_account_is_refused(self):
		# Signed up through oan_auth_service, not in any bank.
		email = _new_email("signed-up")
		outsider = self._track(_account(DEVELOPMENT_AGENT_ROLE, email))
		# Committed like the setUp fixtures: the refusal below rolls the transaction back.
		frappe.db.commit()  # nosemgrep
		# Creating users leaves "set up an outgoing email account" notices behind, which
		# the error response would otherwise join into its message.
		frappe.local.message_log = []
		frappe.set_user(self.admin)

		with patch("frappe.sendmail") as sendmail:
			res = invite_team_member(
				email=email, full_name="Dup Agent", password="TempIssued1", **_agent_details()
			)

		self.assertEqual(frappe.local.response.get("http_status_code"), 400)
		self.assertEqual(res.get("message"), "Email already in use", res)
		self.assertFalse(frappe.db.exists("User", email))
		self.assertNotIn(BANK_AGENT_ROLE, frappe.get_roles(outsider))
		sendmail.assert_not_called()

	def test_invite_with_the_address_of_a_member_says_already_joined(self):
		frappe.set_user(self.admin)

		with patch("frappe.sendmail"):
			res = invite_team_member(
				email=self.member_email, full_name="Again", password="TempIssued1", **_agent_details()
			)

		self.assertEqual(res.get("status"), "success", res)
		self.assertEqual(res["data"]["message"], "Team member has already joined.")
		self.assertFalse(frappe.db.exists("User", self.member_email))

	def test_invited_account_gets_the_login_email(self):
		email = _new_email("invited")
		self._track(email)
		frappe.set_user(self.admin)

		with patch("frappe.sendmail"):
			res = invite_team_member(
				email=email, full_name="New Agent", password="TempIssued1", **_agent_details()
			)

		self.assertEqual(res.get("status"), "success", res)
		self.assertEqual(frappe.db.get_value("User", email, "oan_login_email"), email)

	def test_create_user_account_returns_the_existing_account(self):
		user = create_user_account(
			email=self.member_email.upper(),
			full_name="Duplicate",
			password="TempIssued1",
			phone_number=_random_phone(),
		)

		self.assertEqual(user.name, self.member)
		self.assertFalse(frappe.db.exists("User", self.member_email))

	def test_resolve_user_emails_hides_synthetic_domain(self):
		from oan_a2c.api.auth import resolve_user_emails, user_display_email

		phone_only = _account("A2C Bank Agent", None, bank=self.bank)
		self._track(phone_only)

		resolved = resolve_user_emails([self.member, phone_only, "Administrator"])
		self.assertEqual(resolved[self.member], self.member_email)
		self.assertNotIn(SYNTHETIC_DOMAIN, resolved[phone_only])
		self.assertNotIn("Administrator", resolved)

		self.assertEqual(user_display_email(self.member), self.member_email)
		self.assertEqual(user_display_email("Administrator"), "Administrator")
		self.assertNotIn(SYNTHETIC_DOMAIN, user_display_email(phone_only) or "")
