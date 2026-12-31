"""NOAA GFS pair release publisher. Each pair is complete before discovery."""
import datetime as dt, time, json, os, subprocess, base64, gzip, hashlib
from pathlib import Path
import volume_gfs as g, volume_motion as m
out=Path('out')
out.mkdir(exist_ok=True)
def gh(*args):
    return subprocess.run(['gh','release',*args],check=True,capture_output=True,text=True).stdout
def publish(a,b):
    times=[x['id'] for x in [a,b]]
    key='~'.join('g-'+x.replace('-f','-') for x in times)
    wind=m.steering(key)
    assert b['valid']-a['valid']==10800 and a['run']==b['run'] and wind['valid']==a['valid']
    tag='volume-'+str(a['valid'])+'-'+str(a['run'])
    files=[]
    def pack(name,src,digest):
        raw=src.read_bytes()
        assert hashlib.sha256(gzip.decompress(raw)).hexdigest()==digest
        p=out/(name+'.js')
        p.write_text('window.weatherVolumePart("'+digest+'","'+base64.b64encode(raw).decode()+'");')
        files.append(str(p))
    for row in [a,b]:
        for part in row['tiles']:
            pack(row['id']+'-'+part['name'],g.ROOT/row['id']/part['name'],part['sha'])
    pack('wind',m.root/(key+'.bin'),wind['sha'])
    meta=dict(run=a['run'],state='ready',frames=[a,b],wind=wind,tag=tag)
    manifest=out/'pair.js'
    manifest.write_text('window.weatherVolumePair('+json.dumps(meta,separators=(',',':'))+');')
    files.append(str(manifest))
    if os.environ.get('PUBLISH')!='yes':return
    # Prereleases have deterministic, immutable keys, separate from HRRR.
    try:
        prior=gh('view',tag,'--json','assets','--jq','.assets[].name').splitlines()
    except subprocess.CalledProcessError:
        prior=[]
        gh('create',tag,'--prerelease','--title',tag,'--notes','NOAA GFS 0.25 degree clouds and steering winds')
    missing=[p for p in files[:-1] if Path(p).name not in prior]
    if missing:gh('upload',tag,*missing)
    if 'pair.js' not in prior:gh('upload',tag,files[-1])
    print('Published',tag,flush=True)
if __name__=='__main__':
    now=int(time.time())
    run=(now-4*3600)//21600*21600
    target=(now//10800*10800-run)//3600
    for h in dict.fromkeys([target,target+3,target-3,*range(0,27,3)]):
        if h<0:continue
        a,b=[g.frame(run,hour) for hour in (h,h+3)]
        publish(a,b)
