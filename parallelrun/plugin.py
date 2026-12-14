# plugin start and stop: adds the Cores fields when QGIS loads the plugin, removes them on unload
from qgis.core import QgsApplication, QgsTask

from qgis.PyQt import sip

from . import compat, config

# longest wait for the background measuring to end when the plugin is switched off (milliseconds)
STOP_WAIT_MS = 10000

# methods our dialog code calls on QGIS's own dialogs; if one is missing we leave that dialog alone
NORMAL_DIALOG_METHODS = ('runAlgorithm', 'createFeedback', 'applyContextOverrides', 'mainWidget',
                         'cancelButton', 'blockControlsWhileRunning', 'clearProgress', 'setInfo',
                         'showLog', 'finish')
BATCH_DIALOG_METHODS = ('runAlgorithm', 'mainWidget', 'processingContext', 'messageBar')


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

        from processing.gui.BatchAlgorithmDialog import BatchAlgorithmDialog

        if compat.has_methods(BatchAlgorithmDialog, BATCH_DIALOG_METHODS):
            from . import parallel_batch
            parallel_batch.install()
            self.hooks.append(parallel_batch)
            self._add_menu_entry()

        dialog_class = compat.normal_dialog_class()
        if dialog_class is not None and compat.has_methods(dialog_class, NORMAL_DIALOG_METHODS):
            from . import single_dialog
            single_dialog.install()
            self.hooks.append(single_dialog)

        if self.hooks:
            # measure this computer once in the background, so the first Run does not have to wait
            from . import calibration
            self.warm_up_task = QgsTask.fromFunction(config.TAG + ': measuring this computer', calibration.warm_up)
            QgsApplication.taskManager().addTask(self.warm_up_task)

    def _add_menu_entry(self):
        # newer QGIS (4.4) has another menu system. its own "Execute as Batch Process" opens the
        # same dialog with our Cores field, so nothing is lost there
        from processing.gui.ProviderActions import ProviderContextMenuActions
        if hasattr(ProviderContextMenuActions, 'actions'):
            from .menu_action import RunInParallelAction
            self.actions = [RunInParallelAction(self.iface)]
            ProviderContextMenuActions.registerProviderContextMenuActions(self.actions)

    def unload(self):
        if self.actions:
            from processing.gui.ProviderActions import ProviderContextMenuActions
            ProviderContextMenuActions.deregisterProviderContextMenuActions(self.actions)
            self.actions = []
        for hook in self.hooks:
            hook.uninstall()
        self.hooks = []
        # QGIS can crash on exit when Python ends while our task still runs, so let it finish first.
        # a finished task is deleted by QGIS, so check that it is still there
        if self.warm_up_task is not None and not sip.isdeleted(self.warm_up_task):
            self.warm_up_task.waitForFinished(STOP_WAIT_MS)
        self.warm_up_task = None
