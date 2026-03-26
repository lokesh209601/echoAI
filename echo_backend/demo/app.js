const userIdEl = document.getElementById("userId");
const startBtn = document.getElementById("startBtn");
const stopBtn = document.getElementById("stopBtn");
const refreshBtn = document.getElementById("refreshBtn");
const statusEl = document.getElementById("status");
const latestResultEl = document.getElementById("latestResult");
const outputAudioEl = document.getElementById("outputAudio");
const entriesListEl = document.getElementById("entriesList");

let mediaRecorder = null;
let ws = null;
let stream = null;
let chunksSent = 0;
let replyAudioChunks = [];

function setStatus(text) {
  statusEl.textContent = text;
}

function apiBase() {
  return `${location.protocol}//${location.host}`;
}

function wsBase() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  return `${proto}://${location.host}`;
}

function renderResult(result) {
  latestResultEl.textContent = JSON.stringify(result, null, 2);
  if (result.response_audio_url) {
    const src = result.response_audio_url.startsWith("http")
      ? result.response_audio_url
      : `${apiBase()}${result.response_audio_url}`;
    outputAudioEl.src = src;
    outputAudioEl.play().catch(() => {});
  } else {
    outputAudioEl.removeAttribute("src");
    outputAudioEl.load();
  }
}

async function fetchEntries() {
  const userId = Number(userIdEl.value || "1");
  const resp = await fetch(`${apiBase()}/api/v1/journal/entries?user_id=${userId}`);
  if (!resp.ok) {
    setStatus(`Failed to load entries: ${resp.status}`);
    return;
  }
  const data = await resp.json();
  renderEntries(data.entries || []);
}

function renderEntries(entries) {
  entriesListEl.innerHTML = "";
  if (!entries.length) {
    entriesListEl.textContent = "No entries found.";
    return;
  }

  for (const entry of entries) {
    const card = document.createElement("button");
    card.type = "button";
    card.className = "entry";
    card.innerHTML = `
      <strong>${entry.title || "Untitled"}</strong>
      <small>${new Date(entry.created_at).toLocaleString()} | emotion: ${entry.dominant_emotion || "n/a"}</small>
    `;
    card.addEventListener("click", async () => {
      const userId = Number(userIdEl.value || "1");
      const resp = await fetch(`${apiBase()}/api/v1/journal/entries/${entry.id}?user_id=${userId}`);
      if (!resp.ok) {
        setStatus(`Failed to load entry ${entry.id}: ${resp.status}`);
        return;
      }
      const full = await resp.json();
      latestResultEl.textContent = JSON.stringify(full, null, 2);
    });
    entriesListEl.appendChild(card);
  }
}

async function startRecording() {
  const userId = Number(userIdEl.value || "1");
  if (!Number.isInteger(userId) || userId <= 0) {
    setStatus("Enter a valid user ID.");
    return;
  }

  stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  ws = new WebSocket(`${wsBase()}/api/v1/journal/ws/journal`);
  ws.binaryType = "arraybuffer";
  chunksSent = 0;
  replyAudioChunks = [];

  ws.onopen = () => setStatus("WebSocket connected. Recording...");
  ws.onmessage = (event) => {
    if (typeof event.data !== "string") {
      const bytes = event.data instanceof ArrayBuffer ? event.data : null;
      if (bytes) {
        replyAudioChunks.push(new Uint8Array(bytes));
        setStatus(`Receiving AI audio... chunks: ${replyAudioChunks.length}`);
      }
      return;
    }

    try {
      const msg = JSON.parse(event.data);
      if (msg.status === "transcribed") {
        latestResultEl.textContent = JSON.stringify({ transcript: msg.transcript }, null, 2);
        setStatus("Transcript ready. AI is speaking...");
      } else if (msg.status === "reply_complete") {
        if (replyAudioChunks.length > 0) {
          const blob = new Blob(replyAudioChunks, { type: "audio/wav" });
          const url = URL.createObjectURL(blob);
          outputAudioEl.src = url;
          outputAudioEl.play().catch(() => {});
        }
        setStatus("AI reply complete. Saving diary in background...");
        setTimeout(() => fetchEntries().catch(() => {}), 1200);
      } else if (msg.status === "reset") {
        setStatus("Stream reset.");
      } else if (msg.status === "noop") {
        setStatus(msg.message || "No-op message from server.");
      } else if (msg.detail) {
        setStatus(`Server error: ${msg.detail}`);
      }
    } catch {
      setStatus("Received non-JSON text message.");
    }
  };
  ws.onerror = () => setStatus("WebSocket error.");
  ws.onclose = () => setStatus("WebSocket closed.");

  const mimeType = MediaRecorder.isTypeSupported("audio/webm;codecs=opus")
    ? "audio/webm;codecs=opus"
    : "audio/webm";
  mediaRecorder = new MediaRecorder(stream, { mimeType });

  mediaRecorder.ondataavailable = async (event) => {
    if (!event.data || event.data.size === 0 || !ws || ws.readyState !== WebSocket.OPEN) {
      return;
    }
    try {
      const buffer = await event.data.arrayBuffer();
      ws.send(buffer);
      chunksSent += 1;
      setStatus(`Streaming mic audio... chunks: ${chunksSent}`);
    } catch (err) {
      setStatus(`Chunk send error: ${String(err)}`);
    }
  };

  mediaRecorder.onstop = () => {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(
        JSON.stringify({
          action: "stop_speaking",
          user_id: userId,
          filename: "recording.webm",
          content_type: "audio/webm",
        }),
      );
      setStatus("Upload complete. Waiting for streamed AI audio...");
    }
    if (stream) {
      stream.getTracks().forEach((t) => t.stop());
    }
  };

  mediaRecorder.start(300);
  startBtn.disabled = true;
  stopBtn.disabled = false;
}

function stopRecording() {
  if (mediaRecorder && mediaRecorder.state !== "inactive") {
    mediaRecorder.stop();
  }
  startBtn.disabled = false;
  stopBtn.disabled = true;
}

startBtn.addEventListener("click", () => {
  startRecording().catch((err) => setStatus(`Mic start failed: ${String(err)}`));
});
stopBtn.addEventListener("click", stopRecording);
refreshBtn.addEventListener("click", () => fetchEntries().catch((err) => setStatus(`Refresh failed: ${String(err)}`)));

fetchEntries().catch(() => {});
