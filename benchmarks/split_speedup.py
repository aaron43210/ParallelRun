# Run in an empty folder. Set PROJ_DATA to the folder in QGIS.app that holds proj.db.
import subprocess,time,json,sqlite3,sys
from concurrent.futures import ThreadPoolExecutor
Q='/Applications/QGIS-LTR.app/Contents/MacOS/qgis_process'
def run(alg,inputs):
    r=subprocess.run([Q,'--skip-loading-plugins','--no-python','run',alg,'-'],input=json.dumps({'inputs':inputs}),capture_output=True,text=True)
    if r.returncode: print('ERR',alg,(r.stderr+r.stdout)[-600:]); sys.exit(1)
def stat(f):
    c=sqlite3.connect(f); t=c.execute('select table_name from gpkg_contents').fetchone()[0]
    return c.execute(f'select count(*) from "{t}"').fetchone()[0]
run('native:randompointsinextent',{'EXTENT':'0,100000,0,100000 [EPSG:3857]','POINTS_NUMBER':480000,'TARGET_CRS':'EPSG:3857','OUTPUT':'big.gpkg'})
B={'DISTANCE':300,'SEGMENTS':30,'DISSOLVE':False}
t=time.time(); run('native:buffer',{**B,'INPUT':'big.gpkg','OUTPUT':'one.gpkg'}); s=time.time()-t
N=8
t=time.time()
with ThreadPoolExecutor(N) as ex: list(ex.map(lambda i:run('native:buffer',{**B,'INPUT':f'big.gpkg|layername=big|subset=fid > {i*60000} AND fid <= {(i+1)*60000}','OUTPUT':f'part{i}.gpkg'}),range(N)))
m=time.time()-t
run('native:mergevectorlayers',{'LAYERS':[f'part{i}.gpkg' for i in range(N)],'OUTPUT':'merged.gpkg'})
tot=time.time()-t
print('serial',round(s,2),'chunks',round(m,2),'chunks+merge',round(tot,2),'speedup with merge',round(s/tot,2)); print('rows',stat('one.gpkg'),stat('merged.gpkg'))
