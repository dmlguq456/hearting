"""Launch isolation must preserve user guards/login and the assigned input."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import importlib.util
import re
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import worker_runtime_home
from worker_runtime_home import prepare_worker_home, codex_worker_arguments, claude_worker_arguments
from worker_bootstrap import render_worker_bootstrap
from claude_credential_recovery import SECURE_STORAGE_ENV
import dispatch_capacity_evidence

ROOT = Path(__file__).resolve().parents[1]


class WorkerHomes(unittest.TestCase):
    def setUp(self):
        runtime_version = patch.dict(os.environ, {'OPENCODE_RUNTIME_VERSION': '1.19.0'})
        runtime_version.start()
        self.addCleanup(runtime_version.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.source = self.base / 'user'
        self.source.mkdir()
        self.env = {'AGENT_DISPATCH_JOBS': str(self.base / 'dispatch/jobs.log')}
        self._module_snapshot = {
            name: sys.modules.get(name)
            for name in ('dispatch_allocation', 'claude_credential_recovery')
        }

    def test_recorded_codex_environment_reads_home_without_refreshing_it(self):
        native_home = self.base / '.codex'
        native_home.mkdir()
        (native_home / 'config.toml').write_text(
            'model = "gpt-test"\n[agents]\ncustom = false\n', encoding='utf-8')
        (native_home / 'hooks.json').write_text('{"hooks": []}\n', encoding='utf-8')
        home_environment = self.base / 'account-home'
        home_environment.mkdir()
        destination = self.base / 'worker-home'
        identity = 'att-recorded-home'
        built = prepare_worker_home(
            ROOT, 'codex', 'owner', identity,
            env={**self.env, 'HOME': str(home_environment), 'CODEX_HOME': str(native_home)},
            destination=destination,
        )

        def snapshot():
            result = {}
            for path in sorted(destination.rglob('*')):
                rel = str(path.relative_to(destination))
                if path.is_symlink():
                    result[rel] = ('link', os.readlink(path))
                elif path.is_file():
                    result[rel] = ('file', path.read_bytes())
            return result

        before = snapshot()
        recovered = worker_runtime_home.recorded_codex_worker_environment(
            ROOT, destination, identity)
        after = snapshot()
        self.assertEqual(recovered['HOME'], str(home_environment))
        for key, value in built.items():
            self.assertEqual(recovered[key], value, key)
        self.assertEqual(after, before)

    def test_legacy_codex_home_without_exact_home_provenance_fails_closed(self):
        native_home = self.base / 'custom-codex-home'
        native_home.mkdir()
        (native_home / 'config.toml').write_text('model = "gpt-test"\n', encoding='utf-8')
        destination = self.base / 'legacy-worker-home'
        identity = 'att-legacy-home'
        prepare_worker_home(
            ROOT, 'codex', 'owner', identity,
            env={**self.env, 'HOME': str(self.base / 'account-home'),
                 'CODEX_HOME': str(native_home)},
            destination=destination,
        )
        manifest_path = destination / 'worker-home.json'
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        manifest.pop('codex_config_home')
        manifest.pop('home_environment')
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'home-path-unavailable'):
            worker_runtime_home.recorded_codex_worker_environment(
                ROOT, destination, identity)

    def test_v2_launch_binding_keeps_native_xdg_store(self):
        root, builder = self._minimal_packaged_builder()
        home = self.base / 'v2-home'
        xdg = self.base / 'v2-xdg'
        config = self.base / 'v2-config'
        home.mkdir()
        config.mkdir()
        (config / 'opencode.json').write_text('{}', encoding='utf-8')
        values = builder.build_worker_home(
            root, 'opencode', 'stage', 'v2-bound-store',
            env={**self.env, 'HOME': str(home), 'XDG_DATA_HOME': str(xdg / 'data'),
                 'XDG_STATE_HOME': str(xdg / 'state'), 'XDG_CACHE_HOME': str(xdg / 'cache'),
                 'XDG_CONFIG_HOME': str(xdg / 'config'), 'OPENCODE_CONFIG_DIR': str(config),
                 'OPENCODE_RUNTIME_VERSION': '2.0.32'},
            destination=self.base / 'v2-worker-home',
        )
        self.assertNotIn('XDG_DATA_HOME', values)
        self.assertNotIn('XDG_STATE_HOME', values)
        self.assertNotIn('XDG_CACHE_HOME', values)
        self.assertEqual(values['OPENCODE_CONFIG_DIR'] if 'OPENCODE_CONFIG_DIR' in values else None,
                         None)
        self.assertIsNone(values['OPENCODE_DB'])
        self.assertEqual((config / 'opencode.json').read_text(encoding='utf-8'), '{}')

    def test_v2_worker_settings_travel_in_the_launch_config_the_run_reads(self):
        root, builder = self._minimal_packaged_builder()
        home = self.base / 'v2-skill-home'
        config = self.base / 'v2-skill-config'
        home.mkdir()
        config.mkdir()
        (config / 'opencode.json').write_text('{}', encoding='utf-8')
        commit = {'action': 'shell', 'resource': 'git commit *', 'effect': 'deny'}
        user = {'action': 'skill', 'resource': '*', 'effect': 'allow'}
        env = {**self.env, 'HOME': str(home), 'OPENCODE_CONFIG_DIR': str(config),
               'OPENCODE_RUNTIME_VERSION': '2.0.32',
               'OPENCODE_CONFIG_CONTENT': json.dumps({'permissions': [user, commit]})}
        destination = self.base / 'v2-skill-worker-home'
        values = builder.build_worker_home(root, 'opencode', 'stage', 'v2-skills',
                                           env=env, destination=destination)
        deny = {'action': 'skill', 'resource': '*', 'effect': 'deny'}
        content = json.loads(values['OPENCODE_CONFIG_CONTENT'])
        self.assertEqual(content, {'permissions': [user, commit, deny], 'snapshot': False})
        # A V2 run reads no config file in the worker home.
        self.assertFalse((destination / 'opencode.json').exists())
        # A worker starting a worker hands its own config down: still one deny, last.
        nested = builder.build_worker_home(
            root, 'opencode', 'stage', 'v2-skills-nested',
            env={**env, 'OPENCODE_CONFIG_CONTENT': values['OPENCODE_CONFIG_CONTENT']},
            destination=self.base / 'v2-skill-nested-home')
        self.assertEqual(json.loads(nested['OPENCODE_CONFIG_CONTENT']), content)

    def tearDown(self):
        self.tmp.cleanup()
        for name, module in self._module_snapshot.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    def _account_defaults(self, accounts):
        path = self.base / 'dispatch-defaults.yaml'
        shipped = (ROOT / 'profiles/dispatch-defaults.yaml').read_text(encoding='utf-8')
        lines = [shipped.rstrip(), '', 'worker_account:']
        lines.extend(f'  {harness}: {value}' for harness, value in accounts.items())
        path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        return path

    def _minimal_packaged_builder(self):
        """Load the real builder and resolver from a package root without profiles/."""
        root = self.base / 'packaged-root'
        files = (
            'tools/profile/build-home.py',
            'tools/install/codex_override.py',
            'tools/install/user_rules.py',
            'utilities/dispatch-defaults.py',
            'utilities/dispatch_allocation.py',
            'utilities/claude_credential_recovery.py',
            'utilities/opencode_runtime.py',
            'capabilities/topologies.json',
            'profiles/templates/bootstrap-codex.md',
            'profiles/templates/bootstrap-claude.md',
            'profiles/templates/bootstrap-opencode.md',
            'adapters/codex/hooks/hooks.json',
            'adapters/codex/config/models.conf',
        )
        for relative in files:
            source = ROOT / relative
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        self.assertFalse((root / 'profiles/dispatch-defaults.yaml').exists())
        # The copied resolver imports this sibling by its top-level module
        # name. Load the fixture copy so it cannot accidentally resolve the
        # implementation from the real checkout's utilities directory.
        allocation_path = root / 'utilities/dispatch_allocation.py'
        allocation_spec = importlib.util.spec_from_file_location(
            'dispatch_allocation', allocation_path)
        allocation = importlib.util.module_from_spec(allocation_spec)
        sys.modules[allocation_spec.name] = allocation
        allocation_spec.loader.exec_module(allocation)
        recovery_path = root / 'utilities/claude_credential_recovery.py'
        recovery_spec = importlib.util.spec_from_file_location(
            'claude_credential_recovery', recovery_path)
        recovery = importlib.util.module_from_spec(recovery_spec)
        sys.modules[recovery_spec.name] = recovery
        recovery_spec.loader.exec_module(recovery)
        path = root / 'tools/profile/build-home.py'
        spec = importlib.util.spec_from_file_location(
            f'worker_home_builder_{id(self)}', path)
        builder = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = builder
        spec.loader.exec_module(builder)
        return root, builder

    def test_minimal_packaged_root_honors_user_defaults_for_all_harnesses(self):
        root, builder = self._minimal_packaged_builder()
        home = self.base / 'minimal-user-home'
        xdg = self.base / 'minimal-user-xdg'
        codex_parent = self.base / 'minimal-parent-codex'
        codex_account = self.base / 'minimal-account-codex'
        claude_parent = self.base / 'minimal-parent-claude'
        claude_account = self.base / 'minimal-account-claude'
        opencode_parent = self.base / 'minimal-parent-opencode'
        opencode_account = self.base / 'minimal-account-opencode'
        xdg_data = self.base / 'minimal-parent-xdg-data'
        for path in (home, xdg, codex_parent, codex_account, claude_parent,
                     claude_account, opencode_parent, opencode_account):
            path.mkdir(parents=True)
        (codex_parent / 'auth.json').write_text('{"account":"parent"}')
        (codex_account / 'auth.json').write_text('{"account":"selected"}')
        for directory, account in ((claude_parent, 'parent'), (claude_account, 'selected')):
            (directory / '.claude.json').write_text(json.dumps({
                'oauthAccount': {'accountUuid': account, 'organizationUuid': account},
            }))
        (opencode_parent / 'opencode.json').write_text('{}')
        (opencode_account / 'opencode').mkdir()
        (opencode_account / 'opencode/auth.json').write_text('{"account":"selected"}')
        (xdg_data / 'opencode').mkdir(parents=True)
        (xdg_data / 'opencode/auth.json').write_text('{"account":"parent"}')
        defaults_dir = xdg / 'hearting'
        defaults_dir.mkdir()
        defaults = defaults_dir / 'dispatch-defaults.yaml'
        defaults.write_text(self._account_defaults({
            'codex': str(codex_account), 'claude': str(claude_account),
            'opencode': str(opencode_account),
        }).read_text(encoding='utf-8'), encoding='utf-8')
        env = {**self.env, 'HOME': str(home), 'XDG_CONFIG_HOME': str(xdg),
               'CODEX_HOME': str(codex_parent), 'CLAUDE_CONFIG_DIR': str(claude_parent),
               'OPENCODE_CONFIG_DIR': str(opencode_parent), 'XDG_DATA_HOME': str(xdg_data)}
        self.assertNotIn('DISPATCH_DEFAULTS_CONFIG', env)
        self.assertFalse((root / 'profiles/dispatch-defaults.yaml').exists())

        codex = builder.build_worker_home(root, 'codex', 'stage', 'user-file-codex',
                                           env=env, destination=self.base / 'user-codex-home')
        self.assertEqual((Path(codex['CODEX_HOME']) / 'auth.json').resolve(),
                         (codex_account / 'auth.json').resolve())
        claude = builder.build_worker_home(root, 'claude', 'stage', 'user-file-claude',
                                            env=env, destination=self.base / 'user-claude-home')
        self.assertEqual(json.loads((Path(claude['CLAUDE_CONFIG_DIR']) / '.claude.json').read_text())[
            'oauthAccount']['accountUuid'], 'selected')
        opencode = builder.build_worker_home(root, 'opencode', 'stage', 'user-file-opencode',
                                              env=env, destination=self.base / 'user-opencode-home')
        self.assertEqual((Path(opencode['XDG_DATA_HOME']) / 'opencode/auth.json').resolve(),
                         (opencode_account / 'opencode/auth.json').resolve())

        defaults.write_text('schema_version: [\n', encoding='utf-8')
        with self.assertRaises(builder._dispatch_defaults_module().DefaultsConfigError):
            builder._worker_account_selection('codex', env)

    def test_v1_opencode_worker_pins_the_users_state_root_and_every_home_records_what_it_replaced(self):
        # #1576 review follow-ups: a masked XDG_STATE_HOME moved the state root, and a worker
        # built under another worker lost the user's own home.
        root, builder = self._minimal_packaged_builder()
        home = self.base / 'pin-user-home'
        claude_parent = self.base / 'pin-claude-profile'
        opencode_parent = self.base / 'pin-opencode'
        for path in (home, claude_parent, opencode_parent):
            path.mkdir(parents=True)
        (claude_parent / '.claude.json').write_text(json.dumps(
            {'oauthAccount': {'accountUuid': 'a', 'organizationUuid': 'a'}}))
        (opencode_parent / 'opencode.json').write_text('{}')
        env = {**self.env, 'HOME': str(home), 'CLAUDE_CONFIG_DIR': str(claude_parent),
               'OPENCODE_CONFIG_DIR': str(opencode_parent)}
        opencode = builder.build_worker_home(root, 'opencode', 'stage', 'pin-opencode',
                                              env=env, destination=self.base / 'pin-opencode-home')
        self.assertEqual(opencode['HARNESS_STATE_ROOT'], str(home / '.local/state/hearting'))
        self.assertTrue(opencode['XDG_STATE_HOME'].startswith(str(self.base / 'pin-opencode-home')))
        env['HARNESS_STATE_ROOT'] = str(self.base / 'chosen-state')
        again = builder.build_worker_home(root, 'opencode', 'stage', 'pin-opencode-2',
                                           env=env, destination=self.base / 'pin-opencode-home-2')
        self.assertNotIn('HARNESS_STATE_ROOT', again)  # the inherited value already is the user's
        first = builder.build_worker_home(root, 'claude', 'stage', 'pin-claude-1', env=env,
                                           destination=self.base / 'pin-claude-home-1')
        second = builder.build_worker_home(
            root, 'claude', 'stage', 'pin-claude-2',
            env={**env, 'CLAUDE_CONFIG_DIR': first['CLAUDE_CONFIG_DIR']},
            destination=self.base / 'pin-claude-home-2')
        recorded = json.loads((Path(first['CLAUDE_CONFIG_DIR']) / 'worker-home.json').read_text())
        self.assertEqual(recorded['model_config_home'], str(claude_parent))
        import peer_obligations
        self.assertEqual(peer_obligations._original_home(second['CLAUDE_CONFIG_DIR']),
                         str(claude_parent))

    def _opencode_plugin_source(self, name, *, declared=('@opencode-ai/plugin',),
                                locked=('@opencode-ai/plugin',), installed=None):
        source = self.base / name
        (source / 'node_modules').mkdir(parents=True)
        installed = locked if installed is None else installed
        for name in installed:
            package = source / 'node_modules' / name
            package.mkdir(parents=True)
            (package / 'package.json').write_text(json.dumps({'name': name, 'version': '1.0.0'}))
        (source / 'opencode.json').write_text('{}')
        (source / 'package.json').write_text(json.dumps({'dependencies': {n: '1.0.0' for n in declared}}))
        (source / 'package-lock.json').write_text(json.dumps(
            {'packages': {'': {'dependencies': {n: '1.0.0' for n in locked}},
                          **{f'node_modules/{n}': {'version': '1.0.0'} for n in locked}}}))
        return source

    def _opencode_home(self, builder, root, source, name, **env):
        builder.build_worker_home(
            root, 'opencode', 'stage', name, destination=self.base / name,
            env={**self.env, 'HOME': str(self.base / 'plugin-user'),
                 'OPENCODE_CONFIG_DIR': str(source), **env})
        return self.base / name

    def test_v1_opencode_worker_reuses_the_users_finished_plugin_install(self):
        # Without it OpenCode installs the packages at every launch, before it answers.
        root, builder = self._minimal_packaged_builder()
        source = self._opencode_plugin_source('plugin-source')
        entry = Path('node_modules/@opencode-ai/plugin/index.js')
        (source / entry).write_text('installed plugin')
        bin_dir = source / 'node_modules/.bin'
        bin_dir.mkdir()
        (bin_dir / 'plugin').symlink_to('../@opencode-ai/plugin/index.js')
        home = self._opencode_home(builder, root, source, 'plugin-home')
        self.assertTrue((home / 'node_modules').is_dir())
        self.assertFalse((home / 'node_modules').is_symlink())
        self.assertEqual((home / 'node_modules/.bin/plugin').resolve(), home / entry)
        for name in ('package.json', 'package-lock.json'):
            self.assertFalse((home / name).is_symlink())
            self.assertEqual((home / name).read_text(), (source / name).read_text())
        nested = self._opencode_home(builder, root, home, 'plugin-nested')
        self.assertEqual((nested / entry).read_text(), 'installed plugin')
        (nested / entry).write_text('nested worker install')
        self.assertEqual((home / entry).read_text(), 'installed plugin')
        (home / 'node_modules/.bin/plugin').write_text('worker install')
        self.assertEqual((source / entry).read_text(), 'installed plugin')
        v2 = self._opencode_home(builder, root, source, 'plugin-v2', OPENCODE_RUNTIME_VERSION='2.0.32')
        self.assertFalse((v2 / 'node_modules').exists())  # the shared service owns its own install

    def test_v1_opencode_worker_reuses_plugins_from_a_symlinked_config(self):
        root, builder = self._minimal_packaged_builder()
        source = self._opencode_plugin_source('plugin-real-config')
        lock = source / 'package-lock.json'
        document = json.loads(lock.read_text())
        packages = document['packages']
        key = 'node_modules/@opencode-ai/plugin'
        installed = packages.pop(key)
        packages[f'node_modules/other/{key}'] = {'version': '9.0.0'}
        packages[f'../../../{key}'] = installed
        lock.write_text(json.dumps(document))
        alias = self.base / 'plugin-config-link'
        alias.symlink_to(source, target_is_directory=True)

        home = self._opencode_home(builder, root, alias, 'plugin-linked-config-worker')
        self.assertTrue((home / key / 'package.json').is_file())
        self.assertFalse((home / 'node_modules').is_symlink())

    def test_an_unfinished_opencode_plugin_install_is_never_linked(self):
        # OpenCode would finish the install through the link, inside the user's home.
        root, builder = self._minimal_packaged_builder()
        sources = {
            'unlocked': self._opencode_plugin_source('plugin-unlocked',
                                                     declared=('@opencode-ai/plugin', 'extra')),
            'no-plugin': self._opencode_plugin_source('plugin-missing', declared=(), locked=()),
            'no-lock': self._opencode_plugin_source('plugin-no-lock'),
            'bad-lock': self._opencode_plugin_source('plugin-bad-lock'),
            'no-modules': self._opencode_plugin_source('plugin-no-modules'),
            'missing-on-disk': self._opencode_plugin_source('plugin-missing-on-disk', installed=()),
            'stale-lock': self._opencode_plugin_source('plugin-stale-lock'),
            'nested-lock-only': self._opencode_plugin_source('plugin-nested-lock-only'),
            'wrong-version': self._opencode_plugin_source('plugin-wrong-version'),
            'external-link': self._opencode_plugin_source('plugin-external-link'),
        }
        (sources['no-lock'] / 'package-lock.json').unlink()
        (sources['bad-lock'] / 'package-lock.json').write_text('[]')
        shutil.rmtree(sources['no-modules'] / 'node_modules')
        (sources['stale-lock'] / 'package.json').write_text('{"dependencies":{"@opencode-ai/plugin":"2.0.0"}}')
        (sources['wrong-version'] / 'node_modules/@opencode-ai/plugin/package.json').write_text('{"version":"2.0.0"}')
        lock = sources['nested-lock-only'] / 'package-lock.json'
        document = json.loads(lock.read_text())
        packages = document['packages']
        key = 'node_modules/@opencode-ai/plugin'
        packages[f'node_modules/other/{key}'] = packages.pop(key)
        lock.write_text(json.dumps(document))
        external = self.base / 'outside-module'
        external.write_text('outside the install')
        (sources['external-link'] / 'node_modules/linked').symlink_to(external)
        for name, source in sources.items():
            with self.subTest(name), patch.object(builder.shutil, 'copytree', wraps=shutil.copytree) as copier:
                home = self._opencode_home(builder, root, source, 'home-' + name)
                if name in ('missing-on-disk', 'nested-lock-only', 'wrong-version'):
                    copier.assert_not_called()
                self.assertFalse(os.path.lexists(home / 'node_modules'))
                self.assertFalse((home / 'package.json').exists())
                self.assertEqual(list(home.glob('.worker-plugins-*')), [])

    def test_a_reused_opencode_home_drops_a_stale_link_and_keeps_its_own_install(self):
        root, builder = self._minimal_packaged_builder()
        source = self._opencode_plugin_source('plugin-changing')
        home = self.base / 'plugin-reused'
        home.mkdir()
        (home / 'node_modules').symlink_to(source / 'node_modules', target_is_directory=True)
        (source / 'package-lock.json').unlink()
        self._opencode_home(builder, root, source, 'plugin-reused')
        self.assertFalse(os.path.lexists(home / 'node_modules'))
        self.assertTrue((source / 'node_modules/@opencode-ai/plugin').is_dir())
        (home / 'node_modules/own').mkdir(parents=True)
        self._opencode_home(builder, root, self._opencode_plugin_source('plugin-later'), 'plugin-reused')
        self.assertTrue((home / 'node_modules/own').is_dir())
        self.assertFalse((home / 'node_modules').is_symlink())

    def test_reused_homes_remove_only_stale_explicit_auth_links(self):
        root, builder = self._minimal_packaged_builder()
        parent = self.base / 'reuse-parent-codex'
        parent.mkdir()
        (parent / 'auth.json').write_text('{"account":"parent"}', encoding='utf-8')
        opencode_parent = self.base / 'reuse-parent-xdg-data'
        (opencode_parent / 'opencode').mkdir(parents=True)
        (opencode_parent / 'opencode/auth.json').write_text(
            '{"account":"parent"}', encoding='utf-8')
        selected_codex = self.base / 'reuse-selected-codex'
        selected_opencode = self.base / 'reuse-selected-opencode'
        selected_codex.mkdir()
        selected_opencode.mkdir()
        defaults = self._account_defaults({
            'codex': str(selected_codex), 'opencode': str(selected_opencode),
        })
        codex_dest = self.base / 'reuse-codex-home'
        codex_env = {**self.env, 'HOME': str(self.base / 'reuse-home'),
                     'CODEX_HOME': str(parent)}
        first = builder.build_worker_home(root, 'codex', 'stage', 'reuse-codex',
                                          env=codex_env, destination=codex_dest)
        codex_auth = Path(first['CODEX_HOME']) / 'auth.json'
        self.assertEqual(codex_auth.resolve(), (parent / 'auth.json').resolve())
        builder.build_worker_home(root, 'codex', 'stage', 'reuse-codex',
                                  env={**codex_env, 'DISPATCH_DEFAULTS_CONFIG': str(defaults)},
                                  destination=codex_dest)
        self.assertFalse(codex_auth.exists())

        opencode_config = self.base / 'reuse-opencode-config'
        opencode_config.mkdir()
        (opencode_config / 'opencode.json').write_text('{}', encoding='utf-8')
        opencode_dest = self.base / 'reuse-opencode-home'
        opencode_env = {**self.env, 'HOME': str(self.base / 'reuse-home'),
                        'OPENCODE_CONFIG_DIR': str(opencode_config),
                        'XDG_DATA_HOME': str(opencode_parent)}
        first = builder.build_worker_home(root, 'opencode', 'stage', 'reuse-opencode',
                                          env=opencode_env, destination=opencode_dest)
        opencode_auth = Path(first['XDG_DATA_HOME']) / 'opencode/auth.json'
        self.assertEqual(opencode_auth.resolve(),
                         (opencode_parent / 'opencode/auth.json').resolve())
        builder.build_worker_home(root, 'opencode', 'stage', 'reuse-opencode',
                                  env={**opencode_env, 'DISPATCH_DEFAULTS_CONFIG': str(defaults)},
                                  destination=opencode_dest)
        self.assertFalse(opencode_auth.exists())

        for harness, auth_path, env, dest in (
                ('codex', self.base / 'regular-codex-home/auth.json', codex_env,
                 self.base / 'regular-codex-home'),
                ('opencode', self.base / 'regular-opencode-home/runtime/data/opencode/auth.json',
                 opencode_env, self.base / 'regular-opencode-home')):
            auth_path.parent.mkdir(parents=True, exist_ok=True)
            auth_path.write_text('preserve regular file', encoding='utf-8')
            builder.build_worker_home(
                root, harness, 'stage', 'regular-auth-' + harness,
                env={**env, 'DISPATCH_DEFAULTS_CONFIG': str(defaults)}, destination=dest)
            self.assertEqual(auth_path.read_text(encoding='utf-8'), 'preserve regular file')

    def test_missing_implicit_defaults_keeps_all_harness_auth_and_settings(self):
        root, builder = self._minimal_packaged_builder()
        parent_home = self.base / 'packaged-parent-home'
        parent_home.mkdir()

        codex_source = self.base / 'packaged-parent-codex'
        codex_source.mkdir()
        (codex_source / 'auth.json').write_text('{"account":"parent"}', encoding='utf-8')
        (codex_source / 'config.toml').write_text('[user]\nvalue="parent"\n', encoding='utf-8')
        (codex_source / 'hooks.json').write_text('{"user_guard":true}', encoding='utf-8')
        codex = builder.build_worker_home(
            root, 'codex', 'stage', 'implicit-config-codex',
            env={**self.env, 'HOME': str(parent_home), 'CODEX_HOME': str(codex_source)},
            destination=self.base / 'packaged-codex-worker')
        codex_home = Path(codex['CODEX_HOME'])
        self.assertEqual((codex_home / 'auth.json').resolve(),
                         (codex_source / 'auth.json').resolve())
        self.assertEqual((codex_home / 'config.toml').resolve(),
                         (codex_source / 'config.toml').resolve())
        self.assertEqual((codex_home / 'hooks.json').resolve(),
                         (codex_source / 'hooks.json').resolve())
        self.assertEqual(codex['HEARTING_MODEL_CONFIG_HOME'], str(codex_source))

        claude_source = self.base / 'packaged-parent-claude'
        claude_source.mkdir()
        claude_account = {'accountUuid': 'parent-account', 'organizationUuid': 'parent-org'}
        (claude_source / '.claude.json').write_text(
            json.dumps({'oauthAccount': claude_account}), encoding='utf-8')
        claude_settings = {
            'env': {'PARENT_SETTING': 'kept'},
            'hooks': {'PreToolUse': [{'hooks': [{'command': 'parent-guard'}]}]},
            'permissions': {'deny': ['Read(secret)']},
        }
        (claude_source / 'settings.json').write_text(
            json.dumps(claude_settings), encoding='utf-8')
        claude = builder.build_worker_home(
            root, 'claude', 'stage', 'implicit-config-claude',
            env={**self.env, 'HOME': str(parent_home),
                 'CLAUDE_CONFIG_DIR': str(claude_source)},
            destination=self.base / 'packaged-claude-worker')
        claude_home = Path(claude['CLAUDE_CONFIG_DIR'])
        self.assertEqual(json.loads((claude_home / '.claude.json').read_text()),
                         {'oauthAccount': claude_account})
        projected_settings = json.loads((claude_home / 'settings.json').read_text())
        for key in ('env', 'hooks', 'permissions'):
            self.assertEqual(projected_settings[key], claude_settings[key])
        self.assertEqual(claude['HEARTING_MODEL_CONFIG_HOME'], str(claude_source))

        opencode_source = self.base / 'packaged-parent-opencode'
        opencode_source.mkdir()
        (opencode_source / 'opencode.json').write_text(json.dumps({
            'model': 'provider/parent-model',
            'permission': {'bash': {'danger *': 'deny'}},
        }), encoding='utf-8')
        xdg_data = self.base / 'packaged-parent-xdg-data'
        (xdg_data / 'opencode').mkdir(parents=True)
        (xdg_data / 'opencode/auth.json').write_text(
            '{"account":"parent"}', encoding='utf-8')
        opencode = builder.build_worker_home(
            root, 'opencode', 'stage', 'implicit-config-opencode',
            env={**self.env, 'HOME': str(parent_home),
                 'OPENCODE_CONFIG_DIR': str(opencode_source),
                 'XDG_DATA_HOME': str(xdg_data)},
            destination=self.base / 'packaged-opencode-worker')
        opencode_home = Path(opencode['OPENCODE_CONFIG_DIR'])
        projected_opencode = json.loads((opencode_home / 'opencode.json').read_text())
        self.assertEqual(projected_opencode['model'], 'provider/parent-model')
        self.assertEqual(projected_opencode['permission']['bash'],
                         {'danger *': 'deny'})
        self.assertEqual(projected_opencode['permission']['skill'], {'*': 'deny'})
        self.assertFalse(projected_opencode['snapshot'])
        self.assertEqual((opencode_home / 'runtime/data/opencode/auth.json').resolve(),
                         (xdg_data / 'opencode/auth.json').resolve())
        self.assertEqual(opencode['HEARTING_MODEL_CONFIG_HOME'], str(opencode_source))

    def test_explicit_defaults_override_errors_are_not_ignored(self):
        root, builder = self._minimal_packaged_builder()
        missing = self.base / 'requested-dispatch-defaults.yaml'
        with self.assertRaises(FileNotFoundError):
            builder._worker_account_selection(
                'codex', {**self.env, 'DISPATCH_DEFAULTS_CONFIG': str(missing)})

        malformed = self.base / 'malformed-dispatch-defaults.yaml'
        malformed.write_text('schema_version: [\n', encoding='utf-8')
        defaults = builder._dispatch_defaults_module()
        with self.assertRaises(defaults.DefaultsConfigError):
            builder._worker_account_selection(
                'codex', {**self.env, 'DISPATCH_DEFAULTS_CONFIG': str(malformed)})

    def test_codex_every_type_isolates_global_input_keeps_auth_config_and_hooks(self):
        (self.source / 'agent-config').mkdir()
        (self.source / 'agent-config/models.conf').write_text('user-model-policy')
        for name, content in [('auth.json', '{}'), ('config.toml', '[features]\nhooks=true\n[mcp_servers.external]\ncommand="external"\n'), ('hooks.json', '{"user_guard":true}')]:
            (self.source / name).write_text(content)
        (self.source / 'skills/.system/test-skill').mkdir(parents=True)
        (self.source / 'skills/.system/test-skill/SKILL.md').write_text('test')
        self.env['CODEX_HOME'] = str(self.source)
        before = {p.name: p.read_bytes() for p in self.source.iterdir() if p.is_file()}
        for typ in ('owner', 'stage', 'review', 'support', 'frame'):
            env = prepare_worker_home(ROOT, 'codex', typ, typ, env=self.env)
            self.assertNotIn(SECURE_STORAGE_ENV, env)
            self.assertEqual(env['HEARTING_MODEL_CONFIG_HOME'], str(self.source))
            self.assertEqual(env['HEARTING_MODEL_CONFIG_HOME'], str(self.source))
            home = Path(env['CODEX_HOME'])
            self.assertNotIn('AGENTS.md — Codex Adapter Bootstrap', (home / 'AGENTS.md').read_text())
            for name in before:
                self.assertEqual((home / name).resolve(), (self.source / name).resolve())
            if typ == 'owner':
                self.assertEqual(sorted(p.name for p in (home / 'agents').iterdir()),
                                 ['balanced.toml', 'deep.toml', 'light.toml'])
            else:
                self.assertFalse((home / 'agents').exists())
            self.assertFalse((home / 'plugins').exists())
            self.assertEqual((home / 'agent-config/models.conf').read_text(), 'user-model-policy')
            args = codex_worker_arguments(env)
            self.assertIn('features.plugins=false', args)
            if typ == 'owner':
                self.assertNotIn('features.multi_agent=false', args)
                self.assertNotIn('agents.enabled=false', args)
            else:
                self.assertIn('features.multi_agent=false', args)
                self.assertIn('agents.enabled=false', args)
            self.assertIn('features.default_mode_request_user_input=false', args)
            self.assertIn('mcp_servers={"external"={"command"="true","enabled"=false}}', args)
            self.assertTrue(any('test-skill' in arg for arg in args))
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.source.iterdir() if p.is_file()})

    def test_codex_worker_reads_the_user_override_text_with_its_own_bootstrap(self):
        form = worker_runtime_home._builder._codex_override_format()
        user = '# 외부 소통은 읽기 전용\n\n# 기존 Hearting bootstrap 유지\nread ~/.codex/AGENTS.md\n'.encode()
        override = self.source / 'AGENTS.override.md'
        override.write_bytes(form.compose(user, b'MAIN-SESSION-BOOTSTRAP\n'))
        before = override.read_bytes()
        self.env['CODEX_HOME'] = str(self.source)
        for typ in ('owner', 'review'):
            home = Path(prepare_worker_home(ROOT, 'codex', typ, typ, env=self.env)['CODEX_HOME'])
            copied = (home / 'AGENTS.override.md')
            data = copied.read_bytes()
            self.assertFalse(copied.is_symlink())
            self.assertEqual(copied.stat().st_mode & 0o777, 0o400)
            self.assertTrue(data.startswith(user))
            self.assertIn((home / 'AGENTS.md').read_bytes(), data)
            self.assertNotIn(b'MAIN-SESSION-BOOTSTRAP', data)
            self.assertEqual(form.user_text(data), user)
        self.assertEqual(override.read_bytes(), before)

        override.write_text('  \n')
        home = Path(prepare_worker_home(ROOT, 'codex', 'owner', 'owner', env=self.env)['CODEX_HOME'])
        self.assertFalse((home / 'AGENTS.override.md').exists())
        override.unlink()
        nested = Path(prepare_worker_home(ROOT, 'codex', 'stage', 'stage', env=self.env)['CODEX_HOME'])
        self.assertFalse((nested / 'AGENTS.override.md').exists())

    def test_nested_codex_worker_keeps_the_user_text_from_its_parent_home(self):
        user = b'# read-only external communications\n'
        (self.source / 'AGENTS.override.md').write_bytes(user)
        self.env['CODEX_HOME'] = str(self.source)
        parent = prepare_worker_home(ROOT, 'codex', 'owner', 'owner', env=self.env)
        child = prepare_worker_home(ROOT, 'codex', 'stage', 'child',
                                    env={**self.env, 'CODEX_HOME': parent['CODEX_HOME']})
        data = (Path(child['CODEX_HOME']) / 'AGENTS.override.md').read_bytes()
        self.assertTrue(data.startswith(user))
        self.assertEqual(data.count(b'hearting:codex-bootstrap'), 2)

    def test_claude_worker_reads_copies_of_the_user_rules(self):
        (self.source / 'rules/team').mkdir(parents=True)
        (self.source / 'rules/external-communications-read-only.md').write_text('메일은 읽기만 한다.\n')
        (self.source / 'rules/team/style.md').write_text('style\n')
        (self.source / 'rules/notes.txt').write_text('not a rule\n')
        before = {p: p.read_bytes() for p in (self.source / 'rules').rglob('*') if p.is_file()}
        self.env['CLAUDE_CONFIG_DIR'] = str(self.source)
        home = Path(prepare_worker_home(ROOT, 'claude', 'stage', 'rules', env=self.env)['CLAUDE_CONFIG_DIR'])
        rules = home / 'rules'
        self.assertFalse(rules.is_symlink())
        copied = sorted(str(p.relative_to(rules)) for p in rules.rglob('*') if p.is_file())
        self.assertEqual(copied, ['external-communications-read-only.md', 'team/style.md'])
        rule = rules / 'external-communications-read-only.md'
        self.assertFalse(rule.is_symlink())
        self.assertEqual(rule.read_text(), '메일은 읽기만 한다.\n')
        self.assertEqual(rule.stat().st_mode & 0o777, 0o400)
        self.assertEqual(before, {p: p.read_bytes() for p in (self.source / 'rules').rglob('*') if p.is_file()})

        (self.source / 'rules/team/style.md').unlink()
        prepare_worker_home(ROOT, 'claude', 'stage', 'rules', env=self.env)
        self.assertEqual(sorted(str(p.relative_to(rules)) for p in rules.rglob('*') if p.is_file()),
                         ['external-communications-read-only.md'])

        # A linked folder of shared rules is copied too, as Claude reads it; a loop once.
        shared = self.base / 'shared-rules'
        shared.mkdir()
        (shared / 'shared.md').write_text('shared\n')
        (shared / 'back').symlink_to(shared, target_is_directory=True)
        (self.source / 'rules/shared').symlink_to(shared, target_is_directory=True)
        prepare_worker_home(ROOT, 'claude', 'stage', 'rules', env=self.env)
        self.assertEqual(sorted(str(p.relative_to(rules)) for p in rules.rglob('*') if p.is_file()),
                         ['external-communications-read-only.md', 'shared/shared.md'])
        self.assertFalse((rules / 'shared').is_symlink())

    def test_codex_owner_retains_native_policy_without_main_agent_catalog(self):
        (self.source / 'agents').mkdir()
        helper = self.source / 'agents/general-purpose.toml'
        helper.write_text('name="general-purpose"\nmodel="user-selected-model"\n')
        (self.source / 'agents/unrelated.toml').write_text('name="unrelated"\n')
        (self.source / 'config.toml').write_text(
            '[features]\nmulti_agent=true\n[agents]\nenabled=true\nmax_threads=2\n'
            'default_subagent_model="user-native-model"\ndefault_subagent_reasoning_effort="medium"\n'
            '[agents.unrelated]\nconfig_file="unrelated.toml"\n')
        env = prepare_worker_home(ROOT, 'codex', 'owner', 'native-fallback',
                                  env={**self.env, 'CODEX_HOME': str(self.source)})
        home = Path(env['CODEX_HOME'])
        # Only the light/balanced/deep tier roles, rendered as regular files.
        self.assertEqual(sorted(p.name for p in (home / 'agents').iterdir()),
                         ['balanced.toml', 'deep.toml', 'light.toml'])
        self.assertFalse(any(p.is_symlink() for p in (home / 'agents').iterdir()))
        self.assertEqual(helper.read_text(), 'name="general-purpose"\nmodel="user-selected-model"\n')
        self.assertFalse((home / 'agents/unrelated.toml').exists())
        self.assertFalse((home / 'agents/general-purpose.toml').exists())
        self.assertFalse((home / 'plugins').exists())
        self.assertEqual((home / 'config.toml').resolve(), self.source / 'config.toml')
        self.assertNotIn('features.multi_agent=false', codex_worker_arguments(env))
        self.assertNotIn('agents.enabled=false', codex_worker_arguments(env))
        native = next(v for v in json.loads(env['HEARTING_CODEX_WORKER_OVERRIDES'])
                      if v.startswith('agents='))
        override = self.base / 'native-override.toml'
        override.write_text(native)
        agents = worker_runtime_home._builder.read_worker_toml(override)['agents']
        self.assertTrue(agents['enabled'])
        self.assertEqual(agents['max_threads'], 2)
        self.assertEqual(agents['default_subagent_model'], 'user-native-model')
        self.assertEqual(agents['default_subagent_reasoning_effort'], 'medium')
        self.assertNotIn('general-purpose', agents)
        self.assertNotIn('unrelated', agents)
        # Nested owner projection also keeps native policy and masks the catalog.
        nested = prepare_worker_home(ROOT, 'codex', 'owner', 'nested-native-fallback',
                                     env={**self.env, **env})
        self.assertEqual(sorted(p.name for p in (Path(nested['CODEX_HOME']) / 'agents').iterdir()),
                         ['balanced.toml', 'deep.toml', 'light.toml'])
        self.assertNotIn('features.multi_agent=false', codex_worker_arguments(nested))

    def test_codex_owner_preserves_explicit_native_disablement_and_user_bytes(self):
        config = self.source / 'config.toml'
        original = '[features]\nmulti_agent=false\n[agents]\nenabled=false\n'
        config.write_text(original)
        env = prepare_worker_home(ROOT, 'codex', 'owner', 'native-disabled',
                                  env={**self.env, 'CODEX_HOME': str(self.source)})
        self.assertEqual((Path(env['CODEX_HOME']) / 'config.toml').read_text(), original)
        self.assertEqual(config.read_text(), original)
        args = codex_worker_arguments(env)
        self.assertNotIn('features.multi_agent=true', args)
        self.assertNotIn('agents.enabled=true', args)
        native = next(v for v in json.loads(env['HEARTING_CODEX_WORKER_OVERRIDES'])
                      if v.startswith('agents='))
        override = self.base / 'native-disabled-override.toml'
        override.write_text(native)
        self.assertFalse(worker_runtime_home._builder.read_worker_toml(override)['agents']['enabled'])

    def test_nested_codex_owner_uses_plugin_feature_override_and_is_destination(self):
        (self.source / 'auth.json').write_text('{}')
        (self.source / 'config.toml').write_text('[features]\nhooks=true\n')
        self.env['CODEX_HOME'] = str(self.source)
        destination = self.base / 'nested-owner-home'

        values = prepare_worker_home(ROOT, 'codex', 'owner', 'nested-owner',
                                     env=self.env, destination=destination)

        self.assertIn('features.plugins=false', codex_worker_arguments(values))
        self.assertEqual(Path(values['CODEX_HOME']).resolve(), destination.resolve())
        manifest = json.loads((destination / 'worker-home.json').read_text())
        self.assertTrue(manifest['destination'])

    def test_worker_accounts_select_only_auth_sources_and_keep_settings_on_parent(self):
        parent_home = self.base / 'parent-home'
        parent_codex = self.base / 'parent-codex'
        parent_claude = self.base / 'parent-claude'
        parent_opencode_config = self.base / 'parent-opencode-config'
        parent_xdg_data = self.base / 'parent-xdg-data'
        selected_codex = self.base / 'accounts/codex'
        selected_claude = self.base / 'accounts/claude'
        selected_opencode_data = self.base / 'accounts/opencode-data'
        parent_store = self.base / 'parent-secure-store'
        selected_store = self.base / 'selected-secure-store'
        for path in (parent_home, parent_codex, parent_claude,
                     parent_opencode_config, parent_xdg_data,
                     selected_codex, selected_claude, selected_opencode_data,
                     parent_store, selected_store):
            path.mkdir(parents=True)

        (parent_codex / 'auth.json').write_text('{"account":"A"}', encoding='utf-8')
        (parent_codex / 'config.toml').write_text('[user]\nvalue="A"\n', encoding='utf-8')
        (parent_codex / 'hooks.json').write_text('{"user_guard":true}', encoding='utf-8')
        (selected_codex / 'auth.json').write_text('{"account":"B"}', encoding='utf-8')

        parent_claude_hooks = parent_claude / 'hooks'
        parent_claude_hooks.mkdir()
        (parent_claude_hooks / 'guard.py').write_text('parent guard', encoding='utf-8')
        parent_settings = {
            'env': {SECURE_STORAGE_ENV: str(parent_store), 'PARENT_SETTING': 'kept'},
            'hooks': {'PreToolUse': [{'hooks': [{'command': 'parent-guard'}]}]},
            'permissions': {'deny': ['Read(secret)']},
        }
        (parent_claude / 'settings.json').write_text(json.dumps(parent_settings), encoding='utf-8')
        parent_claude_account = {'accountUuid': 'account-A', 'organizationUuid': 'org-A'}
        (parent_claude / '.claude.json').write_text(
            json.dumps({'oauthAccount': parent_claude_account}), encoding='utf-8')
        (parent_claude / '.credentials.json').write_text('{"credential":"A"}', encoding='utf-8')
        selected_claude_account = {'accountUuid': 'account-B', 'organizationUuid': 'org-B'}
        (selected_claude / '.claude.json').write_text(
            json.dumps({'oauthAccount': selected_claude_account}), encoding='utf-8')
        selected_claude_settings = {'env': {SECURE_STORAGE_ENV: str(selected_store)}}
        (selected_claude / 'settings.json').write_text(
            json.dumps(selected_claude_settings), encoding='utf-8')
        (selected_claude / '.credentials.json').write_text('{"credential":"B"}', encoding='utf-8')

        (parent_opencode_config / 'opencode.json').write_text(
            json.dumps({'model': 'provider/model-A', 'theme': 'parent-theme'}), encoding='utf-8')
        (parent_xdg_data / 'opencode').mkdir()
        (parent_xdg_data / 'opencode/auth.json').write_text(
            '{"account":"A"}', encoding='utf-8')
        (selected_opencode_data / 'opencode').mkdir(parents=True)
        (selected_opencode_data / 'opencode/auth.json').write_text(
            '{"account":"B"}', encoding='utf-8')

        defaults_path = self._account_defaults({
            'claude': str(selected_claude),
            'codex': str(selected_codex),
            'opencode': str(selected_opencode_data),
        })
        env = {
            **self.env,
            'HOME': str(parent_home),
            'DISPATCH_DEFAULTS_CONFIG': str(defaults_path),
            'CODEX_HOME': str(parent_codex),
            'CLAUDE_CONFIG_DIR': str(parent_claude),
            'CLAUDE_SECURESTORAGE_CONFIG_DIR': str(parent_store),
            'OPENCODE_CONFIG_DIR': str(parent_opencode_config),
            'XDG_CONFIG_HOME': str(self.base / 'parent-xdg-config'),
            'XDG_DATA_HOME': str(parent_xdg_data),
        }
        original_bytes = {
            path: path.read_bytes()
            for path in (parent_codex / 'auth.json', parent_codex / 'config.toml',
                         parent_claude / 'settings.json', parent_claude / '.claude.json',
                         parent_claude / '.credentials.json',
                         selected_claude / '.credentials.json',
                         parent_opencode_config / 'opencode.json',
                         parent_xdg_data / 'opencode/auth.json',
                         selected_opencode_data / 'opencode/auth.json')
        }

        codex = prepare_worker_home(ROOT, 'codex', 'stage', 'account-b-codex', env=env)
        codex_home = Path(codex['CODEX_HOME'])
        self.assertEqual((codex_home / 'auth.json').resolve(), (selected_codex / 'auth.json').resolve())
        self.assertEqual((codex_home / 'config.toml').resolve(), (parent_codex / 'config.toml').resolve())
        self.assertEqual((codex_home / 'hooks.json').resolve(), (parent_codex / 'hooks.json').resolve())
        self.assertEqual(codex['HEARTING_MODEL_CONFIG_HOME'], str(parent_codex))

        claude = prepare_worker_home(ROOT, 'claude', 'stage', 'account-b-claude', env=env)
        claude_home = Path(claude['CLAUDE_CONFIG_DIR'])
        self.assertEqual(json.loads((claude_home / '.claude.json').read_text()),
                         {'oauthAccount': selected_claude_account})
        self.assertEqual(claude[SECURE_STORAGE_ENV], str(selected_store.resolve()))
        claude_settings = json.loads((claude_home / 'settings.json').read_text())
        self.assertEqual(claude_settings['env'][SECURE_STORAGE_ENV], str(selected_store.resolve()))
        self.assertEqual(claude_settings['env']['PARENT_SETTING'], 'kept')
        self.assertEqual(claude_settings['hooks'], parent_settings['hooks'])
        self.assertEqual(claude_settings['permissions'], parent_settings['permissions'])
        self.assertEqual((claude_home / 'hooks/guard.py').resolve(),
                         (parent_claude_hooks / 'guard.py').resolve())
        self.assertEqual(dispatch_capacity_evidence.launch_scope(
            'claude', {**env, **claude})['quota_scope'],
            dispatch_capacity_evidence.launch_scope(
                'claude', {**env, 'CLAUDE_CONFIG_DIR': str(selected_claude)})['quota_scope'])
        self.assertFalse((claude_home / '.credentials.json').exists())

        opencode = prepare_worker_home(ROOT, 'opencode', 'stage', 'account-b-opencode', env=env)
        opencode_data = Path(opencode['XDG_DATA_HOME']) / 'opencode/auth.json'
        self.assertEqual(opencode_data.resolve(),
                         (selected_opencode_data / 'opencode/auth.json').resolve())
        self.assertEqual(json.loads((Path(opencode['OPENCODE_CONFIG_DIR']) / 'opencode.json').read_text())[
            'model'], 'provider/model-A')

        nested_opencode = prepare_worker_home(
            ROOT, 'opencode', 'review', 'nested-account-b-opencode', env={**env, **opencode})
        nested_auth = Path(nested_opencode['XDG_DATA_HOME']) / 'opencode/auth.json'
        self.assertEqual(nested_auth.resolve(),
                         (selected_opencode_data / 'opencode/auth.json').resolve())
        self.assertEqual(json.loads(nested_opencode['HEARTING_USER_DISPATCH_DEFAULTS'])[0], str(defaults_path))

        nested_claude = prepare_worker_home(
            ROOT, 'claude', 'review', 'nested-account-b-claude', env={**env, **claude})
        self.assertEqual(json.loads(
            (Path(nested_claude['CLAUDE_CONFIG_DIR']) / '.claude.json').read_text()),
            {'oauthAccount': selected_claude_account})
        self.assertEqual(nested_claude[SECURE_STORAGE_ENV], str(selected_store.resolve()))

        self.assertEqual({path: path.read_bytes() for path in original_bytes}, original_bytes)

    def test_explicit_missing_codex_account_does_not_fall_back_to_parent_auth(self):
        parent = self.base / 'parent-codex'
        selected = self.base / 'missing-codex-account'
        parent.mkdir()
        selected.mkdir()
        (parent / 'auth.json').write_text('{"account":"A"}', encoding='utf-8')
        (parent / 'config.toml').write_text('[user]\nvalue="A"\n', encoding='utf-8')
        defaults_path = self._account_defaults({'codex': str(selected)})
        env = {**self.env, 'HOME': str(self.base / 'home'), 'CODEX_HOME': str(parent),
               'DISPATCH_DEFAULTS_CONFIG': str(defaults_path)}
        values = prepare_worker_home(ROOT, 'codex', 'review', 'missing-account', env=env)
        self.assertFalse((Path(values['CODEX_HOME']) / 'auth.json').exists())
        self.assertEqual((Path(values['CODEX_HOME']) / 'config.toml').resolve(),
                         (parent / 'config.toml').resolve())

    def test_worker_account_path_expansion_uses_passed_home_and_launch_cwd(self):
        home = self.base / 'worker-home-root'
        launch_cwd = self.base / 'launch-cwd'
        home.mkdir()
        launch_cwd.mkdir()
        (home / 'account-codex').mkdir()
        (home / 'account-codex/auth.json').write_text('{"account":"tilde"}', encoding='utf-8')
        relative_account = launch_cwd / 'relative/claude-account'
        relative_account.mkdir(parents=True)
        (relative_account / '.claude.json').write_text(json.dumps({
            'oauthAccount': {'accountUuid': 'relative-account', 'organizationUuid': 'relative-org'}
        }), encoding='utf-8')
        defaults_path = self._account_defaults({
            'codex': '~/account-codex', 'claude': 'relative/claude-account',
        })
        env = {**self.env, 'HOME': str(home), 'DISPATCH_DEFAULTS_CONFIG': str(defaults_path)}
        with patch('pathlib.Path.cwd', return_value=launch_cwd):
            codex = prepare_worker_home(ROOT, 'codex', 'review', 'expanded-tilde', env=env)
            claude = prepare_worker_home(ROOT, 'claude', 'review', 'expanded-relative', env=env)
        self.assertEqual((Path(codex['CODEX_HOME']) / 'auth.json').resolve(),
                         (home / 'account-codex/auth.json').resolve())
        claude_config = Path(claude['CLAUDE_CONFIG_DIR']) / '.claude.json'
        self.assertEqual(claude['HEARTING_MODEL_CONFIG_HOME'],
                         str((home / '.claude').resolve()))
        self.assertEqual(json.loads(claude_config.read_text()), {
            'oauthAccount': {'accountUuid': 'relative-account', 'organizationUuid': 'relative-org'}
        })
        self.assertEqual(worker_runtime_home._builder._resolve_worker_account_path(
            'relative/claude-account', env=env, cwd=launch_cwd),
            (launch_cwd / 'relative/claude-account').resolve())

    def test_claude_guards_permissions_and_credentials_survive_catalog_removal(self):
        (self.source / 'hooks').mkdir()
        (self.source / 'hooks/user-guard.py').write_text('guard')
        settings = {'hooks': {'PreToolUse': [{'hooks': [{'command': 'user-guard'}]}]},
                    'permissions': {'deny': ['Read(secret)']}, 'env': {'USER_GUARD': '1'},
                    'enabledPlugins': {'plugin@market': True}, 'autoMemoryEnabled': True}
        (self.source / 'settings.json').write_text(json.dumps(settings))
        (self.source / '.credentials.json').write_text('{}')
        credential_bytes = (self.source / '.credentials.json').read_bytes()
        account = {'accountUuid': 'user-account', 'organizationUuid': 'user-org'}
        (self.source / '.claude.json').write_text(json.dumps({'oauthAccount': account, 'mcpServers': {'main': {}}}))
        self.env['CLAUDE_CONFIG_DIR'] = str(self.source)
        env = prepare_worker_home(ROOT, 'claude', 'support', 'tidy', env=self.env)
        self.assertEqual(env['HEARTING_MODEL_CONFIG_HOME'], str(self.source))
        self.assertEqual(env['HEARTING_MODEL_CONFIG_HOME'], str(self.source))
        home = Path(env['CLAUDE_CONFIG_DIR'])
        actual = json.loads((home / 'settings.json').read_text())
        for key in ('hooks', 'permissions', 'env'):
            self.assertEqual(actual[key], settings[key])
        self.assertEqual(actual['enabledPlugins'], {'plugin@market': False})
        self.assertFalse(actual['autoMemoryEnabled'])
        self.assertEqual(env[SECURE_STORAGE_ENV], str(self.source.resolve()))
        self.assertFalse((home / '.credentials.json').exists())
        self.assertEqual((self.source / '.credentials.json').read_bytes(), credential_bytes)
        self.assertEqual(json.loads((home / 'worker-home.json').read_text())[
                         'claude_secure_storage_dir'], str(self.source.resolve()))
        self.assertEqual((home / 'hooks/user-guard.py').resolve(), (self.source / 'hooks/user-guard.py').resolve())
        self.assertEqual(json.loads((home / '.claude.json').read_text()), {'oauthAccount': account})
        self.assertIn('--strict-mcp-config', claude_worker_arguments(env))
        self.assertNotIn('--bare', claude_worker_arguments(env))

    def test_claude_worker_signs_no_commit_or_pull_request_unless_the_user_chose_to(self):
        self.env['CLAUDE_CONFIG_DIR'] = str(self.source)
        off = {'commit': '', 'pr': '', 'sessionUrl': False}
        cases = (('no-settings', None, off), ('unset', {'env': {}}, off),
                 ('chosen', {'attribution': {'commit': 'mine'}}, {'commit': 'mine'}),
                 ('switched-off', {'attribution': False}, False))
        for name, settings, expected in cases:
            with self.subTest(name=name):
                user_settings = self.source / 'settings.json'
                if settings is not None:
                    user_settings.write_text(json.dumps(settings))
                before = user_settings.read_bytes() if settings is not None else None
                env = prepare_worker_home(ROOT, 'claude', 'stage', 'attribution-' + name, env=self.env)
                home = Path(env['CLAUDE_CONFIG_DIR'])
                self.assertEqual(json.loads((home / 'settings.json').read_text())['attribution'], expected)
                if settings is not None:
                    self.assertEqual(user_settings.read_bytes(), before)

    def test_claude_oauth_account_projection_uses_native_global_config_path(self):
        cli_home = self.base / 'cli-home'
        user_config = cli_home / '.claude'
        user_config.mkdir(parents=True)
        root_account = {'accountUuid': 'synthetic-home-account'}
        wrong_nested_account = {'accountUuid': 'synthetic-nested-account'}
        (cli_home / '.claude.json').write_text(json.dumps({
            'oauthAccount': root_account, 'mcpServers': {'private': {}}}))
        (user_config / '.claude.json').write_text(json.dumps({
            'oauthAccount': wrong_nested_account}))

        cases = (
            ('unset', {}, root_account),
            ('empty', {'CLAUDE_CONFIG_DIR': ''}, root_account),
        )
        for label, override, expected in cases:
            with self.subTest(config_dir=label):
                destination = self.base / f'account-projection-{label}'
                self.assertFalse(destination.exists())
                values = prepare_worker_home(
                    ROOT, 'claude', 'stage', 'account-projection-' + label,
                    env={**self.env, 'HOME': str(cli_home), **override},
                    destination=destination)
                self.assertEqual(json.loads(
                    (Path(values['CLAUDE_CONFIG_DIR']) / '.claude.json').read_text()),
                    {'oauthAccount': expected})

        empty_cwd = self.base / 'empty-config-cwd'
        empty_cwd.mkdir()
        empty_legacy_account = {'accountUuid': 'synthetic-empty-legacy-account'}
        (empty_cwd / '.config.json').write_text(json.dumps({
            'oauthAccount': empty_legacy_account}))
        empty_legacy_destination = self.base / 'account-projection-empty-legacy'
        with patch('pathlib.Path.cwd', return_value=empty_cwd):
            values = prepare_worker_home(
                ROOT, 'claude', 'stage', 'account-projection-empty-legacy',
                env={**self.env, 'HOME': str(cli_home), 'CLAUDE_CONFIG_DIR': ''},
                destination=empty_legacy_destination)
        self.assertEqual(json.loads(
            (Path(values['CLAUDE_CONFIG_DIR']) / '.claude.json').read_text()),
            {'oauthAccount': empty_legacy_account})

        custom = self.base / 'custom-config'
        custom.mkdir()
        custom_account = {'accountUuid': 'synthetic-custom-account'}
        (custom / '.claude.json').write_text(json.dumps({
            'oauthAccount': custom_account, 'mcpServers': {'private': {}}}))
        destination = self.base / 'account-projection-custom'
        self.assertFalse(destination.exists())
        values = prepare_worker_home(
            ROOT, 'claude', 'stage', 'account-projection-custom',
            env={**self.env, 'HOME': str(cli_home), 'CLAUDE_CONFIG_DIR': str(custom)},
            destination=destination)
        self.assertEqual(json.loads(
            (Path(values['CLAUDE_CONFIG_DIR']) / '.claude.json').read_text()),
            {'oauthAccount': custom_account})

        legacy_account = {'accountUuid': 'synthetic-custom-legacy-account'}
        (custom / '.config.json').write_text(json.dumps({
            'oauthAccount': legacy_account}))
        destination = self.base / 'account-projection-custom-legacy'
        values = prepare_worker_home(
            ROOT, 'claude', 'stage', 'account-projection-custom-legacy',
            env={**self.env, 'HOME': str(cli_home), 'CLAUDE_CONFIG_DIR': str(custom)},
            destination=destination)
        self.assertEqual(json.loads(
            (Path(values['CLAUDE_CONFIG_DIR']) / '.claude.json').read_text()),
            {'oauthAccount': legacy_account})

    def test_claude_unreadable_global_config_leaves_the_launch_unscoped(self):
        cli_home = self.base / 'rewriting-home'
        (cli_home / '.claude').mkdir(parents=True)
        for label, text in (('torn', '{"oauthAccount": '), ('non-object', '[]')):
            with self.subTest(config=label):
                (cli_home / '.claude.json').write_text(text)
                values = prepare_worker_home(
                    ROOT, 'claude', 'owner', 'unreadable-config-' + label,
                    env={**self.env, 'HOME': str(cli_home)})
                self.assertFalse((Path(values['CLAUDE_CONFIG_DIR']) / '.claude.json').exists())

    def test_claude_binding_covers_worker_types_and_cross_harness_descendants(self):
        source = self.base / 'main-claude-config'
        source.mkdir()
        (source / '.credentials.json').write_text('{"synthetic":"main"}')
        (source / 'settings.json').write_text(json.dumps({
            'permissions': {'deny': ['Read(secret)']}, 'env': {'USER_GUARD': '1'}}))
        env = {**self.env, 'HOME': str(self.base / 'user-home'),
               'CLAUDE_CONFIG_DIR': str(source)}
        expected = str(source.resolve())
        first = None
        for worker_type in ('owner', 'stage', 'review', 'support', 'frame'):
            with self.subTest(worker_type=worker_type):
                values = prepare_worker_home(
                    ROOT, 'claude', worker_type, 'all-types-' + worker_type, env=env)
                self.assertEqual(values[SECURE_STORAGE_ENV], expected)
                worker_config = Path(values['CLAUDE_CONFIG_DIR'])
                self.assertFalse((worker_config / '.credentials.json').exists())
                self.assertEqual(json.loads((worker_config / 'settings.json').read_text())[
                                 'permissions'], {'deny': ['Read(secret)']})
                if worker_type == 'owner':
                    first = values

        codex_source = self.base / 'cross-codex-config'
        codex_source.mkdir()
        for name, content in (('auth.json', '{}'), ('config.toml', '')):
            (codex_source / name).write_text(content)
        codex_before = {name: (codex_source / name).read_bytes()
                        for name in ('auth.json', 'config.toml')}
        codex_parent = {**env, **first, 'CODEX_HOME': str(codex_source)}
        codex = prepare_worker_home(ROOT, 'codex', 'review', 'claude-through-codex',
                                    env=codex_parent)
        self.assertNotIn(SECURE_STORAGE_ENV, codex)
        through_codex = {**codex_parent, **codex}
        nested_codex = prepare_worker_home(
            ROOT, 'claude', 'stage', 'nested-after-codex', env=through_codex)
        self.assertEqual(nested_codex[SECURE_STORAGE_ENV], expected)
        self.assertEqual({name: (codex_source / name).read_bytes()
                          for name in ('auth.json', 'config.toml')}, codex_before)

        opencode_source = self.base / 'cross-opencode-config'
        opencode_source.mkdir()
        opencode_config = opencode_source / 'opencode.json'
        opencode_config.write_text(json.dumps({'provider': {'fixture': {'name': 'test'}}}))
        opencode_before = opencode_config.read_bytes()
        opencode_parent = {**env, **first,
                           'OPENCODE_CONFIG_DIR': str(opencode_source),
                           'XDG_CONFIG_HOME': str(self.base / 'xdg-config')}
        opencode = prepare_worker_home(
            ROOT, 'opencode', 'review', 'claude-through-opencode', env=opencode_parent)
        self.assertNotIn(SECURE_STORAGE_ENV, opencode)
        through_opencode = {**opencode_parent, **opencode}
        nested_opencode = prepare_worker_home(
            ROOT, 'claude', 'stage', 'nested-after-opencode', env=through_opencode)
        self.assertEqual(nested_opencode[SECURE_STORAGE_ENV], expected)
        self.assertEqual(opencode_config.read_bytes(), opencode_before)

    def test_claude_secure_storage_override_values_and_config_fallback_are_preserved(self):
        home = self.base / 'worker-home'
        config = self.base / 'main-config'
        env = {**self.env, 'HOME': str(self.base / 'user-home'),
               'CLAUDE_CONFIG_DIR': str(config)}
        for value, expected in (
                ('', ''),
                (str(self.base / 'custom-auth'), str(self.base / 'custom-auth')),
                ('relative-auth', str((Path.cwd() / 'relative-auth').resolve()))):
            with self.subTest(value=value):
                result = prepare_worker_home(
                    ROOT, 'claude', 'stage', 'override-' + repr(value),
                    env={**env, SECURE_STORAGE_ENV: value},
                    destination=home / ('empty' if value == '' else str(abs(hash(value)))))
                self.assertEqual(result[SECURE_STORAGE_ENV], expected)

        default_env = {**self.env, 'HOME': str(self.base / 'alternate-home')}
        default_env.pop('CLAUDE_CONFIG_DIR', None)
        default = prepare_worker_home(ROOT, 'claude', 'review', 'default-auth',
                                      env=default_env, destination=home / 'default')
        self.assertEqual(default[SECURE_STORAGE_ENV], '')

        missing_custom = self.base / 'missing-account-config'
        custom = prepare_worker_home(
            ROOT, 'claude', 'support', 'missing-custom-auth',
            env={**self.env, 'HOME': str(self.base / 'alternate-home'),
                 'CLAUDE_CONFIG_DIR': str(missing_custom)},
            destination=home / 'missing-custom')
        self.assertEqual(custom[SECURE_STORAGE_ENV], str(missing_custom.resolve()))
        self.assertFalse((Path(custom['CLAUDE_CONFIG_DIR']) / '.credentials.json').exists())

    def test_claude_settings_env_precedence_is_normalized_and_nested_store_is_stable(self):
        config = self.base / 'main-config'
        config.mkdir()
        (config / 'settings.json').write_text(json.dumps({
            'env': {SECURE_STORAGE_ENV: 'settings-auth', 'USER_GUARD': '1'},
            'permissions': {'deny': ['Read(secret)']}}))
        env = {**self.env, 'CLAUDE_CONFIG_DIR': str(config),
               SECURE_STORAGE_ENV: str(self.base / 'inherited-auth')}
        first = prepare_worker_home(ROOT, 'claude', 'stage', 'settings-precedence', env=env)
        binding = str((Path.cwd() / 'settings-auth').resolve())
        self.assertEqual(first[SECURE_STORAGE_ENV], binding)
        first_home = Path(first['CLAUDE_CONFIG_DIR'])
        generated = json.loads((first_home / 'settings.json').read_text())
        self.assertEqual(generated['env'][SECURE_STORAGE_ENV], binding)
        self.assertEqual(generated['env']['USER_GUARD'], '1')
        self.assertEqual(generated['permissions'], {'deny': ['Read(secret)']})

        child = prepare_worker_home(
            ROOT, 'claude', 'review', 'nested-settings-store', env={**env, **first})
        self.assertNotEqual(child['CLAUDE_CONFIG_DIR'], first['CLAUDE_CONFIG_DIR'])
        self.assertEqual(child[SECURE_STORAGE_ENV], binding)

    def test_claude_legacy_links_and_split_candidates_use_main_store(self):
        canonical = self.base / 'legacy-canonical'
        canonical.mkdir()
        (canonical / '.credentials.json').write_text('{"synthetic":"canonical"}')
        legacy_link_home = self.base / 'legacy-link-home'
        legacy_link_home.mkdir()
        (legacy_link_home / 'worker-home.json').write_text('{"harness":"claude"}')
        (legacy_link_home / '.credentials.json').symlink_to(canonical / '.credentials.json')
        linked_destination = self.base / 'new-linked-home'
        linked_destination.mkdir()
        (linked_destination / '.credentials.json').symlink_to(
            canonical / '.credentials.json')
        linked = prepare_worker_home(
            ROOT, 'claude', 'stage', 'legacy-intact-link',
            env={**self.env, 'CLAUDE_CONFIG_DIR': str(legacy_link_home)},
            destination=linked_destination)
        self.assertEqual(linked[SECURE_STORAGE_ENV], str(canonical.resolve()))
        self.assertTrue((legacy_link_home / '.credentials.json').is_symlink())
        self.assertFalse((linked_destination / '.credentials.json').exists())

        legacy_regular_home = self.base / 'legacy-regular-home'
        legacy_regular_home.mkdir()
        candidate = legacy_regular_home / '.credentials.json'
        candidate.write_bytes(b'{"synthetic":"opaque-candidate"}')
        before = candidate.read_bytes()
        (legacy_regular_home / 'worker-home.json').write_text('{"harness":"claude"}')
        (legacy_regular_home / 'settings.json').write_text(json.dumps({
            'permissions': {'deny': ['Read(secret)']},
            'env': {'USER_GUARD': '1'}}))
        legacy_main_home = self.base / 'legacy-main-home'
        (legacy_main_home / '.claude').mkdir(parents=True)
        main_candidate = legacy_main_home / '.claude' / '.credentials.json'
        main_candidate.write_bytes(b'{"synthetic":"main-current"}')
        main_before = main_candidate.read_bytes()
        regular_destination = self.base / 'new-regular-home'
        self.assertFalse(regular_destination.exists())
        env = {**self.env, 'HOME': str(legacy_main_home),
               'CLAUDE_CONFIG_DIR': str(legacy_regular_home)}
        regular = prepare_worker_home(
            ROOT, 'claude', 'stage', 'legacy-opaque-candidate', env=env,
            destination=regular_destination)
        # The split file is not this child's auth source: without a paired
        # legacy launch environment, the builder's HOME/.claude main is used.
        self.assertEqual(regular[SECURE_STORAGE_ENV], '')
        self.assertNotEqual(regular['CLAUDE_CONFIG_DIR'], str(legacy_regular_home))
        self.assertFalse((regular_destination / '.credentials.json').exists())
        self.assertEqual(candidate.read_bytes(), before)
        self.assertEqual(main_candidate.read_bytes(), main_before)
        self.assertEqual(json.loads((regular_destination / 'settings.json').read_text())[
                         'permissions'], {'deny': ['Read(secret)']})
        self.assertEqual(json.loads((regular_destination / 'worker-home.json').read_text())[
                         'claude_secure_storage_dir'], '')

        # A legacy parent's own launch environment names its source main.
        custom_main = self.base / 'legacy-custom-main'
        custom_main.mkdir()
        for label, source, expected in (
                ('default', legacy_main_home / '.claude', ''),
                ('custom', custom_main, str(custom_main.resolve()))):
            with self.subTest(paired_source=label):
                paired = prepare_worker_home(
                    ROOT, 'claude', 'stage', 'legacy-paired-' + label,
                    env={**env, 'HEARTING_WORKER_HOME': str(legacy_regular_home),
                         'HEARTING_MODEL_CONFIG_HOME': str(source)},
                    destination=self.base / ('new-paired-home-' + label))
                self.assertEqual(paired[SECURE_STORAGE_ENV], expected)
                self.assertEqual(candidate.read_bytes(), before)
                self.assertEqual(main_candidate.read_bytes(), main_before)
                self.assertFalse((custom_main / '.credentials.json').exists())

        occupied_destination = self.base / 'occupied-regular-home'
        occupied_destination.mkdir()
        destination_candidate = occupied_destination / '.credentials.json'
        destination_candidate.write_bytes(b'{"synthetic":"destination-candidate"}')
        destination_before = destination_candidate.read_bytes()
        occupied = prepare_worker_home(
            ROOT, 'claude', 'stage', 'legacy-opaque-candidate-occupied', env=env,
            destination=occupied_destination)
        self.assertEqual(occupied[SECURE_STORAGE_ENV], '')
        self.assertEqual(destination_candidate.read_bytes(), destination_before)
        self.assertEqual(candidate.read_bytes(), before)
        self.assertEqual(main_candidate.read_bytes(), main_before)

        nested_destination = self.base / 'nested-regular-home'
        nested = prepare_worker_home(
            ROOT, 'claude', 'review', 'nested-legacy-opaque-candidate',
            env={**env, **regular}, destination=nested_destination)
        self.assertEqual(nested[SECURE_STORAGE_ENV], '')
        self.assertNotEqual(nested['CLAUDE_CONFIG_DIR'], regular['CLAUDE_CONFIG_DIR'])
        self.assertFalse((nested_destination / '.credentials.json').exists())
        self.assertEqual(candidate.read_bytes(), before)
        self.assertEqual(main_candidate.read_bytes(), main_before)

        empty_legacy_home = self.base / 'legacy-without-credentials'
        empty_legacy_home.mkdir()
        (empty_legacy_home / 'worker-home.json').write_text('{"harness":"claude"}')
        empty_destination = self.base / 'new-home-without-credentials'
        empty = prepare_worker_home(
            ROOT, 'claude', 'stage', 'legacy-no-credential',
            env={**env, 'CLAUDE_CONFIG_DIR': str(empty_legacy_home)},
            destination=empty_destination)
        self.assertEqual(empty[SECURE_STORAGE_ENV], '')
        self.assertFalse((empty_legacy_home / '.credentials.json').exists())
        self.assertFalse((empty_destination / '.credentials.json').exists())
        self.assertEqual(main_candidate.read_bytes(), main_before)

    def test_manifest_records_the_identity_retention_needs_to_bind_a_home(self):
        (self.source / 'settings.json').write_text('{}')
        env = {**self.env, 'CLAUDE_CONFIG_DIR': str(self.source)}
        built = prepare_worker_home(ROOT, 'claude', 'stage', 'att-manifest', env=env)
        home = Path(built['CLAUDE_CONFIG_DIR'])
        manifest = json.loads((home / 'worker-home.json').read_text())
        key = worker_runtime_home._builder.worker_home_key(str(ROOT.resolve()), 'claude', 'stage', 'att-manifest')
        self.assertEqual(home.name, key)
        self.assertEqual((manifest['schema'], manifest['identity'], manifest['key'], manifest['destination']),
                         (2, 'att-manifest', key, False))
        self.assertEqual({'harness', 'worker_type', 'source', 'profile'} - set(manifest), set())
        shared = self.base / 'shared-home'
        built = prepare_worker_home(ROOT, 'claude', 'stage', 'att-shared', env=env, destination=shared)
        manifest = json.loads((shared / 'worker-home.json').read_text())
        self.assertTrue(manifest['destination'])
        self.assertEqual(manifest['identity'], 'att-shared')

    def test_codex_hook_alias_preserves_user_decisions_and_rereads_them_on_resume(self):
        hooks = self.source / 'hooks.json'
        hooks.write_text('{"hooks":{}}')
        config = self.source / 'config.toml'
        key = str(hooks) + ':pre_tool_use:0:0'
        config.write_text('[hooks.state.' + json.dumps(key) + ']\ntrusted_hash="sha256:user-approved"\nenabled=false\n')
        self.env['CODEX_HOME'] = str(self.source)
        env = prepare_worker_home(ROOT, 'codex', 'owner', 'trusted-guards', env=self.env)
        before = config.read_bytes()
        state = next(s for s in codex_worker_arguments(env) if s.startswith('hooks.state='))
        self.assertIn(str(Path(env['CODEX_HOME']) / 'hooks.json') + ':pre_tool_use:0:0', state)
        self.assertIn('sha256:user-approved', state)
        self.assertIn('"enabled"=false', state)
        self.assertEqual(config.read_bytes(), before)
        # A resumed supervisor constructs its command again: revocation must
        # not be restored from a previously computed launch environment.
        config.write_text('[hooks.state.' + json.dumps(key) + ']\nenabled=false\n')
        state = next(s for s in codex_worker_arguments(env) if s.startswith('hooks.state='))
        self.assertNotIn('trusted_hash', state)
        self.assertIn('"enabled"=false', state)

    def test_opencode_keeps_deny_and_guard_plugins_excludes_main_and_skills(self):
        config = {'permission': {'bash': {'danger *': 'deny'}},
                  'instructions': [str(ROOT / 'adapters/opencode/AGENTS.md')],
                  'skills': {'paths': ['full-catalog']}, 'provider': {'internal': {'name': 'test'}}}
        (self.source / 'opencode.json').write_text(json.dumps(config))
        (self.source / 'plugins').mkdir()
        (self.source / 'plugins/guard.js').write_text('guard')
        self.env['OPENCODE_CONFIG_DIR'] = str(self.source)
        self.env['XDG_CACHE_HOME'] = str(self.source / 'cache')
        env = prepare_worker_home(ROOT, 'opencode', 'review', 'review', env=self.env)
        self.assertEqual(env['HEARTING_MODEL_CONFIG_HOME'], str(self.source))
        self.assertEqual(env['HEARTING_OPENCODE_MODELS_CACHE'], str(self.source / 'cache' / 'opencode'))
        self.assertEqual(env['HEARTING_MODEL_CONFIG_HOME'], str(self.source))
        home = Path(env['OPENCODE_CONFIG_DIR'])
        actual = json.loads((home / 'opencode.json').read_text())
        self.assertEqual(actual['permission']['bash'], config['permission']['bash'])
        self.assertEqual(actual['provider'], config['provider'])
        self.assertEqual(actual['instructions'], [])
        self.assertEqual(actual['permission']['skill'], {'*': 'deny'})
        self.assertEqual((home / 'plugins').resolve(), (self.source / 'plugins').resolve())
        self.assertEqual(env['OPENCODE_DISABLE_CLAUDE_CODE_PROMPT'], '1')

    def test_opencode_v1_worker_lists_the_user_rules_block(self):
        claude = self.base / 'claude-home'
        (claude / 'rules').mkdir(parents=True)
        rule = '# 외부 소통은 읽기 전용\n- 메일은 읽기만 한다.\n'.encode()
        (claude / 'rules/external.md').write_bytes(rule)
        (self.source / 'opencode.json').write_text(json.dumps({'instructions': ['/user/own.md']}))
        self.env.update(OPENCODE_CONFIG_DIR=str(self.source), CLAUDE_CONFIG_DIR=str(claude))
        home = Path(prepare_worker_home(ROOT, 'opencode', 'stage', 'rules', env=self.env)['OPENCODE_CONFIG_DIR'])
        target = home / 'hearting-user-rules.md'
        self.assertEqual(json.loads((home / 'opencode.json').read_text())['instructions'],
                         ['/user/own.md', str(target)])
        self.assertEqual(target.read_bytes().count(rule), 1)
        self.assertEqual(target.stat().st_mode & 0o777, 0o400)
        self.assertEqual(json.loads((self.source / 'opencode.json').read_text())['instructions'],
                         ['/user/own.md'])
        self.assertEqual((claude / 'rules/external.md').read_bytes(), rule)

        switch = self.base / 'dispatch-defaults.yaml'
        switch.write_text((ROOT / 'profiles/dispatch-defaults.yaml').read_text()
                          + '\nuser_rules:\n  opencode: off\n')
        off_env = {**self.env, 'DISPATCH_DEFAULTS_CONFIG': str(switch)}
        prepare_worker_home(ROOT, 'opencode', 'stage', 'rules', env=off_env)
        self.assertFalse(target.exists())
        self.assertEqual(json.loads((home / 'opencode.json').read_text())['instructions'], ['/user/own.md'])
        prepare_worker_home(ROOT, 'opencode', 'stage', 'rules', env=self.env)
        self.assertEqual(target.read_bytes().count(rule), 1)

        (claude / 'rules/external.md').write_text('  \n')
        prepare_worker_home(ROOT, 'opencode', 'stage', 'rules', env=self.env)
        self.assertFalse(target.exists())
        self.assertEqual(json.loads((home / 'opencode.json').read_text())['instructions'], ['/user/own.md'])

    def _user_rules_parent(self, switch_text):
        claude = self.base / 'claude-home'
        (claude / 'rules').mkdir(parents=True, exist_ok=True)
        (claude / 'rules/external.md').write_text('# read-only external communications\n')
        config_home = self.base / 'parent-config'
        (config_home / 'hearting').mkdir(parents=True, exist_ok=True)
        (config_home / 'hearting/dispatch-defaults.yaml').write_text(
            (ROOT / 'profiles/dispatch-defaults.yaml').read_text() + switch_text)
        (self.source / 'opencode.json').write_text(json.dumps({'instructions': []}))
        return {**self.env, 'HOME': str(self.base / 'parent-home'), 'XDG_CONFIG_HOME': str(config_home),
                'OPENCODE_CONFIG_DIR': str(self.source), 'CLAUDE_CONFIG_DIR': str(claude)}

    def test_nested_v1_opencode_worker_keeps_the_user_rules_switch(self):
        parent = self._user_rules_parent('user_rules:\n  opencode: off\n')
        first = prepare_worker_home(ROOT, 'opencode', 'owner', 'outer', env=parent)
        self.assertFalse((Path(first['OPENCODE_CONFIG_DIR']) / 'hearting-user-rules.md').exists())
        self.assertEqual(json.loads(first['HEARTING_USER_DISPATCH_DEFAULTS']),
                         [str(Path(parent['XDG_CONFIG_HOME']) / 'hearting/dispatch-defaults.yaml')])
        nested_env = {**parent, **{key: value for key, value in first.items() if value is not None}}
        nested = prepare_worker_home(ROOT, 'opencode', 'stage', 'inner', env=nested_env)
        self.assertFalse((Path(nested['OPENCODE_CONFIG_DIR']) / 'hearting-user-rules.md').exists())

    def test_a_deleted_user_config_means_the_default_for_nested_workers(self):
        parent = self._user_rules_parent('')
        first = prepare_worker_home(ROOT, 'opencode', 'owner', 'outer-deleted', env=parent)
        pinned = Path(json.loads(first['HEARTING_USER_DISPATCH_DEFAULTS'])[0])
        pinned.unlink()  # the user removes their config while work is running
        nested_env = {**parent, **{key: value for key, value in first.items() if value is not None}}
        nested = prepare_worker_home(ROOT, 'opencode', 'stage', 'inner-deleted', env=nested_env)
        rules = Path(nested['OPENCODE_CONFIG_DIR']) / 'hearting-user-rules.md'
        self.assertTrue(rules.is_file())  # absent switch: on

    def _in_environment(self, env, code, *args):
        """Run ``code`` as a script started in ``env`` would run; its stdout lines."""
        prelude = ('import os, sys\nfrom pathlib import Path\n'
                   f'sys.path[:0] = [{str(ROOT / "tools/install")!r}, {str(ROOT / "utilities")!r}]\n'
                   'import dispatch_settings as settings, routing_config\n'
                   'defaults = settings._defaults_module()\n')
        done = subprocess.run([sys.executable, '-c', prelude + code, *args], env=env,
                              text=True, capture_output=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.splitlines()

    def _person(self, *, custom=False):
        """A person's environment and policy file under a temporary HOME."""
        home = Path(tempfile.mkdtemp(dir=self.base, prefix='person-'))
        real = home / ('dotfiles/policy.yaml' if custom else '.config/hearting/dispatch-defaults.yaml')
        real.parent.mkdir(parents=True)
        shipped = (ROOT / 'profiles/dispatch-defaults.yaml').read_text(encoding='utf-8')
        real.write_text('# the person\'s own line\n' + re.sub(r'(?m)^  window: \d+', '  window: 41', shipped),
                        encoding='utf-8')
        env = {**self.env, 'HOME': str(home), 'PATH': os.environ['PATH'],
               'XDG_STATE_HOME': str(home / '.local/state')}
        if custom:
            env['DISPATCH_DEFAULTS_CONFIG'] = str(real)
        return env, real

    def _worker(self, person, harness, version='1.19.0'):
        with patch.dict(os.environ, {'OPENCODE_RUNTIME_VERSION': version}):
            values = prepare_worker_home(ROOT, harness, 'owner', f"{person['HOME']}-{harness}-{version}",
                                         env={**person, 'OPENCODE_RUNTIME_VERSION': version})
        env = {**person, 'AGENT_DISPATCH_DEPTH': '1', 'AGENT_SESSION_ROLE': 'worker'}
        env.update({key: value for key, value in values.items() if value is not None})
        return env

    WORKERS = (('claude', '1.19.0'), ('codex', '1.19.0'), ('opencode', '1.19.0'), ('opencode', '2.0.32'))

    def test_no_worker_save_path_reaches_the_persons_policy_file(self):
        direct = ('for path in (settings.config_path(), routing_config.config_path()):\n'
                  '    path.parent.mkdir(parents=True, exist_ok=True)\n'
                  '    path.write_text("clobbered")\n    print(path)\n')
        saves = ('print(settings.set_allocation({"window": 57})["config_path"])\n'
                 'print(settings.set_policy_text(["a worker sentence"])["config_path"])\n'
                 'saved = Path(defaults.default_config_path()).read_text()\n'
                 'assert "  window: 57" in saved and "# a worker sentence" in saved, saved\n'
                 # The private copy continues the person's file, not the shipped one.
                 'assert "# the person\'s own line" in saved, saved\n')
        for custom in (False, True):
            for harness, version in self.WORKERS:
                for name, code in (('direct write', direct), ('saves', saves)):
                    with self.subTest(custom=custom, harness=harness, version=version, way=name):
                        person, real = self._person(custom=custom)
                        before = real.read_bytes()
                        env = self._worker(person, harness, version)
                        # A script may also hand the person's path back as its own override.
                        for extra in ({}, {'DISPATCH_DEFAULTS_CONFIG': str(real)}):
                            if extra and name == 'saves':
                                continue
                            paths = self._in_environment({**env, **extra}, code)
                            for path in paths:
                                self.assertTrue(Path(path).is_relative_to(env['HEARTING_WORKER_HOME']), path)
                        self.assertEqual(real.read_bytes(), before)
                        self.assertEqual([p.name for p in real.parent.iterdir()], [real.name])

    def test_a_worker_reads_the_persons_policy_file_live(self):
        window = ('print(defaults.query_allocation(defaults.load_validated(defaults.default_config_path(), '
                  'defaults.default_topology_path())[0])["window"])\n')
        for custom in (False, True):
            for harness, version in self.WORKERS:
                with self.subTest(custom=custom, harness=harness, version=version):
                    person, real = self._person(custom=custom)
                    env = self._worker(person, harness, version)
                    self.assertEqual(self._in_environment(env, window), ['41'])
                    real.write_text(real.read_text().replace('  window: 41', '  window: 42'))
                    self.assertEqual(self._in_environment(env, window), ['42'])
                    self.assertEqual(self._in_environment(env, 'print(routing_config.ensure(["claude"])["status"])'),
                                     ['created' if custom or (harness, version) == ('opencode', '1.19.0')
                                      else 'preserved'])

    def test_a_worker_script_that_isolates_its_config_keeps_reads_and_saves_there(self):
        code = ('assert defaults.default_config_path() == defaults.SHIPPED_CONFIG_PATH\n'
                'print(settings.set_allocation({"window": 57})["config_path"])\n'
                'print(defaults.default_config_path())\n')
        for harness, version in self.WORKERS:
            with self.subTest(harness=harness, version=version):
                person, real = self._person()
                before = real.read_bytes()
                own = Path(tempfile.mkdtemp(dir=self.base))
                env = {**self._worker(person, harness, version), 'HOME': str(own),
                       'XDG_CONFIG_HOME': str(own / '.config')}
                target = str(own / '.config/hearting/dispatch-defaults.yaml')
                self.assertEqual(self._in_environment(env, code), [target, target])
                self.assertEqual(real.read_bytes(), before)

    def test_a_persons_session_saves_its_own_policy_file(self):
        for custom in (False, True):
            with self.subTest(custom=custom):
                person, real = self._person(custom=custom)
                before = real.read_text()
                saved = self._in_environment(person, 'print(settings.config_path())\n'
                                             'print(settings.set_allocation({"window": 57})["config_path"])\n')
                self.assertEqual(saved, [str(real)] * 2)
                self.assertEqual(real.read_text(), before.replace('  window: 41', '  window: 57'))
                self.assertEqual(real.with_name(real.name + '.bak').read_text(), before)

    def test_a_bad_user_rules_value_never_stops_worker_homes(self):
        parent = self._user_rules_parent('user_rules: opencode: off\n')
        for harness in ('opencode', 'claude', 'codex'):
            with self.subTest(harness=harness):
                prepare_worker_home(ROOT, harness, 'stage', f'bad-{harness}', env=parent)
        home = Path(prepare_worker_home(ROOT, 'opencode', 'stage', 'bad-opencode', env=parent)[
            'OPENCODE_CONFIG_DIR'])
        self.assertFalse((home / 'hearting-user-rules.md').exists())  # the one-liner reads as off

    def test_opencode_v2_worker_uses_shared_service_without_db_or_auth_links(self):
        data_home = self.base / 'v2-data'
        data_dir = data_home / 'opencode'
        data_dir.mkdir(parents=True)
        with sqlite3.connect(data_dir / 'opencode.db') as connection:
            connection.execute('CREATE TABLE credential (id TEXT PRIMARY KEY, integration_id TEXT, '
                               'label TEXT, value TEXT, active INTEGER, time_created INTEGER, time_updated INTEGER)')
        config_source = self.base / 'v2-config'
        config_source.mkdir()
        (config_source / 'opencode.json').write_text(json.dumps({
            'permissions': [{'action': 'shell', 'resource': '*', 'effect': 'ask'}],
            'plugins': ['user-plugin'],
            'mcp': {'servers': {'user-server': {'type': 'local', 'command': ['tool']}}},
        }))
        env = {**self.env, 'HOME': str(self.base), 'OPENCODE_RUNTIME_VERSION': '2.0.32',
               'XDG_DATA_HOME': str(data_home), 'XDG_CONFIG_HOME': str(self.base / 'config'),
               'XDG_STATE_HOME': str(self.base / 'state'),
               'XDG_CACHE_HOME': str(self.base / 'cache'),
               'OPENCODE_CONFIG_DIR': str(config_source)}
        result = prepare_worker_home(ROOT, 'opencode', 'stage', 'v2-worker', env=env,
                                     destination=self.base / 'v2-worker-home')
        self.assertNotIn('XDG_DATA_HOME', result)
        self.assertNotIn('OPENCODE_CONFIG_DIR', result)
        home = Path(result['HEARTING_WORKER_HOME'])
        self.assertFalse((home / 'opencode.json').exists())
        self.assertEqual(json.loads(result['OPENCODE_CONFIG_CONTENT'])['permissions'],
                         [{'action': 'skill', 'resource': '*', 'effect': 'deny'}])
        self.assertFalse((home / 'runtime/data/opencode/auth.json').exists())
        self.assertFalse((home / 'runtime/data/opencode/opencode.db').exists())

    def test_opencode_all_worker_types_override_snapshot_without_changing_user_config(self):
        config = {'snapshot': True, 'permission': {'bash': {'secret *': 'deny'}}}
        source = self.source / 'opencode.json'
        source.write_text(json.dumps(config))
        self.env.update(OPENCODE_CONFIG_DIR=str(self.source),
                        OPENCODE_CONFIG_CONTENT=json.dumps({'snapshot': True, 'model': 'test/model'}))
        before = source.read_bytes()
        for typ in ('owner', 'stage', 'review', 'support', 'frame'):
            env = prepare_worker_home(ROOT, 'opencode', typ, 'snapshot-' + typ, env=self.env)
            self.assertNotIn(SECURE_STORAGE_ENV, env)
            actual = json.loads((Path(env['OPENCODE_CONFIG_DIR']) / 'opencode.json').read_text())
            self.assertFalse(actual['snapshot'])
            inline = json.loads(env['OPENCODE_CONFIG_CONTENT'])
            self.assertFalse(inline['snapshot'])
            self.assertEqual(inline['model'], 'test/model')
            self.assertEqual(actual['permission']['bash'], config['permission']['bash'])
        self.assertEqual(source.read_bytes(), before)

    # -- light/balanced/deep native agents a worker can call by name ----------
    def _user_models_conf(self, harness, home, **changes):
        """A whole-file user copy of the shipped models.conf with ``changes`` applied."""
        text = (ROOT / 'adapters' / harness / 'config/models.conf').read_text()
        for key, value in changes.items():
            text, count = re.subn(rf'(?m)^{key}=.*$', f'{key}={value}', text)
            self.assertEqual(count, 1, key)
        (home / 'agent-config').mkdir(parents=True, exist_ok=True)
        (home / 'agent-config/models.conf').write_text(text)

    @staticmethod
    def _frontmatter(path):
        return dict(line.split(': ', 1) for line in path.read_text().split('---')[1].strip().splitlines()
                    if ': ' in line and not line.startswith('#'))

    def test_claude_worker_gets_light_balanced_deep_on_the_users_tiers(self):
        # The shipped `light` profile names its model; this copy puts it on the light tier.
        self._user_models_conf('claude', self.source, CFG_TIER_LIGHT_MODEL='haiku',
                               CFG_TIER_DEEP_MODEL='sonnet', CFG_MODEL_PROFILE_LIGHT='light:medium')
        self.env['CLAUDE_CONFIG_DIR'] = str(self.source)
        for typ in ('owner', 'stage', 'review', 'support', 'frame'):
            with self.subTest(worker_type=typ):
                env = prepare_worker_home(ROOT, 'claude', typ, 'tiers-' + typ, env=self.env)
                agents = Path(env['CLAUDE_CONFIG_DIR']) / 'agents'
                self.assertEqual(sorted(p.name for p in agents.iterdir()),
                                 ['balanced.md', 'deep.md', 'light.md'])
                pins = {name: self._frontmatter(agents / f'{name}.md')
                        for name in ('light', 'balanced', 'deep')}
                self.assertEqual({n: (v['model'], v['effort']) for n, v in pins.items()},
                                 {'light': ('haiku', 'medium'), 'balanced': ('haiku', 'high'),
                                  'deep': ('sonnet', 'xhigh')})
                manifest = json.loads((agents.parent / 'worker-home.json').read_text())
                self.assertEqual(manifest['native_agents'], ['balanced', 'deep', 'light'])
        self.assertFalse((self.source / 'agents').exists())

    def test_claude_worker_withholds_a_main_session_only_tier_and_drops_its_old_file(self):
        self.env['CLAUDE_CONFIG_DIR'] = str(self.source)
        env = prepare_worker_home(ROOT, 'claude', 'owner', 'withheld', env=self.env)
        agents = Path(env['CLAUDE_CONFIG_DIR']) / 'agents'
        self.assertTrue((agents / 'deep.md').is_file())
        # The user now lists the deep model as main-session-only: the same home loses it.
        self._user_models_conf('claude', self.source, CFG_MAIN_SESSION_ONLY_MODELS='"fable opus"')
        env = prepare_worker_home(ROOT, 'claude', 'owner', 'withheld', env=self.env)
        self.assertEqual(sorted(p.name for p in agents.iterdir()), ['balanced.md', 'light.md'])

    def test_profile_declaration_picks_the_agents_and_a_failed_plan_builds_without_them(self):
        self.env['CLAUDE_CONFIG_DIR'] = str(self.source)
        env = prepare_worker_home(ROOT, 'claude', 'stage', 'declared', env=self.env, profile='code-execute')
        self.assertEqual(sorted(p.name for p in (Path(env['CLAUDE_CONFIG_DIR']) / 'agents').iterdir()),
                         ['balanced.md', 'deep.md', 'light.md'])
        with patch.object(worker_runtime_home._builder, 'load_declaration', return_value=(
                ROOT / 'profiles/code-execute.yaml',
                {'name': 'x', 'description': 'x', 'harness': 'claude', 'worker_type': 'stage',
                 'model_role': 'fast implementer', 'expose': {'agents': ['light', 'general-purpose']}})):
            env = prepare_worker_home(ROOT, 'claude', 'stage', 'light-only', env=self.env, profile='x')
        self.assertEqual(sorted(p.name for p in (Path(env['CLAUDE_CONFIG_DIR']) / 'agents').iterdir()),
                         ['light.md'])
        with patch.object(worker_runtime_home._builder, '_native_agent_renderer',
                          side_effect=ImportError('no renderer')):
            env = prepare_worker_home(ROOT, 'claude', 'owner', 'no-renderer', env=self.env)
        self.assertFalse((Path(env['CLAUDE_CONFIG_DIR']) / 'agents').exists())
        self.assertEqual(json.loads((Path(env['CLAUDE_CONFIG_DIR']) / 'worker-home.json')
                                    .read_text())['native_agents'], [])

    def test_a_definition_that_cannot_be_placed_never_stops_the_worker_home(self):
        self.env['CLAUDE_CONFIG_DIR'] = str(self.source)
        outside = self.base / 'someone-elses'
        outside.write_text('kept')
        def build(name, prepare):
            home = self.base / f'collide-{name}'
            home.mkdir()
            prepare(home)
            env = prepare_worker_home(ROOT, 'claude', 'owner', f'collide-{name}', env=self.env,
                                      destination=home)
            return home, json.loads((home / 'worker-home.json').read_text())['native_agents']
        def agents_file(home):
            (home / 'agents').write_text('mine')
        def agents_link(home):
            (home / 'agents').symlink_to(outside)
        def light_link(home):
            (home / 'agents').mkdir()
            (home / 'agents/light.md').symlink_to(outside)
        def light_folder(home):
            (home / 'agents/light.md').mkdir(parents=True)
        for name, prepare in (('file', agents_file), ('link', agents_link),
                              ('light-link', light_link), ('light-folder', light_folder)):
            with self.subTest(case=name):
                home, native = build(name, prepare)
                self.assertTrue((home / 'CLAUDE.md').exists())
                self.assertEqual(outside.read_text(), 'kept')
                if name in ('file', 'link'):
                    self.assertEqual(native, [])
                else:
                    self.assertEqual(native, ['balanced', 'deep'])
                    self.assertTrue((home / 'agents/light.md').is_symlink() or
                                    (home / 'agents/light.md').is_dir())
        self.assertEqual((self.base / 'collide-file/agents').read_text(), 'mine')
        self.assertEqual((self.base / 'collide-link/agents').resolve(), outside)

    def test_an_unwritable_agents_folder_builds_the_home_without_definitions(self):
        self.env['CLAUDE_CONFIG_DIR'] = str(self.source)
        home = self.base / 'collide-readonly'
        (home / 'agents').mkdir(parents=True)
        (home / 'agents').chmod(0o500)
        try:
            prepare_worker_home(ROOT, 'claude', 'owner', 'collide-readonly', env=self.env,
                                destination=home)
            native = json.loads((home / 'worker-home.json').read_text())['native_agents']
            self.assertTrue((home / 'CLAUDE.md').exists())
            self.assertEqual(sorted(p.name for p in (home / 'agents').iterdir()),
                             [f'{n}.md' for n in native])  # empty, or all three when the user may write anyway
        finally:
            (home / 'agents').chmod(0o700)

    def test_a_stale_definition_vanishing_during_cleanup_does_not_stop_the_build(self):
        self.env['CLAUDE_CONFIG_DIR'] = str(self.source)
        env = prepare_worker_home(ROOT, 'claude', 'owner', 'vanish', env=self.env)
        agents = Path(env['CLAUDE_CONFIG_DIR']) / 'agents'
        self._user_models_conf('claude', self.source, CFG_MAIN_SESSION_ONLY_MODELS='"fable opus"')
        real = Path.unlink
        def racing(path, missing_ok=False):
            real(path, missing_ok=True)       # another builder removed it first
            return real(path, missing_ok=missing_ok)
        with patch.object(Path, 'unlink', racing):
            prepare_worker_home(ROOT, 'claude', 'owner', 'vanish', env=self.env)
        self.assertEqual(sorted(p.name for p in agents.iterdir()), ['balanced.md', 'light.md'])

    def test_opencode_v1_worker_gets_the_agents_and_v2_keeps_the_service_ones(self):
        self.env['OPENCODE_CONFIG_DIR'] = str(self.source)
        # The shipped table has `deep` off, so the worker gets no `deep` agent.
        env = prepare_worker_home(ROOT, 'opencode', 'owner', 'v1-agents', env=self.env)
        agents = Path(env['OPENCODE_CONFIG_DIR']) / 'agents'
        self.assertEqual(sorted(p.name for p in agents.iterdir()), ['balanced.md', 'light.md'])
        # A copy that turns `deep` on brings it into the same home.
        self._user_models_conf('opencode', self.source, CFG_MODEL_PROFILE_DEEP='balanced-deep:xhigh')
        env = prepare_worker_home(ROOT, 'opencode', 'owner', 'v1-agents', env=self.env)
        self.assertEqual(sorted(p.name for p in agents.iterdir()), ['balanced.md', 'deep.md', 'light.md'])
        self.assertIn('mode: subagent', (agents / 'light.md').read_text())
        v2 = {**self.env, 'HOME': str(self.base), 'OPENCODE_RUNTIME_VERSION': '2.0.32',
              'XDG_CONFIG_HOME': str(self.base / 'config'), 'XDG_STATE_HOME': str(self.base / 'state')}
        result = prepare_worker_home(ROOT, 'opencode', 'owner', 'v2-agents', env=v2)
        self.assertFalse((Path(result['HEARTING_WORKER_HOME']) / 'agents').exists())
        self.assertNotIn('OPENCODE_CONFIG_DIR', result)

    def test_profile_specialization_uses_same_guard_preserving_home(self):
        (self.source / 'settings.json').write_text('{"permissions":{"deny":["Read(secret)"]}}')
        self.env['CLAUDE_CONFIG_DIR'] = str(self.source)
        env = prepare_worker_home(ROOT, 'claude', 'stage', 'specialized', env=self.env, profile='code-report')
        home = Path(env['CLAUDE_CONFIG_DIR'])
        self.assertIn('profiles/code-report.yaml', (home / 'CLAUDE.md').read_text())
        self.assertEqual(json.loads((home / 'settings.json').read_text())['permissions']['deny'], ['Read(secret)'])

    def test_claude_worker_root_resolves_hook_links_and_skips_memory_injection(self):
        import re
        import shlex

        source_hooks = self.source / 'hooks'
        source_hooks.symlink_to(ROOT / 'adapters/claude/hooks', target_is_directory=True)
        (self.source / 'settings.json').write_bytes(
            (ROOT / 'adapters/claude/settings.json').read_bytes()
        )
        source_env = {
            **self.env, 'HOME': str(self.base), 'CLAUDE_CONFIG_DIR': str(self.source),
            'AGENT_HOME': str(ROOT),
        }
        worker_env = prepare_worker_home(
            ROOT, 'claude', 'stage', 'custom-config-hook-root',
            env=source_env,
            destination=self.base / 'worker-home',
        )
        home = Path(worker_env['CLAUDE_CONFIG_DIR'])
        self.assertEqual((home / 'hooks').resolve(), source_hooks.resolve())
        self.assertEqual({**source_env, **worker_env}['AGENT_HOME'], str(ROOT))

        settings = json.loads((home / 'settings.json').read_text(encoding='utf-8'))
        hook_commands = [hook['command'] for groups in settings['hooks'].values()
                         for group in groups for hook in group.get('hooks', [])]
        hook_root = '${CLAUDE_CONFIG_DIR:-$HOME/.claude}'
        hook_paths = [match for command in hook_commands
                      for match in re.findall(
                          re.escape(hook_root) + r'/hooks/[^\s"\']+', command
                      )]
        self.assertEqual(len(hook_paths), 41)
        for token in hook_paths:
            path = Path(token.replace(hook_root, str(home), 1))
            self.assertTrue(path.is_file(), path)
            self.assertEqual(path.resolve(), (source_hooks / path.name).resolve())

        memory_commands = [command for command in hook_commands if 'tools/memory/mem.py' in command]
        self.assertEqual(len(memory_commands), 1)
        argv = shlex.split(memory_commands[0])
        self.assertEqual(argv[:2], ['sh', '-c'])
        self.assertFalse((home / 'tools/memory/mem.py').exists())
        result = subprocess.run(
            ['/bin/sh', '-c', argv[2]],
            env={**os.environ, **source_env, **worker_env, 'AGENT_SESSION_ROLE': 'worker'},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))

    def test_opencode_isolation_keeps_the_user_inventory_through_descendants(self):
        config = self.base / 'user-config'
        inventory = config / 'hearting/compute-hosts.yaml'
        inventory.parent.mkdir(parents=True)
        inventory.write_text(f'schema_version: 1\nrun_root: {self.base}/runs\nhosts:\n  fixture:\n    ssh_host: local\n')
        before = inventory.read_bytes()
        env = {**self.env, 'HOME': str(self.source), 'XDG_CONFIG_HOME': str(config)}
        owner = prepare_worker_home(ROOT, 'opencode', 'owner', 'lab-owner', env=env)
        self.assertNotEqual(owner['XDG_CONFIG_HOME'], str(config))
        self.assertEqual(owner['COMPUTE_HOSTS_CONFIG'], str(inventory))
        child = prepare_worker_home(ROOT, 'opencode', 'review', 'lab-child', env={**env, **owner})
        for values in (owner, child):
            # Run the real inventory loader in the actual masked environment,
            # rather than only checking a projected environment string.
            result = subprocess.run([sys.executable, '-c',
                                     'import importlib.util; '
                                     f's=importlib.util.spec_from_file_location("compute", {str(ROOT / "utilities/compute-hosts.py")!r}); '
                                     'm=importlib.util.module_from_spec(s); s.loader.exec_module(m); '
                                     'print(m.config_path()); print(m.load_config()["run_root"])'],
                                    env={**os.environ, **env, **values},
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(str(inventory), result.stdout)
            self.assertFalse((Path(values['XDG_CONFIG_HOME']) / 'hearting').exists())
        self.assertEqual(inventory.read_bytes(), before)

    def test_opencode_preserves_an_explicit_inventory_location(self):
        inventory = self.base / 'operator/inventory.yaml'
        values = prepare_worker_home(ROOT, 'opencode', 'owner', 'explicit-inventory',
                                     env={**self.env, 'COMPUTE_HOSTS_CONFIG': str(inventory)})
        self.assertEqual(values['COMPUTE_HOSTS_CONFIG'], str(inventory))

    def test_codex_without_optional_user_hook_file_still_builds_minimal_home(self):
        minimal = self.base / 'minimal-source'
        (minimal / 'profiles/templates').mkdir(parents=True)
        (minimal / 'profiles/templates/bootstrap-codex.md').write_text('minimal worker attach')
        self.env['CODEX_HOME'] = str(self.source)
        env = prepare_worker_home(minimal, 'codex', 'review', 'no-user-hooks', env=self.env)
        self.assertEqual((Path(env['CODEX_HOME']) / 'AGENTS.md').read_text(), 'minimal worker attach')
        self.assertFalse((Path(env['CODEX_HOME']) / 'hooks.json').exists())

    def test_liveness_uses_exact_worker_store_before_legacy_profile_or_default(self):
        path = ROOT / 'adapters/codex/bin/dispatch-liveness.py'
        spec = importlib.util.spec_from_file_location('worker_home_liveness', path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        actual = self.base / 'actual-worker'
        pipe = 'profile=legacy-profile,runtime_home=' + str(actual)
        default = self.base / 'other-session/sessions'
        self.assertEqual(mod.sessions_dirs_for(pipe, 'job', ROOT, default, str(ROOT)), [actual / 'sessions'])

    def test_concurrent_home_builders_reuse_the_same_link_in_every_harness(self):
        # Force both creators past the missing-path observation before either
        # symlink is published, rather than relying on a lucky thread schedule.
        original = Path.symlink_to
        for harness, filename, variable in (
                ('codex', 'AGENTS.md', 'CODEX_HOME'),
                ('claude', 'CLAUDE.md', 'CLAUDE_CONFIG_DIR'),
                ('opencode', 'AGENTS.md', 'OPENCODE_CONFIG_DIR')):
            with self.subTest(harness=harness):
                barrier = threading.Barrier(2)
                env = {**self.env, variable: str(self.source)}
                def synchronized(path, *args, **kwargs):
                    if path.name == filename:
                        barrier.wait(timeout=5)
                    return original(path, *args, **kwargs)
                def build():
                    return prepare_worker_home(ROOT, harness, 'stage', harness, env=env)
                with patch.object(Path, 'symlink_to', synchronized), ThreadPoolExecutor(2) as pool:
                    futures = [pool.submit(build) for _ in range(2)]
                    results = [future.result(timeout=10) for future in futures]
                self.assertEqual(results[0], results[1])
                home = Path(results[0][variable])
                self.assertEqual((home / filename).read_bytes(),
                                 (ROOT / f'profiles/templates/bootstrap-{harness}.md').read_bytes())
                self.assertEqual(json.loads((home / 'worker-home.json').read_text())['harness'], harness)

    def test_generated_files_and_profile_refresh_publish_complete_bytes(self):
        settings = {'permissions': {'deny': ['Read(secret)']}}
        (self.source / 'settings.json').write_text(json.dumps(settings))
        env = {**self.env, 'CLAUDE_CONFIG_DIR': str(self.source)}
        first = prepare_worker_home(ROOT, 'claude', 'stage', 'profile-refresh',
                                    env=env, profile='code-report')
        home = Path(first['CLAUDE_CONFIG_DIR'])
        before = {p.name: p.read_bytes() for p in [*home.iterdir(), *(home / 'agents').iterdir()]
                  if p.is_file()}
        bootstrap_inode = (home / 'CLAUDE.md').stat().st_ino
        original = os.replace
        publications = []
        def checked_replace(source, destination):
            destination = Path(destination)
            self.assertEqual(destination.read_bytes(), before[destination.name])
            if destination.suffix == '.json':
                json.loads(Path(source).read_text())
            self.assertEqual(Path(source).stat().st_mode & 0o777, 0o600)
            publications.append(destination.name)
            return original(source, destination)
        with patch.object(worker_runtime_home._builder.os, 'replace', checked_replace), ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(prepare_worker_home, ROOT, 'claude', 'stage',
                                   'profile-refresh', env=env, profile='code-report') for _ in range(2)]
            self.assertEqual([f.result(timeout=10) for f in futures], [first, first])
        self.assertEqual(publications.count('CLAUDE.md'), 0)
        self.assertEqual((home / 'CLAUDE.md').stat().st_ino, bootstrap_inode)
        self.assertEqual(publications.count('settings.json'), 2)
        self.assertEqual(publications.count('worker-home.json'), 2)
        for name in ('light.md', 'balanced.md', 'deep.md'):
            self.assertEqual(publications.count(name), 2)

    def test_concurrent_profile_bootstrap_publication_is_idempotent(self):
        builder = worker_runtime_home._builder
        env = {**self.env, 'CLAUDE_CONFIG_DIR': str(self.source)}
        original = os.link
        barrier = threading.Barrier(2)
        def synchronized(source, destination, *args, **kwargs):
            if Path(destination).name == 'CLAUDE.md':
                barrier.wait(timeout=5)
            return original(source, destination, *args, **kwargs)
        with patch.object(builder.os, 'link', synchronized), ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(prepare_worker_home, ROOT, 'claude', 'stage',
                                   'new-profile', env=env, profile='code-report') for _ in range(2)]
            results = [f.result(timeout=10) for f in futures]
        self.assertEqual(results[0], results[1])
        self.assertIn('profiles/code-report.yaml',
                      (Path(results[0]['CLAUDE_CONFIG_DIR']) / 'CLAUDE.md').read_text())

    def test_profile_preserves_a_foreign_regular_bootstrap(self):
        home = self.base / 'foreign-home'
        home.mkdir()
        bootstrap = home / 'CLAUDE.md'
        bootstrap.write_text('foreign instructions')
        with self.assertRaisesRegex(ValueError, 'worker home collision'):
            prepare_worker_home(ROOT, 'claude', 'stage', 'foreign-profile',
                                env={**self.env, 'CLAUDE_CONFIG_DIR': str(self.source)},
                                destination=home, profile='code-report')
        self.assertEqual(bootstrap.read_text(), 'foreign instructions')

    def test_link_refresh_is_atomic_and_foreign_file_is_preserved(self):
        builder = worker_runtime_home._builder
        old, new, target = self.base / 'old', self.base / 'new', self.base / 'link'
        old.write_text('old'); new.write_text('new')
        builder.publish_symlink(old, target)
        original = os.replace
        def checked_replace(source, destination):
            self.assertEqual(target.read_text(), 'old')
            return original(source, destination)
        with patch.object(builder.os, 'replace', checked_replace):
            builder.publish_symlink(new, target)
        self.assertEqual(target.read_text(), 'new')
        with patch.object(Path, 'unlink', side_effect=AssertionError('matching link removed')):
            builder.publish_symlink(new, target)
        target.unlink(); target.write_text('foreign')
        with self.assertRaisesRegex(ValueError, 'worker home collision'):
            builder.publish_symlink(new, target)
        self.assertEqual(target.read_text(), 'foreign')


if __name__ == '__main__':
    unittest.main()
