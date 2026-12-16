import frappe


def execute():
	"""Withdraw the Active loan products of banks that are already Suspended (A2C-576).

	Since A2C-576, a bank's move to Suspended sends its Active products back to Pending
	Approval, so re-activating the bank does not bring them back. That runs only on the
	status change: a bank suspended before the fix was deployed still has Active
	products, and they reappear in the catalog as soon as it is set back to Active.
	This applies the same step to those banks once.
	"""
	# bank-scope-exempt: one-time data patch over every bank, run by migrate
	suspended = frappe.get_all("A2C Participating Bank", filters={"status": "Suspended"}, pluck="name")
	for name in suspended:
		frappe.get_doc("A2C Participating Bank", name).withdraw_active_products()
