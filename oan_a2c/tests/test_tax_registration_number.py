"""A2C-597: the tax registration number (TIN, saved as bank_code) is 9-10 digits.

Bank registration and the profile update both refuse anything else with a
field-level VALIDATION_ERROR on bank_code. Only surrounding spaces are trimmed;
nothing else is removed, so the saved TIN is exactly what the user entered. The
duplicate-TIN checks are unchanged and run on the validated value.
"""

import random
import unittest

import frappe
from oan_auth_service.api.utils import validate_request

from oan_a2c.a2c_marketplace.bank_profile import TIN_MESSAGE, TIN_REQUIRED_MESSAGE
from oan_a2c.a2c_marketplace.roles import BANK_ADMIN_ROLE, BANK_APPLICANT_ROLE
from oan_a2c.api.v1.seller.onboarding import RegisterBankSchema, UpdateBankProfileSchema

# Arabic-Indic digits: \d would take them, the rule must not. Built with chr() to keep
# non-ASCII characters out of the source.
ARABIC_INDIC_DIGITS = "".join(chr(0x0660 + int(d)) for d in "123456789")

INVALID_TINS = {
	"hyphen": "12345-6789",
	"at sign": "123@456789",
	"hash": "123#456789",
	"slash": "123/456789",
	"dot": "123.456.789",
	"inner spaces": "123 456 789",
	"letters": "ABC1234567",
	"trailing letter": "12345678a",
	"old placeholder": "REG-ET-20231042",
	"8 digits": "12345678",
	"11 digits": "12345678901",
	"non-ASCII digits": ARABIC_INDIC_DIGITS,
}


def _random_tin(length: int = 10) -> str:
	return str(random.randrange(10 ** (length - 1), 10**length))


def _register_payload(**overrides) -> dict:
	payload = {
		"bank_name": "Test Bank",
		"bank_code": "0012345678",
		"entity_type": "Bank",
		"registered_street": "Bole Road 12",
		"registered_region": "Addis Ababa",
		"registered_country": "Ethiopia",
		"registered_postal_code": "1000",
		"registered_email": "registry@testbank.com",
		"registered_phone": "+251911223344",
	}
	payload.update(overrides)
	return payload


@validate_request(RegisterBankSchema)
def _register(**kwargs):
	return {"status": "success", "data": kwargs}


@validate_request(UpdateBankProfileSchema)
def _update(**kwargs):
	return {"status": "success", "data": kwargs}


class TestTaxRegistrationNumberSchemas(unittest.TestCase):
	"""The rule itself, on the registration and the profile-update schema."""

	def _assert_tin_error(self, res, message=TIN_MESSAGE):
		self.assertEqual(res.get("code"), "VALIDATION_ERROR", res)
		self.assertEqual(res.get("details", {}).get("bank_code"), message, res)

	def test_message_is_the_tickets(self):
		self.assertEqual(
			TIN_MESSAGE,
			f"Tax registration number must be 9{chr(0x2013)}10 digits, with no spaces or special characters.",
		)

	def test_invalid_tin_is_rejected_on_both(self):
		for case, tin in INVALID_TINS.items():
			for call, kwargs in (
				(_register, _register_payload(bank_code=tin)),
				(_update, {"bank_code": tin}),
			):
				with self.subTest(case=case, endpoint=call.__name__):
					self._assert_tin_error(call(**kwargs))

	def test_number_instead_of_text_is_rejected(self):
		# A JSON number would lose leading zeros; it is not converted.
		for call, kwargs in (
			(_register, _register_payload(bank_code=123456789)),
			(_update, {"bank_code": 123456789}),
		):
			with self.subTest(endpoint=call.__name__):
				self._assert_tin_error(call(**kwargs))

	def test_9_and_10_digits_are_accepted_unchanged(self):
		for tin in ("123456789", "0012345678", "000000000"):
			for call, kwargs in (
				(_register, _register_payload(bank_code=tin)),
				(_update, {"bank_code": tin}),
			):
				with self.subTest(tin=tin, endpoint=call.__name__):
					res = call(**kwargs)
					self.assertEqual(res.get("status"), "success", res)
					self.assertEqual(res["data"]["bank_code"], tin)

	def test_surrounding_spaces_are_trimmed(self):
		for call, kwargs in (
			(_register, _register_payload(bank_code="  0012345678 ")),
			(_update, {"bank_code": "\t123456789  "}),
		):
			with self.subTest(endpoint=call.__name__):
				res = call(**kwargs)
				self.assertEqual(res.get("status"), "success", res)
				self.assertEqual(res["data"]["bank_code"], kwargs["bank_code"].strip())

	def test_missing_null_or_blank_is_required_on_register(self):
		missing = _register_payload()
		del missing["bank_code"]
		for case, kwargs in (
			("missing", missing),
			("null", _register_payload(bank_code=None)),
			("blank", _register_payload(bank_code="   ")),
		):
			with self.subTest(case=case):
				self._assert_tin_error(_register(**kwargs), TIN_REQUIRED_MESSAGE)

	def test_blank_is_required_on_update(self):
		self._assert_tin_error(_update(bank_code="  "), TIN_REQUIRED_MESSAGE)

	def test_not_sent_on_update_means_unchanged(self):
		for kwargs in ({}, {"bank_code": None}):
			with self.subTest(kwargs=kwargs):
				res = _update(**kwargs)
				self.assertEqual(res.get("status"), "success", res)
				self.assertIsNone(res["data"]["bank_code"])


def _user(email, role):
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": "TIN Tester", "roles": [{"role": role}]}
		).insert(ignore_permissions=True)
	return email


class TestTaxRegistrationNumberEndpoints(unittest.TestCase):
	"""register_bank and update_bank_profile end to end: what is (not) saved."""

	def tearDown(self):
		frappe.set_user("Administrator")

	def _register_bank(self, tin):
		from oan_a2c.api.v1.seller.onboarding import register_bank

		h = frappe.generate_hash(length=8)
		applicant = _user(f"tinapplicant-{h}@ex.com", BANK_APPLICANT_ROLE)
		frappe.set_user(applicant)
		res = register_bank(**_register_payload(bank_code=tin, registered_email=applicant))
		return res, applicant

	# ---------- register_bank ----------
	def test_register_rejects_invalid_tin_and_saves_nothing(self):
		for case in ("hyphen", "at sign", "letters", "8 digits", "11 digits"):
			with self.subTest(case=case):
				suffix = _random_tin(6)
				tin = INVALID_TINS[case].replace("123", suffix[:3], 1)
				res, applicant = self._register_bank(tin)
				self.assertEqual(res.get("code"), "VALIDATION_ERROR", res)
				self.assertEqual(res["details"].get("bank_code"), TIN_MESSAGE, res)
				self.assertFalse(frappe.db.exists("A2C Participating Bank", {"bank_code": tin}))
				# Not even the old cleaned-up form was saved.
				digits = "".join(c for c in tin.upper() if c.isalnum())
				self.assertFalse(frappe.db.exists("A2C Participating Bank", {"bank_code": digits}))
				self.assertNotIn(BANK_ADMIN_ROLE, frappe.get_roles(applicant))
				frappe.set_user("Administrator")

	def test_register_saves_9_and_10_digits_exactly(self):
		for length in (9, 10):
			with self.subTest(length=length):
				tin = "0" + _random_tin(length - 1)  # a leading zero must survive
				res, applicant = self._register_bank(f" {tin} ")
				self.assertEqual(res.get("status"), "success", res)
				self.assertEqual(res["data"]["bank_code"], tin)
				saved = frappe.db.get_value("A2C Participating Bank", res["data"]["bank_id"], "bank_code")
				self.assertEqual(saved, tin)
				self.assertIn(BANK_ADMIN_ROLE, frappe.get_roles(applicant))
				frappe.set_user("Administrator")

	def test_register_duplicate_tin_creates_no_second_bank(self):
		# Unchanged behaviour: the second applicant gets the generic "in review"
		# answer, no new bank, and the platform admin gets a ToDo about the attempt.
		tin = _random_tin()
		first, _ = self._register_bank(tin)
		self.assertEqual(first.get("status"), "success", first)
		frappe.set_user("Administrator")

		second, applicant = self._register_bank(tin)
		self.assertEqual(second["data"]["bank_id"], first["data"]["bank_id"], second)
		self.assertEqual(frappe.db.count("A2C Participating Bank", {"bank_code": tin}), 1)
		self.assertNotIn(BANK_ADMIN_ROLE, frappe.get_roles(applicant))
		self.assertTrue(
			frappe.db.exists(
				"ToDo",
				{
					"reference_type": "A2C Participating Bank",
					"reference_name": first["data"]["bank_id"],
					"description": ["like", f"%{tin}%{applicant}%"],
				},
			)
		)

	# ---------- update_bank_profile ----------
	def _admin_of_new_bank(self):
		res, admin = self._register_bank(_random_tin())
		self.assertEqual(res.get("status"), "success", res)
		return res["data"]["bank_id"], res["data"]["bank_code"], admin

	def test_update_rejects_invalid_tin_and_keeps_the_old_one(self):
		from oan_a2c.api.v1.seller.onboarding import update_bank_profile

		bank_id, old_tin, _admin = self._admin_of_new_bank()
		for case in ("hyphen", "slash", "inner spaces", "letters", "8 digits", "11 digits"):
			with self.subTest(case=case):
				res = update_bank_profile(bank_code=INVALID_TINS[case])
				self.assertEqual(res.get("code"), "VALIDATION_ERROR", res)
				self.assertEqual(res["details"].get("bank_code"), TIN_MESSAGE, res)
				self.assertEqual(frappe.db.get_value("A2C Participating Bank", bank_id, "bank_code"), old_tin)

	def test_update_saves_9_and_10_digits_exactly(self):
		from oan_a2c.api.v1.seller.onboarding import update_bank_profile

		bank_id, _old_tin, _admin = self._admin_of_new_bank()
		for length in (9, 10):
			with self.subTest(length=length):
				tin = "0" + _random_tin(length - 1)
				res = update_bank_profile(bank_code=tin)
				self.assertEqual(res.get("status"), "success", res)
				self.assertEqual(frappe.db.get_value("A2C Participating Bank", bank_id, "bank_code"), tin)

	def test_update_rejects_tin_of_another_bank(self):
		from oan_a2c.api.v1.seller.onboarding import update_bank_profile

		_other_id, other_tin, _ = self._admin_of_new_bank()
		frappe.set_user("Administrator")
		bank_id, own_tin, _admin = self._admin_of_new_bank()

		res = update_bank_profile(bank_code=f" {other_tin} ")
		self.assertEqual(res.get("status"), "error", res)
		self.assertIn("already in use", res.get("message", ""), res)
		self.assertEqual(frappe.db.get_value("A2C Participating Bank", bank_id, "bank_code"), own_tin)


class TestTaxRegistrationNumberOnDoctype(unittest.TestCase):
	"""The rule lives in BankProfileFields, but A2C Participating Bank.validate() leaves
	bank_code to the API (DOCTYPE_UNCHECKED_FIELDS): seed data and fixtures still use it
	as a short bank code."""

	def tearDown(self):
		frappe.db.rollback()

	def test_shared_model_carries_the_rule(self):
		from oan_a2c.a2c_marketplace.bank_profile import DOCTYPE_UNCHECKED_FIELDS, BankProfileFields

		self.assertIn("bank_code", BankProfileFields.model_fields)
		self.assertIn("bank_code", DOCTYPE_UNCHECKED_FIELDS)
		# The profile update inherits it rather than re-declaring it.
		self.assertNotIn("bank_code", UpdateBankProfileSchema.__annotations__)

	def test_desk_insert_does_not_check_bank_code(self):
		code = f"CBE-{frappe.generate_hash(length=6)}"
		doc = frappe.get_doc(
			{
				"doctype": "A2C Participating Bank",
				"bank_name": f"Desk TIN Bank {code}",
				"bank_code": code,
				"entity_type": "Bank",
				"registered_email": "desk-tin@ex.com",
				"registered_phone": "+251911223344",
				"registered_region": "Addis Ababa",
				"registered_country": "Ethiopia",
			}
		).insert(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("A2C Participating Bank", doc.name, "bank_code"), code)
