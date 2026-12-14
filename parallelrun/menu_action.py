# toolbox right-click entry "Run in parallel…"; it opens the batch dialog, which has the Cores field
from processing.gui.BatchAlgorithmDialog import BatchAlgorithmDialog
from processing.gui.ContextAction import ContextAction


class RunInParallelAction(ContextAction):
    def __init__(self, iface):
        super().__init__()
        self.name = 'Run in parallel…'
        self.iface = iface
        self.dialog = None

    def isEnabled(self):
        return self.itemData is not None

    def execute(self):
        self.dialog = BatchAlgorithmDialog(self.itemData.create(), self.iface.mainWindow())
        self.dialog.parallelrun_cores.setValue(self.dialog.parallelrun_cores.maximum())
        self.dialog.show()
