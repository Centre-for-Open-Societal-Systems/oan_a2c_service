import unittest

import frappe

from oan_a2c.a2c_marketplace.roles import FARMER_ROLE
from oan_a2c.api.auth import on_user_profile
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

	def test_farmer_profile_has_permissions_and_no_bank_or_user_type(self):
		user_doc = self._make_farmer_user()

		namespace, data = on_user_profile(user_doc, [FARMER_ROLE])

		self.assertEqual(namespace, "a2c")
		self.assertIsInstance(data["permissions"], list)
		self.assertNotIn("user_type", data)
		self.assertNotIn("bank_id", data)

	def test_hook_is_registered(self):
		self.assertIn("oan_a2c.api.auth.on_user_profile", frappe.get_hooks("on_user_profile"))
