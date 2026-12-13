# split one vector layer into N parts, run the parts at once, and merge the results
#
# algorithm
#   Step 1: Check the input can be cut (a GeoPackage on disk, no selection, no unsaved edits).
#   Step 2: Find the lowest and highest fid, and cut that range into N equal fid ranges.
#   Step 3: Run the tool on 1% of the layer to estimate the normal run time.
#   Step 4: Split only when the estimate says it is at least MIN_GAIN times faster.
#   Step 5: Run each part in its own qgis_process, at most N at once (workers.run_jobs).
#   Step 6: Merge the parts with one GDAL write from a VRT union, then delete the parts.
import os
import shutil
import tempfile
import time
from xml.sax.saxutils import escape, quoteattr

from osgeo import gdal
from qgis.core import (
    QgsProcessingContext,
    QgsProcessingFeatureSourceDefinition,
    QgsProcessingOutputLayerDefinition,
    QgsProcessingUtils,
    QgsVectorFileWriter,
    QgsVectorLayer,
)

from . import compat, config, rules, workers


class SplitPlan:
    """Everything needed to run one split job."""

    def __init__(self):
        self.jobs = []
        self.outputs = {}
        self.parts = {}
        self.work_dir = None
        self.reason = ''


# Step 1: check the input layer
def input_layer(alg, parameters, context):
    """Find the layer to cut and check that a worker process can read it."""
    name = rules.split_parameter(alg)
    value = parameters.get(name)

    if isinstance(value, QgsProcessingFeatureSourceDefinition):
        # a worker would ignore these and read every feature
        if value.selectedFeaturesOnly:
            return None, 'only the selected features are used'
        # both fields are newer than 3.0, so read them carefully
        if getattr(value, 'featureLimit', -1) != -1 or getattr(value, 'filterExpression', ''):
            return None, 'the input has a feature limit or filter'
        value = value.source.staticValue()

    layer = QgsProcessingUtils.mapLayerFromString(str(value), context)
    if not isinstance(layer, QgsVectorLayer) or layer.providerType() != 'ogr':
        return None, 'the input is not a file layer'
    if layer.isModified():
        return None, 'the input has unsaved edits'
    if layer.subsetString():
        return None, 'the input already has a filter'

    path = compat.source_path(layer)
    # shortcut: only GeoPackage inputs were tested; add Shapefile and others after testing them
    if not path.lower().endswith('.gpkg'):
        return None, 'only GeoPackage inputs can be split for now'
    if layer.fields().indexFromName('fid') < 0:
        return None, 'the input has no fid column'
    return layer, ''


# Step 2: cut the fid range into equal parts (Time O(N), Space O(N))
def fid_ranges(low, high, parts):
    """Cut the fids low..high into `parts` ranges (a, b], with no gap and no overlap."""
    ranges = []
    start = low - 1
    count = high - low + 1
    for i in range(1, parts + 1):
        end = low - 1 + count * i // parts
        ranges.append((start, end))
        start = end
    return ranges


def _source_with_subset(layer, subset):
    # the layer source plus a filter that the worker's GDAL applies while reading
    return layer.source() + '|subset=' + subset


def _parameters_for(alg, parameters, layer, subset, output_paths):
    # copy of the dialog values with the input cut and the outputs sent to part files
    part_parameters = dict(parameters)
    part_parameters[rules.split_parameter(alg)] = _source_with_subset(layer, subset)
    for name in output_paths:
        part_parameters[name] = output_paths[name]
    return part_parameters


def _output_path(value):
    # the file path the user chose for an output, or None for a non-file destination
    if isinstance(value, QgsProcessingOutputLayerDefinition):
        value = value.sink.staticValue()
    path = str(value)
    if path.startswith(('memory:', 'postgres:', 'ogr:', 'spatialite:')):
        return None
    return path


# Step 3: estimate the normal run time from a 1% sample (Time O(F/100))
def estimate_seconds(alg, parameters, layer, low, high):
    """Run the tool on about 1% of the layer, in this QGIS, and time it."""
    import processing  # imported here: the processing plugin loads after this module

    sample_end = low - 1 + max(1, int((high - low + 1) * config.SAMPLE_FRACTION))
    sample_outputs = {}
    for output in alg.destinationParameterDefinitions():
        sample_outputs[output.name()] = 'TEMPORARY_OUTPUT'
    sample_parameters = _parameters_for(alg, parameters, layer, 'fid <= ' + str(sample_end), sample_outputs)

    context = QgsProcessingContext()
    start = time.monotonic()
    results = processing.run(alg.id(), sample_parameters, context=context)
    seconds = time.monotonic() - start

    # count the output vertices, which decide the merge cost
    vertices = 0
    for name in sample_outputs:
        out_layer = results.get(name)
        if isinstance(out_layer, str):
            out_layer = QgsProcessingUtils.mapLayerFromString(out_layer, context)
        if isinstance(out_layer, QgsVectorLayer):
            for feature in out_layer.getFeatures():
                if feature.hasGeometry():
                    vertices = vertices + feature.geometry().constGet().nCoordinates()
                else:
                    vertices = vertices + 1

    scale = (high - low + 1) / (sample_end - low + 1)
    return seconds * scale / config.SAMPLE_OVERESTIMATE, vertices * scale


def split_gain(normal_seconds, output_vertices, cores):
    """Predict how many times faster the split run is."""
    run_seconds = normal_seconds / (config.PARALLEL_EFFICIENCY * cores)
    merge_seconds = output_vertices * config.MERGE_SECONDS_PER_VERTEX
    split_seconds = config.WORKER_START_SECONDS + run_seconds + merge_seconds
    return normal_seconds / split_seconds


# steps 1-4 together
def make_plan(alg, parameters, context, cores):
    """Decide whether to split, and build the part jobs if so."""
    splittable, reason = rules.is_splittable(alg, parameters)
    if not splittable:
        return None, reason

    layer, reason = input_layer(alg, parameters, context)
    if layer is None:
        return None, reason
    if layer.featureCount() < config.MIN_SPLIT_FEATURES:
        return None, 'the layer is too small to gain from splitting'

    # every output must be a file the merge can write
    final_paths = {}
    for output in alg.destinationParameterDefinitions():
        path = _output_path(parameters.get(output.name()))
        if path is None:
            return None, 'an output is not a file'
        final_paths[output.name()] = path

    # lowest and highest fid come from the primary key index (Time O(log F))
    fid_index = layer.fields().indexFromName('fid')
    low = int(layer.dataProvider().minimumValue(fid_index))
    high = int(layer.dataProvider().maximumValue(fid_index))

    normal_seconds, output_vertices = estimate_seconds(alg, parameters, layer, low, high)
    gain = split_gain(normal_seconds, output_vertices, cores)
    if gain < config.MIN_GAIN:
        return None, 'splitting would not be faster (estimated ' + format(gain, '.2f') + ' times)'

    plan = SplitPlan()
    plan.outputs = final_paths
    plan.work_dir = tempfile.mkdtemp(prefix='parallelrun_')
    for name in final_paths:
        plan.parts[name] = []

    i = 0
    for low_fid, high_fid in fid_ranges(low, high, cores):
        output_paths = {}
        for name in final_paths:
            extension = os.path.splitext(final_paths[name])[1] or '.gpkg'
            part_path = os.path.join(plan.work_dir, name + '_' + str(i) + extension)
            output_paths[name] = part_path
            plan.parts[name].append(part_path)
        subset = 'fid > ' + str(low_fid) + ' AND fid <= ' + str(high_fid)
        part_parameters = _parameters_for(alg, parameters, layer, subset, output_paths)
        plan.jobs.append(alg.asMap(part_parameters, context))
        i = i + 1

    plan.reason = ('estimated ' + format(normal_seconds, '.1f') + ' s normally, about '
                   + format(gain, '.1f') + ' times faster on ' + str(cores) + ' cores')
    return plan, plan.reason


# Step 6: merge (Time O(V) for V output vertices, Space O(1): GDAL streams one feature at a time)
def merge_parts(part_paths, out_path):
    """Write all part layers into one file, in the format of out_path."""
    # read each part's layer name (qgis_process names it after the file)
    layer_xml = ''
    for i in range(len(part_paths)):
        dataset = gdal.OpenEx(part_paths[i], gdal.OF_VECTOR)
        if dataset is None or dataset.GetLayerCount() == 0:
            raise RuntimeError('part ' + str(i + 1) + ' has no output layer')
        layer_name = dataset.GetLayer(0).GetName()
        dataset = None  # closes the file
        layer_xml = (layer_xml + '<OGRVRTLayer name="p' + str(i) + '"><SrcDataSource>'
                     + escape(part_paths[i]) + '</SrcDataSource><SrcLayer>' + escape(layer_name)
                     + '</SrcLayer></OGRVRTLayer>')

    out_name = os.path.splitext(os.path.basename(out_path))[0]
    vrt_text = ('<OGRVRTDataSource><OGRVRTUnionLayer name=' + quoteattr(out_name) + '>'
                + layer_xml + '</OGRVRTUnionLayer></OGRVRTDataSource>')
    vrt_path = os.path.join(os.path.dirname(part_paths[0]), out_name + '_merge.vrt')
    # 'with' closes the file automatically
    with open(vrt_path, 'w') as vrt_file:
        vrt_file.write(vrt_text)

    # QGIS overwrites an existing output file, so do the same
    if os.path.exists(out_path):
        os.remove(out_path)
    driver = QgsVectorFileWriter.driverForExtension(os.path.splitext(out_path)[1])
    options = ['-gt', 'unlimited', '-nln', out_name]
    gdal.UseExceptions()
    try:
        gdal.VectorTranslate(out_path, vrt_path, format=driver or 'GPKG', options=options)
    except RuntimeError:
        # do not leave a half-written output behind
        if os.path.exists(out_path):
            os.remove(out_path)
        raise


def combine_results(plan, part_results):
    """Build one results dict from the part results."""
    combined = {}
    for key in part_results[0]:
        if key in plan.outputs:
            combined[key] = plan.outputs[key]
            continue
        all_numbers = True
        total = 0
        for results in part_results:
            value = results.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                total = total + value
            else:
                all_numbers = False
        if all_numbers:
            combined[key] = total
        else:
            combined[key] = part_results[0][key]
    return combined


# steps 5 and 6: runs in the background task, never in the QGIS window thread
def run_plan(alg_id, plan, cores, is_canceled=None, on_progress=None):
    """Run every part, merge them, and delete the part files."""
    try:
        results = workers.run_jobs(alg_id, plan.jobs, cores, is_canceled, on_progress)
        part_results = []
        for i in range(len(results)):
            if results[i] is None:
                raise RuntimeError('cancelled')
            ok, answer, seconds = results[i]
            if not ok:
                raise RuntimeError('part ' + str(i + 1) + ' failed: ' + answer)
            part_results.append(answer)

        for name in plan.outputs:
            merge_parts(plan.parts[name], plan.outputs[name])
        return combine_results(plan, part_results)
    finally:
        # the parts are only needed until the merge is written
        shutil.rmtree(plan.work_dir, ignore_errors=True)
