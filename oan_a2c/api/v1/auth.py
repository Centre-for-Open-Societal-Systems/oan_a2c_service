import frappe

from oan_a2c.api.auth import user_by_email


def create_user_account(
	email: str,
	full_name: str,
	password: str,
	phone_number: str,
	role: str | None = None,
	must_change_password: bool = False,
	gender: str | None = None,
	language: str | None = None,
):
	"""Create a User with a password.

	`must_change_password` marks the password as admin-issued and temporary: the
	account authenticates but cannot open a session until the user rotates it
	through oan_auth_service's POST /api/v1/auth/password/initial.

	`gender` and `language` must already be valid Gender and Language names (a
	Language code, see oan_a2c.api.auth._resolve_language).

	Returns None, without creating anything, when the phone number belongs to
	another account.

	An account that already has this address is returned unchanged, including one
	oan_auth_service created (named `<hash>@id.openagrinet.internal`, address in
	`oan_login_email`). A new account is named by the address and has it in
	`oan_login_email` too, where oan_auth_service's login looks first.
	"""
	email = email.strip().lower()
	existing = user_by_email(email)
	if existing:
		return frappe.get_doc("User", existing)

	phone_number = (phone_number or "").strip()
	if phone_number and frappe.db.exists("User", {"mobile_no": phone_number}):
		return None

	first_name, _sep, last_name = full_name.strip().partition(" ")

	user_data = {
		"doctype": "User",
		"email": email,
		"oan_login_email": email,
		"first_name": first_name,
		"last_name": last_name,
		"mobile_no": phone_number or None,
		"send_welcome_email": 0,
		"new_password": password,
		"oan_must_change_password": 1 if must_change_password else 0,
	}
	if gender:
		user_data["gender"] = gender
	if language:
		user_data["language"] = language
	if role:
		user_data["roles"] = [{"role": role}]

	user = frappe.get_doc(user_data)

	log_count = len(frappe.local.message_log) if getattr(frappe.local, "message_log", None) else 0
	try:
		user.insert(ignore_permissions=True)
	except (frappe.UniqueValidationError, frappe.DuplicateEntryError):
		frappe.db.rollback()
		if hasattr(frappe.local, "message_log"):
			frappe.local.message_log = frappe.local.message_log[:log_count]
		return None

	return user
