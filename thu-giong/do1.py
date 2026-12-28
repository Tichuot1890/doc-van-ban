import json,sys,os,re,time,unicodedata
import numpy as np, soxr, librosa, torch, soundfile as sf
sys.path[:0]=['thu-giong','DocVanBan']
os.environ['DVB_DATA']='/tmp/dvb'
import app, ngu_dieu
from faster_whisper import WhisperModel
name=sys.argv[1]
R=app.Reader(); R.load('fp32'); T=R.tts; SR=T.sample_rate
asr=WhisperModel('small',device='cpu',compute_type='int8',cpu_threads=4)
mos=torch.hub.load('tarepan/SpeechMOS:v1.2.0','utmos22_strong',trust_repo=True,skip_validation=True)
from vieneu._v3_turbo_engine.rep_history import DEFAULT_REP_WINDOW
from vieneu_utils.core_utils import gaps_to_silence, join_audio_chunks
from vieneu_utils.phonemize_text import normalize_to_chunks_v3_with_gaps
def say(text,emb,codes,t=.8,k=25,p=.95):
    c,g=normalize_to_chunks_v3_with_gaps(text,max_chars=256)
    s=dict(temperature=t,top_k=k,top_p=p,max_new_frames=300,repetition_penalty=1.2,repetition_window=DEFAULT_REP_WINDOW)
    return np.asarray(join_audio_chunks(T._infer_chunks(c,emb,codes,codes is not None,1,s),SR,silence_ps=gaps_to_silence(g)),np.float32)
def norm(s): return re.sub(r'[^\w ]','',unicodedata.normalize('NFC',s.lower())).split()
def cer(a,b):
    a=' '.join(norm(a));b=' '.join(norm(b));d=list(range(len(b)+1))
    for i,x in enumerate(a,1):
        q,d[0]=d[0],i
        for j,y in enumerate(b,1): q,d[j]=d[j],min(d[j]+1,d[j-1]+1,q+(x!=y))
    return d[-1]/max(1,len(a))
def cos(a,b): a,b=np.ravel(a),np.ravel(b); return float(a@b/np.linalg.norm(a)/np.linalg.norm(b))
def enroll(y,denoise=False):
    sf.write('/tmp/ref.wav',y,SR); return T._enroll_reference('/tmp/ref.wav',denoise=denoise,use_ref_codes=True)
def score(y,text,emb):
    w=soxr.resample(y,SR,16000).astype(np.float32)
    f,v,_=librosa.pyin(w,fmin=55,fmax=500,sr=16000); f=f[v]; med=np.median(f); st=12*np.log2(f/med)
    e=librosa.feature.rms(y=w)[0]; e=20*np.log10(e[e>e.max()*.03]+1e-9)
    hyp=' '.join(s.text for s in asr.transcribe(w,language='vi',beam_size=1)[0])
    with torch.no_grad(): m=float(mos(torch.from_numpy(w)[None],16000)[0])
    return dict(hz=float(med),sd=float(np.std(np.clip(st,-14,14))),en=float(np.std(e)),mos=m,cer=cer(text,hyp),sim=cos(enroll(y)[0],emb),cps=len(text)/(len(y)/SR))
TEXTS={'hao':'Trời ơi, không thể tin được! Chúng ta thắng rồi! Cả nhà ơi, tuyệt vời quá, tôi vui muốn khóc luôn!',
 'buon':'Anh ấy đã đi rồi. Căn nhà trống vắng, lạnh lẽo... Tôi ngồi đó, một mình, và không biết phải làm gì nữa.',
 'hoi':'Khoan đã, cậu vừa nói gì cơ? Tại sao cậu lại làm như vậy? Cậu có biết mọi người lo lắng thế nào không?',
 'thuong':'Sáng nay thành phố có mưa nhẹ, nhiệt độ khoảng hai mươi ba độ. Người dân đi làm sớm hơn mọi ngày.'}
emb,codes=T._resolve_ref(name,None,False,True)
rows={}
def cond(label,fn,n=1):
    a=[]
    for key,text in TEXTS.items():
        for _ in range(n):
            try: a.append((key,score(fn(text),text,emb)))
            except Exception as e: print('LOI',label,key,repr(e)[:150])
    if not a: return
    r={m:round(float(np.nanmean([x[1][m] for x in a])),3) for m in a[0][1]}
    r['theo_cau']={k:[round(float(np.nan_to_num(x['hz']))),round(float(np.nan_to_num(x['sd'])),1)] for k,x in a}
    rows[label]=r; print('KQ',json.dumps([name,label,r],ensure_ascii=False),flush=True)
print('KQ',json.dumps([name,'codes',None if codes is None else list(np.shape(codes)),list(np.shape(emb))]))

HZ=dict(zip("Adam|Adam bựa|Trúc Ly|Thiện Minh|Mai Anh|Hải Đăng|Thùy Dung|Thiền Tâm Đức|Ngọc Huyền|Quang Sơn|Ngọc Trân|Minh Đức|Phạm Tuyên|Thái Sơn|Xuân Vĩnh|Thanh Bình|Ngọc Linh|Đoan Trang|Thục Đoan|Minh Triết|Mỹ Duyên|Quỳnh Anh|Đức Trí|Kim Thanh|Quốc Tuấn".split("|"),
 [87,166,259,106,201,158,206,105,208,150,195,159,120,125,112,178,201,247,234,151,236,221,98,227,163]))
E=np.stack([np.ravel(T._resolve_ref(v,None,False,True)[0]) for v in HZ]); L=12*np.log2(np.array(list(HZ.values()))/150)
print('KQ',json.dumps([name,'chuan emb',[round(float(np.linalg.norm(e)),2) for e in E[:5]],'cos tb',round(float(np.mean([cos(a,b) for a in E for b in E if a is not b])),2)]))
X=E-E.mean(0); 
w=X.T@np.linalg.solve(X@X.T+0.3*np.trace(X@X.T)/len(X)*np.eye(len(X)),L-L.mean()); w=w/(w@w)
N=np.linalg.norm(np.ravel(emb))
def fit(e): e=np.ravel(e); return (e/np.linalg.norm(e)*N).reshape(np.shape(emb)).astype(np.float32)
P='Hôm nay trời đẹp quá, cả nhà mình cùng ra công viên chơi nhé! Ở đó có hồ nước rộng, có hàng cây xanh mát. Bạn có muốn đi cùng không?'
takes={}
for key,text in TEXTS.items():
    takes[key]=[(score(y,text,emb),y) for y in (say(text,emb,codes) for _ in range(4))]
def report(label,rows_): 
    r={m:round(float(np.nanmean([x[m] for x in rows_])),3) for m in rows_[0]}; r['theo_cau']={}; print('KQ',json.dumps([name,label,r],ensure_ascii=False),flush=True)
report('goc (4 luot)',[s for v in takes.values() for s,_ in v])
report('chon sd cao nhat',[max((s for s,_ in v),key=lambda s:s['sd']) for v in takes.values()])
report('chon mos cao nhat',[max((s for s,_ in v),key=lambda s:s['mos']) for v in takes.values()])
Y={TEXTS[k]:v[0][1] for k,v in takes.items()}
cond('cu toc 1.15',lambda t:app.change_speed(Y[t],1.15,SR))
cond('moi toc 1.15',lambda t:ngu_dieu.bend(Y[t],SR,speed=1.15))
cond('cu +3',lambda t:app.change_voice(Y[t],1,3,SR))
cond('moi +3',lambda t:ngu_dieu.bend(Y[t],SR,semitones=3))
cond('moi -3',lambda t:ngu_dieu.bend(Y[t],SR,semitones=-3))
cond('moi nhan 1.25',lambda t:ngu_dieu.bend(Y[t],SR,expand=1.25))
cond('moi nhan 1.5',lambda t:ngu_dieu.bend(Y[t],SR,expand=1.5))
base=np.concatenate([takes['hao'][0][1],takes['hoi'][0][1]])
for st in (-5,-3,3,5):
    e,c=enroll(app.change_voice(base,1,st,SR)); e=fit(e)
    cond(f'hoc {st:+}',lambda t:say(t,e,None))
e,c=enroll(ngu_dieu.bend(base,SR,expand=1.7)); e2=fit(e); cond('hoc nhan 1.7',lambda t:say(t,e2,None)); cond('hoc nhan 1.7 + mau',lambda t:say(t,e2,c))
b=max((x for v in takes.values() for x in v),key=lambda x:x[0]['sd']); e3=fit(enroll(b[1])[0]); cond('hoc luot bieu cam',lambda t:say(t,e3,None))
for st in (-6,6): e4=fit(np.ravel(emb)+st*w); cond(f'huong cao do {st:+}',lambda t:say(t,e4,None))
o=min((v for v in HZ if v!=name),key=lambda v:-cos(E[list(HZ).index(v)],emb)); e5=fit(np.ravel(emb)*.6+.4*E[list(HZ).index(o)]); cond('tron 60/40 gan nhat',lambda t:say(t,e5,None))
