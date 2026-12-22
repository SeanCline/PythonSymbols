"""Tests for pysymsrv. Run with: python -m unittest"""

import io, json, os, tempfile, unittest, urllib.error
from unittest import mock

import pysymsrv

ROOT = "https://example.com/python/"


class FakeSite:
    """Stands in for urlopen, serving the provided {path: content} and 404ing everything else."""

    def __init__(self, files):
        self.files = files
        self.requests = []

    def __call__(self, url, *args, **kwargs):
        path = url[len(ROOT):]
        self.requests.append(path)
        content = self.files.get(path)
        if content is None:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        if isinstance(content, Exception):
            raise content
        response = io.BytesIO(content)
        response.headers = mock.Mock()
        response.headers.get_content_charset.return_value = "utf-8"
        return response


def listing(*names):
    return "".join(f'<a href="{name}">{name}</a>\n' for name in names).encode()


class PySymSrvTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = temp.name
        patcher = mock.patch("time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def serve(self, files):
        site = FakeSite(files)
        patcher = mock.patch("urllib.request.urlopen", site)
        patcher.start()
        self.addCleanup(patcher.stop)
        return site

    def download(self, version, downloaded):
        downloads = pysymsrv.download_pdbs_for_version(ROOT, version, os.path.join(self.temp, version), downloaded)
        downloaded.update(downloads.values())

    def test_missing_archives_are_retried_once_published(self):
        downloaded = set()
        self.serve({"3.15.0/": listing("amd64a1/", "amd64/")})
        self.download("3.15.0", downloaded)
        self.assertEqual(downloaded, set())

        self.serve({"3.15.0/": listing("amd64a1/", "amd64/"), "3.15.0/amd64/core_pdb.msi": b"msi"})
        self.download("3.15.0", downloaded)
        self.assertEqual(downloaded, {ROOT + "3.15.0/amd64/core_pdb.msi"})

    def test_only_listed_folders_are_requested(self):
        site = self.serve({"3.15.0/": listing("amd64/", "win32a1/")})
        self.download("3.15.0", set())
        self.assertTrue(any(path.startswith("3.15.0/amd64/") for path in site.requests))
        self.assertFalse(any(path.startswith(("3.15.0/win32/", "3.15.0/arm64/")) for path in site.requests))

    def test_every_installer_symbol_archive_is_downloaded(self):
        # The names python.org uses in each architecture's folder.
        names = ["core_pdb.msi", "exe_pdb.msi", "lib_pdb.msi", "tcltk_pdb.msi", "test_pdb.msi",
                 "freethreaded_pdb.msi"]
        archives = [f"3.15.0/{arch}/{name}" for arch in ("win32", "amd64", "arm64") for name in names]
        self.serve({"3.15.0/": listing("win32/", "amd64/", "arm64/"), **{archive: b"msi" for archive in archives}})
        downloaded = set()
        self.download("3.15.0", downloaded)
        self.assertEqual(downloaded, {ROOT + archive for archive in archives})

    def enter_temp_dir(self):
        previous_dir = os.getcwd()
        os.chdir(self.temp)
        self.addCleanup(os.chdir, previous_dir)

    def fetch_and_store(self, version, downloaded, extract):
        """Runs the whole pipeline for a version. Returns the files that would have been stored."""
        self.enter_temp_dir()
        stored = []

        def store(path, *args):
            stored.extend(file for _, _, files in os.walk(path) for file in files if file.endswith(".pdb"))

        with mock.patch("subprocess.call", extract), mock.patch("pysymsrv.store_pdbs_in_directory", store):
            pysymsrv.fetch_and_store_pdbs_for_version(ROOT, "CPython", version, downloaded)
        return stored

    def store(self, files, compress=None):
        """Stores the provided {filename: content} with symstore. Returns the names and paths that were stored."""
        self.enter_temp_dir()
        os.makedirs("pdbs")
        for name, content in files.items():
            with open(os.path.join("pdbs", name), "wb") as fp:
                fp.write(content)

        def fake_compress(source, destination):
            # Debuggers need the name inside the compressed file, which comes from the source, to match.
            self.assertEqual(os.path.basename(source)[:-1] + "_", os.path.basename(destination))
            with open(destination, "wb") as fp:
                fp.write(b"MSCF" + bytes(4) + (12).to_bytes(4, "little"))

        with mock.patch("symstore.symstore._file_hash", return_value="ABC1"), \
                mock.patch("symstore.cab.compress", compress or fake_compress):
            pysymsrv.store_pdbs_in_directory("pdbs", "symbols", "CPython", "3.15.0")
        with open("symbols/000Admin/0000000001") as fp:
            indexed = [line.split(",")[0].strip('"') for line in fp]
        stored = [os.path.relpath(os.path.join(root, file), "symbols").replace(os.sep, "/")
                  for root, _, files in os.walk("symbols") for file in files if file.endswith("_")]
        return sorted(indexed), sorted(stored)

    def test_symbols_are_stored_under_the_name_the_linker_gave_them(self):
        compiler = b"\0exe\0C:\\VC\\cl.exe\0pdb\0D:\\obj\\vc90.pdb\0"
        linker = b"\0exe\0C:\\VC\\link.exe\0pdb\0D:\\obj\\python.pdb\0cmd\0"
        indexed, stored = self.store({"python3.15t.pdb": compiler + linker, "_ssl.pdb": compiler})
        self.assertEqual(indexed, ["_ssl.pdb\\ABC1", "python.pdb\\ABC1"])
        self.assertEqual(stored, ["_ssl.pdb/ABC1/_ssl.pd_", "python.pdb/ABC1/python.pd_"])

    def test_failed_compression_stops_the_run(self):
        with self.assertRaises(RuntimeError):
            self.store({"_ssl.pdb": b""}, compress=mock.Mock(side_effect=OSError("disk full")))

    def test_truncated_compression_stops_the_run(self):
        def truncate(source, destination):
            with open(destination, "wb") as fp:
                fp.write(b"MSCF" + bytes(4) + (13).to_bytes(4, "little"))

        with self.assertRaises(RuntimeError):
            self.store({"_ssl.pdb": b""}, compress=truncate)

    def test_failed_extractions_are_retried_and_not_stored(self):
        names = ["core_pdb.msi", "exe_pdb.msi", "lib_pdb.msi"]
        self.serve({"3.15.0/": listing("amd64/"), **{"3.15.0/amd64/" + name: b"msi" for name in names}})

        def extract(args):
            target = args[args.index("-C") + 1]
            if target.endswith("lib_pdb"):
                return 0 # What msiextract does with an unreadable MSI.
            open(os.path.join(target, os.path.basename(target) + ".pdb"), "w").close()
            return 1 if target.endswith("core_pdb") else 0

        downloaded = set()
        stored = self.fetch_and_store("3.15.0", downloaded, extract)
        self.assertEqual(stored, ["exe_pdb.pdb"])
        self.assertEqual(downloaded, {ROOT + "3.15.0/amd64/exe_pdb.msi"})

    def test_temporary_failures_are_retried(self):
        attempts = mock.Mock(side_effect=[ConnectionResetError(), urllib.error.HTTPError(ROOT, 503, "Busy", {}, None), "page"])
        self.assertEqual(pysymsrv.retry(attempts), "page")

    def test_missing_files_are_not_retried(self):
        site = self.serve({})
        with self.assertRaises(urllib.error.HTTPError):
            pysymsrv.fetch_page(ROOT + "missing")
        self.assertEqual(len(site.requests), 1)

    def test_network_failures_only_affect_their_own_archive_or_version(self):
        self.enter_temp_dir()
        self.serve({
            "": listing("3.14.0/", "3.15.0/"),
            "3.14.0/": TimeoutError("timed out"),
            "3.15.0/": listing("amd64/"),
            "3.15.0/amd64/core_pdb.msi": ConnectionResetError("reset"),
            "3.15.0/amd64/exe_pdb.msi": b"msi",
        })
        with mock.patch("pysymsrv.extract_archive", return_value=True):
            pysymsrv.download_pdbs_at_root(ROOT, "CPython", set())
        with open("downloaded.json") as fp:
            self.assertEqual(json.load(fp), [ROOT + "3.15.0/amd64/exe_pdb.msi"])

    def test_unstored_versions_are_forgotten(self):
        store_path = os.path.join(self.temp, "symbols")
        os.makedirs(os.path.join(store_path, "000Admin"))
        with open(os.path.join(store_path, "000Admin", "server.txt"), "w") as fp:
            fp.write('0000000001,add,file,05/04/2026,03:38:11,"CPython","3.14.1","comment",\n')
        kept = {ROOT + "3.14.1/amd64/core_pdb.msi", "http://elsewhere.example/3.14.0/core_pdb.msi"}
        forgotten = {ROOT + "3.14.0/amd64/core_pdb.msi"}
        self.assertEqual(pysymsrv.forget_unstored_versions(kept | forgotten, ROOT, "CPython", store_path), kept)


if __name__ == "__main__":
    unittest.main()
