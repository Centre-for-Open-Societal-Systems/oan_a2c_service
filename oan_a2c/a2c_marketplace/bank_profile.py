"""Validation rules for a bank's organisation profile, in one place (A2C-595, A2C-596,
A2C-597).

`BankProfileFields` is the single source of truth for the fields a bank's profile
shares between the REST API and Desk:

- `RegisterBankSchema` and `UpdateBankProfileSchema` (api/v1/seller/onboarding.py)
  inherit from it. Registration re-declares the fields it requires; on the profile
  update every field is optional and None means "not sent, unchanged".
- `A2C Participating Bank.validate()` checks the changed fields against it, so a
  Desk edit gets the same rules and messages as the API -- except the fields in
  DOCTYPE_UNCHECKED_FIELDS, which only the API checks.
"""

import re
from typing import Annotated

from oan_auth_service.api.utils import SafeEmail
from pydantic import AfterValidator, BaseModel, BeforeValidator, Field
from pydantic.json_schema import JsonSchemaValue

from oan_a2c.a2c_marketplace.doctype_schemas import (
	ORG_TEXT_MAX_LENGTH,
	ORG_TEXT_MIN_LENGTH,
	POSTAL_CODE_MAX_LENGTH,
	POSTAL_CODE_MIN_LENGTH,
	POSTAL_CODE_REGEX,
	TIN_MAX_LENGTH,
	TIN_MIN_LENGTH,
	TIN_REGEX,
	WEBSITE_REGEX,
)
from oan_a2c.api.utils import RequiredPhone


def org_text(
	label: str,
	*,
	required: bool,
	min_length: int | None = ORG_TEXT_MIN_LENGTH,
	pattern: str | None = None,
	pattern_message: str | None = None,
) -> AfterValidator:
	"""Length rule for the bank's organisation text fields (A2C-595).

	The value is trimmed first and the trimmed value is what gets saved, so a value
	made only of spaces counts as empty. Empty is refused for a required field
	("is required") and kept as "" for an optional one, which on the profile update
	clears the field. None is left alone: on the profile update it means the field
	was not sent and stays unchanged.
	"""

	def check(value: str | None) -> str | None:
		if value is None:
			return None
		text = value.strip()
		if not text:
			if required:
				raise ValueError(f"{label} is required.")
			return ""
		if min_length and not min_length <= len(text) <= ORG_TEXT_MAX_LENGTH:
			raise ValueError(f"{label} must be {min_length}-{ORG_TEXT_MAX_LENGTH} characters.")
		if len(text) > ORG_TEXT_MAX_LENGTH:
			raise ValueError(f"{label} must be at most {ORG_TEXT_MAX_LENGTH} characters.")
		if pattern and not re.fullmatch(pattern, text):
			raise ValueError(pattern_message)
		return text

	return AfterValidator(check)


def org_text_input(label: str, *, allow_none: bool) -> BeforeValidator:
	"""Type check for the same fields, run before pydantic's own, so a missing, null
	or non-text value gets "{label} is required." / "{label} must be text." rather
	than pydantic's "Field required" / "Input should be a valid string".

	For a missing field to reach this, the field needs a None default validated
	with validate_default=True (see required_on_register).
	"""

	def check(value):
		if value is None:
			if allow_none:
				return None
			raise ValueError(f"{label} is required.")
		if not isinstance(value, str):
			raise ValueError(f"{label} must be text.")
		return value

	return BeforeValidator(check)


def required_on_register():
	# Missing is validated like null, so it gets the field's own "is required."
	return Field(None, validate_default=True)


def list_required_on_register(schema: JsonSchemaValue, model: type[BaseModel]) -> None:
	"""`json_schema_extra` hook for a model with `required_on_register()` fields.

	Their None default is a validation trick, not an optional field, so JSON Schema
	would list them as optional; this puts them back under `required`.
	"""
	names = [
		name
		for name, field in model.model_fields.items()
		if field.validate_default and field.default is None and name in schema.get("properties", {})
	]
	schema["required"] = sorted({*schema.get("required", []), *names})


# "4-6" with an en dash, as the form shows it. chr() keeps the character out of the
# source, where ruff (RUF001) would flag it.
POSTAL_CODE_MESSAGE = (
	f"Postal code must be {POSTAL_CODE_MIN_LENGTH}{chr(0x2013)}{POSTAL_CODE_MAX_LENGTH} digits."
)
# Same text as the registration form shows before submitting (A2C-596).
WEBSITE_MESSAGE = "Enter a valid website, e.g. https://www.example.com."


def postal_code(*, allow_none: bool) -> BeforeValidator:
	"""Postal code rule with a plain message (A2C-596): ASCII digits only, 4 to 6 of them.

	Replaces pydantic's pattern/length checks, whose message was its own
	("String should match pattern '^\\d{4,6}$'"). Surrounding spaces are trimmed and
	the trimmed value is saved. Missing, null or blank is "Postal code is required.",
	except that with allow_none, None means "not sent, unchanged".
	"""

	def check(value):
		if value is None:
			if allow_none:
				return None
			raise ValueError("Postal code is required.")
		if not isinstance(value, str):
			raise ValueError(POSTAL_CODE_MESSAGE)
		text = value.strip()
		if not text:
			raise ValueError("Postal code is required.")
		# ASCII: \d alone would also take other scripts' digits.
		if not re.fullmatch(POSTAL_CODE_REGEX, text, flags=re.ASCII):
			raise ValueError(POSTAL_CODE_MESSAGE)
		return text

	return BeforeValidator(check)


# "9-10" with an en dash, as the form shows it (chr() for RUF001, as above).
TIN_MESSAGE = (
	f"Tax registration number must be {TIN_MIN_LENGTH}{chr(0x2013)}{TIN_MAX_LENGTH} digits, "
	"with no spaces or special characters."
)
TIN_REQUIRED_MESSAGE = "Tax registration number is required."


def tax_registration_number(*, allow_none: bool) -> BeforeValidator:
	"""Tax registration number (bank_code) rule (A2C-597): 9 to 10 ASCII digits.

	Only surrounding spaces are trimmed; nothing else is removed, so the saved value
	is exactly what the user typed. Anything else -- letters, "-", "/", inner spaces,
	other scripts' digits, a JSON number (which would lose leading zeros) -- is
	refused with TIN_MESSAGE. Missing, null or blank is "is required", except that
	with allow_none, None means "not sent, unchanged".
	"""

	def check(value):
		if value is None:
			if allow_none:
				return None
			raise ValueError(TIN_REQUIRED_MESSAGE)
		if not isinstance(value, str):
			raise ValueError(TIN_MESSAGE)
		text = value.strip()
		if not text:
			raise ValueError(TIN_REQUIRED_MESSAGE)
		if not re.fullmatch(TIN_REGEX, text):
			raise ValueError(TIN_MESSAGE)
		return text

	return BeforeValidator(check)


LEGAL_ENTITY_NAME = org_text("Legal entity name", required=True)
BRAND_NAME = org_text("Brand name", required=False)
ENTITY_TYPE = org_text("Entity type", required=True)
STREET_ADDRESS = org_text("Street address", required=True)
WEBSITE = org_text(
	"Website",
	required=False,
	min_length=None,
	pattern=WEBSITE_REGEX,
	pattern_message=WEBSITE_MESSAGE,
)


class BankProfileFields(BaseModel):
	"""The bank profile fields shared by registration, the profile update and Desk.

	Every field is optional here: None means "not sent" (API) or "not changed"
	(Desk). A value that is sent is checked by the field's rule, and a required
	field sent blank is refused.
	"""

	bank_name: Annotated[
		str | None, org_text_input("Legal entity name", allow_none=True), LEGAL_ENTITY_NAME
	] = None
	# Tax registration number (A2C-597). Not checked by A2C Participating
	# Bank.validate() (see DOCTYPE_UNCHECKED_FIELDS).
	bank_code: Annotated[str | None, tax_registration_number(allow_none=True)] = None
	brand_name: Annotated[str | None, org_text_input("Brand name", allow_none=True), BRAND_NAME] = None
	entity_type: Annotated[str | None, org_text_input("Entity type", allow_none=True), ENTITY_TYPE] = None
	website: Annotated[str | None, org_text_input("Website", allow_none=True), WEBSITE] = None
	registered_street: Annotated[
		str | None, org_text_input("Street address", allow_none=True), STREET_ADDRESS
	] = None
	registered_kebele_village: str | None = Field(None, max_length=140)
	registered_woreda_district: str | None = Field(None, max_length=140)
	registered_zone: str | None = Field(None, max_length=140)
	registered_region: str | None = Field(None, max_length=140)
	registered_country: str | None = Field(None, max_length=140)
	registered_postal_code: Annotated[str | None, postal_code(allow_none=True)] = None
	registered_email: SafeEmail | None = None
	registered_phone: RequiredPhone | None = None


# Fields A2C Participating Bank.validate() leaves to the API. bank_code: banks created
# outside the registration API (seed_loans.py's "CBE", "AIB", ...; test fixtures) use
# it as a short bank code, and the dashboards show it as the bank's short name, so
# enforcing the TIN rule on every insert needs that data and usage settled first.
DOCTYPE_UNCHECKED_FIELDS = frozenset({"bank_code"})
