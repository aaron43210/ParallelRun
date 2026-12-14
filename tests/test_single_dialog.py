# Test: Cores field in the normal dialog (run with tests/run_in_qgis.sh -u tests/test_single_dialog.py)
#
#   Test 1: the field shows only for tools that can use cores
#   Test 2: fid_ranges covers every fid once; add_gdal_threads adds the thread options
#   Test 3: a large Intersection run on 8 cores gives the same features as a normal run
#   Test 4: a small layer runs the normal way (no split)
#   Test 5: Shapefile and GeoJSON inputs split correctly too (fid read from GDAL)
#   Test 5b: bugs found in review stay fixed
#   Test 5c: things only this QGIS window knows (project, changed layers) are never split
#   Test 5d: invalid geometries: the dialog gives the same result as a normal run
#   Test 6: machine numbers are measured, C++ tools start without Python, GDAL list is found
#   Test 7: uninstall puts QGIS's own methods back
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsFeature,
    QgsFeatureRequest,
    QgsField,
    QgsGeometry,
    QgsProcessingFeatureSourceDefinition,
    QgsProject,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QVariant

app = QgsApplication([], True)
app.initQgis()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.append(str(Path(QgsApplication.pkgDataPath()) / 'python' / 'plugins'))  # for 'processing'

import processing
from processing.core.Processing import Processing
from processing.core.ProcessingConfig import ProcessingConfig
from processing.tools import dataobjects
import parallelrun
from parallelrun import calibration, compat, rules, single_dialog, split_run, workers


def print_plugin_log(message, tag, level):
    # show what the plugin writes to its log panel, so a failed test explains itself
    if tag == 'Parallel Anything':
        print('  log:', message, flush=True)


QgsApplication.messageLog().messageReceived[str, str, Qgis.MessageLevel].connect(print_plugin_log)
Processing.initialize()
AlgorithmDialog = compat.normal_dialog_class()
original_init = AlgorithmDialog.__init__
original_run = AlgorithmDialog.runAlgorithm
iface = MagicMock()
iface.mainWindow.return_value = None
plugin = parallelrun.classFactory(iface)
plugin.initGui()
registry = QgsApplication.processingRegistry()
work_dir = tempfile.mkdtemp(prefix='parallelrun_test_')


def open_dialog(alg_id):
    # build the dialog the same way QGIS does
    alg = registry.createAlgorithmById(alg_id)
    dialog = alg.createCustomParametersWidget(None)
    if dialog is None:
        dialog = AlgorithmDialog(alg)
    return dialog


def make_polygons(name, count, radius):
    # random points, buffered into polygons, saved as a GeoPackage
    points = os.path.join(work_dir, name + '_pts.gpkg')
    polygons = os.path.join(work_dir, name + '.gpkg')
    processing.run('native:randompointsinextent', {'EXTENT': '0,100000,0,100000 [EPSG:3857]',
                   'POINTS_NUMBER': count, 'TARGET_CRS': 'EPSG:3857', 'OUTPUT': points})
    processing.run('native:buffer', {'INPUT': points, 'DISTANCE': radius, 'SEGMENTS': 8, 'OUTPUT': polygons})
    return polygons


def feature_rows(path):
    # sorted (attributes without fid, geometry) of every feature: equal lists mean equal layers
    layer = QgsVectorLayer(path, '', 'ogr')
    assert layer.isValid(), path
    rows = []
    for feature in layer.getFeatures():
        rows.append((str(feature.attributes()[1:]), feature.geometry().asWkb().data()))
    rows.sort()
    return rows


def run_dialog(dialog):
    # press Run and wait until our background task (if any) has finished
    start = time.monotonic()
    dialog.runAlgorithm()
    while single_dialog._tasks:
        app.processEvents()
        time.sleep(0.02)
    app.processEvents()
    return time.monotonic() - start


def wait_for_results(dialog):
    # after a split run gives up, the normal run follows in its own QGIS task
    start = time.monotonic()
    while not dialog.results() and time.monotonic() - start < 30:
        app.processEvents()
        time.sleep(0.02)


# Test 1: the field shows only where it can help
expected = {'native:buffer': True, 'native:intersection': True, 'native:clip': True,
            'gdal:warpreproject': True, 'native:dissolve': False, 'native:union': False,
            'gdal:hillshade': False, 'native:addautoincrementalfield': False}
for alg_id in expected:
    has_field = hasattr(open_dialog(alg_id), 'parallelrun_cores')
    print(alg_id, 'has Cores field:', has_field, flush=True)
    assert has_field == expected[alg_id], alg_id

# Test 2: helper functions
ranges = split_run.fid_ranges(1, 10, 3)
print('fid_ranges(1, 10, 3):', ranges)
assert ranges == [(0, 3), (3, 6), (6, 10)]
covered = []
for low, high in split_run.fid_ranges(5, 1004, 8):
    covered.extend(range(low + 1, high + 1))
assert covered == list(range(5, 1005)), 'every fid exactly once'
parameters = {'EXTRA': '-r near'}
single_dialog.add_gdal_threads(parameters, 8)
print('GDAL parameters:', parameters)
assert parameters == {'EXTRA': '-wo NUM_THREADS=8 -r near', 'MULTITHREADING': True}

# the plugin splits only when it expects a gain, and a busy computer can change that guess. tests
# that check the split result use this instead, so they always split
real_gain = split_run.split_gain


def always_gain(start_seconds, fixed_seconds, feature_seconds, output_vertices, cores):
    return 99.0


# Test 3: large Intersection, normal vs 8 cores
split_run.split_gain = always_gain
ProcessingConfig.setSettingValue(ProcessingConfig.KEEP_DIALOG_OPEN, True)
big = make_polygons('big', 60000, 150)
overlay = make_polygons('overlay', 300, 3000)
normal_out = os.path.join(work_dir, 'normal.gpkg')
start = time.monotonic()
processing.run('native:intersection', {'INPUT': big, 'OVERLAY': overlay, 'OUTPUT': normal_out})
normal_seconds = time.monotonic() - start

split_out = os.path.join(work_dir, 'split.gpkg')
dialog = open_dialog('native:intersection')
dialog.setParameters({'INPUT': big, 'OVERLAY': overlay, 'OUTPUT': split_out})
dialog.parallelrun_cores.setValue(8)
split_seconds = run_dialog(dialog)
print('normal', format(normal_seconds, '.2f'), 's, 8 cores', format(split_seconds, '.2f'),
      's, speedup', format(normal_seconds / split_seconds, '.2f'), flush=True)
print('dialog results:', dialog.results())
assert dialog.results().get('OUTPUT') == split_out, 'the split path ran and finished'
assert feature_rows(split_out) == feature_rows(normal_out), 'split output differs from normal output'
print('split output equals normal output:', len(feature_rows(split_out)), 'features')

# the same with both layers open in the project: then the dialog passes layer ids, not paths
big_layer = QgsVectorLayer(big, 'big', 'ogr')
overlay_in_project = QgsVectorLayer(overlay, 'overlay in project', 'ogr')
QgsProject.instance().addMapLayers([big_layer, overlay_in_project])
ids_out = os.path.join(work_dir, 'split_ids.gpkg')
plan, reason = split_run.make_plan(registry.algorithmById('native:intersection'),
                                   {'INPUT': big_layer.id(), 'OVERLAY': overlay_in_project.id(), 'OUTPUT': ids_out},
                                   dataobjects.createContext(), os.cpu_count())
print('plan with layers of the project:', reason)
assert 'times' in reason, 'the sample must find the layers: ' + reason
if plan is not None:  # a computer with few cores may gain too little
    split_run.run_plan('native:intersection', plan)
    assert feature_rows(ids_out) == feature_rows(normal_out), 'split output differs with project layers'
QgsProject.instance().removeMapLayers([big_layer.id(), overlay_in_project.id()])

split_run.split_gain = real_gain

# Test 4: a small layer is not split
small = make_polygons('small', 500, 150)
small_out = os.path.join(work_dir, 'small_out.gpkg')
dialog = open_dialog('native:buffer')
dialog.setParameters({'INPUT': small, 'DISTANCE': 10, 'OUTPUT': small_out})
dialog.parallelrun_cores.setValue(8)
plan, reason = split_run.make_plan(dialog.algorithm(), {'INPUT': small, 'DISTANCE': 10, 'OUTPUT': small_out},
                                   dataobjects.createContext(), 8)
print('small layer plan:', plan, '| reason:', reason)
assert plan is None

# Test 5: other formats. force the split, since these layers are too small to gain
split_run.split_gain = always_gain
buffer_alg = registry.algorithmById('native:buffer')
formats = ['.geojson']  # GeoJSON must use GDAL's FID, not its 'id' field
if workers.system_text_is_utf8():
    formats.append('.shp')  # elsewhere (Windows) a Shapefile output runs the normal way
# the layer without its "fid" attribute must always split. with it, an old GDAL can mix it up with
# the real feature id, and then the plugin must not split (it lost one feature once)
no_fid = os.path.join(work_dir, 'no_fid.geojson')
processing.run('native:deletecolumn', {'INPUT': small, 'COLUMN': ['fid'], 'OUTPUT': no_fid})
for extension in formats:
    for start_layer in (no_fid, small):
        name = 'format_' + os.path.basename(start_layer).split('.')[0]
        source = os.path.join(work_dir, name + '_in' + extension)
        processing.run('native:savefeatures', {'INPUT': start_layer, 'OUTPUT': source})
        normal_path = os.path.join(work_dir, name + '_normal' + extension)
        split_path = os.path.join(work_dir, name + '_split' + extension)
        processing.run('native:buffer', {'INPUT': source, 'DISTANCE': 25, 'OUTPUT': normal_path})
        plan, reason = split_run.make_plan(buffer_alg, {'INPUT': source, 'DISTANCE': 25, 'OUTPUT': split_path},
                                           dataobjects.createContext(), 4)
        if plan is None:
            print(extension, name, 'not split:', reason)
            assert start_layer == small and 'attribute "fid"' in reason, reason
            continue
        split_run.run_plan('native:buffer', plan)
        print(extension, name, 'fid filter:', plan.jobs[0]['inputs']['INPUT'].split('|')[-1])
        assert feature_rows(split_path) == feature_rows(normal_path), extension + ' split differs'
        print(extension, name, 'split equals normal:', len(feature_rows(split_path)), 'features')

# Test 5b: review bugs. still forcing the split, so only the checks decide
intersection_alg = registry.algorithmById('native:intersection')
context = dataobjects.createContext()
overlay_layer = QgsVectorLayer(overlay, 'overlay', 'ogr')
QgsProject.instance().addMapLayer(overlay_layer)
overlay_layer.selectByIds([1, 2])
selected_overlay = QgsProcessingFeatureSourceDefinition(overlay_layer.id(), True)
plan, reason = split_run.make_plan(intersection_alg, {'INPUT': small, 'OVERLAY': selected_overlay,
                                   'OUTPUT': os.path.join(work_dir, 'b1.gpkg')}, context, 4)
print('selected features in the overlay:', reason)
assert plan is None and 'selected' in reason

memory_overlay = overlay_layer.materialize(QgsFeatureRequest())
QgsProject.instance().addMapLayer(memory_overlay)
plan, reason = split_run.make_plan(intersection_alg, {'INPUT': small, 'OVERLAY': memory_overlay.id(),
                                   'OUTPUT': os.path.join(work_dir, 'b2.gpkg')}, context, 4)
print('memory layer as overlay:', reason)
assert plan is None and 'temporary layer' in reason

plan, reason = split_run.make_plan(buffer_alg, {'INPUT': small, 'DISTANCE': 5,
                                   'OUTPUT': os.path.join(work_dir, 'b3.notaformat')}, context, 4)
print('unknown output format:', reason)
assert plan is None

nearest_alg = registry.algorithmById('native:joinbynearest')
plan, reason = split_run.make_plan(nearest_alg, {'INPUT': small, 'INPUT_2': overlay, 'NEIGHBORS': 1,
                                   'OUTPUT': os.path.join(work_dir, 'b4.gpkg'), 'NON_MATCHING': None}, context, 4)
print('skipped optional output, outputs merged:', list(plan.outputs))
assert list(plan.outputs) == ['OUTPUT']
split_run.run_plan('native:joinbynearest', plan)
assert not os.path.exists('None'), 'a file named None was written'

print('answer after plugin noise:', workers.read_answer('plugin says hi {x}\n{"results": {"OUTPUT": "a"}}\n'))
assert workers.read_answer('noise\n{"results": {}}') == {'results': {}}


# Test 5c: every case here would give a wrong result without any error, so none may be split
def why_not_split(alg_id, parameters):
    # the reason make_plan gives for not splitting, with the gain check forced to yes
    plan, reason = split_run.make_plan(registry.algorithmById(alg_id), parameters, context, 4)
    print(alg_id, 'not split because:', reason)
    assert plan is None, alg_id + ' was split'
    return reason


out = os.path.join(work_dir, 'c.gpkg')
for text in ('@project_title', '@layer_name', "overlay_within('overlay')", "eval('1')", 'sum("fid")', '@row_number'):
    reason = why_not_split('native:extractbyexpression', {'INPUT': small, 'EXPRESSION': text, 'OUTPUT': out})
    assert 'the expression uses' in reason
assert rules.worker_problem('"fid" * 2 + length("name")') == '', 'a simple expression stays allowed'
assert rules.worker_problem('sum("fid")') == '', 'a whole batch row can still use an aggregate'

small_layer = QgsVectorLayer(small, 'small', 'ogr')
QgsProject.instance().addMapLayer(small_layer)
buffer_parameters = {'INPUT': small_layer.id(), 'DISTANCE': 5, 'OUTPUT': out}
plan, reason = split_run.make_plan(buffer_alg, buffer_parameters, context, 4)
assert plan is not None, 'an unchanged project layer is fine: ' + reason
shutil.rmtree(plan.work_dir)
virtual_index = small_layer.addExpressionField('7', QgsField('seven', QVariant.Int))
assert 'virtual' in why_not_split('native:buffer', buffer_parameters)
small_layer.removeExpressionField(virtual_index)
small_layer.setCrs(QgsCoordinateReferenceSystem('EPSG:32643'))
assert 'CRS' in why_not_split('native:buffer', buffer_parameters)
QgsProject.instance().removeMapLayer(small_layer.id())  # a path input would find this changed layer too

each_feature = QgsProcessingFeatureSourceDefinition(small)
each_feature.flags = QgsProcessingFeatureSourceDefinition.FlagCreateIndividualOutputPerInputFeature
assert 'iterate' in why_not_split('native:buffer', {'INPUT': each_feature, 'DISTANCE': 5, 'OUTPUT': out})
assert 'replace an input' in why_not_split('native:buffer', {'INPUT': small, 'DISTANCE': 5, 'OUTPUT': small})

empty = os.path.join(work_dir, 'empty.gpkg')
processing.run('native:extractbyexpression', {'INPUT': small, 'EXPRESSION': 'false', 'OUTPUT': empty})
assert 'empty' in why_not_split('native:buffer', {'INPUT': empty, 'DISTANCE': 5, 'OUTPUT': out})

# Test 5d: one bow-tie polygon (it crosses itself) at the end, outside the sample, with the
# Processing setting "skip invalid features"
with_bad = os.path.join(work_dir, 'with_bad.gpkg')
processing.run('native:savefeatures', {'INPUT': make_polygons('good', 3000, 150), 'OUTPUT': with_bad})
bad_layer = QgsVectorLayer(with_bad, 'with_bad', 'ogr')
bow_tie = QgsFeature(bad_layer.fields())
bow_tie.setGeometry(QgsGeometry.fromWkt('MultiPolygon(((0 0, 100 100, 100 0, 0 100, 0 0)))'))
ok, added = bad_layer.dataProvider().addFeatures([bow_tie])
assert ok
bad_layer = None  # closes the file
ProcessingConfig.setSettingValue(ProcessingConfig.FILTER_INVALID_GEOMETRIES, 1)
skip_out = os.path.join(work_dir, 'skip.gpkg')
dialog = open_dialog('native:centroids')
dialog.setParameters({'INPUT': with_bad, 'OUTPUT': skip_out})
dialog.parallelrun_cores.setValue(4)
run_dialog(dialog)
wait_for_results(dialog)
print('with one invalid polygon of 3001:', len(feature_rows(skip_out)), 'centroids')
assert len(feature_rows(skip_out)) == 3000, 'the invalid polygon must be skipped, as in a normal run'

# a worker that breaks must not cost the user the result: the normal run takes over
real_run_jobs = workers.run_jobs


def broken_run_jobs(alg_id, jobs, cores, is_canceled=None, on_progress=None):
    raise RuntimeError('the worker broke (test)')


workers.run_jobs = broken_run_jobs
rescue_out = os.path.join(work_dir, 'rescue.gpkg')
dialog = open_dialog('native:buffer')
dialog.setParameters({'INPUT': small, 'DISTANCE': 5, 'OUTPUT': rescue_out})
dialog.parallelrun_cores.setValue(4)
run_dialog(dialog)
wait_for_results(dialog)
workers.run_jobs = real_run_jobs
print('result after a broken worker:', len(feature_rows(rescue_out)), 'features')
assert len(feature_rows(rescue_out)) == 500

# text with accents survives a Shapefile split, also when the output already exists
accents = os.path.join(work_dir, 'accents.shp')
processing.run('native:fieldcalculator', {'INPUT': no_fid, 'FIELD_NAME': 'town', 'FIELD_TYPE': 2,
               'FIELD_LENGTH': 20, 'FORMULA': "'Málaga'", 'OUTPUT': accents})
if workers.system_text_is_utf8():
    for attempt in range(2):
        accents_out = os.path.join(work_dir, 'accents_out.shp')
        plan, reason = split_run.make_plan(buffer_alg, {'INPUT': accents, 'DISTANCE': 5, 'OUTPUT': accents_out},
                                           context, 4)
        split_run.run_plan('native:buffer', plan)
    accents_layer = QgsVectorLayer(accents_out, '', 'ogr')
    towns = accents_layer.uniqueValues(accents_layer.fields().indexFromName('town'))
    print('town names after the split:', towns)
    assert towns == {'Málaga'}
else:
    reason = why_not_split('native:buffer', {'INPUT': accents, 'DISTANCE': 5,
                                             'OUTPUT': os.path.join(work_dir, 'accents_out.shp')})
    assert 'text encoding' in reason
split_run.split_gain = real_gain

# Test 6: dynamic machine numbers and tool detection
calibration.forget()
start_seconds = calibration.worker_start_seconds('native:buffer')
print('measured worker start-up:', format(start_seconds, '.2f'), 's')
assert 0 < start_seconds < 30
print('qgis_process found at:', workers.qgis_process_path())
if sys.platform == 'darwin':
    # the real QGIS has a screen, this test does not, so remove our own setting for the check
    screen = os.environ.pop('QT_QPA_PLATFORM', None)
    assert workers.worker_env().get('QT_QPA_PLATFORM') == 'offscreen', 'workers would show Dock icons'
    if screen is not None:
        os.environ['QT_QPA_PLATFORM'] = screen
print('fast start options of this QGIS:', workers.fast_options(workers.qgis_process_path()))
assert '--no-python' in workers.fast_options(workers.qgis_process_path())
assert not workers.is_python_tool('native:buffer'), 'C++ tool should start without Python'
assert workers.is_python_tool('qgis:linestopolygons'), 'Python tool needs Python'
gdal_tools = []
for alg in registry.algorithms():
    if rules.uses_gdal_threads(alg):
        gdal_tools.append(alg.id())
print('GDAL tools with their own threads:', gdal_tools)
assert 'gdal:warpreproject' in gdal_tools and 'gdal:cliprasterbymasklayer' in gdal_tools

# Test 7: uninstall
plugin.unload()
assert AlgorithmDialog.__init__ is original_init and AlgorithmDialog.runAlgorithm is original_run
assert not hasattr(open_dialog('native:buffer'), 'parallelrun_cores')
print('single dialog test passed', flush=True)
os._exit(0)  # skip QGIS's slow shutdown in this offscreen test
