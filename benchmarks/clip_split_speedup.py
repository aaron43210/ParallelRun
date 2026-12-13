# Is one native:clip faster when split into N fid ranges, clipped in N qgis_process workers and merged?
# Run with tests/run_in_qgis.sh benchmarks/clip_split_speedup.py
import json, os, subprocess, tempfile, time
from concurrent.futures import ThreadPoolExecutor
from qgis.core import QgsApplication, QgsVectorLayer
app = QgsApplication([], True); app.initQgis()
import processing
from processing.core.Processing import Processing
Processing.initialize()
Q = os.path.join(QgsApplication.applicationDirPath(), 'qgis_process')
if not os.path.isfile(Q): Q = '/Applications/QGIS-LTR.app/Contents/MacOS/qgis_process'
d = tempfile.mkdtemp(); p = lambda n: os.path.join(d, n)
E = '0,100000,0,100000 [EPSG:3857]'
processing.run('native:randompointsinextent', {'EXTENT': E, 'POINTS_NUMBER': 300000, 'TARGET_CRS': 'EPSG:3857', 'OUTPUT': p('pts.gpkg')})
processing.run('native:buffer', {'INPUT': p('pts.gpkg'), 'DISTANCE': 150, 'SEGMENTS': 8, 'OUTPUT': p('big.gpkg')})
processing.run('native:randompointsinextent', {'EXTENT': E, 'POINTS_NUMBER': 300, 'TARGET_CRS': 'EPSG:3857', 'OUTPUT': p('ov_pts.gpkg')})
processing.run('native:buffer', {'INPUT': p('ov_pts.gpkg'), 'DISTANCE': 3000, 'SEGMENTS': 30, 'OUTPUT': p('overlay.gpkg')})
n = QgsVectorLayer(p('big.gpkg')).featureCount()
t = time.monotonic(); processing.run('native:clip', {'INPUT': p('big.gpkg'), 'OVERLAY': p('overlay.gpkg'), 'OUTPUT': p('one.gpkg')}); normal = time.monotonic() - t
print(f'{n} polygons, normal clip in QGIS: {normal:.2f} s', flush=True)
def job(i, N):
    a, b = i * n // N, (i + 1) * n // N
    inp = {'inputs': {'INPUT': p('big.gpkg') + f'|layername=big|subset=fid > {a} AND fid <= {b}', 'OVERLAY': p('overlay.gpkg'), 'OUTPUT': p(f'part{N}_{i}.gpkg')}}
    r = subprocess.run([Q, 'run', 'native:clip', '-'], input=json.dumps(inp), capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-500:]
for N in (4, 8):
    t = time.monotonic()
    with ThreadPoolExecutor(N) as ex: list(ex.map(lambda i: job(i, N), range(N)))
    parts = time.monotonic() - t
    out = p(f'merged{N}.gpkg')
    processing.run('native:mergevectorlayers', {'LAYERS': [p(f'part{N}_{i}.gpkg') for i in range(N)], 'OUTPUT': out})
    total = time.monotonic() - t
    rows = QgsVectorLayer(out).featureCount(), QgsVectorLayer(p('one.gpkg')).featureCount()
    print(f'{N} cores: parts {parts:.2f} s, parts+merge {total:.2f} s, speedup {normal / total:.2f}x, rows {rows}', flush=True)
