"""Publish inspected OCI bytes and promote a merged candidate without rebuilding."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from build.inspect_oci import inspect


REPOSITORY = "intrusiveai/attack_harness"
IMAGE = "ghcr.io/" + REPOSITORY
PLATFORMS = ("linux/amd64", "linux/arm64")
MARKER = "<!-- attack-harness-candidate/v1 -->"
QA_PENDING = ["native-runtime", "live-provider-target-integration", "full-host-matrix"]


def version_for(branch):
    version = branch.removeprefix("candidate-")
    if not branch.startswith("candidate-") or not re.fullmatch(
            r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-[0-9A-Za-z.-]+)?", version):
        raise ValueError("expected candidate-vMAJOR.MINOR.PATCH (optional prerelease suffix)")
    if len(version) > 64:
        raise ValueError("candidate version is too long for registry tags")
    if "-" in version:
        for identifier in version.split("-", 1)[1].split("."):
            if not identifier or (identifier.isdigit() and len(identifier) > 1 and identifier[0] == "0"):
                raise ValueError("invalid SemVer prerelease identifier")
    return version


def context(event, name, ref, sha, repository):
    result = dict(mode="ignore", version="", branch="", source=sha, pr="")
    if name == "pull_request" and event["action"] == "closed":
        result["mode"] = "ignore"
        pr = event["pull_request"]
        if (pr["merged"] and pr["base"]["ref"] == "main"
                and pr["head"]["ref"].startswith("candidate-v")
                and pr["head"]["repo"]["full_name"] == repository == REPOSITORY):
            result.update(mode="promote", version=version_for(pr["head"]["ref"]),
                          branch=pr["head"]["ref"], source=pr["head"]["sha"], pr=str(pr["number"]))
    elif name == "pull_request" and event["action"] in ("opened", "synchronize", "reopened"):
        result["mode"] = "verify"
    elif name in ("push", "workflow_dispatch") and ref.startswith("refs/heads/candidate-v"):
        if event.get("deleted"):
            result["mode"] = "ignore"
        elif repository == REPOSITORY:
            branch = ref.removeprefix("refs/heads/")
            result.update(mode="publish", version=version_for(branch), branch=branch)
    elif name == "workflow_dispatch":
        result["mode"] = "verify"
    return result


def run(*command):
    result = subprocess.run(command, capture_output=True)
    if result.returncode:
        raise RuntimeError(f"{command[0]} failed: {result.stderr.decode(errors='replace')}")
    return result.stdout


def digest(raw):
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, separators=(",", ":")) + "\n")


def release_notes(version, root=Path(".")):
    """Read reviewed notes from the selected product tree, never a moving draft."""
    version_for("candidate-" + version)
    path = root / "release-notes" / (version + ".md")
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"reviewed release notes required at release-notes/{version}.md")
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("release notes must be UTF-8") from error
    if not text.strip() or "\0" in text:
        raise ValueError("release notes must be nonempty UTF-8 text without NUL bytes")
    return path, raw


def release_evidence(github, tag, release, directory):
    # Candidates carry evidence in the body. Final releases retain it as an
    # asset so their body is the exact reviewed text, with no reserved markup.
    if release["prerelease"]:
        if not release["body"].startswith(MARKER + "\n"):
            raise ValueError("catalog publication requires a managed candidate")
        return json.loads(release["body"].removeprefix(MARKER + "\n"))
    return github.download_evidence(tag, directory)


class GitHub:
    def api(self, path, method="GET", data=None, missing=False):
        command = ["gh", "api", f"repos/{REPOSITORY}/{path}", "--method", method]
        if data is not None:
            command += ["--input", "-"]
        result = subprocess.run(command, input=json.dumps(data) if data is not None else None,
                                text=True, capture_output=True)
        if result.returncode:
            if missing and "(HTTP 404)" in result.stderr:
                return None
            raise RuntimeError(f"GitHub {method} {path} failed: {result.stderr}")
        return json.loads(result.stdout) if result.stdout.strip() else None

    def release(self, tag):
        return self.api("releases/tags/" + tag, missing=True)

    def download_entry(self, tag, directory):
        directory.mkdir(parents=True, exist_ok=True)
        run("gh", "release", "download", tag, "--repo", REPOSITORY,
            "--pattern", "release-index-entry.json", "--dir", str(directory), "--clobber")
        return json.loads((directory / "release-index-entry.json").read_bytes())

    def download_evidence(self, tag, directory):
        directory.mkdir(parents=True, exist_ok=True)
        run("gh", "release", "download", tag, "--repo", REPOSITORY,
            "--pattern", "candidate.json", "--dir", str(directory), "--clobber")
        raw = (directory / "candidate.json").read_bytes()
        assets = self.release(tag)["assets"]
        matches = [asset for asset in assets if asset["name"] == "candidate.json"]
        if len(matches) != 1 or matches[0].get("digest") != digest(raw):
            raise ValueError("downloaded release evidence differs from uploaded asset digest")
        return json.loads(raw)

    def create_release(self, tag, source, metadata, files, prerelease, notes=None):
        body = notes.decode("utf-8") if notes is not None else MARKER + "\n" + json.dumps(metadata)
        ref = self.api("git/ref/tags/" + tag, missing=True)
        if ref:
            if ref["object"]["sha"] != source:
                raise ValueError("existing release tag points to different source")
        else:
            self.api("git/refs", "POST", {"ref": "refs/tags/" + tag, "sha": source})
        release = self.release(tag)
        if release and release.get("body") != body:
            raise ValueError("refusing to replace different release evidence")
        if not release:
            release = self.api("releases", "POST", {
                "tag_name": tag, "name": "Attack Harness " + tag, "body": body,
                "draft": True, "prerelease": prerelease, "make_latest": "false"})
        if release["draft"]:
            run("gh", "release", "upload", tag, *map(str, files), "--clobber", "--repo", REPOSITORY)
            assets = self.api(f"releases/{release['id']}/assets?per_page=100")
            actual = {a["name"]: a.get("digest") for a in assets if a["state"] == "uploaded"}
            if actual != {f.name: digest(f.read_bytes()) for f in files}:
                raise ValueError("uploaded evidence does not match local bytes")
            release = self.api(f"releases/{release['id']}", "PATCH", {
                "draft": False, "prerelease": prerelease, "make_latest": "false"})
        return release


class Registry:
    def raw(self, reference):
        return run("skopeo", "inspect", "--raw", "docker://" + reference)

    def copy(self, source, tag):
        run("skopeo", "copy", "--all", "--preserve-digests", source, "docker://" + IMAGE + ":" + tag)

    def combine(self, references, tag, source, version, evidence_tag):
        run("docker", "buildx", "imagetools", "create", "--tag", IMAGE + ":" + tag,
            "--annotation", "index:org.opencontainers.image.revision=" + source,
            "--annotation", "index:org.opencontainers.image.version=" + version,
            "--annotation", "index:ai.intrusive.evidence-tag=" + evidence_tag, *references)
        return self.raw(IMAGE + ":" + tag)


def check_reports(directory):
    """Re-inspect the archives that will be uploaded; bind the other gates to them."""
    reports, files = [], []
    for platform in PLATFORMS:
        prefix = directory / ("attack-harness-" + platform.replace("/", "-"))
        archive = Path(str(prefix) + ".oci.tar")
        paths = [Path(str(prefix) + suffix) for suffix in
                 (".build-report.json", ".inspection-report.json", ".rebuild-comparison.json")]
        report, inspection, rebuild = [json.loads(p.read_bytes()) for p in paths]
        if report != inspect(archive, platform, Path("build/contract-lock.json")):
            raise ValueError("archive differs from its build report")
        if (inspection["status"] != "passed" or inspection["platform"] != platform
                or inspection["native_platform"] is not True
                or inspection["oci_config_digest"] != report["oci"]["image_digest"]
                or inspection["layer_digests"] != report["oci"]["layer_digests"]
                or inspection["compatibility_digest"] != report["compatibility"]["digest"]
                or inspection["operator_local_compatibility"] != "passed"
                or inspection["operator_stopped_image_inspection"] != "passed"
                or inspection["inspection_container_cleanup"] != "passed"):
            raise ValueError("stopped-image inspection does not match the published bytes")
        if (rebuild["platform"] != platform or rebuild["runtime_identity"] != "identical"
                or rebuild["runtime_comparisons"] != {
                    "image_digest": True, "manifest_digest": True, "layer_digests": True}):
            raise ValueError("runtime reproducibility gate failed")
        if inspection["contract"] != report["contract"]:
            raise ValueError("inspection used a different approved interface")
        reports.append(report)
        files.extend(paths)
    if reports[0]["contract"] != reports[1]["contract"]:
        raise ValueError("platform contracts differ")
    return reports, files


def validate_contract_version(value):
    if (not isinstance(value, str) or len(value) > 128
            or not re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", value)):
        raise ValueError("contract_package_version must be exact major.minor.patch (maximum 128 characters)")
    return value


def contract_version(platforms):
    """Read the retained verified image identities, never the current source lock."""
    if len(platforms) != 2 or {p["platform"] for p in platforms} != set(PLATFORMS):
        raise ValueError("contract evidence requires both platforms")
    pins = []
    for platform in platforms:
        pin = platform.get("contract", {})
        version = validate_contract_version(pin.get("package_version"))
        package_digest = pin.get("package_digest")
        if not isinstance(package_digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", package_digest):
            raise ValueError("invalid image contract package digest")
        compatibility = platform["compatibility"]
        raw = compatibility["raw"].encode("utf-8")
        record = json.loads(raw)
        if (digest(raw) != compatibility["digest"] or record != compatibility["record"]
                or record["platform"] != platform["platform"]
                or record["contract_package_version"] != version
                or record["contract_package_digest"] != package_digest):
            raise ValueError("image contract evidence differs from embedded compatibility")
        pins.append((version, package_digest))
    if pins[0] != pins[1]:
        raise ValueError("platform contracts differ")
    return pins[0][0]


def gateway_compatibility(platforms):
    """The model gateway file: the SHA-256 of the system prompt the image ships.

    The digest is the one each platform's build inspection verified against the
    image's own share/default-system-prompt.txt, so a candidate and its
    promotion produce the same bytes.
    """
    digests = {p.get("prompt", {}).get("digest") for p in platforms}
    if len(platforms) != 2 or len(digests) != 1:
        raise ValueError("platform images must ship one identical system prompt; found " + repr(sorted(map(str, digests))))
    prompt = digests.pop()
    if not isinstance(prompt, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", prompt):
        raise ValueError("build evidence lacks the shipped system prompt's SHA-256; rebuild the candidate")
    return json.dumps({"prompts": [prompt.removeprefix("sha256:")], "schema_version": 1, "tools": {}},
                      sort_keys=True, separators=(",", ":"))


def catalog_entry(version, image_digest, contract_package_version, promoted=False):
    return {"version": version, "latest": True, "image": IMAGE + ":" + version,
            "tags": ["release"] if promoted else ["rc"], "digest": image_digest,
            "contract_package_version": validate_contract_version(contract_package_version)}


def publish(github, registry, directory, branch, source, run_id, gate_status):
    version = version_for(branch)
    if not re.fullmatch(r"[0-9a-f]{40}", source) or not re.fullmatch(r"[0-9]+\.[0-9]+", run_id):
        raise ValueError("invalid source or run identity")
    if gate_status != "success":
        raise ValueError("both native build jobs must succeed before candidate publication")
    if github.api("git/ref/tags/" + version, missing=True):
        raise ValueError("version has been frozen for promotion; use a new candidate version")
    reports, files = check_reports(directory)
    package_version = contract_version(reports)
    gateway_compatibility(reports)
    tag = version + "-candidate." + run_id
    references = []
    for report in reports:
        platform_tag = tag + "-" + report["platform"].replace("/", "-")
        archive = directory / report["archive"]["path"]
        registry.copy("oci-archive:" + str(archive), platform_tag)
        if digest(registry.raw(IMAGE + ":" + platform_tag)) != report["oci"]["index_digest"]:
            raise ValueError("registry changed the inspected platform index")
        references.append(IMAGE + "@" + report["oci"]["index_digest"])
    raw = registry.combine(references, tag, source, version, tag)
    index = json.loads(raw)
    expected = {r["oci"][key] for r in reports for key in ("manifest_digest", "attestation_manifest_digest")}
    if {m["digest"] for m in index["manifests"]} != expected or len(index["manifests"]) != 4:
        raise ValueError("combined index did not preserve both platforms and attestations")
    image_digest = digest(raw)
    evidence = {"source_commit": source, "version": version, "index_digest": image_digest,
                "evidence_tag": tag, "build_status": gate_status,
                "qa_pending": QA_PENDING,
                "build_run_id": run_id.split(".")[0], "build_run_attempt": run_id.split(".")[1],
                "platforms": [{"platform": r["platform"], **r["oci"],
                               "contract": r["contract"], "prompt": r["prompt"],
                               "compatibility": r["compatibility"]} for r in reports]}
    handoff, record = directory / "release-index-entry.json", directory / "candidate.json"
    # Catalog immutable candidate versions so delayed publication cannot replace
    # a newer build's entry or disagree with the rolling branch-version tag.
    write_json(handoff, catalog_entry(tag, image_digest, package_version))
    write_json(record, evidence)
    github.create_release(tag, source, evidence, files + [handoff, record], prerelease=True)
    # workflow_dispatch runs even with GITHUB_TOKEN; tag-push events do not.
    github.api("actions/workflows/publish-catalog.yml/dispatches", "POST", {"ref": tag})
    # Keep every run's immutable evidence; only the current branch head moves the rolling tag.
    branch_ref = github.api("git/ref/heads/" + branch, missing=True)
    if branch_ref is None:
        raise ValueError("candidate branch was deleted before publication; restore it and rerun")
    if branch_ref["object"]["sha"] != source:
        return "superseded; immutable candidate published without moving version tag"
    registry.copy("docker://" + IMAGE + "@" + image_digest, version)
    if digest(registry.raw(IMAGE + ":" + version)) != image_digest:
        raise ValueError("version tag differs from the published candidate")
    return "candidate image published; catalog workflow dispatched at " + tag


def promote(github, registry, number, directory, notes_root=Path(".")):
    pr = github.api("pulls/" + str(number))
    if (not pr["merged"] or pr["base"]["ref"] != "main"
            or pr["head"]["repo"]["full_name"] != REPOSITORY):
        raise ValueError("promotion requires a merged same-repository candidate PR into main")
    version, source = version_for(pr["head"]["ref"]), pr["head"]["sha"]
    raw = registry.raw(IMAGE + ":" + version)
    annotations = json.loads(raw).get("annotations", {})
    if annotations.get("org.opencontainers.image.revision") != source or annotations.get("org.opencontainers.image.version") != version:
        raise ValueError("version tag was not built from the merged candidate head; finish its build and rerun")
    tag = annotations.get("ai.intrusive.evidence-tag", "")
    if not re.fullmatch(re.escape(version) + r"-candidate\.[0-9]+\.[0-9]+", tag):
        raise ValueError("candidate has no valid evidence tag")
    release = github.release(tag)
    if not release or release["draft"] or not release["body"].startswith(MARKER + "\n"):
        raise ValueError("candidate evidence is missing or incomplete")
    evidence = json.loads(release["body"].removeprefix(MARKER + "\n"))
    image_digest = digest(raw)
    if (evidence["source_commit"] != source or evidence["index_digest"] != image_digest
            or evidence["version"] != version or evidence["evidence_tag"] != tag
            or github.api("git/ref/tags/" + tag)["object"]["sha"] != source):
        raise ValueError("candidate evidence identity mismatch")
    source_tree = github.api("git/commits/" + source)["tree"]["sha"]
    merge_tree = github.api("git/commits/" + pr["merge_commit_sha"])["tree"]["sha"]
    if source_tree != merge_tree:
        raise ValueError("merge changed the candidate tree; merge main into the candidate and rebuild first")
    # An old promotion rerun must not roll latest back after a subsequent main merge.
    if github.api("git/ref/heads/main")["object"]["sha"] != pr["merge_commit_sha"]:
        raise ValueError("main has advanced; refusing stale promotion")
    verify_candidate_build(github, tag, source, evidence)
    package_version = contract_version(evidence["platforms"])
    candidate_entry = github.download_entry(tag, directory)
    if candidate_entry != catalog_entry(tag, image_digest, package_version):
        raise ValueError("candidate catalog entry differs from the verified image contract or identity")
    notes_path, notes = release_notes(version, notes_root)
    directory.mkdir(parents=True, exist_ok=True)
    handoff, record = directory / "release-index-entry.json", directory / "candidate.json"
    write_json(handoff, catalog_entry(version, image_digest, package_version, promoted=True))
    # The merged PR is the maintainer's QA sign-off; retain its identity and
    # description, including the actual QA results/links entered before merging.
    promotion = {"pull_request": number, "merge_commit": pr["merge_commit_sha"],
                 "qa_evidence_url": pr["html_url"], "qa_notes": pr.get("body") or "",
                 "release_notes_sha256": hashlib.sha256(notes).hexdigest()}
    existing = github.release(version)
    if existing:
        previous = release_evidence(github, version, existing, directory)
        if {k: v for k, v in previous.items() if k != "promotion"} != evidence:
            raise ValueError("existing final release differs from candidate evidence")
        if (previous["promotion"].get("release_notes_sha256") != promotion["release_notes_sha256"]
                or existing["body"] != notes.decode("utf-8")):
            raise ValueError("refusing to replace final release notes")
        # Preserve the original QA notes on retries even if the PR was later edited.
        promotion["qa_notes"] = previous["promotion"]["qa_notes"]
    evidence["promotion"] = promotion
    write_json(record, evidence)
    # Upload the same snapshot used for the body and retained hash.
    notes_path = directory / notes_path.name
    notes_path.write_bytes(notes)
    # The stable tag freezes this version before latest changes, including across retries.
    github.create_release(version, source, evidence, [handoff, record, notes_path],
                          prerelease=False, notes=notes)
    registry.copy("docker://" + IMAGE + "@" + image_digest, "latest")
    if digest(registry.raw(IMAGE + ":latest")) != image_digest:
        raise ValueError("latest does not resolve to the candidate index")
    github.api("actions/workflows/publish-catalog.yml/dispatches", "POST", {"ref": version})
    return "qualified candidate promoted to latest; final catalog workflow dispatched at " + version


def catalog_context(github, registry, tag, source, directory, notes_root=Path(".")):
    """Publish only a generated entry bound to its tagged image and QA sign-off."""
    release = github.release(tag)
    if not release or release["draft"]:
        raise ValueError("catalog publication requires a public managed release")
    evidence = release_evidence(github, tag, release, directory)
    version_for("candidate-" + evidence["version"])
    if (evidence["source_commit"] != source
            or github.api("git/ref/tags/" + tag)["object"]["sha"] != source):
        raise ValueError("catalog release source differs from the selected tag")
    promoted = tag == evidence["version"]
    notes_file = ""
    if promoted:
        if release["prerelease"]:
            raise ValueError("final catalog entry requires a promoted release")
        promotion = evidence["promotion"]
        pr = github.api("pulls/" + str(promotion["pull_request"]))
        if (not pr["merged"] or pr["base"]["ref"] != "main"
                or pr["head"]["repo"]["full_name"] != REPOSITORY
                or pr["head"]["sha"] != source
                or version_for(pr["head"]["ref"]) != tag
                or pr["merge_commit_sha"] != promotion["merge_commit"]
                or pr["html_url"] != promotion["qa_evidence_url"]):
            raise ValueError("final catalog entry lacks the merged candidate QA sign-off")
        candidate = github.release(evidence["evidence_tag"])
        if not candidate or candidate["draft"] or not candidate["body"].startswith(MARKER + "\n"):
            raise ValueError("promoted candidate evidence is unavailable")
        original = json.loads(candidate["body"].removeprefix(MARKER + "\n"))
        if {k: v for k, v in evidence.items() if k != "promotion"} != original:
            raise ValueError("promotion changed the candidate evidence or image identity")
        _, notes = release_notes(tag, notes_root)
        if (promotion.get("release_notes_sha256") != hashlib.sha256(notes).hexdigest()
                or release["body"] != notes.decode("utf-8")):
            raise ValueError("release notes differ from the promoted reviewed bytes")
        notes_file = "release-notes/" + tag + ".md"
    elif (not release["prerelease"] or tag != evidence["evidence_tag"]
          or tag != evidence["version"] + "-candidate." + evidence["build_run_id"] + "." + evidence["build_run_attempt"]):
        raise ValueError("catalog candidate tag differs from its build evidence")
    verify_candidate_build(github, evidence["evidence_tag"], source, evidence)
    package_version = contract_version(evidence["platforms"])
    entry = github.download_entry(tag, directory)
    if entry != catalog_entry(tag, evidence["index_digest"], package_version, promoted=promoted):
        raise ValueError("catalog entry differs from the released image identity or lifecycle stage")
    if digest(registry.raw(entry["image"])) != entry["digest"]:
        raise ValueError("public image tag differs from the catalog digest")
    return {"entry_json": json.dumps(entry, separators=(",", ":")), "notes_file": notes_file,
            "gateway_json": gateway_compatibility(evidence["platforms"])}


def verify_candidate_build(github, tag, source, evidence):
    """Retain source and build-gate checks without remote compatibility records."""
    version = evidence["version"]
    version_for("candidate-" + version)
    run_id, attempt = evidence["build_run_id"], evidence["build_run_attempt"]
    if (not re.fullmatch(r"[0-9]+", run_id) or not re.fullmatch(r"[0-9]+", attempt)
            or tag != version + "-candidate." + run_id + "." + attempt
            or evidence["source_commit"] != source or evidence["evidence_tag"] != tag
            or evidence["build_status"] != "success"):
        raise ValueError("invalid candidate build identity")
    build_run = github.api("actions/runs/" + run_id)
    if (build_run["head_sha"] != source or build_run["head_branch"] != "candidate-" + version
            or build_run["path"] != ".github/workflows/verify.yml"
            or build_run["event"] not in ("push", "workflow_dispatch")):
        raise ValueError("evidence does not identify a candidate build workflow")
    # Rerun-failed-jobs retains successful matrix jobs from earlier attempts.
    # Use the newest execution of each build job at or before this publication.
    gate_jobs = {}
    for number in range(int(attempt), 0, -1):
        jobs = github.api(f"actions/runs/{run_id}/attempts/{number}/jobs?per_page=100")["jobs"]
        for job in jobs:
            if job["name"].startswith("native-platform ("):
                gate_jobs.setdefault(job["name"], job)
        if len(gate_jobs) >= 2:
            break
    gates = list(gate_jobs.values())
    if len(gates) != 2 or any(job["conclusion"] != "success" for job in gates):
        raise ValueError("candidate build gates did not both succeed")
    if len(evidence["platforms"]) != 2 or {p["platform"] for p in evidence["platforms"]} != set(PLATFORMS):
        raise ValueError("candidate evidence requires both platforms")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("context", "publish", "promote", "catalog-context", "check-notes"))
    parser.add_argument("--directory", type=Path, default=Path("dist/publication"))
    parser.add_argument("--branch")
    parser.add_argument("--source")
    parser.add_argument("--pr", type=int)
    parser.add_argument("--gate-status")
    parser.add_argument("--version")
    args = parser.parse_args()
    if args.operation == "check-notes":
        if not args.version:
            parser.error("check-notes requires --version")
        path, _ = release_notes(args.version)
        print("Reviewed notes present: " + str(path))
        return
    if args.operation == "context":
        result = context(json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()),
                         os.environ["GITHUB_EVENT_NAME"], os.environ["GITHUB_REF"],
                         os.environ["GITHUB_SHA"], os.environ["GITHUB_REPOSITORY"])
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            for key, value in result.items():
                if "\n" in value or "\r" in value:
                    raise ValueError("invalid workflow output")
                output.write(f"{key}={value}\n")
        return
    if os.environ["GITHUB_REPOSITORY"] != REPOSITORY:
        raise ValueError("publication is restricted to the canonical repository")
    if args.operation == "catalog-context":
        if not os.environ["GITHUB_REF"].startswith("refs/tags/v"):
            raise ValueError("catalog publication must run from a v* tag")
        result = catalog_context(GitHub(), Registry(), os.environ["GITHUB_REF_NAME"],
                                 os.environ["GITHUB_SHA"], args.directory)
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            for key, value in result.items():
                if "\n" in value or "\r" in value:
                    raise ValueError("invalid workflow output")
                output.write(f"{key}={value}\n")
        return
    if args.operation == "publish":
        if not args.branch or not args.source:
            parser.error("publish requires --branch and --source")
        result = publish(GitHub(), Registry(), args.directory, args.branch, args.source,
                         os.environ["GITHUB_RUN_ID"] + "." + os.environ["GITHUB_RUN_ATTEMPT"], args.gate_status)
    else:
        if not args.pr or args.pr < 1:
            parser.error("promote requires --pr")
        result = promote(GitHub(), Registry(), args.pr, args.directory)
    print(result)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
            summary.write(result + "\n")


if __name__ == "__main__":
    main()
