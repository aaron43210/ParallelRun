# Parallel Anything settings
#
# nothing here describes one machine: start-up time and speed are measured on each computer
# (calibration.py). these are only choices about how careful the plugin is.
import os

# saved core count in the QGIS settings
SETTING_CORES = 'parallelrun/cores'

# name used in the message bar and the log panel
TAG = 'Parallel Anything'

# every core this computer has; the field starts at all of them
MAX_CORES = os.cpu_count() or 1
DEFAULT_CORES = MAX_CORES

# the speed check runs the tool on 1% of the layer, but on at least this many features,
# so the fixed cost of one small run does not make a tiny layer look slow
SAMPLE_FRACTION = 0.01
SAMPLE_MIN_FEATURES = 2000
SAMPLE_MAX_FEATURES = 20000  # the sample runs in the QGIS window, so never let it run long

# split only when the prediction says at least this many times faster (a safety margin)
MIN_GAIN = 1.2

# share of the free memory the workers may fill; the rest stays for QGIS and the system
MEMORY_SHARE = 0.8
