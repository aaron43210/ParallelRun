# Test: Cores field in the batch dialog (run with tests/run_in_qgis.sh -u tests/test_parallel_batch.py)
#
#   Test 1: 8 Buffer rows on 8 cores give the same features as a normal run, QGIS stays usable
#           while they run, and "Load layers on completion" opens every result
#   Test 2: a row that needs the project runs the normal QGIS way
import faulthandler
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock

from qgis.core import Qgis, QgsApplication, QgsProject, QgsVectorLayer
from qgis.PyQt import sip

app = QgsApplication([], True)
app.initQgis()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.append(str(Path(QgsApplication.pkgDataPath()) / 'python' / 'plugins'))  # for 'processing'

import processing
from processing.core.Processing import Processing
from processing.gui.BatchAlgorithmDialog import BatchAlgorithmDialog
import parallelrun
from parallelrun import parallel_batch

ROWS = 8
CORES = 8
MAX_FREEZE_SECONDS = 0.5  # longer than this and the user feels it


def print_plugin_log(message, tag, level):
    # show what the plugin writes to its log panel, so a failed test explains itself
    if tag == 'Parallel Anything':
        print('  log:', message, flush=True)


QgsApplication.messageLog().messageReceived[str, str, Qgis.MessageLevel].connect(print_plugin_log)
Processing.initialize()
iface = MagicMock()
iface.mainWindow.return_value = None
plugin = parallelrun.classFactory(iface)
plugin.initGui()
registry = QgsApplication.processingRegistry()
work_dir = tempfile.mkdtemp(prefix='parallelrun_batch_')


def path_of(name, row):
    return os.path.join(work_dir, name + str(row) + '.gpkg')


def feature_rows(path):
    # sorted (attributes without fid, geometry) of every feature: equal lists mean equal layers
    layer = QgsVectorLayer(path, '', 'ogr')
    assert layer.isValid(), path
    rows = []
    for feature in layer.getFeatures():
        rows.append((str(feature.attributes()[1:]), feature.geometry().asWkb().data()))
    rows.sort()
    return rows


def open_batch(alg_id, rows):
    # build the batch dialog and fill its table, cell by cell so it works on every QGIS
    dialog = BatchAlgorithmDialog(registry.algorithmById(alg_id))
    panel = dialog.mainWidget()
    panel.clear()
    for row in range(len(rows)):
        panel.addRow()
        for name, value in rows[row]['PARAMETERS'].items():
            panel.wrappers[row][panel.parameter_to_column[name]].setParameterValue(value, dialog.processingContext())
        for name, value in rows[row]['OUTPUTS'].items():
            panel.tblParameters.cellWidget(row + 1, panel.parameter_to_column[name]).setValue(value)
    dialog.parallelrun_cores.setValue(CORES)
    return dialog


# make the input layers, one per row
for i in range(ROWS):
    processing.run('native:randompointsinextent', {'EXTENT': '0,100000,0,100000 [EPSG:3857]',
                   'POINTS_NUMBER': 60000, 'TARGET_CRS': 'EPSG:3857', 'OUTPUT': path_of('in', i)})

# Test 1: normal run, one row after another, as QGIS's own batch does
start = time.monotonic()
for i in range(ROWS):
    processing.run('native:buffer', {'INPUT': path_of('in', i), 'DISTANCE': 300, 'SEGMENTS': 30,
                                     'OUTPUT': path_of('normal', i)})
normal_seconds = time.monotonic() - start

# the same rows through the batch dialog
table = []
for i in range(ROWS):
    table.append({'PARAMETERS': {'INPUT': path_of('in', i), 'DISTANCE': 300, 'SEGMENTS': 30, 'DISSOLVE': False},
                  'OUTPUTS': {'OUTPUT': path_of('parallel', i)}})
dialog = open_batch('native:buffer', table)
dialog.mainWidget().checkLoadLayersOnCompletion.setChecked(True)

start = time.monotonic()
dialog.runAlgorithm()
assert parallel_batch._tasks, 'no task was started'
last = time.monotonic()
jobs_end = last
worst_freeze = 0.0
# wait for the jobs, then until every result layer is open (at most 60 seconds more)
while parallel_batch._tasks or (len(QgsProject.instance().mapLayers()) < ROWS and last - jobs_end < 60):
    faulthandler.dump_traceback_later(MAX_FREEZE_SECONDS)  # prints where the window stands still
    app.processEvents()
    faulthandler.cancel_dump_traceback_later()
    now = time.monotonic()
    if now - last > worst_freeze:
        worst_freeze = now - last
    last = now
    if parallel_batch._tasks:
        jobs_end = now
    time.sleep(0.01)
parallel_seconds = jobs_end - start

for i in range(ROWS):
    assert feature_rows(path_of('parallel', i)) == feature_rows(path_of('normal', i)), 'row ' + str(i + 1) + ' differs'
print('normal', format(normal_seconds, '.2f'), 's,', CORES, 'cores', format(parallel_seconds, '.2f'),
      's, speedup', format(normal_seconds / parallel_seconds, '.2f'))
print('longest freeze of the window:', format(worst_freeze * 1000, '.0f'), 'ms')
assert worst_freeze < MAX_FREEZE_SECONDS, 'the QGIS window was blocked'
loaded = len(QgsProject.instance().mapLayers())
print('layers opened in the project:', loaded)
assert loaded == ROWS, 'every result must be opened'

# Test 2: @project_title exists only inside this QGIS, so a worker would find nothing
QgsProject.instance().clear()
QgsProject.instance().setTitle('my map')
out_path = path_of('title', 0)
table = [{'PARAMETERS': {'INPUT': path_of('in', 0), 'EXPRESSION': "@project_title = 'my map'"},
          'OUTPUTS': {'OUTPUT': out_path}}]
dialog = open_batch('native:extractbyexpression', table)
dialog.runAlgorithm()
assert not parallel_batch._tasks, 'the normal batch must do this row'
start = time.monotonic()
# the dialog closes and deletes itself when the batch is done
while not sip.isdeleted(dialog) and not dialog.wasExecuted() and time.monotonic() - start < 30:
    app.processEvents()
    time.sleep(0.02)
print('features found with @project_title:', len(feature_rows(out_path)))
assert len(feature_rows(out_path)) == 60000

plugin.unload()
print('batch test passed', flush=True)
os._exit(0)  # skip QGIS's slow shutdown in this offscreen test
