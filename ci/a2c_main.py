#!/usr/bin/env python3
"""Promote the A2C backend to main: the chart and image staging (UAT) ran, proven to be main's code, nothing rebuilt.

    ci/a2c_main.py --out dist/a2c-main.json [--commit HEAD]

Run by the Jenkinsfile's gated stage 'Promote A2C backend (main)' after ci/check_promotion.sh main (main's tree is a
staging commit's tree, and the staging history is fetched):

  1. oan-helm's staging channel (repository/staging/index.yaml at the newest commit of oan-helm main) lists the
     oan-a2c-service charts staging built, each with the commit it was built from (oan.org/source-commit). The newest
     whose commit has main's tree is the one UAT ran with this code.
  2. Its archive is downloaded and checked against the index digest; its values name the image
     (frappe.image: <ECR>/eoan/oan-a2c-service/a2c-service, tag = the chart version).
  3. ci/promote_main.py checks that image's org.opencontainers.image.revision has main's tree (ci/build_provenance.sh
     puts it there; an image without it stops here) and tags the same manifest main-<commit12>: same digest.
  4. <out> records the chart (version, sha256, URL), the image by digest, and the pin prod takes:
     oan-helm environments/ati/oan-a2c-service.chart = "<version> <sha256>", installed by environments/ati/install/a2c.sh.

Deploys nothing and changes no pin: moving the ATI pin is an oan-helm pull request, delivered by its gated job.
DRY_RUN=1 tags nothing. Needs git, the aws CLI (ECR) and network access to GitHub. Standard library only.
"""

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import promote_main

CHART = "oan-a2c-service"
OAN_HELM = "https://github.com/Centre-for-Open-Societal-Systems/oan-helm.git"
RAW = "https://raw.githubusercontent.com/Centre-for-Open-Societal-Systems/oan-helm/%s/repository/staging/"
ECR = re.compile(r"^(?P<host>\d{12}\.dkr\.ecr\.(?P<region>[a-z0-9-]+)\.amazonaws\.com)/(?P<name>.+)$")
IMAGE = "eoan/oan-a2c-service/a2c-service"
COMMIT = re.compile(r"[0-9a-f]{40}")


def get(url):
	"""Bytes at `url`. Replaced in tests."""
	with urllib.request.urlopen(url, timeout=120) as response:
		return response.read()


def channel():
	"""repository/staging/ at the newest commit of oan-helm main (a branch URL is cached for minutes after a publish)."""
	out = subprocess.run(
		["git", "ls-remote", OAN_HELM, "refs/heads/main"], check=True, stdout=subprocess.PIPE, text=True
	)
	return RAW % out.stdout.split()[0]


def entries(index, chart=CHART):
	"""{version, commit, digest} of each `chart` entry of a Helm index, in index order."""
	found, entry, inside = [], None, False
	for line in index.splitlines():
		if re.match(r"  [^\s-].*:$", line):
			inside = line.strip() == chart + ":"
			continue
		if not inside:
			continue
		if line.startswith("  - "):
			entry = {}
			found.append(entry)
		match = re.match(r"(?:      (oan\.org/source-commit)|    (version|digest)): ['\"]?([^'\"\s]+)", line)
		if match and entry is not None:
			entry["commit" if match.group(1) else match.group(2)] = match.group(3)
	return [e for e in found if {"version", "commit", "digest"} <= set(e)]


def staging_chart(index, tree):
	"""The chart staging built from `tree` (the highest staging build number when there are several)."""

	def build(entry):
		number = re.search(r"-staging\.(\d+)$", entry["version"])
		return int(number.group(1)) if number else -1

	for entry in sorted(entries(index), key=build, reverse=True):
		if (
			build(entry) >= 0
			and COMMIT.fullmatch(entry["commit"])
			and promote_main.tree_of(entry["commit"]) == tree
		):
			return entry
	raise promote_main.Stop(
		"no %s chart in oan-helm's staging channel was built from main's code (tree %s): "
		"promote develop -> staging and let staging build first; nothing is rebuilt here" % (CHART, tree)
	)


def chart_image(archive, version):
	"""(repository without host, host) of the image the chart's values name, after checking its tag is `version`."""
	with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
		member = bundle.getmember("%s/values.yaml" % CHART)
		values = bundle.extractfile(member).read().decode("utf-8")
	lines = values.splitlines()
	for i, line in enumerate(lines):
		match = re.match(r"^\s*repository:\s*['\"]?([^'\"\s]+/%s)['\"]?\s*$" % re.escape(IMAGE), line)
		if not match:
			continue
		near = " ".join(lines[max(0, i - 3) : i + 4])
		if not re.search(r"\btag:\s*['\"]?%s['\"]?(\s|$)" % re.escape(version), near):
			raise promote_main.Stop("the chart's %s image is not tagged %s" % (IMAGE, version))
		ecr = ECR.match(match.group(1))
		if not ecr:
			raise promote_main.Stop("%s is not an ECR repository" % match.group(1))
		return ecr.group("name"), ecr.group("host")
	raise promote_main.Stop("the chart's values name no %s image" % IMAGE)


def run(out, commit="HEAD", source=None):
	commit = promote_main.git("rev-parse", "--verify", commit + "^{commit}")
	tree = promote_main.tree_of(commit)
	source = source or channel()
	entry = staging_chart(get(source + "index.yaml").decode("utf-8"), tree)
	url = "%s%s-%s.tgz" % (source, CHART, entry["version"])
	archive = get(url)
	sha256 = hashlib.sha256(archive).hexdigest()
	if sha256 != entry["digest"]:
		raise promote_main.Stop("%s does not match the index digest %s" % (url, entry["digest"]))
	repository, host = chart_image(archive, entry["version"])
	os.environ.setdefault("ECR_REGISTRY", host)
	images = out + ".images.json"
	args = argparse.Namespace(
		out=images, commit=commit, tag=None, search=1, images=["%s@tag:%s" % (repository, entry["version"])]
	)
	promoted = promote_main.promote(args)
	os.remove(images)
	record = {
		"commit": commit,
		"tree": tree,
		"chart": {
			"name": CHART,
			"version": entry["version"],
			"sha256": sha256,
			"url": url,
			"builtFrom": entry["commit"],
		},
		"image": promoted["images"][0],
		"dryRun": promoted["dryRun"],
		"atiPin": {
			"file": "environments/ati/oan-a2c-service.chart",
			"line": "%s %s" % (entry["version"], sha256),
		},
	}
	Path(out).parent.mkdir(parents=True, exist_ok=True)
	Path(out).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
	print(
		"PASS: %s %s (sha256 %s) is main's A2C backend; image %s"
		% (CHART, entry["version"], sha256, promoted["images"][0]["reference"])
	)
	print(
		"      prod pin (oan-helm environments/ati/oan-a2c-service.chart): %s %s" % (entry["version"], sha256)
	)
	return record


def main(argv=None):
	parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
	parser.add_argument("--out", required=True)
	parser.add_argument("--commit", default="HEAD")
	args = parser.parse_args(argv)
	try:
		run(args.out, args.commit)
	except (promote_main.Stop, OSError, subprocess.CalledProcessError, KeyError, tarfile.TarError) as error:
		print("STOP: %s" % error, file=sys.stderr)
		return 1
	return 0


if __name__ == "__main__":
	sys.exit(main())
