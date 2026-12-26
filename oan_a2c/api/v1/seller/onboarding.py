from typing import Annotated

import frappe
from frappe import _
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import (
	RequiredEmail,
	RequiredPhone,
	SafeEmail,
	api_doc,
	handle_api_errors,
	require_permission,
	success_response,
	validate_phone_string,
	validate_request,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator

from oan_a2c.a2c_marketplace import registry_staff
from oan_a2c.a2c_marketplace.administrative_area import location_names
from oan_a2c.a2c_marketplace.bank_profile import (
	ENTITY_TYPE,
	LEGAL_ENTITY_NAME,
	STREET_ADDRESS,
	BankProfileFields,
	list_required_on_register,
	org_text_input,
	postal_code,
	required_on_register,
	tax_registration_number,
)
from oan_a2c.a2c_marketplace.bank_registry_sync import REGISTRY_OWNED_FIELDS, is_registry_managed
from oan_a2c.a2c_marketplace.permissions import (
	assert_bank_active,
	bank_staff_roles,
	get_user_bank,
	grants_of,
	holds,
	is_platform_admin,
	outranks,
	role_grants,
)
from oan_a2c.a2c_marketplace.roles import BANK_ADMIN_ROLE, BANK_AGENT_ROLE, BANK_APPLICANT_ROLE
from oan_a2c.api.auth import (
	_resolve_gender,
	_resolve_language,
	account_email,
	user_by_email,
)
from oan_a2c.api.utils import FieldValidationError, GenderValue, PersonName, file_download_response

bank_route = prefixed("/api/v1/banks")
# Not bank-scoped: upload_image is the platform's generic public-image endpoint
# (bank logos and user avatars both go through it), so it sits at /v1/images.
api_route = prefixed("/api/v1")


def assert_can_assign(role: str) -> str:
	"""Validate a client-supplied role against what the caller may grant, or reject it.

	A role is assignable when it is one of this app's roles and grants strictly less than
	the caller holds: nobody can hand out their own rights or more, so a Bank Admin can
	grant Bank Agent but not Bank Admin, a platform role or the Administrator. This is the
	ONLY gate on a client-supplied `role` -- never append a raw client string to
	User.roles.
	"""
	table = role_grants()
	if role not in table:
		frappe.throw(_("Invalid role."), frappe.ValidationError)
	if not outranks(frappe.get_roles(frappe.session.user), table[role]):
		frappe.throw(_("You can only assign roles that grant less than your own."), frappe.PermissionError)
	return role


class RegisterBankSchema(BankProfileFields):
	"""POST /v1/banks. Inherits every profile rule; re-declares only what registration
	requires."""

	model_config = ConfigDict(json_schema_extra=list_required_on_register)

	bank_name: Annotated[str, org_text_input("Legal entity name", allow_none=False), LEGAL_ENTITY_NAME] = (
		required_on_register()
	)
	bank_code: Annotated[str, tax_registration_number(allow_none=False)] = required_on_register()
	entity_type: Annotated[str, org_text_input("Entity type", allow_none=False), ENTITY_TYPE] = (
		required_on_register()
	)
	registered_street: Annotated[str, org_text_input("Street address", allow_none=False), STREET_ADDRESS] = (
		required_on_register()
	)
	registered_region: str = Field(..., min_length=2, max_length=140)
	registered_country: str = Field(..., min_length=2, max_length=140)
	registered_postal_code: Annotated[str, postal_code(allow_none=False)] = required_on_register()
	# Work email and phone: register_bank requires them to equal the caller's account
	# email and mobile number (A2C-596).
	registered_email: SafeEmail
	registered_phone: RequiredPhone


class UpdateBankProfileSchema(BankProfileFields):
	"""PUT /v1/banks/me/profile. A field left out (None) stays unchanged; a required
	one sent blank is refused."""

	logo: str | None = Field(None, max_length=255)

	@field_validator("registered_zone")
	@classmethod
	def zone_not_blank(cls, v: str | None) -> str | None:
		if v is not None and not v.strip():
			raise ValueError("Zone is required.")
		return v


class SaveOrgContactsSchema(BaseModel):
	gro_name: str = Field(..., min_length=1, max_length=140)
	gro_mobile: RequiredPhone
	ops_name: str = Field(..., min_length=1, max_length=140)
	ops_mobile: RequiredPhone


def base64_length(size: int) -> int:
	"""Length of the padded Base64 text for `size` bytes. Valid Base64 that is longer
	than this always decodes to more than `size` bytes."""
	return 4 * -(-size // 3)


# A2C-564: the one KYC document limit. The KYC & Compliance page states the same
# number ("smaller than 10 MB"); change both together.
KYC_MAX_FILE_SIZE_MB = 10
KYC_MAX_FILE_SIZE = KYC_MAX_FILE_SIZE_MB * 1024 * 1024

IMAGE_MAX_FILE_SIZE = 5 * 1024 * 1024
IMAGE_FILE_TOO_LARGE_MESSAGE = "File size exceeds 5MB limit."


class UploadKycSchema(BaseModel):
	filename: str = Field(..., min_length=4, max_length=255, pattern=r"^.+\.pdf$")
	# No max_length: upload_kyc_document checks the size itself, so a file that is
	# too large gets a readable message instead of a character count (A2C-564).
	filedata: str = Field(..., min_length=10)


class DownloadKycSchema(BaseModel):
	view: int | None = None


class UploadImageSchema(BaseModel):
	filename: str = Field(..., min_length=4, max_length=100, pattern=r"^.+\.(?i)(png|jpe?g|webp)$")
	# No max_length: the validator below reports an oversized image in plain words.
	filedata: str = Field(..., min_length=10)

	@field_validator("filedata")
	@classmethod
	def validate_image_data(cls, v: str) -> str:
		import base64

		# Cheap guard before decoding: this much Base64 is over the limit for sure.
		if len(v) > base64_length(IMAGE_MAX_FILE_SIZE):
			raise ValueError(IMAGE_FILE_TOO_LARGE_MESSAGE)

		try:
			decoded = base64.b64decode(v, validate=True)
		except Exception:
			raise ValueError("Content is not valid Base64.")

		if len(decoded) > IMAGE_MAX_FILE_SIZE:
			raise ValueError(IMAGE_FILE_TOO_LARGE_MESSAGE)

		is_png = decoded.startswith(b"\x89PNG\r\n\x1a\n")
		is_jpeg = decoded.startswith(b"\xff\xd8")
		is_webp = decoded.startswith(b"RIFF") and len(decoded) >= 12 and decoded[8:12] == b"WEBP"

		if not (is_png or is_jpeg or is_webp):
			raise ValueError("File content is not a valid PNG, JPEG, or WebP image.")

		return v


class ActivateBankSchema(BaseModel):
	pass


class UpdateBankStatusSchema(BaseModel):
	# Always required now: only platform admins may call update_bank_status, and
	# they always name the bank explicitly (there is no "my own bank" caller left).
	bank_code: str = Field(..., min_length=1)
	new_status: str = Field(..., pattern="^(In Review|Active|Suspended)$")


# Allowed bank status transitions. Mirrors the `status` field options on
# A2C Participating Bank ("In Review", "Active", "Suspended") and encodes the
# onboarding lifecycle: a bank under review is approved (-> Active) or held
# (-> Suspended); a live bank can be suspended; a suspended bank can be
# reinstated. "In Review" is an entry state only -- nothing transitions back
# into it -- so it is never a destination here.
_BANK_STATUS_TRANSITIONS: dict[str, frozenset[str]] = {
	"In Review": frozenset({"Active", "Suspended"}),
	"Active": frozenset({"Suspended"}),
	"Suspended": frozenset({"Active"}),
}


class InviteTeamMemberSchema(BaseModel):
	email: RequiredEmail
	full_name: PersonName
	# A2C-565: mandatory for a Bank Agent, checked as on the profile update. Whether
	# gender and language name a Gender / Language record is checked in
	# invite_team_member, against the database.
	phone_number: RequiredPhone
	gender: GenderValue
	language: str
	# Bank Admins may only create Bank Agents. The field stays in the contract so
	# an explicit role is validated and rejected rather than silently ignored.
	role: str = Field(default=BANK_AGENT_ROLE, min_length=2, max_length=140)
	# The registry wants the father's and grandfather's names, and a Bank Agent's woreda (an
	# A2C Administrative Area name). The person sets their own password from its mail.
	middle_name: PersonName | None = None
	last_name: PersonName | None = None
	woreda: str | None = Field(None, max_length=140)

	@field_validator("gender", "language", mode="before")
	@classmethod
	def refuse_blank(cls, v, info):
		# invite_team_member passes a missing field as None, so this answers both a
		# missing and a blank value with "Gender is required" rather than "Field
		# required" or the Literal's "Input should be 'Male', ...".
		if v is None or (isinstance(v, str) and not v.strip()):
			raise ValueError(f"{info.field_name.capitalize()} is required")
		return v.strip() if isinstance(v, str) else v


# -----------------
# 2. register_bank
# -----------------
WORK_EMAIL_MISMATCH_MESSAGE = "Work email must match your account email."
PHONE_MISMATCH_MESSAGE = "Phone number must match your account phone number."


def _refuse_registry_owned(bank: str) -> None:
	"""A bank the registry knows is edited there, not here (bank_registry_sync)."""
	if is_registry_managed(bank):
		frappe.throw(
			_("This detail comes from the registry. Ask an ATI operator to change it there."),
			frappe.PermissionError,
		)


@bank_route("", methods=("POST",), summary="Register a new bank", tier="bank-partner-standard")
@validate_request(RegisterBankSchema)
@handle_api_errors
@api_doc(summary="Register a new bank", tags=["Bank Onboarding & Administration"])
@require_permission("A2C Participating Bank", "create")
def register_bank(**kwargs):
	"""Register the caller's bank and make the caller its Bank Admin.

	Open to whoever may create a bank: an applicant who signed up for it. The Bank Admin
	role is granted here, with the binding, and never before: bank permissions without a
	binding would mean seeing every bank.
	"""
	user = frappe.session.user
	if is_platform_admin(user):
		frappe.throw(_("Platform administrators do not register banks of their own."), frappe.PermissionError)

	if frappe.db.exists("User Permission", {"user": user, "allow": "A2C Participating Bank"}):
		frappe.throw(_("User is already associated with an organization."))

	# A2C-596: Work Email and Phone must be the caller's own. The registration form
	# fills both in from the account and does not let the Bank Admin change them, so a
	# different value did not come from that form: refuse it with a field error. The
	# account's values are saved (lower-case email, E.164 phone). A value the account
	# does not have (signed up with only a phone number, or only an email) cannot be
	# compared, so the submitted one is kept.
	user_doc = frappe.get_doc("User", user)
	registered_email = kwargs.get("registered_email")
	registered_phone = kwargs.get("registered_phone")
	own_email = account_email(user_doc)
	try:
		# registered_phone is E.164 (RequiredPhone), so compare in E.164 too.
		own_phone = validate_phone_string((user_doc.mobile_no or user_doc.phone or "").strip()) or None
	except ValueError:
		# A legacy number that is not valid E.164 cannot be compared with the submitted
		# one; treated like a missing one rather than refusing the user's own number.
		own_phone = None

	errors = {}
	if own_email and (registered_email or "").strip().lower() != own_email:
		errors["registered_email"] = WORK_EMAIL_MISMATCH_MESSAGE
	if own_phone and registered_phone != own_phone:
		errors["registered_phone"] = PHONE_MISMATCH_MESSAGE
	if errors:
		raise FieldValidationError(errors=errors)
	registered_email = own_email or registered_email
	registered_phone = own_phone or registered_phone

	# Already checked and trimmed by the schema (A2C-597); saved exactly as entered.
	bank_code = kwargs["bank_code"]

	existing_bank = frappe.db.exists("A2C Participating Bank", {"bank_code": bank_code})
	if existing_bank:
		frappe.get_doc(
			{
				"doctype": "ToDo",
				"description": f"Duplicate bank registration attempt for TIN {bank_code} by {user}.",
				"reference_type": "A2C Participating Bank",
				"reference_name": existing_bank,
				"allocated_to": "Administrator",
				"status": "Open",
			}
		).insert(ignore_permissions=True)
		return success_response(
			data={
				"message": _("Bank registered successfully. Currently in review."),
				"bank_code": bank_code,
				"bank_id": existing_bank,
			}
		)

	# Create Bank, User Permission and the Bank Admin role in one transaction
	try:
		# 1. Create Bank
		bank = frappe.get_doc(
			{
				"doctype": "A2C Participating Bank",
				"registered_city": "Test City",
				"bank_code": bank_code,
				"bank_name": kwargs.get("bank_name"),
				"brand_name": kwargs.get("brand_name"),
				"entity_type": kwargs.get("entity_type"),
				"registered_street": kwargs.get("registered_street"),
				"registered_kebele_village": kwargs.get("registered_kebele_village"),
				"registered_woreda_district": kwargs.get("registered_woreda_district"),
				"registered_zone": kwargs.get("registered_zone"),
				"registered_region": kwargs.get("registered_region"),
				"registered_country": kwargs.get("registered_country"),
				"registered_postal_code": kwargs.get("registered_postal_code"),
				"registered_email": registered_email,
				"registered_phone": registered_phone,
				"website": kwargs.get("website"),
				"status": "In Review",
				# A platform admin ticks a bank before it can be used through A2C.
				"a2c_enabled": 0,
			}
		)
		bank.insert(ignore_permissions=True)

		# 2. Create User Permission
		perm = frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": user,
				"allow": "A2C Participating Bank",
				"for_value": bank.name,
				"is_default": 1,
			}
		)
		perm.insert(ignore_permissions=True)

		# 3. Applicant becomes the bank's admin
		user_doc = frappe.get_doc("User", user)
		user_doc.roles = [r for r in user_doc.roles if r.role != BANK_APPLICANT_ROLE]
		user_doc.append_roles(BANK_ADMIN_ROLE)
		user_doc.save(ignore_permissions=True)
	except Exception as e:
		frappe.db.rollback()
		frappe.throw(_("Failed to register bank: {0}").format(str(e)))

	return success_response(
		data={
			"message": _("Bank registered successfully. Currently in review."),
			"bank_code": bank.bank_code,
			"bank_id": bank.name,
		}
	)


# -----------------
# 3. save_org_contacts
# -----------------
@bank_route("/me/contacts", methods=("PUT",), summary="Save bank contacts", tier="bank-partner-standard")
@validate_request(SaveOrgContactsSchema)
@handle_api_errors
@api_doc(summary="Set GRO/OPS compliance contacts", tags=["Bank Onboarding & Administration"])
def save_org_contacts(**kwargs):
	user = frappe.session.user
	bank = frappe.db.get_value(
		"User Permission", {"user": user, "allow": "A2C Participating Bank"}, "for_value"
	)

	if not bank:
		frappe.throw(_("No bank associated with the current user."))

	_refuse_registry_owned(bank)
	doc = frappe.get_doc("A2C Participating Bank", bank)
	# Check if caller is Bank Admin (ideally via perm or role check, but doc.save() handles standard permissions)

	doc.gro_name = kwargs.get("gro_name")
	doc.gro_mobile = kwargs.get("gro_mobile")
	doc.ops_name = kwargs.get("ops_name")
	doc.ops_mobile = kwargs.get("ops_mobile")
	doc.save()

	return success_response(data={"message": _("Contacts saved successfully.")})


# -----------------
# 3b. upload_kyc_document
# -----------------
@bank_route("/me/kyc-documents", methods=("POST",), summary="Upload KYC document", tier="uploads")
@validate_request(UploadKycSchema)
@handle_api_errors
@api_doc(summary="Upload the bank's KYC document", tags=["Bank Onboarding & Administration"])
@require_permission("A2C Participating Bank", "write")
def upload_kyc_document(**kwargs):
	user = frappe.session.user
	bank = frappe.db.get_value(
		"User Permission", {"user": user, "allow": "A2C Participating Bank"}, "for_value"
	)

	if not bank:
		frappe.throw(_("No bank associated with the current user."))

	_refuse_registry_owned(bank)
	import base64

	filedata = kwargs.get("filedata")
	too_large = _("The file is too large. Please upload a PDF smaller than {0} MB.").format(
		KYC_MAX_FILE_SIZE_MB
	)

	# Cheap guard before decoding: this much Base64 is over the limit for sure.
	if len(filedata) > base64_length(KYC_MAX_FILE_SIZE):
		frappe.throw(too_large, frappe.ValidationError)

	try:
		decoded = base64.b64decode(filedata, validate=True)
	except Exception:
		frappe.throw(_("Invalid file: content is not valid Base64."), frappe.ValidationError)

	# The limit is on the file itself, not on its Base64 text (A2C-564).
	if len(decoded) > KYC_MAX_FILE_SIZE:
		frappe.throw(too_large, frappe.ValidationError)

	if not decoded.startswith(b"%PDF-"):
		frappe.throw(_("Invalid file: only PDF documents are accepted."), frappe.ValidationError)

	try:
		file_doc = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": kwargs.get("filename"),
				"content": kwargs.get("filedata"),
				"decode": 1,
				"attached_to_doctype": "A2C Participating Bank",
				"attached_to_name": bank,
				"attached_to_field": "kyc_document",
				"is_private": 1,
			}
		)
		file_doc.insert(ignore_permissions=True)
	except Exception:
		frappe.throw(_("Failed to save uploaded file."))

	frappe.db.set_value("A2C Participating Bank", bank, "kyc_document", file_doc.file_url)

	return success_response(
		data={"message": _("KYC document uploaded successfully."), "file_url": file_doc.file_url}
	)


# -----------------
# 3b-ii. download_kyc_document
# -----------------
@bank_route(
	"/me/kyc-documents", methods=("GET",), summary="Download KYC document", tier="bank-partner-standard"
)
@validate_request(DownloadKycSchema)
@handle_api_errors
@api_doc(summary="Download the bank's KYC document", tags=["Bank Onboarding & Administration"])
@require_permission("A2C Participating Bank", "write")
def download_kyc_document(**kwargs):
	"""
	Streams the bank's stored KYC document back to the caller.

	This is the only read path for the document. It is stored privately, and
	/private/files/... sits outside the /v1 namespace the JWT middleware covers, so
	a Bearer-token client hitting that path directly is treated as Guest and refused.
	"""
	user = frappe.session.user
	bank = frappe.db.get_value(
		"User Permission", {"user": user, "allow": "A2C Participating Bank"}, "for_value"
	)

	if not bank:
		frappe.throw(_("No bank associated with the current user."))

	frappe.has_permission("A2C Participating Bank", "read", doc=bank, throw=True)

	file_url = frappe.db.get_value("A2C Participating Bank", bank, "kyc_document")
	if not file_url:
		frappe.throw(_("No KYC document has been uploaded for this bank."), frappe.DoesNotExistError)

	# Resolve via the attachment link rather than file_url alone: that confirms the file
	# is the one attached to *this* bank, so a stale or swapped kyc_document value cannot
	# be used to read another bank's document.
	file_name = frappe.db.get_value(
		"File",
		{
			"file_url": file_url,
			"attached_to_doctype": "A2C Participating Bank",
			"attached_to_name": bank,
		},
		"name",
	)
	if not file_name:
		frappe.throw(_("KYC document not found."), frappe.DoesNotExistError)

	file_doc = frappe.get_doc("File", file_name)

	return file_download_response(file_doc, inline=bool(kwargs.get("view")))


# -----------------
# 3d. upload_image
# -----------------
@api_route("/images", methods=("POST",), summary="Upload an image", tier="uploads")
@handle_api_errors
@api_doc(summary="Upload an image (bank logo or user avatar)", tags=["Bank Onboarding & Administration"])
@validate_request(UploadImageSchema)
def upload_image(**kwargs):
	"""Store a public image and return its URL. Attaching it to a record is the
	caller's next step (bank logo via update_bank_profile, avatar via update_profile).

	Deliberately has no @require_permission, unlike its neighbours in this module:
	farmers and development agents upload avatars through it too. It only creates an
	unattached public File, so authentication is the appropriate bar.
	"""
	user = frappe.session.user
	if user == "Guest":
		frappe.throw(_("Authentication required"), frappe.AuthenticationError)

	# Store the logo under a random, unguessable name instead of the caller's filename.
	# /files/ is served straight off nginx with no permission check, so a predictable
	# name (/files/cbo-logo.png) lets anyone enumerate the branding of banks that have
	# not launched yet. UploadImageSchema already constrains the extension to
	# png/jpg/jpeg/webp and sniffs the magic bytes, so the suffix is safe to carry over.
	extension = kwargs.get("filename", "").rsplit(".", 1)[-1].lower()
	stored_filename = "{0}.{1}".format(frappe.generate_hash(length=32), extension)

	try:
		file_doc = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": stored_filename,
				"content": kwargs.get("filedata"),
				"decode": 1,
				"is_private": 0,
			}
		)
		file_doc.insert(ignore_permissions=True)
	except Exception:
		frappe.throw(_("Failed to save uploaded image."))

	return success_response(
		data={"message": _("Image uploaded successfully."), "file_url": file_doc.file_url}
	)


# -----------------
# 3c. get_bank_profile
# -----------------
@bank_route("/me", methods=("GET",), summary="Get bank profile", tier="bank-partner-standard")
@handle_api_errors
@api_doc(summary="Get the caller's bank profile", tags=["Bank Onboarding & Administration"])
def get_bank_profile():
	user = frappe.session.user
	bank = frappe.db.get_value(
		"User Permission", {"user": user, "allow": "A2C Participating Bank"}, "for_value"
	)

	if not bank:
		frappe.throw(_("No bank associated with the current user."))

	doc = frappe.get_doc("A2C Participating Bank", bank)

	data = {
		"bank_id": doc.name,
		"bank_code": doc.bank_code,
		"bank_name": doc.bank_name,
		"brand_name": doc.brand_name,
		"entity_type": doc.entity_type,
		"logo": doc.logo,
		"registered_street": doc.registered_street,
		"registered_kebele_village": doc.registered_kebele_village,
		"registered_woreda_district": getattr(doc, "registered_woreda_district", None),
		"registered_zone": getattr(doc, "registered_zone", None),
		"registered_region": getattr(doc, "registered_region", None),
		"registered_country": getattr(doc, "registered_country", None),
		"registered_postal_code": getattr(doc, "registered_postal_code", None),
		"registered_email": doc.registered_email,
		"registered_phone": doc.registered_phone,
		"website": doc.website,
		"status": doc.status,
		# The registry owns this bank's details; the client shows them read-only.
		"registry_managed": is_registry_managed(bank),
	}

	# KYC (compliance) and GRO/ops contacts are Bank Admin only.
	# Agents get the basic bank profile without them.
	if frappe.has_permission("A2C Participating Bank", "write"):
		data.update(
			{
				"gro_name": doc.gro_name,
				"gro_mobile": doc.gro_mobile,
				"ops_name": doc.ops_name,
				"ops_mobile": doc.ops_mobile,
				"kyc_document": doc.kyc_document,
				"kyc_document_uploaded": bool(doc.kyc_document),
				"org_grievance_updated": bool(doc.gro_name and doc.gro_mobile),
			}
		)

	return success_response(data=data)


def _bank_owned_file(file_url: str | None, bank: str) -> str | None:
	"""File name if it was uploaded by a user of `bank`, else None."""
	if not file_url:
		return None
	row = frappe.db.get_value("File", {"file_url": file_url}, ["name", "owner"], as_dict=True)
	if not row:
		return None
	owner_bank = frappe.db.get_value(
		"User Permission", {"user": row.owner, "allow": "A2C Participating Bank"}, "for_value"
	)
	return row.name if owner_bank == bank else None


# -----------------
# 3c-2. update_bank_profile
# -----------------
@bank_route("/me", methods=("PATCH",), summary="Update bank profile", tier="bank-partner-standard")
@validate_request(UpdateBankProfileSchema)
@handle_api_errors
@api_doc(summary="Update the caller's bank profile", tags=["Bank Onboarding & Administration"])
def update_bank_profile(**kwargs):
	user = frappe.session.user
	bank = frappe.db.get_value(
		"User Permission", {"user": user, "allow": "A2C Participating Bank"}, "for_value"
	)
	if not bank:
		frappe.throw(_("No bank associated with the current user."))

	if not frappe.has_permission("A2C Participating Bank", "write"):
		frappe.throw(_("Only Bank Admins can update the organization profile."), frappe.PermissionError)

	if REGISTRY_OWNED_FIELDS.intersection(f for f, v in kwargs.items() if v is not None):
		_refuse_registry_owned(bank)

	doc = frappe.get_doc("A2C Participating Bank", bank)

	new_bank_code = kwargs.get("bank_code")
	if new_bank_code is not None:
		# Already checked and trimmed by the schema (A2C-597); saved exactly as entered.
		if new_bank_code != doc.bank_code:
			if frappe.db.exists(
				"A2C Participating Bank", {"bank_code": new_bank_code, "name": ["!=", doc.name]}
			):
				frappe.throw(_("This registration number is already in use."), frappe.ValidationError)
			doc.bank_code = new_bank_code

	editable_fields = [
		"bank_name",
		"brand_name",
		"entity_type",
		"website",
		"registered_street",
		"registered_kebele_village",
		"registered_woreda_district",
		"registered_zone",
		"registered_region",
		"registered_country",
		"registered_postal_code",
		"registered_email",
		"registered_phone",
		"logo",
	]

	for field in editable_fields:
		if field in kwargs and kwargs.get(field) is not None:
			new_val = kwargs.get(field)
			if field == "logo":
				if new_val and not _bank_owned_file(new_val, bank):
					frappe.throw(
						_("Invalid logo: use an image uploaded to your own bank."),
						frappe.ValidationError,
					)
				if doc.logo and doc.logo != new_val:
					old_file = _bank_owned_file(doc.logo, bank)
					if old_file:
						frappe.delete_doc("File", old_file, ignore_permissions=True)
			setattr(doc, field, new_val)

	doc.save(ignore_permissions=True)
	return success_response(data={"message": _("Organization profile updated successfully.")})


# -----------------
# 4. update_bank_status
# -----------------
@bank_route("/me/status", methods=("PATCH",), summary="Update bank status", tier="bank-partner-standard")
@handle_api_errors
@api_doc(summary="Update the bank's onboarding status", tags=["Bank Onboarding & Administration"])
@validate_request(UpdateBankStatusSchema)
def update_bank_status(**kwargs):
	"""Change a bank's lifecycle status. Platform-operator action only.

	Approving or suspending a bank is a marketplace-governance decision, never a
	self-service one. Two rules make that concrete:

	* A bank must not be able to move itself to `Active`. `assert_bank_active`
	  gates every product write on this status, so a self-approval would let a
	  bank switch its own products live and bypass onboarding review entirely.
	* A Development Agent is bank-*unbound* platform staff, not a platform
	  *operator*; it has no authority over any bank's standing.

	So the gate is a single tier: only a platform admin -- A2C Administrator or
	System Manager -- may call this. Bank Admins, Bank Agents and Development Agents
	are all denied. The transition
	itself is then validated against the bank's lifecycle state machine.
	"""
	bank_code = kwargs["bank_code"]
	new_status = kwargs["new_status"]

	if not is_platform_admin(frappe.session.user):
		frappe.throw(
			_("Only platform administrators can change a bank's status."),
			frappe.PermissionError,
		)

	bank_id = frappe.db.get_value("A2C Participating Bank", {"bank_code": bank_code}, "name")
	if not bank_id:
		frappe.throw(_("Bank {0} not found").format(bank_code), frappe.DoesNotExistError)

	doc = frappe.get_doc("A2C Participating Bank", bank_id)

	if doc.status == new_status:
		return success_response(data={"message": _("Status is already {0}").format(new_status)})

	if new_status not in _BANK_STATUS_TRANSITIONS.get(doc.status, frozenset()):
		frappe.throw(
			_("Cannot change bank status from {0} to {1}.").format(doc.status, new_status),
			frappe.ValidationError,
		)

	doc.status = new_status
	doc.save(ignore_permissions=True)

	return success_response(data={"message": _("Bank status updated to {0}").format(new_status)})


# -----------------
# 5. invite_team_member
# -----------------
@bank_route("/me/team", methods=("POST",), summary="Invite team member", tier="bank-partner-standard")
@validate_request(InviteTeamMemberSchema)
@handle_api_errors
@api_doc(summary="Invite a team member", tags=["Bank Onboarding & Administration"])
@require_permission("A2C Participating Bank", "write")
def invite_team_member(
	email: str,
	full_name: str,
	phone_number: str | None = None,
	gender: str | None = None,
	language: str | None = None,
	role: str = BANK_AGENT_ROLE,
	middle_name: str | None = None,
	last_name: str | None = None,
	woreda: str | None = None,
):
	"""Add a Bank Agent to the caller's bank through the participant registry.

	Phone number, gender and language are required (A2C-565). The None defaults only
	let InviteTeamMemberSchema answer a missing field with its own message ("Gender
	is required") instead of pydantic's "Field required".

	The registry makes the person's sign-in and mails them a link to set their own
	password; no user or password is created here.
	"""
	user = frappe.session.user
	bank = frappe.db.get_value(
		"User Permission", {"user": user, "allow": "A2C Participating Bank"}, "for_value"
	)

	if not bank:
		frappe.throw(_("No bank associated with the current user."))

	# A2C-574: an In Review or Suspended bank cannot staff up. Checked before the
	# email is looked at, so nothing is created and no account state is revealed.
	assert_bank_active(
		bank,
		_("Your bank must be Active before you can invite team members (currently {0})."),
	)

	# Same checks as the profile update. A missing Gender record is a 400 on the field,
	# not "Failed to invite team member: Could not find Gender" from user.insert().
	gender = _resolve_gender(gender)
	# A code ("am"), native name or English name.
	language = _resolve_language(language)

	_require_registry(bank)
	return _invite_through_registry(
		bank,
		email=email,
		first_name=full_name,
		middle_name=middle_name,
		last_name=last_name,
		gender=gender,
		language=language,
		phone=phone_number,
		role=role,
		woreda=woreda,
	)


def _require_registry(bank: str) -> None:
	"""A bank's people are managed in the participant registry only."""
	if not registry_staff.uses_registry(bank):
		frappe.throw(
			_("Your bank is not set up in the participant registry. Ask an ATI operator."),
			frappe.ValidationError,
		)


def _invite_through_registry(
	bank, *, email, first_name, middle_name, last_name, gender, language, phone, role, woreda
):
	"""Add the person in the registry; it mails them a link to set their own password."""
	if role not in registry_staff.REGISTRY_ROLE:
		frappe.throw(
			_("A Bank Admin can invite a Bank Agent or a Bank Helpdesk only."), frappe.PermissionError
		)
	if not middle_name:
		raise FieldValidationError(_("Father's name is required."), "middle_name")
	if not last_name:
		raise FieldValidationError(_("Grandfather's name is required."), "last_name")
	if role == BANK_AGENT_ROLE and not woreda:
		raise FieldValidationError(_("Woreda is required for a Bank Agent."), "woreda")

	# The registry frees an Inactive person's email, so a second invite would make a second record.
	existing = registry_staff.members_with_email(bank, email)
	if existing:
		message = (
			_("This email is already on your team.")
			if existing[0]["enabled"]
			else _("This email belongs to an inactive team member. Reactivate them instead.")
		)
		raise FieldValidationError(message, "email")

	registry_staff.add_member(
		bank=bank,
		first_name=first_name,
		middle_name=middle_name,
		last_name=last_name,
		gender=gender,
		language=language,
		email=email,
		phone=phone,
		role=role,
		woreda=woreda,
	)
	return success_response(
		data={"message": _("Invitation sent. {0} will get an email to set a password.").format(first_name)}
	)


# -----------------
# 6. list_users
# -----------------
@bank_route("/me/team", methods=("GET",), summary="List team members", tier="bank-partner-standard")
@handle_api_errors
@api_doc(summary="List the bank's team members", tags=["Bank Onboarding & Administration"])
@require_permission("A2C Participating Bank", "write")
def list_users():
	user = frappe.session.user
	bank = frappe.db.get_value(
		"User Permission", {"user": user, "allow": "A2C Participating Bank"}, "for_value"
	)

	if not bank:
		frappe.throw(_("No bank associated with the current user."))

	_require_registry(bank)
	mine = account_email(frappe.get_doc("User", user).as_dict()) or user
	members = [
		{
			"name": m["registry_id"],
			"email": m["email"],
			"first_name": m["full_name"],
			"staff_id": m["staff_id"],
			"enabled": m["enabled"],
			"role": m["role"],
			# A Bank Admin's record is changed in the registry only.
			"editable": m["role"] != "BANK_ADMIN",
			"last_active": None,
			"must_change_password": False,
			"registry_managed": True,
		}
		for m in registry_staff.list_members(bank)
		if m["email"] and m["email"].casefold() != str(mine).casefold()
	]
	return success_response(data={"users": members})


class TeamMemberQuerySchema(BaseModel):
	email: RequiredEmail
	member_id: str | None = Field(None, max_length=140)


@bank_route("/me/team/<email>", methods=("GET",), summary="Get team member", tier="bank-partner-standard")
@validate_request(TeamMemberQuerySchema)
@handle_api_errors
@api_doc(summary="Get a team member's details", tags=["Bank Onboarding & Administration"])
@require_permission("A2C Participating Bank", "write")
def get_team_member(email: str, member_id: str | None = None):
	bank = get_user_bank(frappe.session.user)
	if not bank:
		frappe.throw(_("No bank associated with the current user."))
	_require_registry(bank)

	member = registry_staff.find_member(bank, email, member_id)
	record = registry_staff.get_record(member["registry_id"])
	# The registry holds the bare woreda code; the client compares and sends back A2C area ids.
	# Place names are read off that woreda too: the registry leaves its own name columns as
	# they were when a woreda is changed from A2C.
	woreda = record.get("geo_lowest_level_value_id")
	names = {f"{level}_name": record.get(f"{level}_name") for level in ("region", "zone", "woreda")}
	area = woreda and frappe.db.get_value(
		"A2C Administrative Area", {"code": woreda.removeprefix("woreda-"), "level_name": "Woreda"}
	)
	if area:
		woreda = area
		place = location_names(area)
		names = {f"{level}_name": place[level] for level in ("region", "zone", "woreda")}
	return success_response(
		data={
			"member_id": member["registry_id"],
			"staff_id": member["staff_id"],
			"email": member["email"],
			"role": member["role"],
			"enabled": member["enabled"],
			"full_name": record.get("first_name"),
			"middle_name": record.get("middle_name"),
			"last_name": record.get("last_name"),
			"phone_number": record.get("mobile_number"),
			"gender": record.get("gender"),
			"language": record.get("language"),
			"woreda": woreda,
			**names,
		}
	)


# -----------------
# 7. update_user
# -----------------
class UpdateUserSchema(BaseModel):
	email: RequiredEmail
	full_name: PersonName | None = None
	# A name change in the registry carries all three names.
	middle_name: PersonName | None = None
	last_name: PersonName | None = None
	role: str | None = Field(None, max_length=140)
	woreda: str | None = Field(None, max_length=140)
	phone_number: RequiredPhone | None = None
	enabled: bool | None = None
	# Picks one of several registry records with the same email.
	member_id: str | None = Field(None, max_length=140)


def _assert_can_manage_member(email: str) -> None:
	"""Gate for a platform admin acting on another user's local account. Fails closed."""
	caller = frappe.session.user

	if not is_platform_admin(caller):
		frappe.throw(_("You do not have permission to manage users."), frappe.PermissionError)

	if email == caller:
		frappe.throw(_("You cannot modify your own account through this endpoint."), frappe.ValidationError)

	if not frappe.db.exists("User", email):
		frappe.throw(_("User not found."), frappe.DoesNotExistError)

	# Guard against reaching a peer or a superior: the target must hold strictly less.
	if not outranks(frappe.get_roles(caller), grants_of(frappe.get_roles(email))):
		frappe.throw(
			_("You can only manage users who hold less than you do."),
			frappe.PermissionError,
		)


def _update_through_registry(
	bank, email, *, member_id, full_name, middle_name, last_name, phone, role, woreda, enabled
):
	"""Change a person in the registry: one change request per section, each applied before the next."""
	member = registry_staff.find_member(bank, email, member_id)
	if member["email"].casefold() == (
		account_email(frappe.get_doc("User", frappe.session.user).as_dict()) or ""
	):
		frappe.throw(_("You cannot modify your own account through this endpoint."), frappe.ValidationError)
	rid = member["registry_id"]

	# The registry cannot apply this, and leaves the request pending, which blocks later changes.
	if enabled and any(
		row["enabled"] and row["registry_id"] != rid for row in registry_staff.members_with_email(bank, email)
	):
		frappe.throw(
			_("Another active team member has this email. Deactivate them first."), frappe.ValidationError
		)

	if full_name is not None or middle_name is not None or last_name is not None:
		if not (full_name and middle_name and last_name):
			frappe.throw(_("Give the first, father's and grandfather's names."), frappe.ValidationError)
		registry_staff.change_member(
			rid,
			registry_staff.IDENTITY,
			{"first_name": full_name, "middle_name": middle_name, "last_name": last_name},
		)

	if phone is not None:
		registry_staff.change_member(rid, registry_staff.CONTACT, {"mobile_number": phone})

	if role is not None or woreda:
		fields = {}
		if role is not None:
			if role not in registry_staff.REGISTRY_ROLE:
				frappe.throw(
					_("A Bank Admin can set Bank Agent or Bank Helpdesk only."), frappe.PermissionError
				)
			fields["role"] = registry_staff.REGISTRY_ROLE[role]
		if woreda:
			fields.update(registry_staff.geo_fields(woreda))
		registry_staff.change_member(rid, registry_staff.BANK, fields)

	if enabled is not None:
		registry_staff.change_member(
			rid,
			registry_staff.RECORD,
			{"record_status": "ACTIVE"}
			if enabled
			else {"record_status": "INACTIVE", "record_status_reason": "Disabled by the bank admin"},
		)
		# Keycloak closes the account at the registry worker's next run (up to 10 minutes);
		# a person who has already signed in to A2C loses access here at once.
		# Another record with this email may still be active; then the account stays open.
		still_active = not enabled and any(
			row["enabled"] and row["registry_id"] != rid
			for row in registry_staff.members_with_email(bank, email)
		)
		local = user_by_email(email)
		if local and local != frappe.session.user and not still_active:
			frappe.db.set_value("User", local, "enabled", 1 if enabled else 0)

	frappe.logger("oan_a2c").info(f"registry staff changed by={frappe.session.user} email={email}")
	return success_response(message=_("User updated successfully."))


@bank_route(
	"/me/team/<email>", methods=("PATCH",), summary="Update team member", tier="bank-partner-standard"
)
@validate_request(UpdateUserSchema)
@handle_api_errors
@api_doc(summary="Update a team member", tags=["Bank Onboarding & Administration"])
def update_user(
	email: str,
	full_name: str | None = None,
	role: str | None = None,
	enabled: bool | None = None,
	middle_name: str | None = None,
	last_name: str | None = None,
	woreda: str | None = None,
	phone_number: str | None = None,
	member_id: str | None = None,
):
	caller_bank = get_user_bank(frappe.session.user)
	if caller_bank and not is_platform_admin(frappe.session.user):
		if not holds(frappe.session.user, "A2C Participating Bank", "write"):
			frappe.throw(_("You do not have permission to manage users."), frappe.PermissionError)
		_require_registry(caller_bank)
		return _update_through_registry(
			caller_bank,
			email,
			member_id=member_id,
			full_name=full_name,
			middle_name=middle_name,
			last_name=last_name,
			phone=phone_number,
			role=role,
			woreda=woreda,
			enabled=enabled,
		)

	# The team list returns a member's real address; find the account it belongs to.
	email = user_by_email(email) or email
	_assert_can_manage_member(email)

	if role is not None:
		assert_can_assign(role)
		if role in bank_staff_roles() and not frappe.db.exists(
			"User Permission", {"user": email, "allow": "A2C Participating Bank"}
		):
			frappe.throw(
				_("Cannot assign a bank role to a user who has no bank binding."),
				frappe.ValidationError,
			)

	target_user = frappe.get_doc("User", email)

	if full_name is not None:
		target_user.first_name = full_name

	if role is not None:
		target_user.roles = [r for r in target_user.roles if r.role not in role_grants()]
		target_user.append("roles", {"role": role})

	if enabled is not None:
		target_user.enabled = 1 if enabled else 0

	target_user.save(ignore_permissions=True)

	return success_response(message=_("User updated successfully."))
