"""The legacy Aggregation Layer's crop and livestock child tables survive the composite conversion.

`_convert_legacy_to_composite` used to read only a register's `attributes`, so farm, crop
production, animal and vaccination details (nested under the register's `tables`) were lost.
"""

import unittest

from oan_a2c.patches.migrate_legacy_beneficiary360_to_composite import (
	_convert_legacy_to_composite,
	_with_child_tables,
)


def _table(mnemonic, attributes, status=None, tables=None):
	table = {"tableMnemonic": mnemonic, "attributes": attributes, "tables": tables or []}
	if status:
		table["recordStatus"] = status
	return table


def _legacy(*registries):
	return {"registries": list(registries)}


class TestWithChildTables(unittest.TestCase):
	def test_keys_follow_the_table_mnemonic(self):
		register = {
			"attributes": {"crop_sown_details": {"season": "meher"}},
			"tables": [
				_table("FARM", {"farm_id": "A"}, tables=[_table("CROP_PRODUCTION", {"crop": "maize"})]),
			],
		}
		attrs = _with_child_tables(register)
		self.assertEqual(attrs["crop_sown_details"], {"season": "meher"})
		self.assertEqual(attrs["farm_details"], [{"farm_id": "A"}])
		self.assertEqual(attrs["crop_production_details"], [{"crop": "maize"}])

	def test_rows_of_the_same_table_are_collected_in_order(self):
		register = {
			"tables": [
				_table("FARM", {"farm_id": "A"}, tables=[_table("CROP_PRODUCTION", {"crop": "maize"})]),
				_table("FARM", {"farm_id": "B"}, tables=[_table("CROP_PRODUCTION", {"crop": "teff"})]),
			]
		}
		attrs = _with_child_tables(register)
		self.assertEqual([r["farm_id"] for r in attrs["farm_details"]], ["A", "B"])
		self.assertEqual(
			sorted(r["crop"] for r in attrs["crop_production_details"]),
			["maize", "teff"],
		)

	def test_record_status_is_kept_and_parent_links_are_not(self):
		register = {
			"tables": [
				{
					**_table("ANIMAL", {"tag": "T1"}, status="DELETED"),
					"internalRecordId": "r1",
					"linkInternalRecordId": "p1",
				}
			]
		}
		(row,) = _with_child_tables(register)["animal_details"]
		self.assertEqual(row, {"tag": "T1", "record_status": "DELETED"})

	def test_row_without_a_status_gets_no_record_status(self):
		(row,) = _with_child_tables({"tables": [_table("FARM", {"farm_id": "A"})]})["farm_details"]
		self.assertNotIn("record_status", row)

	def test_table_without_attributes_adds_nothing_but_children_are_still_read(self):
		register = {"tables": [_table("FARM", {}, tables=[_table("CROP_PRODUCTION", {"crop": "maize"})])]}
		attrs = _with_child_tables(register)
		self.assertNotIn("farm_details", attrs)
		self.assertEqual(attrs["crop_production_details"], [{"crop": "maize"}])

	def test_register_with_tables_but_no_attributes(self):
		attrs = _with_child_tables({"tables": [_table("FARM", {"farm_id": "A"})]})
		self.assertEqual(attrs, {"farm_details": [{"farm_id": "A"}]})

	def test_register_without_tables_returns_its_attributes_unchanged(self):
		register = {"attributes": {"crop_sown_details": {"season": "meher"}}}
		self.assertEqual(_with_child_tables(register), register["attributes"])

	def test_existing_dict_under_the_same_key_is_kept_as_a_row(self):
		register = {
			"attributes": {"farm_details": {"farm_id": "own"}},
			"tables": [_table("FARM", {"farm_id": "A"})],
		}
		attrs = _with_child_tables(register)
		self.assertEqual(attrs["farm_details"], [{"farm_id": "own"}, {"farm_id": "A"}])

	def test_existing_list_under_the_same_key_is_extended(self):
		register = {
			"attributes": {"farm_details": [{"farm_id": "own"}]},
			"tables": [_table("FARM", {"farm_id": "A"})],
		}
		self.assertEqual(_with_child_tables(register)["farm_details"], [{"farm_id": "own"}, {"farm_id": "A"}])

	def test_the_registers_own_attributes_are_not_mutated(self):
		attributes = {"farm_details": {"farm_id": "own"}}
		_with_child_tables({"attributes": attributes, "tables": [_table("FARM", {"farm_id": "A"})]})
		self.assertEqual(attributes, {"farm_details": {"farm_id": "own"}})

	def test_non_dict_tables_are_skipped(self):
		attrs = _with_child_tables({"tables": ["junk", None, _table("FARM", {"farm_id": "A"})]})
		self.assertEqual(attrs, {"farm_details": [{"farm_id": "A"}]})


class TestConvertLegacyToComposite(unittest.TestCase):
	def test_crop_register_keeps_farm_and_crop_production(self):
		legacy = _legacy(
			{
				"registryCode": "CROPSOWN_REGISTRY",
				"registers": [
					{
						"attributes": {"crop_sown_details": {"farmer_info": {"farmer_id": "F-1"}}},
						"tables": [
							_table(
								"FARM",
								{"farm_id": "A"},
								tables=[_table("CROP_PRODUCTION", {"crop": "maize"})],
							)
						],
					}
				],
			}
		)
		(record,) = _convert_legacy_to_composite(legacy)["data"]["crops"]["records"]
		self.assertEqual(record["farm_details"], [{"farm_id": "A"}])
		self.assertEqual(record["crop_production_details"], [{"crop": "maize"}])

	def test_livestock_register_keeps_animal_and_vaccination(self):
		legacy = _legacy(
			{
				"registryCode": "LIVESTOCK_REGISTRY",
				"registers": [
					{
						"attributes": {"livestock_details": {"herd": "H1"}},
						"tables": [
							_table(
								"ANIMAL",
								{"tag": "T1"},
								tables=[_table("VACCINATION", {"vaccine": "anthrax"})],
							)
						],
					}
				],
			}
		)
		(record,) = _convert_legacy_to_composite(legacy)["data"]["livestock"]["records"]
		self.assertEqual(record["livestock_details"], {"herd": "H1"})
		self.assertEqual(record["animal_details"], [{"tag": "T1"}])
		self.assertEqual(record["vaccination_details"], [{"vaccine": "anthrax"}])

	def test_register_with_tables_but_empty_attributes_is_still_a_record(self):
		legacy = _legacy(
			{
				"registryCode": "LIVESTOCK_REGISTRY",
				"registers": [{"attributes": {}, "tables": [_table("ANIMAL", {"tag": "T1"})]}],
			}
		)
		records = _convert_legacy_to_composite(legacy)["data"]["livestock"]["records"]
		self.assertEqual(records, [{"animal_details": [{"tag": "T1"}]}])

	def test_register_with_neither_attributes_nor_tables_is_dropped(self):
		legacy = _legacy({"registryCode": "CROPSOWN_REGISTRY", "registers": [{"attributes": {}}]})
		self.assertEqual(_convert_legacy_to_composite(legacy)["data"]["crops"]["records"], [])

	def test_crop_farmer_id_is_still_found_and_added_to_the_farmer(self):
		legacy = _legacy(
			{
				"registryCode": "FARMER_REGISTRY",
				"registers": [{"attributes": {"farmer_personal_details": {}}}],
			},
			{
				"registryCode": "CROPSOWN_REGISTRY",
				"registers": [
					{
						"attributes": {"crop_sown_details": {"farmer_info": {"farmer_id": "F-1"}}},
						"tables": [_table("FARM", {"farm_id": "A"})],
					}
				],
			},
		)
		data = _convert_legacy_to_composite(legacy)["data"]
		identifiers = data["farmer"]["record"]["farmer_personal_details"]["member_identifier"]
		self.assertIn({"identifier_type": "FARMER_ID", "identifier_value": "F-1"}, identifiers)

	def test_a_clash_with_the_registers_attributes_does_not_raise(self):
		legacy = _legacy(
			{
				"registryCode": "CROPSOWN_REGISTRY",
				"registers": [
					{
						"attributes": {"farm_details": {"farm_id": "own"}},
						"tables": [_table("FARM", {"farm_id": "A"})],
					}
				],
			}
		)
		(record,) = _convert_legacy_to_composite(legacy)["data"]["crops"]["records"]
		self.assertEqual(record["farm_details"], [{"farm_id": "own"}, {"farm_id": "A"}])

	def test_composite_message_is_left_alone(self):
		self.assertIsNone(_convert_legacy_to_composite({"sources": {}, "data": {}}))
