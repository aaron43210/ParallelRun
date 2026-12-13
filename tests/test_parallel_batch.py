"""Phase 0 acceptance: 8 native:buffer rows run in parallel from the batch dialog,
the event loop stays responsive, and outputs match a normal run. Run with tests/run_in_qgis.sh."""
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock

from qgis.core import QgsApplication, QgsVectorLayer

app = QgsApplication([], True)
app.initQgis()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import processing
from processing.core.Processing import Processing
from processing.gui.BatchAlgorithmDialog import BatchAlgorithmDialog
import parallelrun
from parallelrun import parallel_batch

Processing.initialize()
iface = MagicMock()
iface.mainWindow.return_value = None
plugin = parallelrun.classFactory(iface)
plugin.initGui()

N, CORES = 8, 8
tmp = Path(tempfile.mkdtemp(prefix="parallelrun_"))
params = {"DISTANCE": 300, "SEGMENTS": 30, "DISSOLVE": False}
for i in range(N):
    processing.run("native:randompointsinextent", {"EXTENT": "0,100000,0,100000 [EPSG:3857]", "POINTS_NUMBER": 60000,
                   "TARGET_CRS": "EPSG:3857", "OUTPUT": str(tmp / f"in{i}.gpkg")})

# normal run, one after another, as QGIS's own batch does
start = time.monotonic()
for i in range(N):
    processing.run("native:buffer", {**params, "INPUT": str(tmp / f"in{i}.gpkg"), "OUTPUT": str(tmp / f"seq{i}.gpkg")})
serial = time.monotonic() - start

dlg = BatchAlgorithmDialog(QgsApplication.processingRegistry().algorithmById("native:buffer"))
dlg.mainWidget().load_batch_file_3_40_version({"rows": [
    {"PARAMETERS": {**params, "INPUT": str(tmp / f"in{i}.gpkg")}, "OUTPUTS": {"OUTPUT": str(tmp / f"par{i}.gpkg")}}
    for i in range(N)]})
dlg.parallelrun_cores.setValue(CORES)

start = time.monotonic()
dlg.runAlgorithm()
assert parallel_batch._tasks, "no task was started"
last, worst_gap = time.monotonic(), 0.0
while parallel_batch._tasks:
    app.processEvents()
    now = time.monotonic()
    worst_gap, last = max(worst_gap, now - last), now
    time.sleep(0.01)
parallel = time.monotonic() - start


def features(path):
    layer = QgsVectorLayer(str(path), "", "ogr")
    assert layer.isValid(), path
    return sorted((f.attributes()[1:], f.geometry().asWkb().data()) for f in layer.getFeatures())


for i in range(N):
    assert features(tmp / f"par{i}.gpkg") == features(tmp / f"seq{i}.gpkg"), f"row {i} differs"

print(f"normal {serial:.2f} s, parallel on {CORES} cores {parallel:.2f} s, speedup {serial / parallel:.2f}x")
print(f"longest UI freeze while jobs ran: {worst_gap * 1000:.0f} ms")
assert worst_gap < 0.5, "main thread was blocked"
plugin.unload()
print("phase 0 test passed")
