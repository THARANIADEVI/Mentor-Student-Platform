-- Mentor–Student Coding Platform initial schema
-- Run once in the Supabase SQL Editor for a new project.

DO $$ BEGIN
    CREATE TYPE role AS ENUM ('mentor', 'student');
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE sessionstatus AS ENUM ('waiting', 'active', 'ended');
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    email VARCHAR(320) NOT NULL UNIQUE,
    password_hash VARCHAR(255) NOT NULL,
    role role NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id SERIAL PRIMARY KEY,
    mentor_id INTEGER NOT NULL REFERENCES users(id),
    student_id INTEGER REFERENCES users(id),
    status sessionstatus NOT NULL DEFAULT 'waiting',
    start_time TIMESTAMPTZ,
    scheduled_at TIMESTAMPTZ,
    duration_minutes INTEGER NOT NULL DEFAULT 60,
    language VARCHAR(20) NOT NULL DEFAULT 'javascript',
    code TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS messages (
    id SERIAL PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    sender_id INTEGER REFERENCES users(id),
    kind VARCHAR(20) NOT NULL DEFAULT 'text',
    message TEXT NOT NULL,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS code_snapshots (
    id SERIAL PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    author_id INTEGER NOT NULL REFERENCES users(id),
    code TEXT NOT NULL,
    language VARCHAR(20) NOT NULL DEFAULT 'javascript',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_users_email ON users(email);
CREATE INDEX IF NOT EXISTS ix_sessions_mentor_id ON sessions(mentor_id);
CREATE INDEX IF NOT EXISTS ix_sessions_student_id ON sessions(student_id);
CREATE INDEX IF NOT EXISTS ix_messages_session_id ON messages(session_id);
CREATE INDEX IF NOT EXISTS ix_code_snapshots_session_id ON code_snapshots(session_id);
