"""Tests for opp_ci.service (uvx-based service management).

Covers plan/pending/uvx-service-management.md §11:
  * the embedded uvx command — right extras per role, @<ref>, opp_repl and
    opp_env from their opp_ci branches, and --refresh (full re-resolve, so the
    --from opp_ci tool env is rebuilt each start — not just the --with overlays);
  * option → env-var mapping in the rendered env files;
  * coordinator unit / worker template / target / plist / wrapper / newsyslog /
    env files render with the expected key lines;
  * the unprivileged manual recipe lists files + contents + commands;
  * OPP_CI_OPP_ENV_CMD ("opp_env") in the worker and coordinator env;
  * the NixOS module/flake render correctly (right ExecStart, EnvironmentFile=
    references, pkgs.uv on path, no secrets in the module) and the NixOS
    detector picks the render-only branch even as root.

Run with: python -m unittest tests.test_service   (no pytest needed)
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from opp_ci import service


def coordinator_spec(**kw):
    kw.setdefault("os_kind", "linux")
    return service.InstallSpec(role="coordinator", **kw)


def worker_spec(**kw):
    kw.setdefault("os_kind", "linux")
    return service.InstallSpec(role="worker", **kw)


UVX = "/var/lib/opp_ci/.local/bin/uvx"


class UvxCommandTest(unittest.TestCase):
    def test_coordinator_extras_ref_and_refresh(self):
        cmd = service.uvx_command(coordinator_spec(ref="main"), uvx=UVX)
        self.assertIn("opp_ci[web,postgres,client,podman] @ "
                      "git+https://github.com/omnetpp/opp_ci.git@main", cmd)
        self.assertIn("opp_repl[all] @ "
                      "git+https://github.com/omnetpp/opp_repl.git@opp_ci", cmd)
        self.assertIn("opp-env @ "
                      "git+https://github.com/omnetpp/opp_env.git@opp_ci", cmd)
        self.assertIn("--refresh ", cmd)
        self.assertNotIn("--refresh-package", cmd)
        # uvx ignores --reinstall for the tool itself (only warns); --refresh
        # alone re-resolves the branch HEADs. Keep it out.
        self.assertNotIn("--reinstall", cmd)
        self.assertTrue(cmd.endswith("opp_ci coordinator start"))
        self.assertTrue(cmd.startswith(UVX))

    def test_worker_extras_and_subcommand(self):
        cmd = service.uvx_command(worker_spec(ref="v1.2"), uvx=UVX)
        self.assertIn("opp_ci[client,podman] @ "
                      "git+https://github.com/omnetpp/opp_ci.git@v1.2", cmd)
        self.assertNotIn("web,postgres", cmd)
        self.assertTrue(cmd.endswith("opp_ci worker start"))

    def test_uvx_override_from_config(self):
        with mock.patch.object(service.cfg, "UVX", "/nix/store/uv/bin/uvx"):
            self.assertEqual(coordinator_spec().uvx_path(), "/nix/store/uv/bin/uvx")
            cmd = service.uvx_command(coordinator_spec())
            self.assertTrue(cmd.startswith("/nix/store/uv/bin/uvx"))


class EnvFileTest(unittest.TestCase):
    def test_coordinator_option_to_env_mapping(self):
        body = service.render_coordinator_env(coordinator_spec(
            host="0.0.0.0", port=8080, cert="/c.pem", key="/k.pem"))
        self.assertIn("OPP_CI_COORDINATOR_HOST=0.0.0.0", body)
        self.assertIn("OPP_CI_COORDINATOR_PORT=8080", body)
        self.assertIn("OPP_CI_COORDINATOR_TLS_CERT_FILE=/c.pem", body)
        self.assertIn("OPP_CI_COORDINATOR_TLS_KEY_FILE=/k.pem", body)

    def test_worker_option_to_env_mapping(self):
        body = service.render_worker_env(worker_spec(
            name="w1", coordinator="https://ci.example.org", token="TKN",
            poll_interval=15, heartbeat_interval=45, niceness=5))
        self.assertIn("OPP_CI_COORDINATOR_URL=https://ci.example.org", body)
        self.assertIn("OPP_CI_WORKER_TOKEN=TKN", body)
        self.assertIn("OPP_CI_WORKER_POLL_INTERVAL=15", body)
        self.assertIn("OPP_CI_WORKER_HEARTBEAT_INTERVAL=45", body)
        self.assertIn("OPP_CI_WORKER_NICENESS=5", body)

    def test_worker_env_has_opp_env_cmd(self):
        body = service.render_worker_env(worker_spec(name="w1"))
        self.assertIn("OPP_CI_OPP_ENV_CMD=opp_env", body)

    def test_coordinator_env_has_opp_env_cmd(self):
        body = service.render_coordinator_env(coordinator_spec())
        self.assertIn("OPP_CI_OPP_ENV_CMD=opp_env", body)

    def test_unset_options_omitted(self):
        body = service.render_coordinator_env(coordinator_spec())
        self.assertNotIn("OPP_CI_COORDINATOR_HOST", body)


class SystemdRenderTest(unittest.TestCase):
    def test_coordinator_unit(self):
        unit = service.render_coordinator_unit(coordinator_spec(), uvx=UVX)
        self.assertIn("User=opp_ci", unit)
        self.assertIn("EnvironmentFile=/etc/opp_ci/opp_ci.env", unit)
        self.assertIn("EnvironmentFile=-/etc/opp_ci/coordinator.env", unit)
        self.assertIn("SupplementaryGroups=systemd-journal", unit)
        self.assertIn(f"ExecStart={UVX}", unit)
        self.assertIn("/var/lib/opp_ci/.local/bin", unit)  # PATH

    def test_worker_template(self):
        unit = service.render_worker_unit(worker_spec(), uvx=UVX)
        self.assertIn("Description=opp_ci worker (%i)", unit)
        self.assertIn("EnvironmentFile=/etc/opp_ci/workers/%i.env", unit)
        self.assertIn("KillSignal=SIGTERM", unit)

    def test_target_unit(self):
        self.assertIn("WantedBy=multi-user.target", service.render_target_unit())

    def test_run_as_user_threads_through(self):
        unit = service.render_coordinator_unit(coordinator_spec(user="ci"), uvx=UVX)
        self.assertIn("User=ci", unit)
        self.assertIn("Group=ci", unit)


class LaunchdRenderTest(unittest.TestCase):
    def test_plist_has_no_token(self):
        spec = worker_spec(os_kind="macos", name="m1", token="SECRET")
        plist = service.render_worker_plist(spec)
        self.assertIn("org.omnetpp.opp_ci.worker.m1", plist)
        self.assertIn("opp_ci-worker-run", plist)
        self.assertNotIn("SECRET", plist)

    def test_wrapper_sources_env_and_execs_uvx(self):
        spec = worker_spec(os_kind="macos", name="m1")
        wrapper = service.render_worker_wrapper(spec, uvx=UVX)
        self.assertIn(". /etc/opp_ci/opp_ci.env", wrapper)
        self.assertIn('. "/etc/opp_ci/workers/$name.env"', wrapper)
        self.assertIn(f"exec {UVX}", wrapper)

    def test_newsyslog(self):
        body = service.render_newsyslog()
        self.assertIn("/usr/local/var/log/opp_ci/worker-*.log", body)


class ManualTranscriptTest(unittest.TestCase):
    def test_coordinator_transcript_lists_files_and_commands(self):
        spec = coordinator_spec(host="0.0.0.0", port=8080)
        plan = service.build_install_plan(spec, uvx=UVX)
        t = service.render_manual_transcript(plan)
        self.assertIn("/etc/systemd/system/opp_ci-coordinator.service", t)
        self.assertIn("cat >", t)        # file contents
        self.assertIn("useradd", t)      # user creation
        self.assertIn("systemctl", t)    # enable/start
        self.assertIn("ExecStart=", t)   # the unit body is inlined

    def test_worker_transcript_carries_token_and_opp_env_cmd(self):
        spec = worker_spec(name="b1", coordinator="https://c", token="TK")
        plan = service.build_install_plan(spec, uvx=UVX)
        t = service.render_manual_transcript(plan)
        self.assertIn("workers/b1.env", t)
        self.assertIn("OPP_CI_WORKER_TOKEN=TK", t)
        self.assertIn("OPP_CI_OPP_ENV_CMD=opp_env", t)

    def test_uv_copy_in_transcript_for_non_self_install(self):
        spec = worker_spec(name="b1", user="opp_ci")
        plan = service.build_install_plan(spec, uvx=UVX)
        # Force a non-self-install + uv present.
        with mock.patch.object(service, "_invoking_user", return_value="alice"), \
             mock.patch("shutil.which", return_value="/usr/bin/uvx"), \
             mock.patch.object(service.cfg, "UVX", ""):
            plan = service.build_install_plan(spec, uvx=UVX)
        self.assertTrue(plan.uv_copy)


class ProvisioningTest(unittest.TestCase):
    """A fresh host must end up with everything the units depend on."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.shared_env = self.path("opp_ci.env")
        self.coordinator_env = self.path("coordinator.env")
        self.subuid = self.path("subuid")
        self.subgid = self.path("subgid")
        for name, value in [("SHARED_ENV_PATH", self.shared_env),
                            ("COORDINATOR_ENV_PATH", self.coordinator_env),
                            ("SUBID_FILES", (self.subuid, self.subgid)),
                            ("LINUX_STATE_DIR", self.path("state"))]:
            patcher = mock.patch.object(service, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def path(self, name):
        return os.path.join(self.tmp.name, name)

    def write(self, path, content):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)

    def plan(self, spec):
        return service.build_install_plan(spec, uvx=UVX)

    def content(self, plan, path):
        return next(a.content for a in plan.files if a.path == path)

    def argvs(self, cmds):
        return [argv for _, argv in cmds]

    def apply_env_files(self, plan):
        plan.files = [a for a in plan.files
                      if a.path in (self.shared_env, self.coordinator_env)]
        plan.user_cmds, plan.uv_copy = [], []
        plan.provision_cmds, plan.lifecycle_cmds = [], []
        with mock.patch.object(service, "_user_exists", return_value=True):
            service.apply_plan(plan, echo=lambda line: None)

    def test_group_is_created_before_user(self):
        argvs = self.argvs(self.plan(coordinator_spec(user="opp-ci")).user_cmds)
        self.assertEqual(argvs[0], ["groupadd", "--system", "--force", "opp-ci"])
        self.assertEqual(argvs[1][0], "useradd")

    def test_dot_local_is_owned_by_service_user(self):
        for spec in (coordinator_spec(), worker_spec()):
            dirs = [a[-1] for a in self.argvs(self.plan(spec).user_cmds)
                    if a[0] == "install"]
            dot_local = os.path.join(spec.home, ".local")
            self.assertLess(dirs.index(dot_local), dirs.index(spec.bindir))

    def test_missing_user_aborts_install(self):
        plan = self.plan(coordinator_spec())
        plan.user_cmds = []
        with mock.patch.object(service, "_user_exists", return_value=False), \
             self.assertRaises(service.ServiceError):
            service.apply_plan(plan, echo=lambda line: None)

    def test_uv_in_use_can_be_replaced(self):
        src, dst = self.path("uv"), self.path("bin/uv")
        shutil.copy2(shutil.which("sleep"), src)
        os.makedirs(os.path.dirname(dst))
        shutil.copy2(src, dst)
        running = subprocess.Popen(["sleep", "60"], executable=dst)
        self.addCleanup(running.wait)
        self.addCleanup(running.kill)
        plan = service.InstallPlan(worker_spec())
        plan.uv_copy = [(src, dst)]
        with mock.patch.object(service, "_user_exists", return_value=True):
            service.apply_plan(plan, echo=lambda line: None)
        self.assertEqual(os.listdir(os.path.dirname(dst)), ["uv"])

    def test_postgres_role_database_and_url(self):
        plan = self.plan(coordinator_spec(user="opp-ci"))
        argvs = self.argvs(plan.provision_cmds)
        self.assertIn(["sudo", "-u", "postgres", "createuser", "opp-ci"], argvs)
        self.assertIn(["sudo", "-u", "postgres", "createdb", "-O", "opp-ci", "opp_ci"], argvs)
        self.assertIn(f"OPP_CI_DATABASE_URL={service.LOCAL_DATABASE_URL}",
                      self.content(plan, self.shared_env))

    def test_database_url_driver_matches_postgres_extra(self):
        pin = service.cfg.with_postgres_driver
        self.assertEqual(pin("postgresql://u:p@h/db"), "postgresql+psycopg2://u:p@h/db")
        for url in (service.LOCAL_DATABASE_URL, "postgresql+psycopg://h/db",
                    "sqlite:///opp_ci.db"):
            self.assertEqual(pin(url), url)

    def test_no_local_postgres_when_disabled_or_configured_elsewhere(self):
        self.assertFalse(self.plan(coordinator_spec(postgres=False)).local_postgres)
        self.write(self.shared_env, "OPP_CI_DATABASE_URL=postgresql://db.example/ci\n")
        plan = self.plan(coordinator_spec())
        self.assertFalse(plan.local_postgres)
        self.assertEqual(plan.provision_cmds, [])

    def test_postgres_provisioning_is_retried_on_reinstall(self):
        self.write(self.shared_env, f"OPP_CI_DATABASE_URL={service.LOCAL_DATABASE_URL}\n")
        self.assertTrue(self.plan(coordinator_spec()).local_postgres)

    def test_existing_sqlite_data_is_not_abandoned(self):
        self.write(self.shared_env, "# no database url\n")
        self.write(os.path.join(self.path("state"), "opp_ci.db"), "")
        plan = self.plan(coordinator_spec())
        self.assertFalse(plan.local_postgres)
        self.assertNotIn("OPP_CI_DATABASE_URL", self.content(plan, self.shared_env))
        self.assertIn("SQLite", plan.notes[0])

    def test_missing_postgres_fails_before_any_change(self):
        with mock.patch.object(service, "_is_root", return_value=True), \
             mock.patch("shutil.which", return_value=None), \
             mock.patch.object(service, "apply_plan") as apply_mock, \
             self.assertRaises(service.ServiceError):
            service.do_install(coordinator_spec(), echo=lambda line: None)
        apply_mock.assert_not_called()

    def test_session_secret_is_generated_per_install(self):
        def secret():
            body = self.content(self.plan(coordinator_spec()), self.coordinator_env)
            return next(line for line in body.splitlines()
                        if line.startswith("OPP_CI_SESSION_SECRET="))
        first = secret()
        self.assertGreaterEqual(len(first.partition("=")[2]), 32)
        self.assertNotEqual(first, secret())

    def test_required_keys_are_added_to_kept_env_files(self):
        self.write(self.shared_env, "# written by a worker install")
        self.write(self.coordinator_env, "OPP_CI_COORDINATOR_HOST=10.0.0.1\n")
        self.apply_env_files(self.plan(coordinator_spec(host="0.0.0.0")))
        shared = service.cfg.read_env_file(self.shared_env)
        coordinator = service.cfg.read_env_file(self.coordinator_env)
        self.assertEqual(shared["OPP_CI_DATABASE_URL"], service.LOCAL_DATABASE_URL)
        self.assertTrue(coordinator["OPP_CI_SESSION_SECRET"])
        self.assertEqual(coordinator["OPP_CI_COORDINATOR_HOST"], "10.0.0.1")

    def test_existing_settings_survive_reinstall(self):
        shared = "OPP_CI_DATABASE_URL=postgresql://db.example/ci\n"
        coordinator = "OPP_CI_SESSION_SECRET=keep-me\n"
        self.write(self.shared_env, shared)
        self.write(self.coordinator_env, coordinator)
        self.apply_env_files(self.plan(coordinator_spec()))
        with open(self.shared_env) as f:
            self.assertEqual(f.read(), shared)
        with open(self.coordinator_env) as f:
            self.assertEqual(f.read(), coordinator)

    def test_worker_gets_unused_subid_range(self):
        self.write(self.subuid, "alice:100000:65536\n")
        self.write(self.subgid, "alice:100000:65536\nbob:165536:65536\n")
        argvs = self.argvs(self.plan(worker_spec()).provision_cmds)
        self.assertIn(["usermod", "--add-subuids", "231072-296607",
                       "--add-subgids", "231072-296607", "opp_ci"], argvs)

    def test_subid_range_fits_below_high_ranges(self):
        self.assertEqual(service._free_subid_start([(4294000000, 900000)]), 100000)

    def test_existing_subids_are_left_alone(self):
        for path in (self.subuid, self.subgid):
            self.write(path, "opp_ci:100000:65536\n")
        argvs = self.argvs(self.plan(worker_spec()).provision_cmds)
        self.assertEqual(argvs, [["loginctl", "enable-linger", "opp_ci"]])

    def test_target_is_enabled_for_boot(self):
        enable = ["systemctl", "enable", "opp_ci.target"]
        for make in (coordinator_spec, worker_spec):
            self.assertIn(enable, self.plan(make()).lifecycle_cmds)
            self.assertNotIn(enable, self.plan(make(enable=False)).lifecycle_cmds)


class NixosDetectorTest(unittest.TestCase):
    def test_detector_etc_nixos(self):
        def fake_exists(p):
            return p == "/etc/NIXOS"
        with mock.patch("os.path.exists", side_effect=fake_exists):
            self.assertTrue(service.is_nixos())
            self.assertEqual(service.detect_os(), "nixos")

    def test_detector_os_release_id(self):
        with mock.patch("os.path.exists", return_value=False), \
             mock.patch("builtins.open",
                        mock.mock_open(read_data='ID=nixos\nNAME="NixOS"\n')):
            self.assertTrue(service.is_nixos())

    def test_non_nixos(self):
        with mock.patch("os.path.exists", return_value=False), \
             mock.patch("builtins.open", side_effect=OSError):
            self.assertFalse(service.is_nixos())

    def test_nixos_install_is_render_only_even_as_root(self):
        """do_install on NixOS must mutate nothing, even euid 0."""
        spec = coordinator_spec(os_kind="nixos", host="0.0.0.0", port=8080)
        out = []
        with mock.patch.object(service, "apply_plan") as apply_mock, \
             mock.patch.object(service, "_is_root", return_value=True):
            service.do_install(spec, echo=out.append)
        apply_mock.assert_not_called()
        text = "\n".join(out)
        self.assertIn("coordinator.nix", text)
        self.assertIn("nixos-rebuild", text)


def _nix_instantiate():
    """Path to nix-instantiate, or None if Nix isn't installed."""
    import shutil as _sh
    return _sh.which("nix-instantiate")


class NixosRenderTest(unittest.TestCase):
    def test_module_files_are_static_and_declarative(self):
        files = dict(service.read_nixos_module_files())
        self.assertEqual(set(files), {"lib.nix", "coordinator.nix",
                                      "worker.nix", "flake.nix"})
        coord = files["coordinator.nix"]
        # Fully declarative: typed options render into `environment`, uvx from
        # the store, the worker-unit-template coupling, secrets by reference.
        # (Whitespace-tolerant: the module aligns the `=` columns.)
        import re
        self.assertRegex(coord, r"OPP_CI_COORDINATOR_HOST\s*=\s*cfg\.host;")
        self.assertRegex(coord, r"OPP_CI_COORDINATOR_PORT\s*=\s*toString cfg\.port;")
        self.assertIn("path = [ cfg.uvPackage ];", coord)
        self.assertIn("${cfg.uvPackage}/bin/uvx", coord)
        self.assertIn("opp-env @ git+https://github.com/omnetpp/opp_env.git@opp_ci", coord)
        self.assertIn('+ " --refresh"', coord)
        self.assertIn("opp_ci coordinator start", coord)
        self.assertIn("EnvironmentFile = cfg.environmentFiles;", coord)
        self.assertIn("services.postgresql", coord)
        self.assertIn("opp_ci-worker-{instance}.service", coord)
        worker = files["worker.nix"]
        self.assertIn("attrsOf (lib.types.submodule instanceModule)", worker)
        self.assertIn("opp_ci-worker-${name}", worker)
        self.assertIn("OPP_CI_WORKER_TOKEN", worker)  # documented, not a value
        self.assertIn("virtualisation.podman", worker)

    def test_coordinator_example_reflects_flags(self):
        spec = coordinator_spec(os_kind="nixos", host="0.0.0.0", port=8080, ref="main",
                          public_url="https://ci.example.org", github_org="omnetpp")
        ex = service.render_coordinator_config_example(spec)
        self.assertIn("services.opp_ci.coordinator = {", ex)
        self.assertIn("enable = true;", ex)
        self.assertIn('host = "0.0.0.0";', ex)
        self.assertIn("port = 8080;", ex)
        self.assertIn('publicUrl = "https://ci.example.org";', ex)
        self.assertIn('github.org = "omnetpp";', ex)
        # sops/agenix secret guidance present; no inline secret value.
        self.assertIn("environmentFiles", ex)

    def test_worker_example_uses_instances_no_token_value(self):
        spec = worker_spec(os_kind="nixos", name="builder-1",
                           coordinator="https://ci.example.org",
                           token="SUPER-SECRET", ref="v1.2", niceness=5)
        ex = service.render_worker_config_example(spec)
        self.assertIn("instances.builder-1 = {", ex)
        self.assertIn('coordinatorUrl = "https://ci.example.org";', ex)
        self.assertIn("niceness = 5;", ex)
        self.assertIn("environmentFiles", ex)
        self.assertNotIn("SUPER-SECRET", ex)

    def test_flake_exposes_modules(self):
        flake = dict(service.read_nixos_module_files())["flake.nix"]
        self.assertIn("nixosModules.coordinator", flake)
        self.assertIn("nixosModules.worker", flake)
        self.assertIn("nixosModules.default", flake)

    def test_bundle_ships_static_files_and_no_env_bodies(self):
        spec = worker_spec(os_kind="nixos", name="b1",
                           coordinator="https://c", token="TK")
        names = [n for n, _ in service.render_nixos_bundle(spec)]
        for expected in ("lib.nix", "coordinator.nix", "worker.nix", "flake.nix",
                         "configuration-example.nix", "APPLY.txt"):
            self.assertIn(expected, names)
        # No imperative env-file bodies anymore.
        self.assertFalse([n for n in names if n.endswith(".env")])

    def test_no_secret_value_in_any_artifact(self):
        """The full secret-leak guard: a worker-token secret value must appear
        in NONE of the emitted NixOS artifacts (only paths may)."""
        secret = "tok-DEADBEEF-secret"
        spec = worker_spec(os_kind="nixos", name="w1", coordinator="https://c",
                           token=secret)
        for _name, content in service.render_nixos_bundle(spec):
            self.assertNotIn(secret, content)

    @unittest.skipUnless(_nix_instantiate(), "nix-instantiate not installed")
    def test_static_modules_parse(self):
        import subprocess
        nix = _nix_instantiate()
        for name in service.NIXOS_MODULE_FILES:
            path = os.path.join(service.NIXOS_DATA_DIR, name)
            r = subprocess.run([nix, "--parse", path],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0,
                             f"{name} failed to parse:\n{r.stderr}")

    @unittest.skipUnless(_nix_instantiate(), "nix-instantiate not installed")
    def test_generated_example_parses(self):
        import subprocess
        import tempfile
        spec = coordinator_spec(os_kind="nixos", host="0.0.0.0", port=8080)
        ex = service.render_coordinator_config_example(spec)
        with tempfile.NamedTemporaryFile("w", suffix=".nix", delete=False) as f:
            f.write(ex)
            path = f.name
        try:
            r = subprocess.run([_nix_instantiate(), "--parse", path],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
        finally:
            os.unlink(path)


class MacosCoordinatorRefusalTest(unittest.TestCase):
    def test_coordinator_install_targets_linux_only(self):
        # The CLI refuses `coordinator service` on macOS; the spec itself still
        # maps to the linux/state layout. Sanity-check the detector seam the
        # CLI relies on.
        with mock.patch.object(service, "is_nixos", return_value=False), \
             mock.patch("sys.platform", "darwin"):
            self.assertEqual(service.detect_os(), "macos")


if __name__ == "__main__":
    unittest.main()
