import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"
ACCOUNT = "runner@sample-app.iam.gserviceaccount.com"
LABELS = {"app": "demo", "owner": "team-1", "dept": "eng", "env": "prod"}
LEGACY = {"team": "old", "tier": "web", "cost-center": "123", "stack": "old"}
LOCATION = "cloud.googleapis.com/location"
CLOUDSQL = "run.googleapis.com/cloudsql-instances"
PROBE_TYPE = "run.googleapis.com/startupProbeType"
NONCE = "client.knative.dev/nonce"
SECRET = {"name": "TOKEN", "valueFrom": {"secretKeyRef": {"name": "bot-token", "key": "2"}}}
DIGEST = "sha256:" + "a" * 64


def live_resource(kind, name, labels):
    # PTP-20518: Terraform already reconciled the resource, but the template is still stale.
    metadata = {"name": name, "namespace": "123", "labels": {
        **labels, LOCATION: "us-east1", "goog-terraform-provisioned": "true", "bot-token-version": "v2",
    }}
    template = {"metadata": {"labels": {
        **LEGACY, "bot-token-version": "v2", "template-only": "keep", NONCE: "previous",
    }}}
    resource = {"kind": kind, "metadata": metadata, "spec": {"template": template}, "status": {}}
    if kind == "Service":
        resource["status"]["latestReadyRevisionName"] = "demo-ready"
        resource["spec"]["traffic"] = [
            {"latestRevision": True, "percent": 70},
            {"revisionName": "demo-ready", "percent": 20},
            {"revisionName": "demo-older", "percent": 10},
            {"tag": "preview", "latestRevision": True},
            {"tag": "stable", "revisionName": "demo-ready", "percent": 0},
        ]
        template["metadata"].update(name="demo-current", annotations={CLOUDSQL: "old", "other": "keep"})
        template["spec"] = {"serviceAccountName": "old", "containers": [
            {"image": "old", "env": [{"name": "STALE", "value": "old"}, SECRET],
             "startupProbe": {"httpGet": {"path": "/old"}}},
            {"image": "sidecar"},
        ]}
    else:
        template["spec"] = {"template": {"spec": {"containers": [
            {"image": "old", "command": ["old"], "args": ["old"]},
        ]}}}
    return resource


def platform_fixture():
    service = {"service_account": ACCOUNT, "env": {}, "url": "https://demo.example.com"}
    return {
        "project": "sample-app",
        "region": "us-east1",
        "registry": "us-east1-docker.pkg.dev/sample-app/demo",
        "service_account": ACCOUNT,
        "workload_identity_provider": "projects/123/locations/global/workloadIdentityPools/pool/providers/github",
        "images": {"app": "Dockerfile"},
        "build_args": {},
        "staging_branch": "stage",
        "services": {
            "web": dict(service, name="demo", environment="production", labels=LABELS.copy()),
            "preview": dict(service, name="demo-stage", environment="staging",
                            labels=dict(LABELS, env="staging")),
        },
        "jobs": {
            "batch": {"name": "demo-job", "image": "app", "command": None, "args": None,
                      "labels": dict(LABELS, owner="ops")},
        },
    }


def workflow_steps(workflow):
    steps = json.loads(subprocess.check_output([
        "yq", "-o=json", f".jobs.{workflow}.steps", WORKFLOWS / f"{workflow}.yml",
    ]))
    return {step["name"]: step.get("run") for step in steps if "name" in step}


class PlatformLabels(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.steps = {name: workflow_steps(name) for name in ("deploy", "rollback")}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.platform = platform_fixture()

    def run_step(self, script, **env):
        return subprocess.run(
            ["bash", "-eo", "pipefail", "-c", script], cwd=self.root,
            env={"PATH": os.environ["PATH"], "RUNNER_TEMP": str(self.root),
                 "GITHUB_OUTPUT": str(self.root / "output"), **env},
            capture_output=True, text=True,
        )

    def run_check(self, workflow, branch="main", **env):
        return self.run_step(
            self.steps[workflow]["Check PLATFORM"], **env,
            BUILD_BACKEND="cloudbuild", GITHUB_REF=f"refs/heads/{branch}", GITHUB_SHA="a" * 40,
        )

    def check(self, workflow="deploy", branch="main", valid=True):
        result = self.run_check(workflow, branch, PLATFORM=json.dumps(self.platform))
        plan = (self.root / "plan.json").read_text()
        if not valid:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("::error::PLATFORM.", result.stderr)
            self.assertEqual(plan, "")
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(plan)

    def test_pre_auth(self):
        for steps in self.steps.values():
            names = list(steps)
            self.assertLess(names.index("Check PLATFORM"), names.index("Sign in to Google Cloud"))

    def test_unconfigured_platform(self):
        summary = self.root / "summary"
        for workflow in self.steps:
            for value in (None, "", " \n\t "):
                with self.subTest(workflow=workflow, value=value):
                    summary.write_text("Previous note\n")
                    env = {} if value is None else {"PLATFORM": value}
                    result = self.run_check(workflow, GITHUB_STEP_SUMMARY=str(summary), **env)
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stderr, "")
                    self.assertNotIn("PLATFORM must hold one JSON object", result.stdout)
                    self.assertTrue(result.stdout.startswith("::error::"))
                    message = result.stdout[len("::error::"):].strip()
                    self.assertIn("has not been set up on Passion's app platform yet", message)
                    self.assertIn("PLATFORM is not configured", message)
                    if workflow == "deploy":
                        self.assertIn("is waiting for Tech Team approval", message)
                        self.assertIn("You don't need to do anything", message)
                        self.assertIn("deploys will run automatically", message)
                    else:
                        self.assertIn("may still be waiting for Tech Team approval", message)
                        self.assertIn("nothing to roll back", message)
                    note = summary.read_text()
                    self.assertTrue(note.startswith("Previous note\n## "))
                    self.assertIn(message, note)
                    self.assertFalse((self.root / "plan.json").exists())
                    self.assertFalse((self.root / "output").exists())

    def test_empty_platform_without_summary(self):
        for workflow in self.steps:
            with self.subTest(workflow=workflow):
                result = self.run_check(workflow, PLATFORM="")
                self.assertEqual(result.returncode, 1)
                self.assertIn("PLATFORM is not configured", result.stdout)
                self.assertEqual(result.stderr, "")

    def test_invalid_platform_json(self):
        summary = self.root / "summary"
        for workflow in self.steps:
            for value in ("{", "[]", "123", "null"):
                with self.subTest(workflow=workflow, value=value):
                    result = self.run_check(workflow, PLATFORM=value, GITHUB_STEP_SUMMARY=str(summary))
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("::error::PLATFORM must hold one JSON object", result.stderr)
                    self.assertFalse(summary.exists())

    def test_configured_platform(self):
        summary = self.root / "summary"
        for workflow in self.steps:
            with self.subTest(workflow=workflow):
                result = self.run_check(workflow, PLATFORM=json.dumps(self.platform),
                                        GITHUB_STEP_SUMMARY=str(summary))
                self.assertEqual(result.returncode, 0, result.stderr)
                for name in ("plan.json", "output"):
                    path = self.root / name
                    self.assertTrue(path.read_text().strip())
                    path.unlink()
                self.assertFalse(summary.exists())

    def test_plans(self):
        self.platform["services"]["web"]["labels"]["app"] = "1" * 63
        prod = self.check()
        self.assertEqual(prod["services"][0]["labels"], self.platform["services"]["web"]["labels"])
        self.assertEqual(prod["jobs"][0]["labels"], self.platform["jobs"]["batch"]["labels"])
        stage = self.check(branch="stage")
        self.assertEqual(stage["services"][0]["labels"], self.platform["services"]["preview"]["labels"])
        self.assertEqual(stage["jobs"], [])
        rollback = self.check("rollback")
        self.assertEqual(rollback["services"], ["demo"])
        self.assertEqual(rollback["jobs"], [{"name": "demo-job", "image": "app"}])

    def test_transition(self):
        for mode in ("absent", "null"):
            with self.subTest(mode=mode):
                for group in ("services", "jobs"):
                    for resource in self.platform[group].values():
                        if mode == "absent":
                            del resource["labels"]
                        else:
                            resource["labels"] = None
                plan = self.check()
                self.assertIsNone(plan["services"][0]["labels"])
                self.assertIsNone(plan["jobs"][0]["labels"])
                self.check("rollback")

    def test_invalid_labels(self):
        invalid = [False, [], "prod", 1]
        for key in LABELS:
            partial = LABELS.copy()
            del partial[key]
            invalid.append(partial)
        for key in ("team", "tier", "cost-center", "stack", "extra"):
            invalid.append({**LABELS, key: "legacy"})
        for key in ("app", "dept", "owner"):
            for value in ("", "-abc", "A", "a b", "a_b", "a:b", "a\n", "a" * 64, 1, None):
                invalid.append({**LABELS, key: value})
        for group, key in (("services", "web"), ("jobs", "batch"), ("services", "preview")):
            resource = self.platform[group][key]
            original = resource["labels"]
            mismatch = "prod" if key == "preview" else "staging"
            cases = [dict(value, env=original["env"]) if isinstance(value, dict) and "env" in value
                     else value for value in invalid]
            cases.extend(dict(original, env=e) for e in ("production", mismatch, "dev", "test"))
            for labels in cases:
                for workflow in self.steps:
                    with self.subTest(workflow=workflow, key=key, labels=labels):
                        resource["labels"] = labels
                        self.check(workflow, valid=False)
            resource["labels"] = original

    def deploy(self, resources, error=None):
        plan = self.check()
        release = {"app": {"digest": DIGEST}, "worker": {"digest": "sha256:" + "b" * 64}}
        (self.root / "release.json").write_text(json.dumps(release))
        for name, resource in resources.items():
            (self.root / f"live-{name}.json").write_text(json.dumps(resource))

        # Record both calls per isolated config and capture the exact file passed to replace.
        stub = """gcloud() {
          jq -cn --args '$ARGS.positional' -- "$@" >> "$CLOUDSDK_CONFIG/calls.jsonl"
          case "$1 $2 $3" in
            "run services describe"|"run jobs describe") cat "$RUNNER_TEMP/live-$4.json" ;;
            "run services replace"|"run jobs replace") cp "$4" "$CLOUDSDK_CONFIG/replacement.json" ;;
            *) return 1 ;;
          esac
        }
        """
        script = self.steps["deploy"]["Deploy services, update jobs, and attach staging evidence"]
        result = self.run_step(stub + script, CLOUDSDK_CONFIG=str(self.root / "config"),
                               PROJECT=plan["project"], REGION=plan["region"], REGISTRY=plan["registry"])
        logs = result.stdout + result.stderr
        calls = list(self.root.glob("gcloud-*/calls.jsonl"))
        self.assertEqual(len(calls), len(resources), logs)
        if error:
            self.assertNotEqual(result.returncode, 0, logs)
            self.assertIn(error, logs)
            for path in calls:
                self.assertEqual([json.loads(line)[2] for line in path.read_text().splitlines()], ["describe"])
            return

        self.assertEqual(result.returncode, 0, logs)
        replacements = {}
        for path in calls:
            describe, replace = map(json.loads, path.read_text().splitlines())
            name = describe[3]
            group = "services" if resources[name]["kind"] == "Service" else "jobs"
            region, project = f"--region={plan['region']}", f"--project={plan['project']}"
            self.assertEqual(describe, ["run", group, "describe", name, region, project, "--format=json"])
            flags = [region, project] if group == "services" else [project]
            prefix = "svc" if group == "services" else "job"
            index = next(i for i, entry in enumerate(plan[group]) if entry["name"] == name)
            manifest = self.root / f"{prefix}-next-{index}.json"
            self.assertEqual(replace, ["run", group, "replace", str(manifest), *flags, "--quiet"])
            replacement = json.loads((path.parent / "replacement.json").read_text())
            self.assertEqual(replacement["metadata"]["name"], name)
            self.assertNotIn("status", replacement)
            self.assertNotIn("namespace", replacement["metadata"])
            self.assertNotIn("name", replacement["spec"]["template"]["metadata"])
            replacements[name] = replacement
        self.assertEqual(replacements.keys(), resources.keys())
        return replacements, result.stdout

    def test_deploy_arguments_and_warnings(self):
        self.assertNotIn("--clear-labels", (WORKFLOWS / "deploy.yml").read_text())
        for script in self.steps["deploy"].values():
            if script:
                self.assertNotIn("${{", script)
        live = {}
        for group, key, kind in (("services", "web", "Service"), ("jobs", "batch", "Job")):
            resource = self.platform[group][key]
            live[resource["name"]] = live_resource(kind, resource["name"], resource["labels"])
            legacy = dict(resource, name=f"old-{key}")
            del legacy["labels"]
            self.platform[group]["legacy"] = legacy
            live[legacy["name"]] = live_resource(kind, legacy["name"], LEGACY)

        replacements, stdout = self.deploy(live)
        nonces = set()
        for name, replacement in replacements.items():
            self.assertEqual(replacement["metadata"]["labels"], live[name]["metadata"]["labels"])
            template_labels = replacement["spec"]["template"]["metadata"]["labels"]
            nonce = template_labels[NONCE]
            self.assertRegex(nonce, "^[a-z0-9]+$")
            self.assertNotEqual(nonce, "previous")
            nonces.add(nonce)
            expected = {"demo": LABELS, "demo-job": dict(LABELS, owner="ops")}.get(name, LEGACY)
            self.assertEqual(template_labels, {
                **expected, "bot-token-version": "v2", "template-only": "keep", NONCE: nonce,
            })
        self.assertEqual(len(nonces), len(live))
        for group in ("services", "jobs"):
            self.assertIn(f"::warning::PLATFORM.{group}[legacy].labels missing; "
                          "skipping FinOps label update until passiondev/apps updates PLATFORM", stdout)
        self.assertEqual(stdout.count("::warning::"), 2)

        self.assertCountEqual(replacements["demo"]["spec"]["traffic"], [
            {"revisionName": "demo-ready", "percent": 90},
            {"revisionName": "demo-older", "percent": 10},
            {"tag": "preview", "latestRevision": True},
            {"tag": "stable", "revisionName": "demo-ready", "percent": 0},
        ])

    def test_service_and_job_settings(self):
        service = live_resource("Service", "demo", LEGACY)
        job = live_resource("Job", "demo-job", LEGACY)
        del job["metadata"]["labels"][LOCATION]
        sql = "sample-app:us-east1:db"
        self.platform["services"]["web"].update(
            health="/ready", cloudsql=sql, env={"Z": "last", "A": "literal $()"},
        )
        self.platform["images"]["worker"] = "worker.Dockerfile"
        self.platform["jobs"]["batch"].update(image="worker", command=["python", "run.py"], args=["a,b", "x y"])
        replacements, _ = self.deploy({"demo": service, "demo-job": job})
        registry = self.platform["registry"]
        for resource, owner in (("demo", "team-1"), ("demo-job", "ops")):
            self.assertEqual(replacements[resource]["metadata"]["labels"], {
                **LABELS, "owner": owner, LOCATION: "us-east1",
                "goog-terraform-provisioned": "true", "bot-token-version": "v2",
            })
        template = replacements["demo"]["spec"]["template"]
        self.assertEqual(template["metadata"]["annotations"], {CLOUDSQL: sql, "other": "keep"})
        self.assertEqual(template["spec"]["serviceAccountName"], ACCOUNT)
        self.assertEqual(template["spec"]["containers"], [
            {"image": f"{registry}/app@{DIGEST}",
             "env": [SECRET, {"name": "A", "value": "literal $()"}, {"name": "Z", "value": "last"}],
             "startupProbe": {"httpGet": {"path": "/ready"}, "periodSeconds": 2,
                              "timeoutSeconds": 2, "failureThreshold": 60}},
            {"image": "sidecar"},
        ])
        execution = replacements["demo-job"]["spec"]["template"]
        self.assertEqual(execution["spec"]["template"]["spec"]["containers"], [
            {"image": f"{registry}/worker@sha256:" + "b" * 64,
             "command": ["python", "run.py"], "args": ["a,b", "x y"]},
        ])

    def test_clear_settings_and_keep_pinned_traffic(self):
        service = live_resource("Service", "demo", LABELS)
        service["spec"]["template"]["metadata"]["labels"][PROBE_TYPE] = "Custom"
        service["spec"]["traffic"] = [{"revisionName": "demo-older", "percent": 100}]
        del service["status"]
        self.platform["jobs"]["empty"] = dict(self.platform["jobs"]["batch"], name="empty", args=[])
        job = live_resource("Job", "demo-job", LABELS)
        del job["spec"]["template"]["metadata"]
        replacements, _ = self.deploy({
            "demo": service, "demo-job": job, "empty": live_resource("Job", "empty", LABELS),
        })
        spec = replacements["demo"]["spec"]
        self.assertEqual(spec["traffic"], service["spec"]["traffic"])
        template = spec["template"]
        self.assertEqual(template["metadata"]["annotations"], {"other": "keep"})
        self.assertNotIn(PROBE_TYPE, template["metadata"]["labels"])
        container = template["spec"]["containers"][0]
        self.assertNotIn("startupProbe", container)
        self.assertEqual(container["env"], [SECRET])
        for name in ("demo-job", "empty"):
            execution = replacements[name]["spec"]["template"]
            self.assertIn(NONCE, execution["metadata"]["labels"])
            self.assertEqual(execution["spec"]["template"]["spec"]["containers"],
                             [{"image": f"{self.platform['registry']}/app@{DIGEST}"}])

    def test_no_ready_revision_prevents_replace(self):
        self.platform["jobs"] = {}
        service = live_resource("Service", "demo", LABELS)
        del service["status"]["latestReadyRevisionName"]
        self.deploy({"demo": service}, error="Service has no ready revision to hold traffic before shifting")

    def test_secret_collision_prevents_replace(self):
        self.platform["jobs"] = {}
        self.platform["services"]["web"]["env"] = {"TOKEN": "literal"}
        self.deploy({"demo": live_resource("Service", "demo", LABELS)}, error="conflicts with a secret")

    def test_missing_service_container_prevents_replace(self):
        self.platform["jobs"] = {}
        service = live_resource("Service", "demo", LABELS)
        service["spec"]["template"]["spec"]["containers"] = []
        self.deploy({"demo": service}, error="Service has no container")

    def test_missing_job_container_prevents_replace(self):
        self.platform["services"] = {}
        job = live_resource("Job", "demo-job", LABELS)
        del job["spec"]["template"]["spec"]["template"]["spec"]["containers"]
        self.deploy({"demo-job": job}, error="Job has no container")
