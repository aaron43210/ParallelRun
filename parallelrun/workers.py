# worker processes: run one Processing job in its own qgis_process, or many jobs N at a time
import json
import os
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from qgis.core import QgsApplication, QgsProjUtils

from . import config

# how often a waiting worker checks for Cancel (seconds)
POLL_SECONDS = 0.2


def qgis_process_path():
    """Find the qgis_process program of the running QGIS."""
    # shortcut: looks next to the QGIS binary, then on PATH (macOS, Linux); Windows .bat lookup is still to do
    exe = os.path.join(QgsApplication.applicationDirPath(), 'qgis_process')
    if os.path.isfile(exe):
        return exe
    return shutil.which('qgis_process')


def worker_env():
    """Build the environment of a worker (qgis_process needs PROJ_DATA to find proj.db)."""
    env = dict(os.environ)
    env.setdefault('PROJ_DATA', os.pathsep.join(QgsProjUtils.searchPaths()))
    return env


def command_for(exe, alg_id):
    """Build the qgis_process command line for one algorithm."""
    command = [exe]
    # C++ algorithms start without Python and plugins: 0.44 s instead of 0.91 s
    provider_id = alg_id.split(':')[0]
    if provider_id in config.NO_PYTHON_PROVIDERS:
        command.append('--no-python')
        command.append('--skip-loading-plugins')
    command.extend(['run', alg_id, '-'])
    return command


def run_job(exe, alg_id, job, env, is_canceled=None):
    """Run one job in its own qgis_process and wait for it."""
    start = time.monotonic()
    process = subprocess.Popen(command_for(exe, alg_id), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, env=env)
    stdin_text = json.dumps(job)

    # wait for the worker, checking for Cancel between waits
    finished = False
    while not finished:
        try:
            out_text, err_text = process.communicate(stdin_text, timeout=POLL_SECONDS)
            finished = True
        except subprocess.TimeoutExpired:
            stdin_text = None  # the input was already sent
            if is_canceled is not None and is_canceled():
                process.terminate()
    seconds = time.monotonic() - start

    if is_canceled is not None and is_canceled():
        return False, 'cancelled', seconds
    try:
        answer = json.loads(out_text)
    except ValueError:
        answer = None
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
