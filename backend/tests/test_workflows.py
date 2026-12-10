from fastapi.testclient import TestClient
from app.main import app

def test_auth_session_chat_and_collaboration():
    with TestClient(app) as client:
        suffix='case-'+__import__('uuid').uuid4().hex
        def register(role):
            r=client.post('/api/auth/register',json={'email':f'{suffix}-{role}@example.com','password':'safe-password-123','role':role})
            assert r.status_code==201
            return r.json()['access_token']
        mentor,student=register('mentor'),register('student')
        mh={'Authorization':f'Bearer {mentor}'};sh={'Authorization':f'Bearer {student}'}
        assert client.get('/api/me',headers=mh).json()['role']=='mentor'
        created=client.post('/api/sessions/create',headers=mh,json={'duration_minutes':30})
        assert created.status_code==201
        sid=created.json()['id']
        assert client.post(f'/api/sessions/join?session_id={sid}',headers=sh).status_code==200
        with client.websocket_connect(f'/ws/session/{sid}?token={mentor}') as ws:
            assert ws.receive_json()['type']=='init'
            ws.send_json({'type':'code','code':'print(42)'})
            ws.send_json({'type':'language','language':'python'})
            ws.send_json({'type':'snapshot'})
            assert ws.receive_json()['type']=='snapshot_saved'
            ws.send_json({'type':'chat','message':'hello'})
        room=client.get(f'/api/sessions/{sid}',headers=mh).json()
        assert room['code']=='print(42)' and room['language']=='python'
        messages=client.get(f'/api/sessions/{sid}/messages',headers=mh).json()
        assert any(m['message']=='hello' for m in messages)
        snapshots=client.get(f'/api/sessions/{sid}/snapshots',headers=mh).json()
        assert snapshots and snapshots[0]['code']=='print(42)' and snapshots[0]['language']=='python'
        assert client.post(f'/api/sessions/end?session_id={sid}',headers=mh).json()['status']=='ended'
