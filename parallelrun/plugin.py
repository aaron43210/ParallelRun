from processing.gui.BatchAlgorithmDialog import BatchAlgorithmDialog
from processing.gui.ContextAction import ContextAction
from processing.gui.ProviderActions import ProviderContextMenuActions

from . import parallel_batch, single_dialog


class RunInParallelAction(ContextAction):
    """Toolbox right-click entry. Opens the batch dialog, which carries the Cores field."""

    def __init__(self, iface):
        super().__init__()
        self.name = "Run in parallel…"
        self.iface = iface
        self.dialog = None

    def isEnabled(self):
        return self.itemData is not None

    def execute(self):
        self.dialog = BatchAlgorithmDialog(self.itemData.create(), self.iface.mainWindow())
        self.dialog.parallelrun_cores.setValue(self.dialog.parallelrun_cores.maximum())
        self.dialog.show()


class ParallelRunPlugin:
    def __init__(self, iface):
        self.actions = [RunInParallelAction(iface)]

    def initGui(self):
        parallel_batch.install()
        single_dialog.install()
        ProviderContextMenuActions.registerProviderContextMenuActions(self.actions)

    def unload(self):
        ProviderContextMenuActions.deregisterProviderContextMenuActions(self.actions)
        parallel_batch.uninstall()
        single_dialog.uninstall()
