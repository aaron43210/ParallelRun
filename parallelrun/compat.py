# small helpers so the plugin loads on every QGIS from 3.0 to 4.x
#
# the real work needs QgsProcessingAlgorithm.asMap() and 'qgis_process run <alg> -' (QGIS 3.24+).
# on older QGIS the plugin loads, says so once, and adds nothing.
from qgis.core import Qgis, QgsProcessingAlgorithm, QgsProperty

MIN_WORKING_VERSION = '3.24'

# asMap() came together with JSON input for qgis_process
HAS_WORKERS = hasattr(QgsProcessingAlgorithm, 'asMap')


def level(name):
    """Message level by name ('Info', 'Warning' ...), old style (Qgis.Info) or new (Qgis.MessageLevel.Info)."""
    message_level = getattr(Qgis, 'MessageLevel', None)
    if message_level is not None and hasattr(message_level, name):
        return getattr(message_level, name)
    return getattr(Qgis, name)


def is_expression_property(value):
    """True when a data-defined value is an expression (the enum moved in QGIS 3.36 / 4)."""
    if not isinstance(value, QgsProperty):
        return False
    property_type = getattr(Qgis, 'PropertyType', None)
    if property_type is not None and hasattr(property_type, 'Expression'):
        return value.propertyType() == property_type.Expression
    return value.propertyType() == QgsProperty.ExpressionBasedProperty


def source_path(layer):
    """File path of an ogr layer, without '|layername=...' and other options."""
    try:
        from qgis.core import QgsProviderRegistry
        return QgsProviderRegistry.instance().decodeUri('ogr', layer.source()).get('path', '')
    except (ImportError, AttributeError):
        # decodeUri is 3.10+, so cut the options off by hand
        return layer.source().split('|')[0]


def has_methods(cls, names):
    """True when the class has every method in names (QGIS dialogs change between releases)."""
    for name in names:
        if not hasattr(cls, name):
            return False
    return True


def call_if_present(obj, name, *args, **kwargs):
    """Call obj.name(...) only if this QGIS has it; skip quietly otherwise."""
    method = getattr(obj, name, None)
    if method is not None:
        return method(*args, **kwargs)
    return None
