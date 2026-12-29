"""Tests for ci/a2c_main.py: a fake staging channel and ECR, a throwaway git repository; no network or AWS."""

import hashlib
import importlib.util
import io
import json
import os
import tarfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("test_promote_main", HERE / "test_promote_main.py")
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
import sys

sys.path.insert(0, str(HERE))
import a2c_main

pm = a2c_main.promote_main
HOST = "379220350808.dkr.ecr.ap-south-1.amazonaws.com"
REPO = "eoan/oan-a2c-service/a2c-service"


def chart(version, repository=HOST + "/" + REPO, tag=None):
	values = "frappe:\n  image:\n    repository: %s\n    tag: %s\n" % (repository, tag or version)
	data = io.BytesIO()
	with tarfile.open(fileobj=data, mode="w:gz") as bundle:
		raw = values.encode()
		info = tarfile.TarInfo("oan-a2c-service/values.yaml")
		info.size = len(raw)
		bundle.addfile(info, io.BytesIO(raw))
	return data.getvalue()


def index(*items):
	lines = ["apiVersion: v1", "entries:", "  oan-a2c-service:"]
	for version, commit, digest in items:
		lines += [
			"  - annotations:",
			"      oan.org/source-commit: %s" % commit,
			"    dependencies:",
			"    - name: frappe",
			"      version: 8.0.91-oan.4",
			"    digest: %s" % digest,
			"    name: oan-a2c-service",
			"    version: %s" % version,
		]
	return "\n".join(lines) + "\n"


class A2cMain(unittest.TestCase):
	"""The git repository of PromoteMain: develop, a staging merge and a main merge with develop's tree."""

	def setUp(self):
		base.PromoteMain.setUp(self)
		# a2c_main has its own promote_main module: the fake ECR goes there too.
		self.saved_pm = pm.aws, pm.fetch, pm.AwsError
		pm.aws, pm.fetch, pm.AwsError = base.pm.aws, base.pm.fetch, base.pm.AwsError
		os.environ.pop("ECR_REGISTRY", None)
		self.files = {}
		self.saved_get = a2c_main.get
		a2c_main.get = lambda url: self.files[url]
		self.out = str(Path(self.repo, "dist", "a2c-main.json"))

	def tearDown(self):
		a2c_main.get = self.saved_get
		pm.aws, pm.fetch, pm.AwsError = self.saved_pm
		os.environ.pop("ECR_REGISTRY", None)
		base.PromoteMain.tearDown(self)

	def publish(self, version, commit, archive=None):
		archive = archive or chart(version)
		self.files["c/oan-a2c-service-%s.tgz" % version] = archive
		return (version, commit, hashlib.sha256(archive).hexdigest())

	def test_the_staging_chart_of_mains_code_is_promoted(self):
		old = self.publish("0.0.1-staging.3", self.old)
		new = self.publish("0.0.1-staging.4", self.staging)
		self.files["c/index.yaml"] = index(new, old).encode()
		digest = self.ecr.add(REPO, "0.0.1-staging.4", self.develop, "2026-12-01")
		record = a2c_main.run(self.out, self.main, source="c/")
		self.assertEqual(record["chart"]["version"], "0.0.1-staging.4")
		self.assertEqual(record["atiPin"]["line"], "0.0.1-staging.4 " + new[2])
		self.assertEqual(
			record["image"]["reference"], "%s/%s:main-%s@%s" % (HOST, REPO, self.main[:12], digest)
		)
		self.assertEqual(self.ecr.puts, [(REPO, "main-" + self.main[:12], digest)])
		self.assertEqual(
			json.loads(Path(self.out).read_text())["atiPin"]["file"], "environments/ati/oan-a2c-service.chart"
		)

	def test_no_staging_chart_of_mains_code_stops(self):
		self.files["c/index.yaml"] = index(self.publish("0.0.1-staging.3", self.old)).encode()
		with self.assertRaises(pm.Stop):
			a2c_main.run(self.out, self.main, source="c/")

	def test_an_image_without_provenance_stops(self):
		self.files["c/index.yaml"] = index(self.publish("0.0.1-staging.4", self.staging)).encode()
		self.ecr.add(REPO, "0.0.1-staging.4", None, "2026-12-01")
		with self.assertRaises(pm.Stop):
			a2c_main.run(self.out, self.main, source="c/")
		self.assertEqual(self.ecr.puts, [])

	def test_an_archive_that_does_not_match_the_index_stops(self):
		entry = self.publish("0.0.1-staging.4", self.staging)
		self.files["c/index.yaml"] = index(entry).encode()
		self.files["c/oan-a2c-service-0.0.1-staging.4.tgz"] = chart("0.0.1-staging.4", tag="other")
		with self.assertRaises(pm.Stop):
			a2c_main.run(self.out, self.main, source="c/")

	def test_a_chart_whose_image_is_not_its_version_stops(self):
		with self.assertRaises(pm.Stop):
			a2c_main.chart_image(chart("0.0.1-staging.4", tag="0.0.1-develop.9"), "0.0.1-staging.4")

	def test_develop_charts_are_not_staging_charts(self):
		self.files["c/index.yaml"] = index(self.publish("0.0.1-develop.9", self.develop)).encode()
		with self.assertRaises(pm.Stop):
			a2c_main.run(self.out, self.main, source="c/")


if __name__ == "__main__":
	unittest.main()
