"""Downloads all Python symbols and checks them into a symbol server."""

import sys, os, datetime, subprocess, logging, shutil, re, urllib.request, urllib.parse, json
import symstore

_logger = logging.getLogger(__name__)

STORE_FOLDER = "./symbols"

def fetch_page(url):
    """Fetchs a the contents at a URL as a string."""
    _logger.info("Fetching %r...", url)
    with urllib.request.urlopen(url) as resp:
        return resp.read().decode(resp.headers.get_content_charset("utf-8"))


def download_file(source_url, destination_filename):
    """Downloads a file at the provided url, to the destination on disk."""
    _logger.info("Downloading %r to %r...", source_url, destination_filename)
    with urllib.request.urlopen(source_url) as resp, open(destination_filename, 'wb') as destination_file:
        shutil.copyfileobj(resp, destination_file)


def try_download_file(source_url, destination_filename, already_downloaded_files):
    """Downloads a file at the provided url and adds it to the set of downloaded archives if it hasn't already been downloaded."""
    # If we've already downloaded the file, then it's already in the symbol store.
    if source_url in already_downloaded_files:
        _logger.info("Skipping already downloaded file: %r", source_url)
        return
    
    try:
        download_file(source_url, destination_filename)
        already_downloaded_files.add(source_url)
    except urllib.error.HTTPError as err:
        # Don't record 404s. A missing file may still be published later.
        _logger.info("Failed to download: %r (%s)", source_url, err)


def get_links(url):
    """Returns the names of the files and folders linked to by a directory listing."""
    return {link.rstrip("/") for link in re.findall(r"<a\s+href=\"([^\"]+)\"", fetch_page(url))}


def get_available_python_versions(root):
    """Returns a list of python versions available from python.org."""
    indexhtml = fetch_page(root)
    return re.findall(r"<a\s+href=\"(\d+\.\d+(?:\.\d+)?)\/?\"\s*>", indexhtml)


def read_downloaded_files_list(filename="downloaded.json"):
    """Reads the list of archives that have already been added to the store."""
    try:
        with open(filename, "r") as fp:
            return json.load(fp)
    except FileNotFoundError:
        return []


def save_downloaded_files_list(files, filename="downloaded.json"):
    """Saves the list of archives we've already download to disk."""
    filelist = list(files)
    filelist.sort()
    with open(filename, "w") as fp:
        json.dump(list(filelist), fp, indent=0)


def forget_unstored_versions(files, root, product, store_path):
    """Drops the archives of any version that never made it into the symbol store, so they get retried.

    404s used to be recorded as downloaded. A release's folder appears with its first alpha, so the
    final release's archives were marked as downloaded long before they existed.
    """
    transactions = symstore.Store(store_path).transactions.items()
    stored_versions = {transaction.version for _, transaction in transactions if transaction.product == product}
    return {url for url in files
            if not url.startswith(root) or url[len(root):].split("/")[0] in stored_versions}


def download_pdbs_for_version(root, version, target_dir, already_downloaded_files):
    """Downloads the debugging symbols for a given version of Python."""    
    base_url = urllib.parse.urljoin(root, version + "/")
    if not os.path.exists(target_dir):
        os.makedirs(target_dir)
        os.makedirs(os.path.join(target_dir, "win32"))
        os.makedirs(os.path.join(target_dir, "amd64"))
        os.makedirs(os.path.join(target_dir, "arm64"))
    
    archives = [
        "python-" + version + "-pdb.zip", # Python 2.x
        "python-" + version + ".amd64-pdb.zip", # Python 2.x
        "win32/core_pdb.msi", # Python 3.x
        "win32/exe_pdb.msi", # Python 3.x
        "win32/lib_pdb.msi", # Python 3.x
        "win32/tcltk_pdb.msi", # Python 3.x
        "win32/test_pdb.msi", # Python 3.x
        "win32/freethreaded_pdb.msi", # Python 3.13+
        "amd64/core_pdb.msi", # Python 3.x
        "amd64/exe_pdb.msi", # Python 3.x
        "amd64/lib_pdb.msi", # Python 3.x
        "amd64/tcltk_pdb.msi", # Python 3.x
        "amd64/test_pdb.msi", # Python 3.x
        "amd64/freethreaded_pdb.msi", # Python 3.13+
        "arm64/core_pdb.msi", # Python 3.x
        "arm64/exe_pdb.msi", # Python 3.x
        "arm64/lib_pdb.msi", # Python 3.x
        "arm64/tcltk_pdb.msi", # Python 3.x
        "arm64/test_pdb.msi", # Python 3.x
        "arm64/freethreaded_pdb.msi", # Python 3.13+
    ]
    
    # Most versions lack most of these, and misses aren't remembered between runs.
    # Checking the listing first avoids thousands of requests that would only 404.
    available = get_links(base_url)
    
    for archive in archives:
        if archive.split("/")[0] not in available:
            continue
        
        source_url = urllib.parse.urljoin(base_url, archive)
        destination_filename = os.path.join(target_dir, archive)
        try_download_file(source_url, destination_filename, already_downloaded_files)


def extract_archive(archive_filename):
    """Unzips zip files and MSIs."""
    _logger.info("Extracting: %r...", archive_filename)
    absolute_path = os.path.abspath(archive_filename)
    targetdir = os.path.splitext(absolute_path)[0]
    subprocess.call(["7z", "x", "-y", absolute_path, "-o" + targetdir])


def extract_archives_in_direcory(path):
    """Recursively extracts all of the zipped/MSI'd files in a provided directory."""
    for root, subdirs, files in os.walk(path):
        for file in files:
            file_path = os.path.join(root, file)
            extract_archive(file_path)


def store_pdbs_in_directory(pdb_path, store_path, product, version):
    """Recursively adds all of the pdb files in a provided directory to the symbols store."""
    sym_store = symstore.Store(store_path)
    now = datetime.datetime.now().isoformat()
    comment = f"{product} - {version} - {now}"
    transaction = sym_store.new_transaction(product, version, comment)
    num_files_stored = 0
    for root, subdirs, files in os.walk(pdb_path):
        for file in files:
            file_path = os.path.join(root, file)
            
            # Rename the python.pdb to python##.pdb.
            if "core_pdb" in root and file == "python.pdb":
                major, minor, *_ = version.split(".")
                new_file_path = file_path.replace("python.pdb", "python" + major + minor + ".pdb")
                os.rename(file_path, new_file_path)
                file_path = new_file_path
            
            # Add PDB files
            is_compression_supported = symstore.cab.compress is not None
            if file_path.endswith(".pdb"):
                entry = transaction.new_entry(file_path, compress=is_compression_supported)
                transaction.add_entry(entry)
                num_files_stored += 1
    
    if num_files_stored > 0:
        sym_store.commit(transaction)

    
def fetch_and_store_pdbs_for_version(root, product, version, already_downloaded_files):
    temp_folder = version + "-temp/"
    download_pdbs_for_version(root, version, temp_folder, already_downloaded_files)
    extract_archives_in_direcory(temp_folder)
    store_pdbs_in_directory(temp_folder, STORE_FOLDER, product, version)
    shutil.rmtree(temp_folder)


def download_pdbs_at_root(root, product, already_downloaded_files):
    available_versions = get_available_python_versions(root)
    _logger.info("Versions available from %s: %r", root, available_versions)

    for version in available_versions:
        fetch_and_store_pdbs_for_version(root, product, version, already_downloaded_files)
    
    
def get_old_stackless_pdb_file_list(root):
    indexhtml = fetch_page(root)
    return re.findall(r"<a\s+href=\"(.*?\bpdb.*?\.zip)\"\s*>", indexhtml)
    
    
def fetch_and_store_old_stackless_pdbs(root, already_downloaded_files):
    archives = get_old_stackless_pdb_file_list(root)
    
    for archive in archives:
        temp_folder = archive + "-temp/"
        if not os.path.exists(temp_folder):
            os.makedirs(temp_folder)
    
        source_url = urllib.parse.urljoin(root, archive)
        destination_filename = os.path.join(temp_folder, archive)
        try_download_file(source_url, destination_filename, already_downloaded_files)
        extract_archives_in_direcory(temp_folder)
        store_pdbs_in_directory(temp_folder, STORE_FOLDER, "StacklessPython", archive)
        shutil.rmtree(temp_folder)
    
    
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, stream=sys.stdout)
    
    already_downloaded_files = set(read_downloaded_files_list());
    _logger.info("Files already downloaded: %r", already_downloaded_files)
    
    # Download official Python symbols.
    cpython_root = "https://www.python.org/ftp/python/"
    already_downloaded_files = forget_unstored_versions(already_downloaded_files, cpython_root, "CPython", STORE_FOLDER)
    download_pdbs_at_root(cpython_root, "CPython", already_downloaded_files)
    
    #Download Stackless Python symbols. (3.5+)
    download_pdbs_at_root("http://www.stackless.com/binaries/MSI/", "StacklessPython", already_downloaded_files)
    
    # Download Stackless Python symbols (Older versions.)
    fetch_and_store_old_stackless_pdbs("http://www.stackless.com/binaries/", already_downloaded_files)
    
    save_downloaded_files_list(already_downloaded_files)