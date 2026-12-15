import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"
ACCOUNT = "runner@sample-app.iam.gserviceaccount.com"
LABELS = {"app": "demo", "owner": "team-1", "dept": "eng", "env": "prod"}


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

    def check(self, workflow="deploy", branch="main", valid=True):
        result = self.run_step(
            self.steps[workflow]["Check PLATFORM"], PLATFORM=json.dumps(self.platform),
            BUILD_BACKEND="cloudbuild", GITHUB_REF=f"refs/heads/{branch}", GITHUB_SHA="a" * 40,
        )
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

    def test_deploy_arguments_and_warnings(self):
        for group, key in (("services", "web"), ("jobs", "batch")):
            legacy = dict(self.platform[group][key], name=f"old-{key}")
            del legacy["labels"]
            self.platform[group]["legacy"] = legacy
        plan = self.check()
        (self.root / "release.json").write_text(json.dumps({"app": {"digest": "sha256:" + "a" * 64}}))
        script = self.steps["deploy"]["Deploy services, update jobs, and attach staging evidence"]
        self.assertNotIn("--clear-labels", (WORKFLOWS / "deploy.yml").read_text())
        # Each concurrent gcloud invocation has its own config directory.
        stub = """gcloud() {
          jq -n --args '$ARGS.positional' -- "$@" > "$CLOUDSDK_CONFIG/argv.json"
        }
        """
        result = self.run_step(stub + script, CLOUDSDK_CONFIG=str(self.root / "config"),
                               PROJECT=plan["project"], REGION=plan["region"], REGISTRY=plan["registry"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = [json.loads(path.read_text()) for path in self.root.glob("gcloud-*/argv.json")]
        self.assertEqual(len(calls), 4)
        for group, command, name, owner, legacy in (
            ("services", ["run", "deploy"], "demo", "team-1", "old-web"),
            ("jobs", ["run", "jobs", "update"], "demo-job", "ops", "old-batch"),
        ):
            for target in (name, legacy):
                args, = [call for call in calls if call[:len(command) + 1] == [*command, target]]
                label_flags = [arg for arg in args if arg.startswith(("--update-labels=", "--remove-labels="))]
                self.assertEqual(label_flags, [
                    f"--update-labels=app=demo,dept=eng,env=prod,owner={owner}",
                    "--remove-labels=team,tier,cost-center,stack",
                ] if target == name else [])
            self.assertIn(f"::warning::PLATFORM.{group}[legacy].labels missing", result.stdout)
        self.assertEqual(result.stdout.count("::warning::"), 2)
