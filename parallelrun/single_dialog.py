# Cores field in the normal (single-run) dialog of every tool that can use it
#
# QGIS builds AlgorithmDialog by name in many places (toolbox, locator, menus, history,
# model designer, GDAL dialogs), so we patch two methods on the class itself and put the
# original methods back on unload.
#
# algorithm, when Run is pressed
#   Step 1: Cores is 1, or the tool cannot use cores: run the normal QGIS way.
#   Step 2: GDAL warp tools: add '-multi -wo NUM_THREADS=N' and run the normal QGIS way.
#   Step 3: Vector tools: make a split plan. No plan (too small, selection ...): run normally.
#   Step 4: Run the plan in a background task; show progress and log in this dialog.
#   Step 5: When the task ends, load the result layers and finish like a normal run.
import json

from processing.gui.AlgorithmDialog import AlgorithmDialog
from processing.gui.AlgorithmDialogBase import AlgorithmDialogBase
from processing.tools import dataobjects
from qgis.core import (
    QgsApplication,
    QgsMessageLog,
    QgsProcessing,
    QgsProcessingContext,
    QgsProcessingOutputLayerDefinition,
    QgsProcessingUtils,
    QgsProperty,
    QgsSettings,
    QgsTask,
)
from qgis.PyQt import sip
from qgis.PyQt.QtWidgets import QLabel, QLayout, QMessageBox, QSpinBox

from . import compat, config, rules, split_run

# the original methods, kept so uninstall() can put them back
_original = {}

# qgsTask.fromFunction tasks are deleted unless Python keeps a reference
_tasks = []


def _patched_init(self, *args, **kwargs):
    _original['__init__'](self, *args, **kwargs)
    # in-place mode edits the layer in memory: nothing to split
    if getattr(self, 'in_place', False) or not rules.can_use_cores(self.algorithm()):
        return

    spin = QSpinBox()
    spin.setRange(1, config.MAX_CORES)
    saved = QgsSettings().value(config.SETTING_CORES, config.DEFAULT_CORES, int)
    spin.setValue(min(saved, config.MAX_CORES))
    spin.setToolTip('Number of CPU cores. 1 runs the normal QGIS way. it runs normally '
                    'when the layer is too small to gain.')
    label = QLabel('Cores')
    label.setBuddy(spin)

    # put the field left of the progress bar; find that row through the Cancel button
    footer = None
    for layout in self.findChildren(QLayout):
        if layout.indexOf(self.cancelButton()) >= 0:
            footer = layout
    if footer is not None:
        footer.insertWidget(0, spin)
        footer.insertWidget(0, label)
    else:
        self.mainWidget().addExtraWidget(spin)
    self.parallelrun_cores = spin


def add_gdal_threads(parameters, cores):
    """Make a GDAL warp tool use `cores` threads."""
    parameters['MULTITHREADING'] = True
    extra = parameters.get('EXTRA') or ''
    if 'NUM_THREADS' not in extra:
        parameters['EXTRA'] = ('-wo NUM_THREADS=' + str(cores) + ' ' + extra).strip()


def _run_gdal_with_threads(self, cores):
    # the original run reads the values from the panel, so add the threads on the way out
    panel = self.mainWidget()
    original_create = panel.createProcessingParameters

    def create_with_threads(*args, **kwargs):
        parameters = original_create(*args, **kwargs)
        add_gdal_threads(parameters, cores)
        return parameters

    panel.createProcessingParameters = create_with_threads
    try:
        _original['runAlgorithm'](self)
    finally:
        del panel.createProcessingParameters  # back to the class method


def _read_parameters(self):
    # same opening as AlgorithmDialog.runAlgorithm; returns None when a value is invalid
    try:
        parameters = self.mainWidget().createProcessingParameters()
    except AlgorithmDialogBase.InvalidParameterValue as error:
        self.flag_invalid_parameter_value(error.parameter.description(), error.widget)
        return None
    except AlgorithmDialogBase.InvalidOutputExtension as error:
        self.flag_invalid_output_extension(error.message, error.widget)
        return None
    ok, message = self.algorithm().checkParameterValues(parameters, self.context)
    if not ok:
        QMessageBox.warning(self, self.tr('Unable to execute algorithm'), message)
        return None
    return parameters


def _give_temporary_outputs_a_file(alg, parameters):
    # a worker's temporary file is deleted when the worker ends, so use this session's temp folder
    for output in alg.destinationParameterDefinitions():
        value = parameters.get(output.name())
        temp_path = QgsProcessingUtils.generateTempFilename(output.name() + '.' + output.defaultFileExtension())
        if isinstance(value, QgsProcessingOutputLayerDefinition):
            if value.sink.staticValue() == QgsProcessing.TEMPORARY_OUTPUT:
                value.sink = QgsProperty.fromValue(temp_path)
        elif value == QgsProcessing.TEMPORARY_OUTPUT:
            parameters[output.name()] = temp_path


def _layers_to_load(alg, parameters):
    # {output name: (layer name, project)} for outputs with "Open output file after running"
    load = {}
    for output in alg.destinationParameterDefinitions():
        value = parameters.get(output.name())
        if isinstance(value, QgsProcessingOutputLayerDefinition) and value.destinationProject is not None:
            load[output.name()] = (value.destinationName or output.description(), value.destinationProject)
    return load


def _patched_run(self):
    spin = getattr(self, 'parallelrun_cores', None)

    # Step 1: normal run
    if spin is None or spin.value() < 2:
        return _original['runAlgorithm'](self)
    cores = spin.value()
    QgsSettings().setValue(config.SETTING_CORES, cores)
    alg = self.algorithm()

    # Step 2: GDAL tools use their own threads
    if rules.uses_gdal_threads(alg):
        return _run_gdal_with_threads(self, cores)

    # Step 3: make a split plan
    self.feedback = feedback = self.createFeedback()
    self.context = context = dataobjects.createContext(feedback)
    self.applyContextOverrides(context)
    parameters = _read_parameters(self)
    if parameters is None:
        return
    _give_temporary_outputs_a_file(alg, parameters)
    plan, reason = split_run.make_plan(alg, parameters, context, cores)
    if plan is None:
        QgsMessageLog.logMessage(alg.id() + ': ran normally because ' + reason, config.TAG, compat.level('Info'))
        return _original['runAlgorithm'](self)

    # Step 4: run in the background; the dialog shows progress and log as in a normal run
    self.algorithmAboutToRun.emit(context)
    load = _layers_to_load(alg, parameters)
    self.blockControlsWhileRunning()
    compat.call_if_present(self, 'setExecutedAnyResult', True)
    self.clearProgress()
    compat.call_if_present(feedback, 'pushVersionInfo', alg.provider())
    self.setInfo('<b>' + alg.displayName() + ' on ' + str(cores) + ' cores: ' + plan.reason + '</b>',
                 escapeHtml=False)
    compat.call_if_present(feedback, 'pushCommandInfo', json.dumps(plan.jobs[0]))
    self.showLog()
    self.cancelButton().setEnabled(True)
    spin.setEnabled(False)

    def background(task):
        return split_run.run_plan(alg.id(), plan, cores, feedback.isCanceled, feedback.setProgress)

    # Step 5: back on the QGIS window thread
    def finished(exception, results=None):
        _tasks.remove(task)
        if sip.isdeleted(self):
            return
        self.cancelButton().setEnabled(False)
        spin.setEnabled(True)
        if exception is not None:
            feedback.reportError(str(exception))
            results = {}
        for name in load:
            if results.get(name):
                layer_name, project = load[name]
                details = QgsProcessingContext.LayerDetails(layer_name, project, name)
                context.addLayerToLoadOnCompletion(results[name], details)
        compat.call_if_present(feedback, 'pushFormattedResults', alg, context, results)
        self.iterateParam = None  # finish() reads it; the original run sets it
        self.finish(exception is None, results, context, feedback)
        self.feedback = None
        self.context = None

    task = QgsTask.fromFunction(alg.displayName() + ' on ' + str(cores) + ' cores', background,
                                on_finished=finished)
    _tasks.append(task)
    QgsApplication.taskManager().addTask(task)


def install():
    """Add the Cores field to every new normal dialog."""
    _original['__init__'] = AlgorithmDialog.__init__
    _original['runAlgorithm'] = AlgorithmDialog.runAlgorithm
    AlgorithmDialog.__init__ = _patched_init
    AlgorithmDialog.runAlgorithm = _patched_run


def uninstall():
    """Put QGIS's own methods back, unless another plugin replaced ours since."""
    restored = True
    if AlgorithmDialog.__init__ is _patched_init:
        AlgorithmDialog.__init__ = _original['__init__']
    else:
        restored = False
    if AlgorithmDialog.runAlgorithm is _patched_run:
        AlgorithmDialog.runAlgorithm = _original['runAlgorithm']
    else:
        restored = False
    # another plugin's wrapper may still call ours, and ours needs the originals
    if restored:
        _original.clear()
