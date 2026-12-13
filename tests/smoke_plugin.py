"""Check that the menu entry and the batch-dialog patch install, work and uninstall. Run with tests/run_in_qgis.sh."""
import sys
from pathlib import Path
from unittest.mock import MagicMock

from qgis.core import QgsApplication

app = QgsApplication([], True)
app.initQgis()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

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
action = ProviderContextMenuActions.actions[-1]
assert action.name == "Run in parallel…"
action.setData(None, None)
assert not action.isEnabled()
action.setData(QgsApplication.processingRegistry().algorithmById("native:buffer"), None)
assert action.isEnabled()
action.execute()
assert action.dialog.parallelrun_cores.value() == action.dialog.parallelrun_cores.maximum()
action.dialog.close()
plugin.unload()
assert action not in ProviderContextMenuActions.actions
assert BatchAlgorithmDialog.runAlgorithm is original_run

# old QGIS (no asMap): the plugin loads, says so, and patches nothing
from processing.gui.AlgorithmDialog import AlgorithmDialog
from parallelrun import compat
compat.HAS_WORKERS = False
old_iface = MagicMock()
old_plugin = parallelrun.classFactory(old_iface)
old_plugin.initGui()
old_iface.messageBar().pushMessage.assert_called_once()
assert BatchAlgorithmDialog.runAlgorithm is original_run
assert not hasattr(AlgorithmDialog.__init__, '__module__') or 'parallelrun' not in AlgorithmDialog.__init__.__module__
old_plugin.unload()
print("smoke test passed")
