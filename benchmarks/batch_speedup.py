# Benchmark: 8 Buffer jobs, run on 1, 2, 4 and 8 cores with the plugin's own workers
# run with tests/run_in_qgis.sh -u benchmarks/batch_speedup.py
import os
import sys
import tempfile
import time
from pathlib import Path

from qgis.core import QgsApplication

app = QgsApplication([], True)
app.initQgis()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import processing
from processing.core.Processing import Processing
from parallelrun import workers

JOBS = 8
POINTS_PER_JOB = 60000

Processing.initialize()
work_dir = tempfile.mkdtemp(prefix='parallelrun_bench_')

# make one point layer per job
jobs = []
for i in range(JOBS):
    points = os.path.join(work_dir, 'points' + str(i) + '.gpkg')
    processing.run('native:randompointsinextent', {'EXTENT': '0,100000,0,100000 [EPSG:3857]',
                   'POINTS_NUMBER': POINTS_PER_JOB, 'TARGET_CRS': 'EPSG:3857', 'OUTPUT': points})
    jobs.append({'inputs': {'INPUT': points, 'DISTANCE': 300, 'SEGMENTS': 30,
                            'OUTPUT': os.path.join(work_dir, 'out' + str(i) + '.gpkg')}})

# time the same jobs with more and more cores
one_core_seconds = None
for cores in (1, 2, 4, 8):
    start = time.monotonic()
    results = workers.run_jobs('native:buffer', jobs, cores)
    seconds = time.monotonic() - start
    for ok, answer, job_seconds in results:
        assert ok, answer
    if one_core_seconds is None:
        one_core_seconds = seconds
    print('cores:', cores, ' time:', format(seconds, '.2f'), 's  speedup:', format(one_core_seconds / seconds, '.2f'))
os._exit(0)
