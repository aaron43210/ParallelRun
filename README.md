# Parallel Anything

A QGIS plugin that runs Processing tools faster on the number of CPU cores you choose. After you install it, a **Cores** field shows up in the dialog of every tool that can use it, and in every batch dialog. Pure Python, nothing else to download.

**Status:** stable. Works on QGIS 3.24 and newer, including QGIS 4. On QGIS 3.0 to 3.23 it loads but adds nothing, because those versions cannot run a tool in a separate process. Every push is tested on Linux (QGIS 3.22, 3.24, 3.28, 3.34, 3.40, 3.44, 4.0, 4.2, 4.4) and on Windows (current LTR). macOS is tested by hand on 3.44.

| Folder | Contents |
|---|---|
| `parallelrun/` | The QGIS plugin |
| `tests/` | Tests, run with QGIS's own Python |
| `benchmarks/` | Scripts behind the speed numbers below |

## Install for development (macOS)

```sh
ln -s "$PWD/parallelrun" "$HOME/Library/Application Support/QGIS/QGIS3/profiles/default/python/plugins/parallelrun"
```

Then enable **Parallel Anything** in Plugins > Manage and Install Plugins.

## How it works

**Topics:** a **Cores** field in the normal dialog of every tool that can use it, and in every batch dialog.

**Algorithm (normal dialog):**

1. Show the field only when the tool can use it (`rules.py`): vector tools that handle each feature on its own, plus the GDAL warp tools.
2. On Run with Cores = 1, run the normal QGIS way.
3. For GDAL warp tools, add `-multi -wo NUM_THREADS=N` and run the normal QGIS way.
4. For vector tools, check that a worker process would read exactly what QGIS shows (`split_run.py`). See the list below. If not, run normally.
5. Lower the core count when the workers would not fit in free memory (`memory.py`).
6. Time the tool on one feature (the work every worker repeats) and on 1% of the layer. Split only when the predicted gain is at least 1.2 times.
7. Look for invalid geometries with N workers, when the Processing settings say they matter.
8. Cut the feature id range into N parts. Run each part in its own `qgis_process`, N at once (`workers.py`).
9. Merge the parts with one GDAL write, then delete them.
10. If a worker fails at any step, run the tool again the normal QGIS way.

**Batch dialog (`parallel_batch.py`):** each row is one worker job, N rows at a time. Every row needs an output file; temporary outputs are refused.

**When it runs the normal way instead.** The reason is written in the *Parallel Anything* log panel.

- The input is a memory layer or a database layer, has unsaved edits, a selection or a filter, or uses "iterate over this layer".
- The layer was changed only inside the project: joined or virtual fields, another CRS, another text encoding.
- An expression uses the project, another layer, a custom function, or (when splitting) an aggregate or the row number.
- An input has invalid geometries, or the output would replace an input file.
- The layer is too small to gain.

**Nothing is fixed to one computer.** Worker start-up time and memory are measured on your computer the first time the plugin loads, and the speed numbers improve after every split run (`calibration.py`).

**Complexity** (F = input features, V = output vertices, N = cores):

| Step | Time | Extra space |
|---|---|---|
| Rule check | O(P) for P parameters | O(1) |
| Lowest and highest id | O(log F) for GeoPackage, O(F) for Shapefile and GeoJSON | O(1) |
| Cut into ranges | O(N) | O(N) |
| 1% sample (at most 20,000 features) | O(F / 100) | O(F / 100), the sample output |
| Workers | O(F / N) wall time | N processes, and the parts on disk |
| Merge | O(V), one pass | O(1): GDAL streams one feature at a time |

**Measured** (M4 Pro, 12 cores, 8 cores used, while macOS was also indexing the disk, so a free computer should do better). The times include the sample, the geometry check and the merge:

| Job | Normal | 8 cores | Times faster |
|---|---|---|---|
| Intersection, 60,000 polygons | 4.4 s | 2.7 to 3.1 s | 1.4 to 1.6 |
| Clip, 300,000 polygons | 7.7 s | 6.5 s | 1.2 |
| Batch of 8 Buffer jobs | 10.2 s | 2.4 to 3.4 s | 3.0 to 4.2 |
| Buffer, 480,000 points, 30 segments | 9.6 s | runs normally, because the merge would cost more than it saves | 1 |

Batch runs gain the most. A single run gains when the tool works hard on each feature.

**Tests:** run each one with `tests/run_in_qgis.sh -u tests/<file>`. They use their own settings folder, not your QGIS profile.

| File | Checks |
|---|---|
| `smoke_plugin.py` | install, uninstall, old QGIS |
| `test_single_dialog.py` | normal dialog, split results equal normal results, every "runs normally" case |
| `test_parallel_batch.py` | batch results, QGIS stays usable |
| `test_cancel.py` | Cancel stops every worker |

## Make a release

1. Set the new `version=` in `parallelrun/metadata.txt` and commit it.
2. `git tag v<version>` and `git push origin v<version>`. GitHub runs every check again and puts `parallel_anything.zip` on the releases page.
3. Upload that zip as a new version on the plugin's page at [plugins.qgis.org](https://plugins.qgis.org/) (or at [plugins.qgis.org/plugins/add/](https://plugins.qgis.org/plugins/add/) for a first upload).

To build the zip on your own computer, run `./build_zip.sh`.
