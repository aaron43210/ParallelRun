# Parallel Anything settings (constants used by every module)
import os

# saved core count in the QGIS settings
SETTING_CORES = 'parallelrun/cores'

# name used in the message bar and the log panel
TAG = 'Parallel Anything'

# highest core count offered, and the default (gains stop growing above 8 in our tests)
MAX_CORES = os.cpu_count() or 1
DEFAULT_CORES = min(MAX_CORES, 8)

# a layer smaller than this is never split: no tool gained below it in the benchmarks
MIN_SPLIT_FEATURES = 20000

# the 1% sample used to estimate the normal run time
SAMPLE_FRACTION = 0.01

# measured on an M4 Pro with QGIS 3.44 (see benchmarks/)
WORKER_START_SECONDS = 0.8        # start one qgis_process and open the input part
PARALLEL_EFFICIENCY = 0.75        # N workers run about 0.75 * N times faster, not N times
MERGE_SECONDS_PER_VERTEX = 4e-6 / 33   # VRT-union merge: about 4 microseconds per 33-vertex polygon
SAMPLE_OVERESTIMATE = 1.2         # the 1% sample times 100 reads about 1.2 times too high
MIN_GAIN = 1.2                    # split only when it should be at least 1.2 times faster

# providers whose algorithms read a '|subset=' source correctly (gdal, grass and pdal do not)
SAFE_PROVIDERS = ('native', 'qgis', '3d')

# providers written in C++, which can start without Python (half the start-up time)
NO_PYTHON_PROVIDERS = ('native', '3d')

# GDAL algorithms that use N threads through '-multi -wo NUM_THREADS=N' (4 times faster on 8 cores)
GDAL_WARP_ALGORITHMS = ('gdal:warpreproject', 'gdal:cliprasterbymasklayer')
