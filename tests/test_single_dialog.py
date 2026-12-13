# Test: Cores field in the normal dialog (run with tests/run_in_qgis.sh -u tests/test_single_dialog.py)
#
#   Test 1: the field shows only for tools that can use cores
#   Test 2: fid_ranges covers every fid once; add_gdal_threads adds the thread options
#   Test 3: a large Intersection run on 8 cores gives the same features as a normal run
#   Test 4: a small layer runs the normal way (no split)
#   Test 5: uninstall puts QGIS's own methods back
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock

from qgis.core import QgsApplication, QgsProject, QgsVectorLayer

app = QgsApplication([], True)
app.initQgis()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import processing
from processing.core.Processing import Processing
from processing.core.ProcessingConfig import ProcessingConfig
from processing.gui.AlgorithmDialog import AlgorithmDialog
import parallelrun
from parallelrun import single_dialog, split_run

Processing.initialize()
original_init = AlgorithmDialog.__init__
original_run = AlgorithmDialog.runAlgorithm
iface = MagicMock()
iface.mainWindow.return_value = None
plugin = parallelrun.classFactory(iface)
plugin.initGui()
registry = QgsApplication.processingRegistry()
work_dir = tempfile.mkdtemp(prefix='parallelrun_test_')


def open_dialog(alg_id):
    # build the dialog the same way QGIS does
    alg = registry.createAlgorithmById(alg_id)
    dialog = alg.createCustomParametersWidget(None)
    if dialog is None:
        dialog = AlgorithmDialog(alg)
    return dialog


def make_polygons(name, count, radius):
    # random points, buffered into polygons, saved as a GeoPackage
    points = os.path.join(work_dir, name + '_pts.gpkg')
    polygons = os.path.join(work_dir, name + '.gpkg')
    processing.run('native:randompointsinextent', {'EXTENT': '0,100000,0,100000 [EPSG:3857]',
                   'POINTS_NUMBER': count, 'TARGET_CRS': 'EPSG:3857', 'OUTPUT': points})
    processing.run('native:buffer', {'INPUT': points, 'DISTANCE': radius, 'SEGMENTS': 8, 'OUTPUT': polygons})
    return polygons


def feature_rows(path):
    # sorted (attributes without fid, geometry) of every feature: equal lists mean equal layers
    layer = QgsVectorLayer(path, '', 'ogr')
    assert layer.isValid(), path
    rows = []
    for feature in layer.getFeatures():
        rows.append((str(feature.attributes()[1:]), feature.geometry().asWkb().data()))
    rows.sort()
    return rows


def run_dialog(dialog):
    # press Run and wait until our background task (if any) has finished
    start = time.monotonic()
    dialog.runAlgorithm()
    while single_dialog._tasks:
        app.processEvents()
        time.sleep(0.02)
    app.processEvents()
    return time.monotonic() - start


# Test 1: the field shows only where it can help
expected = {'native:buffer': True, 'native:intersection': True, 'native:clip': True,
            'gdal:warpreproject': True, 'native:dissolve': False, 'native:union': False,
            'gdal:hillshade': False, 'native:addautoincrementalfield': False}
for alg_id in expected:
    has_field = hasattr(open_dialog(alg_id), 'parallelrun_cores')
    print(alg_id, 'has Cores field:', has_field, flush=True)
    assert has_field == expected[alg_id], alg_id

# Test 2: helper functions
ranges = split_run.fid_ranges(1, 10, 3)
print('fid_ranges(1, 10, 3):', ranges)
assert ranges == [(0, 3), (3, 6), (6, 10)]
covered = []
for low, high in split_run.fid_ranges(5, 1004, 8):
    covered.extend(range(low + 1, high + 1))
assert covered == list(range(5, 1005)), 'every fid exactly once'
parameters = {'EXTRA': '-r near'}
single_dialog.add_gdal_threads(parameters, 8)
print('GDAL parameters:', parameters)
assert parameters == {'EXTRA': '-wo NUM_THREADS=8 -r near', 'MULTITHREADING': True}

# Test 3: large Intersection, normal vs 8 cores
ProcessingConfig.setSettingValue(ProcessingConfig.KEEP_DIALOG_OPEN, True)
big = make_polygons('big', 60000, 150)
overlay = make_polygons('overlay', 300, 3000)
normal_out = os.path.join(work_dir, 'normal.gpkg')
start = time.monotonic()
processing.run('native:intersection', {'INPUT': big, 'OVERLAY': overlay, 'OUTPUT': normal_out})
normal_seconds = time.monotonic() - start

split_out = os.path.join(work_dir, 'split.gpkg')
dialog = open_dialog('native:intersection')
dialog.setParameters({'INPUT': big, 'OVERLAY': overlay, 'OUTPUT': split_out})
dialog.parallelrun_cores.setValue(8)
split_seconds = run_dialog(dialog)
log_text = dialog.textLog.toPlainText() if hasattr(dialog, 'textLog') else ''
print('normal', format(normal_seconds, '.2f'), 's, 8 cores', format(split_seconds, '.2f'),
      's, speedup', format(normal_seconds / split_seconds, '.2f'), flush=True)
print('dialog results:', dialog.results())
assert dialog.results().get('OUTPUT') == split_out, 'the split path ran and finished'
assert feature_rows(split_out) == feature_rows(normal_out), 'split output differs from normal output'
print('split output equals normal output:', len(feature_rows(split_out)), 'features')

# Test 4: a small layer is not split
small = make_polygons('small', 500, 150)
small_out = os.path.join(work_dir, 'small_out.gpkg')
dialog = open_dialog('native:buffer')
dialog.setParameters({'INPUT': small, 'DISTANCE': 10, 'OUTPUT': small_out})
dialog.parallelrun_cores.setValue(8)
plan, reason = split_run.make_plan(dialog.algorithm(), {'INPUT': small, 'DISTANCE': 10, 'OUTPUT': small_out},
                                   dialog.processingContext(), 8)
print('small layer plan:', plan, '| reason:', reason)
assert plan is None

# Test 5: uninstall
plugin.unload()
assert AlgorithmDialog.__init__ is original_init and AlgorithmDialog.runAlgorithm is original_run
assert not hasattr(open_dialog('native:buffer'), 'parallelrun_cores')
print('single dialog test passed', flush=True)
os._exit(0)  # skip QGIS's slow shutdown in this offscreen test
