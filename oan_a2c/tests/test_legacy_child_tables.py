"""Crop and livestock child tables from the legacy Aggregation Layer survive the composite conversion.

Farm, crop production, animal, vaccination and similar scopes arrive nested under a register's
`tables`; they must reach the converted records instead of being dropped.
"""

import unittest

from oan_a2c.patches.migrate_legacy_beneficiary360_to_composite import _convert_legacy_to_composite


def _table(mnemonic, attributes, status=None, tables=None):
	table = {"tableMnemonic": mnemonic, "attributes": attributes, "tables": tables or []}
	if status:
		table["recordStatus"] = status
	return table


def _convert(code, *registers):
	legacy = {"registries": [{"registryCode": code, "registers": list(registers)}]}
	return _convert_legacy_to_composite(legacy)["data"]


class TestLegacyChildTables(unittest.TestCase):
	def test_crop_child_tables_are_kept_with_their_status(self):
		register = {
			"attributes": {"crop_sown_details": {"season": "meher"}},
			"tables": [
				_table(
					"FARM",
					{"farm_id": "A"},
					status="DELETED",
					tables=[_table("CROP_PRODUCTION", {"crop": "maize"})],
				)
			],
		}
		(record,) = _convert("CROPSOWN_REGISTRY", register)["crops"]["records"]
		self.assertEqual(record["crop_sown_details"], {"season": "meher"})
		self.assertEqual(record["farm_details"], [{"farm_id": "A", "record_status": "DELETED"}])
		self.assertEqual(record["crop_production_details"], [{"crop": "maize"}])

	def test_livestock_child_tables_are_kept_even_without_register_attributes(self):
		register = {
			"attributes": {},
			"tables": [_table("ANIMAL", {"tag": "T1"}, tables=[_table("VACCINATION", {"vaccine": "x"})])],
		}
		(record,) = _convert("LIVESTOCK_REGISTRY", register)["livestock"]["records"]
		self.assertEqual(record["animal_details"], [{"tag": "T1"}])
		self.assertEqual(record["vaccination_details"], [{"vaccine": "x"}])

	def test_child_table_named_like_an_existing_attribute_is_added_not_fatal(self):
		register = {
			"attributes": {"farm_details": {"farm_id": "own"}},
			"tables": [_table("FARM", {"farm_id": "A"})],
		}
		(record,) = _convert("CROPSOWN_REGISTRY", register)["crops"]["records"]
		self.assertEqual(record["farm_details"], [{"farm_id": "own"}, {"farm_id": "A"}])

	def test_farmer_id_is_still_taken_from_the_crop_register(self):
		farmer = {"attributes": {"farmer_personal_details": {}}}
		crop = {
			"attributes": {"crop_sown_details": {"farmer_info": {"farmer_id": "F-1"}}},
			"tables": [_table("FARM", {"farm_id": "A"})],
		}
		legacy = {
			"registries": [
				{"registryCode": "FARMER_REGISTRY", "registers": [farmer]},
				{"registryCode": "CROPSOWN_REGISTRY", "registers": [crop]},
			]
		}
		record = _convert_legacy_to_composite(legacy)["data"]["farmer"]["record"]
		identifiers = record["farmer_personal_details"]["member_identifier"]
		self.assertIn({"identifier_type": "FARMER_ID", "identifier_value": "F-1"}, identifiers)
