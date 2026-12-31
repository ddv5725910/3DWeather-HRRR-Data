"""Publish motion only for exact identities in the official regional timeline."""
import subprocess,json,datetime as dt,time,requests,base64,gzip,hashlib
from pathlib import Path
import volume_motion as m
def gh(*args):
    return subprocess.run(['gh','release',*args],text=True,stdout=subprocess.PIPE,check=True).stdout
def frame(row):
    t=dt.datetime.fromisoformat(row['sourceRun'].replace('Z','+00:00'))
    h=int(row['forecastHour'])
    valid=dt.datetime.fromisoformat(row['validTime'].replace('Z','+00:00')).timestamp()
    assert valid==t.timestamp()+3600*h
    return int(valid),'h-'+t.strftime('%Y%m%d%H')+'-'+str(h).zfill(3)
r=requests.get('https://github.com/ddv5725910/3DWeather-HRRR-Data/releases/download/hrrr-cloud-data/hrrr-cloud-manifest.js',timeout=30)
r.raise_for_status()
rows=json.JSONDecoder().raw_decode(r.text.split('Object.freeze(')[1])[0]['frames']
frames=list(map(frame,rows))
target=int(time.time())//3600*3600
for a,b in sorted(zip(frames,frames[1:]),key=lambda p:abs(p[0][0]-target-900)):
    if not target-7200<=a[0]<=target+21600:continue
    tag='steer-'+a[1]+'-'+b[1]
    check=subprocess.run(['gh','release','view',tag,'--json','assets','--jq','.assets[].name'],capture_output=True,text=True)
    if 'flow.js' in check.stdout.splitlines():continue
    key=a[1]+'~'+b[1]
    meta=m.steering(key)
    assert meta['valid']==a[0] and meta['span']==3600
    packed=(m.root/(key+'.bin')).read_bytes()
    assert hashlib.sha256(gzip.decompress(packed)).hexdigest()==meta['sha']
    Path('flow.js').write_text('window.weatherRegionalFlow('+json.dumps(meta)+',"'+base64.b64encode(packed).decode()+'");')
    if check.returncode:gh('create',tag,'--prerelease','--title',tag,'--notes','NOAA HRRR matched hourly flow')
    gh('upload',tag,'flow.js')
