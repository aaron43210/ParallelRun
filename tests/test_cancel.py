# Test: Cancel stops running workers quickly and leaves no qgis_process behind
# run with tests/run_in_qgis.sh -u tests/test_cancel.py
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from qgis.core import QgsApplication

app = QgsApplication([], True)
app.initQgis()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.append(str(Path(QgsApplication.pkgDataPath()) / 'python' / 'plugins'))  # for 'processing'

import processing
from processing.core.Processing import Processing
from parallelrun import workers

Processing.initialize()
work_dir = tempfile.mkdtemp(prefix='parallelrun_cancel_')

# a job that takes several seconds: buffer many points with many segments
points = os.path.join(work_dir, 'points.gpkg')
processing.run('native:randompointsinextent', {'EXTENT': '0,100000,0,100000 [EPSG:3857]',
               'POINTS_NUMBER': 300000, 'TARGET_CRS': 'EPSG:3857', 'OUTPUT': points})
jobs = []
for i in range(4):
    jobs.append({'inputs': {'INPUT': points, 'DISTANCE': 50, 'SEGMENTS': 60,
                            'OUTPUT': os.path.join(work_dir, 'out' + str(i) + '.gpkg')}})

# cancel one second after the start
start = time.monotonic()


def cancel_after_one_second():
    return time.monotonic() - start > 1.0


results = workers.run_jobs('native:buffer', jobs, 2, cancel_after_one_second)
seconds = time.monotonic() - start
print('stopped after', format(seconds, '.1f'), 's; results:', [r if r is None else r[:2] for r in results])
assert seconds < 1.0 + workers.STOP_GRACE_SECONDS + 2, 'cancel took too long'

# no worker may still be running
time.sleep(0.5)
if os.name == 'nt':
    answer = subprocess.run(['tasklist', '/NH', '/FI', 'IMAGENAME eq qgis_process*'], capture_output=True, text=True)
    running = []
    for line in answer.stdout.splitlines():
        if 'qgis_process' in line:
            running.append(line)
else:
    answer = subprocess.run(['pgrep', '-f', 'qgis_process.*native:buffer'], capture_output=True, text=True)
    running = answer.stdout.split()
print('workers still running:', running)
assert running == []
print('cancel test passed', flush=True)
os._exit(0)
