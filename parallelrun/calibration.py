# machine numbers: measured on this computer, saved in the QGIS settings, better after every split run
#
# nothing here is tied to one machine. the two starting values below are only a first guess
# until the first split run on this computer replaces them.
#
# algorithm
#   Step 1: the first time a kind of worker is needed, start one ('qgis_process help <tool>'),
#           time it and read how much memory it used. save both.
#   Step 2: after every split run, compare the guess with what really happened and move the
#           saved speed numbers a little toward the truth.
import subprocess
import time

from qgis.core import Qgis, QgsSettings

from . import memory, workers

KEY = 'parallelrun/calibration/'

# first guesses, used until this computer has done one split run
STARTING_VALUES = {
    'efficiency': 0.9,                      # n workers finish about 0.9 * n times faster
    'merge_seconds_per_vertex': 4e-6 / 33,  # time to write one output vertex in the merge
}

# how much one new run moves a learned value (0 = never, 1 = only the last run counts)
LEARN_RATE = 0.3

# tools we already asked a worker about in this QGIS session: {tool id: True or False}
_worker_knows = {}


def _key(name):
    # kept per QGIS version, because start-up and speed change between releases
    return KEY + str(Qgis.QGIS_VERSION_INT) + '/' + name


def _kind(alg_id):
    # a worker for a C++ tool starts without Python, so it gets its own numbers
    if workers.is_python_tool(alg_id):
        return 'python'
    return 'fast'


def _measure(alg_id):
    # Step 1: start one worker, keep the fastest of two starts (the first one fills the disk cache)
    exe = workers.qgis_process_path()
    command = workers.help_command(exe, alg_id)
    best_seconds = None
    peak_bytes = None
    known = False
    for attempt in range(2):
        start = time.monotonic()
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,  # nosec B603
                                   env=workers.worker_env(), **workers.no_window_flags())
        process.communicate()
        seconds = time.monotonic() - start
        if process.returncode == 0:
            known = True
        if best_seconds is None or seconds < best_seconds:
            best_seconds = seconds
        peak_bytes = memory.peak_memory_of(process)
    return best_seconds, peak_bytes, known


def _saved_or_measured(alg_id, name):
    # read a saved number for this kind of worker
    settings = QgsSettings()
    full_name = _key(name + '_' + _kind(alg_id))
    saved = settings.value(full_name, None)
    if saved is not None:
        return float(saved)
    # the first time: measure both numbers
    seconds, peak_bytes, known = _measure(alg_id)
    settings.setValue(_key('start_seconds_' + _kind(alg_id)), seconds)
    if peak_bytes is None:
        peak_bytes = -1  # saved as "this system does not tell us", so we do not measure again
    settings.setValue(_key('worker_bytes_' + _kind(alg_id)), peak_bytes)
    _worker_knows[alg_id] = known
    return float(settings.value(full_name))


def worker_start_seconds(alg_id):
    """Seconds to start one worker for this kind of tool on this computer."""
    return _saved_or_measured(alg_id, 'start_seconds')


def worker_bytes(alg_id):
    """Memory one empty worker uses on this computer, or None when the system does not tell us."""
    saved = _saved_or_measured(alg_id, 'worker_bytes')
    if saved <= 0:
        return None
    return saved


def worker_knows_tool(alg_id):
    """True when a worker process can load this tool. tools from other plugins may only exist
    inside this QGIS (for example in a profile qgis_process does not read)."""
    if not workers.is_python_tool(alg_id):
        return True  # C++ tools are always there
    if alg_id not in _worker_knows:
        exe = workers.qgis_process_path()
        process = subprocess.run(workers.help_command(exe, alg_id), capture_output=True,  # nosec B603
                                 env=workers.worker_env(), **workers.no_window_flags())
        _worker_knows[alg_id] = process.returncode == 0
    return _worker_knows[alg_id]


def warm_up(task=None):
    """Measure the fast kind of worker in the background, so the first Run does not pause QGIS."""
    if workers.qgis_process_path() is not None:
        worker_start_seconds('native:buffer')  # any C++ tool gives the same numbers
    return True


def value(name):
    """A learned speed number for this computer, or its starting value."""
    return float(QgsSettings().value(_key(name), STARTING_VALUES[name]))


def learn(name, observed):
    """Move a saved number toward what a real run showed (kept within 10 times its start value)."""
    low = STARTING_VALUES[name] / 10
    high = STARTING_VALUES[name] * 10
    if observed < low:
        observed = low
    if observed > high:
        observed = high
    updated = value(name) * (1 - LEARN_RATE) + observed * LEARN_RATE
    QgsSettings().setValue(_key(name), updated)


def learn_from_run(plan):
    """Step 2: after a split run, update the speed numbers from what really happened."""
    # what is left after the start and the fixed work is the part the workers shared
    shared_seconds = plan.worker_seconds - plan.start_seconds - plan.fixed_seconds
    if shared_seconds > 0 and plan.feature_seconds > 0:
        learn('efficiency', plan.feature_seconds / (shared_seconds * plan.cores))
    if plan.output_vertices > 0 and plan.merge_seconds > 0:
        learn('merge_seconds_per_vertex', plan.merge_seconds / plan.output_vertices)


def forget():
    """Remove every saved number, so the next run measures again."""
    QgsSettings().remove(KEY)
    _worker_knows.clear()
