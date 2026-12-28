import json,sys,os,re,time,base64,unicodedata,traceback
src=open('thu-giong/do1.py',encoding='utf-8').read()
exec(src[:src.index("TEXTS={")].replace("name=sys.argv[1]","name=''"))
HZ=dict(zip("Adam|Adam bựa|Trúc Ly|Thiện Minh|Mai Anh|Hải Đăng|Thùy Dung|Thiền Tâm Đức|Ngọc Huyền|Quang Sơn|Ngọc Trân|Minh Đức|Phạm Tuyên|Thái Sơn|Xuân Vĩnh|Thanh Bình|Ngọc Linh|Đoan Trang|Thục Đoan|Minh Triết|Mỹ Duyên|Quỳnh Anh|Đức Trí|Kim Thanh|Quốc Tuấn".split("|"),
 [105,166,259,106,201,158,206,105,208,150,195,159,120,125,112,178,201,247,234,151,236,221,98,227,163]))
VUI=['Trời ơi, không thể tin được! Chúng ta thắng rồi! Cả nhà ơi, tuyệt vời quá!','Hả? Cậu nói thật đấy à? Tôi đã chờ giây phút này suốt mười năm trời!','Nhanh lên, nhanh lên nào! Tàu sắp chạy rồi, đừng để lỡ chuyến này nhé!']
BUON=['Anh ấy đã đi rồi. Căn nhà trống vắng, lạnh lẽo, chỉ còn lại mình tôi.','Mẹ ngồi lặng im bên cửa sổ, nước mắt cứ thế rơi. Bà không nói gì cả.','Đã bao lâu rồi, tôi vẫn không quên được buổi chiều mưa hôm đó.']
THUONG=['Sáng nay thành phố có mưa nhẹ. Người dân đi làm sớm hơn mọi ngày, đường phố đông đúc từ rất sớm.','Khoan đã, cậu vừa nói gì cơ? Tại sao cậu lại làm như vậy?','Ngày xưa, ở một ngôi làng nhỏ ven sông, có hai anh em sống nương tựa vào nhau.','Nếu bạn muốn học nhanh hơn, hãy bắt đầu từ những việc nhỏ, và làm đều đặn mỗi ngày.']
CUOI=['Cậu bé mở chiếc hộp ra, và bên trong là một con mèo con trắng muốt!','Bạn có bao giờ tự hỏi, vì sao bầu trời lại có màu xanh không?','Ông lão thở dài, nhìn ra xa. Con thuyền năm ấy, mãi mãi không trở về.','Hôm nay mình sẽ hướng dẫn các bạn làm món cá kho, rất đơn giản mà lại ngon.','Dừng lại ngay! Phía trước nguy hiểm lắm, đừng có bước thêm bước nào nữa!']
def pack(e): return base64.b64encode(np.ravel(e).astype('<f2').tobytes()).decode()
def off(hz,h): return 12*np.log2(hz/h) if hz>0 else 99
def mean(rs,k): return float(np.nanmean([r[k] for r in rs]))
def run(e,texts,ref): return [(lambda y:(score(y,t,ref),y))(say(t,e,None)) for t in texts]
def shift(y,st): return app.change_voice(y,1,st,SR) if abs(st)>.6 else y
def value(rs,h,keep=None):
    j=mean(rs,'mos')+.22*min(mean(rs,'sd'),5.2)-5*max(0,mean(rs,'cer')-.05)-.4*max(0,abs(off(mean(rs,'hz'),h))-.8)
    return j-(3*max(0,keep-mean(rs,'sim')) if keep else 0)
def search(target,basename,h,sample):
    e0,c0=T._resolve_ref(basename,None,False,True); e0=np.ravel(e0); N=np.linalg.norm(e0)
    fit=lambda e:(np.ravel(e)/np.linalg.norm(e)*N).astype(np.float32)
    native=target==basename and target!='Adam'; keep=.62 if target==basename else None
    moved=abs(off(HZ[basename] if basename!='Adam' else 88,h))
    texts0=([sample] if sample else [])+VUI+THUONG[1:3]
    takes=[]
    for t in (texts0*2)[:7]:
        y=say(t,e0,c0); takes.append((score(y,t,e0),y))
    def make(pairs):
        out=[]
        for a,b in pairs:
            for ex in (1.0,1.35,1.7):
                y=np.concatenate([ngu_dieu.bend(q,SR,expand=ex) if ex>1 else q for q in (a[1],b[1])])
                st=off(h,np.sqrt(a[0]['hz']*b[0]['hz'])); st*=.85
                try: out.append((f'ex{ex} st{st:+.1f}',fit(enroll(shift(y,st))[0])))
                except Exception as x: print('LOI',x)
        return out
    def order(ts):
        g=[t for t in ts if t[0]['cer']<.12]
        return sorted(g if len(g)>2 else ts,key=lambda t:-(t[0]['mos']+.25*t[0]['sd']))
    s=order(takes); cands=make([(s[0],s[1]),(s[1],s[2])])
    if native: cands.append(('goc',fit(e0)))
    cands.append(('tb',fit(np.mean([c[1] for c in cands[:6]],0))))
    best=[]
    for rnd in range(2):
        for lab,e in cands:
            rs=run(e,[THUONG[0],THUONG[1],VUI[0],BUON[0]],e0); best.append([value([r for r,_ in rs],h,keep),lab,e,rs])
        best.sort(key=lambda b:-b[0])
        for b in best[:3]:
            if len(b[3])<8: b[3]+=run(b[2],[THUONG[2],THUONG[3],VUI[1],BUON[1]],e0); b[0]=value([r for r,_ in b[3]],h,keep)
        best.sort(key=lambda b:(-(len(b[3])>=8),-b[0]))
        if rnd==0: s=order(best[0][3]); cands=[('v2 '+l,e) for l,e in make([(s[0],s[1])])]+[('tron',fit(best[0][2]+best[1][2]))]
    v,lab,M,rs=best[0]; hm=mean([r for r,_ in rs],'hz')
    def mood(texts,st,exs,slow):
        ts=order(run(M,texts,M)); opts=[]
        for ex in exs:
            for s2 in st:
                y=np.concatenate([ngu_dieu.bend(q[1],SR,expand=ex) for q in ts[:2]]); y=shift(y,s2); y=app.change_speed(y,slow,SR)
                e=fit(enroll(y)[0]); rs=run(e,texts,M); q=[r for r,_ in rs]
                opts.append((mean(q,'mos')+.22*min(mean(q,'sd'),5.5)-5*max(0,mean(q,'cer')-.05)-.4*max(0,abs(off(mean(q,'hz'),hm*2**(s2/12)))-1)-3*max(0,.6-mean(q,'sim')),e,q))
        return max(opts,key=lambda o:o[0])
    H=mood(VUI,(1.5,2.5),(1.3,1.6),1.04); B=mood(BUON,(-1.5,),(1.0,1.3),.9)
    st=app.STYLE.get(target)
    old=[]; new=[]
    for i,t in enumerate(CUOI):
        y=say(t,e0,c0); y=app.change_voice(y,1,float(np.clip(off(h,app.voice_height(y,SR) or h),-6,6)) if (st or target=='Adam') else 0,SR); old.append(score(y,t,e0))
        e=H[1] if i in (0,4) else B[1] if i==2 else M; new.append(score(say(t,e,None),t,e0))
    f=lambda q:{k:round(mean(q,k),2) for k in ('mos','sd','en','cer','sim','hz','cps')}
    print('KQ',json.dumps([target,'xong',{'dich':h,'nhan':lab,'cu':f(old),'moi':f(new),'M':f([r for r,_ in rs]),'H':f(H[2]),'B':f(B[2])}],ensure_ascii=False),flush=True)
    print('VEC',json.dumps([target,pack(M),pack(H[1]),pack(B[1])]),flush=True)
for target in sys.argv[1].split('|'):
    t0=time.time()
    st=app.STYLE.get(target)
    try: search(target,st['base'] if st else target,st['hz'] if st else HZ[target],st['sample'] if st else None)
    except Exception: traceback.print_exc()
    print('phut',round((time.time()-t0)/60,1),flush=True)
