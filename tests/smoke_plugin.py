# Test: the menu entry and the batch dialog field install, work and uninstall
# run with tests/run_in_qgis.sh tests/smoke_plugin.py
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

from qgis.core import QgsApplication

app = QgsApplication([], True)
app.initQgis()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.append(str(Path(QgsApplication.pkgDataPath()) / 'python' / 'plugins'))  # for 'processing'

from parallelrun import compat
from processing.core.Processing import Processing
from processing.gui.BatchAlgorithmDialog import BatchAlgorithmDialog
from processing.gui.ProviderActions import ProviderContextMenuActions
import parallelrun

Processing.initialize()
original_run = BatchAlgorithmDialog.runAlgorithm
iface = MagicMock()
iface.mainWindow.return_value = None
plugin = parallelrun.classFactory(iface)
plugin.initGui()
if not compat.HAS_WORKERS:
    # a really old QGIS: the plugin says so and patches nothing
    iface.messageBar().pushMessage.assert_called_once()
    assert BatchAlgorithmDialog.runAlgorithm is original_run
    plugin.unload()
    print('smoke test passed, this QGIS is too old for workers')
    sys.exit(0)
if plugin.actions:  # QGIS 4.4 has another menu system, see plugin.py
    action = ProviderContextMenuActions.actions[-1]
    assert action.name == 'Run in parallel…'
    action.setData(None, None)
    assert not action.isEnabled()
    action.setData(QgsApplication.processingRegistry().algorithmById('native:buffer'), None)
    assert action.isEnabled()
    action.execute()
    assert action.dialog.parallelrun_cores.value() == action.dialog.parallelrun_cores.maximum()
    action.dialog.close()
dialog = BatchAlgorithmDialog(QgsApplication.processingRegistry().algorithmById('native:buffer'))
assert hasattr(dialog, 'parallelrun_cores'), 'the batch dialog has no Cores field'
plugin.unload()
assert not plugin.actions
assert BatchAlgorithmDialog.runAlgorithm is original_run

# old QGIS (no asMap): the plugin loads, says so, and patches nothing
AlgorithmDialog = compat.normal_dialog_class()
compat.HAS_WORKERS = False
old_iface = MagicMock()
old_plugin = parallelrun.classFactory(old_iface)
old_plugin.initGui()
old_iface.messageBar().pushMessage.assert_called_once()
assert BatchAlgorithmDialog.runAlgorithm is original_run
assert not hasattr(AlgorithmDialog.__init__, '__module__') or 'parallelrun' not in AlgorithmDialog.__init__.__module__
old_plugin.unload()
print('smoke test passed', flush=True)
# plain QGIS 3.24, 4.2 and 4.4 crash when Python ends after a batch dialog was open, also without
# this plugin, so skip QGIS's shutdown
os._exit(0)
