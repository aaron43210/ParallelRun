# worker processes: run one Processing job in its own qgis_process, or many jobs N at a time
#
# 'nosec B603' in this plugin: Bandit flags every subprocess call with B603, also the safe ones.
# the arguments here are only fixed options, tool ids and process numbers, passed as a list without
# shell=True. what the user types in a dialog goes to the worker as JSON, never on the command line.
import json
import locale
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from osgeo import gdal
from qgis.core import QgsApplication, QgsProjUtils

# how often a waiting worker checks for Cancel (seconds)
POLL_SECONDS = 0.2

# a cancelled worker gets this long to stop by itself before it is killed (seconds)
STOP_GRACE_SECONDS = 3


class Cancelled(Exception):
    """The user pressed Cancel."""


class RunNormally(Exception):
    """Workers would give another result than QGIS itself, so the normal run must do it."""


def _candidate_folders():
    # where qgis_process can live: next to QGIS (macOS, Linux), in its bin folder,
    # or two levels up in OSGeo4W's bin folder (Windows), then everything on PATH
    app_dir = QgsApplication.applicationDirPath()
    prefix = QgsApplication.prefixPath()
    folders = [app_dir, os.path.join(prefix, 'bin'), os.path.join(prefix, '..', '..', 'bin')]
    for folder in os.environ.get('PATH', '').split(os.pathsep):
        folders.append(folder)
    return folders


def _candidate_names():
    # Windows installs a .bat that sets up the environment first, so try those before the .exe
    if os.name == 'nt':
        return ['qgis_process-qgis-ltr.bat', 'qgis_process-qgis.bat', 'qgis_process-qgis-dev.bat',
                'qgis_process.exe']
    return ['qgis_process']


_found_path = []  # remembered after the first search


def qgis_process_path():
    """Find the qgis_process program of the running QGIS on any system."""
    if _found_path:
        return _found_path[0]
    for folder in _candidate_folders():
        for name in _candidate_names():
            path = os.path.normpath(os.path.join(folder, name))
            if os.path.isfile(path):
                _found_path.append(path)
                return path
    return None


def no_window_flags():
    """Extra Popen arguments: on Windows, no console window pops up for each worker."""
    if os.name == 'nt':
        return {'creationflags': subprocess.CREATE_NO_WINDOW}
    return {'start_new_session': True}  # own process group, so Cancel can stop its children too


def stop_process(process, force=False):
    """Stop a worker and everything it started (GDAL tools start their own programs)."""
    if os.name == 'nt':
        # ending only the .bat would leave the real worker running. the full path makes sure
        # it is the taskkill of Windows, not another program with the same name
        taskkill = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32', 'taskkill.exe')
        subprocess.run([taskkill, '/T', '/F', '/PID', str(process.pid)], capture_output=True,  # nosec B603
                       **no_window_flags())
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass  # it already ended


def read_answer(out_text):
    """The JSON object qgis_process printed, even when a plugin printed other text before it."""
    try:
        return json.loads(out_text)
    except ValueError:
        pass
    # try from each line that starts with '{', last one first
    decoder = json.JSONDecoder()
    lines = out_text.splitlines(True)
    position = len(out_text)
    for line in reversed(lines):
        position = position - len(line)
        if line.lstrip().startswith('{'):
            try:
                answer, end = decoder.raw_decode(out_text, position + len(line) - len(line.lstrip()))
                return answer
            except ValueError:
                continue
    return None


def worker_env():
    """Build the environment of a worker: the same as QGIS, plus where PROJ and GDAL keep their data."""
    env = dict(os.environ)
    # qgis_process started from a plugin may not find proj.db without this
    env.setdefault('PROJ_DATA', os.pathsep.join(QgsProjUtils.searchPaths()))
    gdal_data = gdal.GetConfigOption('GDAL_DATA')
    if gdal_data:
        env.setdefault('GDAL_DATA', gdal_data)
    if sys.platform == 'darwin':
        # a worker needs no window. without this, macOS shows a QGIS icon in the Dock for each one
        env['QT_QPA_PLATFORM'] = 'offscreen'
    return env


def system_text_is_utf8():
    """True when the text encoding of this system is UTF-8. workers write files with it."""
    if os.name == 'nt':
        return False  # Windows uses an old code page that does not hold every letter
    if sys.platform == 'darwin':
        return True
    return locale.getpreferredencoding(False).lower().replace('-', '') == 'utf8'


def flush_to_disk(path):
    """Wait until a result file is really on the disk. call it in a background task only.
    old QGIS (3.24, 3.28) changes a GeoPackage to WAL mode when it opens it, and that waits for
    everything not yet written. without this, the QGIS window would do that waiting."""
    if not os.path.isfile(path):
        return  # a folder, or an output the tool did not write
    try:
        # 'with' closes the file automatically; 'rb+' because Windows flushes only writable files
        with open(path, 'rb+') as result_file:
            os.fsync(result_file.fileno())
    except OSError:
        pass  # read-only or locked: the file is complete, opening it just takes longer


def is_python_tool(alg_id):
    """True when the tool or its provider is written in Python (it then needs Python in the worker)."""
    alg = QgsApplication.processingRegistry().algorithmById(alg_id)
    if alg is None:
        return True  # unknown: keep Python, which is always safe
    # classes that come from QGIS's C++ libraries live in modules named qgis._core, qgis._analysis ...
    for obj in (alg, alg.provider()):
        if obj is not None and not type(obj).__module__.startswith('qgis._'):
            return True
    return False


# options that make a C++ tool start faster. older QGIS does not know all of them (3.34 stops
# with an error at --skip-loading-plugins), so the plugin reads the help text first
FAST_OPTIONS = ('--no-python', '--skip-loading-plugins')

_known_options = {}  # remembered after the first look: {program path: list of options}


def fast_options(exe):
    """The FAST_OPTIONS that this qgis_process knows."""
    if exe not in _known_options:
        help_text = subprocess.run([exe, '--help'], stdout=subprocess.PIPE,  # nosec B603
                                   stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace',
                                   env=worker_env(), **no_window_flags()).stdout
        known = []
        for option in FAST_OPTIONS:
            if option in help_text:
                known.append(option)
        _known_options[exe] = known
    return _known_options[exe]


def command_for(exe, alg_id):
    """Build the qgis_process command line for one algorithm."""
    command = [exe]
    # tools written in C++ start without Python and plugins (about half the start-up time)
    if not is_python_tool(alg_id):
        command.extend(fast_options(exe))
    command.extend(['run', alg_id, '-'])
    return command


def help_command(exe, alg_id):
    """Same worker start as command_for, but it only prints the tool's help (no input needed)."""
    command = command_for(exe, alg_id)
    return command[:-3] + ['help', alg_id]


# one shared count of busy cores for every run in this QGIS, so two dialogs that run at the
# same time cannot start more workers than the computer has cores
_cores_in_use = threading.BoundedSemaphore(os.cpu_count() or 1)


def run_job(exe, alg_id, job, env, is_canceled=None):
    """Run one job in its own qgis_process and wait for it.
    Returns: (ok, results dict or error text, seconds)."""
    # wait for a free core, checking for Cancel while waiting
    got_core = False
    while not got_core:
        if is_canceled is not None and is_canceled():
            return False, 'cancelled', 0.0  # a job still waiting when Cancel was pressed never starts
        got_core = _cores_in_use.acquire(timeout=POLL_SECONDS)
    try:
        return _run_job_now(exe, alg_id, job, env, is_canceled)
    finally:
        _cores_in_use.release()


def _run_job_now(exe, alg_id, job, env, is_canceled):
    # start the worker, send the job as JSON, and wait for it to end
    start = time.monotonic()
    # utf-8 both ways: file names with accents would break with the Windows default code page
    process = subprocess.Popen(command_for(exe, alg_id), stdin=subprocess.PIPE,  # nosec B603
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               encoding='utf-8', errors='replace', env=env, **no_window_flags())
    stdin_text = json.dumps(job)

    # wait for the worker, checking for Cancel between waits
    finished = False
    cancel_time = None
    while not finished:
        try:
            out_text, err_text = process.communicate(stdin_text, timeout=POLL_SECONDS)
            finished = True
        except subprocess.TimeoutExpired:
            stdin_text = None  # the input was already sent
            if is_canceled is not None and is_canceled():
                if cancel_time is None:
                    cancel_time = time.monotonic()
                    stop_process(process)
                elif time.monotonic() - cancel_time > STOP_GRACE_SECONDS:
                    stop_process(process, force=True)  # it ignored the polite stop
    seconds = time.monotonic() - start

    if is_canceled is not None and is_canceled():
        return False, 'cancelled', seconds
    answer = read_answer(out_text or '')
    if process.returncode != 0 or answer is None:
        error_text = (err_text or out_text).strip()
        return False, error_text[-2000:], seconds
    return True, answer.get('results', {}), seconds


def run_jobs(alg_id, jobs, cores, is_canceled=None, on_progress=None):
    """Run all jobs, never more than `cores` at the same time."""
    exe = qgis_process_path()
    if exe is None:
        raise RuntimeError('qgis_process was not found next to QGIS')
    env = worker_env()

    results = [None] * len(jobs)
    with ThreadPoolExecutor(max_workers=cores) as pool:
        # remember which job each future belongs to
        job_of = {}
        for i in range(len(jobs)):
            future = pool.submit(run_job, exe, alg_id, jobs[i], env, is_canceled)
            job_of[future] = i

        done_count = 0
        for future in as_completed(job_of):
            if future.cancelled():
                continue  # its result stays None, which means "not run"
            results[job_of[future]] = future.result()
            done_count = done_count + 1
            if on_progress is not None:
                on_progress(100 * done_count / len(jobs))
            if is_canceled is not None and is_canceled():
                for waiting in job_of:
                    waiting.cancel()  # jobs not yet started never start
    return results
