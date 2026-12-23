"""A2C-566: one full-name rule for team-member invites and edits, and registration.

(My Profile is read-only since A2C-598, so there is no profile edit to check.)

Allowed: letters from any script and combining marks, spaces, hyphens, apostrophes
(' and U+2019) and full stops; the first character a letter; 2 to 100 characters after
trimming. The messages match the UI's src/lib/validation/personName.ts.
"""

import random
import string
import unittest
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from oan_auth_service.api.utils import handle_api_errors as auth_handle_api_errors
from oan_auth_service.api.v1.auth import create_account
from pydantic import ValidationError

from oan_a2c.a2c_marketplace.roles import BANK_ADMIN_ROLE, BANK_AGENT_ROLE, FARMER_ROLE
from oan_a2c.api.auth import on_user_registered
from oan_a2c.api.utils import PERSON_NAME_CHARACTERS_ERROR, validate_person_name
from oan_a2c.api.v1.seller.onboarding import invite_team_member, update_user
from oan_a2c.tests.test_users_api import (
	_agent_details,
	_create_test_bank,
	_create_test_user,
	_ensure_genders,
	_mock_registry,
)

AMHARIC_NAME = "አበበ ከበደ"
ACCEPTED = ("Abebe Kebede", "Meron Tesfaye-Bekele", "O'Brien", "O\u2019Brien", AMHARIC_NAME, "Dr. Abebe")
REJECTED_CHARACTERS = ("Abebe @#$%", "Abe<b>", "12345", "Abebe 2", "-Abebe", "Abebe_Kebede", "Abebe\tKebede")


def _letters(n=8) -> str:
	return "".join(random.choices(string.ascii_letters, k=n))


def _assert_full_name_error(test, res, message, status_code):
	test.assertEqual(status_code, 400)
	test.assertEqual(res["status"], "error", res)
	test.assertEqual(res["code"], "VALIDATION_ERROR")
	test.assertEqual(res["details"], {"full_name": message})


class TestValidatePersonName(unittest.TestCase):
	def test_accepted_names(self):
		for name in ACCEPTED:
			with self.subTest(name=name):
				self.assertEqual(validate_person_name(name), name)

	def test_name_is_trimmed(self):
		self.assertEqual(validate_person_name("  Abebe Kebede \n"), "Abebe Kebede")

	def test_combining_marks_are_letters(self):
		# "e" + COMBINING ACUTE ACCENT, as a decomposed é arrives from some keyboards.
		self.assertEqual(validate_person_name("Rene\u0301e"), "Rene\u0301e")

	def test_characters_that_are_not_in_a_name_are_rejected(self):
		for name in REJECTED_CHARACTERS:
			with self.subTest(name=name), self.assertRaises(ValueError) as ctx:
				validate_person_name(name)
			self.assertEqual(str(ctx.exception), PERSON_NAME_CHARACTERS_ERROR)

	def test_length_and_blank(self):
		cases = {
			"": "Full Name is required",
			"   ": "Full Name is required",
			"A": "Full Name must be at least 2 characters",
			" \u1200 ": "Full Name must be at least 2 characters",
			"A" * 101: "Full Name must be at most 100 characters",
		}
		for name, message in cases.items():
			with self.subTest(name=name), self.assertRaises(ValueError) as ctx:
				validate_person_name(name)
			self.assertEqual(str(ctx.exception), message)
		self.assertEqual(validate_person_name("Al"), "Al")
		self.assertEqual(validate_person_name("A" * 100), "A" * 100)


class TestTeamMemberFullName(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		frappe.set_user("Administrator")
		suffix = frappe.generate_hash(length=6)
		_ensure_genders("Female")
		cls.bank = _create_test_bank(f"A2C566_{suffix}", "A2C-566 Bank")
		# Only an Active bank may invite (A2C-574).
		frappe.db.set_value("A2C Participating Bank", cls.bank, "status", "Active")
		cls.bank_admin = _create_test_user(
			f"a2c566_admin_{suffix}@oan.test", "Bank Admin", BANK_ADMIN_ROLE, cls.bank
		)
		cls.agent = _create_test_user(
			f"a2c566_agent_{suffix}@oan.test", "Bank Agent", BANK_AGENT_ROLE, cls.bank
		)
		cls._users = [cls.bank_admin, cls.agent]
		# Commit so the fixtures survive the rollback handle_api_errors runs on each refused request.
		frappe.db.commit()  # nosemgrep

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		for email in cls._users:
			if not frappe.db.exists("User", email):
				continue
			for perm in frappe.get_all("User Permission", filters={"user": email}, pluck="name"):
				frappe.delete_doc("User Permission", perm, force=True, ignore_permissions=True)
			frappe.delete_doc("User", email, force=True, ignore_permissions=True)
		frappe.delete_doc("A2C Participating Bank", cls.bank, force=True, ignore_permissions=True)
		# Commit the clean-up of the fixtures committed in setUpClass.
		frappe.db.commit()  # nosemgrep

	def setUp(self):
		frappe.local.response = frappe._dict()
		frappe.set_user(self.bank_admin)
		self.registry = _mock_registry(self)
		self.registry.find_member.return_value = {"registry_id": "STF-1", "email": self.agent}

	def tearDown(self):
		frappe.set_user("Administrator")

	def _invitee(self) -> str:
		email = f"a2c566_invitee_{frappe.generate_hash(length=6)}@oan.test"
		self._users.append(email)
		return email

	def test_invite_with_special_characters_is_rejected(self):
		invitee = self._invitee()

		res = invite_team_member(email=invitee, full_name="Abebe @#$%", **_agent_details())

		_assert_full_name_error(
			self, res, PERSON_NAME_CHARACTERS_ERROR, frappe.local.response.get("http_status_code")
		)
		self.assertFalse(frappe.db.exists("User", invitee))

	def test_invite_with_amharic_name_is_accepted(self):
		invitee = self._invitee()

		res = invite_team_member(email=invitee, full_name=f" {AMHARIC_NAME} ", **_agent_details())

		self.assertEqual(res["status"], "success", res)
		self.assertEqual(self.registry.add_member.call_args.kwargs["first_name"], AMHARIC_NAME)

	def test_member_edit_with_special_characters_is_rejected(self):
		res = update_user(email=self.agent, full_name="Abe<b>")

		_assert_full_name_error(
			self, res, PERSON_NAME_CHARACTERS_ERROR, frappe.local.response.get("http_status_code")
		)
		self.registry.change_member.assert_not_called()

	def test_member_edit_with_valid_name_is_saved(self):
		res = update_user(
			email=self.agent, full_name="Meron Tesfaye-Bekele", middle_name="Bekele", last_name="Alemu"
		)

		self.assertEqual(res["status"], "success", res)
		fields = self.registry.change_member.call_args.args[2]
		self.assertEqual(fields["first_name"], "Meron Tesfaye-Bekele")


class TestRegistrationFullName(IntegrationTestCase):
	"""Registration lives in oan_auth_service; the rule reaches it through on_user_registered."""

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		frappe.local.response = frappe._dict()

	def _register(self, full_name: str, roles: list[str]):
		email = f"a2c566_reg_{frappe.generate_hash(length=6)}@oan.test"
		res = auth_handle_api_errors(
			lambda: create_account(full_name=full_name, email=email, roles=roles, password="Regist3r!pass")
		)()
		return res, email

	def _registered(self, email: str) -> bool:
		return bool(frappe.db.exists("User", {"oan_login_email": email}))

	def test_a2c_registration_with_special_characters_is_rejected(self):
		res, email = self._register("Abebe @#$%", [FARMER_ROLE])

		_assert_full_name_error(
			self, res, PERSON_NAME_CHARACTERS_ERROR, frappe.local.response.get("http_status_code")
		)
		self.assertFalse(self._registered(email))

	def test_a2c_registration_with_valid_name_is_accepted(self):
		res, email = self._register(f"Meron {_letters()}-Bekele", [FARMER_ROLE])

		self.assertNotEqual(res.get("status"), "error", res)
		self.assertTrue(self._registered(email))

	def test_hook_ignores_accounts_without_an_a2c_role(self):
		user_doc = frappe._dict(first_name="Abebe", last_name="@#$%")

		on_user_registered(user_doc=user_doc, roles=["Grievance Submitter"])

		with self.assertRaises(ValidationError):
			on_user_registered(user_doc=user_doc, role=FARMER_ROLE, roles=[])
