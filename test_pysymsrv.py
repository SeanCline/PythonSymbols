"""Tests for pysymsrv. Run with: python -m unittest"""

import io, os, tempfile, unittest, urllib.error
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

    def serve(self, files):
        site = FakeSite(files)
        patcher = mock.patch("urllib.request.urlopen", site)
        patcher.start()
        self.addCleanup(patcher.stop)
        return site

    def download(self, version, downloaded):
        pysymsrv.download_pdbs_for_version(ROOT, version, os.path.join(self.temp, version), downloaded)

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
