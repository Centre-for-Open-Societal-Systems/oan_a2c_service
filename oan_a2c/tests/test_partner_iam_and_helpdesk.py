import random
from contextlib import contextmanager

import frappe
from frappe.tests.utils import FrappeTestCase
from oan_auth_service.api.iam_users import LoginDenied

from oan_a2c.a2c_marketplace.roles import (
	ATI_HELPDESK_ROLE,
	BANK_AGENT_ROLE,
	BANK_HELPDESK_ROLE,
	DEVELOPMENT_AGENT_ROLE,
)
from oan_a2c.api.auth import on_delegated_login, on_user_profile
from oan_a2c.api.v1.leads import assign_lead, get_assignable_users, get_leads


@contextmanager
def as_user(user: str):
	prev = frappe.session.user
	frappe.set_user(user)
	try:
		yield
	finally:
		frappe.set_user(prev)


class TestPartnerIAMAndHelpdesk(FrappeTestCase):
	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")

		self.bank_a = self._ensure_bank("PARTNER-BANK-A", "Partner Bank A", "partner-a-001")
		self.bank_b = self._ensure_bank("PARTNER-BANK-B", "Partner Bank B", "partner-b-002")

		self.partner_user = self._ensure_user("partner_iam_test@iam.internal", BANK_HELPDESK_ROLE)
		self.bank_helpdesk = self._ensure_user("bank_helpdesk_test@example.com", BANK_HELPDESK_ROLE)
		self._bind_bank(self.bank_helpdesk, self.bank_a)

		self.ati_helpdesk = self._ensure_user("ati_helpdesk_test@example.com", ATI_HELPDESK_ROLE)

		self.bank_agent_a = self._ensure_user("bank_agent_a_test@example.com", BANK_AGENT_ROLE)
		self._bind_bank(self.bank_agent_a, self.bank_a)

		self.bank_agent_b = self._ensure_user("bank_agent_b_test@example.com", BANK_AGENT_ROLE)
		self._bind_bank(self.bank_agent_b, self.bank_b)

		self.dev_agent = self._ensure_user("dev_agent_helpdesk_test@example.com", DEVELOPMENT_AGENT_ROLE)

		suffix = random.randint(100000, 999999)
		self.lead_assigned_da = self._create_lead(f"+251911{suffix:06d}", assigned_to=self.dev_agent)
		self.lead_assigned_ba = self._create_lead(f"+251912{suffix:06d}", assigned_to=self.bank_agent_a)
		self.lead_unassigned = self._create_lead(f"+251913{suffix:06d}", assigned_to=None)

	def _ensure_bank(self, bank_code: str, bank_name: str, partner_id: str) -> str:
		existing = frappe.db.get_value("A2C Participating Bank", {"bank_code": bank_code}, "name")
		if existing:
			frappe.db.set_value("A2C Participating Bank", existing, "partner_id", partner_id)
			return existing
		doc = frappe.get_doc(
			{
				"doctype": "A2C Participating Bank",
				"bank_code": bank_code,
				"bank_name": bank_name,
				"partner_id": partner_id,
				"entity_type": "Commercial Bank",
				"status": "In Review",
				"registered_email": f"{bank_code.lower()}@example.com",
				"registered_phone": "+251911000000",
				"registered_region": "Addis Ababa",
				"registered_country": "Ethiopia",
			}
		).insert(ignore_permissions=True)
		return doc.name

	def _ensure_user(self, email: str, role: str) -> str:
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": email.split("@")[0],
					"send_welcome_email": 0,
					"enabled": 1,
					"roles": [{"role": role}],
				}
			).insert(ignore_permissions=True)
		else:
			user_doc = frappe.get_doc("User", email)
			if role not in [r.role for r in user_doc.roles]:
				user_doc.add_roles(role)
		return email

	def _bind_bank(self, user: str, bank_name: str):
		existing = frappe.get_all(
			"User Permission",
			filters={"user": user, "allow": "A2C Participating Bank"},
			fields=["name", "for_value"],
			ignore_permissions=True,
		)
		for row in existing:
			frappe.delete_doc("User Permission", row["name"], ignore_permissions=True)
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": user,
				"allow": "A2C Participating Bank",
				"for_value": bank_name,
				"apply_to_all_doctypes": 1,
			}
		).insert(ignore_permissions=True)

	def _create_lead(self, phone: str, assigned_to: str | None = None) -> str:
		doc = frappe.get_doc(
			{
				"doctype": "A2C Lead",
				"phone_number": phone,
				"first_name": "Lead",
				"last_name": phone[-4:],
				"assigned_to": assigned_to,
			}
		).insert(ignore_permissions=True)
		return doc.name

	def test_partner_login_binds_bank_by_partner_id(self):
		changed = on_delegated_login(
			user=self.partner_user,
			principal={"sub": "sub-1", "partner_id": "partner-a-001"},
			login_option="partner",
		)
		self.assertTrue(changed)
		bound = frappe.db.get_value(
			"User Permission",
			{"user": self.partner_user, "allow": "A2C Participating Bank"},
			"for_value",
		)
		self.assertEqual(bound, self.bank_a)

		# Idempotent on repeat login
		self.assertFalse(
			on_delegated_login(
				user=self.partner_user,
				principal={"sub": "sub-1", "partner_id": "partner-a-001"},
				login_option="partner",
			)
		)

		# Updates binding if partner_id changes
		self.assertTrue(
			on_delegated_login(
				user=self.partner_user,
				principal={"sub": "sub-1", "partner_id": "partner-b-002"},
				login_option="partner",
			)
		)
		bound = frappe.db.get_value(
			"User Permission",
			{"user": self.partner_user, "allow": "A2C Participating Bank"},
			"for_value",
		)
		self.assertEqual(bound, self.bank_b)

	def test_partner_login_rejects_missing_or_unknown_partner_id(self):
		with self.assertRaises(LoginDenied):
			on_delegated_login(
				user=self.partner_user,
				principal={"sub": "sub-1"},
				login_option="partner",
			)
		with self.assertRaises(LoginDenied):
			on_delegated_login(
				user=self.partner_user,
				principal={"sub": "sub-1", "partner_id": "does-not-exist"},
				login_option="partner",
			)
		# Non-partner login options are ignored
		self.assertFalse(
			on_delegated_login(
				user=self.partner_user,
				principal={"sub": "sub-1"},
				login_option="agent",
			)
		)

	def test_helpdesk_user_profile_types(self):
		key, profile = on_user_profile(frappe.get_doc("User", self.bank_helpdesk), [BANK_HELPDESK_ROLE])
		self.assertEqual(key, "a2c")
		self.assertIsInstance(profile["permissions"], list)
		self.assertNotIn("user_type", profile)
		self.assertEqual(profile["bank_id"], self.bank_a)

		key, profile = on_user_profile(frappe.get_doc("User", self.ati_helpdesk), [ATI_HELPDESK_ROLE])
		self.assertEqual(key, "a2c")
		self.assertIsInstance(profile["permissions"], list)
		self.assertNotIn("user_type", profile)
		self.assertNotIn("bank_id", profile)

	def test_agents_only_see_assigned_leads(self):
		with as_user(self.dev_agent):
			res = get_leads(page_length=100)
			ids = {row["name"] for row in res["data"]}
			self.assertIn(self.lead_assigned_da, ids)
			self.assertNotIn(self.lead_assigned_ba, ids)
			self.assertNotIn(self.lead_unassigned, ids)

		with as_user(self.bank_agent_a):
			res = get_leads(page_length=100)
			ids = {row["name"] for row in res["data"]}
			self.assertIn(self.lead_assigned_ba, ids)
			self.assertNotIn(self.lead_assigned_da, ids)
			self.assertNotIn(self.lead_unassigned, ids)

	def test_helpdesk_sees_all_leads_and_assignment_rules(self):
		with as_user(self.bank_helpdesk):
			res = get_leads(page_length=100)
			ids = {row["name"] for row in res["data"]}
			self.assertTrue({self.lead_assigned_da, self.lead_assigned_ba, self.lead_unassigned} <= ids)

			assignable = {u["email"] for u in get_assignable_users(page_length=100)["data"]}
			self.assertIn(self.dev_agent, assignable)
			self.assertIn(self.bank_agent_a, assignable)
			self.assertNotIn(self.bank_agent_b, assignable)

			# Bank Helpdesk can assign to same-bank Bank Agent and Development Agent
			assign_lead(lead_id=self.lead_unassigned, assigned_to=self.bank_agent_a)
			assign_lead(lead_id=self.lead_unassigned, assigned_to=self.dev_agent)
			# Cannot assign to another bank's Bank Agent
			res_err = assign_lead(lead_id=self.lead_unassigned, assigned_to=self.bank_agent_b)
			self.assertEqual(res_err["status"], "error")
			self.assertEqual(frappe.local.response.get("http_status_code"), 403)

		with as_user(self.ati_helpdesk):
			res = get_leads(page_length=100)
			ids = {row["name"] for row in res["data"]}
			self.assertTrue({self.lead_assigned_da, self.lead_assigned_ba, self.lead_unassigned} <= ids)

			assignable = {u["email"] for u in get_assignable_users(page_length=100)["data"]}
			self.assertIn(self.dev_agent, assignable)
			self.assertNotIn(self.bank_agent_a, assignable)

			# ATI Helpdesk can assign to Development Agent, not Bank Agent
			res_ok = assign_lead(lead_id=self.lead_unassigned, assigned_to=self.dev_agent)
			self.assertEqual(res_ok["status"], "success")
			res_err = assign_lead(lead_id=self.lead_unassigned, assigned_to=self.bank_agent_a)
			self.assertEqual(res_err["status"], "error")
			self.assertEqual(frappe.local.response.get("http_status_code"), 403)
