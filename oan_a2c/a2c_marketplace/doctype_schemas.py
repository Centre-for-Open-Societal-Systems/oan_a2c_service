from typing import Annotated

from pydantic import BaseModel, Field, field_validator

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


class ProductMetaSchema(BaseModel):
	meta_key: str = Field(..., min_length=1, max_length=140)
	meta_value: str = Field(..., min_length=1, max_length=2000)


# Per-field limits of a loan product, defined once: ProductFields uses them as
# optional fields and SingleProductSchema as required ones.
ProductName = Annotated[str, Field(min_length=1, max_length=140)]
InterestRate = Annotated[float, Field(ge=0, le=MAX_INTEREST_RATE)]
LoanAmount = Annotated[int, Field(ge=0, le=MAX_LOAN_AMOUNT)]
TenureMonths = Annotated[int, Field(ge=1, le=MAX_TENURE_MONTHS)]


class ProductFields(BaseModel):
	"""Every field of a loan product, all optional, with its per-field limits.

	The base of every product schema: the update request uses it as it is, and
	SingleProductSchema makes the create-required fields required. Only the shape
	and the per-field limits live here. Rules that compare fields (minimum not
	above maximum) or need the stored values are in A2CLoanProduct.validate(),
	which sees the whole document on create and edit.
	"""

	product_name: ProductName | None = None
	min_interest_rate: InterestRate | None = None
	max_interest_rate: InterestRate | None = None
	min_amount: LoanAmount | None = None
	max_amount: LoanAmount | None = None
	tenure_months: TenureMonths | None = None
	description: str | None = Field(None, max_length=2000)
	image: str | None = Field(None, max_length=500)
	product_meta: list[ProductMetaSchema] | None = None

	@field_validator("min_interest_rate", "max_interest_rate")
	@classmethod
	def validate_decimals(cls, v):
		if v is not None and round(v, 2) != v:
			raise ValueError("Interest rate must have at most 2 decimal places.")
		return v


class SingleProductSchema(ProductFields):
	"""One product to create: ProductFields with the fields a product must have."""

	product_name: ProductName
	min_interest_rate: InterestRate
	max_amount: LoanAmount
	tenure_months: TenureMonths


# The fields a new product must have, read from SingleProductSchema so that the
# create request's own check (single or bulk form) cannot drift from it.
REQUIRED_PRODUCT_FIELDS = tuple(
	name for name, field in SingleProductSchema.model_fields.items() if field.is_required()
)
