# Cores field in the normal (single-run) dialog of every tool that can use it
#
# QGIS builds its dialog class (AlgorithmDialog, or AlgorithmWidget since 4.2) by name in many
# places (toolbox, locator, menus, history, model designer), so we patch two methods on the class
# itself and put the original methods back on unload.
#
# algorithm, when Run is pressed
#   Step 1: Cores is 1, or the tool cannot use cores: run the normal QGIS way.
#   Step 2: GDAL warp tools: add '-multi -wo NUM_THREADS=N' and run the normal QGIS way.
#   Step 3: Vector tools: make a split plan. No plan (too small, selection ...): run normally.
#   Step 4: Run the plan in a background task; show progress and log in this dialog.
#   Step 5: When the task ends, load the result layers and finish like a normal run.
#           If a worker had trouble, run the tool again the normal way.
import html
import json

from processing.core.ProcessingConfig import ProcessingConfig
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
from qgis.gui import QgsGui
from qgis.PyQt import sip
from qgis.PyQt.QtWidgets import QLabel, QLayout, QMessageBox, QSpinBox

from . import calibration, compat, config, rules, split_run, workers

AlgorithmDialog = compat.normal_dialog_class()

# the original methods, kept so uninstall() can put them back
_original = {}

# a QgsTask.fromFunction task is deleted unless Python keeps a reference
_tasks = []


def _patched_init(self, *args, **kwargs):
    _original['__init__'](self, *args, **kwargs)
    # in-place mode edits the layer in memory: nothing to split
    if compat.is_in_place(self) or not rules.can_use_cores(self.algorithm()):
        return

    spin = QSpinBox()
    spin.setRange(1, config.MAX_CORES)
    saved = QgsSettings().value(config.SETTING_CORES, config.DEFAULT_CORES, int)
    spin.setValue(min(saved, config.MAX_CORES))
    spin.setToolTip('Number of CPU cores. 1 runs the normal QGIS way. '
                    'A layer that is too small to gain also runs the normal way.')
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


def _with_threads(original_create, cores):
    # the same function, but its answer has the thread options added
    def create(*args, **kwargs):
        answer = original_create(*args, **kwargs)
        if isinstance(answer, tuple):
            add_gdal_threads(answer[0], cores)  # QGIS 4.4 gives (parameters, problems)
        else:
            add_gdal_threads(answer, cores)
        return answer
    return create


def _run_gdal_with_threads(self, cores):
    # the original run reads the values from the panel, so add the threads on the way out
    panel = self.mainWidget()
    changed = []
    for name in ('createProcessingParameters', 'createAndValidateParameters'):
        if hasattr(panel, name):
            setattr(panel, name, _with_threads(getattr(panel, name), cores))
            changed.append(name)
    try:
        _original['runAlgorithm'](self)
    finally:
        for name in changed:
            delattr(panel, name)  # back to the class method


def _read_parameters(self):
    # same opening as QGIS's own runAlgorithm; returns None when a value is invalid
    panel = self.mainWidget()
    if hasattr(panel, 'createAndValidateParameters'):  # QGIS 4.4 and newer
        from qgis.gui import QgsProcessingParametersGenerator
        parameters, problems = panel.createAndValidateParameters(QgsProcessingParametersGenerator.Flags())
        if not self.handleValidationResults(problems):
            return None
    else:
        try:
            parameters = panel.createProcessingParameters()
        except Exception as error:  # the two error classes live in other files in each QGIS
            if hasattr(error, 'parameter'):
                self.flag_invalid_parameter_value(error.parameter.description(), error.widget)
            elif hasattr(error, 'message'):
                self.flag_invalid_output_extension(error.message, error.widget)
            else:
                raise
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


def layers_to_load(alg, parameters):
    # {output name: (layer name, project)} for outputs with "Open output file after running"
    load = {}
    for output in alg.destinationParameterDefinitions():
        value = parameters.get(output.name())
        if isinstance(value, QgsProcessingOutputLayerDefinition) and value.destinationProject is not None:
            load[output.name()] = (value.destinationName or output.description(), value.destinationProject)
    return load


def add_layers_to_load(context, load, results):
    """Tell QGIS which result files to open in the project (load comes from layers_to_load)."""
    for name in load:
        if results.get(name):
            layer_name, project = load[name]
            details = QgsProcessingContext.LayerDetails(layer_name, project, name)
            context.addLayerToLoadOnCompletion(results[name], details)


def _run_normally(self, reason):
    # write down why, then let QGIS do its own run
    QgsMessageLog.logMessage(self.algorithm().id() + ': ran normally because ' + reason, config.TAG,
                             compat.level('Info'))
    # _original is empty when the plugin was switched off while a task was running
    original_run = _original.get('runAlgorithm', AlgorithmDialog.runAlgorithm)
    return original_run(self)


def _add_to_history(alg, parameters, context):
    # a normal run shows up in Processing > History, so do the same
    details = {'python_command': alg.asPythonCommand(parameters, context), 'algorithm_id': alg.id(),
               'parameters': alg.asMap(parameters, context)}
    command, ok = alg.asQgisProcessCommand(parameters, context)
    if ok:
        details['process_command'] = command
    QgsGui.historyProviderRegistry().addEntry('processing', details)
    compat.call_if_present(QgsGui.instance().processingRecentAlgorithmLog(), 'push', alg.id())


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
    compat.call_if_present(self, 'applyContextOverrides', context)  # 3.24 has no such settings
    parameters = _read_parameters(self)
    if parameters is None:
        return
    # QGIS asks a question when the inputs do not share one crs, so leave that to the normal run
    if ProcessingConfig.getSetting(ProcessingConfig.WARN_UNMATCHING_CRS) and \
            not alg.validateInputCrs(parameters, context):
        return _run_normally(self, 'the inputs do not all use the same CRS')
    _give_temporary_outputs_a_file(alg, parameters)
    try:
        plan, reason = split_run.make_plan(alg, parameters, context, cores)
    except Exception as error:  # noqa: a problem in our checks must never stop the user's run
        plan = None
        reason = 'the split check failed (' + str(error) + ')'
    if plan is None:
        return _run_normally(self, reason)

    # Step 4: run in the background; the dialog shows progress and log as in a normal run
    if hasattr(self, 'algorithmAboutToRun'):  # older QGIS (3.34) does not have this signal
        self.algorithmAboutToRun.emit(context)
    load = layers_to_load(alg, parameters)
    self.blockControlsWhileRunning()
    self._is_running = True  # QGIS 4.2 and newer ask before closing a window that still runs
    compat.call_if_present(self, 'setExecutedAnyResult', True)
    self.clearProgress()
    compat.call_if_present(feedback, 'pushVersionInfo', alg.provider())
    self.setInfo('<b>' + html.escape(alg.displayName()) + ' on ' + str(plan.cores) + ' cores: '
                 + html.escape(plan.reason) + '</b>', escapeHtml=False)
    compat.call_if_present(feedback, 'pushCommandInfo', json.dumps(plan.jobs[0]))
    try:
        _add_to_history(alg, parameters, context)
    except (AttributeError, TypeError):
        pass  # the history works differently in this QGIS; the run itself does not need it
    self.showLog()
    self.cancelButton().setEnabled(True)
    spin.setEnabled(False)

    def background(task):
        def is_canceled():
            # Cancel in this dialog, or the x in the QGIS task bar
            return feedback.isCanceled() or task.isCanceled()

        def show_progress(percent):
            feedback.setProgress(percent)
            task.setProgress(percent)

        return split_run.run_plan(alg.id(), plan, is_canceled, show_progress)

    # Step 5: back on the QGIS window thread
    def finished(exception, results=None):
        _tasks.remove(task)
        cancelled = isinstance(exception, workers.Cancelled) or task.isCanceled()
        if sip.isdeleted(self):
            # the user closed the dialog, so the log panel is the only place left to tell the result
            if exception is None:
                text = 'finished: ' + str(results)
            else:
                text = 'did not finish: ' + str(exception)
            QgsMessageLog.logMessage(alg.id() + ' ' + text, config.TAG, compat.level('Info'))
            return
        self.cancelButton().setEnabled(False)
        spin.setEnabled(True)
        if exception is not None and not cancelled:
            # a worker had trouble: the normal run gives the right result, or QGIS's own error
            self._is_running = False
            self.resetGui()
            _run_normally(self, str(exception))
            return
        if cancelled:
            feedback.reportError('cancelled')
            results = {}
        else:
            # teach this machine's numbers from what really happened
            calibration.learn_from_run(plan)
        add_layers_to_load(context, load, results)
        compat.call_if_present(feedback, 'pushFormattedResults', alg, context, results)
        self.iterateParam = None  # finish() reads it; the original run sets it
        self.finish(not cancelled, results, context, feedback)
        self.feedback = None
        self.context = None

    task = QgsTask.fromFunction(alg.displayName() + ' on ' + str(plan.cores) + ' cores', background,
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
