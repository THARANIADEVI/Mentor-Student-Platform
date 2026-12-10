from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient
from app.main import app

def test_roles_schedule_and_privacy():
    with TestClient(app) as c:
        n=__import__('uuid').uuid4().hex
        def account(role):
            r=c.post('/api/auth/register',json={'email':f'{role}-{__import__('uuid').uuid4().hex}@example.com','password':'long-enough-password','role':role});return r.json()['access_token']
        mentor,student,outsider=account('mentor'),account('student'),account('student')
        mh={'Authorization':f'Bearer {mentor}'}; sh={'Authorization':f'Bearer {student}'}; oh={'Authorization':f'Bearer {outsider}'}
        assert c.post('/api/sessions/create',headers=sh,json={}).status_code==403
        future=(datetime.now(timezone.utc)+timedelta(hours=2)).isoformat()
        created=c.post('/api/sessions/create',headers=mh,json={'scheduled_at':future,'duration_minutes':60})
        assert created.status_code==201
        sid=created.json()['id']
        assert c.post(f'/api/sessions/join?session_id={sid}',headers=sh).status_code==409
        assert c.get(f'/api/sessions/{sid}',headers=oh).status_code==404
        assert c.get(f'/api/sessions/{sid}/snapshots',headers=oh).status_code==404
