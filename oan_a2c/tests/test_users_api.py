import random
import unittest
from unittest.mock import patch

import frappe

from oan_a2c.a2c_marketplace import registry_staff
from oan_a2c.a2c_marketplace.roles import (
	ADMIN_ROLE,
	BANK_ADMIN_ROLE,
	BANK_AGENT_ROLE,
	DEVELOPMENT_AGENT_ROLE,
)
from oan_a2c.api.v1.seller.onboarding import (
	invite_team_member,
	list_users,
	update_user,
)


def _without_gender_record(test: unittest.TestCase, gender: str) -> None:
	"""Remove a Gender record for one test, as on a site that never had it."""
	if frappe.db.exists("Gender", gender):
		# Raw delete: User rows may link to it, and the record comes back afterwards.
		frappe.db.delete("Gender", {"name": gender})
		test.addCleanup(_ensure_genders, gender)


def _create_test_bank(bank_code: str, bank_name: str) -> str:
	"""Always create a fresh bank — never reuse ambient data."""
	doc = frappe.get_doc(
		{
			"doctype": "A2C Participating Bank",
			"registered_city": "Test City",
			"kyc_document": "/private/files/test_kyc.pdf",
			"gro_name": "Test GRO",
			"ops_name": "Test Ops",
			"bank_code": bank_code,
			"bank_name": bank_name,
			"entity_type": "Commercial Bank",
			"registered_street": "123 Test St",
			"registered_region": "Addis Ababa",
			"registered_country": "Ethiopia",
			"registered_postal_code": "1000",
			"registered_email": f"{bank_code.lower()}@test.com",
			"registered_phone": "+251911000000",
			"status": "In Review",
		}
	)
	doc.insert(ignore_permissions=True)
	return doc.name


def _unused_phone() -> str:
	"""An Ethiopian mobile number no User holds (User.mobile_no is unique)."""
	while True:
		phone = f"+25191{random.randint(0, 9_999_999):07d}"
		if not frappe.db.exists("User", {"mobile_no": phone}):
			return phone


def _ensure_genders(*genders: str) -> None:
	# A fresh CI site has no Gender records ("Could not find Gender: Female").
	for gender in genders:
		if not frappe.db.exists("Gender", gender):
			frappe.get_doc({"doctype": "Gender", "gender": gender}).insert(ignore_permissions=True)


def _agent_details(**overrides) -> dict:
	"""The fields an invitation of a Bank Agent requires besides email and first name."""
	return {
		"phone_number": _unused_phone(),
		"gender": "Female",
		"language": "en",
		"middle_name": "Bekele",
		"last_name": "Alemu",
		"woreda": "woreda-ET010101",
		**overrides,
	}


def _mock_registry(test: unittest.TestCase):
	"""Stand in for the participant registry, for a bank it knows."""
	mocks = frappe._dict(
		{
			name: test.enterContext(patch.object(registry_staff, name))
			for name in (
				"uses_registry",
				"add_member",
				"list_members",
				"find_member",
				"members_with_email",
				"change_member",
			)
		}
	)
	mocks.uses_registry.return_value = True
	# Nobody on the team holds the email unless a test says so.
	mocks.members_with_email.return_value = []
	return mocks


def _ensure_role(role: str) -> None:
	if not frappe.db.exists("Role", role):
		frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert(
			ignore_permissions=True
		)


def _create_test_user(email: str, full_name: str, role: str, bank: str | None = None) -> str:
	"""Always create a fresh user — never reuse ambient data."""
	_ensure_role(role)
	user = frappe.get_doc(
		{
			"doctype": "User",
			"email": email,
			"first_name": full_name,
			"send_welcome_email": 0,
			"roles": [{"role": role}],
		}
	)
	user.insert(ignore_permissions=True)

	if bank:
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": email,
				"allow": "A2C Participating Bank",
				"for_value": bank,
				"is_default": 1,
			}
		).insert(ignore_permissions=True)

	return email


class TestUpdateUser(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		frappe.set_user("Administrator")
		suffix = frappe.generate_hash(length=6)

		cls.bank_a = _create_test_bank(f"TU_BANK_A_{suffix}", "Test Users Bank A")
		cls.bank_b = _create_test_bank(f"TU_BANK_B_{suffix}", "Test Users Bank B")

		cls.admin = _create_test_user(f"tu_admin_{suffix}@oan.test", "TU Admin", ADMIN_ROLE)
		cls.bank_admin_a = _create_test_user(
			f"tu_bankadmin_a_{suffix}@oan.test", "TU Bank Admin A", BANK_ADMIN_ROLE, cls.bank_a
		)
		cls.bank_agent_a = _create_test_user(
			f"tu_agent_a_{suffix}@oan.test", "TU Agent A", BANK_AGENT_ROLE, cls.bank_a
		)
		cls.bank_agent_a2 = _create_test_user(
			f"tu_agent_a2_{suffix}@oan.test", "TU Agent A2", BANK_AGENT_ROLE, cls.bank_a
		)
		cls.bank_admin_b = _create_test_user(
			f"tu_bankadmin_b_{suffix}@oan.test", "TU Bank Admin B", BANK_ADMIN_ROLE, cls.bank_b
		)
		cls.bank_agent_b = _create_test_user(
			f"tu_agent_b_{suffix}@oan.test", "TU Agent B", BANK_AGENT_ROLE, cls.bank_b
		)
		cls.dev_agent = _create_test_user(
			f"tu_devagent_{suffix}@oan.test", "TU Dev Agent", DEVELOPMENT_AGENT_ROLE
		)
		cls.farmer = _create_test_user(f"tu_farmer_{suffix}@oan.test", "TU Farmer", "A2C Farmer")

		# Records to tear down, in deletion order: users (and their permissions) before banks.
		cls._users = [
			cls.admin,
			cls.bank_admin_a,
			cls.bank_agent_a,
			cls.bank_agent_a2,
			cls.bank_admin_b,
			cls.bank_agent_b,
			cls.dev_agent,
			cls.farmer,
		]
		cls._banks = [cls.bank_a, cls.bank_b]

		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		for email in cls._users:
			for perm in frappe.get_all("User Permission", filters={"user": email}, pluck="name"):
				frappe.delete_doc("User Permission", perm, force=True, ignore_permissions=True)
			frappe.delete_doc("User", email, force=True, ignore_permissions=True)
		for bank in cls._banks:
			frappe.delete_doc("A2C Participating Bank", bank, force=True, ignore_permissions=True)
		frappe.db.commit()

	def setUp(self):
		frappe.local.response = frappe._dict()
		frappe.set_user("Administrator")

	# ------------------------------------------------------------------
	# A2C Administrator can manage anyone below level 1
	# ------------------------------------------------------------------

	def test_admin_can_update_bank_admin_name(self):
		frappe.set_user(self.admin)
		res = update_user(email=self.bank_admin_a, full_name="Updated Name")
		self.assertEqual(res.get("status"), "success")
		self.assertEqual(frappe.db.get_value("User", self.bank_admin_a, "first_name"), "Updated Name")

	def test_admin_can_disable_bank_agent(self):
		frappe.set_user(self.admin)
		res = update_user(email=self.bank_agent_a, enabled=False)
		self.assertEqual(res.get("status"), "success")
		self.assertEqual(frappe.db.get_value("User", self.bank_agent_a, "enabled"), 0)
		# re-enable so other tests are not affected
		frappe.db.set_value("User", self.bank_agent_a, "enabled", 1)

	def test_admin_can_promote_agent_to_bank_admin(self):
		frappe.set_user(self.admin)
		res = update_user(email=self.bank_agent_a2, role=BANK_ADMIN_ROLE)
		self.assertEqual(res.get("status"), "success")
		roles = frappe.get_roles(self.bank_agent_a2)
		self.assertIn(BANK_ADMIN_ROLE, roles)
		self.assertNotIn(BANK_AGENT_ROLE, roles)
		# restore
		u = frappe.get_doc("User", self.bank_agent_a2)
		u.roles = [r for r in u.roles if r.role != BANK_ADMIN_ROLE]
		u.append("roles", {"role": BANK_AGENT_ROLE})
		u.save(ignore_permissions=True)

	# ------------------------------------------------------------------
	# Bank Admin changes their people in the registry
	# ------------------------------------------------------------------

	def _registry_member(self, email: str):
		registry = _mock_registry(self)
		registry.find_member.return_value = {"registry_id": "STF-1", "email": email}
		return registry

	def test_bank_admin_change_goes_to_the_registry(self):
		registry = self._registry_member(self.bank_agent_a)
		frappe.set_user(self.bank_admin_a)

		res = update_user(email=self.bank_agent_a, full_name="Agent", middle_name="Bekele", last_name="Alemu")

		self.assertEqual(res.get("status"), "success", res)
		# The member is looked up within the caller's own bank.
		registry.find_member.assert_called_once_with(self.bank_a, self.bank_agent_a, None)
		registry.change_member.assert_called_once_with(
			"STF-1",
			registry_staff.IDENTITY,
			{"first_name": "Agent", "middle_name": "Bekele", "last_name": "Alemu"},
		)

	def test_bank_admin_disable_also_closes_the_local_account(self):
		registry = self._registry_member(self.bank_agent_a)
		self.addCleanup(frappe.db.set_value, "User", self.bank_agent_a, "enabled", 1)
		frappe.set_user(self.bank_admin_a)

		res = update_user(email=self.bank_agent_a, enabled=False)

		self.assertEqual(res.get("status"), "success", res)
		registry.change_member.assert_called_once()
		self.assertEqual(frappe.db.get_value("User", self.bank_agent_a, "enabled"), 0)

	def test_bank_admin_of_a_bank_outside_the_registry_is_refused(self):
		frappe.set_user(self.bank_admin_a)
		res = update_user(email=self.bank_agent_a, enabled=False)
		self.assertEqual(frappe.local.response.get("http_status_code"), 400)
		self.assertEqual(res.get("status"), "error")
		self.assertEqual(frappe.db.get_value("User", self.bank_agent_a, "enabled"), 1)

	# ------------------------------------------------------------------
	# Hierarchy violations → 403
	# ------------------------------------------------------------------

	def test_bank_agent_cannot_manage_anyone(self):
		frappe.set_user(self.bank_agent_a)
		res = update_user(email=self.bank_agent_a2, full_name="Should Fail")
		self.assertEqual(frappe.local.response.get("http_status_code"), 403)
		self.assertEqual(res.get("status"), "error")

	def test_dev_agent_cannot_manage_farmer(self):
		# Only platform admins and bank admins manage users.
		frappe.set_user(self.dev_agent)
		res = update_user(email=self.farmer, enabled=False)
		self.assertEqual(frappe.local.response.get("http_status_code"), 403)
		self.assertEqual(res.get("status"), "error")

	def test_bank_admin_cannot_assign_platform_or_equal_role(self):
		registry = self._registry_member(self.bank_agent_a)
		frappe.set_user(self.bank_admin_a)
		for role in (DEVELOPMENT_AGENT_ROLE, BANK_ADMIN_ROLE):
			with self.subTest(role=role):
				frappe.local.response = frappe._dict()
				res = update_user(email=self.bank_agent_a, role=role)
				self.assertEqual(frappe.local.response.get("http_status_code"), 403)
				self.assertEqual(res.get("status"), "error")
		registry.change_member.assert_not_called()

	def test_admin_cannot_assign_admin_role(self):
		frappe.set_user(self.admin)
		# A2C Administrator cannot assign A2C Administrator (same level)
		res = update_user(email=self.bank_admin_a, role=ADMIN_ROLE)
		self.assertEqual(frappe.local.response.get("http_status_code"), 403)
		self.assertEqual(res.get("status"), "error")

	# ------------------------------------------------------------------
	# Self-modification blocked
	# ------------------------------------------------------------------

	def test_cannot_update_self(self):
		frappe.set_user(self.admin)
		res = update_user(email=self.admin, full_name="New Name")
		self.assertEqual(frappe.local.response.get("http_status_code"), 400)
		self.assertEqual(res.get("status"), "error")

	# ------------------------------------------------------------------
	# Validation errors
	# ------------------------------------------------------------------

	def test_invalid_role_rejected(self):
		frappe.set_user(self.admin)
		res = update_user(email=self.bank_agent_a, role="Fake Role")
		self.assertEqual(frappe.local.response.get("http_status_code"), 400)
		self.assertEqual(res.get("status"), "error")

	def test_nonexistent_user_returns_404(self):
		frappe.set_user(self.admin)
		res = update_user(email="nobody@oan.test")
		self.assertEqual(frappe.local.response.get("http_status_code"), 404)
		self.assertEqual(res.get("status"), "error")

	# ------------------------------------------------------------------
	# No-op (no fields) returns 200
	# ------------------------------------------------------------------

	def test_no_op_returns_success(self):
		frappe.set_user(self.admin)
		res = update_user(email=self.bank_agent_a)
		self.assertEqual(res.get("status"), "success")


class TestInviteTeamMember(unittest.TestCase):
	"""Bank Admins staff their bank with Agents — and only Agents."""

	@classmethod
	def setUpClass(cls):
		frappe.set_user("Administrator")
		cls.suffix = frappe.generate_hash(length=6)
		_ensure_genders("Male", "Female", "Other")

		cls.bank = _create_test_bank(f"IU_BANK_{cls.suffix}", "Invite Users Bank")
		# Only an Active bank may invite (A2C-574).
		frappe.db.set_value("A2C Participating Bank", cls.bank, "status", "Active")
		cls.bank_admin = _create_test_user(
			f"iu_bankadmin_{cls.suffix}@oan.test", "IU Bank Admin", BANK_ADMIN_ROLE, cls.bank
		)
		cls.in_review_bank = _create_test_bank(f"IU_REVIEW_{cls.suffix}", "Invite Users In Review Bank")
		cls.in_review_admin = _create_test_user(
			f"iu_reviewadmin_{cls.suffix}@oan.test", "IU Review Admin", BANK_ADMIN_ROLE, cls.in_review_bank
		)
		cls.other_bank = _create_test_bank(f"IU_OTHER_{cls.suffix}", "Invite Users Other Bank")
		cls.other_bank_admin = _create_test_user(
			f"iu_otheradmin_{cls.suffix}@oan.test", "IU Other Admin", BANK_ADMIN_ROLE, cls.other_bank
		)
		# Signed up as a Bank Admin but has not called register_bank yet: no bank link.
		cls.unlinked_admin = _create_test_user(
			f"iu_unlinkedadmin_{cls.suffix}@oan.test", "IU Unlinked Admin", BANK_ADMIN_ROLE
		)
		cls._users = [cls.bank_admin, cls.in_review_admin, cls.other_bank_admin, cls.unlinked_admin]
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		for email in cls._users:
			if not frappe.db.exists("User", email):
				continue
			for perm in frappe.get_all("User Permission", filters={"user": email}, pluck="name"):
				frappe.delete_doc("User Permission", perm, force=True, ignore_permissions=True)
			frappe.delete_doc("User", email, force=True, ignore_permissions=True)
		for bank in (cls.bank, cls.in_review_bank, cls.other_bank):
			frappe.delete_doc("A2C Participating Bank", bank, force=True, ignore_permissions=True)

	def setUp(self):
		frappe.local.response = frappe._dict()
		frappe.set_user("Administrator")
		self.registry = _mock_registry(self)

	# A2C-574: only an Active bank may invite.

	def _assert_refused_as_bank_not_active(self, res):
		self.assertEqual(frappe.local.response.get("http_status_code"), 403)
		self.assertEqual(res.get("status"), "error")
		self.assertEqual(res.get("code"), "PERMISSION_DENIED")
		self.assertEqual(
			res.get("message"),
			"Your bank must be Active before you can invite team members (currently In Review).",
		)
		self.registry.add_member.assert_not_called()

	def test_in_review_bank_cannot_invite_and_no_user_is_created(self):
		invitee = self._invitee("in_review")
		frappe.set_user(self.in_review_admin)

		res = invite_team_member(email=invitee, full_name="Too Early", **_agent_details())

		self._assert_refused_as_bank_not_active(res)
		self.assertFalse(frappe.db.exists("User", invitee))
		self.assertFalse(frappe.db.exists("User Permission", {"user": invitee}))

	def test_in_review_bank_refusal_does_not_reveal_existing_accounts(self):
		# Same answer for a taken email as for a new one: the status check comes first.
		frappe.set_user(self.in_review_admin)

		res = invite_team_member(email=self.other_bank_admin, full_name="Taken", **_agent_details())

		self._assert_refused_as_bank_not_active(res)

	def test_suspended_bank_cannot_invite(self):
		invitee = self._invitee("suspended")
		frappe.db.set_value("A2C Participating Bank", self.in_review_bank, "status", "Suspended")
		self.addCleanup(
			frappe.db.set_value, "A2C Participating Bank", self.in_review_bank, "status", "In Review"
		)
		frappe.set_user(self.in_review_admin)

		res = invite_team_member(email=invitee, full_name="Suspended", **_agent_details())

		self.assertEqual(frappe.local.response.get("http_status_code"), 403)
		self.assertEqual(res.get("code"), "PERMISSION_DENIED")
		self.assertIn("(currently Suspended)", res.get("message"))
		self.assertFalse(frappe.db.exists("User", invitee))

	def _invitee(self, tag: str) -> str:
		email = f"iu_{tag}_{self.suffix}@oan.test"
		type(self)._users.append(email)
		return email

	def test_invite_adds_the_person_to_the_registry_and_creates_no_user(self):
		invitee = self._invitee("registry")
		details = _agent_details(gender="Male", language="Amharic")
		frappe.set_user(self.bank_admin)

		res = invite_team_member(email=invitee, full_name="New Agent", **details)

		self.assertEqual(res.get("status"), "success", res)
		self.registry.add_member.assert_called_once_with(
			bank=self.bank,
			email=invitee,
			first_name="New Agent",
			role=BANK_AGENT_ROLE,
			phone=details["phone_number"],
			gender="Male",
			# An English name resolves to the Language code, as on the profile update.
			language="am",
			middle_name="Bekele",
			last_name="Alemu",
			woreda="woreda-ET010101",
		)
		self.assertFalse(frappe.db.exists("User", invitee))

	def test_invite_to_a_bank_outside_the_registry_is_refused(self):
		self.registry.uses_registry.return_value = False
		frappe.set_user(self.bank_admin)

		res = invite_team_member(email=self._invitee("nopartner"), full_name="No Partner", **_agent_details())

		self.assertEqual(frappe.local.response.get("http_status_code"), 400)
		self.assertEqual(res.get("status"), "error")
		self.registry.add_member.assert_not_called()

	def test_bank_agent_invite_needs_the_family_names_and_a_woreda(self):
		frappe.set_user(self.bank_admin)
		for field in ("middle_name", "last_name", "woreda"):
			with self.subTest(field=field):
				frappe.local.response = frappe._dict()
				res = invite_team_member(
					email=self._invitee(field), full_name="Short", **_agent_details(**{field: None})
				)
				self.assertEqual(res.get("code"), "VALIDATION_ERROR", res)
				self.assertIn(field, res.get("details") or {})
		self.registry.add_member.assert_not_called()

	def test_team_list_comes_from_the_registry_without_the_caller(self):
		self.registry.list_members.return_value = [
			{
				"registry_id": i,
				"staff_id": i,
				"email": e,
				"full_name": i,
				"enabled": 1,
				"role": BANK_AGENT_ROLE,
			}
			for i, e in (("STF-1", "agent@bank.test"), ("STF-2", self.bank_admin.upper()))
		]
		frappe.set_user(self.bank_admin)

		rows = list_users()["data"]["users"]

		self.assertEqual([u["email"] for u in rows], ["agent@bank.test"])
		self.registry.list_members.assert_called_once_with(self.bank)

	# A2C-565: phone number, gender and language are required.

	def _assert_refused_for_fields(self, res, invitee: str, expected: dict):
		self.assertEqual(frappe.local.response.get("http_status_code"), 400)
		self.assertEqual(res.get("status"), "error")
		self.assertEqual(res.get("code"), "VALIDATION_ERROR")
		details = res.get("details") or {}
		for field, message in expected.items():
			self.assertIn(field, details, res)
			self.assertTrue(details[field].startswith(message), details[field])
		self.assertFalse(frappe.db.exists("User", invitee))
		self.registry.add_member.assert_not_called()

	def test_invite_without_phone_gender_or_language_is_refused(self):
		invitee = self._invitee("missing")
		frappe.set_user(self.bank_admin)

		res = invite_team_member(email=invitee, full_name="Missing Details")

		self._assert_refused_for_fields(
			res,
			invitee,
			{
				"phone_number": "Enter a valid mobile number",
				"gender": "Gender is required",
				"language": "Language is required",
			},
		)

	def test_invite_with_blank_phone_gender_or_language_is_refused(self):
		invitee = self._invitee("blank")
		frappe.set_user(self.bank_admin)

		res = invite_team_member(
			email=invitee,
			full_name="Blank Details",
			phone_number=" ",
			gender="",
			language="  ",
		)

		self._assert_refused_for_fields(
			res,
			invitee,
			{
				"phone_number": "Enter a valid mobile number",
				"gender": "Gender is required",
				"language": "Language is required",
			},
		)

	def test_invite_with_invalid_phone_is_refused(self):
		invitee = self._invitee("badphone")
		frappe.set_user(self.bank_admin)

		res = invite_team_member(
			email=invitee,
			full_name="Bad Phone",
			**_agent_details(phone_number="12345"),
		)

		self._assert_refused_for_fields(res, invitee, {"phone_number": ""})

	def test_invite_with_unknown_gender_is_refused(self):
		invitee = self._invitee("badgender")
		frappe.set_user(self.bank_admin)

		res = invite_team_member(
			email=invitee,
			full_name="Bad Gender",
			**_agent_details(gender="Robot"),
		)

		self._assert_refused_for_fields(res, invitee, {"gender": "Gender must be one of"})

	def test_invite_with_unknown_language_is_refused(self):
		invitee = self._invitee("badlang")
		frappe.set_user(self.bank_admin)

		res = invite_team_member(
			email=invitee,
			full_name="Bad Language",
			**_agent_details(language="Klingon"),
		)

		self._assert_refused_for_fields(res, invitee, {"language": "Unsupported language 'Klingon'"})

	def test_invite_with_gender_missing_from_the_site_is_a_field_error(self):
		# Allowed by the schema, but this site has no such Gender record: a 400 on
		# gender, not "Failed to invite team member: Could not find Gender".
		_without_gender_record(self, "Non-Conforming")
		invitee = self._invitee("norecord")
		frappe.set_user(self.bank_admin)

		res = invite_team_member(
			email=invitee,
			full_name="No Record",
			**_agent_details(gender="Non-Conforming"),
		)

		self._assert_refused_for_fields(res, invitee, {"gender": "Unsupported gender 'Non-Conforming'"})

	def test_bank_admin_cannot_invite_another_bank_admin(self):
		invitee = self._invitee("rogueadmin")
		frappe.set_user(self.bank_admin)

		res = invite_team_member(
			email=invitee,
			full_name="Rogue Admin",
			role=BANK_ADMIN_ROLE,
			**_agent_details(),
		)

		self.assertEqual(frappe.local.response.get("http_status_code"), 403)
		self.assertEqual(res.get("code"), "PERMISSION_DENIED")
		# Rejected before any account exists — not created-then-demoted.
		self.assertFalse(frappe.db.exists("User", invitee))

	def test_bank_admin_cannot_invite_a_platform_role(self):
		invitee = self._invitee("devagent")
		frappe.set_user(self.bank_admin)

		res = invite_team_member(
			email=invitee,
			full_name="Rogue Dev",
			role=DEVELOPMENT_AGENT_ROLE,
			**_agent_details(),
		)

		self.assertEqual(res.get("code"), "PERMISSION_DENIED")
		self.assertFalse(frappe.db.exists("User", invitee))
