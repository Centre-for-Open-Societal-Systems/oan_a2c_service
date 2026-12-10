"""A2C-569: PATCH /v1/me/profile -- a Bank Agent saving gender, phone and language.

A phone number already held by another account used to reach user.save() and fail
on User.mobile_no's unique index; on Postgres the response message was only "User".
"""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from oan_a2c.a2c_marketplace.roles import BANK_AGENT_ROLE, FARMER_ROLE
from oan_a2c.api.auth import get_user_profile, update_profile
from oan_a2c.tests.test_users_api import _without_gender_record

AGENT = "a2c569-agent@example.com"
OTHER = "a2c569-other@example.com"
OTHER_PHONE = "+251911569001"


def _make_user(email, role=None, mobile_no=None) -> str:
	"""Create a fresh user and return its name.

	Looked up by email, not by name: Frappe develop names User records with a hash,
	version-16 with the email.
	"""
	existing = frappe.db.get_value("User", {"email": email})
	if existing:
		frappe.delete_doc("User", existing, ignore_permissions=True, force=True)
	user = frappe.get_doc(
		{
			"doctype": "User",
			"email": email,
			"first_name": "A2C569",
			"send_welcome_email": 0,
			"enabled": 1,
			"mobile_no": mobile_no,
			"roles": [{"role": role}] if role else [],
		}
	)
	user.insert(ignore_permissions=True)
	return user.name


def _ensure_genders(*genders):
	# A fresh CI site has no Gender records ("Could not find Gender: Female").
	for gender in genders:
		if not frappe.db.exists("Gender", gender):
			frappe.get_doc({"doctype": "Gender", "gender": gender}).insert(ignore_permissions=True)


class TestUpdateProfile(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		_ensure_genders("Male", "Female", "Other")
		_make_user(OTHER, mobile_no=OTHER_PHONE)
		self.agent = _make_user(AGENT, role=BANK_AGENT_ROLE)
		frappe.set_user(self.agent)
		frappe.local.message_log = []
		frappe.response["http_status_code"] = None

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.response["http_status_code"] = None
		super().tearDown()

	def _patch(self, **payload):
		return update_profile(**payload)

	def _assert_field_error(self, res, field, message):
		self.assertEqual(frappe.response.get("http_status_code"), 400)
		self.assertEqual(res["status"], "error")
		self.assertEqual(res["code"], "VALIDATION_ERROR")
		self.assertIn(message, res["message"])
		self.assertEqual(res["details"], {field: res["message"]})

	def test_bank_agent_saves_gender_phone_and_language(self):
		res = self._patch(gender="Female", phone_number="+251911569002", language="Amharic")

		self.assertEqual(res["status"], "success", res)
		info = res["data"]["personal_information"]
		self.assertEqual(info["gender"], "Female")
		self.assertEqual(info["phone_number"], "+251911569002")
		# Stored as the Language code, returned as the name the dropdown uses (A2C-565).
		self.assertEqual(frappe.db.get_value("User", self.agent, "language"), "am")
		self.assertEqual(info["language"], "Amharic")

	def test_profile_returns_the_language_name_not_the_code(self):
		for code, name in (("en", "English"), ("sw", "Swahili"), ("am", "Amharic")):
			with self.subTest(code=code):
				frappe.db.set_value("User", self.agent, "language", code, update_modified=False)

				info = get_user_profile()["data"]["personal_information"]

				self.assertEqual(info["language"], name)

	def test_gender_missing_from_the_site_is_a_field_error(self):
		_without_gender_record(self, "Genderqueer")

		res = self._patch(gender="Genderqueer")

		self._assert_field_error(res, "gender", "Unsupported gender 'Genderqueer'")

	def test_phone_held_by_another_account_is_a_field_error(self):
		res = self._patch(gender="Male", phone_number=OTHER_PHONE, language="English")

		self._assert_field_error(res, "phone_number", "already used by another account")
		self.assertNotEqual(res["message"], "User")
		self.assertIsNone(frappe.db.get_value("User", self.agent, "mobile_no"))

	def test_same_number_with_spaces_is_caught_after_normalising(self):
		# validate_mobile normalises to E.164 first, so the duplicate check sees the stored form.
		res = self._patch(phone_number=OTHER_PHONE.replace("+251", "+251 "))

		self._assert_field_error(res, "phone_number", "already used by another account")

	def test_resending_own_number_still_saves(self):
		self.assertEqual(self._patch(phone_number="+251911569003")["status"], "success")

		res = self._patch(phone_number="+251911569003", gender="Other")

		self.assertEqual(res["status"], "success", res)
		self.assertEqual(res["data"]["personal_information"]["gender"], "Other")

	def test_invalid_phone_is_a_field_error(self):
		res = self._patch(phone_number="12345")

		self._assert_field_error(res, "phone_number", "valid mobile number")

	def test_unknown_language_is_a_field_error(self):
		res = self._patch(language="Klingon")

		self._assert_field_error(res, "language", "Unsupported language")

	# A2C-567: required ("*") fields sent empty.

	def _assert_required(self, res, details):
		self.assertEqual(frappe.response.get("http_status_code"), 400)
		self.assertEqual(res["status"], "error", res)
		self.assertEqual(res["code"], "VALIDATION_ERROR")
		self.assertEqual(res["details"], details)

	def test_empty_full_name_is_required(self):
		res = self._patch(full_name="")

		self._assert_required(res, {"full_name": "Full Name is required"})
		self.assertEqual(frappe.db.get_value("User", self.agent, "first_name"), "A2C569")

	def test_whitespace_only_full_name_is_required(self):
		res = self._patch(full_name="   ")

		self._assert_required(res, {"full_name": "Full Name is required"})
		self.assertEqual(frappe.db.get_value("User", self.agent, "first_name"), "A2C569")

	def test_full_name_left_out_still_saves(self):
		res = self._patch(gender="Female", phone_number="+251911569005", language="English")

		self.assertEqual(res["status"], "success", res)
		self.assertEqual(frappe.db.get_value("User", self.agent, "first_name"), "A2C569")

	def test_empty_gender_is_required(self):
		for gender in ("", "  "):
			with self.subTest(gender=gender):
				res = self._patch(gender=gender)

				self._assert_required(res, {"gender": "Gender is required"})

	def test_empty_phone_and_language_are_required_and_kept(self):
		self.assertEqual(self._patch(phone_number="+251911569006", language="Amharic")["status"], "success")

		res = self._patch(phone_number=" ", language="")

		self._assert_required(
			res, {"phone_number": "Phone Number is required", "language": "Language is required"}
		)
		self.assertEqual(frappe.db.get_value("User", self.agent, "mobile_no"), "+251911569006")
		self.assertEqual(frappe.db.get_value("User", self.agent, "language"), "am")

	def test_farmer_may_leave_phone_and_language_blank(self):
		# Farmer details come from the registry and may legitimately be blank.
		farmer = _make_user("a2c569-farmer@example.com", role=FARMER_ROLE, mobile_no="+251911569007")
		frappe.set_user(farmer)

		res = self._patch(phone_number="", language="")

		self.assertEqual(res["status"], "success", res)
		self.assertFalse(frappe.db.get_value("User", farmer, "mobile_no"))

	def test_unique_violation_at_save_is_a_field_error(self):
		# The race: the number is taken between the duplicate check and the save.
		exc = frappe.UniqueValidationError("User", self.agent, Exception("duplicate mobile_no"))
		with patch("frappe.core.doctype.user.user.User.save", side_effect=exc):
			res = self._patch(phone_number="+251911569004")

		self._assert_field_error(res, "phone_number", "already used by another account")
