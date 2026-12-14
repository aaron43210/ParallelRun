# Cores field in every batch dialog: run the batch rows N at a time, each in its own qgis_process
#
# QGIS builds BatchAlgorithmDialog by name in ProcessingPlugin.py and AlgorithmDialog.py,
# so a subclass would never be used. We patch two methods on the class and restore them on unload.
#
# algorithm, when Run is pressed
#   Step 1: Cores is 1: run the normal QGIS way.
#   Step 2: Turn each valid row into an asMap() job; refuse temporary outputs.
#   Step 3: Run the jobs in a background task, N at a time (workers.run_jobs). First check that
#           the workers know the tool and no input has invalid geometries.
#   Step 4: Log each row's result, load the layers, and show a summary in the message bar.
import os
import shutil
import tempfile

from processing.gui.BatchAlgorithmDialog import BatchAlgorithmDialog
from processing.tools import dataobjects
from qgis.core import (
    QgsApplication,
    QgsMessageLog,
    QgsProcessing,
    QgsProcessingFeedback,
    QgsProcessingOutputLayerDefinition,
    QgsProject,
    QgsSettings,
    QgsTask,
)
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QTimer
from qgis.PyQt.QtWidgets import QHBoxLayout, QLabel, QSpinBox
from qgis.utils import iface

from . import calibration, compat, config, memory, rules, single_dialog, split_run, workers

# pause between opening two result rows (milliseconds). not 0: Qt runs a chain of 0 ms calls in
# one go, so the window would still freeze
LOAD_PAUSE_MS = 10

# the original methods, kept so uninstall() can put them back
_original = {}

# a QgsTask.fromFunction task is deleted unless Python keeps a reference
_tasks = []


def _patched_init(self, *args, **kwargs):
    _original['__init__'](self, *args, **kwargs)
    spin = QSpinBox()
    spin.setRange(1, config.MAX_CORES)
    saved = QgsSettings().value(config.SETTING_CORES, 1, int)
    spin.setValue(min(saved, config.MAX_CORES))
    spin.setToolTip('1 runs the batch the normal QGIS way. 2 or more runs that many rows at once, '
                    'each in its own qgis_process.')

    # add the field as a new row under "Load layers on completion"
    row = QHBoxLayout()
    row.addWidget(QLabel('Cores (Parallel Anything)'))
    row.addWidget(spin)
    row.addStretch()
    self.mainWidget().layout().addLayout(row, 3, 0, 1, 6)
    self.parallelrun_cores = spin


def _is_temporary(value):
    # true when an output goes to a temporary file, which a worker deletes when it ends
    if isinstance(value, QgsProcessingOutputLayerDefinition):
        value = value.sink.staticValue()
    return value == QgsProcessing.TEMPORARY_OUTPUT


def _output_text(value):
    # the output path as text, or '' when the output is skipped
    if isinstance(value, QgsProcessingOutputLayerDefinition):
        value = value.sink.staticValue()
    if value is None:
        return ''
    return os.path.normcase(os.path.abspath(str(value))) if str(value) else ''


def report(alg_id, results):
    """Write one log line per row and count the failed rows."""
    failed = 0
    for row in range(len(results)):
        if results[row] is None:
            QgsMessageLog.logMessage(alg_id + ' row ' + str(row + 1) + ': cancelled', config.TAG,
                                     compat.level('Warning'))
            failed = failed + 1
            continue
        ok, answer, seconds = results[row]
        if ok:
            level = compat.level('Info')
            state = 'done'
        else:
            level = compat.level('Critical')
            state = 'failed'
            failed = failed + 1
        QgsMessageLog.logMessage(alg_id + ' row ' + str(row + 1) + ': ' + state + ' in '
                                 + format(seconds, '.1f') + ' s\n' + str(answer), config.TAG, level)
    return failed


def _run_normally(self, reason):
    # tell the user why, then let QGIS do its own batch
    self.messageBar().pushInfo(config.TAG, reason + '. Running the batch the normal way.')
    # _original is empty when the plugin was switched off while a task was running
    original_run = _original.get('runAlgorithm', BatchAlgorithmDialog.runAlgorithm)
    return original_run(self)


def _load_layers(alg, loads, results):
    # open the result files of every finished row, with QGIS's own styles and group settings.
    # QGIS can open layers only in its window thread, so open one row, let the window answer the
    # user, then open the next. all at once would freeze QGIS for as long as all rows together
    feedback = QgsProcessingFeedback()
    waiting = []
    for row in range(len(results)):
        if results[row] is not None and results[row][0] and loads[row]:
            waiting.append(row)

    def load_next():
        if not waiting:
            return
        row = waiting.pop(0)
        context = dataobjects.createContext(feedback)
        single_dialog.add_layers_to_load(context, loads[row], results[row][1])
        compat.handle_results(alg, context, feedback, results[row][1])
        QTimer.singleShot(LOAD_PAUSE_MS, load_next)

    load_next()


def _patched_run(self):
    cores = self.parallelrun_cores.value()
    QgsSettings().setValue(config.SETTING_CORES, cores)

    # Step 1: normal run (also when this QGIS's batch table can't give us the rows)
    if cores < 2 or not hasattr(self.mainWidget(), 'parametersForRow'):
        return _original['runAlgorithm'](self)

    # Step 2: one job per valid row (Time O(rows x parameters))
    alg = self.algorithm()
    panel = self.mainWidget()
    context = self.processingContext()
    project = None
    if panel.checkLoadLayersOnCompletion.isChecked():
        project = QgsProject.instance()
    jobs = []
    loads = []
    check_sources = []
    used_outputs = {}
    for row in range(panel.batchRowCount()):
        parameters, ok = compat.row_parameters(panel, row, context, project)
        if not ok:
            continue
        row_name = 'Row ' + str(row + 2)
        for output in alg.destinationParameterDefinitions():
            value = parameters.get(output.name())
            if _is_temporary(value):
                self.messageBar().pushWarning(config.TAG, row_name + ': choose an output file. '
                                              'Temporary outputs cannot be used with 2 or more cores.')
                return
            # two rows writing one file at the same time would corrupt it
            path = _output_text(value)
            if path:
                problem = split_run.encoding_problem(value, path, context)
                if problem:
                    return _run_normally(self, row_name + ', ' + problem)
                if path in used_outputs:
                    self.messageBar().pushWarning(config.TAG, row_name + ' and ' + used_outputs[path]
                                                  + ' write the same file: ' + path)
                    return
                used_outputs[path] = row_name
        # a worker cannot see selections, memory layers, unsaved edits or the project
        problem = split_run.inputs_problem(alg, parameters, context) or rules.expressions_problem(alg, parameters)
        if problem:
            return _run_normally(self, row_name + ', ' + problem)
        # many rows often share one overlay, so check every layer only once
        for layer in split_run.layers_to_check(alg, parameters, context):
            if layer.source() not in check_sources:
                check_sources.append(layer.source())
        jobs.append(alg.asMap(parameters, context))
        loads.append(single_dialog.layers_to_load(alg, parameters))
    if not jobs:
        return

    # Step 3: run in the background
    alg_id = alg.id()
    count = len(jobs)

    check_dir = tempfile.mkdtemp(prefix='parallelrun_')
    check_jobs = []
    for source in check_sources:
        check_jobs.append(split_run.check_job(source, check_dir, len(check_jobs), context))

    def background(task):
        try:
            if not calibration.worker_knows_tool(alg_id):
                raise workers.RunNormally('a worker process cannot load this tool')
            split_run.stop_if_invalid(check_jobs, cores, task.isCanceled)
        finally:
            shutil.rmtree(check_dir, ignore_errors=True)
        fitting = memory.cores_that_fit(cores, calibration.worker_bytes(alg_id), config.MEMORY_SHARE)
        results = workers.run_jobs(alg_id, jobs, fitting, task.isCanceled, task.setProgress)
        for path in used_outputs:
            split_run.fix_cpg(path)
            workers.flush_to_disk(path)
        return results

    # Step 4: back on the QGIS window thread
    def finished(exception, results=None):
        _tasks.remove(task)
        if isinstance(exception, workers.RunNormally) and not sip.isdeleted(self):
            _run_normally(self, str(exception))
            return
        if exception is not None:
            QgsMessageLog.logMessage(str(exception), config.TAG, compat.level('Critical'))
            failed = count
        else:
            failed = report(alg_id, results)
            _load_layers(alg, loads, results)
        if iface is not None:
            if failed == 0:
                level = compat.level('Success')
            else:
                level = compat.level('Warning')
            iface.messageBar().pushMessage(config.TAG, alg_id + ': ' + str(count - failed) + ' of ' + str(count)
                                           + ' jobs finished. Details in the Parallel Anything log.', level)

    task = QgsTask.fromFunction(alg.displayName() + ': ' + str(count) + ' jobs on ' + str(cores) + ' cores',
                                background, on_finished=finished)
    _tasks.append(task)
    QgsApplication.taskManager().addTask(task)
    self.messageBar().pushInfo(config.TAG, str(count) + ' jobs started on ' + str(cores)
                               + ' cores. QGIS stays usable; progress is in the task bar.')


def install():
    """Add the Cores field to every new batch dialog."""
    _original['__init__'] = BatchAlgorithmDialog.__init__
    _original['runAlgorithm'] = BatchAlgorithmDialog.runAlgorithm
    BatchAlgorithmDialog.__init__ = _patched_init
    BatchAlgorithmDialog.runAlgorithm = _patched_run


def uninstall():
    """Put QGIS's own methods back, unless another plugin replaced ours since."""
    restored = True
    if BatchAlgorithmDialog.__init__ is _patched_init:
        BatchAlgorithmDialog.__init__ = _original['__init__']
    else:
        restored = False
    if BatchAlgorithmDialog.runAlgorithm is _patched_run:
        BatchAlgorithmDialog.runAlgorithm = _original['runAlgorithm']
    else:
        restored = False
    # another plugin's wrapper may still call ours, and ours needs the originals
    if restored:
        _original.clear()
