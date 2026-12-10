import frappe

from oan_a2c.a2c_marketplace.roles import BANK_ADMIN_ROLE, BANK_APPLICANT_ROLE
from oan_a2c.setup.roles import setup_roles


def execute():
	"""Turn Bank Admins with no bank binding back into Bank Applicants.

	Bank scope now comes from the binding alone, and a user with none is not narrowed to
	a bank. Bank Admin used to be granted at sign-up, before register_bank created the
	binding, so these accounts would otherwise see every bank. They keep only the right
	to register their bank, which grants Bank Admin again with the binding.
	"""
	setup_roles()

	bound = set(frappe.get_all("User Permission", filters={"allow": "A2C Participating Bank"}, pluck="user"))
	admins = frappe.get_all(
		"Has Role", filters={"role": BANK_ADMIN_ROLE, "parenttype": "User"}, pluck="parent"
	)
	for name in set(admins) - bound:
		user = frappe.get_doc("User", name)
		user.roles = [r for r in user.roles if r.role != BANK_ADMIN_ROLE]
		user.append_roles(BANK_APPLICANT_ROLE)
		user.save(ignore_permissions=True)
