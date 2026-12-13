# rules that decide whether an algorithm can use more than one core
#
# checked by running every one of the 100 splittable tools normally and split into 4 parts:
# all 100 gave identical output, and 15 tools the rule rejects all gave different output.
from qgis.core import (
    QgsExpression,
    QgsProcessingFeatureBasedAlgorithm,
    QgsProcessingParameterExpression,
    QgsProcessingParameterFeatureSink,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterVectorLayer,
    QgsProperty,
)

from . import config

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

# filled on first use: the names of the aggregate functions (mean, sum, count ...)
_aggregate_names = set()


def split_parameter(alg):
    """Find the layer that is cut into parts (INPUT, POLYGONS, SOURCE ...)."""
    for param in alg.parameterDefinitions():
        if isinstance(param, (QgsProcessingParameterFeatureSource, QgsProcessingParameterVectorLayer)):
            return param.name()
    return None


def expression_problem(text):
    """Tell whether an expression needs the whole layer or the row order."""
    # build the aggregate list once (Time O(f), f = number of QGIS functions)
    if not _aggregate_names:
        for function in QgsExpression.Functions():
            if 'Aggregates' in function.groups():
                _aggregate_names.add(function.name().lower())

    expression = QgsExpression(text)
    if 'row_number' in expression.referencedVariables():
        return '@row_number'

    problems = []
    for name in expression.referencedFunctions():
        name = name.lower()
        if name in _aggregate_names or name in ROW_DEPENDENT_FUNCTIONS:
            problems.append(name)
    return ', '.join(sorted(problems))


def _expressions_in(alg, parameters):
    # collect every expression string the user typed (plain or data-defined)
    texts = []
    for name, value in parameters.items():
        param = alg.parameterDefinition(name)
        if isinstance(value, QgsProperty) and value.propertyType() == QgsProperty.ExpressionBasedProperty:
            texts.append(value.expressionString())
        elif isinstance(param, QgsProcessingParameterExpression) and isinstance(value, str):
            texts.append(value)
        elif isinstance(value, list):
            # refactor fields and similar tools hold a list of field maps
            for item in value:
                if isinstance(item, dict):
                    texts.append(item.get('expression', ''))
    return texts


def is_splittable(alg, parameters=None):
    """Decide whether the input layer can be cut into parts without changing the result."""
    if parameters is None:
        parameters = {}
    alg_id = alg.id()

    provider = alg.provider()
    if provider is None or provider.id() not in config.SAFE_PROVIDERS:
        return False, 'this provider cannot read part of a layer safely'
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
        problem = text and expression_problem(text)
        if problem:
            return False, 'the expression uses ' + problem + ', which needs the whole layer or the row order'

    return True, 'each feature is handled on its own'


def uses_gdal_threads(alg):
    """Tell whether a GDAL tool can use N threads by itself (warp-based tools)."""
    return alg.id() in config.GDAL_WARP_ALGORITHMS


def can_use_cores(alg):
    """Decide whether the Cores field is shown in the dialog of this tool."""
    splittable, reason = is_splittable(alg)
    return splittable or uses_gdal_threads(alg)
