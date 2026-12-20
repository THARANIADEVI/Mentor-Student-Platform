"use client";

import { useEffect, useRef, useState } from "react";
import { useParams, useRouter } from "next/navigation";
import Editor from "@monaco-editor/react";
import {
  ArrowLeft, CheckSquare, Copy, Eraser, History, Mic, MicOff, MonitorUp,
  PhoneOff, Play, Save, Send, Star, Video, VideoOff, Wifi, WifiOff,
} from "lucide-react";

const API = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";

type Chat = { id?: number; sender_id: number | null; message: string; kind?: string; timestamp: string };
type Goal = { id: number; title: string; description?: string | null; status: string };
type Note = { id: number; content: string; created_at: string };
type Resource = { id: number; title: string; url: string };
type Run = { stdout: string; stderr: string; exit_code: number; duration_ms: number };

export default function Room() {
  const { id } = useParams<{ id: string }>();
  const router = useRouter();
  const [user, setUser] = useState<{ id: number } | null>(null);
  const [messages, setMessages] = useState<Chat[]>([]);
  const [text, setText] = useState("");
  const [code, setCode] = useState("// Start collaborating here\n");
  const [language, setLanguage] = useState("javascript");
  const [online, setOnline] = useState(false);
  const [video, setVideo] = useState(false);
  const [audio, setAudio] = useState(false);
  const [sharing, setSharing] = useState(false);
  const [room, setRoom] = useState<any>(null);
  const [remaining, setRemaining] = useState("");
  const [cursor, setCursor] = useState("");
  const [error, setError] = useState("");
  const [tab, setTab] = useState<"chat" | "goals" | "notes" | "resources" | "board" | "actions">("chat");
  const [goals, setGoals] = useState<Goal[]>([]);
  const [notes, setNotes] = useState<Note[]>([]);
  const [resources, setResources] = useState<Resource[]>([]);
  const [actionItems, setActionItems] = useState<{id:number;title:string;is_done:boolean}[]>([]);
  const [actionTitle, setActionTitle] = useState("");
  const [runs, setRuns] = useState<Run[]>([]);
  const [goalTitle, setGoalTitle] = useState("");
  const [noteText, setNoteText] = useState("");
  const [resourceTitle, setResourceTitle] = useState("");
  const [resourceUrl, setResourceUrl] = useState("");
  const [reviewRating, setReviewRating] = useState(5);
  const [reviewComment, setReviewComment] = useState("");
  const [snapshotStatus, setSnapshotStatus] = useState("");
  const ws = useRef<WebSocket | null>(null);
  const pc = useRef<RTCPeerConnection | null>(null);
  const stream = useRef<MediaStream | null>(null);
  const screen = useRef<MediaStream | null>(null);
  const local = useRef<HTMLVideoElement>(null);
  const remote = useRef<HTMLVideoElement>(null);
  const editor = useRef<any>(null);
  const decorations = useRef<string[]>([]);
  const board = useRef<HTMLCanvasElement>(null);
  const drawing = useRef(false);
  const lastPoint = useRef<{ x: number; y: number } | null>(null);

  const token = () => localStorage.getItem("token") || "";
  const authHeaders = () => ({ Authorization: `Bearer ${token()}`, "Content-Type": "application/json" });

  function send(payload: object) {
    if (ws.current?.readyState === WebSocket.OPEN) ws.current.send(JSON.stringify(payload));
  }

  function drawEvents(events: any[]) {
    const canvas = board.current; if (!canvas) return;
    const ctx = canvas.getContext("2d"); if (!ctx) return;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.strokeStyle = "#7c3aed"; ctx.lineWidth = 2; ctx.lineCap = "round";
    for (const event of events) {
      if (event.event_type === "clear") { ctx.clearRect(0, 0, canvas.width, canvas.height); continue; }
      const points = event.payload?.points || [];
      if (points.length < 2) continue;
      ctx.beginPath(); ctx.moveTo(points[0][0], points[0][1]);
      for (let i = 1; i < points.length; i++) ctx.lineTo(points[i][0], points[i][1]);
      ctx.stroke();
    }
  }

  async function loadSideData() {
    const headers = { Authorization: `Bearer ${token()}` };
    const [g, n, r, runRows, boardRows, a] = await Promise.all([
      fetch(`${API}/api/sessions/${id}/goals`, { headers }).then((x) => x.json()).catch(() => []),
      fetch(`${API}/api/sessions/${id}/notes`, { headers }).then((x) => x.json()).catch(() => []),
      fetch(`${API}/api/sessions/${id}/resources`, { headers }).then((x) => x.json()).catch(() => []),
      fetch(`${API}/api/sessions/${id}/runs`, { headers }).then((x) => x.json()).catch(() => []),
      fetch(`${API}/api/sessions/${id}/whiteboard`, { headers }).then((x) => x.json()).catch(() => []),
      fetch(`${API}/api/sessions/${id}/action-items`, { headers }).then((x) => x.json()).catch(() => []),
    ]);
    setGoals(Array.isArray(g) ? g : []); setNotes(Array.isArray(n) ? n : []); setResources(Array.isArray(r) ? r : []); setRuns(Array.isArray(runRows) ? runRows : []); setActionItems(Array.isArray(a) ? a : []);
    drawEvents(Array.isArray(boardRows) ? boardRows : []);
  }

  useEffect(() => {
    if (!room?.start_time) return;
    const tick = () => {
      const end = new Date(room.start_time).getTime() + room.duration_minutes * 60000;
      const n = Math.max(0, Math.floor((end - Date.now()) / 1000));
      const h = Math.floor(n / 3600).toString().padStart(2, "0");
      const m = Math.floor((n % 3600) / 60).toString().padStart(2, "0");
      const s = (n % 60).toString().padStart(2, "0");
      setRemaining(`${h}:${m}:${s}`);
    };
    tick(); const timer = setInterval(tick, 1000); return () => clearInterval(timer);
  }, [room]);

  useEffect(() => {
    const t = token(); if (!t) { router.replace("/"); return; }
    if (!/^\d+$/.test(String(id))) { router.replace("/"); return; }
    const headers = { Authorization: `Bearer ${t}` };
    fetch(`${API}/api/me`, { headers }).then((r) => (r.ok ? r.json() : Promise.reject())).then(setUser).catch(() => router.replace("/"));
    fetch(`${API}/api/sessions/${id}`, { headers }).then(async (r) => {
      if (r.ok) return r.json();
      const me = await fetch(`${API}/api/me`, { headers }); const u = await me.json();
      if (me.ok && u.role === "student") {
        const j = await fetch(`${API}/api/sessions/join?session_id=${id}`, { method: "POST", headers });
        if (!j.ok) { const e = await j.json(); throw Error(e.detail || "Could not join session"); }
        return j.json();
      }
      throw Error("Unable to load session");
    }).then((d) => { setRoom(d); setCode(d.code || "// Start collaborating here\n"); setLanguage(d.language || "javascript"); }).catch((e) => setError(e.message || "Unable to load session"));

    fetch(`${API}/api/sessions/${id}/messages`, { headers }).then((r) => (r.ok ? r.json() : [])).then(setMessages).catch(() => {});
    loadSideData().catch(() => {});

    let disposed = false; let reconnectTimer: ReturnType<typeof setTimeout>; let attempts = 0;
    const connect = () => {
      const sock = new WebSocket(`${API.replace(/^http/, "ws")}/ws/session/${id}?token=${encodeURIComponent(t)}`);
      ws.current = sock;
      sock.onopen = () => { attempts = 0; setOnline(true); };
      sock.onclose = (event) => {
        setOnline(false);
        if (disposed) return;
        // Policy/auth failures should not trigger an endless reconnect loop.
        if ([4401, 4403, 4409, 4429].includes(event.code)) {
          if (event.code === 4409) setError("This session has ended or was cancelled.");
          else if (event.code === 4429) setError("Too many realtime messages. Please slow down.");
          return;
        }
        attempts += 1;
        if (attempts > 20) { setError("Realtime connection lost. Reload the page to retry."); return; }
        reconnectTimer = setTimeout(connect, Math.min(10000, 1000 * attempts));
      };
      sock.onmessage = async (e) => {
        let d: any;
        try { d = JSON.parse(e.data); } catch { return; }
        if (d.type === "error") { setError(d.message || "Realtime error"); return; }
        if (d.type === "init") { setCode(d.code || ""); setLanguage(d.language || "javascript"); }
        if (d.type === "snapshot_saved") setSnapshotStatus("Snapshot saved");
        if (d.type === "chat") setMessages((m) => [...m, d]);
        if (d.type === "code") setCode(d.code);
        if (d.type === "language") setLanguage(d.language);
        if (d.type === "cursor") {
          const pos = d.position || {}; setCursor(`Participant at line ${pos.lineNumber || 1}`);
          if (editor.current && pos.lineNumber) {
            const range = { startLineNumber: pos.lineNumber, startColumn: pos.column || 1, endLineNumber: pos.lineNumber, endColumn: (pos.column || 1) + 1 };
            decorations.current = editor.current.deltaDecorations(decorations.current, [{ range, options: { className: "peer-cursor" } }]);
          }
        }
        if (d.type === "whiteboard") {
          const canvas = board.current; const ctx = canvas?.getContext("2d");
          if (canvas && ctx) {
            if (d.event_type === "clear") ctx.clearRect(0, 0, canvas.width, canvas.height);
            else {
              ctx.strokeStyle = "#7c3aed"; ctx.lineWidth = 2; ctx.lineCap = "round";
              const points = d.payload?.points || [];
              if (points.length > 1) { ctx.beginPath(); ctx.moveTo(points[0][0], points[0][1]); for (let i = 1; i < points.length; i++) ctx.lineTo(points[i][0], points[i][1]); ctx.stroke(); }
            }
          }
        }
        if (d.type === "offer" && pc.current) { await pc.current.setRemoteDescription(d.offer); const a = await pc.current.createAnswer(); await pc.current.setLocalDescription(a); sock.send(JSON.stringify({ type: "answer", answer: a })); }
        if (d.type === "answer" && pc.current) await pc.current.setRemoteDescription(d.answer);
        if (d.type === "ice" && pc.current && d.candidate) try { await pc.current.addIceCandidate(d.candidate); } catch {}
      };
    };
    connect();
    return () => { disposed = true; clearTimeout(reconnectTimer); ws.current?.close(); pc.current?.close(); stream.current?.getTracks().forEach((t) => t.stop()); screen.current?.getTracks().forEach((t) => t.stop()); };
    // loadSideData only closes over id/token, both covered by [id, router].
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id, router]);

  function onEditorMount(ed: any) { editor.current = ed; ed.onDidChangeCursorPosition((e: any) => send({ type: "cursor", position: e.position })); }
  function changeCode(v: string | undefined) { const next = v || ""; setCode(next); send({ type: "code", code: next }); }

  async function chat(e: React.FormEvent) {
    e.preventDefault(); if (!text.trim()) return;
    send({ type: "chat", message: text.trim(), kind: text.includes("```") ? "code" : "text" });
    setMessages((m) => [...m, { sender_id: user?.id || 0, message: text.trim(), timestamp: new Date().toISOString(), kind: text.includes("```") ? "code" : "text" }]);
    setText("");
  }

  async function restoreSnapshot() {
    const r = await fetch(`${API}/api/sessions/${id}/snapshots`, { headers: { Authorization: `Bearer ${token()}` } });
    const a = await r.json();
    if (Array.isArray(a) && a.length) { setCode(a[0].code); setLanguage(a[0].language); send({ type: "code", code: a[0].code }); send({ type: "language", language: a[0].language }); setSnapshotStatus("Restored latest snapshot"); }
    else setSnapshotStatus("No snapshots yet");
  }

  async function startVideo() {
    try {
      const s = await navigator.mediaDevices.getUserMedia({ video: true, audio: true });
      stream.current = s; if (local.current) local.current.srcObject = s;
      const c = new RTCPeerConnection({ iceServers: [{ urls: "stun:stun.l.google.com:19302" }] }); pc.current = c;
      s.getTracks().forEach((t) => c.addTrack(t, s));
      c.ontrack = (e) => { if (remote.current) remote.current.srcObject = e.streams[0]; };
      c.onicecandidate = (e) => e.candidate && send({ type: "ice", candidate: e.candidate });
      const o = await c.createOffer(); await c.setLocalDescription(o); send({ type: "offer", offer: o });
      setVideo(true); setAudio(true);
    } catch (e) { setError(e instanceof Error ? e.message : "Could not access camera/microphone"); }
  }

  async function shareScreen() {
    try {
      if (!pc.current) await startVideo();
      if (!sharing) {
        const s = await navigator.mediaDevices.getDisplayMedia({ video: true }); screen.current = s;
        const sender = pc.current?.getSenders().find((x) => x.track?.kind === "video");
        if (sender) await sender.replaceTrack(s.getVideoTracks()[0]);
        if (local.current) local.current.srcObject = s;
        s.getVideoTracks()[0].onended = () => { setSharing(false); if (stream.current && local.current) local.current.srcObject = stream.current; };
        setSharing(true);
      } else {
        const track = stream.current?.getVideoTracks()[0]; const sender = pc.current?.getSenders().find((x) => x.track?.kind === "video");
        if (track && sender) await sender.replaceTrack(track);
        screen.current?.getTracks().forEach((t) => t.stop()); if (stream.current && local.current) local.current.srcObject = stream.current; setSharing(false);
      }
    } catch (e) { setError(e instanceof Error ? e.message : "Screen sharing failed"); }
  }

  async function end() { await fetch(`${API}/api/sessions/end?session_id=${id}`, { method: "POST", headers: { Authorization: `Bearer ${token()}` } }); router.push("/"); }

  async function runCode() {
    try {
      const r = await fetch(`${API}/api/sessions/${id}/run`, { method: "POST", headers: authHeaders(), body: JSON.stringify({ language, code }) });
      const d = await r.json(); if (!r.ok) throw Error(d.detail || "Run failed"); setRuns((prev) => [d, ...prev].slice(0, 10));
    } catch (e) { setError(e instanceof Error ? e.message : "Could not run code"); }
  }

  async function addGoal(e: React.FormEvent) { e.preventDefault(); if (!goalTitle.trim()) return; await fetch(`${API}/api/sessions/${id}/goals`, { method: "POST", headers: authHeaders(), body: JSON.stringify({ title: goalTitle }) }); setGoalTitle(""); loadSideData(); }
  async function toggleGoal(goal: Goal) { await fetch(`${API}/api/sessions/${id}/goals/${goal.id}`, { method: "PATCH", headers: authHeaders(), body: JSON.stringify({ status: goal.status === "done" ? "open" : "done" }) }); loadSideData(); }
  async function addNote(e: React.FormEvent) { e.preventDefault(); if (!noteText.trim()) return; await fetch(`${API}/api/sessions/${id}/notes`, { method: "POST", headers: authHeaders(), body: JSON.stringify({ content: noteText }) }); setNoteText(""); loadSideData(); }
  async function addResource(e: React.FormEvent) { e.preventDefault(); if (!resourceTitle.trim() || !resourceUrl.trim()) return; await fetch(`${API}/api/sessions/${id}/resources`, { method: "POST", headers: authHeaders(), body: JSON.stringify({ title: resourceTitle, url: resourceUrl }) }); setResourceTitle(""); setResourceUrl(""); loadSideData(); }
  async function submitReview(e: React.FormEvent) { e.preventDefault(); const r = await fetch(`${API}/api/sessions/${id}/reviews`, { method: "POST", headers: authHeaders(), body: JSON.stringify({ rating: reviewRating, comment: reviewComment || null }) }); const d = await r.json(); if (!r.ok) { setError(d.detail || "Could not submit review"); return; } setError("Review submitted."); setReviewComment(""); }

  async function addActionItem(e: React.FormEvent) { e.preventDefault(); if (!actionTitle.trim()) return; await fetch(`${API}/api/sessions/${id}/action-items`, { method: "POST", headers: authHeaders(), body: JSON.stringify({ title: actionTitle }) }); setActionTitle(""); loadSideData(); }
  async function toggleAction(item: {id:number;is_done:boolean}) { await fetch(`${API}/api/sessions/${id}/action-items/${item.id}`, { method: "PATCH", headers: authHeaders(), body: JSON.stringify({ is_done: !item.is_done }) }); loadSideData(); }
  async function exportSession() {
    const r = await fetch(`${API}/api/sessions/${id}/export`, { headers: { Authorization: `Bearer ${token()}` } });
    const d = await r.json(); if (!r.ok) { setError(d.detail || "Export failed"); return; }
    const blob = new Blob([JSON.stringify(d, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob); const a = document.createElement("a"); a.href = url; a.download = `session-${id}-export.json`; a.click(); URL.revokeObjectURL(url);
  }

  function boardPos(e: React.MouseEvent<HTMLCanvasElement>) { const rect = e.currentTarget.getBoundingClientRect(); return { x: e.clientX - rect.left, y: e.clientY - rect.top }; }
  function startDraw(e: React.MouseEvent<HTMLCanvasElement>) { drawing.current = true; lastPoint.current = boardPos(e); (e.currentTarget as any)._stroke = [[lastPoint.current.x, lastPoint.current.y]]; }
  function moveDraw(e: React.MouseEvent<HTMLCanvasElement>) {
    if (!drawing.current || !lastPoint.current) return; const p = boardPos(e); const ctx = board.current?.getContext("2d"); if (!ctx) return;
    ctx.strokeStyle = "#7c3aed"; ctx.lineWidth = 2; ctx.lineCap = "round"; ctx.beginPath(); ctx.moveTo(lastPoint.current.x, lastPoint.current.y); ctx.lineTo(p.x, p.y); ctx.stroke();
    lastPoint.current = p; const stroke = (e.currentTarget as any)._stroke || []; stroke.push([p.x, p.y]); (e.currentTarget as any)._stroke = stroke;
  }
  function endDraw(e: React.MouseEvent<HTMLCanvasElement>) { if (!drawing.current) return; drawing.current = false; const stroke = (e.currentTarget as any)._stroke || []; if (stroke.length > 1) send({ type: "whiteboard", event_type: "stroke", payload: { points: stroke } }); (e.currentTarget as any)._stroke = []; lastPoint.current = null; }
  function clearBoard() { const canvas = board.current; const ctx = canvas?.getContext("2d"); if (canvas && ctx) ctx.clearRect(0, 0, canvas.width, canvas.height); send({ type: "whiteboard", event_type: "clear", payload: {} }); }

  return (
    <main className="h-screen flex flex-col bg-gray-100">
      <header className="h-16 bg-white border-b flex items-center justify-between px-4 gap-4">
        <button onClick={() => router.push("/")} className="flex items-center gap-2"><ArrowLeft size={18} /> Dashboard</button>
        <div className="text-center"><b>{room?.title || `Mentoring room #${id}`}</b><div className="text-xs text-gray-500">{room?.status}{remaining && ` · ${remaining} remaining`}{cursor && ` · ${cursor}`}</div></div>
        <div className="flex items-center gap-3 text-sm">{online ? <Wifi className="text-green-600" /> : <WifiOff className="text-amber-500" />}<button onClick={() => navigator.clipboard.writeText(location.href)} className="hidden md:flex gap-1 items-center"><Copy size={16} /> Copy link</button><button onClick={end} className="bg-red-50 text-red-600 rounded-lg px-3 py-2 flex gap-2 items-center"><PhoneOff size={16} /> End</button></div>
      </header>

      <div className="flex-1 min-h-0 grid xl:grid-cols-[1fr_360px] gap-3 p-3">
        <section className="min-h-0 flex flex-col gap-3">
          <div className="flex-1 min-h-[320px] bg-white border rounded-xl overflow-hidden flex flex-col">
            <div className="p-2 border-b flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <select value={language} onChange={(e) => { setLanguage(e.target.value); send({ type: "language", language: e.target.value }); }} className="border rounded px-2 py-1">
                  <option value="javascript">JavaScript</option><option value="python">Python</option>
                </select>
                <button onClick={runCode} className="text-sm border rounded px-3 py-1 flex items-center gap-1"><Play size={14} /> Run</button>
              </div>
              <div className="flex items-center gap-2 text-xs">
                <button onClick={() => { setSnapshotStatus("Saving..."); send({ type: "snapshot" }); }} className="border rounded px-2 py-1 flex gap-1 items-center"><Save size={14} /> Snapshot</button>
                <button onClick={restoreSnapshot} className="border rounded px-2 py-1 flex gap-1 items-center"><History size={14} /> Restore</button>
                <span className="text-gray-500">{snapshotStatus}</span>
              </div>
            </div>
            <div className="flex-1 min-h-0"><Editor height="100%" language={language} theme="vs-dark" value={code} onChange={changeCode} onMount={onEditorMount} options={{ minimap: { enabled: false }, automaticLayout: true, fontSize: 14 }} /></div>
            <div className="border-t bg-gray-950 text-gray-100 p-3 max-h-40 overflow-auto">
              <div className="text-xs text-gray-400 mb-2">Output</div>
              {runs[0] ? <pre className="text-xs whitespace-pre-wrap">{runs[0].stdout || runs[0].stderr || `(exit ${runs[0].exit_code}, ${runs[0].duration_ms}ms)`}</pre> : <p className="text-xs text-gray-500">Run code to see output here.</p>}
            </div>
          </div>

          <div className="h-56 bg-gray-900 rounded-xl grid grid-cols-2 gap-2 p-2 relative">
            <div className="bg-gray-800 rounded-lg overflow-hidden grid place-items-center relative"><video ref={local} autoPlay muted playsInline className="h-full w-full object-cover" />{!video && <button onClick={startVideo} className="absolute text-white flex gap-2 items-center"><Video /> Start camera</button>}</div>
            <div className="bg-gray-800 rounded-lg overflow-hidden grid place-items-center relative"><video ref={remote} autoPlay playsInline className="h-full w-full object-cover" /><span className="text-white/60 text-sm absolute bottom-2">Participant</span></div>
            <div className="absolute bottom-4 left-1/2 -translate-x-1/2 flex gap-2">
              <button onClick={() => { const t = stream.current?.getVideoTracks()[0]; if (t) { t.enabled = !t.enabled; setVideo(t.enabled); } }} className="rounded-full bg-gray-700 text-white p-3">{video ? <Video /> : <VideoOff />}</button>
              <button onClick={() => { const t = stream.current?.getAudioTracks()[0]; if (t) { t.enabled = !t.enabled; setAudio(t.enabled); } }} className="rounded-full bg-gray-700 text-white p-3">{audio ? <Mic /> : <MicOff />}</button>
              <button onClick={shareScreen} className="rounded-full bg-gray-700 text-white p-3" title="Screen share"><MonitorUp /></button>
            </div>
          </div>
        </section>

        <aside className="bg-white border rounded-xl min-h-0 flex flex-col overflow-hidden">
          <div className="border-b p-2 grid grid-cols-5 gap-1 text-xs">
            {(["chat", "goals", "notes", "resources", "board", "actions"] as const).map((t) => (
              <button key={t} onClick={() => setTab(t)} className={`rounded px-2 py-2 capitalize ${tab === t ? "bg-violet-600 text-white" : "bg-gray-50"}`}>{t}</button>
            ))}
          </div>

          {tab === "chat" && <>
            <div className="flex-1 overflow-auto p-3 space-y-3">
              {messages.map((m, i) => <div key={m.id || i} className={`p-3 rounded-xl text-sm ${m.kind === "system" ? "mx-auto text-center italic text-gray-500" : m.sender_id === user?.id ? "ml-auto bg-violet-600 text-white max-w-[90%]" : "bg-gray-100 max-w-[90%]"}`}>{m.message}</div>)}
            </div>
            <form onSubmit={chat} className="p-3 border-t flex gap-2"><textarea rows={2} value={text} onChange={(e) => setText(e.target.value)} className="flex-1 min-w-0 bg-gray-50 p-2 rounded-lg" placeholder="Message or code snippet..." /><button className="p-2 bg-violet-600 text-white rounded-lg"><Send size={17} /></button></form>
          </>}

          {tab === "goals" && <div className="flex-1 overflow-auto p-3 space-y-3">
            <form onSubmit={addGoal} className="flex gap-2"><input value={goalTitle} onChange={(e) => setGoalTitle(e.target.value)} className="flex-1 border rounded-lg p-2" placeholder="Add a goal..." /><button className="bg-violet-600 text-white rounded-lg px-3">Add</button></form>
            {goals.map((g) => <button key={g.id} onClick={() => toggleGoal(g)} className="w-full text-left border rounded-xl p-3 flex gap-2 items-start"><CheckSquare size={16} className={g.status === "done" ? "text-green-600 mt-0.5" : "text-gray-400 mt-0.5"} /><span className={g.status === "done" ? "line-through text-gray-500" : ""}>{g.title}</span></button>)}
            {!goals.length && <p className="text-sm text-gray-500">Track learning goals for this session.</p>}
          </div>}

          {tab === "notes" && <div className="flex-1 overflow-auto p-3 space-y-3">
            <form onSubmit={addNote} className="space-y-2"><textarea value={noteText} onChange={(e) => setNoteText(e.target.value)} className="w-full border rounded-lg p-2 min-h-24" placeholder="Session notes..." /><button className="bg-violet-600 text-white rounded-lg px-3 py-2">Save note</button></form>
            {notes.map((n) => <div key={n.id} className="border rounded-xl p-3 text-sm"><div className="text-xs text-gray-500 mb-1">{new Date(n.created_at).toLocaleString()}</div>{n.content}</div>)}
          </div>}

          {tab === "resources" && <div className="flex-1 overflow-auto p-3 space-y-3">
            <form onSubmit={addResource} className="space-y-2"><input value={resourceTitle} onChange={(e) => setResourceTitle(e.target.value)} className="w-full border rounded-lg p-2" placeholder="Resource title" /><input value={resourceUrl} onChange={(e) => setResourceUrl(e.target.value)} className="w-full border rounded-lg p-2" placeholder="https://..." /><button className="bg-violet-600 text-white rounded-lg px-3 py-2">Add resource</button></form>
            {resources.map((r) => <a key={r.id} href={r.url} target="_blank" rel="noopener noreferrer" className="block border rounded-xl p-3 text-sm hover:border-violet-300"><div className="font-medium">{r.title}</div><div className="text-xs text-gray-500 break-all">{r.url}</div></a>)}
          </div>}

          {tab === "actions" && <div className="flex-1 overflow-auto p-3 space-y-3">
            <form onSubmit={addActionItem} className="flex gap-2"><input value={actionTitle} onChange={(e) => setActionTitle(e.target.value)} className="flex-1 border rounded-lg p-2" placeholder="Add action item..." /><button className="bg-violet-600 text-white rounded-lg px-3">Add</button></form>
            {actionItems.map((a) => <button key={a.id} onClick={() => toggleAction(a)} className="w-full text-left border rounded-xl p-3 flex gap-2 items-start"><CheckSquare size={16} className={a.is_done ? "text-green-600 mt-0.5" : "text-gray-400 mt-0.5"} /><span className={a.is_done ? "line-through text-gray-500" : ""}>{a.title}</span></button>)}
            {!actionItems.length && <p className="text-sm text-gray-500">Track post-session follow-ups and next steps.</p>}
            <button onClick={exportSession} className="w-full border rounded-lg px-3 py-2 text-sm">Export session summary (JSON)</button>
          </div>}

          {tab === "board" && <div className="flex-1 overflow-auto p-3 space-y-3">
            <div className="flex justify-between items-center"><p className="text-sm text-gray-600">Shared whiteboard</p><button onClick={clearBoard} className="text-sm border rounded px-2 py-1 flex items-center gap-1"><Eraser size={14}/> Clear</button></div>
            <canvas ref={board} width={320} height={420} onMouseDown={startDraw} onMouseMove={moveDraw} onMouseUp={endDraw} onMouseLeave={endDraw} className="w-full border rounded-xl bg-white touch-none" />
            <p className="text-xs text-gray-500">Draw with mouse/trackpad. Strokes sync live.</p>
          </div>}

          <div className="border-t p-3">
            <details>
              <summary className="cursor-pointer text-sm font-medium flex items-center gap-2"><Star size={14} /> Leave a review</summary>
              <form onSubmit={submitReview} className="mt-3 space-y-2">
                <select value={reviewRating} onChange={(e) => setReviewRating(Number(e.target.value))} className="w-full border rounded-lg p-2">{[5,4,3,2,1].map((n) => <option key={n} value={n}>{n} star{n>1?"s":""}</option>)}</select>
                <textarea value={reviewComment} onChange={(e) => setReviewComment(e.target.value)} className="w-full border rounded-lg p-2 min-h-20" placeholder="What went well?" />
                <button className="bg-gray-900 text-white rounded-lg px-3 py-2 text-sm">Submit review</button>
              </form>
            </details>
          </div>
        </aside>
      </div>
      {error && <p className="fixed bottom-2 left-1/2 -translate-x-1/2 bg-white shadow p-3 rounded text-red-600 z-20">{error}</p>}
    </main>
  );
}
