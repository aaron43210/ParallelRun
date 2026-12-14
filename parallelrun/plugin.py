# plugin start and stop: adds the Cores fields when QGIS loads the plugin, removes them on unload
from processing.gui.ContextAction import ContextAction
from processing.gui.ProviderActions import ProviderContextMenuActions
from qgis.core import QgsApplication, QgsTask

from . import compat, config

# methods our dialog code calls on QGIS's own dialogs; if one is missing we leave that dialog alone
NORMAL_DIALOG_METHODS = ('runAlgorithm', 'createFeedback', 'applyContextOverrides', 'mainWidget',
                         'cancelButton', 'blockControlsWhileRunning', 'clearProgress', 'setInfo',
                         'showLog', 'finish', 'flag_invalid_parameter_value', 'flag_invalid_output_extension')
BATCH_DIALOG_METHODS = ('runAlgorithm', 'mainWidget', 'processingContext', 'messageBar')


class RunInParallelAction(ContextAction):
    """Toolbox right-click entry. Opens the batch dialog, which carries the Cores field."""

    def __init__(self, iface):
        super().__init__()
        self.name = 'Run in parallel…'
        self.iface = iface
        self.dialog = None

    def isEnabled(self):
        return self.itemData is not None

    def execute(self):
        from processing.gui.BatchAlgorithmDialog import BatchAlgorithmDialog
        self.dialog = BatchAlgorithmDialog(self.itemData.create(), self.iface.mainWindow())
        self.dialog.parallelrun_cores.setValue(self.dialog.parallelrun_cores.maximum())
        self.dialog.show()


class ParallelRunPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.actions = []
        self.hooks = []  # modules we patched, so unload() undoes only those
        self.warm_up_task = None

    def initGui(self):
        # QGIS older than 3.24 can't run a tool in a separate process, so do nothing there
        if not compat.HAS_WORKERS:
            self.iface.messageBar().pushMessage(config.TAG, 'needs QGIS ' + compat.MIN_WORKING_VERSION
                                                + ' or newer. No Cores fields were added.', compat.level('Info'))
            return

        from processing.gui.AlgorithmDialog import AlgorithmDialog
        from processing.gui.BatchAlgorithmDialog import BatchAlgorithmDialog

        if compat.has_methods(BatchAlgorithmDialog, BATCH_DIALOG_METHODS):
            from . import parallel_batch
            parallel_batch.install()
            self.hooks.append(parallel_batch)
            self.actions = [RunInParallelAction(self.iface)]
            ProviderContextMenuActions.registerProviderContextMenuActions(self.actions)

        if compat.has_methods(AlgorithmDialog, NORMAL_DIALOG_METHODS):
            from . import single_dialog
            single_dialog.install()
            self.hooks.append(single_dialog)

        if self.hooks:
            # measure this computer once in the background, so the first Run does not have to wait
            from . import calibration
            self.warm_up_task = QgsTask.fromFunction(config.TAG + ': measuring this computer', calibration.warm_up)
            QgsApplication.taskManager().addTask(self.warm_up_task)

    def unload(self):
        if self.actions:
            ProviderContextMenuActions.deregisterProviderContextMenuActions(self.actions)
        for hook in self.hooks:
            hook.uninstall()
        self.hooks = []
