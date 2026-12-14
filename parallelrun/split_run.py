# split one vector layer into N parts, run the parts at once, and merge the results
#
# algorithm
#   Step 1: Check the input can be cut, and that a worker reads exactly what QGIS shows.
#   Step 2: Find the lowest and highest fid, and cut that range into N equal fid ranges.
#   Step 3: Run the tool on 1% of the layer to estimate the normal run time.
#   Step 4: Split only when the estimate says it is at least MIN_GAIN times faster.
#   Step 5: Look for invalid geometries, then run each part in its own qgis_process, at most
#           N at once (workers.run_jobs). Any trouble here: the caller runs the tool normally.
#   Step 6: Merge the parts with one GDAL write from a VRT union, then delete the parts.
import os
import shutil
import tempfile
import time
from xml.sax.saxutils import escape, quoteattr

from osgeo import gdal
from qgis.core import (
    QgsApplication,
    QgsFeatureRequest,
    QgsMapLayer,
    QgsProcessingContext,
    QgsProcessingFeatureSourceDefinition,
    QgsProcessingOutputLayerDefinition,
    QgsProcessingParameterFeatureSource,
    QgsProcessingUtils,
    QgsProject,
    QgsRasterLayer,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsWkbTypes,
)

from . import calibration, compat, config, memory, rules, workers

# the tool the workers use to look for invalid geometries
CHECK_TOOL = 'native:extractbyexpression'

# parameter types that hold layers
LAYER_TYPES = {'source', 'vector', 'layer', 'multilayer', 'raster', 'mesh', 'pointcloud'}


class SplitPlan:
    """Everything needed to run one split job."""

    def __init__(self):
        self.jobs = []
        self.check_jobs = []
        self.outputs = {}
        self.parts = {}
        self.work_dir = None
        self.reason = ''
        # prediction and measured times, used to teach calibration after the run
        self.cores = 1
        self.fixed_seconds = 0.0
        self.feature_seconds = 0.0
        self.output_vertices = 0.0
        self.start_seconds = 0.0
        self.worker_seconds = 0.0
        self.merge_seconds = 0.0


# Step 1: check the inputs
def _layer_of(value, context):
    # the layer behind a parameter value (layer object, layer id, file path or source definition)
    if isinstance(value, QgsProcessingFeatureSourceDefinition):
        value = value.source.staticValue()
    if isinstance(value, QgsMapLayer):
        return value
    if value is None or value == '':
        return None
    return QgsProcessingUtils.mapLayerFromString(str(value), context)


def _differs_from_file(layer):
    # a worker opens the file fresh, so compare the project's layer with a fresh copy.
    # joined fields, virtual fields, a changed crs or encoding live only in the project
    if isinstance(layer, QgsVectorLayer):
        options = QgsVectorLayer.LayerOptions()
        options.skipCrsValidation = True  # never ask the user about a missing crs
        fresh = QgsVectorLayer(layer.source(), layer.name(), layer.providerType(), options)
        if not fresh.isValid():
            return 'a worker cannot open it'
        if fresh.fields().names() != layer.fields().names():
            return 'it has joined or virtual fields'
        if fresh.dataProvider().encoding() != layer.dataProvider().encoding():
            return 'its text encoding was changed in the project'
    elif isinstance(layer, QgsRasterLayer):
        options = QgsRasterLayer.LayerOptions()
        options.skipCrsValidation = True
        fresh = QgsRasterLayer(layer.source(), layer.name(), layer.providerType(), options)
        if not fresh.isValid():
            return 'a worker cannot open it'
    else:
        return ''
    if fresh.crs() != layer.crs():
        return 'its CRS was changed in the project'
    return ''


def input_problem(value, context):
    """Why a separate worker process would read this input wrongly, or '' when it is fine.
    asMap() drops 'selected features only' without a warning, and a worker cannot see
    memory layers or unsaved edits, so the result would be silently wrong."""
    if isinstance(value, QgsProcessingFeatureSourceDefinition):
        if value.selectedFeaturesOnly:
            return 'it uses only the selected features'
        # these are newer than 3.0, so read them carefully
        if getattr(value, 'featureLimit', -1) != -1 or getattr(value, 'filterExpression', ''):
            return 'it has a feature limit or filter'
        # "iterate over this layer" or its own invalid-geometry choice
        if getattr(value, 'flags', 0):
            return 'it has its own options (iterate over features, or invalid geometries)'
    layer = _layer_of(value, context)
    if layer is None:
        return ''
    if layer.providerType() == 'memory':
        return 'it is a temporary layer that exists only inside QGIS'
    if isinstance(layer, QgsVectorLayer) and layer.isModified():
        return 'it has unsaved edits'
    if QgsProject.instance().mapLayer(layer.id()) is not None:
        return _differs_from_file(layer)
    return ''


def _input_values(alg, parameters):
    # (parameter, value) of every input that holds layers; a multi-layer input gives one per layer
    pairs = []
    for param in alg.parameterDefinitions():
        if param.isDestination() or param.type() not in LAYER_TYPES:
            continue
        value = parameters.get(param.name())
        if isinstance(value, (list, tuple)):
            for item in value:
                pairs.append((param, item))
        else:
            pairs.append((param, value))
    return pairs


def inputs_problem(alg, parameters, context):
    """Check everything a worker would see differently from this QGIS; returns the reason, or ''."""
    for param, value in _input_values(alg, parameters):
        problem = input_problem(value, context)
        if problem:
            return 'input "' + param.description() + '": ' + problem
    # the project can say how to convert between two crs, and a worker does not know that
    if context.transformContext().coordinateOperations():
        return 'the project has its own CRS transformations'
    return ''


def encoding_problem(value, path, context):
    """Why a worker would write the text of this output wrongly, or ''.
    a worker does not get the output encoding of the user, it always takes the one of the system."""
    driver_name = QgsVectorFileWriter.driverForExtension(os.path.splitext(path)[1])
    metadata = QgsVectorFileWriter.MetaData()
    if not driver_name or not QgsVectorFileWriter.driverMetadata(driver_name, metadata):
        return ''
    if metadata.compulsoryEncoding:
        return ''  # formats like GeoPackage have one fixed encoding
    wanted = ''
    if isinstance(value, QgsProcessingOutputLayerDefinition):
        wanted = value.createOptions.get('fileEncoding', '')
    wanted = (wanted or context.defaultEncoding() or 'system').lower().replace('-', '')
    if not workers.system_text_is_utf8() or wanted not in ('utf8', 'system'):
        return 'a worker cannot write the text encoding of ' + os.path.basename(path)
    return ''


def fix_cpg(path):
    """Put the real encoding name in the .cpg file of a Shapefile.
    workers write the word 'system' there, and GDAL and other programs do not know that name."""
    cpg_path = os.path.splitext(path)[0] + '.cpg'
    if not path.lower().endswith('.shp') or not os.path.exists(cpg_path):
        return
    # 'with' closes the file automatically
    with open(cpg_path, encoding='ascii', errors='replace') as cpg_file:
        name = cpg_file.read().strip().lower()
    if name == 'system':
        with open(cpg_path, 'w', encoding='ascii') as cpg_file:
            cpg_file.write('UTF-8')  # encoding_problem lets only UTF-8 systems come here


def _same_file(first, second):
    return os.path.realpath(first) == os.path.realpath(second)


def overwrites_input(alg, parameters, context, out_path):
    """True when an output would be written over one of the inputs."""
    for param, value in _input_values(alg, parameters):
        layer = _layer_of(value, context)
        if layer is not None and _same_file(layer.source().split('|')[0], out_path):
            return True
    return False


# a normal run skips or refuses invalid geometries (a Processing setting), but a worker never
# looks at them. so workers look for them first, and if there is one the normal run does the job
def layers_to_check(alg, parameters, context):
    """The vector inputs QGIS itself would check for invalid geometries."""
    layers = []
    if not compat.checks_geometry(context) or alg.provider().id() == 'gdal':
        return layers  # GDAL tools read the file by themselves, without this check
    for param, value in _input_values(alg, parameters):
        layer = _layer_of(value, context)
        if not isinstance(param, QgsProcessingParameterFeatureSource) or not isinstance(layer, QgsVectorLayer):
            continue
        # a point is always valid
        if layer.isSpatial() and 'Point' not in QgsWkbTypes.displayString(layer.wkbType()):
            layers.append(layer)
    return layers


def check_job(source, work_dir, number, context):
    """One worker job that writes only the invalid features of a source."""
    alg = QgsApplication.processingRegistry().algorithmById(CHECK_TOOL)
    out_path = os.path.join(work_dir, 'invalid_' + str(number) + '.gpkg')
    return alg.asMap({'INPUT': source, 'EXPRESSION': 'NOT is_valid($geometry)', 'OUTPUT': out_path}, context)


def stop_if_invalid(check_jobs, cores, is_canceled=None):
    """Run the check jobs; raises RunNormally when one finds an invalid geometry."""
    for result in workers.run_jobs(CHECK_TOOL, check_jobs, cores, is_canceled):
        if is_canceled is not None and is_canceled():
            raise workers.Cancelled('cancelled')
        ok, answer, seconds = result
        if not ok:
            raise RuntimeError('the geometry check failed: ' + answer)
        dataset = gdal.OpenEx(answer['OUTPUT'], gdal.OF_VECTOR)
        if dataset is None or dataset.GetLayer(0).GetFeatureCount() > 0:
            raise workers.RunNormally('an input has invalid geometries')
        dataset = None  # closes the file


def input_layer(alg, parameters, context):
    """Find the layer to cut and check that a worker process can read it."""
    problem = inputs_problem(alg, parameters, context)
    if problem:
        return None, problem
    layer = _layer_of(parameters.get(rules.split_parameter(alg)), context)
    if not isinstance(layer, QgsVectorLayer) or layer.providerType() != 'ogr':
        return None, 'the input is not a file layer'
    if layer.subsetString():
        return None, 'the input already has a filter'
    return layer, ''


def _open_ogr(layer):
    # (dataset, layer) of a file layer in GDAL, or (None, None). keep the dataset as long as the
    # layer is used: GDAL closes the file when the dataset is gone
    path, layer_name, layer_id = compat.source_parts(layer)
    try:
        dataset = gdal.OpenEx(path, gdal.OF_VECTOR)
    except RuntimeError:  # when GDAL exceptions are switched on
        dataset = None
    if dataset is None:
        return None, None
    if layer_name:
        return dataset, dataset.GetLayerByName(layer_name)
    return dataset, dataset.GetLayer(int(layer_id or 0))


def fid_filter_is_safe(layer):
    """True when GDAL's filter word FID means the real feature id of this layer.
    a layer saved from a GeoPackage often has a normal attribute that is also called fid. old GDAL
    (3.0) then filters by the attribute, and the features outside its range would be lost.
    Time O(F), only for layers with such an attribute."""
    dataset, ogr_layer = _open_ogr(layer)
    if ogr_layer is None:
        return False
    column = ogr_layer.GetLayerDefn().GetFieldIndex('fid')  # upper and lower case are the same here
    if column < 0:
        return True
    # find one feature where the attribute and the real id are different, and filter for it
    feature = ogr_layer.GetNextFeature()
    while feature is not None and feature.GetFieldAsString(column) == str(feature.GetFID()):
        feature = ogr_layer.GetNextFeature()
    if feature is None:
        return True  # they are the same everywhere, so it does not matter which one GDAL takes
    real_id = feature.GetFID()
    ogr_layer.SetAttributeFilter('FID = ' + str(real_id))
    ogr_layer.ResetReading()
    found = ogr_layer.GetNextFeature()
    return found is not None and found.GetFID() == real_id


def fid_info(layer):
    """How to filter this layer by feature id, and its lowest and highest id.
    Returns (expression, low, high), or None when GDAL cannot open the file or it has no features."""
    dataset, ogr_layer = _open_ogr(layer)
    if ogr_layer is None:
        return None
    column = ogr_layer.GetFIDColumn()
    del ogr_layer, dataset  # closes the file

    provider = layer.dataProvider()
    index = layer.fields().indexFromName(column) if column else -1
    # use the column only when QGIS also treats it as the primary key (GeoPackage, SQLite ...);
    # GeoJSON, for example, reports a user "id" field that can be text, empty or repeated
    if index >= 0 and index in provider.pkAttributeIndexes():
        # read from its index, Time O(log F)
        low = provider.minimumValue(index)
        high = provider.maximumValue(index)
        expression = '"' + column + '"'
    else:
        # formats without one (Shapefile, GeoJSON ...): GDAL's FID, read once, Time O(F) with no geometry
        request = QgsFeatureRequest()
        request.setFlags(compat.no_geometry_flag())
        request.setNoAttributes()
        low = None
        high = None
        for feature in layer.getFeatures(request):
            if low is None or feature.id() < low:
                low = feature.id()
            if high is None or feature.id() > high:
                high = feature.id()
        expression = 'FID'
    if low is None or high is None:
        return None
    return expression, int(low), int(high)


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
def _run_sample(alg, parameters, context, subset_layer, subset, outputs):
    # run the tool on a few features in this QGIS; returns (seconds, results, context)
    import processing  # imported here: the processing plugin loads after this module

    sample_parameters = _parameters_for(alg, parameters, subset_layer, subset, outputs)
    sample_context = QgsProcessingContext()
    # the dialog names layers of the open project by their id, and only the project can find those
    sample_context.setProject(QgsProject.instance())
    sample_context.setInvalidGeometryCheck(context.invalidGeometryCheck())
    start = time.monotonic()
    results = processing.run(alg.id(), sample_parameters, context=sample_context)
    return time.monotonic() - start, results, sample_context


def _count_vertices(layer):
    # output vertices decide the merge cost; a row without geometry counts as one
    vertices = 0
    for feature in layer.getFeatures():
        if feature.hasGeometry():
            vertices = vertices + feature.geometry().constGet().nCoordinates()
        else:
            vertices = vertices + 1
    return vertices


def estimate_seconds(alg, parameters, context, layer, fid_expression, low, high):
    """Guess the time of a normal run. Returns (fixed seconds, feature seconds, output vertices).
    fixed is the work done once, like preparing the overlay: every worker has to repeat it.
    feature seconds is the work that grows with the layer: only this part is shared."""
    span = high - low + 1
    sample_count = max(int(span * config.SAMPLE_FRACTION), min(span, config.SAMPLE_MIN_FEATURES))
    # the sample runs inside the QGIS window, so keep it short on huge layers
    sample_count = min(sample_count, config.SAMPLE_MAX_FEATURES)
    outputs = {}
    for output in alg.destinationParameterDefinitions():
        value = parameters.get(output.name())
        if value is not None and value != '':  # skipped optional outputs stay skipped
            outputs[output.name()] = 'TEMPORARY_OUTPUT'

    # with one feature almost only the fixed work is left. run it twice and keep the faster one,
    # because the first run also fills the disk cache
    one_feature = fid_expression + ' <= ' + str(low)
    fixed_seconds = _run_sample(alg, parameters, context, layer, one_feature, outputs)[0]
    fixed_seconds = min(fixed_seconds, _run_sample(alg, parameters, context, layer, one_feature, outputs)[0])

    sample = fid_expression + ' <= ' + str(low - 1 + sample_count)
    sample_seconds, results, sample_context = _run_sample(alg, parameters, context, layer, sample, outputs)
    vertices = 0
    for name in outputs:
        out_layer = results.get(name)
        if isinstance(out_layer, str):
            out_layer = QgsProcessingUtils.mapLayerFromString(out_layer, sample_context)
        if isinstance(out_layer, QgsVectorLayer):
            vertices = vertices + _count_vertices(out_layer)

    scale = span / sample_count
    feature_seconds = max(sample_seconds - fixed_seconds, 0) * scale
    return fixed_seconds, feature_seconds, vertices * scale


def split_gain(start_seconds, fixed_seconds, feature_seconds, output_vertices, cores):
    """Predict how many times faster the split run is, with the numbers measured on this machine."""
    normal_seconds = fixed_seconds + feature_seconds
    run_seconds = fixed_seconds + feature_seconds / (calibration.value('efficiency') * cores)
    merge_seconds = output_vertices * calibration.value('merge_seconds_per_vertex')
    return normal_seconds / (start_seconds + run_seconds + merge_seconds)


def _other_inputs_bytes(alg, parameters, context):
    # total file size of the inputs that are not cut
    total = 0
    for param, value in _input_values(alg, parameters):
        layer = _layer_of(value, context)
        if layer is None or param.name() == rules.split_parameter(alg):
            continue
        path = layer.source().split('|')[0]
        if os.path.isfile(path):
            total = total + os.path.getsize(path)
    return total


# steps 1-4 together
def make_plan(alg, parameters, context, cores):
    """Decide whether to split, and build the part jobs if so."""
    splittable, reason = rules.is_splittable(alg, parameters)
    if not splittable:
        return None, reason

    layer, reason = input_layer(alg, parameters, context)
    if layer is None:
        return None, reason

    # every output must be a file the merge can write
    final_paths = {}
    for output in alg.destinationParameterDefinitions():
        value = parameters.get(output.name())
        if value is None or value == '':
            continue  # an optional output the user skipped
        path = _output_path(value)
        if path is None:
            return None, 'an output is not a file'
        if not QgsVectorFileWriter.driverForExtension(os.path.splitext(path)[1]):
            return None, 'GDAL has no writer for the output format of ' + os.path.basename(path)
        if overwrites_input(alg, parameters, context, path):
            return None, 'an output would replace an input file'
        problem = encoding_problem(value, path, context)
        if problem:
            return None, problem
        final_paths[output.name()] = path
    if not final_paths:
        return None, 'the tool has no file output'
    if workers.qgis_process_path() is None:
        return None, 'qgis_process was not found'

    if layer.featureCount() == 0:
        return None, 'the layer is empty'
    ids = fid_info(layer)
    if ids is None:
        return None, 'GDAL cannot open the input file'
    fid_expression, low, high = ids
    if fid_expression == 'FID' and not fid_filter_is_safe(layer):
        return None, 'this GDAL mixes up the attribute "fid" with the feature id'
    if high - low + 1 < cores:
        return None, 'the layer has fewer features than cores'

    # every worker loads the other inputs whole, so count them in its memory
    worker_bytes = calibration.worker_bytes(alg.id())
    if worker_bytes is not None:
        worker_bytes = worker_bytes + _other_inputs_bytes(alg, parameters, context)
    cores = memory.cores_that_fit(cores, worker_bytes, config.MEMORY_SHARE)
    if cores < 2:
        return None, 'there is not enough free memory for 2 workers'

    fixed_seconds, feature_seconds, output_vertices = estimate_seconds(alg, parameters, context, layer,
                                                                       fid_expression, low, high)
    start_seconds = calibration.worker_start_seconds(alg.id())
    check_layers = layers_to_check(alg, parameters, context)
    cut_is_checked = False
    for other in check_layers:
        if other.source() == layer.source():
            cut_is_checked = True
    if check_layers:
        # the geometry check is one more round of workers
        start_seconds = start_seconds + calibration.worker_start_seconds(CHECK_TOOL)
    gain = split_gain(start_seconds, fixed_seconds, feature_seconds, output_vertices, cores)
    if gain < config.MIN_GAIN:
        return None, 'splitting would not be faster (estimated ' + format(gain, '.2f') + ' times)'

    plan = SplitPlan()
    plan.outputs = final_paths
    plan.cores = cores
    plan.fixed_seconds = fixed_seconds
    plan.feature_seconds = feature_seconds
    plan.output_vertices = output_vertices
    plan.start_seconds = start_seconds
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
        subset = fid_expression + ' > ' + str(low_fid) + ' AND ' + fid_expression + ' <= ' + str(high_fid)
        part_parameters = _parameters_for(alg, parameters, layer, subset, output_paths)
        plan.jobs.append(alg.asMap(part_parameters, context))
        if cut_is_checked:
            plan.check_jobs.append(check_job(_source_with_subset(layer, subset), plan.work_dir, i, context))
        i = i + 1
    for other in check_layers:
        if other.source() != layer.source():
            plan.check_jobs.append(check_job(other.source(), plan.work_dir, len(plan.check_jobs), context))

    plan.reason = ('estimated ' + format(fixed_seconds + feature_seconds, '.1f') + ' s normally, about '
                   + format(gain, '.1f') + ' times faster on ' + str(cores) + ' cores')
    return plan, plan.reason


def _delete_output(path, driver_name):
    # the GDAL driver also deletes the files that belong to it (.shx and .dbf of a Shapefile)
    if not os.path.exists(path):
        return
    try:
        gdal.GetDriverByName(driver_name).Delete(path)
    except RuntimeError:  # when GDAL exceptions are switched on
        pass
    if os.path.exists(path):
        os.remove(path)  # raises a readable error when another program holds the file


# Step 6: merge (Time O(V) for V output vertices, Space O(1): GDAL streams one feature at a time)
def merge_parts(part_paths, out_path):
    """Write all part layers into one file, in the format of out_path."""
    # read each part's layer name (qgis_process names it after the file)
    layer_xml = ''
    for i in range(len(part_paths)):
        fix_cpg(part_paths[i])
        try:
            dataset = gdal.OpenEx(part_paths[i], gdal.OF_VECTOR)
        except RuntimeError:  # when GDAL exceptions are switched on
            dataset = None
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
    with open(vrt_path, 'w', encoding='utf-8') as vrt_file:
        vrt_file.write(vrt_text)

    driver = QgsVectorFileWriter.driverForExtension(os.path.splitext(out_path)[1])
    _delete_output(out_path, driver)  # QGIS overwrites an existing output file, so do the same
    options = ['-gt', 'unlimited', '-nln', out_name]
    if driver == 'ESRI Shapefile':
        options.extend(['-lco', 'ENCODING=UTF-8'])
    # no gdal.UseExceptions(): it would change GDAL for all of QGIS, so check the result instead
    try:
        result = gdal.VectorTranslate(out_path, vrt_path, format=driver, options=options)
        error_text = gdal.GetLastErrorMsg()
    except RuntimeError as error:  # when someone else switched GDAL exceptions on
        result = None
        error_text = str(error)
    if result is None:
        _delete_output(out_path, driver)  # do not leave a half-written output behind
        raise RuntimeError('merge failed: ' + error_text)
    result = None  # closes and flushes the output file
    os.remove(vrt_path)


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
def run_plan(alg_id, plan, is_canceled=None, on_progress=None):
    """Run every part, merge them, and delete the part files.
    Raises Cancelled after Cancel; any other exception means the normal run should do the job."""
    try:
        start = time.monotonic()
        stop_if_invalid(plan.check_jobs, plan.cores, is_canceled)
        results = workers.run_jobs(alg_id, plan.jobs, plan.cores, is_canceled, on_progress)
        plan.worker_seconds = time.monotonic() - start
        if is_canceled is not None and is_canceled():
            raise workers.Cancelled('cancelled')
        part_results = []
        for i in range(len(results)):
            ok, answer, seconds = results[i]
            if not ok:
                raise RuntimeError('part ' + str(i + 1) + ' failed: ' + answer)
            part_results.append(answer)

        start = time.monotonic()
        for name in plan.outputs:
            merge_parts(plan.parts[name], plan.outputs[name])
            workers.flush_to_disk(plan.outputs[name])
        plan.merge_seconds = time.monotonic() - start
        return combine_results(plan, part_results)
    finally:
        # the parts are only needed until the merge is written
        shutil.rmtree(plan.work_dir, ignore_errors=True)
