# Run in an empty folder. Set PROJ_DATA to the folder in QGIS.app that holds proj.db.
import subprocess,time,json,os,sys
from concurrent.futures import ThreadPoolExecutor
Q='/Applications/QGIS-LTR.app/Contents/MacOS/qgis_process'
def run(alg,env=None,**p):
    t=time.time()
    r=subprocess.run([Q,'--skip-loading-plugins','--no-python','--json','run',alg,'--',*[f'{k}={v}' for k,v in p.items()]],capture_output=True,text=True,env={**os.environ,**(env or {})})
    if r.returncode: print('ERR',alg,r.returncode,(r.stderr+r.stdout)[-400:]); sys.exit(1)
    return time.time()-t
t=time.time(); subprocess.run([Q,'--skip-loading-plugins','--no-python','--version'],capture_output=True); print('startup',round(time.time()-t,2))
for i in range(8):
    run('native:randompointsinextent',EXTENT='0,100000,0,100000 [EPSG:3857]',POINTS_NUMBER=60000,TARGET_CRS='EPSG:3857',OUTPUT=f'pts{i}.gpkg')
def job(i,tag): return run('native:buffer',INPUT=f'pts{i}.gpkg',DISTANCE=300,SEGMENTS=30,DISSOLVE='false',OUTPUT=f'{tag}{i}.gpkg')
base=None
for w in (1,2,4,8):
    t=time.time()
    with ThreadPoolExecutor(w) as ex: d=list(ex.map(lambda i:job(i,f'b{w}_'),range(8)))
    e=time.time()-t; base=base or e
    print('workers',w,'wall',round(e,2),'speedup',round(base/e,2),'mean job',round(sum(d)/8,2))
