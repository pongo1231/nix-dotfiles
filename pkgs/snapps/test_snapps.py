#!/usr/bin/env python3
"""Unit/regression tests for snapps; intentionally rootless and destructive-free."""

import errno
import importlib.util
import io
import json
import os
import signal
import stat
import struct
import tempfile
import types
import unittest
from unittest import mock


def _load_snapps():
    path = os.environ.get("SNAPPS_PY")
    if not path:
        path = os.path.join(os.path.dirname(__file__), "snapps.py")
    spec = importlib.util.spec_from_file_location("snapps_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


snapps = _load_snapps()


class Snapshot:
    def __init__(self, snapshot_id, generation):
        self.id = snapshot_id
        self.root = f"/snap/{snapshot_id}/snapshot"
        self.gen = generation


class ParserTests(unittest.TestCase):
    def test_relative_rejects_traversal_and_reference_names(self):
        self.assertEqual(snapps._relative("./snapshot/a/b", "snapshot"), "a/b")
        self.assertIsNone(snapps._relative("./snapshot/../a", "snapshot"))
        self.assertIsNone(snapps._relative("./snapshot/.snappers-ref", "snapshot"))
        self.assertIsNone(snapps._relative("./snapshot/.snappers-ref-abc", "snapshot"))

    def test_unescape(self):
        self.assertEqual(snapps._unescape(b"foo\\ bar"), b"foo bar")
        self.assertEqual(snapps._unescape(b"foo\\\\bar"), b"foo\\bar")

    def test_snapshot_path_validation(self):
        self.assertEqual(snapps.snapshot_relative_path("/a//b/."), "/a/b")
        for bad in ("relative", "/", "/..", "/a/../b"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    snapps.snapshot_relative_path(bad)

    def test_snapshot_names_are_ascii_only(self):
        names = ["2", "10", "\u00b2"]
        self.assertEqual(
            sorted(names, key=snapps.snapshot_sort_key), ["2", "10", "\u00b2"]
        )
        self.assertFalse(snapps._is_snapshot_name("\u00b2"))
        self.assertTrue(snapps._is_snapshot_name("10"))

    def test_ref_path_is_unique_per_snapshot_dir(self):
        with mock.patch.object(snapps, "mount_point_of", return_value="/"):
            home = snapps.ref_path("/home/.snapshots")
            var = snapps.ref_path("/var/lib/.snapshots")
            self.assertEqual(home, snapps.ref_path("/home/.snapshots"))
        self.assertNotEqual(home, var)
        self.assertTrue(os.path.basename(home).startswith(snapps.REF_PREFIX))
        self.assertNotEqual(home, "/.snappers-ref")

    def test_resolves_inside_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(snapps.resolves_inside(os.path.join(tmp, "a"), tmp))
            self.assertTrue(snapps.resolves_inside("/anything", "/"))

    def test_cli_rejects_conflicting_modes_and_negative_jobs(self):
        for argv in (
            ["--fast", "--extent-refs", "/tmp"],
            ["--jobs", "-1", "/tmp"],
        ):
            with self.subTest(argv=argv):
                with mock.patch.object(snapps, "_check_euid", return_value=None):
                    with self.assertRaises(SystemExit):
                        snapps.view_main(argv)


class SignalAndChildTests(unittest.TestCase):
    def test_signal_handler_only_raises(self):
        with self.assertRaises(snapps.SnappsInterrupt) as ctx:
            snapps._raise_signal(signal.SIGTERM, None)
        self.assertEqual(ctx.exception.signum, signal.SIGTERM)

    def test_signal_guard_installs_and_restores(self):
        old = signal.getsignal(signal.SIGTERM)
        with snapps._SignalGuard():
            self.assertIs(signal.getsignal(signal.SIGTERM), snapps._raise_signal)
        self.assertEqual(signal.getsignal(signal.SIGTERM), old)

    def test_terminate_children_kills_and_waits(self):
        class Child:
            def __init__(self):
                self.killed = False
                self.waited = False

            def poll(self):
                return None

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                self.waited = True
                return 0

        child = Child()
        snapps._terminate_children([child])
        self.assertTrue(child.killed)
        self.assertTrue(child.waited)

    def test_diff_paths_cleans_up_send_when_receive_fails(self):
        class Proc:
            def __init__(self):
                self.killed = False
                self.waited = False
                self.stdout = mock.Mock()

            def poll(self):
                return None

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                self.waited = True
                return 0

        send = Proc()
        with mock.patch.object(
            snapps.subprocess,
            "Popen",
            side_effect=[send, OSError(errno.EACCES, "no receive")],
        ):
            with self.assertRaises(snapps.SnappsError):
                snapps.diff_paths("/ref", "/root", "snapshot")
        self.assertTrue(send.killed)
        self.assertTrue(send.waited)
        self.assertFalse(snapps._active_children)


class ExtentIoctlTests(unittest.TestCase):
    def setUp(self):
        snapps._ref_cache.clear()

    def tearDown(self):
        snapps._ref_cache.clear()

    def test_iter_search_pages_when_buffer_returns_fewer_than_count(self):
        def fake_ioctl(fd, request, buffer, mutate):
            self.assertEqual(request, snapps._BTRFS_IOC_TREE_SEARCH_V2)
            key = list(struct.unpack_from(snapps._BTRFS_SEARCH_KEY_FMT, buffer, 0))
            cursor = key[3]
            pages = {
                0: [(1, 0, 7, b"first")],
                1: [(1, 1, 7, b"second")],
            }
            items = pages.get(cursor, [])
            key[9] = len(items)
            struct.pack_into(snapps._BTRFS_SEARCH_KEY_FMT, buffer, 0, *key)
            offset = snapps._BTRFS_SEARCH_KEY_SIZE + 8
            for objectid, item_offset, item_type, item in items:
                struct.pack_into(
                    snapps._BTRFS_SEARCH_HDR_FMT,
                    buffer,
                    offset,
                    0,
                    objectid,
                    item_offset,
                    item_type,
                    len(item),
                )
                offset += snapps._BTRFS_SEARCH_HDR_SIZE
                buffer[offset : offset + len(item)] = item
                offset += len(item)
            return 0

        with mock.patch.object(snapps.fcntl, "ioctl", side_effect=fake_ioctl):
            got = list(
                snapps._iter_search(
                    3, 0, 1, 1, 7, 7, count=2, buf_size=4096
                )
            )
        self.assertEqual(
            got,
            [
                (1, 0, 7, b"first"),
                (1, 1, 7, b"second"),
            ],
        )

    def test_iter_search_rejects_truncated_result(self):
        def fake_ioctl(fd, request, buffer, mutate):
            key = list(struct.unpack_from(snapps._BTRFS_SEARCH_KEY_FMT, buffer, 0))
            key[9] = 1
            struct.pack_into(snapps._BTRFS_SEARCH_KEY_FMT, buffer, 0, *key)
            struct.pack_into(
                snapps._BTRFS_SEARCH_HDR_FMT,
                buffer,
                snapps._BTRFS_SEARCH_KEY_SIZE + 8,
                0,
                1,
                0,
                7,
                1 << 20,
            )
            return 0

        with mock.patch.object(snapps.fcntl, "ioctl", side_effect=fake_ioctl):
            with self.assertRaises(snapps.SnappsError):
                list(snapps._iter_search(3, 0, 1, 1, 7, 7))

    def test_iter_search_pages_mixed_types_in_key_order(self):
        items = [
            (1, 0, 1, b"inode"),
            (1, 0, 2, b"xattr"),
            (1, 1, 2, b"xattr2"),
            (2, 0, 1, b"inode2"),
        ]
        ordered = sorted(
            items, key=lambda item: (item[0], item[2], item[1])
        )

        def fake_ioctl(fd, request, buffer, mutate):
            key = list(struct.unpack_from(snapps._BTRFS_SEARCH_KEY_FMT, buffer, 0))
            min_obj, max_obj = key[1], key[2]
            min_off, max_off = key[3], key[4]
            min_type, max_type = key[7], key[8]
            candidates = [
                item
                for item in ordered
                if (min_obj, min_type, min_off)
                <= (item[0], item[2], item[1])
                <= (max_obj, max_type, max_off)
            ]
            page = candidates[:1]
            key[9] = len(page)
            struct.pack_into(snapps._BTRFS_SEARCH_KEY_FMT, buffer, 0, *key)
            offset = snapps._BTRFS_SEARCH_KEY_SIZE + 8
            for objectid, item_offset, item_type, data in page:
                struct.pack_into(
                    snapps._BTRFS_SEARCH_HDR_FMT,
                    buffer,
                    offset,
                    0,
                    objectid,
                    item_offset,
                    item_type,
                    len(data),
                )
                offset += snapps._BTRFS_SEARCH_HDR_SIZE
                buffer[offset : offset + len(data)] = data
                offset += len(data)
            return 0

        with mock.patch.object(snapps.fcntl, "ioctl", side_effect=fake_ioctl):
            got = list(snapps._iter_search(1, 0, 1, 2, 1, 2, count=2))
        self.assertEqual(
            got,
            [(obj, off, typ, data) for obj, off, typ, data in ordered],
        )

    def test_extent_refs_scans_only_extent_items(self):
        def fake_search(*args, **kwargs):
            yield (10, 0, snapps._BTRFS_EXTENT_ITEM_KEY, struct.pack("<QQQ", 1, 0, 0))

        with mock.patch.object(
            snapps, "_iter_search", side_effect=fake_search
        ) as search:
            self.assertEqual(snapps._extent_refs(99, [10]), {10: 1})
        args = search.call_args.args
        self.assertEqual(args[4], snapps._BTRFS_EXTENT_ITEM_KEY)
        self.assertEqual(args[5], snapps._BTRFS_EXTENT_ITEM_KEY)

    def test_extent_refs_cache_clear_does_not_lose_requested_values(self):
        snapps._ref_cache[10] = 5

        def fake_search(*args, **kwargs):
            yield (10, 0, snapps._BTRFS_EXTENT_ITEM_KEY, struct.pack("<QQQ", 1, 0, 0))
            yield (20, 0, snapps._BTRFS_EXTENT_ITEM_KEY, struct.pack("<QQQ", 2, 0, 0))

        with mock.patch.object(snapps, "_REF_CACHE_LIMIT", 0):
            with mock.patch.object(snapps, "_iter_search", side_effect=fake_search):
                refs = snapps._extent_refs(99, [10, 20])
        self.assertEqual(refs, {10: 1, 20: 2})

    def test_extent_refs_reuses_cached_values(self):
        snapps._ref_cache[10] = 1

        def fail_search(*args, **kwargs):
            raise AssertionError("cache hit should not scan")

        with mock.patch.object(snapps, "_iter_search", side_effect=fail_search):
            self.assertEqual(snapps._extent_refs(99, [10]), {10: 1})

    def test_inode_data_reads_64bit_generation_and_extents(self):
        inode_item = struct.pack("<Q", 0x100000001)
        extent_item = struct.pack(
            "<QQBBHBQQQQ",
            0,
            4096,
            0,
            0,
            0,
            1,
            100,
            2000,
            0,
            4096,
        )
        with mock.patch.object(
            snapps,
            "_iter_search",
            return_value=iter(
                [
                    (7, 0, snapps._BTRFS_INODE_ITEM_KEY, inode_item),
                    (7, 8192, snapps._BTRFS_EXTENT_DATA_KEY, extent_item),
                ]
            ),
        ):
            generation, extents = snapps._inode_data(1, 7)
        self.assertEqual(generation, 0x100000001)
        self.assertEqual(extents, [(8192, 4096, 100, 2000)])


class AccountingTests(unittest.TestCase):
    def test_clone_intervals_must_cover_file(self):
        self.assertTrue(snapps._clones_cover_file([(0, 5), (5, 5)], 10))
        self.assertTrue(snapps._clones_cover_file([(0, 10), (2, 8)], 10))
        self.assertFalse(snapps._clones_cover_file([(0, 5)], 10))
        self.assertFalse(snapps._clones_cover_file([(0, 5), (6, 4)], 10))
        self.assertFalse(snapps._clones_cover_file([], 10))

    def test_stat_entries_uses_generation_and_clone_intervals(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "file")
            with open(path, "wb") as handle:
                handle.write(b"0123456789")
            extents = [(0, 10, 1, 100)]
            with mock.patch.object(
                snapps, "_inode_data", return_value=(42, extents)
            ) as inode_data:
                fast = snapps.stat_entries(
                    root, {"file"}, frozenset(), {}, sizes=False
                )
                self.assertEqual(len(fast[0]), 7)
                self.assertEqual(fast[0][6], 0)
                inode_data.assert_not_called()
                sized = snapps.stat_entries(
                    root, {"file"}, frozenset(), {}, sizes=True
                )
                self.assertEqual(sized[0][2], 100)
                self.assertEqual(sized[0][6], 42)
                partial = snapps.stat_entries(
                    root, {"file"}, frozenset(), {"file": [(0, 5)]}, sizes=True
                )
                self.assertEqual(partial[0][2], 100)
                self.assertEqual(partial[0][6], 42)
                full = snapps.stat_entries(
                    root,
                    {"file"},
                    frozenset(),
                    {"file": [(0, 5), (5, 5)]},
                    sizes=True,
                )
                self.assertEqual(full[0][2], 0)
                self.assertEqual(full[0][6], 0)

    def test_exclusive_keys_handles_rename_and_generation(self):
        first = ("a", False, 10, 5, 20, 30, 99)
        renamed = ("b", False, 10, 5, 20, 30, 99)
        new_generation = ("b", False, 10, 5, 20, 30, 100)
        no_generation = ("c", False, 10, 5, 20, 30, 0)
        keys = snapps.ExclusiveKeys()
        keys.add([first, renamed, new_generation, no_generation])
        self.assertEqual(keys.blocks_of(first), 0)
        self.assertEqual(keys.blocks_of(renamed), 0)
        self.assertEqual(keys.blocks_of(new_generation), 10)
        self.assertEqual(keys.blocks_of(no_generation), 10)

    def test_iter_extent_usage_parses_logical_range(self):
        item = struct.pack(
            "<QQBBHBQQQQ",
            0,
            4096,
            0,
            0,
            0,
            1,
            100,
            2000,
            0,
            4096,
        )
        with mock.patch.object(
            snapps, "_iter_search", return_value=iter([(7, 8192, 108, item)])
        ):
            self.assertEqual(
                list(snapps.iter_extent_usage(1, 7)),
                [(8192, 4096, 100, 2000)],
            )

    def test_extent_size_deducts_cloned_ranges(self):
        extents = [(0, 5, 100, 1000), (5, 5, 200, 2000)]
        self.assertEqual(snapps._extent_size_from_extents(extents), 3000)
        self.assertEqual(
            snapps._extent_size_from_extents(extents, [(0, 5)]), 2000
        )
        self.assertEqual(
            snapps._extent_size_from_extents(extents, [(0, 10)]), 0
        )
        self.assertEqual(
            snapps._extent_size_from_extents(extents, [(0, 4), (4, 6)]),
            0,
        )

    def test_valid_cached_rows(self):
        self.assertTrue(snapps._valid_cached_row(("a/b", False, 1, 2, 3, 4, 5)))
        self.assertFalse(snapps._valid_cached_row(("a", False, 1, 2, 3, 4)))
        self.assertFalse(snapps._valid_cached_row(("/abs", False, 1, 2, 3, 4, 5)))
        self.assertFalse(snapps._valid_cached_row(("a", 1, 1, 2, 3, 4, 5)))


class ReferenceAndLockTests(unittest.TestCase):
    def test_delete_ref_refuses_symlink_without_touching_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "target")
            os.mkdir(target)
            link = os.path.join(tmp, "ref")
            os.symlink(target, link)
            self.assertFalse(snapps._delete_ref(link))
            self.assertTrue(os.path.isdir(target))

    def test_snapshot_lock_excludes_same_directory(self):
        with tempfile.TemporaryDirectory() as lock_dir:
            with mock.patch.object(snapps, "LOCK_DIR", lock_dir):
                with snapps.SnapshotLock("/a/.snapshots"):
                    with self.assertRaises(snapps.SnappsError):
                        with snapps.SnapshotLock("/a/.snapshots"):
                            pass
                    with snapps.SnapshotLock("/b/.snapshots"):
                        pass
                with snapps.SnapshotLock("/a/.snapshots"):
                    pass


class RemovalSafetyTests(unittest.TestCase):
    def test_remove_tree_does_not_follow_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            outside = os.path.join(tmp, "outside")
            with open(outside, "w") as handle:
                handle.write("keep")
            root = os.path.join(tmp, "root")
            os.mkdir(root)
            target = os.path.join(root, "target")
            os.mkdir(target)
            with open(os.path.join(target, "file"), "w") as handle:
                handle.write("x")
            os.symlink(outside, os.path.join(target, "link"))
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                st = os.fstat(root_fd)
                root_real = os.path.realpath(root)
                snapps._validate_tree_at(
                    root_fd, "target", st.st_dev, root_real, set()
                )
                snapps._remove_tree_at(
                    root_fd, "target", st.st_dev, root_real, set()
                )
            finally:
                os.close(root_fd)
            self.assertFalse(os.path.lexists(target))
            with open(outside) as handle:
                self.assertEqual(handle.read(), "keep")

    def test_open_parent_refuses_symlink_component(self):
        with tempfile.TemporaryDirectory() as tmp:
            outside = os.path.join(tmp, "outside")
            os.mkdir(outside)
            root = os.path.join(tmp, "root")
            os.mkdir(root)
            os.symlink(outside, os.path.join(root, "link"))
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with self.assertRaises(snapps.SnappsError):
                    snapps._open_parent_for_removal(
                        root_fd,
                        "/link/file",
                        os.fstat(root_fd).st_dev,
                        os.path.realpath(root),
                        set(),
                    )
            finally:
                os.close(root_fd)

    def test_open_snapshot_root_refuses_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapshot_dir = os.path.join(tmp, ".snapshots")
            os.mkdir(snapshot_dir)
            os.makedirs(os.path.join(snapshot_dir, "1", "snapshot"))
            target = os.path.join(snapshot_dir, "1", "snapshot")
            os.makedirs(os.path.join(snapshot_dir, "2"))
            os.symlink(target, os.path.join(snapshot_dir, "2", "snapshot"))
            fd = snapps._open_snapshot_root(snapshot_dir, "1")
            self.assertIsNotNone(fd)
            os.close(fd)
            self.assertIsNone(snapps._open_snapshot_root(snapshot_dir, "2"))

    def test_nested_subvolume_is_refused(self):
        st = os.stat_result((stat.S_IFDIR | 0o755, 256, 1, 1, 0, 0, 0, 0, 0, 0))
        with mock.patch.object(snapps.os, "fstat", return_value=st):
            with mock.patch.object(snapps, "_fd_is_mount", return_value=False):
                with mock.patch.object(snapps, "is_subvolume_fd", return_value=True):
                    with self.assertRaises(snapps.SnappsError):
                        snapps._check_removable_dir(0, 1, "/root", set())


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache_dir = os.path.join(self.tmp.name, "cache")
        self.patch = mock.patch.object(snapps, "CACHE_DIR", self.cache_dir)
        self.patch.start()
        self.snapshots = [
            Snapshot("1", "10"),
            Snapshot("2", "11"),
        ]
        self.rows1 = [("a", False, 10, 1, 2, 3, 4)]
        self.rows2 = [("b", True, 0, 0, 0, 0, 0)]

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_cache_dir_is_tightened_and_symlink_refused(self):
        os.mkdir(self.cache_dir)
        os.chmod(self.cache_dir, 0o755)
        snapps._ensure_cache_dir()
        self.assertEqual(os.stat(self.cache_dir).st_mode & 0o777, 0o700)
        target = os.path.join(self.tmp.name, "target")
        os.mkdir(target)
        os.chmod(self.cache_dir, 0o700)
        os.rmdir(self.cache_dir)
        os.symlink(target, self.cache_dir)
        with self.assertRaises(snapps.SnappsError):
            snapps._ensure_cache_dir()

    def test_writer_cache_validation_and_report(self):
        writer = snapps.CacheWriter(
            "/snap/.snapshots", "23", self.snapshots, True, "sizes"
        )
        writer.write("2", self.rows2)
        writer.write("1", self.rows1)
        handle = writer.keep()
        try:
            path = snapps.open_cache(
                "/snap/.snapshots", "23", self.snapshots, "sizes"
            )
            self.assertIsNotNone(path)
            offsets = snapps.load_index(
                path, "23", self.snapshots, "sizes"
            )
            self.assertEqual(set(offsets), {"1", "2"})
            with snapps._open_text_nofollow(path) as cached:
                snapps.validate_row_store(cached, {"1", "2"})
                self.assertEqual(
                    [sid for sid, _ in snapps.iter_cached_rows(cached)],
                    ["2", "1"],
                )
                self.assertEqual(
                    [
                        sid
                        for sid, _ in snapps.iter_cached_rows(
                            cached, ["1", "2"], offsets
                        )
                    ],
                    ["1", "2"],
                )
            out = io.StringIO()
            snapps.validate_row_store(handle, {"1", "2"})
            snapps.write_report(
                out,
                "/snap/.snapshots",
                snapps.iter_cached_rows(handle),
                lambda row: row[2],
                None,
                {"1", "2"},
            )
            report = json.loads(out.getvalue())
            self.assertEqual(report[0], 1)
            self.assertEqual(report[1], 2)
        finally:
            handle.close()

    def test_refs_cache_is_never_reused(self):
        writer = snapps.CacheWriter(
            "/snap/.snapshots", "23", self.snapshots, True, "refs", fs_gen=5
        )
        self.assertIsNone(
            snapps.open_cache(
                "/snap/.snapshots", "23", self.snapshots, "refs", fs_gen=5
            )
        )
        writer.discard()

    def test_invalid_cache_row_is_rejected(self):
        path = os.path.join(self.tmp.name, "bad.jsonl")
        with open(path, "w") as handle:
            handle.write("{}\n")
            handle.write(json.dumps({"id": "1", "entries": [["a", False]]}) + "\n")
        with self.assertRaises(snapps.SnappsError):
            list(snapps.iter_cached_rows(path))

    def test_report_rejects_missing_snapshot(self):
        out = io.StringIO()
        with self.assertRaises(snapps.SnappsError):
            snapps.write_report(
                out,
                "/snap",
                [("1", self.rows1)],
                lambda row: row[2],
                None,
                {"1", "2"},
            )


class ViewFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.snapdir = os.path.join(self.tmp.name, ".snapshots")
        os.mkdir(self.snapdir)
        self.cache_dir = os.path.join(self.tmp.name, "cache")
        self.lock_dir = os.path.join(self.tmp.name, "lock")
        self.snapshots = [Snapshot("1", "10"), Snapshot("2", "11")]
        self.rows1 = [("a", False, 10, 1, 2, 3, 4)]
        self.rows2 = [("d", True, 0, 0, 0, 0, 0)]
        self.patches = [
            mock.patch.object(snapps, "CACHE_DIR", self.cache_dir),
            mock.patch.object(snapps, "LOCK_DIR", self.lock_dir),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.tmp.cleanup()

    def _base_patches(self):
        return [
            mock.patch.object(snapps, "_check_euid", return_value=None),
            mock.patch.object(
                snapps, "subvolume_info", return_value={"Subvolume ID": "1"}
            ),
            mock.patch.object(snapps, "load_snapshots", return_value=self.snapshots),
            mock.patch.object(snapps, "extent_support", return_value=True),
            mock.patch.object(snapps, "subvolume_generation", return_value="23"),
            mock.patch.object(snapps, "create_ref", return_value=None),
            mock.patch.object(snapps, "remove_ref", return_value=True),
        ]

    def test_view_dump_builds_cache_then_reuses_it(self):
        def fake_collect(snapshots, ref, jobs, on_snapshot, mode):
            on_snapshot(snapshots[1], self.rows2, 1, 2)
            on_snapshot(snapshots[0], self.rows1, 2, 2)

        out = io.StringIO()
        with mock.patch.object(snapps.sys, "stdout", out):
            patches = self._base_patches()
            with mock.patch.object(snapps, "collect", side_effect=fake_collect):
                for patch in patches:
                    patch.start()
                try:
                    self.assertEqual(
                        snapps.view_main(["--dump", self.snapdir]), 0
                    )
                finally:
                    for patch in reversed(patches):
                        patch.stop()
        report = json.loads(out.getvalue())
        self.assertEqual(report[0], 1)
        self.assertTrue(os.path.exists(snapps.cache_path(self.snapdir)))

        out2 = io.StringIO()
        with mock.patch.object(snapps.sys, "stdout", out2):
            patches = self._base_patches()
            with mock.patch.object(
                snapps, "collect", side_effect=AssertionError("cache not reused")
            ):
                for patch in patches:
                    patch.start()
                try:
                    self.assertEqual(
                        snapps.view_main(["--dump", self.snapdir]), 0
                    )
                finally:
                    for patch in reversed(patches):
                        patch.stop()
        self.assertEqual(json.loads(out2.getvalue())[0], 1)

    def test_view_gdu_report_lives_in_cache_dir_and_is_removed(self):
        captured = {}

        def fake_collect(snapshots, ref, jobs, on_snapshot, mode):
            on_snapshot(snapshots[0], self.rows1, 1, 2)
            on_snapshot(snapshots[1], self.rows2, 2, 2)

        def fake_gdu(path):
            captured["path"] = path
            captured["exists"] = os.path.exists(path)
            return 0

        patches = self._base_patches()
        with mock.patch.object(
            snapps, "collect", side_effect=fake_collect
        ), mock.patch.object(snapps, "_run_gdu", side_effect=fake_gdu):
            for patch in patches:
                patch.start()
            try:
                self.assertEqual(snapps.view_main([self.snapdir]), 0)
            finally:
                for patch in reversed(patches):
                    patch.stop()
        self.assertTrue(captured["path"].startswith(self.cache_dir))
        self.assertTrue(captured["exists"])
        self.assertFalse(os.path.exists(captured["path"]))

    def test_view_cleans_report_when_gdu_is_interrupted(self):
        captured = {}

        def fake_collect(snapshots, ref, jobs, on_snapshot, mode):
            on_snapshot(snapshots[0], self.rows1, 1, 2)
            on_snapshot(snapshots[1], self.rows2, 2, 2)

        def fake_gdu(path):
            captured["path"] = path
            captured["exists"] = os.path.exists(path)
            raise snapps.SnappsInterrupt(15)

        patches = self._base_patches()
        with mock.patch.object(
            snapps, "collect", side_effect=fake_collect
        ), mock.patch.object(snapps, "_run_gdu", side_effect=fake_gdu):
            for patch in patches:
                patch.start()
            try:
                with self.assertRaises(snapps.SnappsInterrupt):
                    snapps.view_main([self.snapdir])
            finally:
                for patch in reversed(patches):
                    patch.stop()
        self.assertTrue(captured["exists"])
        self.assertFalse(os.path.exists(captured["path"]))


class RmFlowTests(unittest.TestCase):
    def test_rm_removes_entry_and_invalidates_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapdir = os.path.join(tmp, ".snapshots")
            root = os.path.join(snapdir, "1", "snapshot")
            os.makedirs(root)
            victim = os.path.join(root, "victim")
            with open(victim, "w") as handle:
                handle.write("x")
            cache_dir = os.path.join(tmp, "cache")
            lock_dir = os.path.join(tmp, "lock")
            os.mkdir(cache_dir)
            cache_file = None
            with mock.patch.object(snapps, "CACHE_DIR", cache_dir), mock.patch.object(
                snapps, "LOCK_DIR", lock_dir
            ):
                cache_file = snapps.cache_path(os.path.realpath(snapdir))
                with open(cache_file, "w") as handle:
                    handle.write("{}\n")
                result = mock.Mock(returncode=0, stderr=b"")
                ro_calls = []
                with mock.patch.object(snapps.os, "geteuid", return_value=0), \
                    mock.patch.object(snapps, "is_subvolume_fd", return_value=True), \
                    mock.patch.object(
                        snapps, "subvolume_is_readonly_fd", return_value=True
                    ), \
                    mock.patch.object(
                        snapps,
                        "set_subvolume_ro_fd",
                        side_effect=lambda fd, value: (ro_calls.append(value) or result),
                    ), \
                    mock.patch.object(snapps, "_mount_points", return_value=set()):
                    rc = snapps.rm_main([snapdir, "/victim"])
                self.assertEqual(rc, 0)
                self.assertFalse(os.path.lexists(victim))
                self.assertFalse(os.path.exists(cache_file))
                self.assertEqual(ro_calls, [False, True])

    def test_rm_restores_ro_on_delete_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapdir = os.path.join(tmp, ".snapshots")
            root = os.path.join(snapdir, "1", "snapshot")
            os.makedirs(root)
            victim = os.path.join(root, "victim")
            with open(victim, "w") as handle:
                handle.write("x")
            lock_dir = os.path.join(tmp, "lock")
            cache_dir = os.path.join(tmp, "cache")
            os.mkdir(cache_dir)
            result = mock.Mock(returncode=0, stderr=b"")
            ro_calls = []
            with mock.patch.object(snapps, "CACHE_DIR", cache_dir), \
                mock.patch.object(snapps, "LOCK_DIR", lock_dir), \
                mock.patch.object(snapps.os, "geteuid", return_value=0), \
                mock.patch.object(snapps, "is_subvolume_fd", return_value=True), \
                mock.patch.object(
                    snapps, "subvolume_is_readonly_fd", return_value=True
                ), \
                mock.patch.object(
                    snapps,
                    "set_subvolume_ro_fd",
                    side_effect=lambda fd, value: (ro_calls.append(value) or result),
                ), \
                mock.patch.object(snapps, "_mount_points", return_value=set()), \
                mock.patch.object(
                    snapps,
                    "_remove_tree_at",
                    side_effect=snapps.SnappsError("boom"),
                ):
                rc = snapps.rm_main([snapdir, "/victim"])
            self.assertEqual(rc, 1)
            self.assertTrue(os.path.lexists(victim))
            self.assertEqual(ro_calls, [False, True])


class AuditRoundTwoTests(unittest.TestCase):
    def test_unescape_rejects_octal_overflow(self):
        with self.assertRaises(snapps.SnappsError):
            snapps._unescape(b"\\777")

    def test_diff_one_wraps_oserror(self):
        snap = Snapshot("1", "10")
        with mock.patch.object(
            snapps, "diff_paths", side_effect=OSError(errno.EIO, "broken")
        ):
            with self.assertRaises(snapps.SnappsError):
                snapps._diff_one("/ref", snap, None, "sizes")

    def test_cached_row_rejects_empty_components(self):
        self.assertFalse(snapps._valid_cached_row(("a//b", False, 1, 2, 3, 4, 5)))
        self.assertFalse(snapps._valid_cached_row(("./a", False, 1, 2, 3, 4, 5)))

    def test_extent_refs_fails_instead_of_falling_back(self):
        args = types.SimpleNamespace(
            fast=False, extent_refs=True, jobs=0, no_cache=True
        )
        with mock.patch.object(snapps, "extent_support", return_value=False):
            with self.assertRaises(snapps.SnappsError):
                snapps._view_locked(args, "/tmp", "/tmp", None, [])

    def test_extent_refs_requires_generation(self):
        args = types.SimpleNamespace(
            fast=False, extent_refs=True, jobs=0, no_cache=True
        )
        with mock.patch.object(snapps, "extent_support", return_value=True), \
            mock.patch.object(snapps, "subvolume_generation", return_value="1"), \
            mock.patch.object(snapps, "create_ref", return_value=None), \
            mock.patch.object(snapps, "remove_ref", return_value=True), \
            mock.patch.object(snapps, "filesystem_generation", return_value=None):
            with self.assertRaises(snapps.SnappsError):
                snapps._view_locked(args, "/tmp", "/tmp", None, [])

    def test_cache_index_rejects_cache_id_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = snapps.CACHE_DIR
            snapps.CACHE_DIR = os.path.join(tmp, "cache")
            try:
                snaps = [Snapshot("1", "10")]
                writer = snapps.CacheWriter("/snap/.snapshots", "23", snaps, True, "sizes")
                writer.write("1", [("a", False, 1, 1, 1, 1, 1)])
                writer.keep().close()
                path = snapps.cache_path("/snap/.snapshots")
                index_path = path + ".idx"
                with open(index_path) as handle:
                    index = json.load(handle)
                index["cache_id"] = "different"
                with open(index_path, "w") as handle:
                    json.dump(index, handle)
                self.assertIsNone(
                    snapps.load_index(path, "23", snaps, "sizes")
                )
            finally:
                snapps.CACHE_DIR = old

    def test_stale_cache_index_fails_ordered_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = snapps.CACHE_DIR
            snapps.CACHE_DIR = os.path.join(tmp, "cache")
            try:
                snaps = [Snapshot("1", "10"), Snapshot("2", "11")]
                writer = snapps.CacheWriter("/snap/.snapshots", "23", snaps, True, "sizes")
                writer.write("2", [("b", False, 1, 1, 1, 1, 1)])
                writer.write("1", [("a", False, 1, 1, 1, 1, 1)])
                writer.keep().close()
                path = snapps.cache_path("/snap/.snapshots")
                with open(path) as handle:
                    lines = handle.readlines()
                lines[1], lines[2] = lines[2], lines[1]
                with open(path, "w") as handle:
                    handle.writelines(lines)
                offsets = snapps.load_index(path, "23", snaps, "sizes")
                self.assertIsNotNone(offsets)
                with snapps._open_text_nofollow(path) as handle:
                    with self.assertRaises(snapps.SnappsError):
                        snapps.validate_row_store(
                            handle, {"1", "2"}, ["1", "2"], offsets
                        )
            finally:
                snapps.CACHE_DIR = old

    def test_open_parent_validates_intermediate_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            os.mkdir(root)
            os.mkdir(os.path.join(root, "parent"))
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            st = os.fstat(root_fd)
            try:
                with mock.patch.object(
                    snapps,
                    "_check_removable_dir",
                    side_effect=snapps.SnappsError("nested mount"),
                ) as check:
                    with self.assertRaises(snapps.SnappsError):
                        snapps._open_parent_for_removal(
                            root_fd,
                            "/parent/file",
                            st.st_dev,
                            os.path.realpath(root),
                            set(),
                        )
                check.assert_called_once()
            finally:
                os.close(root_fd)

    def test_rm_refuses_writable_snapshot_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapdir = os.path.join(tmp, ".snapshots")
            root = os.path.join(snapdir, "1", "snapshot")
            os.makedirs(root)
            victim = os.path.join(root, "victim")
            with open(victim, "w") as handle:
                handle.write("x")
            result = mock.Mock(returncode=0, stderr=b"")
            with mock.patch.object(snapps, "CACHE_DIR", os.path.join(tmp, "cache")), \
                mock.patch.object(snapps, "LOCK_DIR", os.path.join(tmp, "lock")), \
                mock.patch.object(snapps.os, "geteuid", return_value=0), \
                mock.patch.object(snapps, "is_subvolume_fd", return_value=True), \
                mock.patch.object(
                    snapps, "subvolume_is_readonly_fd", return_value=False
                ), \
                mock.patch.object(
                    snapps, "set_subvolume_ro_fd", return_value=result
                ) as set_ro, \
                mock.patch.object(snapps, "_mount_points", return_value=set()):
                rc = snapps.rm_main([snapdir, "/victim"])
            self.assertEqual(rc, 1)
            self.assertTrue(os.path.lexists(victim))
            set_ro.assert_not_called()

    def test_view_cleans_reference_when_create_ref_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapdir = os.path.join(tmp, ".snapshots")
            os.mkdir(snapdir)
            snapshots = [Snapshot("1", "10")]
            removed = []

            def fake_create(ref, live):
                snapps._active_ref[0] = ref
                raise snapps.SnappsError("cannot create")

            def fake_remove(ref):
                removed.append(ref)
                snapps._active_ref[0] = None
                return True

            old_active = snapps._active_ref[0]
            snapps._active_ref[0] = None
            try:
                with mock.patch.object(
                    snapps, "CACHE_DIR", os.path.join(tmp, "cache")
                ), mock.patch.object(
                    snapps, "LOCK_DIR", os.path.join(tmp, "lock")
                ), mock.patch.object(
                    snapps, "_check_euid", return_value=None
                ), mock.patch.object(
                    snapps,
                    "subvolume_info",
                    return_value={"Subvolume ID": "1"},
                ), mock.patch.object(
                    snapps, "load_snapshots", return_value=snapshots
                ), mock.patch.object(
                    snapps, "extent_support", return_value=True
                ), mock.patch.object(
                    snapps, "subvolume_generation", return_value="23"
                ), mock.patch.object(
                    snapps, "create_ref", side_effect=fake_create
                ), mock.patch.object(
                    snapps, "remove_ref", side_effect=fake_remove
                ):
                    self.assertEqual(
                        snapps.view_main(["--dump", snapdir]), 1
                    )
                self.assertEqual(len(removed), 1)
                self.assertIsNone(snapps._active_ref[0])
            finally:
                snapps._active_ref[0] = old_active


class GduTests(unittest.TestCase):
    def test_spawn_gdu_uses_posix_spawn_with_clean_mask(self):
        sentinel = object()
        with mock.patch.object(
            snapps.os, "posix_spawnp", return_value=123
        ) as spawn, mock.patch.object(
            snapps, "_SpawnedProcess", return_value=sentinel
        ):
            self.assertIs(snapps._spawn_gdu("/tmp/report.json"), sentinel)
        args, kwargs = spawn.call_args
        self.assertEqual(args[0], snapps.GDU)
        self.assertIn("--no-delete", args[1])
        self.assertIn("--no-view-file", args[1])
        self.assertIn("--no-spawn-shell", args[1])
        self.assertEqual(kwargs["setsigmask"], ())

    def test_run_gdu_maps_signal_status(self):
        class Proc:
            def wait(self, timeout=None):
                return -15

            def poll(self):
                return -15

            def kill(self):
                pass

        with mock.patch.object(
            snapps, "_spawn_gdu", return_value=Proc()
        ):
            self.assertEqual(snapps._run_gdu("/tmp/report.json"), 143)

    def test_run_gdu_wraps_subprocess_error(self):
        with mock.patch.object(
            snapps,
            "_spawn_gdu",
            side_effect=snapps.subprocess.SubprocessError("spawn failed"),
        ):
            self.assertEqual(snapps._run_gdu("/tmp/report.json"), 1)

    def test_run_gdu_tracks_child_and_returns_status(self):
        class Proc:
            def __init__(self):
                self.killed = False
                self.waited = False

            def poll(self):
                return 0

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                self.waited = True
                return 7

        proc = Proc()
        with mock.patch.object(
            snapps, "_spawn_gdu", return_value=proc
        ):
            self.assertEqual(snapps._run_gdu("/tmp/report.json"), 7)
        self.assertTrue(proc.waited)
        self.assertNotIn(proc, snapps._active_children)

    def test_run_gdu_kills_child_on_signal(self):
        class Proc:
            def __init__(self):
                self.calls = 0
                self.killed = False

            def poll(self):
                return None if not self.killed else -15

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                self.calls += 1
                if self.calls == 1:
                    raise snapps.SnappsInterrupt(15)
                return -15

        proc = Proc()
        with mock.patch.object(
            snapps, "_spawn_gdu", return_value=proc
        ):
            with self.assertRaises(snapps.SnappsInterrupt):
                snapps._run_gdu("/tmp/report.json")
        self.assertTrue(proc.killed)
        self.assertNotIn(proc, snapps._active_children)


class FinalAuditFixesTests(unittest.TestCase):
    def test_subvolume_info_nonzero_raises(self):
        failed = mock.Mock(
            returncode=1, stdout=b"", stderr=b"ERROR: not a subvolume\n"
        )
        with mock.patch.object(snapps.subprocess, "run", return_value=failed):
            with self.assertRaises(snapps.SnappsError):
                snapps.subvolume_info("/tmp/not-a-subvolume")

    def test_load_snapshots_raises_on_unreadable_numbered_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("1", "2"):
                os.makedirs(os.path.join(tmp, name, "snapshot"))
            good = {"Generation": "10"}
            with mock.patch.object(
                snapps,
                "subvolume_info",
                side_effect=lambda root: (
                    {} if root.endswith("/2/snapshot") else good
                ),
            ):
                with self.assertRaises(snapps.SnappsError):
                    snapps.load_snapshots(tmp)

    def test_cleanup_stale_reports_removes_recycled_pid(self):
        with tempfile.TemporaryDirectory() as tmp:
            current_start = snapps._process_start_time(os.getpid())
            stale = os.path.join(
                tmp,
                f"snapps-report-{os.getpid()}-999999999-dead.json",
            )
            with open(stale, "w") as handle:
                handle.write("x")
            with mock.patch.object(snapps, "CACHE_DIR", tmp):
                snapps._cleanup_stale_reports()
            self.assertFalse(os.path.exists(stale))
            self.assertIsNotNone(current_start)
    def test_subprocess_failures_are_wrapped_and_cleanup_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            ref = os.path.join(tmp, "ref")
            old = snapps._active_ref[0]
            snapps._active_ref[0] = None
            try:
                with mock.patch.object(
                    snapps.subprocess,
                    "run",
                    side_effect=FileNotFoundError(errno.ENOENT, "btrfs"),
                ):
                    with self.assertRaises(snapps.SnappsError):
                        snapps.create_ref(ref, tmp)
                    with self.assertRaises(snapps.SnappsError):
                        snapps.subvolume_info(tmp)
                    with self.assertRaises(snapps.SnappsError):
                        snapps.is_subvolume(tmp)
                    self.assertIsNone(snapps.subvolume_is_readonly(tmp))
                self.assertIsNone(snapps._active_ref[0])
            finally:
                snapps._active_ref[0] = old

    def test_validate_row_store_accepts_a_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cache.jsonl")
            with open(path, "w") as handle:
                handle.write("{}\n")
                handle.write(
                    json.dumps(
                        {
                            "id": "1",
                            "entries": [["a", False, 1, 2, 3, 4, 5]],
                        }
                    )
                    + "\n"
                )
            snapps.validate_row_store(path, {"1"})

    def test_rm_aborts_when_cache_cannot_be_invalidated(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapdir = os.path.join(tmp, ".snapshots")
            root = os.path.join(snapdir, "1", "snapshot")
            os.makedirs(root)
            victim = os.path.join(root, "victim")
            with open(victim, "w") as handle:
                handle.write("x")
            cache_dir = os.path.join(tmp, "cache")
            os.mkdir(cache_dir)
            result = mock.Mock(returncode=0, stderr=b"")
            with mock.patch.object(snapps, "CACHE_DIR", cache_dir), \
                mock.patch.object(snapps, "LOCK_DIR", os.path.join(tmp, "lock")), \
                mock.patch.object(snapps.os, "geteuid", return_value=0), \
                mock.patch.object(snapps, "is_subvolume_fd", return_value=True), \
                mock.patch.object(
                    snapps, "subvolume_is_readonly_fd", return_value=True
                ), \
                mock.patch.object(
                    snapps, "set_subvolume_ro_fd", return_value=result
                ) as set_ro, \
                mock.patch.object(snapps, "_mount_points", return_value=set()), \
                mock.patch.object(
                    snapps.os,
                    "unlink",
                    side_effect=OSError(errno.EACCES, "denied"),
                ):
                rc = snapps.rm_main([snapdir, "/victim"])
            self.assertEqual(rc, 1)
            self.assertTrue(os.path.lexists(victim))
            set_ro.assert_not_called()

    def test_rm_fails_when_btrfs_command_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapdir = os.path.join(tmp, ".snapshots")
            root = os.path.join(snapdir, "1", "snapshot")
            os.makedirs(root)
            victim = os.path.join(root, "victim")
            with open(victim, "w") as handle:
                handle.write("x")
            with mock.patch.object(
                snapps, "CACHE_DIR", os.path.join(tmp, "cache")
            ), mock.patch.object(
                snapps, "LOCK_DIR", os.path.join(tmp, "lock")
            ), mock.patch.object(
                snapps.os, "geteuid", return_value=0
            ), mock.patch.object(
                snapps, "_mount_points", return_value=set()
            ), mock.patch.object(
                snapps.subprocess,
                "run",
                side_effect=FileNotFoundError(errno.ENOENT, "btrfs"),
            ):
                rc = snapps.rm_main([snapdir, "/victim"])
            self.assertEqual(rc, 1)
            self.assertTrue(os.path.lexists(victim))

    def test_cleanup_stale_reports_removes_dead_pid_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            stale = os.path.join(tmp, "snapps-report-2147483647-dead.json")
            live = os.path.join(
                tmp, f"snapps-report-{os.getpid()}-live.json"
            )
            with open(stale, "w") as handle:
                handle.write("x")
            with open(live, "w") as handle:
                handle.write("x")
                with mock.patch.object(snapps, "CACHE_DIR", tmp):
                    snapps._cleanup_stale_reports()
            self.assertFalse(os.path.exists(stale))
            self.assertTrue(os.path.exists(live))

    def test_cleanup_stale_reports_does_not_delete_without_proc(self):
        with tempfile.TemporaryDirectory() as tmp:
            stale = os.path.join(tmp, "snapps-report-2147483647-dead.json")
            with open(stale, "w") as handle:
                handle.write("x")
            with mock.patch.object(snapps, "CACHE_DIR", tmp), \
                mock.patch.object(
                    snapps, "_process_start_time", return_value=None
                ):
                snapps._cleanup_stale_reports()
            self.assertTrue(os.path.exists(stale))

    def test_rm_force_writable_recovers_an_interrupted_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapdir = os.path.join(tmp, ".snapshots")
            root = os.path.join(snapdir, "1", "snapshot")
            os.makedirs(root)
            victim = os.path.join(root, "victim")
            with open(victim, "w") as handle:
                handle.write("x")
            result = mock.Mock(returncode=0, stderr=b"")
            ro_calls = []
            with mock.patch.object(
                snapps, "CACHE_DIR", os.path.join(tmp, "cache")
            ), mock.patch.object(
                snapps, "LOCK_DIR", os.path.join(tmp, "lock")
            ), mock.patch.object(
                snapps.os, "geteuid", return_value=0
            ), mock.patch.object(
                snapps, "is_subvolume_fd", return_value=True
            ), mock.patch.object(
                snapps, "subvolume_is_readonly_fd", return_value=False
            ), mock.patch.object(
                snapps,
                "set_subvolume_ro_fd",
                side_effect=lambda fd, value: (
                    ro_calls.append(value) or result
                ),
            ), mock.patch.object(
                snapps, "_mount_points", return_value=set()
            ):
                rc = snapps.rm_main(
                    ["--force-writable", snapdir, "/victim"]
                )
            self.assertEqual(rc, 0)
            self.assertFalse(os.path.lexists(victim))
            self.assertEqual(ro_calls, [False, True])


class FdPathTests(unittest.TestCase):
    def test_proc_fd_path_uses_parent_pid(self):
        self.assertEqual(
            snapps._proc_fd_path(9),
            f"/proc/{os.getpid()}/fd/9",
        )

    def test_fd_helpers_pass_parent_proc_path_to_btrfs(self):
        expected = f"/proc/{os.getpid()}/fd/9"
        with mock.patch.object(snapps.subprocess, "run") as run:
            run.return_value = mock.Mock(
                returncode=0, stdout=b"", stderr=b""
            )
            self.assertTrue(snapps.is_subvolume_fd(9))
            self.assertEqual(run.call_args.args[0][-1], expected)

            run.return_value = mock.Mock(
                returncode=0, stdout=b"ro=true\n", stderr=b""
            )
            self.assertIs(snapps.subvolume_is_readonly_fd(9), True)
            self.assertEqual(run.call_args.args[0][-2], expected)

            run.return_value = mock.Mock(
                returncode=0, stdout=b"", stderr=b""
            )
            snapps.set_subvolume_ro_fd(9, False)
            self.assertEqual(run.call_args.args[0][-3], expected)


if __name__ == "__main__":
    unittest.main()
