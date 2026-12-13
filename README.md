# Parallel Anything

A QGIS plugin that runs Processing tools faster on the number of CPU cores you choose. After you install it, a **Cores** field shows up in the dialog of every tool that can use it, and in every batch dialog. Pure Python, nothing else to download.

**Status:** experimental. Works on QGIS 3.24 to 4.x (tested on 3.44, macOS). On QGIS 3.0 to 3.23 it loads but adds nothing, because those versions cannot run a tool in a separate process.

| Folder | Contents |
|---|---|
| `parallelrun/` | The QGIS plugin |
| `tests/` | Tests, run with QGIS's own Python |
| `benchmarks/` | Scripts behind the speed numbers below |

## Install for development (macOS)

```sh
ln -s "$PWD/parallelrun" "$HOME/Library/Application Support/QGIS/QGIS3/profiles/default/python/plugins/parallelrun"
```

Then enable **Parallel Anything** in Plugins > Manage and Install Plugins, with experimental plugins shown.

## How it works

**Topics:** a **Cores** field in the normal dialog of every tool that can use it, and in every batch dialog.

**Algorithm (normal dialog, `parallelrun/single_dialog.py`, `parallelrun/split_run.py`):**

1. Show the field only when `rules.can_use_cores()` is true: 100 native vector tools that handle each feature on its own, plus the GDAL warp tools.
2. On Run with Cores = 1, run the normal QGIS way.
3. For GDAL warp tools, add `-multi -wo NUM_THREADS=N` and run the normal QGIS way.
4. For vector tools, check the input: a GeoPackage on disk, with no selection, no unsaved edits and at least 20,000 features. Otherwise run normally.
5. Time the tool on 1% of the layer. Split only when the predicted gain is at least 1.2 times.
6. Cut the fid range into N parts. Run each part in its own `qgis_process`, N at once.
7. Merge the parts with one GDAL write from a VRT union, then delete the parts.

**Complexity** (F = input features, V = output vertices, N = cores):

| Step | Time | Extra space |
|---|---|---|
| Rule check | O(P) for P parameters | O(1) |
| Lowest and highest fid | O(log F), from the primary key index | O(1) |
| Cut into ranges | O(N) | O(N) |
| 1% sample | O(F / 100) | O(F / 100), the sample output |
| Workers | O(F / N) wall time | N processes |
| Merge | O(V), one pass | O(1): GDAL streams one feature at a time |

**Measured (M4 Pro, 12 cores):** Intersection on 60,000 polygons ran 2.09 times faster on 8 cores, including the sample, with identical output. A batch of 8 Buffer jobs ran 3.60 times faster.

**Tests:** `tests/run_in_qgis.sh -u tests/test_single_dialog.py`, `tests/run_in_qgis.sh tests/test_parallel_batch.py`, `tests/run_in_qgis.sh tests/smoke_plugin.py`.
