import argparse
import atexit
import base64
import contextlib
import os.path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import warnings
import zipfile
from datetime import datetime
from enum import IntEnum
from pathlib import Path
from time import sleep, time
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union

import requests
from pypdf import PdfReader
from requests import Response
from selenium import webdriver
from selenium.common import SessionNotCreatedException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from urllib3.exceptions import InsecureRequestWarning
from webdriver_manager.core.os_manager import ChromeType, OperationSystemManager

from . import (
    DEFAULT_CACHE_DIR,
    PATH_TO_CHROME_DRIVER_DEBUG_LOG,
    PATH_TO_HTML2PDF4DOC_JS,
    __version__,
)

# HTML2PDF4Doc.js prints unicode symbols to console. The following makes it work on
# Windows which otherwise complains:
# UnicodeEncodeError: 'charmap' codec can't encode characters in position 129-130: character maps to <undefined>
# How to make python 3 print() utf8
# https://stackoverflow.com/questions/3597480/how-to-make-python-3-print-utf8
sys.stdout = open(sys.stdout.fileno(), mode="w", encoding="utf8", closefd=False)

SSL_CHECK_DISABLED_WARNING_PRINTED = False


@contextlib.contextmanager
def measure_performance(title: str) -> Iterator[None]:
    time_start = time()
    yield
    time_end = time()

    time_diff = time_end - time_start
    padded_name = f"{title} ".ljust(60, ".")
    padded_time = f" {time_diff:0.2f}".rjust(6, ".")
    print(f"{padded_name}{padded_time}s", flush=True)  # noqa: T201


def extract_page_count(logs: List[Dict[str, str]]) -> int:
    pattern = re.compile(r'"\[HTML2PDF4DOC]\s*Page count:"\s*(\d+)')
    for entry_ in logs:
        log_message = entry_["message"]
        match = pattern.search(log_message)
        if match:
            return int(match.group(1))
    raise ValueError("No page count found in logs.")


def print_ssl_check_disabled_warning() -> None:
    global SSL_CHECK_DISABLED_WARNING_PRINTED  # noqa: PLW0603

    if SSL_CHECK_DISABLED_WARNING_PRINTED:
        return

    print(  # noqa: T201
        "warning: html2pdf4doc: SSL certificate verification is disabled "
        "for HTTP downloads. This is insecure and should only be used "
        "in trusted environments. Re-enable verification by removing "
        "--disable-ssl-check.",
        file=sys.stderr,
        flush=True,
    )
    SSL_CHECK_DISABLED_WARNING_PRINTED = True


class HPDExitCode(IntEnum):
    GENERAL_ERROR = 1
    COULD_NOT_FIND_CHROME = 5
    DID_NOT_RECEIVE_SUCCESS_STATUS_FROM_HTML2PDF4DOC_JS = 6


class HPDError(RuntimeError):
    def __init__(self, message: str, exit_code: int):
        super().__init__(message)
        self.exit_code: int = exit_code


class IntRange:
    def __init__(self, imin: int, imax: int) -> None:
        self.imin: int = imin
        self.imax: int = imax

    def __call__(self, arg: Any) -> Union[int, argparse.ArgumentTypeError]:
        value: Optional[int]
        try:
            value = int(arg)
        except ValueError:
            value = None

        if value is not None and self.imin <= value <= self.imax:
            return value

        raise argparse.ArgumentTypeError(
            f"Must be an integer in the range [{self.imin}, {self.imax}]."
        )

    def __str__(self) -> str:
        return f"{self.imin}-{self.imax}"


class ChromeDriverManager:
    def get_chrome_driver(
        self,
        path_to_cache_dir: str,
        verify_ssl: bool = True,
        chrome_binary: Optional[str] = None,
    ) -> str:
        chrome_version: Optional[str] = self.get_chrome_version(chrome_binary)

        # If Web Driver Manager cannot detect Chrome, it returns None.
        if chrome_version is None:
            if chrome_binary is not None:
                raise HPDError(
                    f"Could not determine the Chrome version from --chrome-binary: {chrome_binary!r}.",
                    exit_code=HPDExitCode.COULD_NOT_FIND_CHROME,
                )
            raise HPDError(
                "Web Driver Manager could not detect an existing Chrome installation.",
                exit_code=HPDExitCode.COULD_NOT_FIND_CHROME,
            )

        chrome_major_version = chrome_version.split(".")[0]

        print(  # noqa: T201
            f"html2pdf4doc: Installed Chrome version: {chrome_version}"
        )

        system_map = {
            "Windows": "win32",
            "Darwin": "mac-arm64"
            if platform.machine() == "arm64"
            else "mac-x64",
            "Linux": "linux64",
        }
        os_type = system_map[platform.system()]
        is_windows = platform.system() == "Windows"

        print(  # noqa: T201
            f"html2pdf4doc: OS system: {platform.system()}, OS type: {os_type}."
        )

        path_to_cached_chrome_driver_dir = os.path.join(
            path_to_cache_dir, chrome_major_version
        )
        path_to_cached_chrome_driver = os.path.join(
            path_to_cached_chrome_driver_dir,
            f"chromedriver-{os_type}",
            "chromedriver",
        )
        if is_windows:
            path_to_cached_chrome_driver += ".exe"

        if os.path.isfile(path_to_cached_chrome_driver):
            print(  # noqa: T201
                f"html2pdf4doc: ChromeDriver exists in the local cache: "
                f"{path_to_cached_chrome_driver}"
            )
            return path_to_cached_chrome_driver
        print(  # noqa: T201
            f"html2pdf4doc: ChromeDriver does not exist in the local cache: "
            f"{path_to_cached_chrome_driver}"
        )

        path_to_downloaded_chrome_driver = self._download_chromedriver(
            chrome_major_version,
            os_type,
            path_to_cached_chrome_driver_dir,
            path_to_cached_chrome_driver,
            verify_ssl,
        )
        assert os.path.isfile(path_to_downloaded_chrome_driver)

        return path_to_downloaded_chrome_driver

    @classmethod
    def _download_chromedriver(
        cls,
        chrome_major_version: str,
        os_type: str,
        path_to_driver_cache_dir: str,
        path_to_cached_chrome_driver: str,
        verify_ssl: bool = True,
    ) -> str:
        url = "https://googlechromelabs.github.io/chrome-for-testing/known-good-versions-with-downloads.json"
        response = cls.send_http_get_request(url, verify_ssl=verify_ssl)
        if response is None:
            raise RuntimeError(
                "Could not download known-good-versions-with-downloads.json"
            )

        response = response.json()
        if response is None:
            raise RuntimeError(
                "Could not parse known-good-versions-with-downloads.json"
            )
        assert isinstance(response, dict)

        matching_versions = [
            item
            for item in response["versions"]
            if item["version"].startswith(chrome_major_version)
        ]

        if not matching_versions:
            raise RuntimeError(
                f"No compatible ChromeDriver found for Chrome version {chrome_major_version}"
            )

        latest_version = matching_versions[-1]

        driver_url: str
        chrome_downloadable_versions = latest_version["downloads"][
            "chromedriver"
        ]
        for chrome_downloadable_version_ in chrome_downloadable_versions:
            if chrome_downloadable_version_["platform"] == os_type:
                driver_url = chrome_downloadable_version_["url"]
                break
        else:
            raise RuntimeError(
                f"Could not find a downloadable URL from downloadable versions: {chrome_downloadable_versions}"
            )

        print(  # noqa: T201
            f"html2pdf4doc: downloading ChromeDriver from: {driver_url}"
        )
        response = cls.send_http_get_request(driver_url, verify_ssl=verify_ssl)

        if response is None:
            raise RuntimeError(
                f"Could not download ChromeDriver from {driver_url}"
            )

        cls._publish_chromedriver(
            response.content,
            path_to_driver_cache_dir,
            path_to_cached_chrome_driver,
        )

        print(  # noqa: T201
            f"html2pdf4doc: ChromeDriver downloaded to: {path_to_cached_chrome_driver}"
        )
        return path_to_cached_chrome_driver

    @staticmethod
    def _publish_chromedriver(
        zip_content: bytes,
        path_to_driver_cache_dir: str,
        path_to_cached_chrome_driver: str,
    ) -> None:
        """
        Unpack a downloaded ChromeDriver into the cache folder.

        Several html2pdf4doc processes can download the same ChromeDriver at
        the same time. Each process unpacks the archive into its own temporary
        folder and then moves the ChromeDriver folder into the cache with one
        rename. If another process has already moved its folder there, this
        process uses that ChromeDriver. A process never writes to a cached
        ChromeDriver that another process may be running.
        """

        path_to_published_dir = os.path.dirname(path_to_cached_chrome_driver)
        published_dir_name = os.path.basename(path_to_published_dir)

        Path(path_to_driver_cache_dir).mkdir(parents=True, exist_ok=True)
        # The temporary folder is in the cache folder, so the rename does not
        # cross file systems.
        path_to_tmp_dir = tempfile.mkdtemp(
            prefix=".chromedriver-download-", dir=path_to_driver_cache_dir
        )
        try:
            zip_path = os.path.join(path_to_tmp_dir, "chromedriver.zip")
            print(  # noqa: T201
                f"html2pdf4doc: saving downloaded ChromeDriver to path: {zip_path}"
            )
            with open(zip_path, "wb") as file:
                file.write(zip_content)

            with zipfile.ZipFile(zip_path, "r") as zip_ref:
                zip_ref.extractall(path_to_tmp_dir)

            path_to_tmp_driver_dir = os.path.join(
                path_to_tmp_dir, published_dir_name
            )
            path_to_tmp_driver = os.path.join(
                path_to_tmp_driver_dir,
                os.path.basename(path_to_cached_chrome_driver),
            )
            if not os.path.isfile(path_to_tmp_driver):
                raise RuntimeError(
                    f"The downloaded ChromeDriver archive does not contain: "
                    f"{published_dir_name}/"
                    f"{os.path.basename(path_to_cached_chrome_driver)}"
                )
            # zipfile does not restore the executable bit.
            os.chmod(path_to_tmp_driver, 0o755)

            # A folder without the ChromeDriver is a leftover of an older
            # html2pdf4doc version that stopped while unpacking in place.
            # The rename below handles a folder that another process moves
            # there in the meantime, so errors of the removal do not matter.
            if os.path.isdir(path_to_published_dir) and not os.path.isfile(
                path_to_cached_chrome_driver
            ):
                shutil.rmtree(path_to_published_dir, ignore_errors=True)

            try:
                os.rename(path_to_tmp_driver_dir, path_to_published_dir)
            except OSError:
                # On Windows, the rename fails if the target exists. On
                # Linux and macOS, it fails if the target is not empty.
                if not os.path.isfile(path_to_cached_chrome_driver):
                    raise
                print(  # noqa: T201
                    "html2pdf4doc: another process has already cached the "
                    f"ChromeDriver: {path_to_cached_chrome_driver}"
                )
        finally:
            shutil.rmtree(path_to_tmp_dir, ignore_errors=True)

    @staticmethod
    def send_http_get_request(url: str, verify_ssl: bool = True) -> Response:
        last_error: Optional[Exception] = None
        for attempt in range(1, 4):
            print(  # noqa: T201
                f"html2pdf4doc: sending GET request attempt {attempt}: {url}"
            )
            try:
                if verify_ssl:
                    return requests.get(url, timeout=(5, 5), verify=True)

                print_ssl_check_disabled_warning()
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", InsecureRequestWarning)
                    return requests.get(url, timeout=(5, 5), verify=False)
            except requests.exceptions.SSLError as ssl_error_:
                raise RuntimeError(
                    "SSL certificate verification failed for URL: "
                    f"{url}. If you trust the target and need to bypass "
                    "certificate verification, rerun the command with "
                    "--disable-ssl-check."
                ) from ssl_error_
            except requests.exceptions.ConnectTimeout as connect_timeout_:
                last_error = connect_timeout_
            except requests.exceptions.ReadTimeout as read_timeout_:
                last_error = read_timeout_
            except requests.exceptions.RequestException as request_error_:
                last_error = request_error_
                break
        print(  # noqa: T201
            f"html2pdf4doc: "
            f"failed to get response for URL: {url} with error: {last_error}"
        )
        raise RuntimeError(
            f"GET request failed after 3 attempts: {url}"
        ) from last_error

    @staticmethod
    def _probe_chrome_version(chrome_binary: str) -> str:
        # Shared by the macOS special case below and --chrome-binary.
        version_output = subprocess.run(
            [chrome_binary, "--version"],
            capture_output=True,
            text=True,
            check=True,
        )
        chrome_version = version_output.stdout.strip()
        match = re.search(r"\d+(\.\d+)+", chrome_version)
        if not match:
            raise RuntimeError("Cannot extract the version part using regex.")
        return match.group(0)

    @staticmethod
    def get_chrome_version(
        chrome_binary: Optional[str] = None,
    ) -> Optional[str]:
        if chrome_binary is not None:
            try:
                return ChromeDriverManager._probe_chrome_version(chrome_binary)
            except (OSError, subprocess.CalledProcessError, RuntimeError):
                return None

        # Special case: GitHub Actions macOS CI machines have both
        # Google Chrome for Testing and normal Google Chrome installed, and
        # sometimes their versions are of different major version families.
        # The solution is to check if the Google Chrome for Testing is available,
        # and use its version instead of the normal one.
        if platform.system() == "Darwin":
            chrome_path = "/Applications/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
            try:
                print(  # noqa: T201
                    "html2pdf4doc: "
                    "Checking if there is Google Chrome for Testing instead of "
                    "a normal Chrome available."
                )

                chrome_version = ChromeDriverManager._probe_chrome_version(
                    chrome_path
                )

                print(  # noqa: T201
                    f"html2pdf4doc: Google Chrome for Testing Version: {chrome_version}"
                )

                return chrome_version
            except FileNotFoundError:
                print("html2pdf4doc: Chrome for Testing not available.")  # noqa: T201
            except Exception as e:
                print(  # noqa: T201
                    f"html2pdf4doc: Error getting Google Chrome for Testing version: {e}"
                )

        os_manager = OperationSystemManager(os_type=None)  # type: ignore[no-untyped-call,unused-ignore]
        version: str = os_manager.get_browser_version_from_os(ChromeType.GOOGLE)  # type: ignore[no-untyped-call,unused-ignore]
        return version


def get_inches_from_millimeters(mm: float) -> float:
    return mm / 25.4


def get_pdf_from_html(
    *,
    driver: webdriver.Chrome,
    url: str,
    strict_mode_2: bool = False,
) -> Tuple[bytes, int]:
    print(f"html2pdf4doc: Opening URL with ChromeDriver: {url}", flush=True)  # noqa: T201

    driver.get(url)

    # https://chromedevtools.github.io/devtools-protocol/tot/Page/#method-printToPDF
    calculated_print_options = {
        "landscape": False,
        "displayHeaderFooter": False,
        "printBackground": True,
        # This is an experimental feature that generates a document outline
        # (table of contents).
        "generateDocumentOutline": True,
        # Whether to prefer page size as defined by css. Defaults to
        # false, in which case the content will be scaled to fit the paper size.
        "preferCSSPageSize": True,
        # Paper width in inches. Defaults to 8.5 inches.
        "paperWidth": get_inches_from_millimeters(210),
        # Paper height in inches. Defaults to 11 inches.
        "paperHeight": get_inches_from_millimeters(297),
        # WIP: Changing the margin settings has no effect.
        # Top margin in inches. Defaults to 1cm (~0.4 inches).
        "marginTop": get_inches_from_millimeters(12),
        # Bottom margin in inches. Defaults to 1cm (~0.4 inches).
        "marginBottom": get_inches_from_millimeters(12),
        # Left margin in inches. Defaults to 1cm (~0.4 inches).
        "marginLeft": get_inches_from_millimeters(21),
        # Right margin in inches. Defaults to 1cm (~0.4 inches).
        "marginRight": get_inches_from_millimeters(21),
    }

    class Done(Exception):
        def __init__(self, page_count: int):
            super().__init__()
            self.page_count: int = page_count

    datetime_start = datetime.today()

    logs: List[Dict[str, str]] = []
    page_count: int = 0
    try:
        while True:
            # Each get_log() call returns only the messages that arrived after
            # the previous call. Keep all messages for the checks below.
            new_logs = driver.get_log("browser")  # type: ignore[no-untyped-call,unused-ignore]
            logs.extend(new_logs)
            for entry_ in new_logs:
                if "[HTML2PDF4DOC] Total time:" in entry_["message"]:
                    print("success: HTML2PDF4Doc completed its job.")  # noqa: T201

                    page_count = extract_page_count(logs)

                    raise Done(page_count)
            if (datetime.today() - datetime_start).total_seconds() > 60:
                raise TimeoutError
            sleep(0.1)
    except Done:
        pass
    except TimeoutError:
        print(  # noqa: T201
            "error: html2pdf4doc: "
            "could not receive a successful completion status from HTML2PDF4Doc."
        )
        sys.exit(
            HPDExitCode.DID_NOT_RECEIVE_SUCCESS_STATUS_FROM_HTML2PDF4DOC_JS
        )

    bad_logs: List[Dict[str, str]] = []

    print("html2pdf4doc: JS logs from the print session:")  # noqa: T201
    print('"""')  # noqa: T201
    for entry in logs:
        print(entry)  # noqa: T201

        if entry["level"] not in ("INFO", "DEBUG"):
            bad_logs.append(entry)

    print('"""')  # noqa: T201

    if len(bad_logs) > 0:
        bad_logs_error_message = (
            "html2pdf4doc: Something went wrong: "
            "Detected console error/warning messages:\n"
            f"{bad_logs}"
        )
        if strict_mode_2:
            raise RuntimeError(bad_logs_error_message)
        else:
            print(bad_logs_error_message)  # noqa: T201

    #
    # Execute Print command with ChromeDriver.
    #
    print("html2pdf4doc: executing print command with ChromeDriver.")  # noqa: T201
    result = driver.execute_cdp_cmd("Page.printToPDF", calculated_print_options)

    data = base64.b64decode(result["data"])

    if page_count == 0:
        raise RuntimeError(
            "html2pdf4doc: Something went wrong. "
            "Could not capture the printed page count from Chrome."
        )
    return data, page_count


def create_webdriver(
    chrome_driver_manager: ChromeDriverManager,
    chromedriver_argument: Optional[str],
    path_to_cache_dir: str,
    page_load_timeout: int,
    verify_ssl: bool = True,
    debug: bool = False,
    chrome_binary: Optional[str] = None,
) -> webdriver.Chrome:
    print("html2pdf4doc: Creating ChromeDriver service.", flush=True)  # noqa: T201

    path_to_chrome_driver: str
    if chromedriver_argument is None:
        path_to_chrome_driver = chrome_driver_manager.get_chrome_driver(
            path_to_cache_dir,
            verify_ssl=verify_ssl,
            chrome_binary=chrome_binary,
        )
    else:
        path_to_chrome_driver = chromedriver_argument
    print(  # noqa: T201
        f"html2pdf4doc: ChromeDriver available at path: {path_to_chrome_driver}"
    )

    if debug:
        service = Service(
            path_to_chrome_driver, log_output=PATH_TO_CHROME_DRIVER_DEBUG_LOG
        )
    else:
        service = Service(path_to_chrome_driver)

    webdriver_options = Options()
    if chrome_binary is not None:
        webdriver_options.binary_location = chrome_binary
    webdriver_options.add_argument("start-maximized")
    webdriver_options.add_argument("disable-infobars")
    # Doesn't seem to be needed.
    # webdriver_options.add_argument('--disable-gpu')  # noqa: ERA001
    webdriver_options.add_argument("--disable-extensions")

    # Use --headless=new, as it seems to be more stable on Windows (available since Chrome 109).
    # see https://www.selenium.dev/blog/2023/headless-is-going-away/
    webdriver_options.add_argument("--headless=new")

    # Docker disables some syscalls that are required for Chrome's sandbox to work.
    # https://stackoverflow.com/questions/68855734/how-to-setup-chrome-sandbox-on-docker-container
    # We prefer isolation of the container over isolation of tabs within Chrome,
    # and thus disable the sandbox.
    # See also:
    # https://github.com/SeleniumHQ/selenium/issues/15327#issuecomment-2689287561
    webdriver_options.add_argument("--no-sandbox")

    # The Chrome option --disable-dev-shm-usage disables the use of /dev/shm
    # (shared memory) for temporary storage in Chrome.
    # By default, Chrome uses /dev/shm for storing temporary files to improve
    # performance. However, in environments with limited shared memory (such as
    # Docker containers), this can lead to crashes or issues due to insufficient
    # space.
    webdriver_options.add_argument("--disable-dev-shm-usage")

    webdriver_options.add_experimental_option("useAutomationExtension", False)
    webdriver_options.add_experimental_option(
        "excludeSwitches", ["enable-automation"]
    )

    # Enable the capturing of everything in JS console.
    webdriver_options.set_capability("goog:loggingPrefs", {"browser": "ALL"})

    print("html2pdf4doc: Creating ChromeDriver.", flush=True)  # noqa: T201

    # When running sequential PDF exports, macOS CI sometimes throws a
    # SessionNotCreatedException during driver creation.
    # Hypothesis: The OS kernel might need additional time to release TCP ports
    # and IPC locks from the previous headless Chrome instance before a new one
    # can successfully bind.
    # Workaround: Use 3-attempt retry loop with a 1-second delay between attempts.
    driver = None
    for attempt in range(3):
        try:
            driver = webdriver.Chrome(
                options=webdriver_options,
                service=service,
            )
            break  # Success!
        except SessionNotCreatedException:
            if attempt == 2:
                raise  # Out of retries
            print(  # noqa: T201
                "html2pdf4doc: Caught SessionNotCreatedException. Retrying in 1s...",
                flush=True,
            )
            sleep(1.0)
    assert driver is not None

    driver.set_page_load_timeout(page_load_timeout)

    print("html2pdf4doc: ChromeDriver created.", flush=True)  # noqa: T201

    return driver


def _main() -> None:
    if not os.path.isfile(PATH_TO_HTML2PDF4DOC_JS):
        raise RuntimeError(
            f"Corrupted html2pdf4doc package bundle. "
            f"The html2pdf4doc JS file is missing at path: "
            f"{PATH_TO_HTML2PDF4DOC_JS}."
        )

    parser = argparse.ArgumentParser(description="html2pdf4doc printer script.")

    parser.add_argument(
        "-v", "--version", action="version", version=__version__
    )

    command_subparsers = parser.add_subparsers(title="command", dest="command")
    command_subparsers.required = True

    print(f"html2pdf4doc: version {__version__}")  # noqa: T201

    #
    # Get driver command.
    #
    command_parser_get_driver = command_subparsers.add_parser(
        "get_driver",
        help="Check if ChromeDriver already exists locally. If not, download it.",
        description="",
    )
    command_parser_get_driver.add_argument(
        "--cache-dir",
        type=str,
        help="Optional path to a cache directory whereto the ChromeDriver is downloaded.",
    )
    command_parser_get_driver.add_argument(
        "--disable-ssl-check",
        action="store_true",
        help=(
            "Disables SSL certificate verification for HTTP downloads. "
            "By default SSL certificate verification is enabled."
        ),
    )
    command_parser_get_driver.add_argument(
        "--chrome-binary",
        type=str,
        help="Optional path to a Chrome/Chromium binary. Falls back to $HTML2PDF4DOC_CHROME_BINARY, then auto-detection.",
    )

    #
    # Print command.
    #
    command_parser_print = command_subparsers.add_parser(
        "print",
        help="Main print command",
        description="",
    )
    command_parser_print.add_argument(
        "--chromedriver",
        type=str,
        help="Optional chromedriver path. Downloaded if not given.",
    )
    command_parser_print.add_argument(
        "--cache-dir",
        type=str,
        help="Optional path to a cache directory whereto the ChromeDriver is downloaded.",
    )
    command_parser_print.add_argument(
        "--disable-ssl-check",
        action="store_true",
        help=(
            "Disables SSL certificate verification for HTTP downloads. "
            "By default SSL certificate verification is enabled."
        ),
    )
    command_parser_print.add_argument(
        "--page-load-timeout",
        # 10 minutes should be enough to print even the largest documents.
        type=IntRange(0, 10 * 60),
        default=2 * 60,
        help=(
            "How long shall html2pdf4doc Python driver wait while the "
            "Chrome Driver is printing a given HTML page to PDF. "
            "This is mainly driven by the time it takes for Chrome to open an "
            "HTML file, load it, and let HTML2PDF4Doc.js finish its job. "
            "Allowed range: %(type)s seconds, default: %(default)s seconds."
        ),
    )
    command_parser_print.add_argument(
        "--debug",
        action="store_true",
        help=(
            f"Enables ChromeDriver logging to a file: "
            f"{PATH_TO_CHROME_DRIVER_DEBUG_LOG}."
        ),
    )
    command_parser_print.add_argument(
        "--strict",
        action="store_true",
        help=(
            "Enables Strict mode. In this mode, the library always performs a "
            "validation of printed pages and raises a runtime error if the "
            "validation fails. Without the Strict mode enabled, only a warning "
            "message is printed and the execution continues."
        ),
    )
    command_parser_print.add_argument(
        "--chrome-binary",
        type=str,
        help="Optional path to a Chrome/Chromium binary. Falls back to $HTML2PDF4DOC_CHROME_BINARY, then auto-detection.",
    )
    command_parser_print.add_argument(
        "--strict2",
        action="store_true",
        help=(
            "Enables Strict mode (level 2). In this mode, the library always performs a "
            "validation of console logs and raises a runtime error if there are "
            "error/warning/severe messages. Without the Strict (level 2) mode enabled, "
            "only a warning message is printed and the execution continues."
        ),
    )
    command_parser_print.add_argument(
        "paths", nargs="+", help="Paths to input HTML file."
    )

    args = parser.parse_args()

    chrome_binary: Optional[str] = args.chrome_binary or os.environ.get(
        "HTML2PDF4DOC_CHROME_BINARY"
    )

    chrome_driver_manager = ChromeDriverManager()

    path_to_cache_dir: str
    if args.command == "get_driver":
        path_to_cache_dir = (
            args.cache_dir if args.cache_dir is not None else DEFAULT_CACHE_DIR
        )

        path_to_chrome = chrome_driver_manager.get_chrome_driver(
            path_to_cache_dir,
            verify_ssl=not args.disable_ssl_check,
            chrome_binary=chrome_binary,
        )
        print(f"html2pdf4doc: ChromeDriver available at path: {path_to_chrome}")  # noqa: T201
        sys.exit(0)

    elif args.command == "print":
        paths: List[str] = args.paths

        page_load_timeout: int = args.page_load_timeout

        path_to_cache_dir = (
            args.cache_dir if args.cache_dir is not None else DEFAULT_CACHE_DIR
        )
        driver: webdriver.Chrome = create_webdriver(
            chrome_driver_manager,
            args.chromedriver,
            path_to_cache_dir,
            page_load_timeout,
            verify_ssl=not args.disable_ssl_check,
            debug=args.debug,
            chrome_binary=chrome_binary,
        )

        @atexit.register
        def exit_handler() -> None:
            print("html2pdf4doc: exit handler: quitting the ChromeDriver.")  # noqa: T201
            driver.quit()

        assert len(paths) % 2 == 0, (
            f"Expecting an even number of input/output path arguments: {paths}."
        )
        for current_pair_idx in range(0, len(paths), 2):
            path_to_input_html = paths[current_pair_idx]
            path_to_output_pdf = paths[current_pair_idx + 1]

            assert os.path.isfile(path_to_input_html), path_to_input_html

            path_to_output_pdf_dir = os.path.dirname(path_to_output_pdf)
            Path(path_to_output_pdf_dir).mkdir(parents=True, exist_ok=True)

            url = Path(os.path.abspath(path_to_input_html)).as_uri()

            pdf_bytes, page_count = get_pdf_from_html(
                driver=driver,
                url=url,
                strict_mode_2=args.strict2,
            )
            with open(path_to_output_pdf, "wb") as f:
                f.write(pdf_bytes)

            with measure_performance("html2pdf4doc: validating page count"):
                reader = PdfReader(path_to_output_pdf)
                if len(reader.pages) != page_count:
                    error_message = (
                        "An error occurred with the printed page. "
                        f"Page count mismatch: "
                        f"PDF pages = {len(reader.pages)}, "
                        f"html2pdf4doc pages = {page_count}. "
                        f"Please report this issue at: "
                        f"https://github.com/strictdoc-project/html2pdf4doc_python."
                    )
                    if args.strict:
                        raise RuntimeError(error_message)
                    else:
                        print("html2pdf4doc: warning: " + error_message)  # noqa: T201

    else:
        print("html2pdf4doc: unknown command.")  # noqa: T201
        sys.exit(HPDExitCode.GENERAL_ERROR)


def main() -> None:
    try:
        _main()
    except HPDError as error_:
        print("error: html2pdf4doc: " + str(error_), flush=True)  # noqa: T201
        sys.exit(error_.exit_code)


if __name__ == "__main__":
    main()
