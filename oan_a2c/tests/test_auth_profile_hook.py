import unittest

import frappe

from oan_a2c.a2c_marketplace.roles import FARMER_ROLE
from oan_a2c.api.auth import access_token_claims, on_user_profile
from oan_a2c.tests.request_context import RequestContextMixin


class TestUserProfileHook(RequestContextMixin, unittest.TestCase):
	"""`on_user_profile` feeds oan_auth_service's GET /api/v1/auth/me."""

	def _make_farmer_user(self):
		email = "profile_hook_farmer@oan.test"
		if frappe.db.exists("User", email):
			return frappe.get_doc("User", email)
		return frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "Hook",
				"last_name": "Farmer",
				"send_welcome_email": 0,
				"enabled": 1,
				"roles": [{"role": FARMER_ROLE}],
			}
		).insert(ignore_permissions=True)

	def tearDown(self):
		if frappe.db.exists("User", "profile_hook_farmer@oan.test"):
			frappe.delete_doc("User", "profile_hook_farmer@oan.test", ignore_permissions=True, force=True)
		super().tearDown()

	def test_farmer_profile_has_user_type_and_no_bank(self):
		user_doc = self._make_farmer_user()

		namespace, data = on_user_profile(user_doc, [FARMER_ROLE])

		self.assertEqual(namespace, "a2c")
		self.assertEqual(data["user_type"], "farmer")
		self.assertNotIn("bank_id", data)

	def test_hook_is_registered(self):
		self.assertIn("oan_a2c.api.auth.on_user_profile", frappe.get_hooks("on_user_profile"))

	def test_access_token_carries_user_type(self):
		import jwt

		from oan_a2c.tests.request_context import sign_access_token

		user_doc = self._make_farmer_user()
		token = sign_access_token(user_doc.name, [FARMER_ROLE])

		self.assertEqual(jwt.decode(token, options={"verify_signature": False})["user_type"], "farmer")
		self.assertEqual(access_token_claims(user_doc.name, [FARMER_ROLE]), {"user_type": "farmer"})
