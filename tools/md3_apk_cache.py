"""Exact cache-key and pair validation helpers for the isolated debug APK cache."""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

SCHEMA = "md3-apk-pair-v1"
PATCH_REL = Path("ci/md3-pilot/upstream-observation.patch")
TEST_REL = Path("ci/md3-pilot/LegadoPilotInstrumentedTest.kt")
MAIN_APK_DIR = Path("app/build/outputs/apk/app/debug")
TEST_APK_ROOT = Path("app/build/outputs/apk/androidTest")
TEST_APK_DIR = TEST_APK_ROOT / "app" / "debug"
APP_CACHE_NAME = "app-debug.apk"
TEST_CACHE_NAME = "app-debug-androidTest.apk"
CACHED_MAIN_NAME = "md3-cache-app-debug.apk"
CACHED_TEST_NAME = "md3-cache-androidTest-debug.apk"
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")


class CacheError(Exception):
    pass


def _git(upstream: Path, *args: str) -> bytes:
    try:
        result = subprocess.run(
            ["git", "-C", str(upstream), *args],
            capture_output=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise CacheError("upstream git inspection failed") from exc
    return result.stdout


def _build_config_paths(upstream: Path, commit: str) -> list[str]:
    names = [
        line.decode("utf-8")
        for line in _git(upstream, "ls-tree", "-r", "--name-only", commit).splitlines()
        if line
    ]
    selected = []
    for name in names:
        path = Path(name)
        if (
            name.endswith(".gradle")
            or name == "gradle.properties"
            or name == "gradle/libs.versions.toml"
            or name == "gradle/wrapper/gradle-wrapper.properties"
            or name == "app/google-services.json"
        ):
            selected.append(name)
    return sorted(selected)


def compute_key(
    repo: Path,
    upstream: Path,
    upstream_commit: str,
    jdk: str,
    android_platform: str,
    android_build_tools: str,
    gradle_tasks: str,
    gradle_args: str,
) -> str:
    if not COMMIT_RE.fullmatch(upstream_commit):
        raise CacheError("upstream commit must be a full lowercase SHA-1")
    head = _git(upstream, "rev-parse", "HEAD").decode("utf-8").strip()
    if head != upstream_commit:
        raise CacheError("upstream checkout does not match pinned commit")
    try:
        patch = (repo / PATCH_REL).read_bytes()
        test_source = (repo / TEST_REL).read_bytes()
    except OSError as exc:
        raise CacheError("required patch or test source is missing") from exc

    config_paths = _build_config_paths(upstream, upstream_commit)
    if not config_paths:
        raise CacheError("upstream build configuration is missing")
    config_digest = hashlib.sha256()
    for path in config_paths:
        content = _git(upstream, "show", f"{upstream_commit}:{path}")
        config_digest.update(path.encode("utf-8"))
        config_digest.update(b"\0")
        config_digest.update(hashlib.sha256(content).digest())
        config_digest.update(b"\n")

    fields = {
        "schema": SCHEMA,
        "upstream_commit": upstream_commit,
        "patch_sha256": hashlib.sha256(patch).hexdigest(),
        "test_source_sha256": hashlib.sha256(test_source).hexdigest(),
        "build_config_sha256": config_digest.hexdigest(),
        "jdk": jdk.strip(),
        "android_platform": android_platform.strip(),
        "android_build_tools": android_build_tools.strip(),
        "gradle_tasks": gradle_tasks.strip(),
        "gradle_args": gradle_args.strip(),
    }
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"))
    return f"{SCHEMA}-{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def verify_apk(path: Path) -> None:
    if not path.is_file() or path.stat().st_size == 0:
        raise CacheError("APK file is missing or empty")
    try:
        with zipfile.ZipFile(path) as archive:
            if archive.testzip() is not None:
                raise CacheError("APK archive is corrupt")
            names = set(archive.namelist())
            if "AndroidManifest.xml" not in names:
                raise CacheError("APK manifest is missing")
            if not any(name.endswith(".dex") for name in names):
                raise CacheError("APK dex payload is missing")
    except CacheError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError, ValueError) as exc:
        raise CacheError("APK archive is unreadable or corrupt") from exc


def verify_pair(app_apk: Path, test_apk: Path) -> None:
    verify_apk(app_apk)
    verify_apk(test_apk)


def _write_output(path: Path, key: str, value: str) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"{key}={value}\n")


def resolve_cache(
    cache_hit: str,
    cache_dir: Path,
    upstream: Path,
    github_output: Path,
) -> bool:
    main_out = upstream / MAIN_APK_DIR / CACHED_MAIN_NAME
    test_out = upstream / TEST_APK_DIR / CACHED_TEST_NAME
    valid = False
    try:
        if cache_hit == "true":
            verify_pair(cache_dir / APP_CACHE_NAME, cache_dir / TEST_CACHE_NAME)
            main_out.parent.mkdir(parents=True, exist_ok=True)
            test_out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(cache_dir / APP_CACHE_NAME, main_out)
            shutil.copyfile(cache_dir / TEST_CACHE_NAME, test_out)
            verify_pair(main_out, test_out)
            valid = True
    except Exception:
        valid = False
    if not valid:
        for path in (main_out, test_out):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        if cache_dir.exists():
            shutil.rmtree(cache_dir, ignore_errors=True)
        print("debug APK cache: miss or invalid; rebuild required")
    else:
        print("debug APK cache: valid pair hit; compilation skipped")
    _write_output(github_output, "valid", "true" if valid else "false")
    return valid


def stage_built_pair(upstream: Path, cache_dir: Path) -> None:
    main_dir = upstream / MAIN_APK_DIR
    test_root = upstream / TEST_APK_ROOT
    if not main_dir.is_dir() or not test_root.is_dir():
        raise CacheError("built debug APK outputs are missing")
    main_apks = sorted(path for path in main_dir.iterdir() if path.is_file() and path.suffix == ".apk")
    test_apks = sorted(path for path in test_root.rglob("*.apk") if path.is_file())
    if len(main_apks) != 1 or len(test_apks) != 1:
        raise CacheError("expected exactly one debug app APK and one instrumentation APK")
    verify_pair(main_apks[0], test_apks[0])
    if cache_dir.exists():
        shutil.rmtree(cache_dir)
    cache_dir.mkdir(parents=True)
    try:
        shutil.copyfile(main_apks[0], cache_dir / APP_CACHE_NAME)
        shutil.copyfile(test_apks[0], cache_dir / TEST_CACHE_NAME)
        verify_pair(cache_dir / APP_CACHE_NAME, cache_dir / TEST_CACHE_NAME)
    except Exception:
        shutil.rmtree(cache_dir, ignore_errors=True)
        raise
    print("debug APK cache: staged verified pair")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)

    key_parser = sub.add_parser("key")
    key_parser.add_argument("--repo", type=Path, required=True)
    key_parser.add_argument("--upstream", type=Path, required=True)
    key_parser.add_argument("--upstream-commit", required=True)
    key_parser.add_argument("--jdk", required=True)
    key_parser.add_argument("--android-platform", required=True)
    key_parser.add_argument("--android-build-tools", required=True)
    key_parser.add_argument("--gradle-tasks", required=True)
    key_parser.add_argument("--gradle-args", required=True)

    resolve_parser = sub.add_parser("resolve")
    resolve_parser.add_argument("--cache-hit", default="")
    resolve_parser.add_argument("--cache-dir", type=Path, required=True)
    resolve_parser.add_argument("--upstream", type=Path, required=True)
    resolve_parser.add_argument("--github-output", type=Path, required=True)

    stage_parser = sub.add_parser("stage")
    stage_parser.add_argument("--upstream", type=Path, required=True)
    stage_parser.add_argument("--cache-dir", type=Path, required=True)

    try:
        args = parser.parse_args(argv)
        if args.command == "key":
            print(compute_key(
                args.repo,
                args.upstream,
                args.upstream_commit,
                args.jdk,
                args.android_platform,
                args.android_build_tools,
                args.gradle_tasks,
                args.gradle_args,
            ))
        elif args.command == "resolve":
            resolve_cache(args.cache_hit, args.cache_dir, args.upstream, args.github_output)
        elif args.command == "stage":
            stage_built_pair(args.upstream, args.cache_dir)
    except CacheError as exc:
        print(f"debug APK cache error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
