"""三端三段式版本号、后端 GET /version、发布脚本与发布工作流契约测试。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest

from fastapi.testclient import TestClient
import yaml

from scripts import release_client
from src.adapters.web import WebAdapter
from src.version import SERVER_VERSION

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
CN_TZ = timezone(timedelta(hours=8))


def load_workflow(name: str) -> dict:
    # BaseLoader 将 YAML 1.1 中的 on/off 保留为字符串，符合 GitHub Actions 语法。
    return yaml.load((WORKFLOWS / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


class ReleaseVersioningTest(unittest.TestCase):
    def test_semver_parsing_bump_and_android_version_code(self):
        version = release_client.parse_semver("0.10.0")
        self.assertEqual(str(version), "0.10.0")
        self.assertEqual(version.android_version_code(), 1000)
        self.assertEqual(str(version.bump("patch")), "0.10.1")
        self.assertEqual(version.bump("patch").android_version_code(), 1001)
        self.assertEqual(str(version.bump("minor")), "0.11.0")
        self.assertEqual(str(version.bump("major")), "1.0.0")
        self.assertEqual(version.bump("major").android_version_code(), 10000)

        for bad in ("0.10", "01.0.0", "0.10.0-beta", "v0.10.0"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                release_client.parse_semver(bad)

        with self.assertRaises(ValueError):
            release_client.parse_semver("1.100.0").android_version_code()

    def test_neutral_release_tag_generation_and_validation(self):
        now = datetime(2026, 12, 16, 10, 0, tzinfo=CN_TZ)
        self.assertEqual(release_client.compute_release_tag([], now=now), "release-2026.12.16")
        self.assertEqual(
            release_client.compute_release_tag(["release-2026.12.16"], now=now),
            "release-2026.12.16-2",
        )
        self.assertEqual(
            release_client.compute_release_tag(
                ["release-2026.12.16", "release-2026.12.16-2"], now=now
            ),
            "release-2026.12.16-3",
        )

        release_client.validate_release_tag_format("release-2026.12.16")
        release_client.validate_release_tag_format("release-2026.12.16-2")
        for bad in (
            "v0.10.0",
            "pc-v0.10.0",
            "android-v0.10.0",
            "dev",
            "release-2026.12.16-1",
            "release-2026.13.01",
        ):
            with self.subTest(tag=bad), self.assertRaises(ValueError):
                release_client.validate_release_tag_format(bad)

    def test_repo_version_files_are_internally_consistent(self):
        info = release_client.check_versions()
        self.assertEqual(info["server_version"], SERVER_VERSION)
        self.assertEqual(
            info["android_version_code"],
            release_client.parse_semver(str(info["android_version"])).android_version_code(),
        )


class ReleaseWorkflowTest(unittest.TestCase):
    def test_official_release_triggers_on_neutral_tag_and_builds_both_clients(self):
        workflow = load_workflow("release.yml")
        self.assertEqual(workflow["on"]["push"]["tags"], ["release-*"])
        publish = workflow["jobs"]["publish"]
        self.assertEqual(publish["needs"], ["validate", "checks", "desktop", "android"])
        self.assertEqual(workflow["jobs"]["desktop"]["needs"], ["validate", "checks"])
        self.assertEqual(workflow["jobs"]["android"]["needs"], ["validate", "checks"])

    def test_release_is_published_only_after_both_assets_and_manifests(self):
        steps = load_workflow("release.yml")["jobs"]["publish"]["steps"]
        names = [step.get("name", "") for step in steps]
        upload_assets = names.index("Create or resume a draft release and upload both platform assets")
        upload_manifests = names.index("Generate and attach PC & Android updater manifests")
        publish = names.index("Publish release as Latest after all assets are uploaded")

        self.assertLess(upload_assets, upload_manifests)
        self.assertLess(upload_manifests, publish)
        self.assertIn("--draft=false", steps[publish]["run"])
        self.assertIn("--prerelease=false", steps[publish]["run"])
        self.assertIn("--latest", steps[publish]["run"])
        self.assertIn("--draft --generate-notes", steps[upload_assets]["run"])

    def test_published_release_reuses_manifest_workflow_without_event_name_bug(self):
        release = load_workflow("release.yml")
        update = release["jobs"]["update-manifests"]
        self.assertEqual(update["uses"], "./.github/workflows/publish-update.yml")
        self.assertEqual(update["with"]["tag_name"], "${{ github.ref_name }}")

        manifest = load_workflow("publish-update.yml")
        self.assertIn("workflow_call", manifest["on"])
        job = manifest["jobs"]["update-manifests"]
        self.assertEqual(
            job["env"]["TAG_NAME"],
            "${{ inputs.tag_name || github.event.release.tag_name }}",
        )
        condition = job["if"]
        self.assertIn("inputs.tag_name || github.event.release.tag_name", condition)
        self.assertNotIn("github.event_name == 'workflow_call'", condition)

    def test_dev_prerelease_workflow_runs_after_ci_and_never_marks_latest(self):
        workflow = load_workflow("dev-prerelease.yml")
        self.assertEqual(workflow["on"]["workflow_run"]["workflows"], ["CI"])
        publish = workflow["jobs"]["publish-dev"]
        self.assertEqual(publish["needs"], ["prepare", "desktop", "android"])
        script = "\n".join(step.get("run", "") for step in publish["steps"])
        self.assertIn("--prerelease", script)
        self.assertIn("--latest=false", script)
        self.assertIn("--clobber", script)


def test_get_version_endpoint_returns_server_version(tmp_path, monkeypatch):
    from tests._memory_event_store import MemoryEventStore

    monkeypatch.delenv("ASSISTANT_MIN_PC_VERSION", raising=False)
    monkeypatch.delenv("ASSISTANT_MIN_ANDROID_VERSION", raising=False)
    adapter = WebAdapter(MemoryEventStore(tmp_path), asyncio.Queue(), assets_root=tmp_path)
    adapter.api_token = "test-token"
    client = TestClient(adapter.app)

    resp = client.get("/version", headers={"Authorization": "Bearer test-token"})
    assert resp.status_code == 200
    assert resp.json() == {
        "version": SERVER_VERSION,
        "min_pc_version": "",
        "min_android_version": "",
    }


if __name__ == "__main__":
    unittest.main()
