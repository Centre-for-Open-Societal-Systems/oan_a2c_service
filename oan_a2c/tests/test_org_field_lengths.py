"""A2C-595: length rules for the bank's organisation text fields.

Legal entity name (bank_name), entity type and street address: required, 2-140.
Brand name: optional, 2-140 when given. Website: optional, at most 140 plus the URL
check. Values are trimmed before they are checked and the trimmed value is saved.
"""

import random
import unittest

import frappe
from oan_auth_service.api.utils import validate_request

from oan_a2c.a2c_marketplace.roles import BANK_ADMIN_ROLE, BANK_APPLICANT_ROLE
from oan_a2c.api.v1.seller.onboarding import RegisterBankSchema, UpdateBankProfileSchema


def _website(length: int) -> str:
	"""A valid URL of exactly `length` characters."""
	prefix, suffix = "https://", ".com"
	return prefix + "a" * (length - len(prefix) - len(suffix)) + suffix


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


# (field, label, required, has_min)
TEXT_FIELDS = [
	("bank_name", "Legal entity name", True, True),
	("brand_name", "Brand name", False, True),
	("entity_type", "Entity type", True, True),
	("registered_street", "Street address", True, True),
	("website", "Website", False, False),
]


def _value(field: str, length: int) -> str:
	return _website(length) if field == "website" else "x" * length


class TestOrgFieldLengthSchemas(unittest.TestCase):
	"""Min, max, max+1 and whitespace-only for every field, on both endpoints."""

	def _assert_error(self, res, field, message_part):
		self.assertEqual(res.get("code"), "VALIDATION_ERROR", res)
		self.assertIn(field, res.get("details", {}), res)
		self.assertIn(message_part, res["details"][field])

	def test_register_accepts_min_and_max(self):
		for field, _label, _required, has_min in TEXT_FIELDS:
			lengths = [140] + ([2] if has_min else [])
			for length in lengths:
				with self.subTest(field=field, length=length):
					res = _register(**_register_payload(**{field: _value(field, length)}))
					self.assertEqual(res.get("status"), "success", res)
					self.assertEqual(len(res["data"][field]), length)

	def test_update_accepts_min_and_max(self):
		for field, _label, _required, has_min in TEXT_FIELDS:
			lengths = [140] + ([2] if has_min else [])
			for length in lengths:
				with self.subTest(field=field, length=length):
					res = _update(**{field: _value(field, length)})
					self.assertEqual(res.get("status"), "success", res)

	def test_max_plus_one_is_rejected(self):
		for field, label, _required, has_min in TEXT_FIELDS:
			expected = f"{label} must be 2-140 characters." if has_min else f"{label} must be at most 140"
			for call, kwargs in (
				(_register, _register_payload(**{field: _value(field, 141)})),
				(_update, {field: _value(field, 141)}),
			):
				with self.subTest(field=field, endpoint=call.__name__):
					self._assert_error(call(**kwargs), field, expected)

	def test_below_min_is_rejected(self):
		for field, label, _required, has_min in TEXT_FIELDS:
			if not has_min:
				continue
			for call, kwargs in (
				(_register, _register_payload(**{field: "A"})),
				(_update, {field: "A"}),
			):
				with self.subTest(field=field, endpoint=call.__name__):
					self._assert_error(call(**kwargs), field, f"{label} must be 2-140 characters.")

	def test_padding_does_not_count_towards_length(self):
		# " A " is 3 characters but 1 after trimming; a 140-character value with spaces
		# around it is 140 after trimming and saved without them.
		res = _update(bank_name=" A ")
		self._assert_error(res, "bank_name", "Legal entity name must be 2-140 characters.")

		res = _register(**_register_payload(registered_street="  " + "x" * 140 + "  "))
		self.assertEqual(res.get("status"), "success", res)
		self.assertEqual(res["data"]["registered_street"], "x" * 140)

	def test_whitespace_only_required_field_is_rejected(self):
		for field, label, required, _has_min in TEXT_FIELDS:
			if not required:
				continue
			for call, kwargs in (
				(_register, _register_payload(**{field: "   "})),
				(_update, {field: "   "}),
			):
				with self.subTest(field=field, endpoint=call.__name__):
					self._assert_error(call(**kwargs), field, f"{label} is required.")

	def test_missing_or_null_required_field_on_register_gets_own_message(self):
		# Not pydantic's "Field required" / "Input should be a valid string".
		for field, label, required, _has_min in TEXT_FIELDS:
			if not required:
				continue
			missing = _register_payload()
			del missing[field]
			for case, kwargs in (("missing", missing), ("null", _register_payload(**{field: None}))):
				with self.subTest(field=field, case=case):
					res = _register(**kwargs)
					self._assert_error(res, field, f"{label} is required.")
					self.assertEqual(res["details"][field], f"{label} is required.")

	def test_non_text_value_gets_own_message(self):
		for field, label, _required, _has_min in TEXT_FIELDS:
			for call, kwargs in (
				(_register, _register_payload(**{field: 12345})),
				(_update, {field: 12345}),
			):
				with self.subTest(field=field, endpoint=call.__name__):
					res = call(**kwargs)
					self._assert_error(res, field, f"{label} must be text.")

	def test_null_on_update_means_unchanged(self):
		res = _update(bank_name=None, entity_type=None, registered_street=None)
		self.assertEqual(res.get("status"), "success", res)

	def test_whitespace_only_optional_field_is_empty(self):
		for field in ("brand_name", "website"):
			with self.subTest(field=field):
				res = _register(**_register_payload(**{field: "   "}))
				self.assertEqual(res.get("status"), "success", res)
				self.assertEqual(res["data"][field], "")

	def test_optional_fields_can_be_left_out(self):
		res = _register(**_register_payload())
		self.assertEqual(res.get("status"), "success", res)
		self.assertIsNone(res["data"]["brand_name"])
		self.assertIsNone(res["data"]["website"])

	def test_update_leaves_unsent_fields_unchanged(self):
		res = _update()
		self.assertEqual(res.get("status"), "success", res)
		for field, *_ in TEXT_FIELDS:
			self.assertIsNone(res["data"][field])

	def test_website_format_is_still_checked(self):
		res = _register(**_register_payload(website="not a url"))
		self._assert_error(res, "website", "Enter a valid website, e.g. https://www.example.com.")


def _user(email, role):
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": "Org Tester", "roles": [{"role": role}]}
		).insert(ignore_permissions=True)
	return email


class TestOrgFieldLengthEndpoints(unittest.TestCase):
	"""The real endpoints: brand name is saved at registration, limits hold end to end."""

	def tearDown(self):
		frappe.set_user("Administrator")

	def _register_bank(self, h, **overrides):
		from oan_a2c.api.v1.seller.onboarding import register_bank

		applicant = _user(f"orgapplicant-{h}@ex.com", BANK_APPLICANT_ROLE)
		frappe.set_user(applicant)
		self.tin = str(random.randrange(10**9, 10**10))
		res = register_bank(
			**_register_payload(
				bank_code=self.tin,
				# A2C-596: the work email must be the account's own.
				registered_email=applicant,
				**overrides,
			)
		)
		return res, applicant

	def test_register_saves_trimmed_brand_name(self):
		h = frappe.generate_hash(length=6)
		res, _applicant = self._register_bank(h, brand_name="  Test Brand  ")
		self.assertEqual(res.get("status"), "success", res)
		bank_id = res["data"]["bank_id"]
		self.assertEqual(frappe.db.get_value("A2C Participating Bank", bank_id, "brand_name"), "Test Brand")

	def test_register_succeeds_without_brand_name_and_website(self):
		h = frappe.generate_hash(length=6)
		res, _applicant = self._register_bank(h)
		self.assertEqual(res.get("status"), "success", res)

	def test_register_rejects_141_character_street(self):
		h = frappe.generate_hash(length=6)
		res, _applicant = self._register_bank(h, registered_street="x" * 141)
		self.assertEqual(res.get("code"), "VALIDATION_ERROR", res)
		self.assertIn("registered_street", res["details"])
		self.assertFalse(frappe.db.exists("A2C Participating Bank", {"bank_code": self.tin}))

	def test_profile_update_limits_and_saves(self):
		from oan_a2c.api.v1.seller.onboarding import get_bank_profile, update_bank_profile

		h = frappe.generate_hash(length=6)
		res, admin = self._register_bank(h, brand_name="Brand One")
		self.assertEqual(res.get("status"), "success", res)
		bank_id = res["data"]["bank_id"]
		self.assertIn(BANK_ADMIN_ROLE, frappe.get_roles(admin))

		# The registered brand name is what the Organization Management tab reads.
		self.assertEqual(get_bank_profile()["data"]["brand_name"], "Brand One")

		res = update_bank_profile(bank_name="A")
		self.assertEqual(res.get("code"), "VALIDATION_ERROR", res)
		self.assertIn("bank_name", res["details"])
		self.assertEqual(frappe.db.get_value("A2C Participating Bank", bank_id, "bank_name"), "Test Bank")

		res = update_bank_profile(registered_street="x" * 141)
		self.assertEqual(res.get("code"), "VALIDATION_ERROR", res)
		self.assertIn("registered_street", res["details"])

		res = update_bank_profile(
			registered_street="y" * 140,
			website=_website(140),
			entity_type=" Microfinance Institution ",
			brand_name="",
		)
		self.assertEqual(res.get("status"), "success", res)
		saved = frappe.db.get_value(
			"A2C Participating Bank",
			bank_id,
			["registered_street", "website", "entity_type", "brand_name"],
			as_dict=True,
		)
		self.assertEqual(saved.registered_street, "y" * 140)
		self.assertEqual(saved.website, _website(140))
		self.assertEqual(saved.entity_type, "Microfinance Institution")
		self.assertFalse(saved.brand_name)
