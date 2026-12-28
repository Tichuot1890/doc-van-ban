import sys,os,json,importlib.util,traceback
src=open('thu-giong/do1.py',encoding='utf-8').read()
exec(src[:src.index("TEXTS={")].replace("name=sys.argv[1]","name=''"))
sys.path.insert(0,'moi')
sp=importlib.util.spec_from_file_location('app_moi','moi/app.py'); new=importlib.util.module_from_spec(sp); sp.loader.exec_module(new)
RN=new.Reader(); RN.tts=T; RN.mode='fp32'
DOAN=['Cậu bé mở chiếc hộp ra. Bên trong là một con mèo con trắng muốt! Trời ơi, đáng yêu quá! Từ hôm đó, ngày nào cậu cũng chơi với nó.',
 'Ông lão ngồi lặng im, nước mắt rơi trên tấm ảnh cũ. Đã mười năm rồi... Con thuyền năm ấy, mãi mãi không trở về. Ngoài kia, trời lại mưa.',
 'Bạn có biết vì sao nhiều người bỏ cuộc không? Vì họ muốn có kết quả ngay! Hãy bắt đầu từ việc nhỏ, làm đều mỗi ngày, rồi bạn sẽ thấy khác.']
def job(v,p,feel): return dict(voice=v,mode='fp32',speed=1.15,pitch=p,feel=feel,cancel=False,done=0,total=0,state='')
for v in sys.argv[1].split('|'):
    st=new.STYLE.get(v); e0=T._resolve_ref(st['base'] if st else v,None,False,True)[0]; p=3 if v=='Adam' else 0
    out={}
    for lab in ('cu','nhe','vua','manh'):
        rs=[]
        for t in DOAN:
            try:
                A,Rd=(app,R) if lab=='cu' else (new,RN)
                j=job(v,p,lab if lab!='cu' else 'nhe'); y=Rd.synth(j,t); rs.append(score(A.shape(y,j,SR),t,e0))
            except Exception: traceback.print_exc()
        if rs: out[lab]={k:round(float(np.nanmean([r[k] for r in rs])),3) for k in rs[0]}
    print('SS',json.dumps([v,out],ensure_ascii=False),flush=True)
