"""Turn the stored composite farmer-profile message into a generic display view.

The message (see bene360.py for its shape) is kept as it arrived in `farmer_data_json` /
`raw_consent_data`. This module walks it without knowing any scope or field name, so a
scope the Aggregation Layer starts returning shows up on every screen with no code change:

	{"registries": [{"code", "title", "registers": [
	    {"title", "status",
	     "sections": [{"key", "title", "fields": [{"key", "label", "value", "sensitive"}]}],
	     "tables": [{"key", "title", "columns": [{"key", "label"}], "rows": [{<key>: value}]}]}]}],
	 "warnings": [{"system", "code", "message"}]}

Values are shown as the registry sent them (codes are not translated). Empty values are left
out. Fields that identify the farmer are marked `sensitive` so the UI can mask them.
"""

import json

# A field is sensitive when any segment of its path contains one of these.
SENSITIVE_MARKERS = ("foundational", "fayda", "identifier_value", "national_id", "phone", "email")


def _humanize(key):
	"""`crop_sown_details` -> "Crop sown details"; `CROPSOWN_REGISTRY` -> "Cropsown registry"."""
	text = str(key).replace("_", " ").replace(".", " ").strip()
	return text[:1].upper() + text[1:].lower() if text.isupper() else text[:1].upper() + text[1:]


def _is_sensitive(path):
	return any(marker in segment.lower() for segment in path for marker in SENSITIVE_MARKERS)


def _scalar(value):
	"""A display string for a leaf value; None when there is nothing to show."""
	if value is None or value == "":
		return None
	if isinstance(value, bool):
		return "Yes" if value else "No"
	return str(value)


def _flatten(obj, path, fields, tables):
	"""Leaf values of `obj` into `fields` as (path, value); lists of objects into `tables`."""
	if isinstance(obj, dict):
		for key, value in obj.items():
			_flatten(value, (*path, str(key)), fields, tables)
	elif isinstance(obj, list):
		if any(isinstance(item, dict) for item in obj):
			tables.append((path, [item for item in obj if isinstance(item, dict)]))
		else:
			joined = ", ".join(s for s in (_scalar(item) for item in obj) if s)
			if joined:
				fields.append((path, joined))
	else:
		value = _scalar(obj)
		if value is not None:
			fields.append((path, value))


def _labelled(pairs, strip):
	"""[(path, value)] -> field dicts. The label is the last path segment, or the last two
	when that alone would repeat within the same group."""
	paths = [path[strip:] or path for path, _ in pairs]
	last = [p[-1] for p in paths]
	fields = []
	for path, (full, value) in zip(paths, pairs, strict=True):
		short = path[-2:] if last.count(path[-1]) > 1 and len(path) > 1 else path[-1:]
		fields.append(
			{
				"key": ".".join(path),
				"label": " / ".join(_humanize(p) for p in short),
				"value": value,
				"sensitive": _is_sensitive(full),
			}
		)
	return fields


def _table(key, title, rows):
	"""Rows of flat dicts -> a table; columns in first-seen order across all rows."""
	columns = []
	for row in rows:
		for col in row:
			if col not in columns:
				columns.append(col)
	labels = _labelled([(tuple(c.split(".")), "") for c in columns], 0)
	return {
		"key": key,
		"title": title,
		"columns": [
			{"key": c, "label": f["label"], "sensitive": f["sensitive"]}
			for c, f in zip(columns, labels, strict=True)
		],
		"rows": rows,
	}


def _flat_row(attributes):
	"""A table row's attributes as {dotted key: display value}; nested lists are joined in."""
	fields, nested = [], []
	_flatten(attributes or {}, (), fields, nested)
	row = {".".join(path): value for path, value in fields}
	for path, items in nested:
		row[".".join(path)] = f"{len(items)} item(s)"
	return row


def _collect_tables(tables, out):
	"""Every table row, at any depth, grouped by its mnemonic in first-seen order."""
	for table in tables or []:
		mnemonic = table.get("tableMnemonic") or "TABLE"
		row = _flat_row(table.get("attributes"))
		if table.get("recordStatus"):
			row["record_status"] = table["recordStatus"]
		if row:
			out.setdefault(mnemonic, []).append(row)
		_collect_tables(table.get("tables"), out)


def _register_view(register):
	sections, tables = [], []
	for scope, attributes in (register.get("attributes") or {}).items():
		fields, nested = [], []
		_flatten(attributes, (scope,), fields, nested)
		if fields:
			sections.append({"key": scope, "title": _humanize(scope), "fields": _labelled(fields, 1)})
		for path, items in nested:
			rows = [r for r in (_flat_row(item) for item in items) if r]
			if rows:
				tables.append(_table(".".join(path), " / ".join(_humanize(p) for p in path), rows))

	grouped = {}
	_collect_tables(register.get("tables"), grouped)
	for mnemonic, rows in grouped.items():
		tables.append(_table(mnemonic, _humanize(mnemonic), rows))

	return {
		"title": _humanize(register.get("registerMnemonic") or ""),
		"status": register.get("recordStatus"),
		"sections": sections,
		"tables": tables,
	}


def build_registry_view(message) -> dict:
	"""The display view of the stored composite message (dict or JSON string); empty when missing,
	invalid, or not the composite shape (e.g. legacy beneficiary360 rows). Never raises."""
	empty = {"registries": [], "warnings": []}
	if not message:
		return empty
	if isinstance(message, str):
		try:
			message = json.loads(message)
		except ValueError:
			return empty
	if not isinstance(message, dict):
		return empty
	data = message.get("data")
	if not isinstance(data, dict):
		return empty

	farmer_block = data.get("farmer")
	farmer_record = farmer_block.get("record") if isinstance(farmer_block, dict) else None
	crops_block = data.get("crops")
	crops_records = crops_block.get("records") if isinstance(crops_block, dict) else None
	livestock_block = data.get("livestock")
	livestock_records = livestock_block.get("records") if isinstance(livestock_block, dict) else None

	records = {
		"farmer": [farmer_record] if isinstance(farmer_record, dict) else [],
		"crops": [r for r in crops_records if isinstance(r, dict)] if isinstance(crops_records, list) else [],
		"livestock": (
			[r for r in livestock_records if isinstance(r, dict)]
			if isinstance(livestock_records, list)
			else []
		),
	}
	registries = [
		{
			"code": source,
			"title": _humanize(source),
			"registers": [_register_view({"registerMnemonic": source, "attributes": r}) for r in rows],
		}
		for source, rows in records.items()
		if rows
	]
	sources = message.get("sources")
	warnings = [
		{"system": source, "code": info.get("status"), "message": info.get("message")}
		for source, info in (sources.items() if isinstance(sources, dict) else ())
		if isinstance(info, dict) and info.get("status") not in (None, "ok")
	]
	return {"registries": registries, "warnings": warnings}
