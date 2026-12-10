from datetime import datetime, timezone
from typing import Literal
from fastapi import FastAPI, Depends, HTTPException, WebSocket, WebSocketDisconnect, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, EmailStr, Field, ConfigDict
from sqlalchemy.orm import Session
from sqlalchemy import or_
from jose import jwt, JWTError
from .config import settings
from .database import Base, engine, get_db
from .models import User, Role, MentorSession, SessionStatus, Message, CodeSnapshot
from .auth import hash_password, check_password, make_token, current_user

Base.metadata.create_all(bind=engine)
app=FastAPI(title="Mentor Student Platform API",version="1.0.0",openapi_url="/api/openapi.json")
app.add_middleware(CORSMiddleware,allow_origins=[x.strip() for x in settings.cors_origins.split(",") if x.strip()],allow_credentials=True,allow_methods=["*"],allow_headers=["*"])
class Register(BaseModel): email:EmailStr; password:str=Field(min_length=8,max_length=128); role:Role
class Login(BaseModel): email:EmailStr; password:str
class SessionCreate(BaseModel): student_id:int|None=None; scheduled_at:datetime|None=None; duration_minutes:int=Field(default=60,ge=15,le=240)
class JoinRequest(BaseModel): session_id:int
class SessionOut(BaseModel): model_config=ConfigDict(from_attributes=True)
def user_out(u): return {"id":u.id,"email":u.email,"role":u.role.value}
def session_out(s,include_code=False):
    data={"id":s.id,"mentor_id":s.mentor_id,"student_id":s.student_id,"status":s.status.value,"start_time":s.start_time,"scheduled_at":s.scheduled_at,"duration_minutes":s.duration_minutes,"language":s.language,"created_at":s.created_at}
    if include_code: data["code"]=s.code
    return data
def participant(s,u):
    if not s or u.id not in (s.mentor_id,s.student_id): raise HTTPException(404,"Session not found")
def auto_end(s,db):
    if s.status==SessionStatus.active and s.start_time:
        started=s.start_time if s.start_time.tzinfo else s.start_time.replace(tzinfo=timezone.utc)
        if started.timestamp()+s.duration_minutes*60<=datetime.now(timezone.utc).timestamp():
            s.status=SessionStatus.ended; db.commit()
@app.get("/api/health")
def health(): return {"status":"ok"}
@app.post("/api/auth/register",status_code=201)
def register(data:Register,db:Session=Depends(get_db)):
    email=str(data.email).lower()
    if db.query(User).filter_by(email=email).first(): raise HTTPException(409,"Email already registered")
    u=User(email=email,password_hash=hash_password(data.password),role=data.role);db.add(u);db.commit();db.refresh(u)
    return {"access_token":make_token(u),"token_type":"bearer","user":user_out(u)}
@app.post("/api/auth/login")
def login(data:Login,db:Session=Depends(get_db)):
    u=db.query(User).filter_by(email=str(data.email).lower()).first()
    if not u or not check_password(data.password,u.password_hash): raise HTTPException(401,"Invalid email or password")
    return {"access_token":make_token(u),"token_type":"bearer","user":user_out(u)}
@app.get("/api/me")
def me(u:User=Depends(current_user)): return user_out(u)
@app.get("/api/users/students")
def students(db:Session=Depends(get_db),u:User=Depends(current_user)):
    if u.role!=Role.mentor: raise HTTPException(403,"Mentors only")
    return [user_out(x) for x in db.query(User).filter_by(role=Role.student).order_by(User.email).all()]
@app.post("/api/sessions/create",status_code=201)
def create_session(data:SessionCreate,db:Session=Depends(get_db),u:User=Depends(current_user)):
    if u.role!=Role.mentor: raise HTTPException(403,"Only mentors can create sessions")
    if data.student_id:
        student=db.get(User,data.student_id)
        if not student or student.role!=Role.student: raise HTTPException(404,"Student not found")
    scheduled=data.scheduled_at
    if scheduled and scheduled.tzinfo is None: scheduled=scheduled.replace(tzinfo=timezone.utc)
    if scheduled and scheduled.timestamp()<datetime.now(timezone.utc).timestamp()-60: raise HTTPException(422,"Schedule must be in the future")
    s=MentorSession(mentor_id=u.id,student_id=data.student_id,scheduled_at=scheduled,duration_minutes=data.duration_minutes);db.add(s);db.commit();db.refresh(s)
    m=Message(session_id=s.id,sender_id=None,message="Session created",kind="system");db.add(m);db.commit()
    return session_out(s)
@app.get("/api/sessions")
def list_sessions(db:Session=Depends(get_db),u:User=Depends(current_user)):
    rows=db.query(MentorSession).filter(or_(MentorSession.mentor_id==u.id,MentorSession.student_id==u.id)).order_by(MentorSession.created_at.desc()).all()
    for s in rows: auto_end(s,db)
    return [session_out(s) for s in rows]
@app.post("/api/sessions/join")
def join_session(session_id:int|None=None,payload:JoinRequest|None=None,db:Session=Depends(get_db),u:User=Depends(current_user)):
    sid=session_id or (payload.session_id if payload else None)
    if not sid: raise HTTPException(422,"session_id is required")
    s=db.get(MentorSession,sid)
    if not s: raise HTTPException(404,"Session not found")
    if u.role!=Role.student: raise HTTPException(403,"Only students can join as student")
    if s.student_id not in (None,u.id): raise HTTPException(403,"Session is assigned to another student")
    auto_end(s,db)
    if s.status==SessionStatus.ended: raise HTTPException(409,"Session has ended")
    if s.scheduled_at:
        when=s.scheduled_at if s.scheduled_at.tzinfo else s.scheduled_at.replace(tzinfo=timezone.utc)
        if when.timestamp()>datetime.now(timezone.utc).timestamp()+60: raise HTTPException(409,"Session is not open yet")
    s.student_id=u.id;s.status=SessionStatus.active
    if not s.start_time:s.start_time=datetime.now(timezone.utc)
    db.commit();db.refresh(s)
    m=Message(session_id=s.id,sender_id=None,message=f"{u.email} joined the session",kind="system");db.add(m);db.commit()
    return session_out(s)
@app.post("/api/sessions/end")
def end_session(session_id:int,db:Session=Depends(get_db),u:User=Depends(current_user)):
    s=db.get(MentorSession,session_id);participant(s,u)
    if s.status!=SessionStatus.ended:
        s.status=SessionStatus.ended;db.commit();db.add(Message(session_id=s.id,sender_id=None,message="Session ended",kind="system"));db.commit()
    return session_out(s)
@app.get("/api/sessions/{session_id}")
def get_session(session_id:int,db:Session=Depends(get_db),u:User=Depends(current_user)):
    s=db.get(MentorSession,session_id);participant(s,u);auto_end(s,db);return session_out(s,True)
@app.get("/api/sessions/{session_id}/messages")
def get_messages(session_id:int,db:Session=Depends(get_db),u:User=Depends(current_user)):
    s=db.get(MentorSession,session_id);participant(s,u)
    return [{"id":m.id,"sender_id":m.sender_id,"message":m.message,"kind":m.kind,"timestamp":m.timestamp.isoformat()} for m in db.query(Message).filter_by(session_id=session_id).order_by(Message.timestamp).all()]
@app.get("/api/sessions/{session_id}/snapshots")
def get_snapshots(session_id:int,db:Session=Depends(get_db),u:User=Depends(current_user)):
    s=db.get(MentorSession,session_id);participant(s,u)
    return [{"id":x.id,"author_id":x.author_id,"code":x.code,"language":x.language,"created_at":x.created_at.isoformat()} for x in db.query(CodeSnapshot).filter_by(session_id=session_id).order_by(CodeSnapshot.created_at.desc()).limit(50).all()]
class Hub:
    def __init__(self): self.rooms:dict[int,set[WebSocket]]={}
    async def connect(self,room,ws): await ws.accept();self.rooms.setdefault(room,set()).add(ws)
    def disconnect(self,room,ws):
        self.rooms.get(room,set()).discard(ws)
        if not self.rooms.get(room):self.rooms.pop(room,None)
    async def broadcast(self,room,payload,exclude=None):
        dead=[]
        for ws in tuple(self.rooms.get(room,set())):
            if ws is exclude: continue
            try: await ws.send_json(payload)
            except Exception: dead.append(ws)
        for ws in dead:self.disconnect(room,ws)
hub=Hub()
@app.websocket("/ws/session/{session_id}")
async def session_ws(ws:WebSocket,session_id:int,token:str=Query(...),db:Session=Depends(get_db)):
    user=None
    try:
        payload=jwt.decode(token,settings.jwt_secret,algorithms=[settings.jwt_algorithm]);user=db.get(User,int(payload["sub"]))
        s=db.get(MentorSession,session_id)
        if not user or not s or user.id not in (s.mentor_id,s.student_id): await ws.close(code=4403);return
        auto_end(s,db)
        if s.status==SessionStatus.ended: await ws.close(code=4409);return
    except Exception: await ws.close(code=4401);return
    await hub.connect(session_id,ws)
    await ws.send_json({"type":"init","code":s.code,"language":s.language,"user_id":user.id})
    try:
        while True:
            data=await ws.receive_json();kind=data.get("type")
            if not isinstance(data,dict):continue
            if kind=="chat":
                msg=str(data.get("message", "")).strip()[:5000]
                if not msg:continue
                chat_kind="code" if data.get("kind")=="code" else "text"
                m=Message(session_id=session_id,sender_id=user.id,message=msg,kind=chat_kind);db.add(m);db.commit();db.refresh(m)
                await hub.broadcast(session_id,{"type":"chat","id":m.id,"sender_id":user.id,"message":msg,"kind":chat_kind,"timestamp":m.timestamp.isoformat()})
            elif kind=="code":
                s.code=str(data.get("code",""))[:200000];db.commit();await hub.broadcast(session_id,{"type":"code","code":s.code,"sender_id":user.id},exclude=ws)
            elif kind=="language":
                language=data.get("language")
                if language not in ("javascript","python"):continue
                s.language=language;db.commit();await hub.broadcast(session_id,{"type":"language","language":language,"sender_id":user.id},exclude=ws)
            elif kind=="snapshot":
                snap=CodeSnapshot(session_id=session_id,author_id=user.id,code=s.code,language=s.language);db.add(snap);db.commit();db.refresh(snap)
                await ws.send_json({"type":"snapshot_saved","id":snap.id,"created_at":snap.created_at.isoformat()})
            elif kind=="cursor":
                p=data.get("position",{});line=max(1,min(100000,int(p.get("lineNumber",1)))) if isinstance(p,dict) else 1;col=max(1,min(10000,int(p.get("column",1)))) if isinstance(p,dict) else 1
                await hub.broadcast(session_id,{"type":"cursor","position":{"lineNumber":line,"column":col},"sender_id":user.id},exclude=ws)
            elif kind in ("offer","answer","ice"):
                await hub.broadcast(session_id,{**data,"sender_id":user.id},exclude=ws)
    except WebSocketDisconnect: pass
    finally:
        hub.disconnect(session_id,ws);db.close()
