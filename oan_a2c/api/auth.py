from typing import Annotated

import frappe
from frappe import _
from oan_auth_service.api.utils import rate_limit_per_user, validate_mobile
from pydantic import BaseModel, BeforeValidator, Field, field_validator

from oan_a2c.a2c_marketplace.farmer_identity import get_own_fayda_id
from oan_a2c.a2c_marketplace.permissions import (
	PERMISSION_ACTIONS,
	ProfileNotEditable,
	a2c_doctypes,
	holds,
	is_development_agent,
	is_farmer,
	is_platform_admin,
	role_grants,
)
from oan_a2c.api.router import prefixed
from oan_a2c.api.utils import (
	FieldValidationError,
	GenderValue,
	PersonName,
	handle_api_errors,
	success_response,
	validate_password_complexity,
	validate_request,
)

me_route = prefixed("/api/v1/me")


def _blank_gender_is_required(value):
	# A blank gender used to fail the Literal check with "Input should be 'Male', ...".
	if isinstance(value, str):
		value = value.strip()
		if not value:
			raise ValueError("Gender is required")
	return value


class UpdateProfileSchema(BaseModel):
	"""PATCH body. A field left out means "unchanged".

	Sending a field empty is refused for full_name and gender (everyone) and for
	phone_number and language (everyone but farmers, see update_profile).
	"""

	# Checked only when sent. The UI sends it on every save, so a stored name that
	# breaks the rule has to be fixed before anything else on the profile is saved.
	full_name: PersonName | None = Field(default=None)
	phone_number: str | None = Field(default=None)
	language: str | None = Field(default=None)
	user_image: str | None = Field(default=None)
	gender: Annotated[
		GenderValue | None,
		BeforeValidator(_blank_gender_is_required),
	] = Field(default=None)


class ChangePasswordSchema(BaseModel):
	current_password: str = Field(..., min_length=1)
	new_password: str = Field(..., min_length=8, max_length=64)

	@field_validator("new_password")
	@classmethod
	def validate_new_password(cls, v: str) -> str:
		return validate_password_complexity(v)


_USER_TYPE_LABELS = {
	"bank_admin": "Bank Admin",
	"bank_agent": "Bank Agent",
	"dev_agent": "Development Agent",
	"marketplace": "Marketplace Admin",
	"farmer": "Farmer",
}


BANK_USER_TYPES = ("bank_admin", "bank_agent")


def _classify_user_type(user: str) -> str:
	"""Map a user's permissions to a single portal kind string.

	Read from DocPerm, so a role granted the same rights is classified the same. On
	A2C Participating Bank: the platform may delete banks, a Bank Admin may change its
	own (or, before registering one, create it), and a Bank Agent may only read it.
	"""
	if is_platform_admin(user):
		return "marketplace"
	if holds(user, "A2C Participating Bank", "write") or holds(user, "A2C Participating Bank", "create"):
		return "bank_admin"
	if holds(user, "A2C Participating Bank", "read"):
		return "bank_agent"
	if is_development_agent(user):
		return "dev_agent"
	if is_farmer(user):
		return "farmer"
	return "unknown"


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


def access_token_claims(user: str, roles: list[str]) -> dict:
	"""`on_access_token_claims` hook: put the user type in every access token.

	The frontend decides which portal a user may see from this claim without a
	network call, so it has to travel in the token.
	"""
	return {"user_type": _classify_user_type(user)}


def _user_permissions(user: str) -> list[str]:
	"""Sorted "<DocType>:<action>" strings the user holds on this app's DocTypes via DocPerm."""
	return [
		f"{dt}:{action}"
		for dt in a2c_doctypes()
		for action in PERMISSION_ACTIONS
		if frappe.has_permission(dt, ptype=action, user=user)  # nosemgrep
	]


def on_user_profile(user_doc, roles: list[str]) -> tuple[str, dict]:
	"""`on_user_profile` hook for oan_auth_service's `GET /api/v1/auth/me`.

	Adds the a2c-specific identity fields (user type, DocPerm permissions and bank binding) under
	`data.profiles.a2c`.
	"""
	user_type = _classify_user_type(user_doc.name)
	data = {"user_type": user_type, "permissions": _user_permissions(user_doc.name)}
	if is_farmer(user_doc.name):
		# A2C-563: the client pre-fills this (read-only) on Apply for Loan.
		data["fayda_id"] = get_own_fayda_id(user_doc.name)
	if user_type in BANK_USER_TYPES:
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


# oan_auth_service names the accounts it creates `<hash>@id.openagrinet.internal`
# and keeps the address the user typed in `User.oan_login_email` (create_account).
_SYNTHETIC_USER_DOMAIN = "@id.openagrinet.internal"


def account_email(user_doc) -> str | None:
	"""The email address the user gave for their account, or None when they gave none.

	For an account created by oan_auth_service, `User.email` is the synthetic id, not
	an address anyone can write to; the real one is `oan_login_email`. Accounts created
	inside this app (create_user_account) are named by their real address.
	"""
	email = (user_doc.get("oan_login_email") or user_doc.email or "").strip().lower()
	if not email or email.endswith(_SYNTHETIC_USER_DOMAIN):
		return None
	return email


@me_route("/profile", methods=("GET",), summary="Get user profile")
@handle_api_errors
def get_user_profile():
	"""
	Returns detailed profile information for the profile screen,
	keeping the main get_me endpoint lightweight.
	"""
	if frappe.session.user == "Guest":
		frappe.throw(_("Not permitted"), frappe.AuthenticationError)

	user = frappe.get_doc("User", frappe.session.user)
	roles = [d.role for d in user.roles]

	user_type = _classify_user_type(frappe.session.user)
	has_bank_role = user_type in BANK_USER_TYPES
	bank_context = {
		"bank_name": None,
	}
	if has_bank_role:
		bank_context = _get_user_bank_context(frappe.session.user)

	if user_type == "bank_admin" and not holds(user.name, "A2C Participating Bank", "write"):
		user_role_label = "Bank Applicant"
	else:
		user_role_label = _USER_TYPE_LABELS.get(user_type) or (roles[0] if roles else "User")
	organization = bank_context.get("bank_name") or "OpenAgriNet"
	# Never the account's docname: for oan_auth_service accounts that is the synthetic
	# `<hash>@id.openagrinet.internal` id, which the UI showed as the email (A2C-598).
	employee_id = getattr(user, "employee_id", None) or getattr(user, "employee", None) or account_email(user)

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
				"full_name": user.full_name,
				# The address the user signed up with, not the synthetic account id (A2C-596).
				"email_address": account_email(user),
				"gender": getattr(user, "gender", None),
				"phone_number": getattr(user, "mobile_no", None) or getattr(user, "phone", None),
				"language": _language_display_name(getattr(user, "language", None)),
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


def _resolve_phone_number(value: str, user) -> str:
	"""Validate a new profile phone number and return it in E.164.

	User.mobile_no is a unique column. Without the check below a number held by
	another account reaches user.save() as a UniqueValidationError whose message is
	only the doctype -- "User" -- on Postgres (Frappe adds "Mobile No must be unique"
	on MariaDB alone), which is the bare error A2C-569 reported.
	"""
	try:
		phone_number = validate_mobile(value)
	except frappe.ValidationError as e:
		raise FieldValidationError(str(e), field="phone_number") from e

	if frappe.db.exists("User", {"mobile_no": phone_number, "name": ("!=", user.name)}):
		raise _phone_in_use()
	return phone_number


# Marked * on the Settings & Profile form. Full Name and Gender are refused blank by
# UpdateProfileSchema for everyone.
_REQUIRED_PROFILE_FIELDS = {
	"phone_number": "Phone Number is required",
	"language": "Language is required",
}


def _refuse_clearing_required_fields(user, **values) -> None:
	"""Refuse a required profile field sent empty (A2C-567: blank "*" fields were saved).

	Only a field that is sent is checked: one left out stays unchanged, so an avatar-only
	update from a user with no stored phone still works. Farmers are exempt: their
	details come from the farmer registry, can be legitimately blank, and the UI shows
	their profile read-only.
	"""
	if _classify_user_type(user.name) == "farmer":
		return
	errors = {
		field: _(_REQUIRED_PROFILE_FIELDS[field])
		for field, value in values.items()
		if value is not None and not value.strip()
	}
	if errors:
		raise FieldValidationError(errors=errors)


def _user_owned_file(file_url: str | None, user: str) -> str | None:
	"""File name if `user` uploaded it, else None.

	Mirrors ``_bank_owned_file`` in api/v1/seller/onboarding.py. ``user_image`` arrives
	as an arbitrary caller-supplied string, so it must never be trusted as a reference
	to adopt or delete: without this check a user can point ``user_image`` at any
	``file_url`` in the system -- including /private/files KYC, loan and consent
	documents -- and have the next profile update delete it.
	"""
	if not file_url:
		return None
	row = frappe.db.get_value("File", {"file_url": file_url}, ["name", "owner"], as_dict=True)
	if not row or row.owner != user:
		return None
	return row.name


@me_route("/profile", methods=("PATCH",), summary="Update user profile")
@validate_request(UpdateProfileSchema)
@handle_api_errors
def update_profile(
	full_name: str | None = None,
	phone_number: str | None = None,
	language: str | None = None,
	user_image: str | None = None,
	gender: str | None = None,
):
	"""
	Updates the authenticated user's profile details.

	Note on Image Uploads: The client should first upload the image via POST /v1/images
	and pass the returned `file_url` here as `user_image`. (Frappe's own
	/api/method/upload_file is not an option: it sits outside the /v1 namespace the JWT
	middleware covers, so a Bearer-token caller is treated as Guest there.) The URL must
	belong to a file this user uploaded -- any other reference is rejected with 403.
	Pass an empty string to clear the avatar.

	A Bank Admin's profile is read-only (A2C-598): the request is refused with 403
	PROFILE_NOT_EDITABLE and nothing is saved.
	"""
	if frappe.session.user == "Guest":
		frappe.throw(_("Not permitted"), frappe.AuthenticationError)
	if _classify_user_type(frappe.session.user) == "bank_admin":
		# The account stands for the bank: name and contact come from the account and bank records.
		raise ProfileNotEditable(_("Bank Admin profile cannot be edited."))

	user = frappe.get_doc("User", frappe.session.user)
	_refuse_clearing_required_fields(user, phone_number=phone_number, language=language)

	if full_name is not None:
		# Already trimmed and checked by UpdateProfileSchema (validate_person_name).
		user.first_name = full_name
		user.last_name = ""
	if phone_number is not None:
		phone_number = phone_number.strip()
		# Only a changed number is validated: clients resend the stored value on every
		# save, and a legacy number must not block an unrelated name/language edit.
		if phone_number and phone_number != user.mobile_no:
			phone_number = _resolve_phone_number(phone_number, user)
		user.mobile_no = phone_number
	if language is not None:
		user.language = _resolve_language(language)
	if gender is not None:
		user.gender = _resolve_gender(gender.strip())
	if user_image is not None:
		user_image = user_image.strip()
		# An empty string clears the avatar; any other value must name a file this user
		# actually uploaded, or it is a reference to someone else's document.
		if user_image and not _user_owned_file(user_image, frappe.session.user):
			frappe.throw(_("Invalid image reference."), frappe.PermissionError)
		if user.user_image and user.user_image != user_image:
			# Ownership-gated as well, so a previously stored hostile value cannot be
			# used to delete another user's file.
			old_file = _user_owned_file(user.user_image, frappe.session.user)
			if old_file:
				frappe.delete_doc("File", old_file, ignore_permissions=True, force=True)
		user.user_image = user_image

	# Note on ignore_permissions: We use this because giving users global "Write"
	# access to the User DocType is a security risk. By ignoring permissions here,
	# we securely allow users to update ONLY their own specific allowed profile
	# fields (name, phone, language, photo) without granting them raw table permissions.
	# Savepoint: on Postgres a failed write aborts the whole transaction.
	frappe.db.savepoint("a2c_update_profile")
	try:
		user.save(ignore_permissions=True)
	except frappe.UniqueValidationError as e:
		# Another request took the number between the check above and this save.
		# mobile_no is the only unique field this endpoint writes.
		frappe.db.rollback(save_point="a2c_update_profile")
		raise _phone_in_use() from e

	return get_user_profile()


@me_route("/password", methods=("PATCH",), summary="Change password")
@validate_request(ChangePasswordSchema)
@handle_api_errors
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
