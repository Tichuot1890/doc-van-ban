import json,sys,os,re,time,unicodedata
import numpy as np, soxr, librosa, torch, soundfile as sf
sys.path[:0]=['thu-giong','DocVanBan']
os.environ['DVB_DATA']='/tmp/dvb'
import app, ngu_dieu
from faster_whisper import WhisperModel
name=sys.argv[1]
R=app.Reader(); R.load('fp32'); T=R.tts; SR=T.sample_rate
asr=WhisperModel('small',device='cpu',compute_type='int8',cpu_threads=4)
mos=torch.hub.load('tarepan/SpeechMOS:v1.2.0','utmos22_strong',trust_repo=True)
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
    r={m:round(float(np.mean([x[1][m] for x in a])),3) for m in a[0][1]}
    r['theo_cau']={k:[round(x[1]['hz']),round(x[1]['sd'],1)] for k,x in a}
    rows[label]=r; print('KQ',json.dumps([name,label,r],ensure_ascii=False),flush=True)
print('KQ',json.dumps([name,'codes',None if codes is None else list(np.shape(codes)),list(np.shape(emb))]))
cond('goc 0.8',lambda t:say(t,emb,codes))
cond('goc 1.0',lambda t:say(t,emb,codes,1.0,50))
cond('goc 1.2',lambda t:say(t,emb,codes,1.2,50))
cond('khong mau 0.8',lambda t:say(t,emb,None))
cond('khong mau 1.0',lambda t:say(t,emb,None,1.0,50))
# tìm đoạn mẫu biểu cảm do chính giọng đó nói
SEED=['Ôi trời ơi! Thật vậy sao? Tôi mừng quá đi mất! Cuối cùng thì ngày này cũng đến rồi, các bạn ạ!',
      'Hả? Cậu nói thật đấy à? Không, không thể nào! Tôi đã chờ giây phút này suốt mười năm trời!']
cand=[]
for i in range(10):
    text=SEED[i%2]; y=say(text,emb,codes if i%4<2 else None,1.0,50); s=score(y,text,emb); cand.append((s,y))
for s,_ in cand: print('MAU',name,{k:round(v,2) for k,v in s.items()})
ok=[c for c in cand if c[0]['cer']<.12 and c[0]['sim']>.6] or cand
best=max(ok,key=lambda c:c[0]['sd']+1.5*c[0]['mos']+4*c[0]['sim'])
calm=min(ok,key=lambda c:c[0]['sd']-1.0*c[0]['mos'])
bc=enroll(best[1])[1]; cc=enroll(calm[1])[1]
print('KQ',json.dumps([name,'mau chon',{k:round(v,2) for k,v in best[0].items()},list(np.shape(bc))]))
cond('mau hay 0.8',lambda t:say(t,emb,bc))
cond('mau hay 1.0',lambda t:say(t,emb,bc,1.0,50))
cond('mau deu 0.8',lambda t:say(t,emb,cc))
B={t:say(t,emb,bc) for t in TEXTS.values()}
cond('psola khong doi',lambda t:ngu_dieu.bend(B[t],SR))
cond('psola nhan 1.25',lambda t:ngu_dieu.bend(B[t],SR,expand=1.25))
cond('cu +3',lambda t:app.change_voice(B[t],1.15,3,SR))
cond('psola +3',lambda t:ngu_dieu.bend(B[t],SR,semitones=3,speed=1.15))
cond('cu -4',lambda t:app.change_voice(B[t],1.0,-4,SR))
cond('psola -4',lambda t:ngu_dieu.bend(B[t],SR,semitones=-4))
