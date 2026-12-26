"""Give farmer profiles that hold their place only as typed names an administrative area.

The area is where a record's region, zone and woreda codes come from. A profile is
linked to the woreda its names point at, else to its region alone; a name is matched
against the current tree and against the bundled seed, which keeps the spellings used
before Master Data renamed places ("Oromia" is now "Oromiya"). Names that match nothing
are left as typed, with no code. The names of linked profiles are then re-read from the
tree, so they agree with Master Data.
"""

import gzip
import json
import re

import frappe

from oan_a2c.a2c_marketplace.administrative_area import DOCTYPE, location_names
from oan_a2c.setup.administrative_areas import SEED_PATH

PROFILE = "A2C Farmer Profile"


def _norm(value) -> str:
	return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def _areas() -> list[dict]:
	"""Active regions and woredas, each with every spelling it is known by."""
	areas = frappe.get_all(
		DOCTYPE,
		filters={"level_name": ["in", ("Region", "Woreda")], "is_active": 1},
		fields=["name", "code", "level_name", "area_name", "lft", "rgt"],
	)
	with gzip.open(SEED_PATH, "rt", encoding="utf-8") as f:
		seed = json.load(f)
	code_at, name_at = seed["columns"].index("code"), seed["columns"].index("area_name")
	seeded = {row[code_at]: row[name_at] for row in seed["rows"]}
	for area in areas:
		area.spellings = {_norm(area.area_name), _norm(seeded.get(area.code))} - {""}
	return areas


def _match(areas, region_name, woreda_name) -> str | None:
	regions = [a for a in areas if a.level_name == "Region" and _norm(region_name) in a.spellings]
	if len(regions) != 1:
		return None
	region = regions[0]
	woredas = [
		a
		for a in areas
		if a.level_name == "Woreda"
		and region.lft < a.lft
		and a.rgt < region.rgt
		and _norm(woreda_name) in a.spellings
	]
	return woredas[0].name if len(woredas) == 1 else region.name


def execute():
	areas = _areas()
	for profile in frappe.get_all(PROFILE, fields=["name", "administrative_area", "region", "woreda"]):
		area = profile.administrative_area or _match(areas, profile.region, profile.woreda)
		if not area:
			continue
		values = {field: name for field, name in location_names(area).items() if name and field != "zone"}
		values["administrative_area"] = area
		frappe.db.set_value(PROFILE, profile.name, values, update_modified=False)

	# A loan application's place is its farmer's.
	Loan = frappe.qb.DocType("A2C Loan Application")
	Profile = frappe.qb.DocType(PROFILE)
	for loan, area in (
		frappe.qb.from_(Loan)
		.join(Profile)
		.on(Profile.name == Loan.farmer_profile)
		.select(Loan.name, Profile.administrative_area)
		.where(Loan.administrative_area.isnull() & Profile.administrative_area.isnotnull())
		.run()
	):
		frappe.db.set_value("A2C Loan Application", loan, "administrative_area", area, update_modified=False)

	frappe.enqueue(
		"oan_a2c.a2c_marketplace.dashboard_rollup.refresh", queue="long", enqueue_after_commit=True
	)
