"""Drop unused columns: the family, income, farm and certification columns of A2C Farmer
Profile and A2C Loan Application, the profile's application status and data consent pointer, the application's
copied region/woreda/kebele, and A2C Consent Request's purpose description.

The doctypes no longer define them, but Frappe leaves a removed field's column behind, so
the columns would sit unused and the table would keep carrying their data. The farmer's
registry record is kept whole in its consent request's `raw_consent_data`.
"""

import frappe

PROFILE_COLUMNS = (
	"date_of_birth",
	"size_of_family",
	"number_of_children",
	"no_of_females_family",
	"no_of_males_family",
	"source_of_income",
	"family_member_owns_land_independently",
	"total_farmland_size_as_landowner",
	"total_farmland_size_as_crop_sharing",
	"total_farmland_size_as_rented",
	"farmland_size_hectares",
	"land_ownership_status",
	"soil_fertility_minerals",
	"moisture_levels",
	"certification_id",
	"certification_photo_url",
)
COLUMNS_BY_DOCTYPE = {
	"A2C Farmer Profile": (*PROFILE_COLUMNS, "application_status", "data_consent"),
	# The application's place is its farmer's: the names come from the profile.
	"A2C Loan Application": (*PROFILE_COLUMNS, "region", "woreda", "kebele"),
	"A2C Consent Request": ("purpose_description",),
}


def execute():
	for doctype, columns in COLUMNS_BY_DOCTYPE.items():
		for column in columns:
			if frappe.db.has_column(doctype, column):
				# nosemgrep: oan-no-raw-sql -- DDL column drop has no ORM form
				frappe.db.sql_ddl(f"ALTER TABLE `tab{doctype}` DROP COLUMN `{column}`")
