from pydantic import BaseModel, Field, field_validator, model_validator

# Global limits for A2C Loan Products.
#
# Single source of truth: every schema that bounds a loan amount, tenure or
# interest rate imports these, and the catalog facet endpoint publishes the same
# numbers as slider boundaries. Changing a cap here changes it everywhere, so the
# UI can never offer a range the API will reject.
MAX_LOAN_AMOUNT = 999999.0
MAX_TENURE_MONTHS = 1200
MAX_INTEREST_RATE = 20.0

# The widest value a *filter* may express, which is deliberately not MAX_LOAN_AMOUNT.
# That cap governs what a bank may offer in the catalogue; loan applications and credit
# information are written through other paths (see api/v1/leads.py) that permit larger
# figures. Binding a search bound to the catalogue cap would make any loan above it
# impossible to search for even though it exists in the data.
MAX_QUERY_AMOUNT = 999999999999.0

# Bank onboarding & profile validation rules
POSTAL_CODE_MIN_LENGTH = 4
POSTAL_CODE_MAX_LENGTH = 6
POSTAL_CODE_REGEX = r"^\d{4,6}$"
WEBSITE_REGEX = r"^(https?:\/\/)?(www\.)?[-a-zA-Z0-9@:%._\+~#=]{1,256}\.[a-zA-Z0-9()]{2,6}\b([-a-zA-Z0-9()@:%_\+.~#?&//=]*)$"
# Legal entity name, brand name, entity type, street address and website (A2C-595).
# The maximum is the Data column length of A2C Participating Bank: a longer value
# would fail at the database instead of with a field error. Raising it means
# raising the column length too.
ORG_TEXT_MIN_LENGTH = 2
ORG_TEXT_MAX_LENGTH = 140
# Tax registration number (TIN), saved as the bank's bank_code (A2C-597): ASCII
# digits only, 9 to 10 of them. The UI applies the same rule
# (src/lib/validation/taxRegistration.ts); change both together.
TIN_MIN_LENGTH = 9
TIN_MAX_LENGTH = 10
TIN_REGEX = rf"[0-9]{{{TIN_MIN_LENGTH},{TIN_MAX_LENGTH}}}"


INTEREST_RATE_ORDER_MESSAGE = "Minimum interest rate cannot be greater than maximum interest rate."
LOAN_AMOUNT_ORDER_MESSAGE = "Minimum loan amount cannot be greater than maximum loan amount."


def product_range_error(min_interest_rate, max_interest_rate, min_amount, max_amount) -> str | None:
	"""The message for a loan product's min/max that are out of order, or None (A2C-604).

	Max Interest Rate is optional, but the column is a Percent, so a blank one is
	stored as 0. A max of 0 or None therefore means "not set" and is not compared:
	otherwise every later save of a product created without one would fail.
	"""
	if max_interest_rate and (min_interest_rate or 0) > max_interest_rate:
		return INTEREST_RATE_ORDER_MESSAGE
	if min_amount is not None and max_amount is not None and min_amount > max_amount:
		return LOAN_AMOUNT_ORDER_MESSAGE
	return None


class ProductMetaSchema(BaseModel):
	meta_key: str = Field(..., min_length=1, max_length=140)
	meta_value: str = Field(..., min_length=1, max_length=2000)


class SingleProductSchema(BaseModel):
	product_name: str = Field(..., min_length=1, max_length=140)
	min_interest_rate: float = Field(..., ge=0, le=MAX_INTEREST_RATE)
	max_interest_rate: float | None = Field(None, ge=0, le=MAX_INTEREST_RATE)
	min_amount: int | None = Field(None, ge=0, le=MAX_LOAN_AMOUNT)
	max_amount: int = Field(..., ge=0, le=MAX_LOAN_AMOUNT)
	tenure_months: int = Field(..., ge=1, le=MAX_TENURE_MONTHS)
	description: str | None = Field(None, max_length=2000)
	image: str | None = Field(None, max_length=500)
	product_meta: list[ProductMetaSchema] | None = None

	@field_validator("min_interest_rate", "max_interest_rate")
	@classmethod
	def validate_decimals(cls, v):
		if v is not None and round(v, 2) != v:
			raise ValueError("Interest rate must have at most 2 decimal places.")
		return v

	@model_validator(mode="after")
	def validate_min_max_ordering(self):
		error = product_range_error(
			self.min_interest_rate, self.max_interest_rate, self.min_amount, self.max_amount
		)
		if error:
			raise ValueError(error)
		return self
