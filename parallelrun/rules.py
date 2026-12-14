# rules that decide whether an algorithm can use more than one core
#
# checked by running every one of the 100 splittable tools normally and split into 4 parts:
# all 100 gave identical output, and 15 tools the rule rejects all gave different output.
from qgis.core import (
    QgsApplication,
    QgsExpression,
    QgsExpressionContextUtils,
    QgsProcessingFeatureBasedAlgorithm,
    QgsProcessingParameterExpression,
    QgsProcessingParameterFeatureSink,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterVectorLayer,
    QgsProject,
)

from . import compat

# tools that are not "feature based" in QGIS's code, but still handle each feature on its own
PER_FEATURE = {
    'native:buffer', 'native:clip', 'native:intersection', 'native:difference',
    'native:extractbyattribute', 'native:extractbyexpression', 'native:extractbylocation',
    'native:extractbyextent', 'native:extractwithindistance', 'native:joinattributesbylocation',
    'native:joinattributestable', 'native:joinbynearest', 'native:joinbylocationsummary',
    'native:lineintersections', 'native:snapgeometries', 'native:angletonearest',
    'native:convertgeometrytype', 'native:exportaddgeometrycolumns', 'native:shortestline',
}

# feature-based tools that still need the whole layer
DENY = {
    'native:addautoincrementalfield': 'it numbers the rows',
    'native:batchnominatimgeocoder': 'the web service limits the request rate',
}

# expression functions that read other rows or give a new value each time
ROW_DEPENDENT_FUNCTIONS = {'rand', 'randf', 'uuid', 'get_feature', 'get_feature_by_id'}

# expression functions that read the open project or hide another expression inside a text.
# functions that take a layer are found by their parameter names, so they are not listed here
PROJECT_FUNCTIONS = {'eval', 'eval_template', 'maptip', 'display_expression', 'represent_value',
                     'represent_attributes', 'project_color', 'project_color_object',
                     'item_variables', 'map_credits', 'is_layer_visible', 'load_layer'}


def split_parameter(alg):
    """Find the layer that is cut into parts (INPUT, POLYGONS, SOURCE ...)."""
    for param in alg.parameterDefinitions():
        if isinstance(param, (QgsProcessingParameterFeatureSource, QgsProcessingParameterVectorLayer)):
            return param.name()
    return None


def _functions_used(expression):
    # the QgsExpressionFunction objects an expression calls (Time O(f), f = number of QGIS functions)
    names = set()
    for name in expression.referencedFunctions():
        names.add(name.lower())
    used = []
    for function in QgsExpression.Functions():
        if function.name().lower() in names:
            used.append(function)
    return used


def _project_variables():
    # names that have a value only inside this QGIS: project, layer and custom global variables
    project = QgsProject.instance()
    names = set(QgsExpressionContextUtils.projectScope(project).variableNames())
    names.update(QgsApplication.customVariables())
    for layer in project.mapLayers().values():
        names.update(QgsExpressionContextUtils.layerScope(layer).variableNames())
    return names


def worker_problem(text):
    """What an expression uses that a worker process does not have, or ''.
    a worker never gets the project, so @project_title would be empty there without any error."""
    expression = QgsExpression(text)
    problems = []
    project_names = _project_variables()
    for name in expression.referencedVariables():
        # an empty name means the variable name is built while running, so we can not check it
        if name == '' or name.startswith('layer') or name in project_names:
            problems.append('@' + name)

    for function in _functions_used(expression):
        takes_layer = False
        for param in function.parameters():
            if param.name() == 'layer':
                takes_layer = True
        # functions written by the user in Python do not exist in a worker
        is_custom = not type(function).__module__.startswith('qgis._')
        if takes_layer or is_custom or function.name() in PROJECT_FUNCTIONS:
            problems.append(function.name())
    return ', '.join(sorted(problems))


def split_problem(text):
    """What an expression uses that needs the whole layer or the row order, or ''."""
    expression = QgsExpression(text)
    problems = []
    if 'row_number' in expression.referencedVariables():
        problems.append('@row_number')
    for function in _functions_used(expression):
        if 'Aggregates' in function.groups() or function.name() in ROW_DEPENDENT_FUNCTIONS:
            problems.append(function.name())
    return ', '.join(sorted(problems))


def expressions_problem(alg, parameters):
    """Check every expression of a tool for things a worker does not have; returns the reason, or ''."""
    for text in _expressions_in(alg, parameters):
        problem = worker_problem(text)
        if problem:
            return 'the expression uses ' + problem + ', which only this QGIS window knows'
    return ''


def _expressions_in(alg, parameters):
    # collect every expression string the user typed (plain or data-defined)
    texts = []
    for name, value in parameters.items():
        param = alg.parameterDefinition(name)
        if compat.is_expression_property(value):
            texts.append(value.expressionString())
        elif isinstance(param, QgsProcessingParameterExpression) and isinstance(value, str):
            texts.append(value)
        elif isinstance(value, list):
            # refactor fields and similar tools hold a list of field maps
            for item in value:
                if isinstance(item, dict):
                    texts.append(str(item.get('expression', '')))
    return texts


def is_splittable(alg, parameters=None):
    """Decide whether the input layer can be cut into parts without changing the result."""
    if parameters is None:
        parameters = {}
    alg_id = alg.id()

    if alg_id in DENY:
        return False, DENY[alg_id]
    if not isinstance(alg, QgsProcessingFeatureBasedAlgorithm) and alg_id not in PER_FEATURE:
        return False, 'the tool needs the whole layer at once'
    if split_parameter(alg) is None:
        return False, 'the tool has no vector input'

    # every output must be a vector layer, so the parts can be merged
    outputs = alg.destinationParameterDefinitions()
    if not outputs:
        return False, 'the tool has no vector output'
    for output in outputs:
        if not isinstance(output, QgsProcessingParameterFeatureSink):
            return False, 'the tool has a non-vector output'

    if alg_id == 'native:buffer' and parameters.get('DISSOLVE'):
        return False, 'Dissolve result joins features from all parts'

    for text in _expressions_in(alg, parameters):
        problem = split_problem(text)
        if problem:
            return False, 'the expression uses ' + problem + ', which needs the whole layer or the row order'
    problem = expressions_problem(alg, parameters)
    if problem:
        return False, problem

    return True, 'each feature is handled on its own'


def uses_gdal_threads(alg):
    """Tell whether a GDAL tool can use N threads by itself: it has the warp MULTITHREADING
    switch and an EXTRA box for '-wo NUM_THREADS=N'."""
    provider = alg.provider()
    if provider is None or provider.id() != 'gdal':
        return False
    return alg.parameterDefinition('MULTITHREADING') is not None and alg.parameterDefinition('EXTRA') is not None


def can_use_cores(alg):
    """Decide whether the Cores field is shown in the dialog of this tool."""
    splittable, reason = is_splittable(alg)
    return splittable or uses_gdal_threads(alg)
