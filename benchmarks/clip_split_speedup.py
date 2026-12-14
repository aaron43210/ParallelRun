# Benchmark: one Clip run on a big layer, normal run compared with the plugin's split run
# run with tests/run_in_qgis.sh -u benchmarks/clip_split_speedup.py
import os
import sys
import tempfile
import time
from pathlib import Path

from qgis.core import QgsApplication, QgsVectorLayer

app = QgsApplication([], True)
app.initQgis()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import processing
from processing.core.Processing import Processing
from processing.tools import dataobjects
from parallelrun import split_run

FEATURES = 300000
EXTENT = '0,100000,0,100000 [EPSG:3857]'

Processing.initialize()
work_dir = tempfile.mkdtemp(prefix='parallelrun_bench_')


def path_of(name):
    return os.path.join(work_dir, name + '.gpkg')


def make_points(name, count):
    processing.run('native:randompointsinextent', {'EXTENT': EXTENT, 'POINTS_NUMBER': count,
                   'TARGET_CRS': 'EPSG:3857', 'OUTPUT': path_of(name)})


# make the input
make_points('points', FEATURES)
processing.run('native:buffer', {'INPUT': path_of('points'), 'DISTANCE': 150, 'SEGMENTS': 8,
                                 'OUTPUT': path_of('polygons')})
make_points('overlay_points', 300)
processing.run('native:buffer', {'INPUT': path_of('overlay_points'), 'DISTANCE': 3000, 'SEGMENTS': 30,
                                 'OUTPUT': path_of('overlay')})
parameters = {'INPUT': path_of('polygons'), 'OVERLAY': path_of('overlay')}

# normal run
parameters['OUTPUT'] = path_of('normal')
start = time.monotonic()
processing.run('native:clip', parameters, context=dataobjects.createContext())
normal_seconds = time.monotonic() - start
print('features:', FEATURES, ' normal run:', format(normal_seconds, '.2f'), 's')

# split run, with the 1% sample and the merge counted in
alg = QgsApplication.processingRegistry().algorithmById('native:clip')
for cores in (4, 8):
    parameters['OUTPUT'] = path_of('split' + str(cores))
    start = time.monotonic()
    plan, reason = split_run.make_plan(alg, parameters, dataobjects.createContext(), cores)
    if plan is None:
        print('cores:', cores, ' not split:', reason)
        continue
    split_run.run_plan('native:clip', plan)
    seconds = time.monotonic() - start
    same = (QgsVectorLayer(path_of('split' + str(cores))).featureCount()
            == QgsVectorLayer(path_of('normal')).featureCount())
    print('cores:', cores, ' time:', format(seconds, '.2f'), 's  speedup:',
          format(normal_seconds / seconds, '.2f'), ' same feature count:', same)
os._exit(0)
