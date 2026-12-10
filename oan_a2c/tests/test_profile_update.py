"""GET /v1/me/profile returns the language name the Settings & Profile dropdown uses (A2C-565).

The edit tests that used to live here (A2C-567, A2C-569) were removed with the edit
itself: My Profile is read-only for every user since A2C-598, see
test_bank_admin_profile.py.
"""

import frappe
from frappe.tests import IntegrationTestCase

from oan_a2c.a2c_marketplace.roles import BANK_AGENT_ROLE
from oan_a2c.api.auth import get_user_profile

AGENT = "a2c569-agent@example.com"


def _make_user(email, role) -> str:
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
			"roles": [{"role": role}],
		}
	)
	user.insert(ignore_permissions=True)
	return user.name


class TestProfileLanguage(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self.agent = _make_user(AGENT, role=BANK_AGENT_ROLE)
		frappe.set_user(self.agent)

	def tearDown(self):
		frappe.set_user("Administrator")
		super().tearDown()

	def test_profile_returns_the_language_name_not_the_code(self):
		for code, name in (("en", "English"), ("sw", "Swahili"), ("am", "Amharic")):
			with self.subTest(code=code):
				frappe.db.set_value("User", self.agent, "language", code, update_modified=False)

				info = get_user_profile()["data"]["personal_information"]

				self.assertEqual(info["language"], name)
