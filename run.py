import argparse
import fnmatch
import hashlib
import logging
import math
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from threading import Lock
import time
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError, ProtocolError, ReadTimeoutError
from urllib3.util.retry import Retry
from pathvalidate import sanitize_filename
import shutil
from rich.console import Console
from rich.logging import RichHandler
from rich.markup import escape
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)
from rich.table import Table


console = Console(highlight=False, log_path=False)

logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    handlers=[RichHandler(console=console, show_path=False, markup=False, rich_tracebacks=True)],
)
logger = logging.getLogger("GoFile")
# urllib3 logs every retry as a long warning; retries are reported through the UI instead.
logging.getLogger("urllib3").setLevel(logging.ERROR)

CHUNK_SIZE = 65536
MAX_RETRIES = 3
REQUEST_TIMEOUT = (10, 30)
DOWNLOAD_TIMEOUT = (10, 60)


class GoFileError(Exception):
    pass


def _human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000  # decimal units, matching rich's progress columns


def _describe_failure(error=None, response=None) -> str:
    if response is not None:
        return f"HTTP {response.status}"
    if isinstance(error, ConnectTimeoutError):
        return "connection timed out"
    if isinstance(error, ReadTimeoutError):
        return "server stopped responding"
    if isinstance(error, NewConnectionError):
        return "connection refused or DNS failure"
    if isinstance(error, ProtocolError):
        return "connection dropped"
    return type(error).__name__ if error else "unknown error"


class UI:
    """Spinner for the current step, plus timestamped event lines above it."""

    def __init__(self):
        self._status = None
        self._text = ""
        self._lock = Lock()

    @contextmanager
    def step(self, text: str):
        # Steps can nest (a listing that refreshes the token); the inner one just swaps the text.
        if self._status is not None:
            outer = self._text
            self._set(text)
            try:
                yield
            finally:
                self._set(outer)
            return
        self._text = text
        with console.status(text, spinner="dots") as status:
            self._status = status
            try:
                yield
            finally:
                self._status = None

    def _set(self, text: str):
        self._text = text
        if self._status is not None:
            self._status.update(text)

    def info(self, msg: str):
        console.log(msg)

    def retry(self, attempt: int, host: str, reason: str, wait: float):
        when = f", retrying in {wait:.0f}s" if wait >= 1 else ", retrying"
        msg = f"[yellow]{escape(host)}: {reason} (attempt {attempt}/{MAX_RETRIES + 1} failed{when})[/]"
        with self._lock:
            console.log(msg)
            if self._status is not None:
                self._status.update(f"{self._text} [yellow]retry {attempt}/{MAX_RETRIES}[/]")


ui = UI()


class _ReportingRetry(Retry):
    """Retry that tells the UI about each failed attempt instead of retrying silently."""

    def increment(self, method=None, url=None, response=None, error=None, _pool=None, _stacktrace=None):
        new = super().increment(method, url, response, error, _pool, _stacktrace)
        host = getattr(_pool, "host", None) or "gofile.io"
        ui.retry(len(new.history), host, _describe_failure(error, response), new.get_backoff_time())
        return new


def _create_session():
    session = requests.Session()
    retry = _ReportingRetry(
        total=MAX_RETRIES,
        backoff_factor=1,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=None,  # also retry POST /accounts
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _display_name(dest: str, width: int = 40) -> str:
    basename = os.path.basename(dest)
    if len(basename) > width:
        keep = (width - 1) // 2
        return basename[:keep] + "…" + basename[-keep:]
    return basename


class File:
    def __init__(self, link: str, dest: str, size: int):
        self.size = size
        self.link = link
        self.dest = dest

    def __str__(self):
        return f"{self.dest} ({self.link})"


class _Stopped(Exception):
    pass


class Downloader:
    def __init__(self, token):
        self.token = token
        self.session = _create_session()
        self.stop = threading.Event()
        self.progress = None
        self.total_task = None

    def _stream(self, link, headers, path, advance):
        with self.session.get(link, headers=headers, stream=True, timeout=DOWNLOAD_TIMEOUT) as r:
            r.raise_for_status()
            with open(path, "ab") as f:
                for chunk in r.iter_content(chunk_size=CHUNK_SIZE):
                    if self.stop.is_set():
                        raise _Stopped()
                    if chunk:
                        f.write(chunk)
                        advance(len(chunk))

    def _download_range(self, link, start, end, temp_file, advance):
        existing_size = os.path.getsize(temp_file) if os.path.exists(temp_file) else 0
        range_start = start + existing_size
        if range_start > end:
            return
        headers = {
            "Cookie": f"accountToken={self.token}",
            "Range": f"bytes={range_start}-{end}"
        }
        self._stream(link, headers, temp_file, advance)

    def _merge_temp_files(self, temp_dir, dest, num_threads):
        with open(dest, "wb") as outfile:
            for i in range(num_threads):
                temp_file = os.path.join(temp_dir, f"part_{i}")
                with open(temp_file, "rb") as f:
                    shutil.copyfileobj(f, outfile)
                os.remove(temp_file)
        shutil.rmtree(temp_dir)

    def run(self, files: list, num_threads: int = 1) -> dict:
        """Download files one after another with a live progress display. Returns a summary."""
        result = {"done": [], "skipped": [], "failed": [], "bytes": 0, "started": time.time()}
        self.progress = Progress(
            SpinnerColumn(),
            TextColumn("{task.description}"),
            BarColumn(bar_width=30),
            TaskProgressColumn(),
            DownloadColumn(),
            TransferSpeedColumn(),
            TimeRemainingColumn(),
            console=console,
        )
        total_size = sum(f.size for f in files)
        with self.progress:
            self.total_task = self.progress.add_task(self._total_label(0, len(files)), total=total_size)
            for n, file in enumerate(files, 1):
                status, info = self.download(file, num_threads, n, len(files))
                result[status].append((file, info))
                self.progress.update(self.total_task, description=self._total_label(n, len(files)))
        result["elapsed"] = time.time() - result["started"]
        return result

    @staticmethod
    def _total_label(done: int, count: int) -> str:
        return f"[bold]Total[/] [dim]{done}/{count} files[/]"

    def download(self, file: File, num_threads: int = 1, n: int = 1, count: int = 1):
        total_size = file.size
        link = file.link
        dest = file.dest
        temp_dir = dest + "_parts"
        name = escape(_display_name(dest))

        if os.path.exists(dest) and os.path.getsize(dest) == total_size:
            self.progress.advance(self.total_task, total_size)
            console.log(f"[dim]- {name} already downloaded ({_human_size(total_size)}), skipped[/]")
            return "skipped", None

        conn = f" [dim]×{num_threads}[/]" if num_threads > 1 else ""
        task = self.progress.add_task(f"[cyan]{n}/{count}[/] {name}{conn}", total=total_size)
        lock = Lock()
        session_bytes = [0]

        def advance(nbytes, count_as_new=True):
            with lock:
                self.progress.advance(task, nbytes)
                self.progress.advance(self.total_task, nbytes)
                if count_as_new:
                    session_bytes[0] += nbytes

        try:
            os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
            if num_threads == 1:
                temp_file = dest + ".part"
                downloaded_bytes = os.path.getsize(temp_file) if os.path.exists(temp_file) else 0
                if downloaded_bytes:
                    advance(downloaded_bytes, count_as_new=False)
                    console.log(f"[dim]  resuming {name} from {_human_size(downloaded_bytes)}[/]")
                headers = {
                    "Cookie": f"accountToken={self.token}",
                    "Range": f"bytes={downloaded_bytes}-"
                }
                self._stream(link, headers, temp_file, advance)
                os.rename(temp_file, dest)
            else:
                if os.path.exists(dest + ".part"):
                    os.remove(dest + ".part")

                check_file = os.path.join(temp_dir, "num_threads")
                if os.path.exists(temp_dir):
                    prev_num_threads = None
                    if os.path.exists(check_file):
                        with open(check_file) as f:
                            prev_num_threads = int(f.read())
                    if prev_num_threads is None or prev_num_threads != num_threads:
                        shutil.rmtree(temp_dir)

                if not os.path.exists(temp_dir):
                    os.makedirs(temp_dir, exist_ok=True)
                    with open(check_file, "w") as f:
                        f.write(str(num_threads))

                part_size = math.ceil(total_size / num_threads)

                downloaded_bytes = 0
                for i in range(num_threads):
                    part_file = os.path.join(temp_dir, f"part_{i}")
                    if os.path.exists(part_file):
                        downloaded_bytes += os.path.getsize(part_file)
                if downloaded_bytes:
                    advance(downloaded_bytes, count_as_new=False)
                    console.log(f"[dim]  resuming {name} from {_human_size(downloaded_bytes)}[/]")

                executor = ThreadPoolExecutor(max_workers=num_threads)
                try:
                    futures = []
                    for i in range(num_threads):
                        start = i * part_size
                        end = min(start + part_size - 1, total_size - 1)
                        temp_file = os.path.join(temp_dir, f"part_{i}")
                        futures.append(executor.submit(self._download_range, link, start, end, temp_file, advance))
                    for future in as_completed(futures):
                        future.result()
                except BaseException:
                    # stop the other connections instead of waiting for them to finish
                    self.stop.set()
                    executor.shutdown(wait=False, cancel_futures=True)
                    raise
                executor.shutdown()

                self.progress.update(task, description=f"[cyan]{n}/{count}[/] {name} [dim]merging parts…[/]")
                self._merge_temp_files(temp_dir, dest, num_threads)

            self.progress.remove_task(task)
            console.log(f"[green]✓[/] {name} [dim]{_human_size(total_size)}[/]")
            return "done", session_bytes[0]
        except (KeyboardInterrupt, _Stopped):
            self.stop.set()
            self.progress.remove_task(task)
            raise KeyboardInterrupt()
        except Exception as e:
            self.progress.remove_task(task)
            reason = _describe_exception(e)
            console.log(f"[red]✗ {name}: {escape(reason)}[/]")
            logger.debug("download failed: %s (%s)", dest, link, exc_info=True)
            return "failed", reason


def _describe_exception(e: Exception) -> str:
    if isinstance(e, requests.exceptions.HTTPError) and e.response is not None:
        return f"HTTP {e.response.status_code} {e.response.reason}"
    if isinstance(e, requests.exceptions.ConnectionError):
        inner = getattr(e.args[0], "reason", None) if e.args else None
        return f"could not connect ({_describe_failure(inner)}) after {MAX_RETRIES + 1} attempts"
    if isinstance(e, requests.exceptions.Timeout):
        return "timed out"
    return str(e) or type(e).__name__


class GoFileMeta(type):
    _instances = {}

    def __call__(cls, *args, **kwargs):
        if cls not in cls._instances:
            instance = super().__call__(*args, **kwargs)
            cls._instances[cls] = instance
        return cls._instances[cls]


class GoFile(metaclass=GoFileMeta):
    def __init__(self) -> None:
        self.token = ""
        self.xwt = ""
        self.lock = Lock()
        self.xbl = "en"
        self.user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36 Edg/147.0.0.0"
        self.session = _create_session()

    def update_token(self, force: bool = False) -> None:
        if self.token == "" or force:
            with ui.step("Connecting to gofile.io…"):
                resp = self.session.post(
                    "https://api.gofile.io/accounts",
                    headers={"User-Agent": self.user_agent},
                    timeout=REQUEST_TIMEOUT,
                )
            try:
                data = resp.json()
            except ValueError:
                raise GoFileError(f"cannot get token: HTTP {resp.status_code}: {resp.text[:300]}")
            if data["status"] == "ok":
                self.token = data["data"]["token"]

                time_slot = int(time.time()) // 14400
                raw = f"{self.user_agent}::{self.xbl}::{self.token}::{time_slot}::5d4f7g8sd45fsd"
                self.xwt = hashlib.sha256(raw.encode()).hexdigest()
                logger.debug(f"updated xwt: {self.xwt}")
                logger.debug(f"updated token: {self.token}")
                ui.info("[green]✓[/] Connected to gofile.io (guest account)")
            else:
                raise GoFileError(f"cannot get token: HTTP {resp.status_code}: {data}")

    def execute(
        self,
        output_dir: str,
        content_id: str = None,
        url: str = None,
        password: str = None,
        proxy: str = None,
        num_threads: int = 1,
        includes: list[str] = None,
        excludes: list[str] = None) -> None:
        if proxy is not None:
            ui.info(f"Using proxy {escape(proxy)}")
            os.environ['HTTP_PROXY'] = proxy
            os.environ['HTTPS_PROXY'] = proxy
        else:
            os.environ.pop('HTTP_PROXY', None)
            os.environ.pop('HTTPS_PROXY', None)

        files = self.get_files(output_dir, content_id, url, password, includes, excludes)
        if not files:
            console.print("[yellow]Nothing to download.[/]")
            return

        total = sum(f.size for f in files)
        location = os.path.commonpath([os.path.dirname(os.path.abspath(f.dest)) for f in files])
        console.print(
            f"\n[bold]{len(files)} file{'s' if len(files) != 1 else ''}[/] ({_human_size(total)}) "
            f"→ {escape(location)}"
            + (f"  [dim]{num_threads} connections per file[/]" if num_threads > 1 else "")
        )
        result = Downloader(token=self.token).run(files, num_threads=num_threads)
        _print_summary(result, location)

    def is_included(self, filename: str, includes: list[str]) -> bool:
        if len(includes) == 0:
            return True
        return any(fnmatch.fnmatch(filename, pattern) for pattern in includes)

    def is_excluded(self, filename: str, excludes: list[str]) -> bool:
        if len(excludes) == 0:
            return False
        return any(fnmatch.fnmatch(filename, pattern) for pattern in excludes)

    def _fetch_content(self, content_id: str, password: str = None) -> dict:
        with ui.step(f"Fetching listing for {content_id}…"):
            return self._fetch_content_inner(content_id, password)

    def _fetch_content_inner(self, content_id: str, password: str = None) -> dict:
        # gofile expects the SHA-256 of the password, not the password itself
        params = {"password": hashlib.sha256(password.encode()).hexdigest()} if password else None
        for attempt in range(2):
            resp = self.session.get(
                f"https://api.gofile.io/contents/{content_id}",
                params=params,
                headers={
                    'User-Agent': self.user_agent,
                    "Authorization": "Bearer " + self.token,
                    'X-BL': self.xbl,
                    "X-Website-Token": self.xwt,
                },
                timeout=REQUEST_TIMEOUT,
            )
            try:
                data = resp.json()
            except ValueError:
                raise GoFileError(f"listing {content_id} failed: HTTP {resp.status_code}: {resp.text[:300]}")
            if data["status"] == "ok":
                return data
            if attempt == 0:
                logger.warning(f"API error (status={data['status']}), refreshing token and retrying")
                self.update_token(force=True)
        return data

    def get_files(
            self, output_dir: str,
            content_id: str = None,
            url: str = None,
            password: str = None,
            includes: list[str] = None,
            excludes: list[str] = None) -> list[File]:
        if includes is None:
            includes = []
        if excludes is None:
            excludes = []
        files = list()
        if content_id is not None:
            self.update_token()
            data = self._fetch_content(content_id, password)
            if data["status"] == "ok":
                if data["data"].get("passwordStatus", "passwordOk") == "passwordOk":
                    if data["data"]["type"] == "folder":
                        dirname = data["data"]["name"]
                        children = data["data"]["children"]
                        n_folders = sum(1 for c in children.values() if c["type"] == "folder")
                        ui.info(
                            f"[blue]📁[/] {escape(dirname)} [dim]{len(children) - n_folders} files"
                            + (f", {n_folders} folders" if n_folders else "") + "[/]"
                        )
                        output_dir = os.path.join(output_dir, sanitize_filename(dirname))
                        for (id, child) in data["data"]["children"].items():
                            if child["type"] == "folder":
                                folder_files = self.get_files(output_dir=output_dir, content_id=id, password=password, includes=includes, excludes=excludes)
                                files.extend(folder_files)
                            else:
                                filename = child["name"]
                                if self.is_included(filename, includes) and not self.is_excluded(filename, excludes):
                                    files.append(File(
                                        size=child["size"],
                                        link=child["link"],
                                        dest=os.path.join(output_dir, sanitize_filename(filename))))
                    else:
                        filename = data["data"]["name"]
                        if self.is_included(filename, includes) and not self.is_excluded(filename, excludes):
                            files.append(File(
                                size=data["data"]["size"],
                                link=data["data"]["link"],
                                dest=os.path.join(output_dir, sanitize_filename(filename))))
                else:
                    logger.error(f"invalid password ({data['data'].get('passwordStatus')}); pass it with -p")
            else:
                logger.error(f"API request failed for content {content_id}: {data.get('status')}")
        elif url is not None:
            if url.startswith("https://gofile.io/d/"):
                files = self.get_files(output_dir=output_dir, content_id=url.split("/")[-1], password=password, includes=includes, excludes=excludes)
            else:
                logger.error(f"invalid url: {url}")
        else:
            logger.error("invalid parameters")
        return files


def _print_summary(result: dict, location: str) -> None:
    done, skipped, failed = result["done"], result["skipped"], result["failed"]
    elapsed = result["elapsed"]
    new_bytes = sum(b for _, b in done)
    table = Table.grid(padding=(0, 2))
    table.add_column(justify="right")
    table.add_column()
    if done:
        speed = f", avg {_human_size(new_bytes / elapsed)}/s" if elapsed > 0 else ""
        table.add_row("[green]Downloaded[/]", f"{len(done)} ({_human_size(new_bytes)} in {elapsed:.0f}s{speed})")
    if skipped:
        table.add_row("[dim]Skipped[/]", f"{len(skipped)} already complete")
    if failed:
        table.add_row("[red]Failed[/]", str(len(failed)))
        for file, reason in failed:
            table.add_row("", f"[red]✗[/] {escape(os.path.basename(file.dest))}: {escape(reason)}")
    table.add_row("[dim]Saved to[/]", escape(location))
    console.print()
    console.print(table)
    if failed:
        console.print("[dim]Run the same command again to retry; finished files are skipped and partial ones resume.[/]")


def _friendly_error(e: Exception) -> str:
    if isinstance(e, requests.exceptions.ConnectionError):
        host = urlparse(e.request.url).hostname if getattr(e, "request", None) is not None else "gofile.io"
        return (
            f"Couldn't reach {host}: {_describe_exception(e)}.\n"
            "gofile may be down, or blocking or rate-limiting your IP. "
            "Try again in a while, or use a proxy with -x host:port."
        )
    return _describe_exception(e)

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("url", nargs='?', default=None, help="url to process (if not using -f)")
    group.add_argument("-f", type=str, dest="file", help="local file to process")
    parser.add_argument("-t", type=int, dest="num_threads", help="number of threads (default: 1)")
    parser.add_argument("-d", type=str, dest="dir", help="output directory")
    parser.add_argument("-p", type=str, dest="password", help="password")
    parser.add_argument("-x", type=str, dest="proxy", help="proxy server (format: ip/host:port)")
    parser.add_argument("-i", action="append", dest="includes", help="included files (supporting wildcard *)")
    parser.add_argument("-e", action="append", dest="excludes", help="excluded files (supporting wildcard *)")
    parser.add_argument("-v", action="store_true", dest="verbose", help="verbose output (debug logging)")
    args = parser.parse_args()
    if args.verbose:
        logger.setLevel(logging.DEBUG)
    try:
        num_threads = args.num_threads if args.num_threads is not None else 1
        output_dir = args.dir if args.dir is not None else "./output"
        if args.file is not None:
            if os.path.exists(args.file):
                with open(args.file) as f:
                    for line in f:
                        line = line.strip()
                        if line == "" or line.startswith("#"):
                            continue
                        console.rule(escape(line))
                    GoFile().execute(
                            output_dir=output_dir,
                            url=line,
                            password=args.password,
                            proxy=args.proxy,
                            num_threads=num_threads,
                            includes=args.includes,
                            excludes=args.excludes)
            else:
                logger.error(f"file not found: {args.file}")
        else:
            GoFile().execute(
                output_dir=output_dir,
                url=args.url,
                password=args.password,
                proxy=args.proxy,
                num_threads=num_threads,
                includes=args.includes,
                excludes=args.excludes)
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted.[/] Partial downloads are kept; run the same command again to resume.")
        sys.exit(130)
    except (GoFileError, requests.exceptions.RequestException) as e:
        console.print(f"[red]✗ {escape(_friendly_error(e))}[/]")
        logger.debug("details", exc_info=True)
        sys.exit(1)
