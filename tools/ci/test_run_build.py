#!/usr/bin/env python3
"""用临时 Git 仓库验证 CI 编排；阶段入口均为桩，不下载或编译。"""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
import zipfile


PROJECT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT / 'tools'))
from ci_dependencies import TOOLCHAIN_KEYS

AK3_ARCHIVE = b"fixture archive\n"
AK3_SHA = hashlib.sha256(AK3_ARCHIVE).hexdigest()
COMMON_SOURCE = "sources/aosp_common_6.12.92_kmi6_2026-09_r22"
PHASES = ("init", "patch", "patch_external", "build")
FIXED_PINS = {
    "BACKPORT_BUNDLE_MANIFEST_SHA256": "1" * 64,
    "BACKPORT_BUNDLE_SHA256": "2" * 64,
    "BACKPORT_BUNDLE_URL": "https://example.invalid/backports.tar.gz",
    "CI_TOOLCHAIN_BUNDLE_SHA256": "3" * 64,
    "CI_TOOLCHAIN_BUNDLE_URL": "https://example.invalid/toolchain.tar.zst",
}
TOOLCHAIN_PATH = "work/tools/toolchain/ci-sm8850-r596125-rust1.97.0-bc39cdb1dc"
SOURCE_CACHES = ("aosp", "stable", "mainline", "kbuild", "clang", "rust", "build_tools")
MAP_RANGE_CMD = "work/cache/kernel/arch/arm64/kernel/pi/.map_range.o.cmd"


class RunBuildTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="luna-ci-run-test-")
        self.addCleanup(temporary.cleanup)
        self.temp = Path(temporary.name)
        self.root = self.temp / "repo"
        (self.root / "tools/ci").mkdir(parents=True)
        shutil.copyfile(PROJECT / "tools/ci/run_build.sh", self.root / "tools/ci/run_build.sh")
        shutil.copyfile(PROJECT / "tools/ci/build_ref.py", self.root / "tools/ci/build_ref.py")
        shutil.copyfile(PROJECT / "tools/ci/notify_telegram.py", self.root / "tools/ci/notify_telegram.py")
        shutil.copyfile(PROJECT / "tools/release_artifacts.py", self.root / "tools/release_artifacts.py")
        for name in ('ci_dependencies.py', 'tree_sha256.py'):
            shutil.copyfile(PROJECT / 'tools' / name, self.root / 'tools' / name)
        (self.root / 'tools/stock_module_exports.py').write_text(
            'import os, sys\nfrom pathlib import Path\n'
            'assert sys.argv[1:] == ["check-input", "--workspace", str(Path.cwd())]\n'
            'sys.exit(int(os.environ.get("MOCK_STOCK_INPUT_RC", "0")))\n')
        archive = self.root / f'work/cache/downloads/ci-dependencies/{AK3_SHA}.tar'
        archive.parent.mkdir(parents=True)
        archive.write_bytes(AK3_ARCHIVE)
        image = self.root / "work/cache/downloads/ota/os4.0.8.0/system_dlkm.img"
        image.parent.mkdir(parents=True)
        image.write_bytes(b"public CI input fixture\n")
        # 只生成公开测试 pin，不读取项目真实 .env 或实际镜像。
        keys = """
CI_TOOLCHAIN_TREE_SHA256 SM8850_C_ARCH SM8850_TUNE_CPU
AOSP_AUTOFDO_PROFILE_SHA256 KSU_MANAGER_APK_SHA256 COMMON_REPO
""".split()
        pins = dict.fromkeys((*keys, *TOOLCHAIN_KEYS), "fixture")
        pins.update({
            "AK3_TEMPLATE_URL": "https://example.invalid/ak3-template.tar.gz",
            "MAGISK_VERSION": "31.1",
            "MAGISK_APK_SHA256": "a" * 64,
            "AK3_ARM64_TOOLS_COMMIT": "b" * 40,
            "AK3_BUSYBOX_SHA256": "c" * 64,
            "AK3_TEMPLATE_SHA256": AK3_SHA,
            "KSU_MANAGER_COMMIT": "f" * 40,
            "KSU_MANAGER_APK_NAME": "KernelSU_fixture_123-release.apk",
            "CI_TOOLCHAIN_PROVENANCE_SHA256": "7" * 64,
            "AK3_TEMPLATE_TREE_SHA256": "9" * 64,
            "ANDROID17_STOCK_SYSTEM_DLKM_URL": "https://example.invalid/system_dlkm.img",
            "ANDROID17_STOCK_SYSTEM_DLKM_IMAGE": image.relative_to(self.root).as_posix(),
            "ANDROID17_STOCK_SYSTEM_DLKM_SIZE": str(image.stat().st_size),
            "ANDROID17_STOCK_SYSTEM_DLKM_SHA256": hashlib.sha256(image.read_bytes()).hexdigest(),
            "BUILD_DIR": "work/cache/kernel",
            "BUILD_ENVIRONMENT_DIR": "work/tools",
            "CI_TOOLCHAIN_NAME": Path(TOOLCHAIN_PATH).name,
            "CI_TOOLCHAIN_TREE_SHA256": "e" * 64,
            "COMMON_SOURCE_DIR": COMMON_SOURCE,
            "COMMON_COMMIT": "d" * 40,
        })
        (self.root / ".env").write_text("".join(f"{key}={value}\n" for key, value in pins.items()))
        (self.root / ".gitignore").write_text("work/\nsources/\nkernel_out/\n")
        (self.root / "patches").mkdir()
        for phase in PHASES:
            (self.root / "patches" / f"{phase}.sh").write_text(
                "set -euo pipefail\n"
                f"printf '%s\\n' {phase} >> \"$MOCK_CALLS\"\n"
                f"if [[ ${{MOCK_FAIL_PHASE:-}} == {phase} ]]; then exit 7; fi\n"
                f"if [[ ${{MOCK_TIMEOUT_PHASE:-}} == {phase} ]]; then exec sleep 10; fi\n"
            )
        with (self.root / 'patches/init.sh').open('a') as stream:
            stream.write('for name in ${MOCK_READY-common manager backports toolchain downloads}; do\n'
                         '  : > "$LUNA_CI_CACHE_READY_DIR/$name"\ndone\n'
                         'exit "${MOCK_COMPONENT_FAILURE:-0}"\n')
        binary = self.temp / "bin/ccache"
        binary.parent.mkdir()
        binary.write_text(
            "#!/usr/bin/env bash\n"
            "if [[ $1 == --show-stats && ${MOCK_CCACHE_FAIL:-} == 1 ]]; then exit 9; fi\n"
            "printf 'fixture ccache %s\\n' \"$1\"\n"
        )
        binary.chmod(0o755)
        # 成功编排所需的最小证据桩；此处不重复测试 Kbuild 规则。
        files = {
            TOOLCHAIN_PATH + '.provenance.json': 'verified by init stub\n',
            'work/cache/ksu-manager/' + 'f' * 40 + '/KernelSU_fixture_123-release.apk': 'official APK fixture',
            'work/tools/magisk/v31.1/Magisk-v31.1.apk': 'Magisk fixture',
            'work/tools/anykernel3/' + 'b' * 40 + '/busybox-arm64': 'BusyBox fixture',
            "work/cache/kernel/scripts/kallsyms": "#!/bin/sh\nexit 0\n",
            "work/cache/kernel/scripts/.kallsyms.cmd": "cc scripts/kallsyms.c\n",
            f"{COMMON_SOURCE}/scripts/kallsyms.c": "token_syms\n",
            f"{COMMON_SOURCE}/.gitignore": "ignored/\n",
            "work/cache/kernel/.config": "CONFIG_CC_OPT_NO_ADDRSIG=y\nCONFIG_CC_OPT_STRICT_FLEX_ARRAYS=y\n",
            MAP_RANGE_CMD: "cc -fno-addrsig -mstrict-align\n",
            "patches/backports/kmi6-2026-09-independent/680-probe-cache.tsv": "fixture\n",
        }
        for name, content in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        (self.root / "work/cache/kernel/scripts/kallsyms").chmod(0o755)
        # 不继承宿主 Git 配置、凭据入口或 shell 启动脚本。
        self.env = {
            **FIXED_PINS,
            "PATH": str(binary.parent) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
            "LC_ALL": "C.UTF-8",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
            "GITHUB_ACTIONS": "true",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_ENV": str(self.temp / "github.env"),
            "GITHUB_OUTPUT": str(self.temp / "github.output"),
            "GITHUB_STEP_SUMMARY": str(self.temp / "summary.md"),
            "CI_RUN_DIR": "work/tmp/ci-123-1",
            "MOCK_CALLS": str(self.root / "work/calls"),
        }
        self.git("init", "-q", "--initial-branch=main")
        self.git("add", ".")
        self.git("-c", "user.name=CI Test", "-c", "user.email=ci@example.invalid",
                 "-c", "core.hooksPath=/dev/null", "commit", "-qm", "test fixture", "--no-gpg-sign")
        self.env["GITHUB_SHA"] = self.git("rev-parse", "HEAD").stdout.strip()
        backports = "work/cache/dependencies/backports-" + FIXED_PINS["BACKPORT_BUNDLE_MANIFEST_SHA256"]
        for path in (backports, TOOLCHAIN_PATH):
            directory = self.root / path
            directory.mkdir(parents=True)
            (directory / "fixture.txt").write_text("verified by init stub\n")
        self.git("-C", COMMON_SOURCE, "init", "-q")
        self.git("-C", COMMON_SOURCE, "add", ".")
        self.git("-C", COMMON_SOURCE, "-c", "user.name=CI Test", "-c", "user.email=ci@example.invalid",
                 "-c", "core.hooksPath=/dev/null", "commit", "-qm", "source fixture", "--no-gpg-sign")

    def git(self, *arguments):
        return subprocess.run(["git", *arguments], cwd=self.root, env=self.env,
                              capture_output=True, text=True, timeout=10, check=True)

    def run_step(self, command, **environment):
        env = {**self.env, "CI_BUILD_DEADLINE": str(int(time.time()) + 30), **environment}
        return subprocess.run(["bash", "tools/ci/run_build.sh", command], cwd=self.root,
                              env=env, capture_output=True, text=True, timeout=10)

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def read_assignments(self, name):
        values = {}
        lines = iter((self.temp / name).read_text().splitlines())
        for line in lines:
            if '<<' in line:
                key, delimiter = line.split('<<', 1)
                values[key] = '\n'.join(iter(lambda: next(lines), delimiter))
            else:
                key, value = line.split('=', 1)
                values[key] = value
        return values

    def commit_fixture_change(self, path, text):
        with (self.root / path).open("a") as stream:
            stream.write(text)
        self.git("add", path)
        self.git("-c", "user.name=CI Test", "-c", "user.email=ci@example.invalid",
                 "-c", "core.hooksPath=/dev/null", "commit", "-qm", "update fixture", "--no-gpg-sign")
        self.env["GITHUB_SHA"] = self.git("rev-parse", "HEAD").stdout.strip()

    def reset_phase_records(self):
        calls = Path(self.env["MOCK_CALLS"])
        calls.unlink(missing_ok=True)
        logs = self.root / self.env["CI_RUN_DIR"] / "logs"
        if logs.is_dir():
            for path in logs.iterdir():
                path.unlink()

    def assert_calls(self, expected):
        calls = Path(self.env["MOCK_CALLS"])
        self.assertEqual(calls.read_text().splitlines() if calls.exists() else [], expected)

    def test_metadata_fixes_identity_and_removes_only_checkout_gc(self):
        self.git("config", "--local", "gc.auto", "0")
        self.git("config", "--local", "core.filemode", "false")
        self.assert_success(self.run_step("metadata"))
        output = self.read_assignments("github.output")
        env = self.read_assignments("github.env")
        self.assertNotIn("dependencies_mode", output)
        self.assertEqual(output["project_commit"], self.env["GITHUB_SHA"])
        self.assertEqual(env["LUNA_PROJECT_COMMIT"], self.env["GITHUB_SHA"])
        self.assertRegex(output["build_id"], "^luna-xiaomi17-g" + self.env["GITHUB_SHA"][:8] + r"-\d{8}-\d{4}$")
        self.assertEqual(env["LUNA_BUILD_ID"], output["build_id"])
        self.assertEqual(env["CI_RUN_DIR"], self.env["CI_RUN_DIR"])
        self.assertGreater(int(env["CI_BUILD_DEADLINE"]), time.time())
        self.assertNotIn("bundle_name", output)
        self.assertEqual(output["manager_key"], "luna-manager-v1-fixture")
        self.assertIn("ccache_prefix", output)
        self.assertIn("downloads_key", output)
        config = self.git("config", "--local", "--list").stdout
        self.assertNotIn("gc.auto=", config)
        self.assertIn("core.filemode=false", config)

    def test_repo_input_check_is_early_and_does_not_require_downloaded_image(self):
        (self.root / 'work/cache/downloads/ota/os4.0.8.0/system_dlkm.img').unlink()
        for step in ('check-input', 'metadata'):
            self.assertEqual(self.run_step(step, MOCK_STOCK_INPUT_RC='6').returncode, 6)
            self.assert_success(self.run_step(step))
        self.assert_calls([])
        result = self.run_step('init')  # 桩不访问镜像；编排不得额外再读一遍。
        self.assert_success(result)
        self.assertNotIn('verify-stock', result.stdout)

    def test_failed_init_publishes_only_this_invocations_verified_cache_groups(self):
        for ready in ('toolchain', 'common manager backports', 'common manager backports toolchain', ''):
            with self.subTest(ready=ready):
                output = self.temp / 'github.output'
                output.write_text('')  # 每个 Actions 步骤拥有独立的输出文件。
                result = self.run_step('init', MOCK_READY=ready, MOCK_COMPONENT_FAILURE='17')
                self.assertEqual(result.returncode, 17, result.stdout + result.stderr)
                self.assertEqual(self.read_assignments('github.output'),
                                 {name + '_save': 'true' for name in ready.split()})

    def trace_save_scans(self):
        # 只记录保存专用调用，require_run 的主仓状态检查仍走真实 git。
        for tool, condition in [('du', 'true'), ('git', '[[ "$*" == *--ignored=matching* ]]')]:
            binary = self.temp / 'bin' / tool
            binary.write_text(f'#!/bin/bash\nif {condition}; then\n'
                              f'  echo "{tool} $*" >> "$SCAN_LOG"\n'
                              '  if [[ "$*" == *"${FAIL_SCAN:-never-match}"* ]]; then\n'
                              '    [[ $0 != */du ]] || printf "1\\tpartial\\n"\n'
                              '    exit 9\n  fi\nfi\n'
                              f'exec /usr/bin/{tool} "$@"\n')
            binary.chmod(0o755)
        self.env['SCAN_LOG'] = str(self.temp / 'scans')
        return Path(self.env['SCAN_LOG'])

    def test_mixed_exact_hits_skip_only_save_scans(self):
        scans = self.trace_save_scans()
        archive = self.root / f'work/cache/downloads/ci-dependencies/{AK3_SHA}.tar'
        archive.write_bytes(b'unused raw archive; hit must not rehash it')
        result = self.run_step('init', CI_COMMON_HIT='true', CI_MANAGER_HIT='true', CI_DOWNLOADS_HIT='true',
                               CI_TOOLCHAIN_HIT='false', CI_BACKPORTS_HIT='TRUE')
        self.assert_success(result)
        self.assertEqual(self.read_assignments('github.output'), {'toolchain_save': 'true', 'backports_save': 'true'})
        calls = scans.read_text().splitlines()
        self.assertEqual(len(calls), 2)
        self.assertTrue(all('du -sb -- work/' in line for line in calls))
        self.assertNotIn('模板原始归档', result.stderr)
        scans.write_text('')
        (self.temp / 'github.output').write_text('')
        result = self.run_step('init', CI_BACKPORTS_HIT='true', CI_TOOLCHAIN_HIT='true')
        self.assert_success(result)
        self.assertEqual(self.read_assignments('github.output'), {'common_save': 'true', 'manager_save': 'true'})
        self.assertIn('模板原始归档摘要不匹配', result.stderr)
        self.assertTrue(all(COMMON_SOURCE in line for line in scans.read_text().splitlines()))
        self.assert_calls(['init', 'init'])

    def test_optional_scan_errors_never_save_that_component_or_change_init_exit(self):
        self.trace_save_scans()
        for rc in (0, 17):
            for component, arg in [('toolchain', TOOLCHAIN_PATH), ('common', '--ignored=matching')]:
                with self.subTest(rc=rc, component=component):
                    (self.temp / 'github.output').write_text('')
                    result = self.run_step('init', FAIL_SCAN=arg, MOCK_COMPONENT_FAILURE=str(rc))
                    self.assertEqual(result.returncode, rc, result.stdout + result.stderr)
                    self.assertIn('[WARN] 不保存 ' + component, result.stderr)
                    self.assertEqual(self.read_assignments('github.output'), {
                        k + '_save': 'true' for k in ('manager', 'downloads', 'toolchain', 'common', 'backports')
                        if k != component})

    def test_hit_does_not_bypass_verified_source_path_gate_or_mask_failed_init(self):
        path = self.root / TOOLCHAIN_PATH
        outside = self.temp / 'outside-toolchain'
        path.rename(outside)
        path.symlink_to(outside, target_is_directory=True)
        for init_rc, expected in [(0, 1), (17, 17)]:
            with self.subTest(init_rc=init_rc):
                result = self.run_step('init', CI_TOOLCHAIN_HIT='true', MOCK_COMPONENT_FAILURE=str(init_rc))
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                self.assertIn('路径不得经过符号链接', result.stderr)
                self.assertNotIn('toolchain_save', self.read_assignments('github.output'))

    def test_no_save_when_multi_path_cache_is_incomplete(self):
        (self.root / (TOOLCHAIN_PATH + '.provenance.json')).unlink()
        (self.root / ('work/tools/anykernel3/' + 'b' * 40 + '/busybox-arm64')).unlink()
        self.assert_success(self.run_step('init'))
        self.assertEqual(self.read_assignments('github.output'), {
            k + '_save': 'true' for k in ('common', 'manager', 'backports')})

    def test_unverified_template_archive_does_not_enter_download_cache(self):
        archive = self.root / f'work/cache/downloads/ci-dependencies/{AK3_SHA}.tar'
        archive.write_bytes(b'corrupt cached raw archive')
        self.assert_success(self.run_step('init'))
        output = self.read_assignments('github.output')
        self.assertNotIn('downloads_save', output)
        self.assertEqual(output['toolchain_save'], 'true')

    def test_input_pins_fail_before_init_and_download_keys_bind_content(self):
        self.assert_success(self.run_step('metadata'))
        baseline = self.read_assignments('github.output')
        original = baseline['downloads_key']
        for key in ('AK3_TEMPLATE_URL', 'AK3_TEMPLATE_SHA256', 'AK3_TEMPLATE_TREE_SHA256',
                    'ANDROID17_STOCK_SYSTEM_DLKM_URL', 'ANDROID17_STOCK_SYSTEM_DLKM_SIZE'):
            with self.subTest(missing=key):
                text = (self.root / '.env').read_text()
                value = next(line.split('=', 1)[1] for line in text.splitlines() if line.startswith(key + '='))
                self.commit_fixture_change('.env', f'\n{key}=\n')
                for command in ('metadata', 'check-input'):
                    self.assertNotEqual(self.run_step(command).returncode, 0)
                self.assert_calls([])
                self.commit_fixture_change('.env', f'\n{key}={value}\n')
        for key in ('AK3_TEMPLATE_URL', 'ANDROID17_STOCK_SYSTEM_DLKM_URL'):
            self.commit_fixture_change('.env', f'\n{key}=https://example.invalid/relocated\n')
        self.assert_success(self.run_step('metadata'))
        self.assertEqual(original, self.read_assignments('github.output')['downloads_key'])
        for key in ('AK3_TEMPLATE_SHA256', 'ANDROID17_STOCK_SYSTEM_DLKM_SHA256'):
            self.commit_fixture_change('.env', f'\n{key}=' + 'a' * 64 + '\n')
            self.assert_success(self.run_step('metadata'))
            output = self.read_assignments('github.output')
            self.assertNotEqual(original, output['downloads_key'])
            original = output['downloads_key']
    def test_fixed_cache_paths_and_sizes_do_not_require_source_caches(self):
        # fixture 不创建来源目录；fixed 缓存不能依赖它们。
        backports = "work/cache/dependencies/backports-" + FIXED_PINS["BACKPORT_BUNDLE_MANIFEST_SHA256"]
        self.assert_success(self.run_step("metadata"))
        output = self.read_assignments("github.output")
        self.assertEqual({key: value for key, value in output.items() if key.endswith("_path")}, {
            "common_path": COMMON_SOURCE, "backports_path": backports, "toolchain_path": TOOLCHAIN_PATH,
            "manager_path": "work/cache/ksu-manager/" + "f" * 40 + "/KernelSU_fixture_123-release.apk",
        })
        self.assertCountEqual(output['downloads_paths'].splitlines(), [
            'work/tools/magisk/v31.1/Magisk-v31.1.apk',
            'work/tools/anykernel3/' + 'b' * 40 + '/busybox-arm64',
            'work/cache/downloads/ci-dependencies/' + AK3_SHA + '.tar',
            'work/cache/downloads/ota/os4.0.8.0/system_dlkm.img',
        ])
        self.assertEqual(output["backports_key"], "luna-backports-v1-ubuntu24-x64-" + "1" * 64)
        self.assertRegex(output["toolchain_key"], r'^luna-toolchain-v2-ubuntu24-x64-[0-9a-f]{64}$')
        for name in SOURCE_CACHES:
            self.assertNotIn(name + "_key", output)
        result = self.run_step("init", **FIXED_PINS)
        self.assert_success(result)
        output = self.read_assignments("github.output")
        self.assertEqual(result.stdout.count("[CACHE]"), 3)
        for name in ("common", "backports", "toolchain", "downloads", "manager"):
            self.assertEqual(output[name + "_save"], "true")
        for name in SOURCE_CACHES:
            self.assertNotIn(name + "_save", output)
        self.assert_calls(["init"])

    def test_fixed_keys_bind_content_without_binding_scheduling_or_urls(self):
        self.assert_success(self.run_step("metadata", **FIXED_PINS))
        original = self.read_assignments("github.output")
        self.commit_fixture_change("patches/init.sh", "# scheduling changed\n")
        relocated = {**FIXED_PINS, "BACKPORT_BUNDLE_URL": "https://example.invalid/moved.tar.gz",
                     "CI_TOOLCHAIN_BUNDLE_URL": "https://example.invalid/moved.tar.zst"}
        self.assert_success(self.run_step("metadata", **relocated, GITHUB_RUN_ID="456"))
        changed = self.read_assignments("github.output")
        cache_keys = ('backports_key', 'toolchain_key', 'common_key', 'downloads_key', 'ccache_prefix')
        for key in cache_keys:
            self.assertEqual(original[key], changed[key])
        self.assertNotEqual(original['ccache_key'], changed['ccache_key'])
        self.assertEqual(changed['ccache_key'], changed['ccache_prefix'] + '-commit-' + self.env['GITHUB_SHA'])
        self.assert_success(self.run_step('metadata', GITHUB_RUN_ID='789', GITHUB_RUN_ATTEMPT='2'))
        self.assertEqual(changed['ccache_key'], self.read_assignments('github.output')['ccache_key'])
        # 只重新打包不改变安装树，也不影响已独立的下载缓存。
        repacked = {**FIXED_PINS, "BACKPORT_BUNDLE_SHA256": "4" * 64,
                    "CI_TOOLCHAIN_BUNDLE_SHA256": "5" * 64}
        self.assert_success(self.run_step("metadata", **repacked))
        changed = self.read_assignments("github.output")
        for key in cache_keys:
            self.assertEqual(original[key], changed[key])
        replacement = {**FIXED_PINS, "BACKPORT_BUNDLE_MANIFEST_SHA256": "6" * 64}
        self.assert_success(self.run_step("metadata", **replacement))
        changed = self.read_assignments("github.output")
        self.assertNotEqual(original["backports_key"], changed["backports_key"])
        self.assertTrue(changed["backports_path"].endswith("6" * 64))
        self.assertEqual(original["toolchain_key"], changed["toolchain_key"])
        self.commit_fixture_change(".env", "\nCI_TOOLCHAIN_TREE_SHA256=" + "7" * 64 + "\n")
        self.assert_success(self.run_step("metadata", **FIXED_PINS))
        changed = self.read_assignments("github.output")
        self.assertNotEqual(original["toolchain_key"], changed["toolchain_key"])
        self.assertEqual(original["backports_key"], changed["backports_key"])
        self.assertEqual(original["common_key"], changed["common_key"])

    def test_missing_or_partial_fixed_pins_fail_before_init_without_falling_back(self):
        empty = dict.fromkeys(FIXED_PINS, "")
        cases = [empty]
        cases += [{**FIXED_PINS, missing: ""} for missing in FIXED_PINS]
        cases += [{**empty, key: value} for key, value in FIXED_PINS.items()]
        # 未设置与显式空值都必须失败。
        for key in FIXED_PINS:
            self.env.pop(key)
        cases.append({})
        for pins in cases:
            for command in ("metadata", "init"):
                with self.subTest(pins=tuple(pins), command=command):
                    result = self.run_step(command, **pins)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("固定依赖 pin 不完整", result.stderr)
                    self.assert_calls([])
                    self.assertFalse((self.temp / "github.output").exists())

    def test_fixed_pins_reject_invalid_digests_and_unsafe_toolchain_paths(self):
        for key in ("BACKPORT_BUNDLE_MANIFEST_SHA256", "BACKPORT_BUNDLE_SHA256",
                    "CI_TOOLCHAIN_BUNDLE_SHA256"):
            with self.subTest(key=key):
                result = self.run_step("metadata", **{**FIXED_PINS, key: "invalid"})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("固定依赖摘要无效", result.stderr)
        for assignment in ("CI_TOOLCHAIN_TREE_SHA256=invalid", "CI_TOOLCHAIN_NAME=../escape",
                           "BUILD_ENVIRONMENT_DIR=work/../sources", "BUILD_ENVIRONMENT_DIR=work"):
            with self.subTest(assignment=assignment):
                self.commit_fixture_change(".env", "\n" + assignment + "\n")
                result = self.run_step("metadata", **FIXED_PINS)
                self.assertNotEqual(result.returncode, 0)
                # 恢复本轮字段，确保每个路径检查独立触达。
                key = assignment.split("=", 1)[0]
                value = {"CI_TOOLCHAIN_TREE_SHA256": "e" * 64,
                         "CI_TOOLCHAIN_NAME": Path(TOOLCHAIN_PATH).name,
                         "BUILD_ENVIRONMENT_DIR": "work/tools"}[key]
                self.commit_fixture_change(".env", f"\n{key}={value}\n")

    def test_common_cache_binds_fixed_source_without_invalidating_other_caches(self):
        self.assert_success(self.run_step("metadata"))
        original = self.read_assignments("github.output")
        self.assertEqual(original["common_path"], COMMON_SOURCE)
        self.commit_fixture_change(".env", "\nCOMMON_COMMIT=" + "e" * 40 + "\n")
        self.assert_success(self.run_step("metadata"))
        changed = self.read_assignments("github.output")
        self.assertNotEqual(original["common_key"], changed["common_key"])
        self.assertEqual(original['ccache_prefix'], changed['ccache_prefix'])
        for key in original:
            if key.endswith('_key') and key not in ('common_key', 'ccache_key'):
                self.assertEqual(original[key], changed[key])
        self.commit_fixture_change(".env", "\nCOMMON_SOURCE_DIR=sources\n")
        result = self.run_step("metadata")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("common 缓存路径不在固定范围", result.stderr)

    def test_common_cache_excludes_patched_staged_untracked_and_ignored_files(self):
        for relative, staged in (("scripts/kallsyms.c", False), ("scripts/kallsyms.c", True),
                                 ("unexpected.txt", False), ("ignored/build.o", False)):
            with self.subTest(path=relative, staged=staged):
                path = self.root / COMMON_SOURCE / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                original = path.read_bytes() if path.exists() else None
                path.write_bytes((original or b"") + b"changed\n")
                if staged:
                    self.git("-C", COMMON_SOURCE, "add", relative)
                try:
                    result = self.run_step("init")
                    self.assert_success(result)
                    self.assertEqual(self.read_assignments("github.output")["common_save"], "false")
                finally:
                    if original is None:
                        path.unlink()
                        if path.parent.name == "ignored":
                            path.parent.rmdir()
                    else:
                        path.write_bytes(original)
                    if staged:
                        self.git("-C", COMMON_SOURCE, "add", relative)
        self.assert_success(self.run_step("init"))
        self.assertEqual(self.read_assignments("github.output")["common_save"], "true")

    def test_metadata_accepts_no_gc_override_and_rejects_unknown_value(self):
        self.assert_success(self.run_step("metadata"))
        self.git("config", "--local", "gc.auto", "1")
        result = self.run_step("metadata")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("gc.auto", result.stderr)
        self.assertEqual(self.git("config", "--local", "gc.auto").stdout.strip(), "1")

    def test_metadata_rejects_wrong_run_or_commit_before_any_phase(self):
        cases = {"GITHUB_ACTIONS": "false", "GITHUB_REF": "refs/heads/topic",
                 "GITHUB_EVENT_NAME": "push", "GITHUB_RUN_ID": "bad",
                 "GITHUB_RUN_ATTEMPT": "", "GITHUB_SHA": "0" * 40}
        for key, value in cases.items():
            with self.subTest(key=key):
                self.assertNotEqual(self.run_step("metadata", **{key: value}).returncode, 0)
                self.assertFalse((self.temp / "github.output").exists())
                self.assert_calls([])

    def test_named_experiment_only_on_manual_dispatch(self):
        self.prepare_release()
        self.env["GITHUB_REF"] = "refs/heads/experimental/page-cache-v2"
        for change in ({"GITHUB_REF": "refs/heads/experimental/"},
                       {"GITHUB_REF": "refs/heads/experimental/nested/topic"},
                       {"GITHUB_REF": "refs/heads/experimental/Page-cache"},
                       {"GITHUB_REF": "refs/heads/Experimental/page-cache"},
                       {"GITHUB_REF": "refs/tags/experimental/page-cache"},
                       {"GITHUB_EVENT_NAME": "push"}, {"GITHUB_SHA": "0" * 40}):
            with self.subTest(change=change):
                self.assertNotEqual(self.run_step("metadata", **change).returncode, 0)
                self.assertFalse((self.temp / "github.output").exists())
        for step in ("metadata", "init", "compile", "export"):
            with self.subTest(step=step):
                self.assert_success(self.run_step(step))
        self.assert_calls(list(PHASES))

    def test_metadata_rejects_dirty_tracked_and_untracked_files(self):
        for name in ("patches/patch.sh", "unexpected.txt"):
            with self.subTest(path=name):
                path = self.root / name
                original = path.read_bytes() if path.exists() else None
                path.write_bytes((original or b"") + b"# dirty\n")
                try:
                    result = self.run_step("metadata")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("工作区不干净", result.stderr)
                finally:
                    if original is None:
                        path.unlink()
                    else:
                        path.write_bytes(original)

    def check_phase_stop(self, phase, *, timeout=False):
        self.reset_phase_records()
        command = "init" if phase == "init" else "compile"
        environment = {"MOCK_TIMEOUT_PHASE" if timeout else "MOCK_FAIL_PHASE": phase}
        if timeout:
            environment["CI_BUILD_DEADLINE"] = str(int(time.time()) + 2)
        result = self.run_step(command, **environment)
        expected_code = 124 if timeout else 7
        self.assertEqual(result.returncode, expected_code, result.stdout + result.stderr)
        expected = ["init"] if phase == "init" else list(PHASES[1:PHASES.index(phase) + 1])
        self.assert_calls(expected)
        records = (self.root / self.env["CI_RUN_DIR"] / "logs/stages.tsv").read_text().splitlines()
        self.assertEqual([line.split("\t")[0] for line in records], expected)
        self.assertEqual(records[-1].split("\t")[1], str(expected_code))

    def test_nonzero_stops_at_each_phase(self):
        for phase in PHASES:
            with self.subTest(phase=phase):
                self.check_phase_stop(phase)

    def test_real_timeout_preserves_exit_code_and_stops_compile(self):
        # 所有阶段共享 phase()；逐阶段的非零退出由上一测试覆盖。
        self.check_phase_stop('patch_external', timeout=True)

    def test_expired_deadline_does_not_start_phase(self):
        result = self.run_step("compile", CI_BUILD_DEADLINE=str(int(time.time()) - 1))
        self.assertNotEqual(result.returncode, 0)
        self.assert_calls([])

    def test_missing_host_acceleration_evidence_does_not_fail_compile(self):
        (self.root / "work/cache/kernel/scripts/kallsyms").unlink()
        # 保留 cache 探测配置，仅移除 -fno-addrsig，覆盖该参数单独缺证。
        (self.root / MAP_RANGE_CMD).write_text("cc -mstrict-align\n")
        result = self.run_step("compile")
        self.assert_success(result)
        self.assert_calls(list(PHASES[1:]))
        self.assertIn("[AUDIT] Kbuild 670 kallsyms 优化证据不全", result.stdout)
        self.assertIn("[AUDIT] Kbuild 680 探测缓存优化证据不全", result.stdout)

    def test_packaging_cache_rejects_restored_symlink_before_init(self):
        apk = self.root / 'work/tools/magisk/v31.1/Magisk-v31.1.apk'
        apk.unlink()
        apk.symlink_to(self.temp / 'outside.apk')
        result = self.run_step('init', CI_DOWNLOADS_HIT='true')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('路径不得经过符号链接', result.stderr)
        self.assert_calls([])

    def test_success_then_summary_survives_missing_ccache_stats(self):
        self.assert_success(self.run_step("init"))
        result = self.run_step("compile")
        self.assert_success(result)
        self.assertIn("[OK] Kbuild 670 kallsyms 优化证据通过", result.stdout)
        self.assertIn("[OK] Kbuild 680 探测缓存优化证据通过", result.stdout)
        self.assert_calls(list(PHASES))
        result = self.run_step(
            "summary", CI_CCACHE_USED="true", MOCK_CCACHE_FAIL="1",
            CI_COMPILE_RESULT="success", CI_UPLOAD_RESULT="success",
            CI_ARTIFACT_URL="https://github.com/example/luna/actions/runs/123/artifacts/456")
        self.assert_success(result)
        summary = (self.temp / "summary.md").read_text()
        # 这些以 '-' 起始的 printf 必须传入 '--'，否则摘要会把成功任务变成失败。
        self.assertIn("- 构建检查：`success`；产物上传：`success`", summary)
        self.assertIn("- ccache 恢复键：", summary)
        self.assertIn("- [AK3 与官方 Manager]", summary)
        self.assertIn("待实机验收", summary)
        self.assertIn("| build | 0 |", summary)
        self.assertIn("无法读取 ccache 统计", summary)
        self.assertNotIn("invalid option", result.stderr)
        result = self.run_step("summary", CI_CCACHE_USED="true")
        self.assert_success(result)
        self.assertIn("fixture ccache --show-stats", result.stdout)
        summary = (self.temp / "summary.md").read_text()
        self.assertIn("fixture ccache --show-stats", summary)

    def prepare_release(self, *, legacy=False):
        manager = "KernelSU_v3.3.1-29-gab05a062_32709-release.apk"
        self.commit_fixture_change(".env", "\nKSU_MANAGER_APK_NAME=" + manager +
                                   "\nKSU_MANAGER_APK_SHA256=" + hashlib.sha256(b"apk fixture").hexdigest() +
                                   "\nANDROID17_STOCK_SYSTEM_DLKM_FINGERPRINT="
                                   "Xiaomi/pudding/pudding:16/build/OS4.0.8.0.XPCCN:user/release-keys\n")
        commit = self.env["GITHUB_SHA"]
        stem = f"luna-xiaomi17-g{commit[:8]}-20261108"
        build_id = stem + "-1200"
        self.env.update(LUNA_BUILD_ID=build_id, LUNA_PROJECT_COMMIT=commit)
        kernel, audit, component = (prefix + build_id for prefix in
                                    ("kernel_out/", "work/audit/", "work/components/"))
        files = {
            kernel + "/Image-" + stem: b"kernel fixture",
            kernel + "/" + stem + ".zip": b"zip fixture",
            kernel + "/" + manager: b"apk fixture",
            audit + "/" + stem + "-audit.zip": b"audit fixture",
        }
        if legacy:
            files[component + "/ipset-arm64-v7.24"] = b"ipset fixture"
            files[component + "/ipset-v7.24-android-arm64-kernelsu-module.zip"] = b"module fixture"
        files[audit + "/.build-artifacts"] = "".join(
            hashlib.sha256(data).hexdigest() + "  " + name + "\n" for name, data in files.items()).encode()
        files[audit + "/release.tsv"] = (
            "field\tvalue\nbuild_id\t" + build_id + "\nproject_commit\t" + commit +
            "\nvalidation_status\tawaiting-device\nksu_manager_apk\t" + manager + "\n").encode()
        for name, data in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return files

    def test_export_contains_only_ak3_manager_and_manifest(self):
        files = self.prepare_release()
        self.assert_success(self.run_step("export"))
        outputs = self.read_assignments("github.output")
        delivery = self.root / outputs["delivery_path"]
        payload = {Path(name).name: data for name, data in files.items()
                   if name.startswith("kernel_out/") and name.endswith((".zip", ".apk"))}
        self.assertCountEqual([path.name for path in delivery.iterdir()], [*payload, "delivery.json"])
        self.assertEqual((self.root / outputs["audit_path"]).read_bytes(), b"audit fixture")
        for name, data in payload.items():
            self.assertEqual((delivery / name).read_bytes(), data)
        self.assertEqual(json.loads((delivery / "delivery.json").read_text()), {
            "build_id": self.env["LUNA_BUILD_ID"], "project_commit": self.env["LUNA_PROJECT_COMMIT"],
            "validation_status": "awaiting-device",
            "image_sha256": hashlib.sha256(b"kernel fixture").hexdigest(),
            "audit_sha256": hashlib.sha256(b"audit fixture").hexdigest(),
            "sha256": {name: hashlib.sha256(data).hexdigest() for name, data in payload.items()},
        })
        for name, data in files.items():
            self.assertEqual((self.root / name).read_bytes(), data)
        result = self.run_step("export")
        self.assertNotEqual(result.returncode, 0)
        for name, data in payload.items():
            self.assertEqual((delivery / name).read_bytes(), data)

    def test_export_rejects_corrupt_artifacts_and_missing_manager_record(self):
        files = self.prepare_release()
        for name, data in files.items():
            if name.endswith(("/.build-artifacts", "/release.tsv")):
                continue
            with self.subTest(path=name):
                path = self.root / name
                path.write_bytes(data + b"corrupt")
                result = self.run_step("export")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("产物缺失或摘要不匹配", result.stderr)
                path.write_bytes(data)
        manifest = self.root / "work/audit" / self.env["LUNA_BUILD_ID"] / ".build-artifacts"
        manifest.write_text("".join(line for line in manifest.read_text().splitlines(keepends=True)
                                    if not line.rstrip().endswith("-release.apk")))
        result = self.run_step("export")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("缺少", result.stderr)
        self.assertFalse((self.root / self.env["CI_RUN_DIR"] / "delivery").exists())
        self.assertFalse((self.temp / "github.output").exists())

    def test_import_preserves_legacy_components(self):
        files = self.prepare_release(legacy=True)
        bundle = self.temp / "legacy.tar.gz"
        with tarfile.open(bundle, "w:gz") as archive:
            for name in files:
                archive.add(self.root / name, arcname=name)
        restored = self.temp / "legacy-restored"
        restored.mkdir()
        result = subprocess.run([
            "python3", "-c",
            "import sys; from pathlib import Path; from release_artifacts import import_archive; "
            "import_archive(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])",
            str(bundle), str(restored), self.env["LUNA_BUILD_ID"],
        ], cwd=self.root / "tools", env=self.env, capture_output=True, text=True, timeout=10)
        self.assert_success(result)
        for name, data in files.items():
            self.assertEqual((restored / name).read_bytes(), data)

    def test_summary_reports_reference_drift_and_warnings_without_failing(self):
        build_id = 'luna-xiaomi17-g12345678-20261208-1233'
        report = self.root / 'work/audit' / build_id / 'snapshot/summary.tsv'
        report.parent.mkdir(parents=True)
        records = 'DRIFT\tvendor-kmi.full.count\t4769\t4771\nWARN\tstg.full\t-\t提取失败\n'
        report.write_text(records + 'WARN\tlive-only\t-\t来自现场\n')
        archived = report.parents[1] / (build_id.rsplit('-', 1)[0] + '-audit.zip')
        with zipfile.ZipFile(archived, 'w') as bundle:
            bundle.writestr('summary.tsv', records + 'WARN\tzip-only\t-\t来自归档\n')
        for outcome, expected, excluded in [('failure', 'live-only', 'zip-only'),
                                             ('success', 'zip-only', 'live-only')]:
            with self.subTest(outcome=outcome):
                if outcome == 'success':
                    report.unlink()
                output = self.temp / ('summary-' + outcome)
                self.assert_success(self.run_step('summary', LUNA_BUILD_ID=build_id, CI_COMPILE_RESULT=outcome,
                                                  GITHUB_STEP_SUMMARY=str(output)))
                summary = output.read_text()
                self.assertIn('参考差异（非阻断）：`vendor-kmi.full.count`：`4769` → `4771`', summary)
                self.assertIn('审计未完成（非阻断）：`stg.full`：提取失败', summary)
                self.assertIn(expected, summary)
                self.assertNotIn(excluded, summary)
        other_id = build_id.rsplit('-', 1)[0] + '-2359'
        output = self.temp / 'summary-other-attempt'
        self.assert_success(self.run_step('summary', LUNA_BUILD_ID=other_id, CI_COMPILE_RESULT='success',
                                          GITHUB_STEP_SUMMARY=str(output)))
        self.assertIn('未能读取本次构建', output.read_text())
        self.assertNotIn('zip-only', output.read_text())

    def test_summary_without_destination_is_optional(self):
        self.assert_success(self.run_step("summary", GITHUB_STEP_SUMMARY=""))


if __name__ == "__main__":
    unittest.main()
