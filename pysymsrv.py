"""Downloads all Python symbols and checks them into a symbol server."""

import sys, os, datetime, struct, subprocess, logging, shutil, re, urllib.request, urllib.parse, urllib.error, json, time, http.client, ssl
import symstore

_logger = logging.getLogger(__name__)

STORE_FOLDER = "./symbols"
TIMEOUT_SECONDS = 60
MAX_ATTEMPTS = 3

# urllib only wraps errors from connecting. Ones raised while reading a response come through as-is.
NETWORK_ERRORS = (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError, ssl.SSLError)

def retry(operation):
    """Calls the provided function, retrying if it fails in a way that's likely to be temporary."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return operation()
        except NETWORK_ERRORS as err:
            is_permanent = isinstance(err, urllib.error.HTTPError) and err.code < 500 and err.code != 429
            if is_permanent or attempt == MAX_ATTEMPTS:
                raise
            _logger.info("Attempt %d failed (%s). Retrying...", attempt, err)
            time.sleep(5 * attempt)


def fetch_page(url):
    """Fetchs a the contents at a URL as a string."""
    _logger.info("Fetching %r...", url)
    def fetch():
        with urllib.request.urlopen(url, timeout=TIMEOUT_SECONDS) as resp:
            return resp.read().decode(resp.headers.get_content_charset("utf-8"))
    return retry(fetch)


def download_file(source_url, destination_filename):
    """Downloads a file at the provided url, to the destination on disk."""
    _logger.info("Downloading %r to %r...", source_url, destination_filename)
    def download():
        with urllib.request.urlopen(source_url, timeout=TIMEOUT_SECONDS) as resp, open(destination_filename, 'wb') as destination_file:
            shutil.copyfileobj(resp, destination_file)
    retry(download)


def warn(message):
    """Logs a problem that gets retried on the next run."""
    _logger.warning(message)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        # The run still succeeds, so without an annotation nobody would notice.
        print("::warning::" + message, flush=True)


def try_download_file(source_url, destination_filename, already_downloaded_files):
    """Downloads a file unless that's already been done. Returns whether there's a new file to process."""
    # If we've already downloaded the file, then it's already in the symbol store.
    if source_url in already_downloaded_files:
        _logger.info("Skipping already downloaded file: %r", source_url)
        return False
    
    try:
        download_file(source_url, destination_filename)
        return True
    except NETWORK_ERRORS as err:
        if isinstance(err, urllib.error.HTTPError) and err.code == 404:
            # Don't record 404s. A missing file may still be published later.
            _logger.info("Not found: %r", source_url)
        else:
            warn(f"Failed to download {source_url} ({err})")
        return False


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
    """Downloads the debugging symbols for a given version of Python. Returns a dict of filename to source url."""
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
    try:
        available = get_links(base_url)
    except NETWORK_ERRORS as err:
        warn(f"Failed to list {base_url} ({err})")
        return {}
    
    downloads = {}
    for archive in archives:
        if archive.split("/")[0] not in available:
            continue
        
        source_url = urllib.parse.urljoin(base_url, archive)
        destination_filename = os.path.join(target_dir, archive)
        if try_download_file(source_url, destination_filename, already_downloaded_files):
            downloads[destination_filename] = source_url
    return downloads


def extract_archive(archive_filename):
    """Unzips zip files and MSIs. Returns whether it succeeded."""
    _logger.info("Extracting: %r...", archive_filename)
    absolute_path = os.path.abspath(archive_filename)
    targetdir = os.path.splitext(absolute_path)[0]
    if absolute_path.endswith(".msi"):
        # 7z would name the files after their MSI identifiers, which often differ from their real names.
        # Debuggers look symbols up by name, so that matters.
        os.makedirs(targetdir, exist_ok=True)
        exit_code = subprocess.call(["msiextract", "-C", targetdir, absolute_path])
        # It also exits with 0 when it can't open the MSI at all.
        return exit_code == 0 and any(files for _, _, files in os.walk(targetdir))
    
    exit_code = subprocess.call(["7z", "x", "-y", absolute_path, "-o" + targetdir])
    return exit_code in (0, 1) # 7z uses 1 for non-fatal warnings.


def get_symbol_name(pdb_filename):
    """Returns the name that debuggers will look up the provided pdb by."""
    # Python renames some pdbs after linking them, like the free-threaded python.pdb to python3.15t.pdb.
    # The binaries still refer to the original name, which the linker also recorded in the pdb.
    with open(pdb_filename, "rb") as fp:
        names = set(re.findall(rb"(?i)\\link\.exe\0pdb\0([^\0]+)\0", fp.read()))
    if len(names) != 1:
        return os.path.basename(pdb_filename)
    return names.pop().decode("utf-8", "replace").split("\\")[-1]


def is_complete_cab(filename):
    """Checks that a compressed file exists and is as long as its header says it should be."""
    try:
        with open(filename, "rb") as fp:
            header = fp.read(12)
        return header[:4] == b"MSCF" and struct.unpack_from("<I", header, 8)[0] == os.path.getsize(filename)
    except (OSError, struct.error):
        return False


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
            
            # Add PDB files
            if file_path.endswith(".pdb"):
                name = get_symbol_name(file_path)
                if name != file:
                    # Debuggers also need the name inside the compressed file to match, so rename the file itself.
                    renamed_path = os.path.join(file_path + ".renamed", name)
                    os.makedirs(os.path.dirname(renamed_path))
                    file_path = shutil.move(file_path, renamed_path)
                entry = transaction.new_entry(file_path, compress=True)
                transaction.add_entry(entry)
                num_files_stored += 1
    
    if num_files_stored > 0:
        sym_store.commit(transaction)
        
        # symstore ignores errors from compressing files, but indexes them regardless. Stop before anything
        # gets published, since the archives would be marked as downloaded and never be retried.
        for entry in transaction.entries:
            stored_path = os.path.join(store_path, entry.file_name, entry.file_hash, entry.file_name[:-1] + "_")
            if not is_complete_cab(stored_path):
                raise RuntimeError(f"Failed to compress {entry.source_file} to {stored_path}")

    
def fetch_and_store_pdbs_for_version(root, product, version, already_downloaded_files):
    temp_folder = version + "-temp/"
    downloads = download_pdbs_for_version(root, version, temp_folder, already_downloaded_files)
    
    extracted_urls = set()
    for filename, source_url in downloads.items():
        if extract_archive(filename):
            extracted_urls.add(source_url)
        else:
            warn(f"Failed to extract {source_url}")
            # Don't publish truncated symbols.
            shutil.rmtree(os.path.splitext(filename)[0], ignore_errors=True)
    
    store_pdbs_in_directory(temp_folder, STORE_FOLDER, product, version)
    already_downloaded_files.update(extracted_urls)
    shutil.rmtree(temp_folder)


def download_pdbs_at_root(root, product, already_downloaded_files):
    available_versions = get_available_python_versions(root)
    _logger.info("Versions available from %s: %r", root, available_versions)

    for version in available_versions:
        fetch_and_store_pdbs_for_version(root, product, version, already_downloaded_files)
        # Save as we go so that an interrupted run doesn't have to start over.
        save_downloaded_files_list(already_downloaded_files)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, stream=sys.stdout)
    
    # symstore would otherwise fall back to publishing much larger, uncompressed files without a word.
    if symstore.cab.compress is None:
        sys.exit("Compression isn't available. On Linux it needs the Python bindings for gcab.")
    
    already_downloaded_files = set(read_downloaded_files_list());
    _logger.info("Files already downloaded: %r", already_downloaded_files)
    
    # Download official Python symbols.
    cpython_root = "https://www.python.org/ftp/python/"
    already_downloaded_files = forget_unstored_versions(already_downloaded_files, cpython_root, "CPython", STORE_FOLDER)
    download_pdbs_at_root(cpython_root, "CPython", already_downloaded_files)
