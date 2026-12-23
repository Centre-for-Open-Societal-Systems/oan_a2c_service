#!/usr/bin/env python3
"""Publish images from main without rebuilding them: tag, by digest, the image already built from main's code.

main changes only by a staging -> main merge commit, so its git tree is the tree of a commit UAT ran
(ci/check_promotion.sh main). The image built from that code already exists in ECR. This script finds it, proves it
was built from main's tree (its org.opencontainers.image.revision label names a commit with that tree) and adds the
immutable tag main-<commit12> to the very same manifest. Nothing is built, so main's image is byte for byte the one
UAT ran; the digest is unchanged and is what a deployment pins.

    promote_main.py source-commit <branch ref> [<commit>]
        The newest commit of <branch ref> (first parent) whose tree is <commit>'s (default HEAD).
    promote_main.py promote --out <file.json> [--commit <commit>] [--tag <tag>] <image> ...
        <image> is <repository>@tag:<tag> (that exact tag), <repository>@digest:sha256:<hex> (that exact image,
        e.g. the digest an environment pins) or <repository>@prefix:<tag prefix> (the newest image with a tag
        starting so, among the newest --search images, whose revision has main's tree). Each is tagged
        --tag (default main-<commit12>) and listed in <file.json> as <registry>/<repository>:<tag>@<digest>.
        DRY_RUN=1 checks everything and tags nothing.

The repositories are names in the ECR registry of the AWS credentials (ECR_REGISTRY overrides the host), in
AWS_REGION. Needs git and the aws CLI v2 with ecr:DescribeImages, ecr:BatchGetImage, ecr:GetDownloadUrlForLayer and
ecr:PutImage on those repositories. A tag that already exists is never moved: on the same digest it is accepted
(a re-run), on another digest the promotion stops. Standard library only.
"""

import argparse
import json
import os
import subprocess
import sys
import urllib.request

LABEL = "org.opencontainers.image.revision"
MANIFESTS = (
	"application/vnd.docker.distribution.manifest.v2+json",
	"application/vnd.oci.image.manifest.v1+json",
	"application/vnd.docker.distribution.manifest.list.v2+json",
	"application/vnd.oci.image.index.v1+json",
)
INDEXES = MANIFESTS[2:]


class Stop(Exception):
	pass


def git(*args):
	result = subprocess.run(["git", *args], capture_output=True, text=True)
	if result.returncode:
		raise Stop("git %s: %s" % (" ".join(args), result.stderr.strip()[:300]))
	return result.stdout.strip()


def tree_of(commit):
	result = subprocess.run(
		["git", "rev-parse", "--verify", "--quiet", commit + "^{tree}"],
		stdout=subprocess.PIPE,
		stderr=subprocess.DEVNULL,
		text=True,
	)
	return result.stdout.strip() if result.returncode == 0 else None


def aws(*args):
	"""The aws CLI's JSON answer. Replaced in tests."""
	command = ["aws", "ecr", *args, "--output", "json"]
	if os.environ.get("AWS_REGION"):
		command += ["--region", os.environ["AWS_REGION"]]
	result = subprocess.run(command, capture_output=True, text=True)
	if result.returncode:
		raise AwsError(result.stderr.strip())
	return json.loads(result.stdout or "{}")


def fetch(url):
	"""A config blob, from the URL ECR hands out. Replaced in tests."""
	with urllib.request.urlopen(url, timeout=60) as response:
		return response.read()


class AwsError(Exception):
	pass


def registry():
	if os.environ.get("ECR_REGISTRY"):
		return os.environ["ECR_REGISTRY"]
	account = json.loads(
		subprocess.run(
			["aws", "sts", "get-caller-identity", "--output", "json"],
			check=True,
			stdout=subprocess.PIPE,
			text=True,
		).stdout
	)["Account"]
	return "%s.dkr.ecr.%s.amazonaws.com" % (account, os.environ.get("AWS_REGION", "ap-south-1"))


def source_commit(ref, commit="HEAD"):
	tree = tree_of(commit)
	if not tree:
		raise Stop("%s is not a commit here" % commit)
	for line in git("log", "--first-parent", "--format=%H %T", "-n", "1000", ref).splitlines():
		sha, candidate = line.split()
		if candidate == tree:
			return sha
	raise Stop(
		"no commit of %s has the tree of %s (%s): it holds code that branch never ran" % (ref, commit, tree)
	)


def image(repository, selector):
	"""(manifest text, media type, digest) of one image; selector is ('imageTag'|'imageDigest', value)."""
	try:
		answer = aws(
			"batch-get-image",
			"--repository-name",
			repository,
			"--image-ids",
			"%s=%s" % selector,
			"--accepted-media-types",
			*MANIFESTS,
		)
	except AwsError as error:
		raise Stop("%s %s=%s: %s" % (repository, selector[0], selector[1], str(error)[:300]))
	images = answer.get("images") or []
	if not images:
		failure = (answer.get("failures") or [{}])[0]
		raise Stop(
			"%s has no image %s=%s (%s)"
			% (repository, selector[0], selector[1], failure.get("failureCode", "not found"))
		)
	found = images[0]
	text = found["imageManifest"]
	media = found.get("imageManifestMediaType") or json.loads(text).get("mediaType") or MANIFESTS[0]
	return text, media, found["imageId"]["imageDigest"]


def revision(repository, text, media):
	"""The revision label of an image (for an index, of its linux/amd64 image)."""
	manifest = json.loads(text)
	if media in INDEXES:
		platforms = [
			m
			for m in manifest.get("manifests", [])
			if m.get("platform", {}).get("os") == "linux"
			and m.get("platform", {}).get("architecture") == "amd64"
		]
		if not platforms:
			raise Stop("%s: the image index has no linux/amd64 image" % repository)
		text, media, _ = image(repository, ("imageDigest", platforms[0]["digest"]))
		manifest = json.loads(text)
	config = manifest.get("config", {}).get("digest")
	if not config:
		raise Stop("%s: the manifest names no config" % repository)
	url = aws("get-download-url-for-layer", "--repository-name", repository, "--layer-digest", config)[
		"downloadUrl"
	]
	labels = (json.loads(fetch(url)).get("config") or {}).get("Labels") or {}
	return labels.get(LABEL)


def check_built_from(repository, tag, rev, tree):
	if not rev:
		raise Stop(
			"%s:%s has no %s label: it cannot be traced to a commit, so it is not promoted. "
			"Rebuild it with the label (develop -> staging), then promote." % (repository, tag, LABEL)
		)
	built = tree_of(rev)
	if built is None:
		raise Stop(
			"%s:%s was built from %s, which is not in this clone (fetch the branch it came from)"
			% (repository, tag, rev)
		)
	if built != tree:
		raise Stop(
			"%s:%s was built from %s (tree %s), not from main's code (tree %s)"
			% (repository, tag, rev, built, tree)
		)


def newest(repository, prefix, tree, search):
	"""The newest image with a tag starting `prefix` built from `tree`: (tag, manifest, media, digest, revision)."""
	details = aws("describe-images", "--repository-name", repository, "--filter", "tagStatus=TAGGED").get(
		"imageDetails", []
	)
	details.sort(key=lambda d: str(d.get("imagePushedAt", "")), reverse=True)
	looked = 0
	for detail in details:
		tags = sorted(t for t in detail.get("imageTags", []) if t.startswith(prefix))
		if not tags:
			continue
		looked += 1
		if looked > search:
			break
		text, media, digest = image(repository, ("imageDigest", detail["imageDigest"]))
		rev = revision(repository, text, media)
		if rev and tree_of(rev) == tree:
			return tags[0], text, media, digest, rev
	raise Stop(
		"none of the newest %d images of %s tagged %s* was built from main's code (tree %s)"
		% (min(looked, search), repository, prefix, tree)
	)


def existing(repository, tag):
	try:
		found = aws("describe-images", "--repository-name", repository, "--image-ids", "imageTag=" + tag)
	except AwsError as error:
		if "ImageNotFoundException" in str(error):
			return None
		raise Stop("%s:%s: %s" % (repository, tag, str(error)[:300]))
	details = found.get("imageDetails") or []
	return details[0]["imageDigest"] if details else None


def check_one(spec, tree, tag, search):
	"""Everything about one image short of tagging it: where it comes from and that main may take it."""
	repository, _, selector = spec.rpartition("@")
	kind, _, value = selector.partition(":")
	if not repository or kind not in ("tag", "digest", "prefix") or not value:
		raise Stop(
			"image %r: expected <repository>@tag:<tag>, @digest:sha256:<hex> or @prefix:<prefix>" % spec
		)
	if kind in ("tag", "digest"):
		text, media, digest = image(repository, ("imageTag" if kind == "tag" else "imageDigest", value))
		rev = revision(repository, text, media)
		check_built_from(repository, value, rev, tree)
		source = value
	else:
		source, text, media, digest, rev = newest(repository, value, tree, search)
	current = existing(repository, tag)
	if current and current != digest:
		raise Stop(
			"%s:%s already names %s, not %s: a published tag is never moved"
			% (repository, tag, current, digest)
		)
	return {
		"repository": repository,
		"sourceTag": source,
		"tag": tag,
		"digest": digest,
		"revision": rev,
		"_manifest": text,
		"_media": media,
		"_present": bool(current),
	}


def tag_one(entry, dry):
	repository, tag, digest = entry["repository"], entry["tag"], entry["digest"]
	if entry.pop("_present"):
		print("   %s:%s already on %s (an earlier run)" % (repository, tag, digest))
	elif dry:
		print("   DRY_RUN: would tag %s:%s -> %s" % (repository, entry["sourceTag"], tag))
	else:
		aws(
			"put-image",
			"--repository-name",
			repository,
			"--image-tag",
			tag,
			"--image-manifest",
			entry["_manifest"],
			"--image-manifest-media-type",
			entry["_media"],
		)
		if existing(repository, tag) != digest:
			raise Stop("%s:%s does not name %s after tagging" % (repository, tag, digest))
	entry.pop("_manifest")
	entry.pop("_media")
	print(
		"PASS: %s:%s@%s (built from %s) is %s:%s"
		% (repository, entry["sourceTag"], digest, entry["revision"], repository, tag)
	)
	return entry


def promote(args):
	commit = git("rev-parse", "--verify", args.commit + "^{commit}")
	tree = tree_of(commit)
	tag = args.tag or "main-" + commit[:12]
	dry = os.environ.get("DRY_RUN") == "1"
	# Every image is checked before any is tagged: one that may not be promoted stops the promotion of all.
	checked = [check_one(spec, tree, tag, args.search) for spec in args.images]
	images = [tag_one(entry, dry) for entry in checked]
	host = registry()
	for entry in images:
		entry["reference"] = "%s/%s:%s@%s" % (host, entry["repository"], entry["tag"], entry["digest"])
	record = {"commit": commit, "tree": tree, "tag": tag, "dryRun": dry, "images": images}
	os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
	with open(args.out, "w", encoding="utf-8") as handle:
		json.dump(record, handle, indent=2)
		handle.write("\n")
	return record


def main(argv=None):
	parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
	sub = parser.add_subparsers(dest="action", required=True)
	find = sub.add_parser("source-commit")
	find.add_argument("ref")
	find.add_argument("commit", nargs="?", default="HEAD")
	run = sub.add_parser("promote")
	run.add_argument("--out", required=True)
	run.add_argument("--commit", default="HEAD")
	run.add_argument("--tag")
	run.add_argument("--search", type=int, default=40)
	run.add_argument("images", nargs="+")
	args = parser.parse_args(argv)
	try:
		if args.action == "source-commit":
			print(source_commit(args.ref, args.commit))
		else:
			promote(args)
	except Stop as error:
		print("STOP: %s" % error, file=sys.stderr)
		return 1
	return 0


if __name__ == "__main__":
	sys.exit(main())
