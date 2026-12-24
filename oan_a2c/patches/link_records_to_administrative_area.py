"""Link farmer profiles and visit schedules to their administrative area, and loan
applications to their farmer's.

These records held their place as typed text (region, zone, woreda, kebele). From now on
the `administrative_area` link is the stored location and the four names follow from it.

A record is linked only when its names point at exactly one area: its lowest name must
match one area of that tier whose ancestors carry the other names. Spellings that match
nothing, or a name that fits several areas, leave the record unlinked with its text as it
was, for someone to pick the area.
"""

import frappe

DOCTYPES = ("A2C Farmer Profile", "A2C Visit Schedule")
LEVELS = (("Region", "region"), ("Zone", "zone"), ("Woreda", "woreda"), ("Kebele", "kebele"))


def _norm(value) -> str:
	return " ".join(str(value or "").casefold().split())


def execute():
	areas = {
		a.name: a
		for a in frappe.get_all(
			"A2C Administrative Area",
			fields=["name", "area_name", "level_name", "parent_administrative_area"],
		)
	}
	by_level_name: dict[tuple[str, str], list[str]] = {}
	for area in areas.values():
		by_level_name.setdefault((area.level_name, _norm(area.area_name)), []).append(area.name)

	paths: dict[str, dict[str, str]] = {}

	def path(name):
		"""{tier: normalised name} on the way from `name` up to the root."""
		if name not in paths:
			found = {}
			node = areas.get(name)
			while node:
				found.setdefault(node.level_name, _norm(node.area_name))
				node = areas.get(node.parent_administrative_area)
			paths[name] = found
		return paths[name]

	def match(names):
		given = [(level, _norm(names.get(field))) for level, field in LEVELS if _norm(names.get(field))]
		if not given:
			return None
		(lowest_level, lowest_name), above = given[-1], given[:-1]
		hits = [
			name
			for name in by_level_name.get((lowest_level, lowest_name), [])
			if all(path(name).get(level) == value for level, value in above)
		]
		return hits[0] if len(hits) == 1 else None

	for doctype in DOCTYPES:
		# The visit schedule's name columns are no longer in its metadata, so read the table.
		table = frappe.qb.DocType(doctype)
		fields = [field for _level, field in LEVELS if frappe.db.has_column(doctype, field)]
		rows = (
			frappe.qb.from_(table)
			.select(table.name, *[table[field] for field in fields])
			.where(table.administrative_area.isnull() | (table.administrative_area == ""))
			.run(as_dict=True)
		)
		for row in rows:
			area = match(row)
			if area:
				frappe.db.set_value(doctype, row.name, "administrative_area", area, update_modified=False)

	# A loan application's place is its farmer's.
	Loan = frappe.qb.DocType("A2C Loan Application")
	Profile = frappe.qb.DocType("A2C Farmer Profile")
	linked = (
		frappe.qb.from_(Loan)
		.join(Profile)
		.on(Profile.name == Loan.farmer_profile)
		.select(Loan.name, Profile.administrative_area)
		.where(Loan.administrative_area.isnull() & Profile.administrative_area.isnotnull())
		.run()
	)
	for loan, area in linked:
		frappe.db.set_value("A2C Loan Application", loan, "administrative_area", area, update_modified=False)

	# The visit schedule keeps only the area; its copied names are dropped once linked.
	for _level, field in LEVELS:
		if frappe.db.has_column("A2C Visit Schedule", field):
			# nosemgrep: oan-no-raw-sql -- DDL column drop has no ORM form
			frappe.db.sql_ddl(f"ALTER TABLE `tabA2C Visit Schedule` DROP COLUMN `{field}`")
