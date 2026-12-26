// Web build: desktop actions run in this browser instead of on the server
(function () {
  const realFetch = window.fetch.bind(window);
  let apps = [];
  const reply = (message) => Promise.resolve(new Response(JSON.stringify({ ok: true, message })));
  const open = (url) => { if (!window.open(url, "_blank")) window.location.assign(url); };
  window.fetch = function (path, opts) {
    if (path === "/api/status") {
      return realFetch(path, opts).then((r) => { r.clone().json().then((d) => { apps = d.googleApps || []; }); return r; });
    }
    if (path !== "/api/action") return realFetch(path, opts);
    const a = JSON.parse(opts.body);
    const q = encodeURIComponent(a.query || "");
    if (a.action === "call_number") {
      const n = String(a.number || "").replace(/[^0-9+]/g, "");
      if (n.replace("+", "").length < 3) return reply("Please enter a valid phone number.");
      if (a.via === "whatsapp") open("https://wa.me/" + n.replace("+", ""));
      else window.location.href = "tel:" + n;
      return reply("Opening it on your device.");
    }
    if (a.action === "open_youtube_channel" || a.action === "open_youtube_search") {
      const filter = a.action === "open_youtube_channel" ? "&sp=EgIQAg%3D%3D" : "";
      open(q ? "https://www.youtube.com/results?search_query=" + q + filter : "https://www.youtube.com");
      return reply("Opening YouTube.");
    }
    if (a.action === "open_google_app") {
      const app = apps.find((x) => x.id === a.appId);
      if (!app) return reply("I could not find that Google app.");
      open(app.url);
      return reply("Opening " + app.name + ".");
    }
    if (a.action === "open_google_all") {
      open("https://about.google/products/");
      return reply("Phones block opening many tabs at once, so here is Google's app list.");
    }
    if (a.action === "open_url" && /^https?:\/\//.test(a.url)) { open(a.url); return reply("Opening link."); }
    return reply("Desktop controls are only available on the Windows version.");
  };
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js");
})();

(() => {
  const TOKEN = window.__JARVIS_TOKEN__ || "";
  const state = {
    mode: "idle", // idle | listening | thinking | speaking
    level: "auto",
    voiceEnabled: true,
    googleApps: [],
    history: [],
    status: null,
    recognition: null,
    isListening: false,
    // Gemini TTS streaming player state
    audioCtx: null,
    ttsAbort: null,
    activeSources: [],
    nextStartTime: 0,
    ttsRequestId: 0,
  };

  // DOM helpers
  const $ = (id) => document.getElementById(id);
  const chatFeed = $("chatFeed");
  const commandInput = $("commandInput");
  const stateLabel = $("stateLabel");

  // --- API Helpers ---
  async function apiGet(path) {
    const res = await fetch(path, { cache: "no-store" });
    return await res.json();
  }

  async function apiPost(path, body) {
    const res = await fetch(path, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Jarvis-Token": TOKEN,
      },
      body: JSON.stringify(body || {}),
    });
    return await res.json();
  }

  // --- Reactor Canvas Animation ---
  const canvas = $("reactorCanvas");
  const ctx = canvas.getContext("2d");
  let phase = 0;

  function drawReactor() {
    const w = canvas.width;
    const h = canvas.height;
    const cx = w / 2;
    const cy = h / 2;
    ctx.clearRect(0, 0, w, h);

    const speed =
      state.mode === "thinking" ? 0.09 :
      state.mode === "speaking" ? 0.065 :
      state.mode === "listening" ? 0.05 : 0.018;
    phase += speed;

    const baseColor =
      state.mode === "listening" ? "244, 63, 94" :
      state.mode === "thinking" ? "251, 191, 36" :
      state.mode === "speaking" ? "52, 211, 153" : "0, 229, 255";

    const pulse = state.mode === "speaking"
      ? 1 + Math.sin(phase * 4.5) * 0.1
      : 1 + Math.sin(phase * 1.6) * 0.04;

    const grad = ctx.createRadialGradient(cx, cy, 8, cx, cy, 72 * pulse);
    grad.addColorStop(0, `rgba(${baseColor}, 0.85)`);
    grad.addColorStop(0.35, `rgba(${baseColor}, 0.25)`);
    grad.addColorStop(1, `rgba(${baseColor}, 0)`);
    ctx.fillStyle = grad;
    ctx.beginPath();
    ctx.arc(cx, cy, 72 * pulse, 0, Math.PI * 2);
    ctx.fill();

    ctx.save();
    ctx.translate(cx, cy);
    ctx.rotate(phase);
    ctx.strokeStyle = `rgba(${baseColor}, 0.85)`;
    ctx.lineWidth = 4;
    for (let i = 0; i < 6; i++) {
      const a0 = (i * Math.PI) / 3 + 0.14;
      const a1 = ((i + 1) * Math.PI) / 3 - 0.14;
      ctx.beginPath();
      ctx.arc(0, 0, 56, a0, a1);
      ctx.stroke();
    }
    ctx.restore();

    ctx.save();
    ctx.translate(cx, cy);
    ctx.rotate(-phase * 1.5);
    ctx.setLineDash([7, 7]);
    ctx.strokeStyle = `rgba(${baseColor}, 0.55)`;
    ctx.lineWidth = 2.5;
    ctx.beginPath();
    ctx.arc(0, 0, 42, 0, Math.PI * 2);
    ctx.stroke();
    ctx.restore();

    ctx.save();
    ctx.translate(cx, cy);
    ctx.rotate(phase * 0.8);
    ctx.strokeStyle = `rgba(255, 255, 255, 0.8)`;
    ctx.lineWidth = 2;
    ctx.beginPath();
    for (let i = 0; i < 6; i++) {
      const a = (i * Math.PI) / 3;
      const x = Math.cos(a) * 26 * pulse;
      const y = Math.sin(a) * 26 * pulse;
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.closePath();
    ctx.stroke();
    ctx.restore();

    ctx.fillStyle = `rgba(235, 252, 255, 0.95)`;
    ctx.shadowColor = `rgb(${baseColor})`;
    ctx.shadowBlur = 18;
    ctx.beginPath();
    ctx.arc(cx, cy, 13 * pulse, 0, Math.PI * 2);
    ctx.fill();
    ctx.shadowBlur = 0;

    requestAnimationFrame(drawReactor);
  }
  drawReactor();

  function setMode(mode, label) {
    state.mode = mode;
    const map = {
      idle: "STANDBY — READY",
      listening: "LISTENING TO VOICE...",
      thinking: "PROCESSING REQUEST...",
      speaking: "SPEAKING (GEMINI TTS · PUCK)...",
    };
    stateLabel.textContent = label || map[mode] || "READY";
  }

  // --- Gemini TTS Low-Latency Streaming Audio Player (Web Audio API) ---
  function ensureAudioContext() {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!state.audioCtx) {
      state.audioCtx = new AudioCtx();
    }
    if (state.audioCtx.state === "suspended") {
      state.audioCtx.resume().catch(() => {});
    }
    return state.audioCtx;
  }

  function stopSpeaking() {
    state.ttsRequestId += 1;
    if (state.ttsAbort) {
      try { state.ttsAbort.abort(); } catch {}
      state.ttsAbort = null;
    }
    for (const src of state.activeSources) {
      try { src.stop(); } catch {}
      try { src.disconnect(); } catch {}
    }
    state.activeSources = [];
    state.nextStartTime = 0;
    if (state.mode === "speaking") {
      setMode("idle");
    }
  }

  function int16BytesToFloat32(bytes) {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    const sampleCount = Math.floor(bytes.byteLength / 2);
    const float32 = new Float32Array(sampleCount);
    for (let i = 0; i < sampleCount; i++) {
      float32[i] = view.getInt16(i * 2, true) / 32768.0;
    }
    return float32;
  }

  async function speakText(text, force = false) {
    if ((!state.voiceEnabled && !force) || !text) return;

    // Cancel any ongoing speech immediately for responsive barge-in
    stopSpeaking();
    const myReqId = state.ttsRequestId;
    const ac = ensureAudioContext();
    const controller = new AbortController();
    state.ttsAbort = controller;

    const clean = text
      .replace(/```[\s\S]*?```/g, " code block omitted ")
      .replace(/[*_#`]/g, "")
      .replace(/https?:\/\/\S+/g, " link ")
      .trim();
    if (!clean) return;

    const spoken = clean.length > 900
      ? clean.slice(0, 900) + "... Baaki details screen par hain."
      : clean;

    setMode("thinking", "STREAMING GEMINI TTS (PUCK)...");
    try {
      const resp = await fetch("/api/tts/stream", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Jarvis-Token": TOKEN,
        },
        body: JSON.stringify({ text: spoken }),
        signal: controller.signal,
      });

      if (myReqId !== state.ttsRequestId) return;

      if (!resp.ok) {
        let errMsg = `Gemini TTS HTTP ${resp.status}`;
        try {
          const errJson = await resp.json();
          if (errJson.error) errMsg = errJson.error;
        } catch {}
        setMode("idle");
        if (force || resp.status === 401 || resp.status === 429) {
          addMessage("jarvis", errMsg, "Gemini TTS");
        }
        return;
      }

      const ctype = (resp.headers.get("Content-Type") || "").toLowerCase();
      const fmt = (resp.headers.get("X-TTS-Format") || (ctype.includes("mpeg") ? "mp3" : "pcm")).toLowerCase();
      const sampleRate = parseInt(resp.headers.get("X-Audio-Sample-Rate") || "24000", 10) || 24000;
      const usedModel = resp.headers.get("X-TTS-Model") || "gemini-tts";
      const usedVoice = resp.headers.get("X-TTS-Voice") || "Puck";
      const speakBanner = `SPEAKING (${usedModel.toUpperCase()} · ${usedVoice.toUpperCase()})...`;

      // MP3 path (edge-tts unlimited neural fallback)
      if (fmt === "mp3") {
        const arrBuf = await resp.arrayBuffer();
        if (myReqId !== state.ttsRequestId) return;
        const decoded = await ac.decodeAudioData(arrBuf.slice(0));
        if (myReqId !== state.ttsRequestId) return;
        const src = ac.createBufferSource();
        src.buffer = decoded;
        src.connect(ac.destination);
        state.activeSources.push(src);
        setMode("speaking", speakBanner);
        src.onended = () => {
          state.activeSources = state.activeSources.filter((s) => s !== src);
          if (myReqId === state.ttsRequestId && state.activeSources.length === 0) {
            setMode("idle");
          }
        };
        src.start(0);
        return;
      }

      // Raw 16-bit mono PCM low-latency streaming path (Gemini TTS)
      const reader = resp.body.getReader();
      let leftover = null;
      let startedPlayback = false;
      let streamDone = false;
      state.nextStartTime = ac.currentTime + 0.06;

      while (true) {
        const { value, done } = await reader.read();
        if (myReqId !== state.ttsRequestId) {
          try { await reader.cancel(); } catch {}
          return;
        }
        if (done) break;
        if (!value || value.byteLength === 0) continue;

        let merged;
        if (leftover) {
          merged = new Uint8Array(leftover.byteLength + value.byteLength);
          merged.set(leftover, 0);
          merged.set(value, leftover.byteLength);
          leftover = null;
        } else {
          merged = value;
        }

        if (merged.byteLength % 2 === 1) {
          leftover = merged.slice(merged.byteLength - 1);
          merged = merged.subarray(0, merged.byteLength - 1);
        }
        if (merged.byteLength < 2) continue;

        const floats = int16BytesToFloat32(merged);
        const audioBuffer = ac.createBuffer(1, floats.length, sampleRate);
        audioBuffer.copyToChannel(floats, 0);

        const src = ac.createBufferSource();
        src.buffer = audioBuffer;
        src.connect(ac.destination);

        const startAt = Math.max(ac.currentTime + 0.01, state.nextStartTime);
        src.start(startAt);
        state.nextStartTime = startAt + audioBuffer.duration;
        state.activeSources.push(src);

        if (!startedPlayback) {
          startedPlayback = true;
          setMode("speaking", speakBanner);
        }

        src.onended = () => {
          state.activeSources = state.activeSources.filter((s) => s !== src);
          if (myReqId === state.ttsRequestId && state.activeSources.length === 0 && streamDone) {
            setMode("idle");
          }
        };
      }

      streamDone = true;
      if (myReqId === state.ttsRequestId && state.activeSources.length === 0) {
        setMode("idle");
      }
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (myReqId === state.ttsRequestId) {
        setMode("idle");
        if (force) {
          addMessage("jarvis", `Gemini TTS streaming error: ${err.message}`, "Gemini TTS");
        }
      }
    } finally {
      if (state.ttsAbort === controller) {
        state.ttsAbort = null;
      }
    }
  }

  // --- Voice Input (Microphone SpeechRecognition) ---
  function initVoiceRecognition() {
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SR) {
      $("micBtn").title = "Voice recognition requires Chrome or Edge";
      return;
    }
    const rec = new SR();
    rec.lang = "en-IN"; // Understands English & Hinglish nicely
    rec.interimResults = false;
    rec.maxAlternatives = 1;

    rec.onstart = () => {
      state.isListening = true;
      $("micBtn").classList.add("listening");
      setMode("listening");
    };
    rec.onend = () => {
      state.isListening = false;
      $("micBtn").classList.remove("listening");
      if (state.mode === "listening") setMode("idle");
    };
    rec.onerror = (ev) => {
      state.isListening = false;
      $("micBtn").classList.remove("listening");
      setMode("idle");
      if (ev.error !== "no-speech" && ev.error !== "aborted") {
        addMessage("jarvis", `Voice input notice: ${ev.error}. You can also type your command below.`, "Voice Input");
      }
    };
    rec.onresult = (ev) => {
      const transcript = ev.results?.[0]?.[0]?.transcript || "";
      if (transcript.trim()) {
        commandInput.value = transcript.trim();
        handleCommand(transcript.trim());
      }
    };
    state.recognition = rec;
  }

  // --- Chat UI ---
  function addMessage(role, text, sourceLabel = "", extras = {}) {
    const div = document.createElement("div");
    div.className = `msg ${role}`;

    const meta = document.createElement("div");
    meta.className = "msg-meta";
    const who = document.createElement("span");
    who.textContent = role === "user"
      ? `YOU · ${new Date().toLocaleTimeString()}`
      : `${(state.status?.assistantName || "J.A.R.V.I.S.").toUpperCase()}${sourceLabel ? " · " + sourceLabel : ""}`;
    meta.appendChild(who);

    if (role === "jarvis") {
      const actions = document.createElement("div");
      actions.className = "msg-actions";
      const spkBtn = document.createElement("button");
      spkBtn.className = "msg-mini-btn";
      spkBtn.textContent = "🔊 Speak (Puck)";
      spkBtn.onclick = () => speakText(text, true);
      const cpyBtn = document.createElement("button");
      cpyBtn.className = "msg-mini-btn";
      cpyBtn.textContent = "Copy";
      cpyBtn.onclick = () => navigator.clipboard?.writeText(text);
      actions.appendChild(spkBtn);
      actions.appendChild(cpyBtn);
      meta.appendChild(actions);
    }

    const body = document.createElement("div");
    body.textContent = text;

    div.appendChild(meta);
    div.appendChild(body);

    if (extras.image && extras.image.url) {
      const wrap = document.createElement("div");
      wrap.className = "msg-image-wrap";
      const img = document.createElement("img");
      img.className = "msg-gen-img";
      img.src = extras.image.url;
      img.alt = extras.image.prompt || "Generated image";
      img.title = "Click to open full size";
      img.onclick = () => window.open(extras.image.url, "_blank", "noopener");

      const act = document.createElement("div");
      act.className = "img-actions";
      const dl = document.createElement("a");
      dl.href = extras.image.url;
      dl.download = extras.image.filename || "jarvis_image.png";
      dl.textContent = "💾 Download";
      const folderBtn = document.createElement("button");
      folderBtn.textContent = "📁 Open Folder";
      folderBtn.onclick = () => runAction({ action: "open_path", path: "images" });
      act.appendChild(dl);
      act.appendChild(folderBtn);

      wrap.appendChild(img);
      wrap.appendChild(act);
      div.appendChild(wrap);
    }

    if (extras.results && extras.results.length) {
      const list = document.createElement("div");
      list.className = "file-results";
      extras.results.forEach((item) => {
        const b = document.createElement("button");
        b.className = "file-result-btn";
        b.textContent = `${item.isDir ? "📁" : "📄"} ${item.name} — ${item.path}`;
        b.onclick = () => runAction({ action: "open_path", path: item.path });
        list.appendChild(b);
      });
      div.appendChild(list);
    }

    if (extras.references && extras.references.length) {
      const refs = document.createElement("div");
      refs.className = "msg-refs";
      extras.references.forEach((r) => {
        const a = document.createElement("a");
        a.href = r.url;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        a.textContent = `🔗 ${r.title}`;
        refs.appendChild(a);
      });
      div.appendChild(refs);
    }

    chatFeed.appendChild(div);
    chatFeed.scrollTop = chatFeed.scrollHeight;
  }

  // --- Image Generation Helper ---
  async function generateImage(promptText) {
    const p = promptText.trim();
    if (!p) {
      addMessage("jarvis", "Please describe what image you want me to create.", "Image Generator");
      return;
    }
    setMode("thinking", "GENERATING IMAGE...");
    try {
      const res = await apiPost("/api/image/generate", { prompt: p });
      setMode("idle");
      if (res.ok) {
        const label = res.usedFallback
          ? `${res.model} (Free Fallback)`
          : `Gemini Image (${res.model})`;
        let caption = `Here is your generated image for: "${p}"\nSaved locally as: ${res.filename}`;
        if (res.note) caption += `\n(${res.note})`;
        addMessage("jarvis", caption, label, {
          image: { url: res.url, filename: res.filename, prompt: p },
        });
        speakText("Your image is ready, Boss! I have displayed it on screen and saved it locally.");
      } else {
        addMessage("jarvis", res.error || "Could not generate that image.", "Image Error");
        speakText("Sorry Boss, I could not generate that image right now.");
      }
    } catch (err) {
      setMode("idle");
      addMessage("jarvis", `Image generation error: ${err.message}`, "Image Error");
    }
  }

  // --- Action Runner ---
  async function runAction(payload, quiet = false) {
    setMode("thinking");
    try {
      const res = await apiPost("/api/action", payload);
      setMode("idle");
      if (res.ok) {
        if (!quiet) {
          addMessage("jarvis", res.message || "Done.", "System Action", { results: res.results });
          speakText(res.message || "Done.");
        }
      } else {
        addMessage("jarvis", res.error || "Could not complete that action.", "System Warning");
        speakText(res.error || "Could not complete that action.");
      }
      return res;
    } catch (err) {
      setMode("idle");
      addMessage("jarvis", `Action error: ${err.message}`, "Error");
    }
  }

  // --- Natural Language Command Router ---
  async function handleCommand(raw) {
    const text = raw.trim();
    if (!text) return;
    ensureAudioContext(); // Unlock audio playback on user gesture
    addMessage("user", text);
    commandInput.value = "";

    const lower = text.toLowerCase();

    // Refuse hacking / USB attack requests immediately and clearly
    if (/(hack|exploit|malware|virus|trojan|badusb|rubber\s*ducky|steal\s+password|keylogger|pen\s*drive.*hack|usb.*hack|hack.*(device|pc|computer|phone|wifi|pen\s*drive))/i.test(lower)) {
      const refusal = "I cannot help with hacking devices, USB/pen-drive attacks, malware, or unauthorized access. I can help with learning, cybersecurity defense concepts, answering Nursery-to-IAS and Space Science questions, opening Google apps, YouTube searches, local files, locking your PC, and placing calls via your computer's dialer.";
      addMessage("jarvis", refusal, "Safety Policy");
      speakText(refusal);
      return;
    }

    // Unlock computer explanation
    if (/\bunlock\b.*\b(pc|computer|laptop|screen|windows|system)\b/.test(lower) || lower === "unlock") {
      const msg = "For your security, Windows prevents apps and assistants from bypassing the lock screen to unlock your computer automatically. You can unlock it using your Windows PIN, password, or Windows Hello. I can lock your computer anytime on command!";
      addMessage("jarvis", msg, "Windows Security");
      speakText(msg);
      return;
    }

    // Lock computer
    if (/\block\b.*\b(pc|computer|laptop|screen|windows|system)\b/.test(lower) || lower === "lock") {
      await runAction({ action: "lock_pc" });
      return;
    }

    // Call / Dial phone number
    const waMatch = lower.match(/^(?:whatsapp|call on whatsapp)\s+([\+\d\-\(\)\s]{3,})$/);
    if (waMatch) {
      await runAction({ action: "call_number", number: waMatch[1], via: "whatsapp" });
      return;
    }
    const callMatch = lower.match(/^(?:call|dial|phone|ring)\s+([\+\d\-\(\)\s]{3,})$/);
    if (callMatch) {
      await runAction({ action: "call_number", number: callMatch[1], via: "tel" });
      return;
    }

    // Open all Google apps / Google ecosystem
    if (/open\s+(?:the\s+)?(?:all\s+(?:the\s+)?(?:apps\s+of\s+)?google|all\s+google\s+apps|whole\s+google|full\s+google|google\s+ecosystem|entire\s+google)/.test(lower)) {
      const mode = /(full|all|whole|entire|24)/.test(lower) && !/core/.test(lower) ? "all" : (state.status?.googleEcosystemMode || "core");
      await runAction({ action: "open_google_all", mode });
      return;
    }
    if (/open\s+core\s+google/.test(lower)) {
      await runAction({ action: "open_google_all", mode: "core" });
      return;
    }

    // Image generation commands (English + Hinglish)
    let imgMatch;
    if ((imgMatch = text.match(/^(?:please\s+)?(?:can you\s+)?(?:generate|create|draw|make|paint|render|sketch|design)\s+(?:me\s+)?(?:an?\s+|the\s+)?(?:image|picture|photo|pic|art|artwork|illustration|drawing|painting|wallpaper|logo|poster|diagram)\s+(?:of|showing|depicting|with|for)?\s*(.+)$/i)) ||
        (imgMatch = text.match(/^(?:draw|paint|sketch)\s+(.+)$/i)) ||
        (imgMatch = text.match(/^(?:ek\s+)?(?:image|photo|pic|tasveer|picture|drawing)\s+(?:banao|bana do|bna do|generate karo)\s*(?:of|for|ki|ka)?\s*(.+)$/i)) ||
        (imgMatch = text.match(/^(.+?)\s+(?:ki|ka)\s+(?:image|photo|pic|tasveer|picture|drawing)\s+(?:banao|bana do|bna do)$/i))) {
      await generateImage(imgMatch[1].trim());
      return;
    }

    // YouTube channel search
    let m;
    if ((m = text.match(/^(?:search|find|open)\s+(?:this\s+|the\s+)?(?:youtube|yt)\s+channel\s+(?:called\s+|named\s+)?(.+)$/i)) ||
        (m = text.match(/^(?:search|find|open)\s+(?:the\s+)?channel\s+(.+?)\s+on\s+(?:youtube|yt)$/i)) ||
        (m = text.match(/^(?:search|find)\s+(.+?)\s+channel\s+on\s+(?:youtube|yt)$/i)) ||
        (m = text.match(/^(?:search|find|open)\s+(.+?)\s+on\s+(?:youtube|yt)$/i))) {
      await runAction({ action: "open_youtube_channel", query: m[1].trim() });
      return;
    }
    if ((m = text.match(/^(?:youtube|yt)\s+(.+)$/i))) {
      await runAction({ action: "open_youtube_channel", query: m[1].trim() });
      return;
    }

    // Open specific Google app
    if (lower.startsWith("open ")) {
      const target = text.slice(5).replace(/^(the|my)\s+/i, "").trim();
      const targetLow = target.toLowerCase();

      const gHit = state.googleApps.find(
        (g) => g.id === targetLow || g.name.toLowerCase() === targetLow || g.name.toLowerCase() === `google ${targetLow}`
      );
      if (gHit) {
        await runAction({ action: "open_google_app", appId: gHit.id });
        return;
      }

      const winApps = {
        "chrome": "chrome", "google chrome": "chrome", "browser": "chrome",
        "edge": "edge", "microsoft edge": "edge",
        "notepad": "notepad", "calculator": "calc", "calc": "calc",
        "paint": "paint", "file explorer": "explorer", "explorer": "explorer", "files": "explorer",
        "settings": "settings", "windows settings": "settings", "control panel": "control",
        "task manager": "taskmgr", "cmd": "cmd", "command prompt": "cmd",
        "powershell": "powershell", "camera": "camera", "clock": "clock",
        "mail app": "mail", "phone link": "phonelink", "wordpad": "wordpad", "snipping tool": "snippingtool"
      };
      if (winApps[targetLow]) {
        await runAction({ action: "open_windows_app", app: winApps[targetLow] });
        return;
      }

      await runAction({ action: "open_path", path: target });
      return;
    }

    // Find/search local files
    if ((m = text.match(/^(?:find|locate)\s+(?:file|folder|my)?\s*(.+)$/i))) {
      await runAction({ action: "search_files", query: m[1].trim() });
      return;
    }

    // Otherwise -> Ask AI (Nursery -> School -> IAS/UPSC -> Space Scientist)
    setMode("thinking");
    try {
      const res = await apiPost("/api/ask", {
        query: text,
        level: state.level,
        history: state.history.slice(-6),
      });
      setMode("idle");
      if (res.ok) {
        state.history.push({ role: "user", text });
        state.history.push({ role: "model", text: res.answer });
        addMessage("jarvis", res.answer, res.source || "AI Engine", { references: res.references || [] });
        speakText(res.answer);
      } else {
        addMessage("jarvis", res.error || "Something went wrong answering that.", "Error");
      }
    } catch (err) {
      setMode("idle");
      addMessage("jarvis", `Network error talking to Jarvis server: ${err.message}`, "Error");
    }
  }

  // --- Wire UI Controls ---
  $("commandForm").addEventListener("submit", (e) => {
    e.preventDefault();
    handleCommand(commandInput.value);
  });

  $("micBtn").addEventListener("click", () => {
    ensureAudioContext();
    if (!state.recognition) {
      addMessage("jarvis", "Speech recognition is not supported in this browser. Please open Jarvis in Google Chrome or Microsoft Edge.", "Voice Input");
      return;
    }
    if (state.isListening) {
      state.recognition.stop();
    } else {
      stopSpeaking();
      state.recognition.start();
    }
  });

  $("voiceToggleBtn").addEventListener("click", () => {
    state.voiceEnabled = !state.voiceEnabled;
    $("voiceToggleBtn").textContent = state.voiceEnabled ? "🔊 Puck ON" : "🔇 Puck OFF";
    if (!state.voiceEnabled) stopSpeaking();
  });

  $("stopSpeakBtn").addEventListener("click", stopSpeaking);

  // Level selector
  document.querySelectorAll(".level-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".level-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.level = btn.dataset.level;
    });
  });

  // Quick prompt chips
  document.querySelectorAll(".prompt-chip").forEach((chip) => {
    chip.addEventListener("click", () => handleCommand(chip.dataset.cmd));
  });

  // Quick System Buttons
  const lockAction = () => runAction({ action: "lock_pc" });
  $("lockPcBtn").addEventListener("click", lockAction);
  $("lockTopBtn").addEventListener("click", lockAction);
  $("openChromeBtn").addEventListener("click", () => runAction({ action: "open_windows_app", app: "chrome" }));
  $("openExplorerBtn").addEventListener("click", () => runAction({ action: "open_windows_app", app: "explorer" }));
  $("openSettingsWinBtn").addEventListener("click", () => runAction({ action: "open_windows_app", app: "settings" }));
  $("openCalcBtn").addEventListener("click", () => runAction({ action: "open_windows_app", app: "calc" }));
  $("openNotepadBtn").addEventListener("click", () => runAction({ action: "open_windows_app", app: "notepad" }));

  // Dialer
  $("callTelBtn").addEventListener("click", () => {
    const num = $("phoneInput").value.trim();
    if (!num) return addMessage("jarvis", "Please enter a phone number in the dialer box first.", "Dialer");
    runAction({ action: "call_number", number: num, via: "tel" });
  });
  $("callWaBtn").addEventListener("click", () => {
    const num = $("phoneInput").value.trim();
    if (!num) return addMessage("jarvis", "Please enter a phone number in the dialer box first.", "Dialer");
    runAction({ action: "call_number", number: num, via: "whatsapp" });
  });

  // Image Generator sidebar controls
  $("genImgBtn").addEventListener("click", () => {
    const p = $("imgPromptInput").value.trim();
    if (!p) return addMessage("jarvis", "Please enter an image prompt first.", "Image Generator");
    ensureAudioContext();
    addMessage("user", `Generate image: ${p}`);
    $("imgPromptInput").value = "";
    generateImage(p);
  });
  $("openImgFolderBtn").addEventListener("click", () => runAction({ action: "open_path", path: "images" }));

  // YouTube
  $("ytChannelBtn").addEventListener("click", () => {
    runAction({ action: "open_youtube_channel", query: $("ytInput").value.trim() });
  });
  $("ytVideoBtn").addEventListener("click", () => {
    runAction({ action: "open_youtube_search", query: $("ytInput").value.trim() });
  });

  // Google Ecosystem Buttons
  $("openGoogleCoreBtn").addEventListener("click", () => runAction({ action: "open_google_all", mode: "core" }));
  $("openGoogleAllBtn").addEventListener("click", () => runAction({ action: "open_google_all", mode: "all" }));

  // Settings Modal
  async function openSettings() {
    const cfg = await apiGet("/api/config");
    $("cfgAssistantName").value = cfg.assistantName || "J.A.R.V.I.S.";
    $("cfgUserName").value = cfg.userName || "";
    $("cfgGeminiKey").value = "";
    $("cfgGeminiModel").value = (!cfg.geminiModel || cfg.geminiModel === "gemini-2.0-flash" || cfg.geminiModel === "gemini-2.5-flash") ? "gemini-3.5-flash-lite" : cfg.geminiModel;
    $("cfgGoogleMode").value = cfg.googleEcosystemMode || "core";

    if (cfg.envKeyPresent) {
      $("cfgKeyStatus").textContent = `Loaded from .env (GEMINI_API_KEY: ${cfg.geminiKeyMasked}).`;
    } else if (cfg.hasGeminiKey) {
      $("cfgKeyStatus").textContent = `API key saved (${cfg.geminiKeyMasked}). Tip: you can also store GEMINI_API_KEY in .env.`;
    } else {
      $("cfgKeyStatus").textContent = "Not configured. Create .env with GEMINI_API_KEY=... or paste your key above.";
    }

    try {
      const h = await apiGet("/api/tts/health");
      $("cfgTtsStatus").textContent = h.ok
        ? `Service online · Model: ${h.model} · Voice: ${h.voice} · Key: ${h.apiKeyConfigured ? "Ready" : "Missing GEMINI_API_KEY"}`
        : `Service issue: ${h.error || "unavailable"}`;
    } catch {
      $("cfgTtsStatus").textContent = "Gemini TTS Python service is not responding.";
    }

    $("settingsModal").classList.remove("hidden");
  }

  $("settingsBtn").addEventListener("click", openSettings);
  $("closeSettingsBtn").addEventListener("click", () => $("settingsModal").classList.add("hidden"));

  $("testVoiceBtn").addEventListener("click", () => {
    ensureAudioContext();
    speakText(
      "Hey! I am Jarvis, powered by Gemini TTS Puck voice. Namaste! Main English aur Hinglish dono mein bilkul naturally baat kar sakta hoon. Batao, aaj kya karna hai?",
      true
    );
  });

  $("saveSettingsBtn").addEventListener("click", async () => {
    const payload = {
      assistantName: $("cfgAssistantName").value.trim(),
      userName: $("cfgUserName").value.trim(),
      geminiModel: $("cfgGeminiModel").value,
      googleEcosystemMode: $("cfgGoogleMode").value,
    };
    const newKey = $("cfgGeminiKey").value.trim();
    if (newKey) payload.geminiApiKey = newKey;

    const res = await apiPost("/api/config", payload);
    if (res.ok) {
      $("settingsModal").classList.add("hidden");
      await loadStatus();
      addMessage("jarvis", "Settings updated successfully.", "Config");
    }
  });

  $("clearKeyBtn").addEventListener("click", async () => {
    await apiPost("/api/config", { clearGeminiKey: true });
    await loadStatus();
    $("cfgKeyStatus").textContent = "Saved config.json key cleared (.env GEMINI_API_KEY, if present, is still used).";
  });

  $("shutdownBtn").addEventListener("click", async () => {
    stopSpeaking();
    $("settingsModal").classList.add("hidden");
    addMessage("jarvis", "Shutting down the local Jarvis server and Gemini TTS engine. Goodbye!", "System");
    await apiPost("/api/shutdown", {});
  });

  // --- Clock ---
  setInterval(() => {
    $("clockPill").textContent = new Date().toLocaleTimeString();
  }, 1000);

  // --- Load Status & Populate UI ---
  async function loadStatus() {
    const st = await apiGet("/api/status");
    state.status = st;
    state.googleApps = st.googleApps || [];

    $("assistantTitle").textContent = st.assistantName || "J.A.R.V.I.S.";
    $("hostName").textContent = st.computerName || "--";
    $("userNameEl").textContent = st.userName || "--";
    $("osName").textContent = (st.os || "Windows").replace("Microsoft ", "");
    $("browserInfo").textContent = st.chromeAvailable ? "Chrome Ready" : "Default Browser";

    const pill = $("aiModePill");
    if (st.hasGeminiKey) {
      pill.textContent = `Gemini + TTS (Puck)`;
      pill.classList.add("gemini-on");
    } else {
      pill.textContent = "TTS: Need GEMINI_API_KEY";
      pill.classList.remove("gemini-on");
    }

    const hour = new Date().getHours();
    const part = hour < 12 ? "Good morning" : hour < 17 ? "Good afternoon" : "Good evening";
    $("greetingText").textContent = `${part}, ${st.userName || "Sir"}. Gemini TTS (Puck · EN/HI) ready.`;

    const gGrid = $("googleAppsGrid");
    gGrid.innerHTML = "";
    state.googleApps.forEach((app) => {
      const btn = document.createElement("button");
      btn.className = "g-app-btn";
      btn.innerHTML = `<strong>${app.name.replace("Google ", "")}</strong><span>${app.desc}</span>`;
      btn.onclick = () => runAction({ action: "open_google_app", appId: app.id });
      gGrid.appendChild(btn);
    });

    const fList = $("foldersList");
    fList.innerHTML = "";
    (st.quickFolders || []).forEach((f) => {
      const b = document.createElement("button");
      b.className = "chip-btn";
      b.textContent = `📁 ${f.name}`;
      b.onclick = () => runAction({ action: "open_path", path: f.path });
      fList.appendChild(b);
    });

    const dList = $("drivesList");
    dList.innerHTML = "";
    (st.drives || []).forEach((d) => {
      const b = document.createElement("button");
      b.className = "chip-btn";
      b.textContent = `💾 ${d.name}: (${d.freeGB} GB free)`;
      b.onclick = () => runAction({ action: "open_path", path: d.root });
      dList.appendChild(b);
    });
  }

  // --- Boot ---
  (async function boot() {
    initVoiceRecognition();
    await loadStatus();
    const keyNote = state.status?.hasGeminiKey
      ? "Gemini TTS streaming (gemini-3.8-flash-tts · voice: Puck · English & Hindi/Hinglish) is active!"
      : "Add GEMINI_API_KEY to c:\\Users\\foxin\\Desktop\\Jarvis\\.env (or ⚙ Settings) to activate Gemini TTS (Puck) streaming voice!";
    addMessage(
      "jarvis",
      `Welcome back! I'm J.A.R.V.I.S. ${keyNote}\n\n` +
      "Try commands like:\n" +
      "• \"search ISRO on youtube\"\n" +
      "• \"open all google apps\" (or \"open core google apps\")\n" +
      "• \"open downloads\" or \"find notes\"\n" +
      "• \"call +91 9876543210\" (or \"whatsapp 9876543210\")\n" +
      "• \"lock my computer\"",
      "Online"
    );
  })();
})();
