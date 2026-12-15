"""A2C-596: bank registration messages and the Work Email / Phone rule.

- Postal code: required, 4 to 6 ASCII digits, "Postal code must be 4-6 digits."
  (en dash) on the registration and the profile update, never pydantic's
  "String should match pattern ...".
- Website: optional; an invalid one gets "Enter a valid website, e.g. ...".
- register_bank: Work Email and Phone must equal the caller's account email and
  mobile number, or the request is refused with a field error.
- GET /me/profile returns the address the user signed up with, not the synthetic
  account id oan_auth_service names its users by.
- A2C Participating Bank applies the same rules to Desk saves (BankProfileFields).
"""

import random
import unittest

import frappe
from oan_auth_service.api.utils import validate_request

from oan_a2c.a2c_marketplace.bank_profile import POSTAL_CODE_MESSAGE, WEBSITE_MESSAGE
from oan_a2c.a2c_marketplace.roles import BANK_APPLICANT_ROLE
from oan_a2c.api.auth import account_email, get_user_profile
from oan_a2c.api.v1.seller.onboarding import (
	PHONE_MISMATCH_MESSAGE,
	WORK_EMAIL_MISMATCH_MESSAGE,
	RegisterBankSchema,
	UpdateBankProfileSchema,
	register_bank,
)


def _payload(**overrides) -> dict:
	payload = {
		"bank_name": "Contact Test Bank",
		"bank_code": "0012345678",
		"entity_type": "Bank",
		"registered_street": "Bole Road 12",
		"registered_region": "Addis Ababa",
		"registered_country": "Ethiopia",
		"registered_postal_code": "1000",
		"registered_email": "admin@contactbank.com",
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


class TestPostalCodeAndWebsiteMessages(unittest.TestCase):
	def _assert_error(self, res, field, message):
		self.assertEqual(res.get("code"), "VALIDATION_ERROR", res)
		self.assertEqual(res["details"].get(field), message, res)

	def test_message_text(self):
		self.assertEqual(POSTAL_CODE_MESSAGE, f"Postal code must be 4{chr(0x2013)}6 digits.")

	def test_invalid_postal_code_gets_plain_message(self):
		# Too short, letters, too long, inner space, sign, non-ASCII digits, a number.
		for value in (
			"12",
			"12AB",
			"1234567",
			"12 34",
			"-1000",
			# Arabic-Indic 1234, built from code points to keep the source ASCII (RUF001).
			"".join(chr(code) for code in range(0x0661, 0x0665)),
			1000,
		):
			for call, kwargs in (
				(_register, _payload(registered_postal_code=value)),
				(_update, {"registered_postal_code": value}),
			):
				with self.subTest(value=value, endpoint=call.__name__):
					res = call(**kwargs)
					self._assert_error(res, "registered_postal_code", POSTAL_CODE_MESSAGE)
					self.assertNotIn("should match pattern", str(res))

	def test_blank_or_missing_postal_code_is_required(self):
		missing = _payload()
		del missing["registered_postal_code"]
		for call, kwargs in (
			(_register, missing),
			(_register, _payload(registered_postal_code=None)),
			(_register, _payload(registered_postal_code="   ")),
			(_update, {"registered_postal_code": ""}),
		):
			with self.subTest(endpoint=call.__name__, kwargs=kwargs.get("registered_postal_code", "missing")):
				self._assert_error(call(**kwargs), "registered_postal_code", "Postal code is required.")

	def test_valid_postal_code_is_trimmed_and_accepted(self):
		for value in ("1000", "123456", " 10000 "):
			with self.subTest(value=value):
				res = _register(**_payload(registered_postal_code=value))
				self.assertEqual(res.get("status"), "success", res)
				self.assertEqual(res["data"]["registered_postal_code"], value.strip())

		res = _update(registered_postal_code="2000")
		self.assertEqual(res.get("status"), "success", res)

	def test_postal_code_left_out_of_update_is_unchanged(self):
		res = _update()
		self.assertEqual(res.get("status"), "success", res)
		self.assertIsNone(res["data"]["registered_postal_code"])

	def test_invalid_website_gets_plain_message(self):
		for value in ("abc", "not a url", "http://"):
			for call, kwargs in (
				(_register, _payload(website=value)),
				(_update, {"website": value}),
			):
				with self.subTest(value=value, endpoint=call.__name__):
					self._assert_error(call(**kwargs), "website", WEBSITE_MESSAGE)

	def test_website_is_optional(self):
		for kwargs in (_payload(), _payload(website=""), _payload(website="https://www.example.com")):
			with self.subTest(website=kwargs.get("website")):
				self.assertEqual(_register(**kwargs).get("status"), "success")


def _random_phone() -> str:
	return f"+2519{random.randint(10000000, 99999999)}"


def _applicant(email: str | None, phone: str | None, *, synthetic: bool = False) -> str:
	"""A Bank Applicant. synthetic=True mimics oan_auth_service's create_account: the
	user is named by a synthetic id and the address it signed up with is in
	oan_login_email."""
	h = frappe.generate_hash(length=10)
	name = f"{h}@id.openagrinet.internal" if synthetic else (email or f"{h}@id.openagrinet.internal")
	frappe.get_doc(
		{
			"doctype": "User",
			"email": name,
			"oan_login_email": email if synthetic else None,
			"first_name": "Contact Tester",
			"mobile_no": phone,
			"send_welcome_email": 0,
			"roles": [{"role": BANK_APPLICANT_ROLE}],
		}
	).insert(ignore_permissions=True)
	return name


class TestRegisterBankContact(unittest.TestCase):
	"""register_bank against the caller's account email and phone."""

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def _register_as(self, user, **overrides):
		code = str(random.randrange(10**9, 10**10))  # A2C-597: TIN is 9-10 digits
		frappe.set_user(user)
		res = register_bank(**_payload(bank_code=code, **overrides))
		frappe.set_user("Administrator")
		return res, code

	def _bank(self, code):
		return frappe.db.get_value(
			"A2C Participating Bank",
			{"bank_code": code},
			["registered_email", "registered_phone"],
			as_dict=True,
		)

	def test_matching_values_register_the_bank(self):
		email = f"match-{frappe.generate_hash(length=6)}@ex.com"
		phone = _random_phone()
		user = _applicant(email, phone, synthetic=True)

		# Case and spaces in the email do not count as a difference.
		res, code = self._register_as(user, registered_email=f"  {email.upper()} ", registered_phone=phone)

		self.assertEqual(res.get("status"), "success", res)
		bank = self._bank(code)
		self.assertEqual(bank.registered_email, email)
		self.assertEqual(bank.registered_phone, phone)

	def test_different_email_is_refused(self):
		phone = _random_phone()
		user = _applicant(f"own-{frappe.generate_hash(length=6)}@ex.com", phone, synthetic=True)

		res, code = self._register_as(user, registered_email="other@ex.com", registered_phone=phone)

		self.assertEqual(res.get("code"), "VALIDATION_ERROR", res)
		self.assertEqual(res["details"], {"registered_email": WORK_EMAIL_MISMATCH_MESSAGE})
		self.assertEqual(frappe.response.get("http_status_code"), 400)
		self.assertIsNone(self._bank(code))

	def test_different_phone_is_refused(self):
		email = f"own-{frappe.generate_hash(length=6)}@ex.com"
		user = _applicant(email, _random_phone(), synthetic=True)

		res, code = self._register_as(user, registered_email=email, registered_phone=_random_phone())

		self.assertEqual(res.get("code"), "VALIDATION_ERROR", res)
		self.assertEqual(res["details"], {"registered_phone": PHONE_MISMATCH_MESSAGE})
		self.assertIsNone(self._bank(code))

	def test_both_different_are_both_reported(self):
		user = _applicant(f"own-{frappe.generate_hash(length=6)}@ex.com", _random_phone(), synthetic=True)

		res, _code = self._register_as(
			user, registered_email="other@ex.com", registered_phone=_random_phone()
		)

		self.assertEqual(
			res.get("details"),
			{"registered_email": WORK_EMAIL_MISMATCH_MESSAGE, "registered_phone": PHONE_MISMATCH_MESSAGE},
		)

	def test_account_named_by_its_email_is_checked_too(self):
		# Users created inside this app (team invites, older sign-ups) are named by their address.
		email = f"plain-{frappe.generate_hash(length=6)}@ex.com"
		user = _applicant(email, None)

		res, _code = self._register_as(user, registered_email="other@ex.com")
		self.assertEqual(res.get("details"), {"registered_email": WORK_EMAIL_MISMATCH_MESSAGE})

		res, code = self._register_as(user, registered_email=email)
		self.assertEqual(res.get("status"), "success", res)
		self.assertEqual(self._bank(code).registered_email, email)

	def test_value_the_account_lacks_is_taken_as_sent(self):
		# Signed up with a phone number only: there is no account email to compare with.
		phone = _random_phone()
		user = _applicant(None, phone)

		res, code = self._register_as(user, registered_email="work@ex.com", registered_phone=phone)

		self.assertEqual(res.get("status"), "success", res)
		self.assertEqual(self._bank(code).registered_email, "work@ex.com")

	def test_legacy_phone_that_is_not_e164_is_not_compared(self):
		# The submitted phone is always E.164, so a stored number that is not could
		# never match, not even the user's own: it is treated like a missing one.
		email = f"legacy-{frappe.generate_hash(length=6)}@ex.com"
		user = _applicant(email, None)
		frappe.db.set_value("User", user, "mobile_no", "12345")
		phone = _random_phone()

		res, code = self._register_as(user, registered_email=email, registered_phone=phone)

		self.assertEqual(res.get("status"), "success", res)
		self.assertEqual(self._bank(code).registered_phone, phone)


def _bank_doc(**overrides):
	values = {
		"doctype": "A2C Participating Bank",
		"bank_code": f"DK{frappe.generate_hash(length=8).upper()}",
		"bank_name": "Desk Test Bank",
		"entity_type": "Bank",
		"registered_city": "Test City",
		"registered_street": "Bole Road 12",
		"registered_region": "Addis Ababa",
		"registered_country": "Ethiopia",
		"registered_postal_code": "1000",
		"registered_email": "desk@ex.com",
		"registered_phone": _random_phone(),
		"status": "In Review",
	}
	values.update(overrides)
	return frappe.get_doc(values)


class TestBankDocTypeRules(unittest.TestCase):
	"""Desk saves go through A2C Participating Bank.validate() and BankProfileFields."""

	def tearDown(self):
		frappe.db.rollback()

	def _assert_refused(self, doc, message):
		with self.assertRaises(frappe.ValidationError) as ctx:
			doc.save(ignore_permissions=True)
		self.assertIn(message, str(ctx.exception))

	def test_insert_with_invalid_postal_code_or_website_is_refused(self):
		for field, value, message in (
			("registered_postal_code", "12AB", POSTAL_CODE_MESSAGE),
			("website", "abc", WEBSITE_MESSAGE),
		):
			with self.subTest(field=field):
				with self.assertRaises(frappe.ValidationError) as ctx:
					_bank_doc(**{field: value}).insert(ignore_permissions=True)
				# Keyed by field, so an API caller gets it under the right input.
				self.assertEqual(ctx.exception.details, {field: message})

	def test_edit_is_checked_and_saved_trimmed(self):
		doc = _bank_doc().insert(ignore_permissions=True)

		doc.registered_postal_code = "12"
		self._assert_refused(doc, POSTAL_CODE_MESSAGE)

		doc.reload()
		doc.website = "not a url"
		self._assert_refused(doc, WEBSITE_MESSAGE)

		doc.reload()
		doc.registered_postal_code = " 2000 "
		doc.website = " https://www.example.com "
		doc.save(ignore_permissions=True)
		saved = frappe.db.get_value(
			"A2C Participating Bank", doc.name, ["registered_postal_code", "website"], as_dict=True
		)
		self.assertEqual(saved.registered_postal_code, "2000")
		self.assertEqual(saved.website, "https://www.example.com")

	def test_stored_value_the_rules_refuse_does_not_block_an_unrelated_save(self):
		doc = _bank_doc().insert(ignore_permissions=True)
		# Saved before the rule existed.
		frappe.db.set_value("A2C Participating Bank", doc.name, "registered_postal_code", "12")

		doc.reload()
		doc.brand_name = "New Brand"
		doc.save(ignore_permissions=True)

		self.assertEqual(frappe.db.get_value("A2C Participating Bank", doc.name, "brand_name"), "New Brand")


class TestAccountContactHelpers(unittest.TestCase):
	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def test_synthetic_id_is_never_the_account_email(self):
		user = _applicant(None, _random_phone())
		self.assertIsNone(account_email(frappe.get_doc("User", user)))

	def test_profile_returns_the_sign_up_address(self):
		email = f"profile-{frappe.generate_hash(length=6)}@ex.com"
		phone = _random_phone()
		user = _applicant(email, phone, synthetic=True)

		frappe.set_user(user)
		info = get_user_profile()["data"]["personal_information"]

		self.assertEqual(info["email_address"], email)
		self.assertEqual(info["phone_number"], phone)
