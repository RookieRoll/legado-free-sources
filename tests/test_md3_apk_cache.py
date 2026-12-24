import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import md3_apk_cache as cache

CONFIG_FILES = {
    ".github/scripts/source-browser-test.init.gradle": "// init\n",
    "app/build.gradle": "// app build\n",
    "app/google-services.json": "{}\n",
    "build.gradle": "// root build\n",
    "gradle.properties": "org.gradle.jvmargs=-Xmx6g\n",
    "gradle/libs.versions.toml": "[versions]\nkotlin = \"2.4.21\"\n",
    "gradle/wrapper/gradle-wrapper.properties": "distributionUrl=gradle-8.14.4-bin.zip\n",
    "modules/book/build.gradle": "// book module\n",
    "modules/rhino/build.gradle": "// rhino module\n",
    "settings.gradle": "rootProject.name = 'fixture'\n",
}
GRADLE_TASKS = ":app:assembleAppDebug :app:assembleAppDebugAndroidTest"
GRADLE_ARGS = (
    "--init-script .github/scripts/source-browser-test.init.gradle "
    "--no-daemon --no-configuration-cache"
)


def write_apk(path: Path, marker: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("AndroidManifest.xml", b"manifest-" + marker)
        archive.writestr("classes.dex", b"dex-" + marker)


def make_repos(tmp: Path):
    repo = tmp / "repo"
    (repo / "ci" / "md3-pilot").mkdir(parents=True)
    (repo / cache.PATCH_REL).write_text("patch-v1\n", encoding="utf-8")
    (repo / cache.TEST_REL).write_text("class PilotTest\n", encoding="utf-8")

    upstream = tmp / "upstream"
    upstream.mkdir()
    for rel, text in CONFIG_FILES.items():
        path = upstream / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (upstream / "app" / "src" / "main").mkdir(parents=True)
    (upstream / "app" / "src" / "main" / "Source.kt").write_text("// source\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=upstream, check=True)
    subprocess.run(["git", "config", "user.email", "fixture@example.invalid"], cwd=upstream, check=True)
    subprocess.run(["git", "config", "user.name", "Fixture"], cwd=upstream, check=True)
    subprocess.run(["git", "add", "."], cwd=upstream, check=True)
    subprocess.run(
        ["git", "commit", "--no-gpg-sign", "-q", "-m", "fixture"], cwd=upstream, check=True
    )
    commit = subprocess.check_output(
        ["git", "-C", str(upstream), "rev-parse", "HEAD"], text=True
    ).strip()
    return repo, upstream, commit


def compute(repo, upstream, commit, **overrides):
    values = {
        "jdk": "21",
        "android_platform": "android-36",
        "android_build_tools": "36.0.0",
        "gradle_tasks": GRADLE_TASKS,
        "gradle_args": GRADLE_ARGS,
    }
    values.update(overrides)
    return cache.compute_key(repo, upstream, commit, **values)


class ApkCacheKeyTests(unittest.TestCase):
    def test_key_is_exact_and_book_source_changes_do_not_invalidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, upstream, commit = make_repos(Path(tmp))
            base = compute(repo, upstream, commit)
            self.assertRegex(base, r"^md3-apk-pair-v1-[0-9a-f]{64}$")
            self.assertEqual(base, compute(repo, upstream, commit))

            (repo / "dist").mkdir()
            source = repo / "dist" / "legado-free-text-sources.json"
            source.write_text('{"sources": ["one"]}\n', encoding="utf-8")
            self.assertEqual(base, compute(repo, upstream, commit))
            source.write_text('{"sources": ["changed"]}\n', encoding="utf-8")
            (repo / "SITES.md").write_text("changed catalogue docs\n", encoding="utf-8")
            self.assertEqual(base, compute(repo, upstream, commit))

    def test_patch_test_source_and_tool_arguments_change_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, upstream, commit = make_repos(Path(tmp))
            base = compute(repo, upstream, commit)

            (repo / cache.PATCH_REL).write_text("patch-v2\n", encoding="utf-8")
            changed_patch = compute(repo, upstream, commit)
            self.assertNotEqual(base, changed_patch)

            (repo / cache.TEST_REL).write_text("class PilotTestV2\n", encoding="utf-8")
            changed_test = compute(repo, upstream, commit)
            self.assertNotEqual(changed_patch, changed_test)

            for field in (
                "jdk",
                "android_platform",
                "android_build_tools",
                "gradle_tasks",
                "gradle_args",
            ):
                changed = compute(repo, upstream, commit, **{field: "different"})
                self.assertNotEqual(changed_test, changed, field)

    def test_build_config_and_upstream_commit_changes_invalidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, upstream, commit = make_repos(Path(tmp))
            base = compute(repo, upstream, commit)
            config_paths = cache._build_config_paths(upstream, commit)
            self.assertEqual(sorted(CONFIG_FILES), config_paths)

            build_gradle = upstream / "app" / "build.gradle"
            build_gradle.write_text("// changed app build\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=upstream, check=True)
            subprocess.run(
                ["git", "commit", "--no-gpg-sign", "-q", "-m", "config change"],
                cwd=upstream,
                check=True,
            )
            new_commit = subprocess.check_output(
                ["git", "-C", str(upstream), "rev-parse", "HEAD"], text=True
            ).strip()
            self.assertNotEqual(base, compute(repo, upstream, new_commit))

    def test_rejects_bad_commit_or_wrong_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, upstream, commit = make_repos(Path(tmp))
            with self.assertRaises(cache.CacheError):
                compute(repo, upstream, commit[:12])
            with self.assertRaises(cache.CacheError):
                compute(repo, upstream, "0" * 40)


class ApkCacheResolveTests(unittest.TestCase):
    def resolve_fixture(self, tmp: Path, hit: str, populate: bool = True):
        upstream = tmp / "upstream"
        upstream.mkdir()
        cache_dir = tmp / "pilot-apk-cache"
        if populate:
            write_apk(cache_dir / cache.APP_CACHE_NAME, b"main")
            write_apk(cache_dir / cache.TEST_CACHE_NAME, b"test")
        output = tmp / "github-output.txt"
        valid = cache.resolve_cache(hit, cache_dir, upstream, output)
        text = output.read_text(encoding="utf-8")
        main_out = upstream / cache.MAIN_APK_DIR / cache.CACHED_MAIN_NAME
        test_out = upstream / cache.TEST_APK_DIR / cache.CACHED_TEST_NAME
        return valid, text, cache_dir, main_out, test_out

    def test_valid_hit_skips_compile_and_materializes_pair(self):
        with tempfile.TemporaryDirectory() as tmp:
            valid, output, cache_dir, main_out, test_out = self.resolve_fixture(
                Path(tmp), "true"
            )
            self.assertTrue(valid)
            self.assertIn("valid=true\n", output)
            self.assertTrue(main_out.is_file())
            self.assertTrue(test_out.is_file())
            self.assertEqual((cache_dir / cache.APP_CACHE_NAME).read_bytes(), main_out.read_bytes())
            self.assertEqual((cache_dir / cache.TEST_CACHE_NAME).read_bytes(), test_out.read_bytes())

    def test_miss_or_empty_hit_requires_rebuild_and_clears_staging(self):
        for hit in ("", "false"):
            with self.subTest(hit=hit), tempfile.TemporaryDirectory() as tmp:
                valid, output, cache_dir, main_out, test_out = self.resolve_fixture(
                    Path(tmp), hit
                )
                self.assertFalse(valid)
                self.assertIn("valid=false\n", output)
                self.assertFalse(cache_dir.exists())
                self.assertFalse(main_out.exists())
                self.assertFalse(test_out.exists())

    def test_corrupt_missing_or_invalid_cached_pair_falls_back_to_rebuild(self):
        for scenario in ("missing_main", "missing_test", "corrupt_main", "corrupt_test", "no_dex"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cache_dir = root / "pilot-apk-cache"
                write_apk(cache_dir / cache.APP_CACHE_NAME, b"main")
                write_apk(cache_dir / cache.TEST_CACHE_NAME, b"test")
                if scenario == "missing_main":
                    (cache_dir / cache.APP_CACHE_NAME).unlink()
                elif scenario == "missing_test":
                    (cache_dir / cache.TEST_CACHE_NAME).unlink()
                elif scenario == "corrupt_main":
                    (cache_dir / cache.APP_CACHE_NAME).write_bytes(b"not a zip")
                elif scenario == "corrupt_test":
                    data = (cache_dir / cache.TEST_CACHE_NAME).read_bytes()
                    (cache_dir / cache.TEST_CACHE_NAME).write_bytes(data[: len(data) // 2])
                elif scenario == "no_dex":
                    with zipfile.ZipFile(cache_dir / cache.TEST_CACHE_NAME, "w") as archive:
                        archive.writestr("AndroidManifest.xml", b"manifest")
                upstream = root / "upstream"
                upstream.mkdir()
                output = root / "github-output.txt"
                self.assertFalse(cache.resolve_cache("true", cache_dir, upstream, output))
                self.assertIn("valid=false\n", output.read_text(encoding="utf-8"))
                self.assertFalse(cache_dir.exists())
                self.assertFalse(any((upstream / "app").rglob("*.apk")))

    def test_restore_exception_output_is_treated_as_miss(self):
        with tempfile.TemporaryDirectory() as tmp:
            valid, output, cache_dir, main_out, test_out = self.resolve_fixture(
                Path(tmp), ""
            )
            self.assertFalse(valid)
            self.assertIn("valid=false\n", output)
            self.assertFalse(cache_dir.exists())
            self.assertFalse(main_out.exists())
            self.assertFalse(test_out.exists())


class ApkCacheStageTests(unittest.TestCase):
    def make_built(self, tmp: Path):
        upstream = tmp / "upstream"
        main_dir = upstream / cache.MAIN_APK_DIR
        test_dir = upstream / cache.TEST_APK_DIR
        main = main_dir / "legado_3.26122416-app-debug.apk"
        test = test_dir / "legado_3.26122416-app-debug-androidTest.apk"
        write_apk(main, b"main-built")
        write_apk(test, b"test-built")
        (main_dir / "build.log").write_text("not cacheable", encoding="utf-8")
        (test_dir / "build.log").write_text("not cacheable", encoding="utf-8")
        return upstream, upstream / "pilot-apk-cache", main, test

    def test_stage_copies_only_verified_pair(self):
        with tempfile.TemporaryDirectory() as tmp:
            upstream, cache_dir, main, test = self.make_built(Path(tmp))
            cache.stage_built_pair(upstream, cache_dir)
            self.assertEqual(
                sorted(path.name for path in cache_dir.iterdir()),
                sorted([cache.APP_CACHE_NAME, cache.TEST_CACHE_NAME]),
            )
            self.assertEqual((cache_dir / cache.APP_CACHE_NAME).read_bytes(), main.read_bytes())
            self.assertEqual((cache_dir / cache.TEST_CACHE_NAME).read_bytes(), test.read_bytes())

    def test_stage_rejects_missing_corrupt_or_ambiguous_outputs(self):
        for scenario in ("missing_test", "corrupt_main", "multiple_main", "missing_test_dir"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                upstream, cache_dir, main, test = self.make_built(Path(tmp))
                if scenario == "missing_test":
                    test.unlink()
                elif scenario == "corrupt_main":
                    main.write_bytes(b"broken")
                elif scenario == "multiple_main":
                    write_apk(main.parent / "second.apk", b"second")
                elif scenario == "missing_test_dir":
                    shutil.rmtree(upstream / cache.TEST_APK_ROOT)
                with self.assertRaises(cache.CacheError):
                    cache.stage_built_pair(upstream, cache_dir)
                self.assertFalse(cache_dir.exists())

    def test_cli_stage_and_resolve_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            upstream, cache_dir, _, _ = self.make_built(Path(tmp))
            tool = ROOT / "tools" / "md3_apk_cache.py"
            result = subprocess.run(
                [
                    sys.executable, "-B", str(tool), "stage",
                    "--upstream", str(upstream), "--cache-dir", str(cache_dir),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            output = Path(tmp) / "github-output.txt"
            result = subprocess.run(
                [
                    sys.executable, "-B", str(tool), "resolve",
                    "--cache-hit", "true", "--cache-dir", str(cache_dir),
                    "--upstream", str(upstream), "--github-output", str(output),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("valid=true\n", output.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
