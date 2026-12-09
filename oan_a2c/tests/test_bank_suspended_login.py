# Copyright (c) 2026, OpenAgriNet and Contributors
# See license.txt

"""A2C-573: the staff of a Suspended bank get USER_NOT_ACTIVE at login, once the password is right.

Suspending a bank disables its users (A2CParticipatingBank.set_users_enabled), and
oan_auth_service's login answers a disabled account with the right password with
403 USER_NOT_ACTIVE (oan_auth_service#47). A wrong password stays the plain 401.
"""

import json
import unittest

import frappe
import frappe.api
from oan_auth_service.api.router import ensure_routes_registered
from oan_auth_service.tests.test_router import make_test_request
from oan_auth_service.tests.utils import cleanup_user, clear_rate_limits, configured_keys, make_user

from oan_a2c.a2c_marketplace.roles import BANK_ADMIN_ROLE, BANK_AGENT_ROLE

PASSWORD = "Original1!"
WRONG_PASSWORD = "Not-the-password-1"


def _login(usr: str, pwd: str) -> tuple[int, dict]:
	req = make_test_request("/api/v1/auth/login", method="POST", data={"usr": usr, "pwd": pwd})
	res = frappe.api.handle(req)
	return res.status_code, json.loads(res.get_data(as_text=True))


class TestBankSuspendedLogin(unittest.TestCase):
	"""Goes through oan_auth_service's login endpoint. It rolls back on errors, so fixtures are committed."""

	def setUp(self):
		frappe.set_user("Administrator")
		ensure_routes_registered()
		clear_rate_limits()
		self.addCleanup(clear_rate_limits)
		self.banks: list[str] = []
		self.users: list[str] = []

	def tearDown(self):
		frappe.set_user("Administrator")
		for user in self.users:
			frappe.db.delete("User Permission", {"user": user})
			cleanup_user(user)
		for bank in self.banks:
			frappe.db.delete("A2C Loan Status Stage", {"bank": bank})
			frappe.delete_doc("A2C Participating Bank", bank, force=True, ignore_permissions=True)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit

	def _bank(self):
		suffix = frappe.generate_hash(length=6)
		bank = frappe.get_doc(
			{
				"doctype": "A2C Participating Bank",
				"registered_city": "Test City",
				"kyc_document": "/private/files/test_kyc.pdf",
				"gro_name": "Test GRO",
				"ops_name": "Test Ops",
				"bank_name": f"A2C-573 Bank {suffix}",
				"bank_code": f"TEST_573_{suffix}",
				"status": "Active",
				"entity_type": "Commercial Bank",
				"registered_email": f"a2c573_{suffix}@test.com",
				"registered_phone": "+251911000573",
				"registered_region": "Addis Ababa",
				"registered_country": "Ethiopia",
			}
		).insert(ignore_permissions=True)
		self.banks.append(bank.name)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		return bank

	def _staff(self, bank, role: str = BANK_AGENT_ROLE) -> str:
		user = make_user(f"a2c573_{frappe.generate_hash(length=8)}@example.com", PASSWORD, roles=[role])
		self.users.append(user)
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": user,
				"allow": "A2C Participating Bank",
				"for_value": bank.name,
				"is_default": 1,
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		# Creating a user leaves notices in the message log, which the error envelope would
		# join into the next response's message.
		frappe.clear_messages()
		return user

	def _set_status(self, bank, status: str):
		# Through the controller, as the admin API does: it disables or re-enables the bank's users.
		bank.reload()
		bank.status = status
		bank.save(ignore_permissions=True)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		frappe.clear_messages()

	def _assert_user_not_active(self, status: int, body: dict):
		self.assertEqual(status, 403, msg=body)
		self.assertEqual(body["code"], "USER_NOT_ACTIVE")
		self.assertEqual(body["message"], "User is not in active status.")
		self.assertNotIn("access_token", json.dumps(body))
		self.assertNotIn("refresh_token", json.dumps(body))

	def test_agent_of_suspended_bank_with_correct_password_gets_user_not_active(self):
		bank = self._bank()
		agent = self._staff(bank)
		self._set_status(bank, "Suspended")

		with configured_keys():
			status, body = _login(agent, PASSWORD)

		self._assert_user_not_active(status, body)

	def test_bank_admin_of_suspended_bank_gets_user_not_active(self):
		bank = self._bank()
		admin = self._staff(bank, role=BANK_ADMIN_ROLE)
		self._set_status(bank, "Suspended")

		with configured_keys():
			status, body = _login(admin, PASSWORD)

		self._assert_user_not_active(status, body)

	def test_wrong_password_still_gets_the_generic_failure(self):
		"""Otherwise USER_NOT_ACTIVE would tell an anonymous caller which accounts exist."""
		bank = self._bank()
		agent = self._staff(bank)
		self._set_status(bank, "Suspended")

		with configured_keys():
			status, body = _login(agent, WRONG_PASSWORD)

		self.assertEqual(status, 401, msg=body)
		self.assertEqual(body["code"], "AUTHENTICATION_ERROR")

	def test_agent_signs_in_again_once_the_bank_is_reactivated(self):
		bank = self._bank()
		agent = self._staff(bank)
		self._set_status(bank, "Suspended")
		self._set_status(bank, "Active")

		with configured_keys():
			status, body = _login(agent, PASSWORD)

		self.assertEqual(status, 200, msg=body)
		self.assertIn("access_token", body["data"])
