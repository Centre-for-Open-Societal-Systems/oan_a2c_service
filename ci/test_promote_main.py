"""Tests for promote_main.py: a fake ECR and a throwaway git repository; no AWS access."""

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("promote_main", HERE / "promote_main.py")
pm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pm)


def sh(*args, cwd):
	return subprocess.run(
		args,
		cwd=cwd,
		check=True,
		stdout=subprocess.PIPE,
		text=True,
		env={
			**os.environ,
			"GIT_AUTHOR_NAME": "t",
			"GIT_AUTHOR_EMAIL": "t@t",
			"GIT_COMMITTER_NAME": "t",
			"GIT_COMMITTER_EMAIL": "t@t",
		},
	).stdout.strip()


class FakeEcr:
	"""Repositories of {tag: digest}, manifests by digest, config blobs by digest."""

	def __init__(self):
		self.tags, self.manifests, self.blobs, self.pushed, self.puts = {}, {}, {}, {}, []

	def add(self, repo, tag, revision, pushed):
		config = json.dumps({"config": {"Labels": {pm.LABEL: revision} if revision else {}}}).encode()
		config_digest = "sha256:" + hashlib.sha256(config).hexdigest()
		self.blobs[config_digest] = config
		text = json.dumps(
			{"schemaVersion": 2, "mediaType": pm.MANIFESTS[0], "config": {"digest": config_digest}}
		)
		digest = "sha256:" + hashlib.sha256(text.encode()).hexdigest()
		self.manifests[digest] = text
		self.tags.setdefault(repo, {})[tag] = digest
		self.pushed[digest] = pushed
		return digest

	def __call__(self, action, *args):
		opts = dict(zip(args[::2], args[1::2], strict=False))
		repo = opts.get("--repository-name")
		tags = self.tags.get(repo, {})
		if action == "batch-get-image":
			key, _, value = opts["--image-ids"].partition("=")
			digest = tags.get(value) if key == "imageTag" else (value if value in self.manifests else None)
			if not digest:
				return {"images": [], "failures": [{"failureCode": "ImageNotFound"}]}
			return {
				"images": [
					{
						"imageManifest": self.manifests[digest],
						"imageManifestMediaType": pm.MANIFESTS[0],
						"imageId": {"imageDigest": digest},
					}
				]
			}
		if action == "get-download-url-for-layer":
			return {"downloadUrl": "blob:" + opts["--layer-digest"]}
		if action == "describe-images":
			if "--image-ids" in opts:
				tag = opts["--image-ids"].split("=", 1)[1]
				if tag not in tags:
					raise pm.AwsError("An error occurred (ImageNotFoundException)")
				return {"imageDetails": [{"imageDigest": tags[tag]}]}
			by = {}
			for tag, digest in tags.items():
				by.setdefault(digest, []).append(tag)
			return {
				"imageDetails": [
					{"imageDigest": d, "imageTags": t, "imagePushedAt": self.pushed[d]} for d, t in by.items()
				]
			}
		if action == "put-image":
			digest = "sha256:" + hashlib.sha256(opts["--image-manifest"].encode()).hexdigest()
			self.puts.append((repo, opts["--image-tag"], digest))
			tags[opts["--image-tag"]] = digest
			return {}
		raise AssertionError(action)


class PromoteMain(unittest.TestCase):
	def setUp(self):
		self.dir = tempfile.TemporaryDirectory()
		self.repo = self.dir.name
		sh("git", "init", "-q", "-b", "develop", cwd=self.repo)
		Path(self.repo, "a").write_text("1")
		sh("git", "add", "a", cwd=self.repo)
		sh("git", "commit", "-q", "-m", "one", cwd=self.repo)
		self.old = sh("git", "rev-parse", "HEAD", cwd=self.repo)
		Path(self.repo, "a").write_text("2")
		sh("git", "commit", "-q", "-am", "two", cwd=self.repo)
		self.develop = sh("git", "rev-parse", "HEAD", cwd=self.repo)
		# staging and main: merge commits with develop's tree.
		tree = sh("git", "rev-parse", "HEAD^{tree}", cwd=self.repo)
		self.staging = sh(
			"git", "commit-tree", tree, "-p", self.old, "-p", self.develop, "-m", "staging", cwd=self.repo
		)
		sh("git", "update-ref", "refs/heads/staging", self.staging, cwd=self.repo)
		self.main = sh(
			"git", "commit-tree", tree, "-p", self.old, "-p", self.staging, "-m", "main", cwd=self.repo
		)
		self.cwd = os.getcwd()
		os.chdir(self.repo)
		self.ecr = FakeEcr()
		self.saved = pm.aws, pm.fetch
		pm.aws = self.ecr
		pm.fetch = lambda url: self.ecr.blobs[url[len("blob:") :]]
		os.environ["ECR_REGISTRY"] = "123.dkr.ecr.ap-south-1.amazonaws.com"
		os.environ.pop("DRY_RUN", None)
		self.out = str(Path(self.repo, "out", "promotion.json"))

	def tearDown(self):
		os.chdir(self.cwd)
		pm.aws, pm.fetch = self.saved
		self.dir.cleanup()

	def run_promote(self, *images, dry=False):
		if dry:
			os.environ["DRY_RUN"] = "1"
		try:
			return pm.main(["promote", "--out", self.out, "--commit", self.main, *images])
		finally:
			os.environ.pop("DRY_RUN", None)

	def test_source_commit_is_the_staging_commit_with_mains_tree(self):
		self.assertEqual(pm.source_commit("staging", self.main), self.staging)

	def test_source_commit_stops_when_main_has_untested_code(self):
		Path(self.repo, "a").write_text("3")
		sh("git", "commit", "-q", "-am", "hotfix", cwd=self.repo)
		with self.assertRaises(pm.Stop):
			pm.source_commit("staging", "HEAD")

	def test_exact_tag_is_copied_by_digest(self):
		digest = self.ecr.add("eoan/x/api", "1.0-staging.5", self.staging, "2026-12-01")
		self.assertEqual(self.run_promote("eoan/x/api@tag:1.0-staging.5"), 0)
		tag = "main-" + self.main[:12]
		self.assertEqual(self.ecr.puts, [("eoan/x/api", tag, digest)])
		record = json.loads(Path(self.out).read_text())
		self.assertEqual(
			record["images"][0]["reference"],
			"123.dkr.ecr.ap-south-1.amazonaws.com/eoan/x/api:%s@%s" % (tag, digest),
		)
		self.assertEqual(record["images"][0]["revision"], self.staging)

	def test_exact_digest_is_copied(self):
		digest = self.ecr.add("openg2p/mds/master-data-api", "d1eb13ededad", self.develop, "2026-12-01")
		self.assertEqual(self.run_promote("openg2p/mds/master-data-api@digest:" + digest), 0)
		self.assertEqual(self.ecr.puts, [("openg2p/mds/master-data-api", "main-" + self.main[:12], digest)])
		self.assertEqual(json.loads(Path(self.out).read_text())["images"][0]["sourceTag"], digest)

	def test_unknown_digest_stops(self):
		self.assertEqual(self.run_promote("eoan/x/api@digest:sha256:" + "0" * 64), 1)

	def test_an_image_built_from_another_tree_is_refused(self):
		self.ecr.add("eoan/x/api", "1.0-staging.4", self.old, "2026-12-01")
		self.assertEqual(self.run_promote("eoan/x/api@tag:1.0-staging.4"), 1)
		self.assertEqual(self.ecr.puts, [])
		self.assertFalse(Path(self.out).exists())

	def test_an_image_without_a_revision_label_is_refused(self):
		self.ecr.add("eoan/x/api", "1.0-staging.3", None, "2026-12-01")
		self.assertEqual(self.run_promote("eoan/x/api@tag:1.0-staging.3"), 1)
		self.assertEqual(self.ecr.puts, [])

	def test_prefix_finds_the_newest_image_built_from_mains_tree(self):
		self.ecr.add("eoan/x/api", "1.0-staging.1", self.old, "2026-12-01")
		wanted = self.ecr.add("eoan/x/api", "1.0-staging.2", self.develop, "2026-12-02")
		self.ecr.add("eoan/x/api", "1.0-develop.9", self.old, "2026-12-03")  # other prefix, ignored
		self.assertEqual(self.run_promote("eoan/x/api@prefix:1.0-staging."), 0)
		self.assertEqual(self.ecr.puts[0][2], wanted)
		self.assertEqual(json.loads(Path(self.out).read_text())["images"][0]["sourceTag"], "1.0-staging.2")

	def test_prefix_without_a_match_stops(self):
		self.ecr.add("eoan/x/api", "1.0-staging.1", self.old, "2026-12-01")
		self.assertEqual(self.run_promote("eoan/x/api@prefix:1.0-staging."), 1)

	def test_an_existing_main_tag_is_never_moved(self):
		self.ecr.add("eoan/x/api", "1.0-staging.5", self.staging, "2026-12-01")
		self.ecr.add("eoan/x/api", "main-" + self.main[:12], self.old, "2026-12-02")
		self.assertEqual(self.run_promote("eoan/x/api@tag:1.0-staging.5"), 1)
		self.assertEqual(self.ecr.puts, [])

	def test_rerun_on_the_same_digest_is_accepted(self):
		self.ecr.add("eoan/x/api", "1.0-staging.5", self.staging, "2026-12-01")
		self.assertEqual(self.run_promote("eoan/x/api@tag:1.0-staging.5"), 0)
		self.assertEqual(self.run_promote("eoan/x/api@tag:1.0-staging.5"), 0)
		self.assertEqual(len(self.ecr.puts), 1)

	def test_dry_run_tags_nothing(self):
		self.ecr.add("eoan/x/api", "1.0-staging.5", self.staging, "2026-12-01")
		self.assertEqual(self.run_promote("eoan/x/api@tag:1.0-staging.5", dry=True), 0)
		self.assertEqual(self.ecr.puts, [])
		self.assertTrue(json.loads(Path(self.out).read_text())["dryRun"])

	def test_one_bad_image_tags_none(self):
		self.ecr.add("eoan/x/api", "1.0-staging.5", self.staging, "2026-12-01")
		self.ecr.add("eoan/x/ui", "1.0-staging.5", self.old, "2026-12-01")
		self.assertEqual(self.run_promote("eoan/x/api@tag:1.0-staging.5", "eoan/x/ui@tag:1.0-staging.5"), 1)
		# Every image is checked before any is tagged.
		self.assertFalse(Path(self.out).exists())


if __name__ == "__main__":
	unittest.main()
