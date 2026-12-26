"""Queries over the A2C Administrative Area tree, for the location dropdowns."""

import frappe
from pypika import Criterion

DOCTYPE = "A2C Administrative Area"
MAX_LIMIT = 500
# The tiers a record's place is read at, and the fields holding their names.
LOCATION_LEVELS = {"Region": "region", "Zone": "zone", "Woreda": "woreda", "Kebele": "kebele"}
# The tiers the programme dashboards match places at, by the Master Data code.
CODE_FIELDS = ("region_code", "zone_code", "woreda_code")


def get_ancestors(area_id_or_path: str) -> dict:
	"""The chain from the country down to the given area, matched by name or path_code."""
	name = area_id_or_path if frappe.db.exists(DOCTYPE, area_id_or_path) else None
	name = name or frappe.db.get_value(DOCTYPE, {"path_code": area_id_or_path}, "name")
	if not name:
		return {"breadcrumbs": [], "current": None}

	node = frappe.db.get_value(
		DOCTYPE, name, ["name", "area_name", "path_code", "level_name", "lft", "rgt"], as_dict=True
	)
	breadcrumbs = frappe.get_all(
		DOCTYPE,
		filters=[["lft", "<=", node.lft], ["rgt", ">=", node.rgt], ["depth", ">", 0]],
		fields=["name as area_id", "area_name", "code", "path_code", "level_name", "depth"],
		order_by="lft asc",
		ignore_permissions=True,
	)
	return {
		"current": {
			"area_id": node.name,
			"area_name": node.area_name,
			"path_code": node.path_code,
			"level_name": node.level_name,
		},
		"breadcrumbs": breadcrumbs,
	}


def location_names(area: str) -> dict:
	"""The region, zone, woreda and kebele names on the path down to `area`, `area` included.

	A tier the path does not pass through (a woreda with no zone above it, a region with
	no kebele below) is None.
	"""
	names = dict.fromkeys(LOCATION_LEVELS.values())
	for crumb in get_ancestors(area)["breadcrumbs"]:
		field = LOCATION_LEVELS.get(crumb["level_name"])
		if field:
			names[field] = crumb["area_name"]
	return names


def location_codes(area: str | None) -> dict:
	"""The region, zone and woreda codes on the path down to `area`; "" for a tier not on it."""
	codes = dict.fromkeys(CODE_FIELDS, "")
	if area:
		for crumb in get_ancestors(area)["breadcrumbs"]:
			field = f"{LOCATION_LEVELS.get(crumb['level_name'])}_code"
			if field in codes:
				codes[field] = crumb["code"] or ""
	return codes


def resolve_area(names: list[str]) -> str | None:
	"""The deepest A2C Administrative Area on the path named by `names`, broadest first.

	The first name must be a region. Each later name is looked for anywhere below the area
	found so far, whatever its tier, so a path with a tier missing (no zone) still resolves,
	and a kebele name that recurs in two woredas lands in the right one. The walk stops at the
	first name that matches nothing; what matched so far is returned, or None.
	"""
	found = None
	for name in names:
		filters = {"area_name": name, "is_active": 1}
		if found:
			filters.update({"lft": (">", found.lft), "rgt": ("<", found.rgt)})
		else:
			filters["level_name"] = "Region"
		match = frappe.get_all(
			DOCTYPE,
			filters=filters,
			fields=["name", "lft", "rgt"],
			order_by="lft asc",
			limit=1,
			ignore_permissions=True,
		)
		if not match:
			break
		found = match[0]
	return found.name if found else None


def set_location(doc) -> None:
	"""Fill a record's region/zone/woreda/kebele names from its `administrative_area` link.

	The link is the one place a record's location is stored; the four names are copies for
	filtering and reports, so they cannot disagree with it. A record without a link keeps
	whatever names it already has.
	"""
	if not doc.get("administrative_area"):
		return
	if not (doc.is_new() or doc.has_value_changed("administrative_area")):
		return
	for field, name in location_names(doc.administrative_area).items():
		if doc.meta.has_field(field):
			doc.set(field, name)


def search_areas(parents=None, level_name=None, search=None, limit=100) -> list[dict]:
	"""Active areas filtered by parent, tier and name.

	With no parent, level or search it returns the top-level regions. A parent that is
	not of the requested tier yields the descendants of that tier (every woreda of a
	region); a parent one tier up yields its direct children.
	"""
	limit = min(int(limit or 100), MAX_LIMIT)
	parents = [p for p in (parents if isinstance(parents, list) else [parents]) if p]

	subtree_parents = []
	direct_parents = []
	if parents:
		parent_docs = frappe.get_all(
			DOCTYPE,
			or_filters=[
				{"name": ["in", parents]},
				{"path_code": ["in", parents]},
				{"code": ["in", parents]},
				{"area_name": ["in", parents]},
			],
			fields=["name", "path_code", "code", "area_name", "level_name", "lft", "rgt"],
			order_by="lft asc",
			ignore_permissions=True,
		)
		# Display names recur across the tree, so a value resolves by name, then path_code,
		# then code, and only last by area_name; within a field the first area in tree order wins.
		by_field = {field: {} for field in ("name", "path_code", "code", "area_name")}
		for doc in parent_docs:
			for field, index in by_field.items():
				key = doc.get(field)
				if key and key in parents:
					index.setdefault(key, doc)

		for p in parents:
			doc = next((by_field[field][p] for field in by_field if p in by_field[field]), None)
			if not doc:
				direct_parents.append(p)
			elif level_name and doc.level_name != level_name:
				subtree_parents.append(doc)
			else:
				direct_parents.append(doc.name)

	Area = frappe.qb.DocType(DOCTYPE)
	query = (
		frappe.qb.from_(Area)
		.select(
			Area.name.as_("area_id"),
			Area.area_name,
			Area.code,
			Area.path_code,
			Area.level_name,
			Area.parent_administrative_area,
			Area.is_group,
			Area.depth,
		)
		.where(Area.is_active == 1)
		.orderby(Area.area_name)
		.limit(limit)
	)

	if parents:
		conditions = []
		if direct_parents:
			conditions.append(Area.parent_administrative_area.isin(direct_parents))
		for sp in subtree_parents:
			conditions.append((Area.lft > sp.lft) & (Area.rgt < sp.rgt))
		query = query.where(Criterion.any(conditions))
	elif not search and not level_name:
		query = query.where(Area.level_name == "Region")

	if level_name:
		query = query.where(Area.level_name == level_name)
	if search:
		query = query.where(Area.area_name.like(f"%{search.strip()}%"))

	return query.run(as_dict=True)
