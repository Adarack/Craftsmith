"""Offline tests: no network, no Crafty. Run with  python3 -m unittest discover -s tests

A fake server folder with tiny plugin jars stands in for a real one; Crafty calls and the plugin
sources are replaced with stand-ins that serve local jars."""
import datetime, json, os, shutil, sys, tempfile, time, unittest, zipfile

TMP = tempfile.mkdtemp(prefix="craftsmith-test-")
os.environ["DATA_DIR"] = os.path.join(TMP, "data")
os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

import addons, amp, checks, config, crafty, dlcache, files, housekeeping, inventory, jobs, net, planner, rehearse, server, settings, sources, store  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"


def make_jar(path, name, version, depend=()):
    with zipfile.ZipFile(path, "w") as z:
        yml = f"name: {name}\nversion: {version}\nmain: x.{name}\napi-version: '1.21'\n"
        if depend:
            yml += "depend: [" + ", ".join(depend) + "]\n"
        z.writestr("plugin.yml", yml)


class FakeWorld:
    """A server folder plus the 'remote' jars the fake sources hand out."""

    def __init__(self):
        self.root = tempfile.mkdtemp(dir=TMP)
        self.sdir = os.path.join(self.root, "server")
        self.remote = os.path.join(self.root, "remote")
        os.makedirs(os.path.join(self.sdir, "plugins"))
        os.makedirs(os.path.join(self.sdir, "logs"))
        os.makedirs(self.remote)
        with zipfile.ZipFile(os.path.join(self.sdir, "server.jar"), "w") as z:
            z.writestr("org/bukkit/craftbukkit/Main.class", b"")
        make_jar(os.path.join(self.sdir, "plugins", "A-1.0.jar"), "A", "1.0")
        make_jar(os.path.join(self.sdir, "plugins", "B.jar"), "B", "1.0", ["A"])
        make_jar(os.path.join(self.sdir, "plugins", "C.jar"), "C", "1.0")
        os.makedirs(os.path.join(self.sdir, "plugins", "A"))
        self.write_conf("v: 1")
        # what the stores offer: A 2.0 (an update), D 1.0 (needs E), E 1.0
        self.offers = {
            ("modrinth", "a"): [self.offer("A", "2.0", "A-2.0.jar", "a2"), self.offer("A", "1.0", "A-1.0.jar", "a1")],
            ("modrinth", "d"): [self.offer("D", "1.0", "D-1.0.jar", "d1", ["E"], [{"source": "modrinth", "ref": "e", "title": "E"}])],
            ("modrinth", "e"): [self.offer("E", "1.0", "E-1.0.jar", "e1")],
        }
        self.server = {"server_id": SID, "server_name": "Test", "path": self.sdir, "executable": "server.jar",
                       "type": "minecraft-java"}

    def offer(self, name, version, fname, key, depend=(), requires=()):
        path = os.path.join(self.remote, fname)
        make_jar(path, name, version, depend)
        return {"version": version, "url": "file://" + path, "filename": fname, "hashes": {}, "key": key,
                "channel": "release", "mc_ok": None, "requires": list(requires)}

    def write_conf(self, text):
        with open(os.path.join(self.sdir, "plugins", "A", "config.yml"), "w") as f:
            f.write(text)

    def conf(self):
        with open(os.path.join(self.sdir, "plugins", "A", "config.yml")) as f:
            return f.read()

    def jars(self):
        return sorted(f for f in os.listdir(os.path.join(self.sdir, "plugins")) if f.endswith(".jar"))


class WithWorld(unittest.TestCase):
    def setUp(self):
        self.w = w = FakeWorld()
        self.saved = {}

        def patch(mod, name, val):
            self.saved[(mod, name)] = getattr(mod, name)
            setattr(mod, name, val)

        patch(planner, "server_dir", lambda s: w.sdir)
        patch(planner, "list_servers", lambda: [w.server])
        patch(crafty, "is_running", lambda sid: False)
        patch(crafty, "players", lambda sid: 0)
        patch(crafty, "stop", lambda *a, **k: False)
        patch(crafty, "server", lambda sid: w.server)
        for n in ("start", "run_backup", "command"):
            patch(crafty, n, lambda *a, **k: (_ for _ in ()).throw(AssertionError("Crafty must not be called")))
        patch(sources, "modrinth_identify", lambda sha1s: {})
        patch(sources, "versions", lambda src, ref, kind, mc, cur=None, n=5: [dict(o) for o in w.offers.get((src, ref), [])])
        patch(sources, "latest", lambda src, ref, kind, mc, cur=None: (w.offers.get((src, ref)) or [None])[0])

        def download(url, dest, hashes=None, headers=None, timeout=300):
            shutil.copyfile(url[len("file://"):], dest)
        patch(net, "download", download)
        store.set_link("A", "modrinth", "a")

    def tearDown(self):
        for (mod, name), val in self.saved.items():
            setattr(mod, name, val)
        store.set_link("A", "", "")
        for n in ("D", "E"):
            store.set_link(n, "", "")

    def apply(self, req, jid):
        logs = []
        res = jobs._apply(jid, self.w.server, dict({"backup": False}, **req), logs.append)
        return res, logs


class TestBatch(WithWorld):
    def test_update_install_with_deps_and_remove_in_one_job_then_rollback(self):
        w = self.w
        res, logs = self.apply({"plugins": ["A-1.0.jar"], "removes": ["C.jar"],
                                "installs": [{"source": "modrinth", "ref": "d", "key": "d1", "with_deps": True}]}, 101)
        self.assertEqual(res["_status"], "done", logs)
        self.assertEqual(w.jars(), ["A-2.0.jar", "B.jar", "D-1.0.jar", "E-1.0.jar"])
        self.assertTrue(any("needs E" in l for l in logs), logs)
        m = res["manifest"]
        self.assertEqual([c["dir"] for c in m["configs"]], ["A"])
        self.assertEqual(sorted(a["name"] for a in m["added"]), ["D", "E"])
        self.assertEqual([r["name"] for r in m["removed"]], ["C"])
        self.assertIn("C.jar", os.listdir(planner.disabled_dir(SID)))
        self.assertEqual(store.links().get("d"), ("modrinth", "d"))

        self.assertEqual([a["new_dirs"] for a in sorted(m["added"], key=lambda a: a["name"])], [["D"], ["E"]])

        w.write_conf("v: 2 (rewritten by A 2.0)")
        for n in ("D", "E"):  # the first start creates the new add-ons' settings folders
            os.makedirs(os.path.join(w.sdir, "plugins", n))
            with open(os.path.join(w.sdir, "plugins", n, "config.yml"), "w") as f:
                f.write("x: 1")
        logs = []
        jobs._rollback(102, w.server, {"job": 101}, logs.append)
        self.assertEqual(w.jars(), ["A-1.0.jar", "B.jar", "C.jar"], logs)
        self.assertEqual(w.conf(), "v: 1")
        self.assertFalse(os.path.exists(os.path.join(w.sdir, "plugins", "D")))
        self.assertFalse(os.path.exists(os.path.join(w.sdir, "plugins", "E")))
        self.assertTrue(os.path.isfile(os.path.join(jobs.rollback_dir(SID, 101), "created-folders", "D", "config.yml")))
        self.assertTrue(os.path.isdir(os.path.join(w.sdir, "plugins", "A")))  # was there before: stays
        self.assertNotIn("C.jar", os.listdir(planner.disabled_dir(SID)))

    def test_rollback_of_an_older_job_guesses_new_folders_by_age(self):
        w = self.w
        res, _ = self.apply({"installs": [{"source": "modrinth", "ref": "e", "key": "e1"}]}, 108)
        man = os.path.join(jobs.rollback_dir(SID, 108), "manifest.json")
        m = jobs._read_json(man)
        for a in m["added"]:
            a.pop("new_dirs")  # what a job from before this change recorded
        jobs._write_json(man, m)
        os.makedirs(os.path.join(w.sdir, "plugins", "E"))
        with open(os.path.join(w.sdir, "plugins", "E", "config.yml"), "w") as f:
            f.write("made after the job")
        old = os.path.join(w.sdir, "plugins", "A", "config.yml")
        os.utime(old, (m["time"] - 3600, m["time"] - 3600))  # A's folder predates the job
        self.assertEqual(jobs._created_since(w.sdir, ["E", "A", "missing"], m["time"]), ["E"])
        jobs._rollback(109, w.server, {"job": 108}, lambda s: None)
        self.assertFalse(os.path.exists(os.path.join(w.sdir, "plugins", "E")))
        self.assertTrue(os.path.isdir(os.path.join(w.sdir, "plugins", "A")))

    def test_refuses_removing_a_plugin_another_needs(self):
        before = self.w.jars()
        with self.assertRaisesRegex(RuntimeError, "B needs A"):
            self.apply({"removes": ["A-1.0.jar"]}, 103)
        self.assertEqual(self.w.jars(), before)

    def test_refuses_a_missing_dependency_without_with_deps(self):
        with self.assertRaisesRegex(RuntimeError, "needs E"):
            self.apply({"installs": [{"source": "modrinth", "ref": "d", "key": "d1"}]}, 104)
        self.assertEqual(self.w.jars(), ["A-1.0.jar", "B.jar", "C.jar"])

    def test_refuses_installing_what_is_installed(self):
        self.w.offers[("modrinth", "c")] = [self.w.offer("C", "9.0", "C-9.0.jar", "c9")]
        with self.assertRaisesRegex(RuntimeError, "C is already installed"):
            self.apply({"installs": [{"source": "modrinth", "ref": "c", "key": "c9"}]}, 105)

    def test_version_pin_downgrade(self):
        res, logs = self.apply({"pins": {"A-1.0.jar": "a2"}}, 106)
        self.assertEqual(self.w.jars(), ["A-2.0.jar", "B.jar", "C.jar"], logs)

    def test_no_restart_for_installs_only(self):
        res, logs = self.apply({"installs": [{"source": "modrinth", "ref": "e", "key": "e1"}], "restart": False}, 107)
        self.assertEqual(res["_status"], "done")
        self.assertTrue(any("load" in l for l in logs), logs)


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def time(self):
        return self.t

    def sleep(self, dt):
        self.t += dt


class TestCountdown(WithWorld):
    def run_warn(self, players, kind="paper", proxy_cmd=""):
        sent, logs, clock = [], [], FakeClock()
        self.saved[(jobs, "time")] = jobs.time
        jobs.time = clock
        self.saved[(jobs, "_kind_of")] = jobs._kind_of
        jobs._kind_of = lambda s: kind if s["server_id"] == SID else "paper"
        crafty.players = players
        crafty.command = lambda sid, text: sent.append((sid, text))
        settings.update({"warn_seconds": 6, "warn_message": "Restarting in {time}", "warn_proxy_command": proxy_cmd})
        start = clock.t
        jobs.warn_players(self.w.server, logs.append)
        return sent, logs, clock.t - start

    def tearDown(self):
        settings.update({"warn_seconds": 60, "warn_message": "Restarting in {time} for updates", "warn_proxy_command": ""})
        super().tearDown()

    def test_full_countdown(self):
        sent, logs, took = self.run_warn(lambda sid: 2)
        self.assertEqual(sent, [(SID, "say Restarting in 6 seconds"), (SID, "say Restarting in 5 seconds")])
        self.assertAlmostEqual(took, 6, delta=0.5)

    def test_stops_early_when_everyone_leaves(self):
        calls = iter([2] + [0] * 50)
        sent, logs, took = self.run_warn(lambda sid: next(calls))
        self.assertEqual(len(sent), 1)
        self.assertTrue(any("Everyone has left" in l for l in logs), logs)
        self.assertLess(took, 6)

    def test_no_warning_when_empty(self):
        sent, logs, took = self.run_warn(lambda sid: 0)
        self.assertEqual((sent, took), ([], 0))

    def test_proxy_warns_backend_servers(self):
        other = dict(self.w.server, server_id="backend-1", server_name="Lobby")
        planner.list_servers = lambda: [self.w.server, other]
        sent, logs, _ = self.run_warn(lambda sid: 3, kind="velocity")
        self.assertEqual({sid for sid, _ in sent}, {"backend-1"})
        sent, logs, _ = self.run_warn(lambda sid: 3, kind="velocity", proxy_cmd="alert {msg}")
        self.assertEqual(sent[0], (SID, "alert Restarting in 6 seconds"))


class TestBackupWait(unittest.TestCase):
    """run_backup waits for the new zip; a failure left over from an earlier run doesn't count."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=TMP)
        self.saved = {n: getattr(crafty, n) for n in ("pick_backup", "backup_files", "backup_status", "action")}
        self.saved_backups = crafty.backups
        self.saved_time = crafty.time
        self.files = []
        self.status = {"status": "Failed", "message": "Permission denied: old.zip"}
        crafty.pick_backup = lambda sid, log=None, create=True: {"backup_id": "b1", "backup_name": "Craftsmith",
                                                                "backup_location": self.dir, "backup_type": "zip_vault"}
        crafty.backup_files = lambda sid, bid: list(self.files)
        crafty.backup_status = lambda sid, bid: dict(self.status)
        os.makedirs(os.path.join(self.dir, "b1"))

        def action(sid, name, bid=None):
            z = os.path.join(self.dir, "b1", "new.zip")
            with zipfile.ZipFile(z, "w") as f:
                f.writestr("world/level.dat", "x")
            self.files.append(z)
        crafty.action = action
        clock = FakeClock()
        crafty.time = clock

    def tearDown(self):
        for n, v in self.saved.items():
            setattr(crafty, n, v)
        crafty.time = self.saved_time

    def test_ignores_a_stale_failure(self):
        bid, name = crafty.run_backup(SID, lambda m: None)
        self.assertEqual((bid, name), ("b1", "new.zip"))

    def test_first_backup_estimates_from_another_config(self):
        other = os.path.join(TMP, "default-cfg")
        os.makedirs(os.path.join(other, "d1"), exist_ok=True)
        with open(os.path.join(other, "d1", "2026-11-29_03-00-00.zip"), "wb") as f:
            f.write(b"x" * 5000)
        mine = {"backup_id": "b1", "backup_location": self.dir}
        crafty.backups = lambda sid: [mine, {"backup_id": "d1", "backup_location": other}]
        files = {"b1": [], "d1": ["d1/2026-11-29_03-00-00.zip"]}  # relative, as Crafty sometimes lists them
        crafty.backup_files = lambda sid, bid: files[bid]
        try:
            self.assertEqual(crafty._expected_size(SID, mine, []), 5000)
        finally:
            crafty.backups = self.saved_backups

    def test_reports_a_new_failure(self):
        def fail(sid, name, bid=None):
            self.status = {"status": "Failed", "message": "Permission denied: new.zip"}
        crafty.action = fail
        with self.assertRaisesRegex(crafty.CraftyError, "new.zip"):
            crafty.run_backup(SID, lambda m: None)


class TestDownloadCache(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(dlcache.folder(), ignore_errors=True)
        self.src = tempfile.mkdtemp(dir=TMP)
        self.calls = []
        self.saved = net.download

        def download(url, dest, hashes=None, headers=None, timeout=300):
            self.calls.append(url)
            shutil.copyfile(url[len("file://"):], dest)
            got = net.file_hashes(dest)
            for k, v in (hashes or {}).items():
                if v and got[k] != v:
                    os.remove(dest)
                    raise ValueError("mismatch")
            return got
        net.download = download
        self.jar = os.path.join(self.src, "P-1.0.jar")
        make_jar(self.jar, "P", "1.0")
        self.url = "file://" + self.jar
        self.sha = net.file_hashes(self.jar)["sha256"]
        settings.update({"download_cache_hours": 24})

    def tearDown(self):
        net.download = self.saved
        settings.update({"download_cache_hours": 24})

    def get(self, hashes=None, version="1.0"):
        dest = os.path.join(tempfile.mkdtemp(dir=TMP), "out.jar")
        hit = dlcache.fetch(self.url, dest, hashes, version)
        self.assertEqual(net.file_hashes(dest)["sha256"], self.sha)
        return hit

    def test_second_server_reuses_the_download(self):
        self.assertEqual([self.get({"sha256": self.sha}) for _ in range(4)], [False, True, True, True])
        self.assertEqual(len(self.calls), 1)

    def test_a_damaged_cached_copy_is_fetched_again(self):
        self.get({"sha256": self.sha})
        with open(os.path.join(dlcache.folder(), dlcache.key(self.url, {"sha256": self.sha})), "ab") as f:
            f.write(b"junk")
        self.assertFalse(self.get({"sha256": self.sha}))
        self.assertEqual(len(self.calls), 2)

    def test_no_checksum_is_keyed_by_version(self):
        self.assertEqual([self.get(None, "1.0"), self.get(None, "1.0"), self.get(None, "1.1")], [False, True, False])

    def test_expires_and_can_be_switched_off(self):
        self.get({"sha256": self.sha})
        p = os.path.join(dlcache.folder(), dlcache.key(self.url, {"sha256": self.sha}))
        os.utime(p, (time.time() - 25 * 3600, time.time() - 25 * 3600))
        self.assertFalse(self.get({"sha256": self.sha}))  # older than 24 h: downloaded again
        settings.update({"download_cache_hours": 0})
        self.assertFalse(self.get({"sha256": self.sha}))
        self.assertEqual(os.listdir(dlcache.folder()) if os.path.isdir(dlcache.folder()) else [], [])

    def test_refresh_asks_the_sources_again(self):
        saved, calls = net.request, []
        net.request = lambda url, **k: calls.append(url) or {"n": len(calls)}
        try:
            net.get_json("https://example.invalid/x", 3600)
            net.get_json("https://example.invalid/x", 3600)
            self.assertEqual(len(calls), 1)  # cached
            net.fresh()
            net.get_json("https://example.invalid/x", 3600)
            net.get_json("https://example.invalid/x", 3600)
            self.assertEqual(len(calls), 2)  # fetched again once, then cached again
        finally:
            net.request = saved


class TestBatchUsesCache(WithWorld):
    def test_jobs_reuse_downloads(self):
        shutil.rmtree(dlcache.folder(), ignore_errors=True)
        calls = []
        dl = net.download
        net.download = lambda url, dest, hashes=None, **k: (calls.append(url), dl(url, dest, hashes))[1]
        _, logs1 = self.apply({"installs": [{"source": "modrinth", "ref": "e", "key": "e1"}]}, 110)
        os.remove(os.path.join(self.w.sdir, "plugins", "E-1.0.jar"))
        _, logs2 = self.apply({"installs": [{"source": "modrinth", "ref": "e", "key": "e1"}]}, 111)
        self.assertEqual(len(calls), 1)
        self.assertTrue(any("from the download cache" in l for l in logs2), logs2)


class TestFiles(WithWorld):
    def write(self, rel, data):
        p = os.path.join(self.w.sdir, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb" if isinstance(data, bytes) else "w") as f:
            f.write(data)
        return p

    def test_stays_inside_the_server_folder(self):
        outside = tempfile.mkdtemp(dir=TMP)
        with open(os.path.join(outside, "secret.yml"), "w") as f:
            f.write("x: 1")
        os.symlink(outside, os.path.join(self.w.sdir, "plugins", "link"))
        for bad in ("../x", "plugins/../../x", "/etc", "plugins/link/secret.yml"):
            with self.assertRaises(files.FileError, msg=bad):
                files.read(self.w.server, bad)
        names = [e["name"] for e in files.listing(self.w.server, "plugins")["entries"]]
        self.assertNotIn("link", names)  # links aren't listed

    def test_edit_save_history_and_conflict(self):
        self.write("server.properties", "motd=Hello\n")
        r = files.read(self.w.server, "server.properties")
        s1 = files.save(self.w.server, "server.properties", "motd=Hi\n", r["sha"])
        self.assertTrue(s1["backup"])
        with self.assertRaisesRegex(files.FileError, "changed on disk"):
            files.save(self.w.server, "server.properties", "motd=Stale\n", r["sha"])  # opened before the save
        v = files.history(self.w.server, "server.properties")
        self.assertEqual(files.old_version(self.w.server, "server.properties", v[0]["version"])["text"], "motd=Hello\n")
        self.assertEqual(files.read(self.w.server, "server.properties")["text"], "motd=Hi\n")

    def test_history_is_capped(self):
        p = self.write("plugins/A/config.yml", "v: 0")
        hd = files._history_dir(self.w.server, "plugins/A/config.yml")
        os.makedirs(hd, exist_ok=True)
        for i in range(30):
            with open(os.path.join(hd, f"2026010{i // 10}-1200{i % 10:02d}.txt"), "w") as f:
                f.write(str(i))
        files.save(self.w.server, "plugins/A/config.yml", "v: 1", files.read(self.w.server, "plugins/A/config.yml")["sha"])
        self.assertEqual(len(os.listdir(hd)), files.KEEP_VERSIONS)

    def test_checks_json_and_yaml(self):
        self.write("ops.json", "[]")
        sha = files.read(self.w.server, "ops.json")["sha"]
        with self.assertRaisesRegex(files.FileError, "valid JSON"):
            files.save(self.w.server, "ops.json", "[1,", sha)
        sha2 = files.save(self.w.server, "ops.json", "[1,", sha, force=True)["sha"]  # "save anyway"
        self.assertEqual(files.read(self.w.server, "ops.json")["sha"], sha2)
        self.write("plugins/A/x.yml", "a:\n  b: 1\n")
        with self.assertRaisesRegex(files.FileError, "tab"):
            files.save(self.w.server, "plugins/A/x.yml", "a:\n\tb: 1\n", files.read(self.w.server, "plugins/A/x.yml")["sha"])

    def test_binary_logs_and_jars_are_not_editable(self):
        self.write("logs/latest.log", "[INFO] hi")
        r = files.read(self.w.server, "logs/latest.log")
        self.assertFalse(r["editable"])
        with self.assertRaises(files.FileError):
            files.save(self.w.server, "logs/latest.log", "x", r["sha"])
        self.write("plugins/A/data.yml", b"\x00\x01binary")
        with self.assertRaisesRegex(files.FileError, "binary"):
            files.read(self.w.server, "plugins/A/data.yml")
        with self.assertRaises(files.FileError):
            files.read(self.w.server, "plugins/B.jar")

    def test_through_the_http_handler(self):
        """Goes through the real request dispatcher (a local variable once shadowed the files module)."""
        self.write("server.properties", "motd=A\n")
        h = server.H.__new__(server.H)
        sent = []
        h._send = lambda code, body, ctype=None: sent.append((code, body))
        h._dispatch("GET", f"/api/servers/{SID}/files", {"path": ""})
        h._dispatch("GET", f"/api/servers/{SID}/file", {"path": "server.properties"})
        sha = sent[-1][1]["sha"]
        h._body = lambda: {"path": "server.properties", "text": "motd=B\n", "base_sha": sha}
        h._dispatch("POST", f"/api/servers/{SID}/file", {})
        h._dispatch("GET", f"/api/servers/{SID}/file-history", {"path": "server.properties"})
        self.assertEqual([c for c, _ in sent], [200, 200, 200, 200])
        self.assertIn("server.properties", [e["name"] for e in sent[0][1]["entries"]])
        self.assertEqual(len(sent[3][1]["versions"]), 1)

    def test_keeps_owner_and_mode(self):
        p = self.write("plugins/A/perm.yml", "x: 1")
        os.chmod(p, 0o640)
        files.save(self.w.server, "plugins/A/perm.yml", "x: 2", files.read(self.w.server, "plugins/A/perm.yml")["sha"])
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o640)


class TestPurge(WithWorld):
    def test_delete_removed_addon_and_archive_its_folder(self):
        jobs.disable_plugin(self.w.server, "A-1.0.jar")
        items = housekeeping.removed(self.w.server)
        self.assertEqual(items[0]["folder"], "A")
        r = housekeeping.purge(self.w.server, "A-1.0.jar", "archive")
        self.assertIn("archived", r["note"])
        self.assertFalse(os.path.exists(os.path.join(self.w.sdir, "plugins", "A")))
        self.assertEqual(housekeeping.removed(self.w.server), [])
        self.assertGreater(housekeeping.usage({})["archive"]["bytes"], 0)
        housekeeping.clean("archive")
        self.assertEqual(housekeeping.usage({})["archive"]["bytes"], 0)


class TestQueue(unittest.TestCase):
    def test_merge(self):
        items = [
            {"kind": "apply", "request": {"target": "26.1.2", "plugins": ["x.jar", "y.jar"], "replace": [], "pins": {}, "backup": False}},
            {"kind": "apply", "request": {"plugins": [], "replace": [], "pins": {"x.jar": "k"}, "backup": True}},
            {"kind": "install", "request": {"installs": [{"source": "modrinth", "ref": "d", "key": "1"}], "restart": False}},
            {"kind": "install", "request": {"installs": [{"source": "modrinth", "ref": "d", "key": "2"}], "restart": False}},
            {"kind": "remove", "request": {"files": ["z.jar"], "restart": True}},
        ]
        m = server.merge(items)
        self.assertEqual(m["plugins"], ["y.jar"])
        self.assertEqual(m["pins"], {"x.jar": "k"})
        self.assertEqual(m["installs"], [{"source": "modrinth", "ref": "d", "key": "2"}])
        self.assertEqual(m["removes"], ["z.jar"])
        self.assertTrue(m["backup"])
        self.assertTrue(m["restart"])
        self.assertEqual(m["target"], "26.1.2")

    def test_schedule_window(self):
        sch = {"enabled": True, "time": "04:00", "window_minutes": 120}
        d = datetime.datetime(2026, 12, 1, 0, 0)
        self.assertIsNone(server.schedule_due(sch, d.replace(hour=3, minute=59), None))
        self.assertIsNotNone(server.schedule_due(sch, d.replace(hour=4, minute=0), None))
        self.assertIsNotNone(server.schedule_due(sch, d.replace(hour=5, minute=59), "2026-11-30"))
        self.assertIsNone(server.schedule_due(sch, d.replace(hour=5, minute=0), "2026-12-01"))  # already ran today
        self.assertIsNone(server.schedule_due(sch, d.replace(hour=6, minute=0), None))  # window over
        self.assertIsNone(server.schedule_due(dict(sch, enabled=False), d.replace(hour=4, minute=30), None))
        self.assertEqual(server.next_scheduled(sch, d.replace(hour=5)).day, 2)


class TestSettingsAndRecovery(unittest.TestCase):
    def test_settings_validate(self):
        with self.assertRaises(ValueError):
            settings.update({"schedule": {"time": "25:00"}})
        with self.assertRaises(ValueError):
            settings.update({"warn_proxy_command": "alert"})
        s = settings.update({"warn_seconds": 30, "schedule": {"time": "03:30"}})
        self.assertEqual((s["warn_seconds"], s["schedule"]["time"], s["schedule"]["window_minutes"]), (30, "03:30", 120))

    def test_recover_marks_unfinished_jobs(self):
        a = store.job_create(SID, "Test", "apply", {})
        b = store.job_create(SID, "Test", "apply", {})
        store.job_set(b, status="running")
        jobs.recover()
        self.assertEqual(store.job(a)["status"], "interrupted")
        self.assertEqual(store.job(b)["status"], "interrupted")
        self.assertIsNone(store.active_job(SID))


class TestUrls(unittest.TestCase):
    def test_parse_url(self):
        cases = {
            "https://hangar.papermc.io/ViaVersion/ViaBackwards/versions/5.12.3": ("hangar", "ViaBackwards"),
            "https://modrinth.com/plugin/DKY9btbd/version/fiHLM6oY": ("modrinth", "DKY9btbd"),
            "https://www.spigotmc.org/resources/vault.34315/updates": ("spigot", "34315"),
            "github.com/dmulloy2/ProtocolLib/releases": ("github", "dmulloy2/ProtocolLib"),
            "https://geysermc.org/download?project=floodgate": ("geyser", "floodgate"),
            "https://example.com/x": None,
        }
        for url, want in cases.items():
            self.assertEqual(addons.parse_url(url), want, url)

    def test_clip_changelog(self):
        self.assertEqual(sources.clip("<p>Fixed <b>x</b></p><li>a &amp; b</li>"), "Fixed x\na & b")


def make_class(strings):
    """A minimal .class file whose constant pool holds these UTF-8 strings."""
    cp = b"".join(b"\x01" + len(x.encode()).to_bytes(2, "big") + x.encode() for x in strings)
    return b"\xca\xfe\xba\xbe\x00\x00\x00\x41" + (len(strings) + 1).to_bytes(2, "big") + cp + b"\x00" * 8


class TestJarKnowsVersion(unittest.TestCase):
    def test_exact_and_ranges(self):
        path = os.path.join(TMP, "proto.jar")
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("x/ProtocolVersion.class", make_class(["1.21-1.21.1", "26.1-26.1.2", "26.2", "26.3"]))
            z.writestr("x/Other.class", make_class(["26.4"]))  # not a version table: ignored
        k = lambda v: inventory.jar_knows_version(path, v)
        self.assertEqual([k(v) for v in ("1.21.1", "26.1.1", "26.2", "26.3", "26.4", "1.20")],
                         [True, True, True, True, False, False])
        self.assertIsNone(inventory.jar_knows_version(os.path.join(TMP, "nope.jar"), "26.3"))


class TestExpansions(WithWorld):
    def setUp(self):
        super().setUp()
        w = self.w
        self.ed = os.path.join(w.sdir, "plugins", "PlaceholderAPI", "expansions")
        os.makedirs(self.ed)
        for fn, cls in (("Expansion-player.jar", "PlayerExpansion"), ("Expansion-chunky.jar", "ChunkyPlaceholderExpansion"),
                        ("Expansion-Mystery.jar", "MysteryExpansion")):
            with zipfile.ZipFile(os.path.join(self.ed, fn), "w") as z:
                z.writestr(f"x/{cls}.class", b"\xca\xfe")
        with open(os.path.join(w.sdir, "logs", "latest.log"), "w") as f:
            f.write("[12:00:00] [Server thread/INFO]: [PlaceholderAPI] Successfully registered external expansion: player [2.0.8]\n"
                    "[12:00:00] [Server thread/ERROR]: [PlaceholderAPI] Failed to load expansion class ChunkyPlaceholderExpansion (Is a dependency missing?)\n"
                    "java.lang.NoClassDefFoundError: org/popcraft/chunky/ChunkyBukkit\n"
                    "Caused by: java.lang.ClassNotFoundException: org.popcraft.chunky.ChunkyBukkit\n"
                    "[12:00:05] [Server thread/INFO]: Done (5.0s)! For help, type \"help\"\n")
        newer = os.path.join(w.remote, "PAPI-Expansion-Player_R5xV754.jar")
        with zipfile.ZipFile(newer, "w") as z:
            z.writestr("x/PlayerExpansion.class", b"\xca\xfe\x00")
        cat = {"player": {"name": "Player", "version": "2.0.9", "url": "file://" + newer, "filename": os.path.basename(newer),
                          "plugin_page": "", "updated": 0, "notes": "", "author": "", "verified": True},
               "chunky": {"name": "Chunky", "version": "1.0.1", "url": "file:///nope", "filename": "x.jar",
                          "plugin_page": "", "updated": 0, "notes": "", "author": "", "verified": True}}
        self.saved[(sources, "ecloud_catalog")] = sources.ecloud_catalog
        sources.ecloud_catalog = lambda: cat

    def test_names_and_status(self):
        self.assertEqual(inventory.expansion_name("PAPI-Expansion-Essentials_EY69iDy.jar"), "essentials")
        self.assertEqual(inventory.expansion_name("ChunkyPlaceholderExpansion-1.0.1.jar"), "chunky")
        self.assertEqual(inventory.expansion_name("WorldGuard-Expansion-1.4.2.jar"), "worldguard")
        p = planner.plan(self.w.server)
        st = {e["file"]: e["status"] for e in p["expansions"]}
        self.assertEqual(st, {"Expansion-chunky.jar": "failed", "Expansion-Mystery.jar": "unknown", "Expansion-player.jar": "update"})
        chunky = next(e for e in p["expansions"] if e["name"] == "chunky")
        self.assertIn("ChunkyBukkit", chunky["error"])

    def test_update_remove_and_rollback(self):
        res, logs = self.apply({"expansions": ["Expansion-player.jar"], "expansion_removes": ["Expansion-chunky.jar"]}, 301)
        self.assertEqual(res["_status"], "done", logs)
        self.assertEqual(sorted(os.listdir(self.ed)), ["Expansion-Mystery.jar", "PAPI-Expansion-Player_R5xV754.jar"])
        park = os.path.join(self.w.sdir, "plugins", "PlaceholderAPI", "expansions-disabled")
        self.assertEqual(os.listdir(park), ["Expansion-chunky.jar"])
        logs = []
        jobs._rollback(302, self.w.server, {"job": 301}, logs.append)
        self.assertEqual(sorted(os.listdir(self.ed)), ["Expansion-Mystery.jar", "Expansion-chunky.jar", "Expansion-player.jar"], logs)
        self.assertEqual(os.listdir(park), [])

    def test_warns_when_the_hooked_plugin_updates(self):
        os.rename(os.path.join(self.ed, "Expansion-player.jar"), os.path.join(self.ed, "Expansion-A.jar"))
        p = planner.plan(self.w.server)
        self.assertTrue(any("Expansion-A.jar hooks into A" in x for x in p["warnings"]), p["warnings"])


class TestRehearsal(WithWorld):
    def setUp(self):
        super().setUp()
        w = self.w
        self.box = FakeWorld()
        self.box.server = {"server_id": "99999999-0000-0000-0000-000000000000", "server_name": "Sandbox",
                           "path": self.box.sdir, "executable": "paper.jar", "type": "minecraft-java", "server_port": 25570}
        with open(os.path.join(self.box.sdir, "old-world-file"), "w") as f:
            f.write("gone after the copy")
        with open(os.path.join(w.sdir, "server.properties"), "w") as f:
            f.write("server-port=25567\nquery.port=25567\nenable-rcon=true\nlevel-name=world\n")
        os.makedirs(os.path.join(w.sdir, "world", "region"))
        with open(os.path.join(w.sdir, "world", "region", "r.0.0.mca"), "wb") as f:
            f.write(b"\0" * 4096)
        os.makedirs(os.path.join(w.sdir, "plugins", "LuckPerms"))
        with open(os.path.join(w.sdir, "plugins", "LuckPerms", "config.yml"), "w") as f:
            f.write("storage-method: MariaDB\nmessaging-service: redis\n")
        os.makedirs(os.path.join(w.sdir, "plugins", "VentureChat"))
        with open(os.path.join(w.sdir, "plugins", "VentureChat", "config.yml"), "w") as f:
            f.write("# Logging chat to a mysql database\nmysql:\n  enabled: true\n  host: mariadb\n  database: VentureChat\n")
        make_jar(os.path.join(w.sdir, "plugins", "EssentialsDiscord.jar"), "EssentialsDiscord", "2.22.0")
        make_jar(os.path.join(w.sdir, "plugins", "EssentialsDiscordLink.jar"), "EssentialsDiscordLink", "2.22.0", ["EssentialsDiscord"])
        with open(os.path.join(w.sdir, "logs", "latest.log"), "w") as f:
            f.write("[12:00:00] [Server thread/INFO]: Done (5.0s)! For help, type \"help\"\n")
        servers = {SID: w.server, self.box.server["server_id"]: self.box.server}
        self.started = []

        def start(sid, log=print):
            self.started.append(sid)
            sd = servers[sid]["path"]
            with open(os.path.join(sd, "logs", "latest.log"), "w") as f:
                f.write("[12:00:00] [Server thread/ERROR]: [voicechat] Failed to run voice chat at UDP port 24454\n"
                        "[12:00:01] [Server thread/INFO]: Done (1.0s)! For help, type \"help\"\n")
        for mod, name, val in ((planner, "server_dir", lambda s: s["path"]), (crafty, "server", lambda sid: servers[sid]),
                               (crafty, "start", start), (crafty, "command", lambda *a, **k: None),
                               (jobs, "_watch_start", lambda sdir, t, log, timeout=None, tick=None: inventory.log_health(sdir))):
            self.saved.setdefault((mod, name), getattr(mod, name))
            setattr(mod, name, val)
        settings.update({"sandbox_server": self.box.server["server_id"]})

    def tearDown(self):
        settings.update({"sandbox_server": ""})
        super().tearDown()

    def test_copy_isolate_change_and_report(self):
        w, b = self.w, self.box.sdir
        logs = []
        res = rehearse.run(401, w.server, {"plugins": ["A-1.0.jar"]}, logs.append, jobs._apply, jobs.Progress, jobs._stop)
        self.assertEqual(res["_status"], "done", logs)
        self.assertEqual(self.started, [self.box.server["server_id"]])  # only the sandbox ever started
        self.assertFalse(os.path.exists(os.path.join(b, "old-world-file")))
        self.assertTrue(os.path.isfile(os.path.join(b, "world", "region", "r.0.0.mca")))
        self.assertTrue(os.path.isfile(os.path.join(b, "paper.jar")))  # the jar takes the sandbox's file name
        props = open(os.path.join(b, "server.properties")).read()
        self.assertIn("server-port=25570", props)
        self.assertIn("enable-rcon=false", props)
        lp = open(os.path.join(b, "plugins", "LuckPerms", "config.yml")).read()
        self.assertIn("storage-method: h2", lp)
        self.assertIn("messaging-service: none", lp)
        self.assertEqual(res["rehearsal"]["left_out"], ["EssentialsDiscord", "EssentialsDiscordLink"])
        self.assertIn("A-2.0.jar", os.listdir(os.path.join(b, "plugins")))           # the change ran on the copy
        self.assertEqual(w.jars(), ["A-1.0.jar", "B.jar", "C.jar", "EssentialsDiscord.jar", "EssentialsDiscordLink.jar"])  # the real one is untouched
        self.assertIn("enabled: false", open(os.path.join(b, "plugins", "VentureChat", "config.yml")).read())
        self.assertIn("enabled: true", open(os.path.join(w.sdir, "plugins", "VentureChat", "config.yml")).read())
        self.assertEqual(res["rehearsal"]["disconnected"], ["VentureChat"])
        self.assertEqual(len(res["noise"]), 1)       # the voice-chat port error doesn't count
        self.assertEqual(res["new_issues"], [])

    def test_refuses_an_external_database_unless_allowed(self):
        os.makedirs(os.path.join(self.w.sdir, "plugins", "CoreProtect"))
        with open(os.path.join(self.w.sdir, "plugins", "CoreProtect", "config.yml"), "w") as f:
            f.write("use-mysql: true\ndatabase-type: mysql\n")
        with self.assertRaises(RuntimeError) as e:
            rehearse.run(402, self.w.server, {"plugins": ["A-1.0.jar"]}, lambda m: None, jobs._apply, jobs.Progress, jobs._stop)
        self.assertIn("CoreProtect", str(e.exception))

    def test_no_sandbox_on_itself(self):
        settings.update({"sandbox_server": SID})
        with self.assertRaises(RuntimeError):
            rehearse.run(403, self.w.server, {}, lambda m: None, jobs._apply, jobs.Progress, jobs._stop)


class TestExternalDbDetection(unittest.TestCase):
    def test_cases(self):
        cases = {
            "blacklist:\n    logging:\n        database:\n            enable: false\n            dsn: jdbc:mysql://localhost:3306/minecraft\n": None,
            "mysql:\n  enabled: true\n  host: mariadb\n": "flag",
            "mysql:\n  enabled: false\n  host: mariadb\n": None,
            "use-mysql: true\nmysql-host: 127.0.0.1\n": "flag",
            "Database:\n  Type: SQLite\n  MySQL:\n    Host: mariadb\n": None,
            "Database:\n  Type: MySQL\n  MySQL:\n    Host: mariadb\n": "selector",
            "storage:\n  mysql:\n    address: db.example.net\n": "host",
        }
        for text, how in cases.items():
            got = rehearse._external_db(text)
            self.assertEqual(got and got["how"], how, text)


class TestRecheck(WithWorld):
    def test_flags_errors_that_show_up_later(self):
        w = self.w
        path = os.path.join(w.sdir, "logs", "latest.log")
        with open(path, "w") as f:
            f.write("[12:00:00] [ServerMain/INFO]: Loading Paper\n[12:00:05] [Server thread/INFO]: Done (5.0s)!\n")
        jid = store.job_create(SID, "Test", "apply", {})
        store.job_set(jid, status="done", result={"started": True, "issues": [], "new_issues": []})
        marker = jobs._log_marker(w.sdir)
        with open(path, "a") as f:
            f.write("[12:09:00] [Server thread/ERROR]: [SomePlugin] Task #12 generated an exception\n")
        jobs.recheck(jid, w.server, marker)
        j = store.job(jid)
        self.assertEqual(j["status"], "done_with_errors")
        self.assertEqual(len(j["result"]["recheck"]["new_issues"]), 1)

    def test_skips_after_another_start(self):
        w = self.w
        path = os.path.join(w.sdir, "logs", "latest.log")
        with open(path, "w") as f:
            f.write("first start\n")
        jid = store.job_create(SID, "Test", "apply", {})
        store.job_set(jid, status="done", result={"started": True, "issues": []})
        marker = jobs._log_marker(w.sdir)
        with open(path, "w") as f:
            f.write("second start\n[12:00:00] [Server thread/ERROR]: something\n")
        jobs.recheck(jid, w.server, marker)
        self.assertEqual(store.job(jid)["status"], "done")
        self.assertIn("skipped", store.job(jid)["log"])


class TestNewSettings(unittest.TestCase):
    def test_validate(self):
        with self.assertRaises(ValueError):
            settings.update({"recheck_minutes": -1})
        with self.assertRaises(ValueError):
            settings.update({"sandbox_server": "../etc"})
        s = settings.update({"recheck_minutes": 15, "pin_update_url": True})
        self.assertEqual((s["recheck_minutes"], s["pin_update_url"]), (15, True))
        settings.update({"recheck_minutes": 10, "pin_update_url": False})


class TestWhoAndAccepted(WithWorld):
    def test_job_records_who_asked(self):
        jobs.set_user("alice")
        saved = jobs._q
        jobs._q = __import__("queue").Queue()  # don't let the real worker pick it up
        try:
            jid = jobs.submit(self.w.server, "backup", {"action": "backup"})
        finally:
            jobs._q = saved
            jobs.set_user(None)
        self.assertEqual(store.job(jid)["user"], "alice")
        self.assertEqual(store.jobs(SID, limit=1)[0]["user"], "alice")
        store.job_set(jid, status="done")

    def test_accepted_errors_dont_count(self):
        w = self.w

        def start(sid, log=print):
            with open(os.path.join(w.sdir, "logs", "latest.log"), "w") as f:
                f.write("[12:00:00] [Server thread/ERROR]: [Essentials] You are running an unsupported server version!\n"
                        "[12:00:01] [Server thread/INFO]: Done (1.0s)! For help, type help\n")
        for mod, name, val in ((crafty, "start", start),
                               (jobs, "_watch_start", lambda sdir, t, log, timeout=None, tick=None: inventory.log_health(sdir))):
            self.saved.setdefault((mod, name), getattr(mod, name))
            setattr(mod, name, val)
        res = jobs._start_and_check(SID, w.sdir, lambda m: None, known=set())
        self.assertEqual(res["_status"], "done_with_errors")
        key = res["new_issues"][0]["key"]
        store.accept("*", key, "Essentials unsupported version", "test")
        try:
            res = jobs._start_and_check(SID, w.sdir, lambda m: None, known=set())
            self.assertEqual(res["_status"], "done")
            self.assertEqual(len(res["accepted"]), 1)
        finally:
            store.unaccept("*", key)


class TestRehearsalGate(unittest.TestCase):
    def test_passed_rehearsal(self):
        sid = "gate-0000-0000"
        self.assertIsNone(jobs.passed_rehearsal(sid, "26.2"))
        jid = store.job_create(sid, "G", "rehearse", {"target": "26.2"})
        store.job_set(jid, status="done_with_errors", finished=time.time())
        self.assertIsNone(jobs.passed_rehearsal(sid, "26.2"))
        jid = store.job_create(sid, "G", "rehearse", {"target": "26.2"})
        store.job_set(jid, status="done", finished=time.time())
        self.assertEqual(jobs.passed_rehearsal(sid, "26.2")["id"], jid)
        self.assertIsNone(jobs.passed_rehearsal(sid, "26.3"))


class TestSpark(WithWorld):
    def test_measure_and_compare(self):
        w = self.w
        path = os.path.join(w.sdir, "logs", "latest.log")
        with open(path, "w") as f:
            f.write("old line\n")

        def command(sid, text):
            with open(path, "a") as f:
                f.write("[06:36:15] [Paper Async Task Handler Thread - 0/INFO]: [⚡] TPS from last 5s, 10s, 1m, 5m, 15m:\n"
                        "[06:36:15] [Paper Async Task Handler Thread - 0/INFO]: [⚡]  20.0, *20.0, *19.9, *20.0, 20.0\n"
                        "[06:36:15] [Paper Async Task Handler Thread - 0/INFO]: [⚡] Tick durations (min/med/95%ile/max ms) from last 10s, 1m:\n"
                        "[06:36:15] [Paper Async Task Handler Thread - 0/INFO]: [⚡]  0.1/0.1/0.1/49.8;  0.1/2.5/8.0/49.8\n")
        self.saved.setdefault((crafty, "command"), crafty.command)
        crafty.command = command
        r = jobs.measure(SID, w.sdir, wait=3)
        self.assertEqual((r["tps_1m"], r["mspt_med_1m"], r["mspt_95_1m"]), (19.9, 2.5, 8.0))
        self.assertIsNone(jobs.perf_regressed(r, dict(r, mspt_95_1m=12.0)))
        self.assertIn("tick", jobs.perf_regressed(r, dict(r, mspt_95_1m=30.0)))
        self.assertIn("TPS", jobs.perf_regressed(r, dict(r, tps_1m=15.0)))


class TestBackupChecks(unittest.TestCase):
    def test_verify_zip(self):
        good = os.path.join(TMP, "good.zip")
        with zipfile.ZipFile(good, "w") as z:
            z.writestr("world/level.dat", b"x" * 1000)
            for i in range(40):
                z.writestr(f"world/region/r.{i}.mca", os.urandom(200))
        self.assertIn("1 level.dat", crafty.verify_zip(good))
        bad = os.path.join(TMP, "bad.zip")
        data = bytearray(open(good, "rb").read())
        i = data.find(b"x" * 100)
        data[i:i + 10] = b"y" * 10  # damage level.dat's content (stored uncompressed): CRC fails
        open(bad, "wb").write(bytes(data))
        with self.assertRaises(crafty.CraftyError):
            crafty.verify_zip(bad)

    def test_refuses_when_the_disk_is_full(self):
        loc = os.path.join(TMP, "bk", "b1")
        os.makedirs(loc, exist_ok=True)
        conf = {"backup_id": "b1", "backup_name": "Craftsmith", "backup_location": os.path.join(TMP, "bk"), "backup_type": "zip_vault"}
        saved = {n: getattr(crafty, n) for n in ("pick_backup", "backup_files", "_expected_size", "backup_status", "action")}
        saved_du = crafty.shutil.disk_usage
        crafty.pick_backup = lambda sid, log=print, create=True: conf
        crafty.backup_files = lambda sid, bid: []
        crafty._expected_size = lambda sid, c, before: 10 * 2**30
        crafty.backup_status = lambda sid, bid: {}
        crafty.action = lambda *a: (_ for _ in ()).throw(AssertionError("must not start a backup"))
        crafty.shutil.disk_usage = lambda p: type("U", (), {"free": 2 * 2**30})()
        try:
            with self.assertRaises(crafty.CraftyError) as e:
                crafty.run_backup("x", lambda m: None)
            self.assertIn("not enough room", str(e.exception))
        finally:
            for n, v in saved.items():
                setattr(crafty, n, v)
            crafty.shutil.disk_usage = saved_du


class TestForwarding(unittest.TestCase):
    def _server(self, root, name, props, paper=None, spigot=""):
        d = os.path.join(root, name)
        os.makedirs(os.path.join(d, "config"))
        with open(os.path.join(d, "server.properties"), "w") as f:
            f.write(props)
        if paper is not None:
            with open(os.path.join(d, "config", "paper-global.yml"), "w") as f:
                f.write(paper)
        with open(os.path.join(d, "spigot.yml"), "w") as f:
            f.write(spigot)
        return d

    def test_rules(self):
        root = tempfile.mkdtemp(dir=TMP)
        proxy = os.path.join(root, "proxy")
        os.makedirs(proxy)
        with open(os.path.join(proxy, "velocity.toml"), "w") as f:
            f.write('online-mode = true\nplayer-info-forwarding-mode = "modern"\nforwarding-secret-file = "forwarding.secret"\n'
                    '[servers]\n\tlobby = "host:25566"\n\ttry = ["lobby"]\n[advanced]\n')
        with open(os.path.join(proxy, "forwarding.secret"), "w") as f:
            f.write("abcdefghijkl")
        good = self._server(root, "good", "online-mode=false\nserver-port=25566\n",
                            "proxies:\n  velocity:\n    enabled: true\n    online-mode: false\n    secret: 'abcdefghijkl'\n")
        open_ = self._server(root, "open", "online-mode=false\nserver-port=25599\n", "proxies:\n  velocity:\n    enabled: false\n")
        wrong = self._server(root, "wrong", "online-mode=false\nserver-port=25567\n",
                             "proxies:\n  velocity:\n    enabled: true\n    online-mode: true\n    secret: 'nope'\n")
        servers = [{"server_id": n, "server_name": n, "path": d, "executable": "x.jar"} for n, d in
                   (("proxy", proxy), ("good", good), ("open", open_), ("wrong", wrong))]
        saved = (planner.list_servers, planner.overview, planner.server_dir)
        planner.list_servers = lambda: servers
        planner.overview = lambda s: {"kind": "velocity" if s["server_id"] == "proxy" else "paper"}
        planner.server_dir = lambda s: s["path"]
        try:
            out = {x["name"]: x for x in checks.forwarding()}
        finally:
            planner.list_servers, planner.overview, planner.server_dir = saved
        lv = lambda n: [c["level"] for c in out[n]["checks"]]
        self.assertIn("warn", lv("proxy"))                 # 12-character secret
        self.assertNotIn("bad", lv("good"))
        self.assertIn("warn", lv("good"))                  # velocity online-mode false vs proxy true
        self.assertIn("bad", lv("open"))                   # offline, no forwarding
        self.assertTrue(any("doesn't match" in c["text"] for c in out["wrong"]["checks"]))

    def test_compare_masks_secrets(self):
        root = tempfile.mkdtemp(dir=TMP)
        dirs = []
        for n, pw, srv in (("a", "one", "lobby"), ("b", "two", "survival")):
            d = os.path.join(root, n, "plugins", "X")
            os.makedirs(d)
            with open(os.path.join(d, "config.yml"), "w") as f:
                f.write(f"server: {srv}\ndata:\n  password: {pw}\n  pool: 10\n")
            dirs.append((n, n, os.path.join(root, n)))
        r = checks.compare("X", dirs)
        keys = {d["key"]: d for d in r["diffs"]}
        self.assertEqual(set(keys), {"server", "data.password"})
        self.assertEqual(keys["data.password"]["values"], {"a": "•••", "b": "•••"})
        with self.assertRaises(ValueError):
            checks.compare("../etc", dirs)




class TestTurnedOff(unittest.TestCase):
    """A plugin that switches itself off during startup without an ERROR line is still reported."""
    LOG = """[07:53:34] [Server thread/INFO]: [CoreProtect] Loading server plugin CoreProtect v24.1
[07:53:48] [Server thread/INFO]: [CoreProtect] Enabling CoreProtect v24.1
[07:53:48] [Server thread/INFO]: [CoreProtect] Minecraft 26.3 is not supported.
[07:53:48] [Server thread/INFO]: [CoreProtect] CoreProtect Community Edition was unable to start.
[07:53:48] [Server thread/INFO]: [CoreProtect] Disabling CoreProtect v24.1
[07:53:48] [Server thread/INFO]: [CoreProtect] Success! Disabled CoreProtect v24.1
[07:53:53] [Server thread/INFO]: [Other] Enabling Other v1.0
[07:53:53] [Server thread/ERROR]: Error occurred while enabling Broken v2 (Is it up to date?)
[07:53:53] [Server thread/INFO]: [Broken] Disabling Broken v2
[07:54:00] [Server thread/INFO]: Done (25.0s)! For help, type "help"
[08:10:00] [Server thread/INFO]: Stopping server
[08:10:00] [Server thread/INFO]: [Other] Disabling Other v1.0
"""

    def test_reports_self_disabled_plugin_with_reason(self):
        r = inventory.log_health(None, lines=self.LOG.splitlines())
        off = [i for i in r["issues"] if i["kind"] == "turned_off"]
        self.assertEqual([i["subject"] for i in off], ["CoreProtect"])  # not Broken (already reported), not Other (shutdown)
        self.assertEqual(off[0]["cause"], "Minecraft 26.3 is not supported. CoreProtect Community Edition was unable to start.")
        self.assertEqual(off[0]["key"], "turned_off|coreprotect")

    def test_not_while_starting_or_after_a_failed_start(self):
        lines = self.LOG.splitlines()
        cut = next(n for n, l in enumerate(lines) if "Done (" in l)
        r = inventory.log_health(None, lines=lines[:cut])
        self.assertFalse([i for i in r["issues"] if i["kind"] == "turned_off"])



class TestPluginLog(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=TMP)
        os.makedirs(os.path.join(self.dir, "logs"))
        with open(os.path.join(self.dir, "logs", "latest.log"), "w") as f:
            f.write(TestTurnedOff.LOG + """[07:53:03] [ServerMain/INFO]: [PluginInitializerManager] Bukkit plugins (3):
 - CoreProtect (24.1), Other (1.0), Broken (2)
[09:00:00] [Server thread/ERROR]: Could not pass event to Other
java.lang.NullPointerException: boom
	at net.coreprotect.api.Lookup.run(Lookup.java:10)
[09:00:01] [Server thread/INFO]: [CoreProtectX] something else entirely
""")
        import gzip as gz
        with gz.open(os.path.join(self.dir, "logs", "2026-12-01-1.log.gz"), "wt") as f:
            f.write("[06:00:00] [Server thread/INFO]: [CoreProtect] Enabling CoreProtect v24.0\n")
        os.utime(os.path.join(self.dir, "logs", "2026-12-01-1.log.gz"), (1, 1))

    def test_entries_for_one_plugin(self):
        desc = {"name": "CoreProtect", "main": "net.coreprotect.CoreProtect"}
        r = inventory.plugin_log(self.dir, desc, "CoreProtect-CE-24.1.jar")
        firsts = [e["lines"][0] for e in r["files"][-1]["entries"]]
        self.assertTrue(any("not supported" in l for l in firsts))
        self.assertTrue(any("Could not pass event" in l for l in firsts))  # via its package in the stack trace
        trace = next(e for e in r["files"][-1]["entries"] if "Could not pass" in e["lines"][0])
        self.assertEqual(trace["level"], "ERROR")
        self.assertEqual(len(trace["lines"]), 3)
        self.assertFalse(any("PluginInitializerManager" in l or "CoreProtectX" in l for l in firsts))
        self.assertEqual([f["name"] for f in r["files"]], ["latest.log"])

    def test_older_logs_and_limit(self):
        desc = {"name": "CoreProtect", "main": "net.coreprotect.CoreProtect"}
        r = inventory.plugin_log(self.dir, desc, None, logs=5)
        self.assertEqual([f["name"] for f in r["files"]], ["2026-12-01-1.log.gz", "latest.log"])
        r = inventory.plugin_log(self.dir, desc, None, logs=5, limit=2)
        self.assertTrue(r["cut"])
        self.assertEqual(r["total"], 2)
        self.assertEqual(r["files"][0]["entries"], [])  # the oldest went first


class TestPreReleaseOnly(unittest.TestCase):
    """A project that only ever publishes betas/snapshots is offered rather than nothing."""

    def _mr(self, vtype):
        return {"id": "v1", "project_id": "P", "version_number": "0.11.1", "version_type": vtype,
                "loaders": ["paper"], "game_versions": ["26.2"], "date_published": "2026-08-15",
                "files": [{"primary": True, "url": "https://x/a.jar", "filename": "a.jar", "hashes": {"sha1": "0"}}],
                "dependencies": []}

    def setUp(self):
        self.saved = net.get_json, sources.config.ALLOW_PRERELEASE
        sources.config.ALLOW_PRERELEASE = False

    def tearDown(self):
        net.get_json, sources.config.ALLOW_PRERELEASE = self.saved

    def test_modrinth_betas_only(self):
        net.get_json = lambda url, ttl=None, h=None: [self._mr("beta")]
        vs = sources.versions("modrinth", "coreprotect-additions", "paper", "26.3")
        self.assertEqual([v["version"] for v in vs], ["0.11.1"])
        self.assertEqual(vs[0]["channel"], "beta")
        self.assertFalse(vs[0]["mc_ok"])

    def test_modrinth_release_hides_betas(self):
        rel = dict(self._mr("release"), id="v0", version_number="0.10")
        net.get_json = lambda url, ttl=None, h=None: [self._mr("beta"), rel]
        self.assertEqual([v["version"] for v in sources.versions("modrinth", "x", "paper", "26.2")], ["0.10"])

    def test_github_prereleases_only(self):
        rels = [{"tag_name": "v2-beta", "prerelease": True, "assets": [{"name": "p.jar", "browser_download_url": "https://x/p.jar"}]}]
        net.get_json = lambda url, ttl=None, h=None: rels
        vs = sources.versions("github", "o/r", "paper", "26.2")
        self.assertEqual([(v["version"], v["channel"]) for v in vs], [("v2-beta", "beta")])
        self.assertEqual([v["version"] for v in sources.github_versions("o/r@beta")], ["v2-beta"])
        self.assertEqual(sources.github_versions("o/r"), [])


class TestHandlerNames(unittest.TestCase):
    def test_no_local_shadows_a_module(self):
        """A local variable named like an imported module makes every use of that module in the same
        function fail (UnboundLocalError). It happened twice in the request dispatcher (files, checks)."""
        import ast
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "server.py")).read()
        tree = ast.parse(src)
        modules = {a.asname or a.name for n in tree.body if isinstance(n, ast.Import) for a in n.names}
        bad = []
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for n in ast.walk(fn):
                    if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id in modules:
                        bad.append(f"{fn.name}: {n.id} (line {n.lineno})")
        self.assertEqual(bad, [])

    def test_new_routes_through_the_dispatcher(self):
        h = server.H.__new__(server.H)
        sent = []
        h._send = lambda code, body, ctype=None: sent.append((code, body))
        saved = (checks.forwarding, checks.bedrock)
        checks.forwarding, checks.bedrock = (lambda: []), (lambda: [])
        try:
            h._dispatch("GET", "/api/checks/forwarding", {})
            h._dispatch("GET", "/api/bedrock", {})
            h._body = lambda: {"scope": "*", "key": "error|x", "subject": "x"}
            h._dispatch("POST", "/api/accepted", {})
            h._body = lambda: {"scope": "*", "key": "error|x", "remove": True}
            h._dispatch("POST", "/api/accepted", {})
        finally:
            checks.forwarding, checks.bedrock = saved
        self.assertEqual([c for c, _ in sent], [200, 200, 200, 200])
        self.assertEqual(sent[-1][1]["accepted"], [])


class TestAmp(unittest.TestCase):
    """The AMP backend against a fake AMP API (amp._post) and a fake instances folder."""

    def setUp(self):
        self.root = tempfile.mkdtemp(dir=TMP)
        idir = os.path.join(self.root, "MCSurv01")
        os.makedirs(os.path.join(idir, "Minecraft"))
        os.makedirs(os.path.join(idir, "Backups"))
        with open(os.path.join(idir, "MinecraftModule.kvp"), "w") as f:
            f.write("Minecraft.ServerPath=./Minecraft/\nMinecraft.ServerType=Paper_Spigot\nMinecraft.ServerJAR=paper.jar\n"
                    "Minecraft.PortNumber=25567\n")
        with open(os.path.join(idir, "AMPConfig.conf"), "w") as f:
            f.write("AMP.AppStartupMode=DoNothing\n")
        self.saved = {k: getattr(config, k) for k in ("AMP_URL", "AMP_USERNAME", "AMP_PASSWORD", "AMP_INSTANCES", "BACKUP_TIMEOUT")}
        config.AMP_URL, config.AMP_USERNAME, config.AMP_PASSWORD, config.AMP_INSTANCES = "http://amp", "cs", "pw", self.root
        self.saved_post, self.saved_sleep = amp._post, amp.time.sleep
        amp._sessions.clear()
        amp.time.sleep = lambda s: None
        self.calls, self.logins, self.state, self.backups, self.expire_once = [], 0, 20, [], False

        def post(iid, method, body):
            self.calls.append((iid, method, body))
            if method == "Core/Login":
                self.logins += 1
                return {"success": True, "sessionID": f"s{self.logins}"}
            if self.expire_once:
                self.expire_once = False
                return {"Title": "Unauthorized Access", "Message": "session expired", "StackTrace": ""}
            if method == "ADSModule/GetInstances":
                return [{"AvailableInstances": [
                    {"InstanceID": "ads", "InstanceName": "ADS01", "Module": "ADS", "Running": True},
                    {"InstanceID": "i1", "InstanceName": "MCSurv01", "FriendlyName": "Survival", "Module": "Minecraft", "Running": True}]}]
            if method == "Core/GetStatus":
                return {"State": self.state, "Uptime": "1:02:00:00", "Metrics": {"Active Users": {"RawValue": 3}}}
            if method == "LocalFileBackupPlugin/GetBackups":
                return list(self.backups)
            if method == "LocalFileBackupPlugin/TakeBackup":
                self.backups.insert(0, {"Id": "bk2", "Name": "Craftsmith", "Timestamp": "2026-12-05T11:00:00.1234567Z", "TotalSizeBytes": 2048})
                return {"Status": True}
            if method == "Core/GetUpdates":
                return {"Tasks": []}
            return {"Status": True}
        amp._post = post

    def tearDown(self):
        amp._post, amp.time.sleep = self.saved_post, self.saved_sleep
        for k, v in self.saved.items():
            setattr(config, k, v)
        amp._sessions.clear()

    def test_servers_read_from_amp_and_kvp(self):
        s = amp.servers()
        self.assertEqual(len(s), 1)  # the ADS itself isn't a server
        s = s[0]
        self.assertEqual((s["server_id"], s["server_name"], s["executable"], s["type"], s["server_port"], s["auto_start"]),
                         ("i1", "Survival", "paper.jar", "minecraft-java", 25567, False))
        self.assertEqual(s["path"], os.path.join(self.root, "MCSurv01", "Minecraft"))

    def test_status_players_and_stopped_states(self):
        st = amp.stats("i1")
        self.assertTrue(st["running"])
        self.assertEqual(st["online"], 3)
        self.assertTrue(st["started"])
        for state in (0, 50, 100):  # stopped, sleeping, failed
            self.state = state
            self.assertFalse(amp.is_running("i1"))
            self.assertEqual(amp.players("i1"), 0)

    def test_logs_in_again_when_the_session_expires(self):
        amp.command("i1", "say hi")
        self.expire_once = True
        amp.command("i1", "say again")
        sent = [b["message"] for _, m, b in self.calls if m == "Core/SendConsoleMessage"]
        self.assertEqual(sent, ["say hi", "say again", "say again"])  # refused once, sent again after logging in
        self.assertEqual(self.logins, 2)

    def test_update_url_sets_amps_version(self):
        r = amp.set_update_url("i1", "https://fill-data.papermc.io/v1/objects/abc/paper-26.3-273.jar")
        self.assertEqual(r, {"node": "MinecraftModule.Minecraft.SpecificPaperVersion", "value": "26.3"})
        with self.assertRaises(crafty.CraftyError):
            amp.set_update_url("i1", "https://example.com/server.jar")

    def test_backup_and_restore(self):
        self.backups = [{"Id": "bk1", "Name": "Nightly", "Timestamp": "2026-12-04T03:00:00.5Z", "TotalSizeBytes": 1024}]
        bid, label = amp.run_backup("i1", lambda m: None)
        self.assertEqual(bid, "amp")
        self.assertTrue(label.endswith("~ bk2"))
        files = amp.backup_files("i1", "amp")
        self.assertEqual(files[0], label)  # newest first
        self.assertRegex(label, r"^2026-12-0[45]_\d\d-00-00 Craftsmith ~ bk2$")
        amp.restore_backup("i1", "amp", files[1])
        self.assertIn(("i1", "LocalFileBackupPlugin/RestoreBackup"), [(i, m) for i, m, _ in self.calls])
        body = [b for _, m, b in self.calls if m == "LocalFileBackupPlugin/RestoreBackup"][0]
        self.assertEqual(body["BackupId"], "bk1")

    def test_backup_file_is_found_by_amps_naming(self):
        os.makedirs(os.path.join(self.root, "MCSurv01", "Backups"), exist_ok=True)
        z = os.path.join(self.root, "MCSurv01", "Backups", "20261205-221910-1a2b3c4d5e6f40718293a4b5c6d7e8f9.zip")
        open(z, "wb").close()
        amp.servers()
        self.assertEqual(amp._backup_zip("i1", {"Id": "1a2b3c4d-5e6f-4071-8293-a4b5c6d7e8f9"}), z)
        self.assertIsNone(amp._backup_zip("i1", {"Id": "00000000-0000-0000-0000-000000000000"}))

    def test_start_reports_a_server_waiting_for_input(self):
        self.state = 80
        with self.assertRaisesRegex(crafty.CraftyError, "EULA"):
            amp.start("i1", lambda m: None)
        self.state = 20
        amp.start("i1", lambda m: None)
        self.assertEqual([m for _, m, _ in self.calls].count("Core/Start"), 2)


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
