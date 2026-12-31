"""NOAA GFS physical cloud column and layer tiles. Only reads NOAA public objects."""
import concurrent.futures as cf,datetime as dt,gzip,hashlib,json,math,os,pathlib,re,shutil,tempfile,threading,time,traceback
import requests,numpy as np,rasterio
from rasterio.io import MemoryFile
P=pathlib.Path
ROOT=P(os.environ.get('CLOUD_EARTH_CACHE','./cache'))/'CloudEarth-GFS-v2'
ROOT.mkdir(exist_ok=True,parents=True)
levels=[1000,975,950,925,900,850,800,750,700,600,500,400,300,250,200,150]
host='https://noaa-gfs-bdp-pds.s3.amazonaws.com/'
workers=cf.ThreadPoolExecutor(max_workers=7)
tls=threading.local()
def fetch(url,start=None,end=None):
    if not hasattr(tls,'session'):tls.session=requests.Session()
    for i in range(3):
        try:
            headers={} if start is None else {'Range':f'bytes={start}-{end}'}
            with tls.session.get(url,headers=headers,timeout=(8,28),stream=True) as r:
                r.raise_for_status()
                if start is not None and (r.status_code!=206 or not r.headers.get('Content-Range','').startswith(f'bytes {start}-{end}/')):raise ValueError('Inconsistent byte range')
                b=r.content
                if start is not None and (len(b)!=end-start+1 or b[:4]!=b'GRIB' or b[-4:]!=b'7777'):raise ValueError('Incomplete GRIB')
                return b
        except Exception as e:
            if i==2 or getattr(getattr(e,'response',None),'status_code',0) in (403,404):raise
            time.sleep(1+i)
def stamp(t):return dt.datetime.fromtimestamp(t,dt.timezone.utc).strftime('%Y%m%d%H')
def frame(run,h):
    cycle=stamp(run)
    key=f'{cycle}-f{h:03}'
    path=ROOT/key
    if (path/'meta.json').exists():return json.loads((path/'meta.json').read_text())
    url=host+f'gfs.{cycle[:8]}/{cycle[8:]}/atmos/gfs.t{cycle[8:]}z.pgrb2.0p25.f{h:03}'
    idx=fetch(url+'.idx').decode().splitlines()
    fields={(v,str(p)+' mb') for p in levels for v in ('CLWMR','ICMR','TMP','HGT')}|{('HGT','surface'),('PRES','surface')}
    ranges={}
    for x,y in zip(idx,idx[1:]):
        a=x.split(':');k=('CLWMR' if a[3]=='CLMR' else a[3],a[4])
        if k in fields:
            if a[2]!='d='+cycle:raise ValueError('Cycle mismatch')
            ranges[k]=int(a[1]),int(y.split(':')[1])-1
    if ranges.keys()!=fields:raise ValueError('Missing '+str(fields-ranges.keys()))
    print(key,'downloading',len(fields),flush=True)
    def decode(k):
        b=fetch(url,*ranges[k])
        with MemoryFile(b) as mem,mem.open() as ds:
            t=ds.tags(1);v,z=k
            if int(t['GRIB_REF_TIME'])!=run or int(t['GRIB_VALID_TIME'])!=run+3600*h or t['GRIB_ELEMENT']!=v:raise ValueError((k,t['GRIB_ELEMENT']))
            if z!='surface' and t['GRIB_SHORT_NAME']!=str(int(z.split()[0])*100)+'-ISBL':raise ValueError('Level mismatch')
            if ds.shape!=(721,1440) or abs(ds.bounds.left+180.125)>.001 or ds.bounds.top!=90.125:raise ValueError('Unexpected grid')
            a=ds.read(1,out_dtype='float32')
            unit=t['GRIB_UNIT']
            if v=='TMP' and unit=='[C]':a+=273.15
            elif unit not in {'TMP':['[K]'],'CLWMR':['[kg/kg]'],'ICMR':['[kg/kg]'],'HGT':['[gpm]','[m]'],'PRES':['[Pa]']}[v]:raise ValueError((v,unit))
            if not np.isfinite(a).all() or np.abs(a).max()>2e5:raise ValueError('NoData')
            return k,a,hashlib.sha256(b).hexdigest()
    raw={};digests={}
    for k,a,sha in workers.map(decode,sorted(fields)):
        raw[k]=a;digests[' '.join(k)]=sha
    ground=raw['HGT','surface'];ps=raw['PRES','surface']
    def get(v,i):return raw[v,str(levels[i])+' mb']
    # Sample at true isobaric heights. Neighbour midpoints bound each slab.
    # Exclude underground levels and integrate visible extinction from mass.
    data=np.zeros((len(levels)+1,721,1440,4),np.uint8)
    total=np.zeros_like(ps);moment=total.copy()
    for i in reversed(range(len(levels))):
        z=get('HGT',i);temp=get('TMP',i)
        low=np.maximum(ground,(z+get('HGT',i-1))*.5 if i else ground)
        high=(z+get('HGT',i+1))*.5 if i+1<len(levels) else z+500
        air=levels[i]*100/(287.05*temp)
        tau=np.where(ps>=levels[i]*100,air*(np.maximum(get('CLWMR',i),0)*150+np.maximum(get('ICMR',i),0)*45)*np.maximum(0,high-low),0)
        a=-np.expm1(-np.minimum(18,tau))
        # Premultiply height moments so dry adjacent columns cannot pull cloud bases to zero.
        row=data[i+1];row[:,:,0]=np.rint(a*255)
        row[:,:,1]=np.rint(a*np.clip(low/16000,0,1)*255)
        row[:,:,2]=np.rint(a*np.clip(high/16000,0,1)*255)
        row[:,:,3]=np.rint(a*np.exp(-total*.55)*255)
        moment+=np.exp(-total)*a*(high+low)*.5
        total+=tau
    a=-np.expm1(-total)
    data[0,:,:,0]=np.rint(a*255)
    data[0,:,:,1]=np.rint(np.clip(moment/16000,0,1)*255)
    data[0,:,:,2]=np.rint(-np.expm1(-total*.15)*255)
    data[0,:,:,3]=np.rint(np.clip(ground/10000,0,1)*255)
    # Average coincident samples at both poles.
    for y in [0,720]:data[:,y]=np.rint(data[:,y].mean(axis=1,keepdims=True))
    tmp=P(tempfile.mkdtemp(dir=ROOT));tiles=[]
    for j in range(2):
        for i in range(4):
            x=i*360;y=j*360;tile=data[:,y:y+361 if j else y+360,x:x+360]
            b=tile.tobytes();packed=gzip.compress(b,compresslevel=3,mtime=0)
            name=str(4*j+i)+'.bin'
            (tmp/name).write_bytes(packed)
            tiles.append(dict(x=x,y=y,w=360,h=tile.shape[1],n=len(packed),sha=hashlib.sha256(b).hexdigest(),name=name))
    meta=dict(id=key,valid=run+h*3600,run=run,levels=levels,tiles=tiles,url=url,sourceBytes=sum(b-a+1 for a,b in ranges.values()),digests=digests,alpha=float(a.mean()),created=int(time.time()))
    samples=[]
    for lat,lon in [(40,179.75),(40,-180),(40,-179.75),(85,0),(-85,140),(35,139),(-18,-44),(51.5,0),(30,150),(0,100),(0,0),(37.5,-122),(60,-100),(33,-135),(31.25,121.5),(90,0),(-90,0),(-33,151),(48,10)]:
        y=round(4*(90-lat));x=round(4*(180+lon))
        samples.append(dict(lat=lat,lon=lon,ps=float(ps[y,x]),ground=float(ground[y,x]),fields=[[p]+[float(get(v,i)[y,x]) for v in ('HGT','TMP','CLWMR','ICMR')] for i,p in enumerate(levels)],rgba=data[0,y,x].tolist(),tau=float(total[y,x])))
    (tmp/'samples.json').write_text(json.dumps(samples))
    (tmp/'meta.json').write_text(json.dumps(meta))
    tmp.rename(path)
    print(key,'ready',meta['sourceBytes'],sum(x['n'] for x in tiles),meta['alpha'],flush=True)
    return meta
