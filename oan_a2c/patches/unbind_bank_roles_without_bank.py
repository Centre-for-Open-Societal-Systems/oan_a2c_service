import frappe

from oan_a2c.a2c_marketplace.roles import (
	BANK_ADMIN_ROLE,
	BANK_AGENT_ROLE,
	BANK_APPLICANT_ROLE,
	BANK_HELPDESK_ROLE,
)
from oan_a2c.setup.roles import setup_roles


def execute():
	"""Take the bank roles from users with no bank binding.

	A user with no User Permission on a bank is not narrowed to one, so a bank role with no
	binding would see every bank. The binding is now the only thing that makes someone a
	bank user (no hook fails them closed), so a bank role without one is removed. A Bank
	Admin keeps the right to register their bank as a Bank Applicant, which grants Bank
	Admin again with the binding.
	"""
	setup_roles()

	bound = set(frappe.get_all("User Permission", filters={"allow": "A2C Participating Bank"}, pluck="user"))
	for role in (BANK_ADMIN_ROLE, BANK_AGENT_ROLE, BANK_HELPDESK_ROLE):
		holders = frappe.get_all("Has Role", filters={"role": role, "parenttype": "User"}, pluck="parent")
		for name in set(holders) - bound:
			user = frappe.get_doc("User", name)
			user.roles = [r for r in user.roles if r.role != role]
			if role == BANK_ADMIN_ROLE:
				user.append_roles(BANK_APPLICANT_ROLE)
			user.save(ignore_permissions=True)
			frappe.logger("bank_scope").warning(f"Removed {role} from {name}: no bank binding.")
