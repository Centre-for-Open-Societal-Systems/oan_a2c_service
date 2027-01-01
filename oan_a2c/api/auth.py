import frappe
from frappe import _
from oan_auth_service.api import operational_log as oplog
from oan_auth_service.api.iam_users import LoginDenied
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import (
	api_doc,
	handle_api_errors,
	rate_limit_per_user,
	success_response,
	validate_password_complexity,
	validate_request,
)
from pydantic import BaseModel, Field, field_validator

from oan_a2c.a2c_marketplace.farmer_identity import ensure_profile, get_own_fayda_id
from oan_a2c.a2c_marketplace.permissions import (
	a2c_doctypes,
	get_user_bank,
	get_user_farmer_profile,
	holds,
	is_bank_enabled,
	permission_actions,
	role_grants,
)
from oan_a2c.api.utils import FieldValidationError, PersonName

me_route = prefixed("/api/v1/me")


class ChangePasswordSchema(BaseModel):
	current_password: str = Field(..., min_length=1)
	new_password: str = Field(..., min_length=8, max_length=64)

	@field_validator("new_password")
	@classmethod
	def validate_new_password(cls, v: str) -> str:
		return validate_password_complexity(v)


def _get_user_bank_context(user_id: str) -> dict[str, str | None]:
	"""Resolve bank binding and human-readable bank context for auth payloads."""
	bank_ref = frappe.db.get_value(
		"User Permission", {"user": user_id, "allow": "A2C Participating Bank"}, "for_value"
	)
	if not bank_ref:
		if holds(user_id, "A2C Participating Bank", "read"):
			frappe.logger().warning(f"User {user_id} has bank role but no bank binding.")
		return {
			"bank": None,
			"bank_id": None,
			"bank_code": None,
			"bank_name": None,
			"bank_status": None,
		}

	# for_value should be the bank docname; fallback to bank_code for legacy mappings.
	bank_row = frappe.db.get_value(
		"A2C Participating Bank", bank_ref, ["name", "bank_code", "bank_name", "status"], as_dict=True
	) or frappe.db.get_value(
		"A2C Participating Bank",
		{"bank_code": bank_ref},
		["name", "bank_code", "bank_name", "status"],
		as_dict=True,
	)

	if not bank_row:
		frappe.logger().warning(f"User {user_id} bank binding points to missing bank reference: {bank_ref}.")
		return {
			"bank": bank_ref,
			"bank_id": None,
			"bank_code": bank_ref,
			"bank_name": bank_ref,
			"bank_status": None,
		}

	return {
		"bank": bank_row.bank_name,
		"bank_id": bank_row.name,
		"bank_code": bank_row.bank_code,
		"bank_name": bank_row.bank_name,
		"bank_status": bank_row.status,
	}


def _user_permissions(user: str) -> list[str]:
	"""Sorted "<DocType>:<action>" strings the user holds on this app's DocTypes via DocPerm."""
	return [
		f"{dt}:{action}"
		for dt in a2c_doctypes()
		for action in permission_actions(dt)
		if frappe.has_permission(dt, ptype=action, user=user)  # nosemgrep
	]


def on_user_profile(user_doc, roles: list[str]) -> tuple[str, dict]:
	"""`on_user_profile` hook for oan_auth_service's `GET /api/v1/auth/me`.

	Adds the a2c-specific identity fields (DocPerm permissions, the Fayda ID of the profile the
	user holds a User Permission on, and bank binding) under `data.profiles.a2c`.
	"""
	data = {"permissions": _user_permissions(user_doc.name)}
	if get_user_farmer_profile(user_doc.name):
		# A2C-563: the client pre-fills this (read-only) on Apply for Loan.
		data["fayda_id"] = get_own_fayda_id(user_doc.name)
	if get_user_bank(user_doc.name):
		data.update(_get_user_bank_context(user_doc.name))
	return "a2c", data


class _RegisteredNameSchema(BaseModel):
	full_name: PersonName


def on_user_registered(user_doc, role=None, roles=None, **kwargs) -> None:
	"""`on_user_registered` hook for oan_auth_service's POST /api/v1/auth/register.

	Applies the A2C person-name rule (A2C-566) to self-registration, which oan_auth_service
	owns and checks only for length. Accounts without an A2C role (other apps on the same
	site) are left alone.

	Raises pydantic's ValidationError on purpose: oan_auth_service rolls the new User back
	and answers 400 with ``details: {"full_name": <message>}``, the shape and text the
	profile and invite endpoints return for the same name.
	"""
	if not frozenset(role_grants()).intersection(roles or ([role] if role else [])):
		return
	# create_account splits the name at its first space into first and last name.
	full_name = " ".join(part for part in (user_doc.first_name, user_doc.last_name) if part)
	_RegisteredNameSchema(full_name=full_name)


def refuse_disabled_bank() -> None:
	"""`auth_hooks`: the staff of a bank not enabled for A2C cannot use it at all."""
	user = frappe.session.user
	if user in ("Guest", "Administrator") or "logout" in frappe.request.path:
		return
	bank = get_user_bank(user)
	if bank and not is_bank_enabled(bank):
		frappe.throw(_("Your bank is not enabled for A2C."), frappe.PermissionError)


# The login option (`OAN IAM Service.key`) farmers sign in with: the national ID (eSignet).
FARMER_LOGIN_OPTION = "beneficiary"


def on_delegated_login(user: str, principal: dict, login_option: str) -> bool:
	"""`oan_auth_on_delegated_login` hook: bind the login, then hand the user the leads held for them."""
	from oan_a2c.api.v1.leads import apply_pending_assignments

	changed = _bind_delegated_login(user, principal, login_option)
	if login_option != FARMER_LOGIN_OPTION:
		# A held lead never blocks a sign-in; it is tried again at the next one.
		try:
			# Reported as a change, or the sign-in's GET request rolls the hand-over back.
			changed = apply_pending_assignments(user) or changed
		except Exception:
			frappe.log_error(frappe.get_traceback(), f"Pending lead assignments for {user}")
	return changed


def _bind_delegated_login(user: str, principal: dict, login_option: str) -> bool:
	"""Bind a delegated login to what scopes it.

	A farmer (the `beneficiary` option) gets their profile, and so their User Permission.
	A partner-realm user is bound to their bank via `partner_id`, as follows.

	Users from the Keycloak `partner` realm have no pre-existing account in A2C. Once
	`oan_auth_service` provisions the local user, this hook resolves the matching
	`A2C Participating Bank` by `partner_id` (1-to-1) and ensures a `User Permission`
	binding the user to that bank. Raises `LoginDenied` (403) if `partner_id` is
	missing or does not match any participating bank.
	"""
	if login_option == FARMER_LOGIN_OPTION:
		# Everyone who signs in with a national ID is a farmer. The profile gives them the User
		# Permission that scopes them, so it exists before their first request; a failure here
		# refuses the login instead of letting a farmer in unscoped.
		ensure_profile(user)
		return False

	if login_option != "partner":
		return False

	raw_partner_id = principal.get("partner_id")
	partner_id = raw_partner_id.strip() if isinstance(raw_partner_id, str) else ""
	if not partner_id:
		raise LoginDenied("Missing partner_id claim")

	# A bank approved in the registry may not be in A2C yet: fetch it before refusing the login.
	from oan_a2c.a2c_marketplace.bank_registry_sync import ensure_bank

	bank_name = ensure_bank(partner_id)
	if not bank_name:
		raise LoginDenied(f"No participating bank found for partner_id '{partner_id}'")

	existing = frappe.get_all(
		"User Permission",
		filters={"user": user, "allow": "A2C Participating Bank"},
		fields=["name", "for_value"],
		ignore_permissions=True,
	)
	if len(existing) == 1 and existing[0]["for_value"] == bank_name:
		return False

	for row in existing:
		if row["for_value"] != bank_name:
			frappe.delete_doc("User Permission", row["name"], ignore_permissions=True)

	if not any(row["for_value"] == bank_name for row in existing):
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": user,
				"allow": "A2C Participating Bank",
				"for_value": bank_name,
				"apply_to_all_doctypes": 1,
			}
		).insert(ignore_permissions=True)

	return True


# oan_auth_service names the accounts it creates `<hash>@id.openagrinet.internal`
# and keeps the address the user typed in `User.oan_login_email` (create_account).
# Accounts it creates for an IAM sign-in are `<hash>@iam.internal`.
_SYNTHETIC_USER_DOMAINS = ("@id.openagrinet.internal", "@iam.internal")


def account_email(user_doc) -> str | None:
	"""The email address the user gave for their account, or None when they gave none.

	For an account created by oan_auth_service, `User.email` is the synthetic id, not
	an address anyone can write to; the real one is `oan_login_email`. Accounts created
	inside this app (create_user_account) are named by their real address.
	"""
	email = (user_doc.get("oan_login_email") or user_doc.get("email") or "").strip().lower()
	if not email or email.endswith(_SYNTHETIC_USER_DOMAINS):
		return None
	return email


def resolve_user_emails(user_ids: list[str | None]) -> dict[str, str]:
	"""Map synthetic User docnames (see `_SYNTHETIC_USER_DOMAINS`) to their login email or full_name."""
	synthetic_ids = [u for u in set(user_ids) if u and u.strip().lower().endswith(_SYNTHETIC_USER_DOMAINS)]
	if not synthetic_ids:
		return {}
	rows = frappe.get_all(
		"User",
		filters={"name": ["in", synthetic_ids]},
		fields=["name", "email", "oan_login_email", "full_name"],
		ignore_permissions=True,
	)
	mapping: dict[str, str] = {}
	for row in rows:
		label = account_email(row) or (row.get("full_name") or "").strip()
		if label:
			mapping[row["name"]] = label
	return mapping


def user_display_email(user_id: str | None) -> str | None:
	"""Return the login email for synthetic users (falling back to full_name), or `user_id` as-is."""
	if not user_id:
		return None
	if not user_id.strip().lower().endswith(_SYNTHETIC_USER_DOMAINS):
		return user_id
	return resolve_user_emails([user_id]).get(user_id)


def user_by_email(email: str | None) -> str | None:
	"""The name of the User whose email is `email`, or None.

	Checks the docname first (accounts created inside this app are named by their
	address), then `oan_login_email`, where oan_auth_service keeps the real address of
	the accounts it names `<hash>@id.openagrinet.internal`. Both are unique, so at most
	one user matches each.
	"""
	email = (email or "").strip().lower()
	if not email:
		return None
	return frappe.db.exists("User", email) or frappe.db.get_value("User", {"oan_login_email": email}, "name")


def _clean_email(value: str | None) -> str | None:
	"""Return a lowercased real email address, or None when blank or synthetic."""
	email = (value or "").strip().lower()
	if not email or email.endswith(_SYNTHETIC_USER_DOMAINS):
		return None
	return email


def _registry_identity(user) -> tuple[str, str] | None:
	"""Return `(source, id)` when `user`'s identity comes from a registry, else None.

	Decided from identity bindings and registry IDs, never role names.
	"""
	username = (getattr(user, "username", None) or "").strip().upper()
	da_id = (getattr(user, "da_registry_id", None) or "").strip().upper()
	if get_user_bank(user.name) and username.startswith("PS-"):
		return "staff", username
	if da_id or username.startswith("DA-"):
		return "da", da_id or username
	farmer_profile = get_user_farmer_profile(user.name)
	if farmer_profile:
		return "farmer", farmer_profile
	return None


def _registry_personal_info(user, source: str, registry_id: str) -> dict | None:
	"""Read personal fields strictly from the user's registry record.

	Returns None when the lookup fails or no record is found (after logging via oplog)
	so the caller can fall back to the local Frappe User record. When the registry answers
	successfully, returns all fields as-is with no per-field Frappe fallback.
	"""
	try:
		if source == "farmer":
			fp = frappe.db.get_value(
				"A2C Farmer Profile",
				registry_id,
				["first_name", "last_name", "email", "gender", "phone_number", "language"],
				as_dict=True,
			)
			if not fp:
				raise LookupError(f"Farmer profile '{registry_id}' not found")
			full_name = (
				" ".join(
					str(fp.get(k) or "").strip()
					for k in ("first_name", "last_name")
					if str(fp.get(k) or "").strip()
				)
				or None
			)
			return {
				"full_name": full_name,
				"email_address": _clean_email(fp.get("email")),
				"gender": str(fp.get("gender") or "").strip() or None,
				"phone_number": str(fp.get("phone_number") or "").strip() or None,
				"language": _language_display_name(fp.get("language")),
			}

		from oan_a2c.a2c_marketplace.registry_agents import registry_profile

		record = registry_profile(user.name, source=source, registry_id=registry_id)
		return {
			"full_name": record.get("full_name"),
			"email_address": _clean_email(record.get("email")),
			"gender": record.get("gender"),
			"phone_number": record.get("phone_number"),
			"language": _language_display_name(record.get("language")),
		}
	except Exception:
		# The profile still opens when the registry is down, unconfigured, or has no record.
		frappe.clear_last_message()
		oplog.log_error(f"Profile: {source} registry lookup failed", defer_insert=True)
		return None


@me_route("/profile", methods=("GET",), summary="Get user profile", tier="authenticated-core")
@handle_api_errors
@api_doc(summary="Get the current user's full profile", tags=["Identity & Access"])
def get_user_profile():
	"""
	Returns detailed profile information for the profile screen,
	keeping the main get_me endpoint lightweight.
	"""
	if frappe.session.user == "Guest":
		frappe.throw(_("Not permitted"), frappe.AuthenticationError)

	user = frappe.get_doc("User", frappe.session.user)
	roles = [d.role for d in user.roles]

	bank_context = {
		"bank_name": None,
	}
	if get_user_bank(frappe.session.user):
		bank_context = _get_user_bank_context(frappe.session.user)

	a2c_roles = [r.removeprefix("A2C ") for r in roles if r.startswith("A2C ")]
	user_role_label = (a2c_roles or roles or ["User"])[0]
	organization = bank_context.get("bank_name") or "OpenAgriNet"
	# Never the account's docname: for oan_auth_service accounts that is the synthetic
	# `<hash>@id.openagrinet.internal` id, which the UI showed as the email (A2C-598).
	employee_id = getattr(user, "employee_id", None) or getattr(user, "employee", None) or account_email(user)

	identity = _registry_identity(user)
	registry_info = _registry_personal_info(user, *identity) if identity else None

	if registry_info is not None:
		personal_fields = registry_info
	else:
		personal_fields = {
			"full_name": user.full_name,
			# The address the user signed up with, not the synthetic account id (A2C-596).
			"email_address": account_email(user),
			"gender": getattr(user, "gender", None),
			"phone_number": user.mobile_no or user.phone,
			"language": _language_display_name(getattr(user, "language", None)),
		}

	member_since = ""
	if getattr(user, "creation", None):
		try:
			member_since = user.creation.strftime("%B %Y")
		except Exception:
			pass

	return success_response(
		data={
			"personal_information": {
				"user_image": getattr(user, "user_image", None),
				**personal_fields,
			},
			"account_information": {
				"user_role": user_role_label,
				"organization": organization,
				"employee_id": employee_id,
				"member_since": member_since,
			},
		}
	)


# Clients send human-readable English language names (e.g. "Swahili"), but the
# Frappe Language doctype is keyed by ISO code ("sw") and stores the *native*
# name ("Kiswahili"), so a raw `user.language = "Swahili"` fails the Link check.
# These aliases map the common English exonyms to their Language codes.
_LANGUAGE_ALIASES = {
	"english": "en",
	"amharic": "am",
	"swahili": "sw",
	"oromo": "om",
	"afaan oromo": "om",
	"oromiffa": "om",
	"tigrinya": "ti",
	"tigrigna": "ti",
}


# The reverse direction, for reading the profile back: the Settings & Profile and
# Invite Team Member dropdowns use these English names as their values, so returning
# the stored code ("en") would leave the dropdown with nothing selected.
_LANGUAGE_DISPLAY_NAMES = {
	"en": "English",
	"am": "Amharic",
	"sw": "Swahili",
	"om": "Oromo",
	"ti": "Tigrinya",
}


def _language_display_name(code: str | None) -> str:
	"""The name clients show for a stored Language code; "English" when none is set."""
	if not code:
		return "English"
	return _LANGUAGE_DISPLAY_NAMES.get(code) or frappe.db.get_value("Language", code, "language_name") or code


def _resolve_gender(value: str) -> str:
	"""Return `value` if it names a Gender record, else raise a field error.

	User.gender is a Link to Gender. The schemas only check the value against the
	profile's list; a site without that Gender record would otherwise fail at save
	with a LinkValidationError ("Could not find Gender: ...") instead of a 400 that
	names the field.
	"""
	if not frappe.db.exists("Gender", value):
		raise FieldValidationError(_("Unsupported gender '{0}'.").format(value), field="gender")
	return value


def _resolve_language(value):
	"""Resolve a client-supplied language to a valid Language code.

	Accepts the ISO code (the Link key, e.g. 'sw'), the stored native
	language_name (e.g. 'Kiswahili'), or a common English exonym ('Swahili').
	Returns None for an empty value (clears the field). Raises a clear
	ValidationError if the language cannot be resolved to an existing record.
	"""
	raw = (value or "").strip()
	if not raw:
		return None

	# 1. Exact Language code (the Link key), e.g. 'sw'.
	if frappe.db.exists("Language", raw):
		return raw
	# 2. Stored native language_name, e.g. 'Kiswahili'.
	by_name = frappe.db.get_value("Language", {"language_name": raw}, "name")
	if by_name:
		return by_name
	# 3. Common English exonym, e.g. 'Swahili' -> 'sw'.
	code = _LANGUAGE_ALIASES.get(raw.lower())
	if code and frappe.db.exists("Language", code):
		return code

	raise FieldValidationError(
		_(
			"Unsupported language '{0}'. Provide a valid language code (e.g. 'en', 'am', 'sw') or name."
		).format(raw),
		field="language",
	)


def _phone_in_use() -> FieldValidationError:
	return FieldValidationError(
		_("This phone number is already used by another account."), field="phone_number"
	)


@me_route("/profile", methods=("PATCH",), summary="Update user profile", tier="authenticated-core")
@handle_api_errors
@api_doc(summary="Update the current user's profile", tags=["Identity & Access"])
def update_profile(**kwargs):
	"""Refuse every profile edit: My Profile is read-only for all users (A2C-598).

	Bank staff are the only accounts this app creates; their name and contact details
	come from the account and bank records. Farmer and Development Agent profiles come
	from outside oan_a2c. Answered with a 403 whatever the body, and
	nothing is saved. Kept as a route, rather than removed, so an older client gets a
	clear message instead of a 404.
	"""
	if frappe.session.user == "Guest":
		frappe.throw(_("Not permitted"), frappe.AuthenticationError)
	frappe.throw(_("Profile cannot be edited."), frappe.PermissionError)


@me_route("/password", methods=("PATCH",), summary="Change password", tier="authenticated-core")
@validate_request(ChangePasswordSchema)
@handle_api_errors
@api_doc(summary="Change the current user's password", tags=["Identity & Access"])
@rate_limit_per_user(limit=5, window=300)
def change_password(current_password: str, new_password: str):
	if frappe.session.user == "Guest":
		frappe.throw(_("Not permitted"), frappe.AuthenticationError)

	from frappe.utils.password import check_password
	from frappe.utils.password import update_password as update_password_db

	try:
		check_password(frappe.session.user, current_password)
	except frappe.exceptions.AuthenticationError:
		frappe.clear_messages()
		raise frappe.AuthenticationError(_("Current password is incorrect."))

	if current_password == new_password:
		frappe.throw(_("New password must be different from the current password."), frappe.ValidationError)

	update_password_db(user=frappe.session.user, pwd=new_password, logout_all_sessions=False)

	return success_response(message=_("Password changed successfully."))
