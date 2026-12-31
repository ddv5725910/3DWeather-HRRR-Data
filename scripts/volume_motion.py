"""Layer winds and bounded motion correction from NOAA model pairs."""
import concurrent.futures as cf,datetime as dt,gzip,hashlib,json,os,pathlib,re,threading,time
import requests,numpy as np,rasterio
root=pathlib.Path(os.environ.get('CLOUD_EARTH_CACHE','./cache'))/'CloudEarth-UV2'
root.mkdir(exist_ok=True,parents=True)
GL=[1000,975,950,925,900,850,800,750,700,600,500,400,300,250,200,150]
HL=[1000,900,850,800,700,600,500,400,300,250,200,150]
edges=np.array([0,500,1000,1500,2000,3000,5000,7000,10000,15000,20000,30000,50000])*.3048
pool=cf.ThreadPoolExecutor(max_workers=6)
tls=threading.local()
def fetch(url,a=None,b=None):
    if not hasattr(tls,'s'):tls.s=requests.Session()
    for trial in range(3):
        try:
            r=tls.s.get(url,headers={} if a is None else {'Range':f'bytes={a}-{b}'},timeout=(7,24))
            r.raise_for_status()
            if a is not None and (r.status_code!=206 or not r.headers.get('Content-Range','').startswith(f'bytes {a}-{b}/') or len(r.content)!=b-a+1 or r.content[-4:]!=b'7777'):raise ValueError('Invalid range')
            return r.content
        except Exception as e:
            if trial==2 or getattr(getattr(e,'response',None),'status_code',0)==404:raise
            time.sleep(trial+1)
def parse(key):
    m,run,hour=key.split('-');h=int(hour)
    t=dt.datetime.strptime(run,'%Y%m%d%H').replace(tzinfo=dt.timezone.utc)
    if h<0 or h>(96 if m=='g' else 48) or (m=='g' and t.hour%6):raise ValueError(key)
    return m,run,h,t+dt.timedelta(hours=h)
def generate(key):
    m,run,h,t=parse(key);hr=m=='h'
    levels=HL if hr else GL
    url=(f'https://noaa-hrrr-bdp-pds.s3.amazonaws.com/hrrr.{run[:8]}/conus/hrrr.t{run[8:]}z.wrfprsf{h:02}.grib2' if hr else f'https://noaa-gfs-bdp-pds.s3.amazonaws.com/gfs.{run[:8]}/{run[8:]}/atmos/gfs.t{run[8:]}z.pgrb2.0p25.f{h:03}')
    idx=[s.split(':') for s in fetch(url+'.idx').decode().splitlines()]
    need={(v,str(p)+' mb') for v in (['UGRD','VGRD','HGT','CLMR','CIMIXR'] if hr else ['UGRD','VGRD']) for p in levels}
    if hr:need.add(('HGT','surface'))
    ranges={(a[3],a[4]):(int(a[1]),int(b[1])-1) for a,b in zip(idx,idx[1:]) if (a[3],a[4]) in need and a[2]=='d='+run}
    if need!=set(ranges):raise ValueError(need-set(ranges))
    print('reading',key,len(need),flush=True)
    def read(k):
        var,level=k
        raw=fetch(url,*ranges[k]);pos=16
        while raw[pos+4]!=3:
            length=int.from_bytes(raw[pos:pos+4],'big')
            if length<5 or pos+length>=len(raw):raise ValueError('Bad section')
            pos+=length
        if int.from_bytes(raw[pos+12:pos+14],'big')!=(30 if hr else 0):raise ValueError('Grid type')
        relative=bool(raw[pos+(46 if hr else 54)]&8)
        with rasterio.io.MemoryFile(raw) as mem,mem.open() as ds:
            tag=ds.tags(1)
            if int(tag['GRIB_VALID_TIME'])!=int(t.timestamp()) or int(tag['GRIB_REF_TIME'])!=int(t.timestamp())-3600*h:raise ValueError('Wrong valid time')
            if level!='surface' and tag['GRIB_SHORT_NAME']!=str(int(level.split()[0])*100)+'-ISBL':raise ValueError('Wrong level')
            if var in ('UGRD','VGRD') and (tag['GRIB_ELEMENT']!=var or relative!=hr or tag['GRIB_UNIT']!='[m/s]'):raise ValueError((key,k,relative,tag['GRIB_UNIT']))
            a=ds.read(1,out_dtype='float32')
            if hr:
                if a.shape!=(1059,1799) or ds.transform.e>=0:raise ValueError('Wrong Lambert grid')
                a=a[::-1][1::3,1::3]
            else:
                if a.shape!=(721,1440) or abs(ds.bounds.left+180.125)>.001:raise ValueError('Wrong global grid')
                a=a[::2,::2]
            if not np.isfinite(a).all() or (var in ('UGRD','VGRD') and np.max(np.abs(a))>200):raise ValueError('Invalid data')
            return k,a.copy(),hashlib.sha256(raw).hexdigest()
    raw={};sha={}
    for k,a,digest in pool.map(read,sorted(need)):
        raw[k]=a;sha[' '.join(k)]=digest
    def stack(var):return np.array([raw[var,str(p)+' mb'] for p in levels])
    uv=np.stack([stack('UGRD'),stack('VGRD')],axis=-1)
    if hr:
        z=stack('HGT')-raw['HGT','surface']
        mass=(stack('CLMR')+stack('CIMIXR')*.30)*np.array(HL)[:,None,None]
        half=np.concatenate([z[:1]*0,(z[:-1]+z[1:])*.5,z[-1:]+500])
        mass*=np.maximum(0,half[1:]-np.maximum(0,half[:-1]))
        out=[]
        for a in (edges[:-1]+edges[1:])*.5:
            w=uv[0].copy()
            for i in range(1,len(z)):
                f=np.clip((a-z[i-1])/np.maximum(1,z[i]-z[i-1]),0,1)
                w+=f[:,:,None]*(uv[i]-uv[i-1])
            out.append(w)
        flow=np.array(out)
        cover=1.-np.exp(-np.minimum(20,mass.sum(axis=0)*.14))
    else:
        folder=root.parent/'CloudEarth-GFS-v2'/f'{run}-f{h:03}'
        data=np.empty((17,361,720,4),'u1')
        for tile in json.loads((folder/'meta.json').read_text())['tiles']:
            i,j=tile['x']//2,tile['y']//2
            data[:,j:j+(tile['h']+1)//2,i:i+180]=np.frombuffer(gzip.decompress((folder/tile['name']).read_bytes()),'u1').reshape(17,tile['h'],360,4)[:,::2,::2]
        mass=-np.log(np.maximum(.002,1-data[1:,:,:,0].astype('f')/255))
        flow=uv
        cover=data[0,:,:,0]/255.
    den=mass.sum(axis=0);wind=(uv*mass[...,None]).sum(axis=0)/np.maximum(den[...,None],1.e-12)
    # Extend cloud steering velocity into neighbouring clear areas, without creating cloud.
    weight=np.minimum(1,den*2).astype('f');num=wind*weight[...,None]
    for radius in (1,2,4,8,16):
        for axis in (0,1):
            def filt(a):
                b=np.roll(a,radius,axis=axis);c=np.roll(a,-radius,axis=axis)
                if hr or axis==0:
                    sl=[slice(None)]*a.ndim;sl[axis]=slice(0,radius);b[tuple(sl)]=a[tuple(sl)]
                    sl[axis]=slice(-radius,None);c[tuple(sl)]=a[tuple(sl)]
                return .25*(b+c)+.5*a
            num=filt(num);weight=filt(weight)
        f=np.clip(weight*20,0,1)[...,None]
        wind=np.where((den>.001)[...,None],wind,f*num/np.maximum(weight[...,None],1.e-12)+(1-f)*uv[levels.index(700)])
        den=np.maximum(den,weight)
    np.save(root/(key+'.alpha.npy'),np.rint(255*cover).astype('u1'))
    arr=np.concatenate([wind[None],flow]).astype('<f2')
    payload=arr.tobytes();comp=gzip.compress(payload,compresslevel=2,mtime=0)
    meta=dict(key=key,valid=int(t.timestamp()),url=url,sha=hashlib.sha256(payload).hexdigest(),digests=sha,shape=arr.shape,levels=levels,bytes=len(comp),coord='grid' if hr else 'eastNorth')
    (root/(key+'.bin.tmp')).write_bytes(comp);(root/(key+'.bin.tmp')).replace(root/(key+'.bin'))
    (root/(key+'.json.tmp')).write_text(json.dumps(meta));(root/(key+'.json.tmp')).replace(root/(key+'.json'))
    print('ready',key,arr.shape,len(comp),flush=True)
    return meta
def frame(key):
    p=root/(key+'.json')
    if p.exists() and (root/(key+'.bin')).is_file():return json.loads(p.read_text())
    return generate(key)

def steering(key):
    if '~' not in key:return frame(key)
    import cv2
    cv2.setNumThreads(2)
    path=root/(key+'.json')
    if path.exists() and (root/(key+'.bin')).exists():return json.loads(path.read_text())
    ids=key.split('~')
    meta=[frame(k) for k in ids]
    hr=key.startswith('h')
    span=meta[1]['valid']-meta[0]['valid']
    if span!=(3600 if hr else 10800):raise ValueError('Invalid wind interval')
    def decode(m):
        raw=gzip.decompress((root/(m['key']+'.bin')).read_bytes())
        if hashlib.sha256(raw).hexdigest()!=m['sha']:raise ValueError('Wind checksum')
        return np.frombuffer(raw,'<f2').reshape(m['shape']).astype('f')
    u,v=map(decode,meta)
    n,h,w,_=u.shape
    images=[np.load(root/(k+'.alpha.npy')) for k in ids]
    def blur(a,r):
        b=a if hr else np.concatenate([a[:,-32:],a,a[:,:32]],axis=1)
        result=cv2.GaussianBlur(b,(0,0),r,borderType=cv2.BORDER_REPLICATE)
        return result if hr else result[:,32:-32]
    # Velocity in source grid pixels over the whole interval. GFS rows run south.
    units=np.full((h,w,2),span*.001/(9 if hr else 55.5975),dtype='f')
    if not hr:
        units[:,:,0]/=np.maximum(.12,np.cos(np.linspace(np.pi/2,-np.pi/2,h)))[:,None]
        units[:,:,1]*=-1
    yy,xx=np.indices((h,w),dtype='f')
    def sample(a,d):
        x=xx+d[:,:,0];y=np.clip(yy+d[:,:,1],0,h-1)
        return cv2.remap(a,x,y,cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE if hr else cv2.BORDER_WRAP)
    # Midpoint trace in the time-varying wind, separately at every height.
    out=np.empty_like(u)
    for k in range(n):
        width=(3.4 if hr else 2.7) if k==0 else (1.25 if hr else 1.1)
        a=blur(u[k],width);b=blur(v[k],width)
        half=(a+b)*units*.25
        out[k]=blur(.25*(a+b+sample(a,-half)+sample(b,half)),width*.52)
    prior=out[0]*units
    # Symmetric residual registration in a wind-following frame, restricted
    # to textured, mutually matching areas. Corrections cannot reverse flow.
    a=sample(images[0],-.5*prior);b=sample(images[1],.5*prior)
    def residual(a,b):
        if not hr:a,b=(np.pad(x,((0,0),(32,32)),mode='wrap') for x in [a,b])
        r=cv2.calcOpticalFlowFarneback(a,b,None,.5,3,13,3,5,1.1,0)
        return r if hr else r[:,32:-32]
    f=residual(a,b);back=residual(b,a)
    correction=(f-back)*.5
    def norm(v):return np.linalg.norm(v,axis=-1)
    def mismatch(d):
        x=sample(images[0],-.5*d).astype('f');y=sample(images[1],.5*d).astype('f')
        return blur(abs(x-y),2.)
    limit=.58*norm(prior)
    correction*=np.minimum(1,limit/(norm(correction)+1e-6))[...,None]
    before=mismatch(prior);adjusted=mismatch(prior+correction)
    confidence=np.clip((before-adjusted)/(before+3)*2,0,1)*np.exp(-.18*norm(f+back))
    # A stationary textured feature can be terrain-locked despite wind aloft.
    fixed=mismatch(prior*0)
    static=np.clip((np.minimum(before,adjusted)-fixed-4)/(before+1)*1.55,0,1)
    static*=np.clip(blur(abs(images[0].astype('f')-blur(images[0].astype('f'),3)),2)/20,0,1)
    update=blur(correction*confidence[...,None],2.4)
    update*=np.minimum(1,limit/(norm(update)+1e-6))[...,None]
    out[0]=(prior+update)*(1-blur(static,2.4)[...,None])/units
    # Limit local strain of the aggregated displacement, preventing folding
    # at the transition between cirrus and boundary-layer steering winds.
    for r in (1.4,2.3,3.8):
        grad=out[0]*units
        dx=norm(np.gradient(grad,axis=1));dy=norm(np.gradient(grad,axis=0))
        damping=np.clip(blur(np.maximum(dx,dy),1.3)-.52,0,1)
        out[0]+=damping[...,None]*(blur(out[0],r)-out[0])
    packed=out.astype('<f2').tobytes();buf=gzip.compress(packed,compresslevel=2,mtime=0)
    info=dict(key=key,sha=hashlib.sha256(packed).hexdigest(),valid=meta[0]['valid'],span=span,bytes=len(buf),shape=out.shape,
              mismatch=[float(np.mean(x)) for x in (fixed,before,mismatch(out[0]*units))])
    (root/(key+'.bin.tmp')).write_bytes(buf);(root/(key+'.bin.tmp')).replace(root/(key+'.bin'))
    (root/(key+'.json.tmp')).write_text(json.dumps(info));(root/(key+'.json.tmp')).replace(path)
    print(info,flush=True)
    return info


