/* DJ 봇 웹 컨트롤러 — WebSocket으로 봇과 실시간 연결 */
(() => {
  "use strict";
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const store = {
    get(k, d) { try { const v = localStorage.getItem("dj." + k); return v === null ? d : v; } catch { return d; } },
    set(k, v) { try { localStorage.setItem("dj." + k, v); } catch {} },
  };
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmt = (sec) => {
    if (sec == null || !isFinite(sec)) return "LIVE";
    sec = Math.max(0, Math.floor(sec));
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    return h ? `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}` : `${m}:${String(s).padStart(2, "0")}`;
  };

  // ------------------------------------------------------------------ 상태
  let ws = null, retry = 0;
  let catalog = { fx: [], scenes: [], eq_labels: [], eq_presets: {} };
  let S = null;              // 마지막 서버 상태
  let posBase = null, posAt = 0;
  let tab = store.get("tab", "fx");
  let mode = store.get("mode", "latch");
  let size = store.get("size", "m");
  let kit = store.get("kit", "hiphop");
  let genre = store.get("genre", "all");
  const dragging = new Set(); // 사용자가 지금 만지고 있는 슬라이더
  const KEYS = "1234567890qwertyuiopasdfghjklzxcvbnm".split("");
  const LP_KEYS = "1234qwerasdfzxcv".split("");   // 4x4 런치패드 배치
  const keysFor = () => (tab === "lp" ? LP_KEYS : KEYS);

  // ------------------------------------------------------------------ 연결
  function connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ws`);
    ws.onopen = () => { retry = 0; $("#netBanner").hidden = true; };
    ws.onmessage = (ev) => {
      let m; try { m = JSON.parse(ev.data); } catch { return; }
      if (m.t === "hello") {
        catalog = m.catalog;
        if (!catalog.kits.some((k) => k.key === kit)) kit = catalog.kits[0]?.key;
        buildEq(); buildDJ(); renderPads(); warmKit();
      }
      else if (m.t === "kits") { catalog.kits = m.kits; $("#kitBar").dataset.sig = ""; renderPads(); }
      else if (m.t === "state") onState(m);
      else if (m.t === "toast") toast(m.msg, m.level);
      else if (m.t === "search") showResults(m.results);
      else if (m.t === "logs") addLogs(m.lines);
    };
    ws.onclose = (ev) => {
      $("#netBanner").hidden = false;
      if (ev.code === 1006 && retry > 3) $("#netBanner").textContent = "컨트롤러에 연결할 수 없어요. 봇 프로그램(콘솔 창)이 켜져 있는지 확인해 주세요.";
      setTimeout(connect, Math.min(5000, 400 * 2 ** retry++));
    };
  }
  function send(op, args = {}) {
    if (!ws || ws.readyState !== 1) { toast("컨트롤러와 연결이 끊겼어요.", "error"); return false; }
    ws.send(JSON.stringify({ op, ...args }));
    return true;
  }

  // ------------------------------------------------------------------ 토스트 / 로그
  function toast(msg, level = "ok") {
    const el = document.createElement("div");
    el.className = "toast " + (level === "error" ? "error" : "");
    el.textContent = msg;
    $("#toasts").append(el);
    setTimeout(() => el.remove(), level === "error" ? 5000 : 2600);
    while ($("#toasts").children.length > 4) $("#toasts").firstChild.remove();
  }
  function addLogs(lines) {
    const pre = $("#logs");
    const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 8;
    for (const [lv, tx] of lines) {
      const span = document.createElement("span");
      span.className = lv === "WARNING" ? "w" : (lv === "ERROR" || lv === "CRITICAL") ? "e" : "";
      span.textContent = tx + "\n";
      pre.append(span);
    }
    while (pre.childNodes.length > 400) pre.firstChild.remove();
    if (atBottom) pre.scrollTop = pre.scrollHeight;
  }

  // ------------------------------------------------------------------ 상태 반영
  function onState(st) {
    const prevTrack = S?.player?.current?.qid;
    S = st;
    renderBot(st.bot);
    renderGuilds(st);
    const p = st.player;
    if (p) {
      posBase = st.pos; posAt = performance.now();
      renderNow(p, prevTrack !== p.current?.qid);
      renderControls(p);
      renderQueue(p);
      renderVoice(st.voice, p);
      renderDJ(p.dj, st.recordings || []);
    } else {
      posBase = null;
      renderNow(null, true);
      renderQueue({ queue: [], queue_len: 0 });
      renderVoice([], null);
    }
    renderPads();
  }

  const STATUS_TEXT = { offline: "봇 꺼짐", starting: "봇 켜는 중…", online: "봇 켜짐", stopping: "끄는 중…", error: "오류" };
  function renderBot(b) {
    const pill = $("#botStatus");
    pill.className = "pill " + b.status;
    let txt = STATUS_TEXT[b.status] || b.status;
    if (b.status === "online" && b.user) txt = b.user;
    if (b.status === "error" && b.error) txt = b.error;
    pill.querySelector("span").textContent = txt;
    pill.title = b.error || txt;
    const pw = $("#botPower");
    const on = b.status === "online" || b.status === "starting";
    pw.textContent = on ? "봇 끄기" : "봇 켜기";
    pw.classList.toggle("on", on);
    pw.classList.toggle("accent", !on);
    pw.disabled = b.status === "stopping";
    const inv = $("#inviteBox");
    inv.hidden = !b.invite;
    if (b.invite) $("#inviteLink").href = b.invite;
    if (!b.has_token && !renderBot.asked) { renderBot.asked = true; openSettings(); }
  }

  function renderGuilds(st) {
    const sel = $("#guildSel");
    const sig = JSON.stringify(st.guilds.map((g) => [g.id, g.name])) + st.guild;
    if (sel.dataset.sig === sig) return;
    sel.dataset.sig = sig;
    sel.innerHTML = "";
    if (!st.guilds.length) {
      sel.append(new Option(st.bot.status === "online" ? "초대된 서버가 없어요 (설정 → 초대 링크)" : "봇을 켜면 서버가 보여요", ""));
      sel.disabled = true;
      return;
    }
    for (const g of st.guilds) sel.append(new Option(g.name, g.id, false, g.id === st.guild));
    sel.disabled = false;
  }

  function renderNow(p, changed) {
    const t = p?.current;
    const title = $("#npTitle"), vinyl = $("#vinyl"), cover = $("#cover");
    if (!t) {
      $("#npState").textContent = S?.bot?.status === "online" ? (p?.connected ? "대기 중" : "음성 채널 밖") : "봇 꺼짐";
      title.textContent = "아직 아무 곡도 없어요";
      title.removeAttribute("href");
      $("#npAuthor").textContent = "아래에서 노래를 검색하거나 링크를 넣어 보세요";
      cover.removeAttribute("src");
      vinyl.classList.remove("playing");
      $("#playBtn").textContent = "▶";
    } else {
      $("#npState").textContent = p.loading ? "불러오는 중…" : p.paused ? "일시정지" : "지금 재생 중";
      if (changed || title.textContent !== t.title) {
        title.textContent = t.title;
        if (t.link) title.href = t.link; else title.removeAttribute("href");
        $("#npAuthor").textContent = t.author || "";
        if (t.thumb) cover.src = t.thumb; else cover.removeAttribute("src");
      }
      vinyl.classList.toggle("playing", !p.paused && !p.loading);
      vinyl.style.animationDuration = (1.8 / Math.max(0.3, p.tempo || 1)).toFixed(2) + "s";
      $("#playBtn").textContent = p.paused ? "▶" : "⏸";
    }
    // 태그: 소스 + 켜진 이펙트
    const tags = [];
    if (t) tags.push(`<span class="tag">${t.source === "spotify" ? "Spotify→YouTube" : esc(t.source)}</span>`);
    if (p) {
      const e = p.effects;
      for (const k of e.active) { const f = catalog.fx.find((x) => x.key === k); if (f) tags.push(`<span class="tag fx">${f.emoji} ${esc(f.label)}</span>`); }
      if (Math.abs(e.speed - 1) > 1e-3) tags.push(`<span class="tag fx">⏩ ${e.speed.toFixed(2)}x</span>`);
      if (Math.abs(e.pitch) > 1e-3) tags.push(`<span class="tag fx">🎼 ${e.pitch > 0 ? "+" : ""}${e.pitch}</span>`);
    }
    $("#npTags").innerHTML = tags.join("");
    $("#progress").classList.toggle("live", !!t?.live);
  }

  function setRange(el, v) {
    if (dragging.has(el)) return;
    el.value = v;
    paintRange(el);
  }
  function paintRange(el) {
    const min = +el.min, max = +el.max;
    el.style.setProperty("--fill", ((+el.value - min) / (max - min)) * 100 + "%");
  }

  function renderControls(p) {
    setRange($("#vol"), p.volume); $("#volVal").textContent = (dragging.has($("#vol")) ? $("#vol").value : p.volume) + "%";
    setRange($("#xf"), p.crossfade);
    const xf = dragging.has($("#xf")) ? +$("#xf").value : p.crossfade;
    $("#xfVal").textContent = xf ? xf + "초" : "끔 (갭리스)";
    setRange($("#sfxVol"), p.sfx_volume); $("#sfxVal").textContent = p.sfx_volume + "%";
    const e = p.effects;
    for (const name of ["speed", "pitch", "bass", "treble"]) {
      const el = $(`[data-fx="${name}"]`);
      setRange(el, e[name]);
      showFxVal(name, dragging.has(el) ? +el.value : e[name]);
    }
    $$(".eq-band input").forEach((el, i) => { setRange(el, e.eq[i] ?? 0); paintEqBar(el); });
    const R = { off: "➡️ 반복 끔", queue: "🔁 전체 반복", track: "🔂 한 곡 반복" };
    $("#repeatBtn").textContent = R[p.repeat];
    $("#repeatBtn").classList.toggle("on", p.repeat !== "off");
    $("#autoBtn").classList.toggle("on", !!p.autoplay);
    $("#leaveBtn").disabled = !p.connected;
  }
  function showFxVal(name, v) {
    const el = $(`[data-fxval="${name}"]`);
    if (name === "speed") el.textContent = (+v).toFixed(2) + "x";
    else if (name === "pitch") el.textContent = (v > 0 ? "+" : "") + (+v) + "반음";
    else el.textContent = (v > 0 ? "+" : "") + (+v) + "dB";
  }

  // ------------------------------------------------------------------ 진행바 (부드럽게 보간)
  function curPos() {
    const p = S?.player;
    if (posBase == null || !p?.current) return null;
    if (p.paused || p.loading) return posBase;
    return posBase + ((performance.now() - posAt) / 1000) * (p.tempo || 1);
  }
  let seekDrag = null;
  function tick() {
    const p = S?.player, t = p?.current;
    const dur = t?.duration;
    let pos = seekDrag ?? curPos();
    if (pos != null && dur) pos = Math.min(pos, dur);
    const pct = pos != null && dur ? (pos / dur) * 100 : 0;
    $("#progFill").style.width = pct + "%";
    $("#progKnob").style.left = pct + "%";
    $("#tCur").textContent = t ? fmt(pos ?? 0) : "0:00";
    $("#tDur").textContent = t ? fmt(dur) : "0:00";
    requestAnimationFrame(tick);
  }
  (() => {
    const bar = $("#progress");
    const at = (ev) => {
      const r = bar.querySelector(".bar").getBoundingClientRect();
      const dur = S?.player?.current?.duration;
      return dur ? Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width)) * dur : null;
    };
    bar.addEventListener("pointerdown", (ev) => {
      if (!S?.player?.current?.duration) return;
      bar.setPointerCapture(ev.pointerId); seekDrag = at(ev);
    });
    bar.addEventListener("pointermove", (ev) => { if (seekDrag != null) seekDrag = at(ev); });
    const end = (ev) => {
      if (seekDrag == null) return;
      const v = at(ev) ?? seekDrag; seekDrag = null;
      posBase = v; posAt = performance.now();
      send("seek", { sec: v });
    };
    bar.addEventListener("pointerup", end);
    bar.addEventListener("pointercancel", () => { seekDrag = null; });
    bar.addEventListener("keydown", (ev) => {
      const pos = curPos(); if (pos == null) return;
      if (ev.key === "ArrowRight") send("seek", { sec: pos + 10 });
      if (ev.key === "ArrowLeft") send("seek", { sec: Math.max(0, pos - 10) });
    });
  })();

  // ------------------------------------------------------------------ 패드
  const HUES = [190, 300, 45, 140, 260, 10, 170, 330, 90, 220, 25, 280, 120, 350, 60, 200, 315, 150, 240, 0, 75, 205, 285];
  function padItems() {
    const p = S?.player;
    if (tab === "fx") return catalog.fx.map((f, i) => ({ kind: "fx", key: f.key, emoji: f.emoji, label: f.label, title: f.desc, rate: f.rate,
      on: !!p?.effects.active.includes(f.key), hue: HUES[i % HUES.length] }));
    if (tab === "lp") {
      const k = catalog.kits?.find((x) => x.key === kit);
      if (!k) return [];
      return k.pads.map((label, i) => ({ kind: "lp", key: String(i), emoji: "", label,
        hue: (k.hue + Math.floor(i / 4) * 22 + (i % 4) * 6) % 360, on: false }));
    }
    if (tab === "scene") {
      const hueOf = Object.fromEntries((catalog.genres || []).map((g) => [g.key, g.hue]));
      return catalog.scenes.filter((s) => genre === "all" || s.genre === genre).map((s) => {
        const [emoji, ...rest] = s.label.split(" ");
        return { kind: "scene", key: s.key, emoji, label: rest.join(" "), hue: hueOf[s.genre] ?? 200, on: p?.scene === s.key };
      });
    }
    if (tab === "sfx") return (p?.sfx || []).map((s, i) => {
      const m = s.label.match(/^(\S+)\s+(.*)$/);
      return { kind: "sfx", key: s.key, emoji: m ? m[1] : "🔈", label: m ? m[2] : s.label, hue: HUES[(i * 5 + 2) % HUES.length], on: false };
    });
    if (tab === "preset") {
      const items = (p?.presets || []).map((n, i) => ({ kind: "preset", key: n, emoji: "💾", label: n, hue: HUES[(i * 7 + 4) % HUES.length], on: false, del: true }));
      items.push({ kind: "add", key: "+", emoji: "＋", label: "지금 소리 저장", hue: 0 });
      return items;
    }
    return [];
  }
  function renderPads() {
    const grid = $("#padGrid");
    const isDJ = tab === "dj";
    grid.hidden = isDJ;
    $("#djDeck").hidden = !isDJ;
    $(".layout").classList.toggle("dj-mode", isDJ);   // PC: DJ 탭일 땐 가운데 칸을 넓게
    $("#sizeSeg").style.display = isDJ ? "none" : "";
    const items = isDJ ? [] : padItems();
    renderKitBar();
    const sig = tab + "|" + kit + "|" + genre + "|" + mode + "|" + items.map((x) => x.key + ":" + x.label).join("|");
    if (grid.dataset.sig !== sig) {
      grid.dataset.sig = sig;
      grid.className = "pad-grid size-" + size + (tab === "lp" ? " lp" : "");
      const KEYS = keysFor();
      grid.innerHTML = "";
      if (!items.length) {
        grid.innerHTML = `<p class="empty">${tab === "sfx" ? "봇을 켜고 서버를 고르면 효과음 패드가 나와요." : "아직 없어요."}</p>`;
      }
      items.forEach((it, i) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "pad" + (it.kind === "add" ? " add" : "") + (it.rate ? " rate" : "");
        b.style.setProperty("--h", it.hue);
        b.dataset.kind = it.kind; b.dataset.key = it.key;
        if (it.title) b.title = it.title;
        const k = it.kind !== "add" && KEYS[i] ? `<span class="key">${KEYS[i].toUpperCase()}</span>` : "";
        b.innerHTML = `${k}${it.emoji ? `<span class="emo">${esc(it.emoji)}</span>` : ""}<span class="lbl">${esc(it.label)}</span>` +
          (it.del ? `<span class="x" data-del="${esc(it.key)}" title="삭제">✕</span>` : "");
        grid.append(b);
      });
    }
    // 켜짐 상태만 갱신
    const held = new Set(S?.player?.holding || []);
    $$(".pad", grid).forEach((b) => {
      const it = items.find((x) => x.key === b.dataset.key);
      if (!it) return;
      if (b.dataset.kind === "fx") b.classList.toggle("on", it.on || held.has(it.key));
      if (b.dataset.kind === "scene") b.classList.toggle("on", it.on);
    });
    $$("#tabsBar button, .tabs button").forEach((t) => t.classList.toggle("on", t.dataset.tab === tab));
    $$("#modeSeg button").forEach((t) => t.classList.toggle("on", t.dataset.mode === mode));
    $$("#sizeSeg button").forEach((t) => t.classList.toggle("on", t.dataset.size === size));
    $("#modeSeg").style.visibility = tab === "fx" ? "visible" : "hidden";
    $("#padHint").innerHTML = isDJ
      ? `키보드 <kbd>1</kbd>~<kbd>8</kbd> 루프 · <kbd>[</kbd><kbd>]</kbd> 루프 길이 · <kbd>Q</kbd><kbd>W</kbd><kbd>E</kbd><kbd>R</kbd> 핫큐 · <kbd>←</kbd><kbd>→</kbd> 비트 점프 · <kbd>T</kbd> 탭 템포 · <kbd>Space</kbd> 재생/정지 · 🎹 MIDI 매핑으로 컨트롤러 노브·버튼도 연결돼요`
      : tab === "lp"
      ? `키보드 <kbd>1</kbd><kbd>2</kbd><kbd>3</kbd><kbd>4</kbd> / <kbd>Q</kbd><kbd>W</kbd><kbd>E</kbd><kbd>R</kbd> / <kbd>A</kbd><kbd>S</kbd><kbd>D</kbd><kbd>F</kbd> / <kbd>Z</kbd><kbd>X</kbd><kbd>C</kbd><kbd>V</kbd> 로 4×4 패드를 쳐요 · 노래 위에 바로 겹쳐 나와요`
      : `키보드 <kbd>1</kbd>~<kbd>0</kbd> <kbd>Q</kbd>~<kbd>P</kbd> <kbd>A</kbd>~<kbd>L</kbd> 로도 패드를 칠 수 있어요 · <kbd>Space</kbd> 재생/정지`;
  }
  function renderKitBar() {
    const bar = $("#kitBar");
    bar.hidden = tab !== "lp" && tab !== "scene";
    if (tab === "scene") {
      const gs = catalog.genres || [];
      const sig = "g|" + genre + "|" + gs.length;
      if (bar.dataset.sig === sig) return;
      bar.dataset.sig = sig;
      bar.innerHTML = `<button class="chip${genre === "all" ? " on" : ""}" style="--h:200" data-genre="all">전체 ${catalog.scenes.length}</button>` +
        gs.map((g) => `<button class="chip${g.key === genre ? " on" : ""}" style="--h:${g.hue}" data-genre="${esc(g.key)}">${esc(g.emoji)} ${esc(g.label)}</button>`).join("");
      return;
    }
    if (tab !== "lp") return;
    const sig = kit + "|" + (catalog.kits || []).map((k) => k.key).join(",");
    if (bar.dataset.sig === sig) return;
    bar.dataset.sig = sig;
    bar.innerHTML = (catalog.kits || []).map((k) =>
      `<button class="chip${k.key === kit ? " on" : ""}" style="--h:${k.hue}" data-kit="${esc(k.key)}">${esc(k.emoji)} ${esc(k.label)}</button>`).join("") +
      `<button class="chip" data-kit-rescan title="sfx/launchpad 폴더의 내 키트 다시 읽기">📁 내 키트 찾기</button>`;
  }
  function warmKit() { if (kit) send("lp_warm", { kit }); }
  $("#kitBar").addEventListener("click", (ev) => {
    if (ev.target.closest("[data-kit-rescan]")) { send("lp_rescan"); return; }
    const g = ev.target.closest("[data-genre]");
    if (g) { genre = g.dataset.genre; store.set("genre", genre); renderPads(); return; }
    const b = ev.target.closest("[data-kit]"); if (!b) return;
    kit = b.dataset.kit; store.set("kit", kit); warmKit(); renderPads();
  });
  function flash(b) { b.classList.remove("flash"); void b.offsetWidth; b.classList.add("flash"); }

  function padDown(b) {
    const kind = b.dataset.kind, key = b.dataset.key;
    if (kind === "fx") {
      if (mode === "hold") { b.classList.add("on"); send("fx_hold", { key, down: true }); }
      else { b.classList.toggle("on"); send("fx_toggle", { key }); }
    } else if (kind === "lp") { flash(b); send("lp", { kit, i: +key }); }
    else if (kind === "scene") { flash(b); send("scene", { key }); }
    else if (kind === "sfx") { flash(b); send("sfx", { key }); }
    else if (kind === "preset") { flash(b); send("preset_load", { name: key }); }
    else if (kind === "add") { $("#presetName").value = ""; $("#presetDlg").showModal(); }
  }
  function padUp(b) {
    if (b.dataset.kind === "fx" && mode === "hold" && b._down) { b.classList.remove("on"); send("fx_hold", { key: b.dataset.key, down: false }); }
    b._down = false;
  }
  (() => {
    const grid = $("#padGrid");
    grid.addEventListener("pointerdown", (ev) => {
      const del = ev.target.closest("[data-del]");
      if (del) {
        ev.preventDefault();
        if (confirm(`프리셋 ‘${del.dataset.del}’을(를) 지울까요?`)) send("preset_delete", { name: del.dataset.del });
        return;
      }
      const b = ev.target.closest(".pad"); if (!b) return;
      ev.preventDefault();
      try { b.setPointerCapture(ev.pointerId); } catch {}
      b._down = true;
      b.classList.add("hit"); setTimeout(() => b.classList.remove("hit"), 90);
      padDown(b);
    });
    const up = (ev) => { const b = ev.target.closest(".pad"); if (b) padUp(b); };
    grid.addEventListener("pointerup", up);
    grid.addEventListener("pointercancel", up);
    grid.addEventListener("lostpointercapture", up);
    grid.addEventListener("contextmenu", (ev) => ev.preventDefault());
    grid.addEventListener("keydown", (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); } });
  })();

  // 키보드로 패드 치기
  const keyHeld = new Map();
  function typing(ev) { const t = ev.target; return t.closest && (t.closest("input, textarea, select, dialog[open]")); }
  window.addEventListener("keydown", (ev) => {
    if (typing(ev) || ev.ctrlKey || ev.metaKey || ev.altKey) return;
    if (ev.code === "Space") { ev.preventDefault(); if (!ev.repeat) send("toggle_pause"); return; }
    if (tab === "dj") { djKey(ev, true); return; }
    const i = keysFor().indexOf(ev.key.toLowerCase());
    if (i < 0) return;
    const b = $$("#padGrid .pad:not(.add)")[i];
    if (!b) return;
    ev.preventDefault();
    if (ev.repeat || keyHeld.has(ev.key.toLowerCase())) return;
    keyHeld.set(ev.key.toLowerCase(), b);
    b._down = true; b.classList.add("hit"); setTimeout(() => b.classList.remove("hit"), 90);
    padDown(b);
  });
  window.addEventListener("keyup", (ev) => {
    if (tab === "dj") djKey(ev, false);
    const b = keyHeld.get(ev.key.toLowerCase());
    if (!b) return;
    keyHeld.delete(ev.key.toLowerCase());
    padUp(b);
  });
  window.addEventListener("blur", () => { for (const b of keyHeld.values()) padUp(b); keyHeld.clear(); });

  $$(".tabs button").forEach((b) => b.addEventListener("click", () => { tab = b.dataset.tab; store.set("tab", tab); renderPads(); }));
  $$("#modeSeg button").forEach((b) => b.addEventListener("click", () => { mode = b.dataset.mode; store.set("mode", mode); renderPads();
    toast(mode === "hold" ? "홀드: 패드를 누르고 있는 동안만 이펙트가 걸려요" : "토글: 누를 때마다 켜고 꺼요"); }));
  $$("#sizeSeg button").forEach((b) => b.addEventListener("click", () => { size = b.dataset.size; store.set("size", size);
    $("#padGrid").dataset.sig = ""; renderPads(); }));

  $("#presetForm").addEventListener("submit", (ev) => {
    if (ev.submitter?.value !== "ok") return;
    const name = $("#presetName").value.trim();
    if (name) send("preset_save", { name });
  });

  // ------------------------------------------------------------------ 믹서 / EQ
  function buildEq() {
    const box = $("#eq");
    box.innerHTML = "";
    catalog.eq_labels.forEach((label, i) => {
      const d = document.createElement("div");
      d.className = "eq-band";
      d.innerHTML = `<span class="v">0</span><div class="slot"><span class="bar"></span>
        <input type="range" min="-12" max="12" step="0.5" value="0" aria-label="EQ ${label}" data-eq="${i}"></div>
        <span class="f">${label.replace("Hz", "").replace("k", "k")}</span>`;
      box.append(d);
    });
    $$("input", box).forEach((el) => { bindSlider(el, (v) => send("fx_set", { name: "eq", i: +el.dataset.eq, v })); paintEqBar(el); });
    const chips = $("#eqPresets");
    const NAMES = { flat: "플랫", bass: "베이스", club: "클럽", vocal: "보컬", rock: "록", pop: "팝", edm: "EDM", soft: "부드럽게", treble: "트레블" };
    chips.innerHTML = Object.keys(catalog.eq_presets).map((k) => `<button class="chip" data-eqp="${esc(k)}">${esc(NAMES[k] || k)}</button>`).join("");
  }
  function paintEqBar(el) {
    const band = el.closest(".eq-band");
    const v = +el.value;
    band.querySelector(".v").textContent = (v > 0 ? "+" : "") + v;
    const bar = band.querySelector(".bar");
    const h = Math.abs(v) / 12 * 50;
    bar.style.height = h + "%";
    bar.style.top = v >= 0 ? (50 - h) + "%" : "50%";
  }
  $("#eqPresets").addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-eqp]"); if (!b) return;
    const g = catalog.eq_presets[b.dataset.eqp];
    $$(".eq-band input").forEach((el, i) => { el.value = g[i]; paintEqBar(el); });
    send("eq_preset", { name: b.dataset.eqp });
  });

  // 슬라이더: 끄는 동안 120ms마다 전송, 놓으면 마지막 값 전송
  function bindSlider(el, fn, gap = 120) {
    let last = 0, timer = null;
    const fire = () => { last = performance.now(); timer = null; fn(+el.value); };
    el.addEventListener("pointerdown", () => dragging.add(el));
    el.addEventListener("input", () => {
      dragging.add(el);
      paintRange(el);
      if (el.dataset.eq) paintEqBar(el);
      if (el.dataset.fx) showFxVal(el.dataset.fx, +el.value);
      if (el.id === "vol") $("#volVal").textContent = el.value + "%";
      if (el.id === "xf") $("#xfVal").textContent = +el.value ? el.value + "초" : "끔 (갭리스)";
      if (el.id === "sfxVol") $("#sfxVal").textContent = el.value + "%";
      const wait = gap - (performance.now() - last);
      if (wait <= 0) fire(); else if (!timer) timer = setTimeout(fire, wait);
    });
    el.addEventListener("change", () => { clearTimeout(timer); fire(); setTimeout(() => dragging.delete(el), 400); });
    el.addEventListener("pointerup", () => setTimeout(() => dragging.delete(el), 400));
  }
  $$("[data-send]").forEach((el) => bindSlider(el, (v) => send(el.dataset.send, { [el.dataset.arg]: v })));
  $$("[data-fx]").forEach((el) => bindSlider(el, (v) => send("fx_set", { name: el.dataset.fx, v })));
  $$("[data-fxreset]").forEach((b) => b.addEventListener("click", (ev) => {
    ev.preventDefault();
    const el = $(`[data-fx="${b.dataset.fxreset}"]`);
    el.value = b.dataset.def; paintRange(el); showFxVal(b.dataset.fxreset, +b.dataset.def);
    send("fx_set", { name: b.dataset.fxreset, v: +b.dataset.def });
  }));

  // ------------------------------------------------------------------ 대기열
  function renderQueue(p) {
    const ol = $("#queue");
    const sig = (p.queue || []).map((t) => t.qid).join(",");
    $("#qCount").textContent = `${p.queue_len || 0}곡`;
    $("#qEmpty").hidden = !!(p.queue && p.queue.length);
    if (ol.dataset.sig === sig) return;
    ol.dataset.sig = sig;
    ol.innerHTML = (p.queue || []).map((t) => `
      <li draggable="true" data-qid="${t.qid}">
        <img src="${esc(t.thumb || "")}" alt="" loading="lazy" onerror="this.style.visibility='hidden'">
        <div class="qt"><b title="${esc(t.title)}">${esc(t.title)}</b><small>${esc(t.author || "")} · ${fmt(t.duration)}</small></div>
        <div class="qa">
          <button class="mini" data-q="play" title="바로 재생">▶</button>
          <button class="mini" data-q="top" title="맨 위로">⤒</button>
          <button class="mini" data-q="remove" title="빼기">✕</button>
        </div>
      </li>`).join("") + (p.queue_len > (p.queue || []).length ? `<li class="more">… 외 ${p.queue_len - p.queue.length}곡</li>` : "");
  }
  (() => {
    const ol = $("#queue");
    ol.addEventListener("click", (ev) => {
      const b = ev.target.closest("[data-q]"); if (!b) return;
      const qid = b.closest("li").dataset.qid;
      if (b.dataset.q === "play") send("q_play", { qid });
      if (b.dataset.q === "top") send("q_move", { qid, to: 0 });
      if (b.dataset.q === "remove") { b.closest("li").style.opacity = .3; send("q_remove", { qid }); }
    });
    let dragId = null;
    ol.addEventListener("dragstart", (ev) => { const li = ev.target.closest("li[data-qid]"); if (!li) return; dragId = li.dataset.qid; li.classList.add("drag"); ev.dataTransfer.effectAllowed = "move"; });
    ol.addEventListener("dragend", () => { $$("li", ol).forEach((li) => li.classList.remove("drag", "over")); dragId = null; });
    ol.addEventListener("dragover", (ev) => { if (!dragId) return; ev.preventDefault(); const li = ev.target.closest("li[data-qid]");
      $$("li", ol).forEach((x) => x.classList.toggle("over", x === li)); });
    ol.addEventListener("drop", (ev) => {
      ev.preventDefault();
      const li = ev.target.closest("li[data-qid]"); if (!li || !dragId || li.dataset.qid === dragId) return;
      const to = $$("li[data-qid]", ol).indexOf(li);
      send("q_move", { qid: dragId, to });
    });
  })();

  // ------------------------------------------------------------------ 음성 채널
  function renderVoice(list, p) {
    const ul = $("#voiceList");
    if (!list.length) { ul.innerHTML = `<li><div class="vn"><small>${S?.bot?.status === "online" ? "음성 채널이 없어요" : "봇을 켜면 음성 채널이 보여요"}</small></div></li>`; return; }
    ul.innerHTML = list.map((c) => {
      const here = p?.connected && p.channel === c.id;
      return `<li class="${here ? "here" : ""}"><div class="vn"><b>🔊 ${esc(c.name)}</b>
        <small>${c.members.length ? esc(c.members.join(", ")) : "아무도 없음"}</small></div>
        ${here ? `<span class="tag">봇 있음</span>` : `<button class="btn small" data-join="${c.id}">들어가기</button>`}</li>`;
    }).join("");
  }
  $("#voiceList").addEventListener("click", (ev) => { const b = ev.target.closest("[data-join]"); if (b) send("join", { channel: b.dataset.join }); });

  // ------------------------------------------------------------------ 곡 추가 / 검색
  $("#addForm").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const q = $("#q").value.trim(); if (!q) return;
    if (send("play", { query: q })) { toast("찾는 중… 🔎"); $("#q").value = ""; $("#results").hidden = true; }
  });
  $("#playNext").addEventListener("click", () => {
    const q = $("#q").value.trim(); if (!q) return;
    if (send("play", { query: q, front: true })) { toast("다음 곡으로 넣는 중…"); $("#q").value = ""; }
  });
  $("#searchBtn").addEventListener("click", () => {
    const q = $("#q").value.trim(); if (!q) return;
    if (send("search", { query: q })) { const ul = $("#results"); ul.hidden = false; ul.innerHTML = `<li><small>검색 중…</small></li>`; }
  });
  function showResults(rs) {
    const ul = $("#results");
    ul.hidden = false;
    ul.innerHTML = rs.length ? rs.map((t, i) => `
      <li><img src="${esc(t.thumb || "")}" alt="" loading="lazy" onerror="this.style.visibility='hidden'">
        <div class="rt"><b title="${esc(t.title)}">${esc(t.title)}</b><small>${esc(t.author || "")} · ${fmt(t.duration)}</small></div>
        <div class="ra"><button class="btn small accent" data-r="${i}">추가</button><button class="btn small" data-r="${i}" data-front="1" title="다음 곡으로">다음에</button></div>
      </li>`).join("") + `<li style="justify-content:center"><button class="btn small ghost" id="closeResults">닫기</button></li>`
      : `<li><small>결과가 없어요.</small></li>`;
  }
  $("#results").addEventListener("click", (ev) => {
    if (ev.target.id === "closeResults") { $("#results").hidden = true; return; }
    const b = ev.target.closest("[data-r]"); if (!b) return;
    send("add_result", { index: +b.dataset.r, front: !!b.dataset.front });
    b.textContent = "✓"; b.disabled = true;
  });

  // ------------------------------------------------------------------ 버튼들
  document.addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-op]"); if (!b) return;
    const op = b.dataset.op;
    if (op === "stop" && S?.player?.queue_len > 0 && !confirm("정지하면 대기열도 비워져요. 계속할까요?")) return;
    if (op === "q_clear" && !confirm("대기열을 모두 비울까요?")) return;
    if (op === "toggle_pause" && S?.player) { S.player.paused = !S.player.paused; $("#playBtn").textContent = S.player.paused ? "▶" : "⏸"; }
    send(op);
  });
  $("#repeatBtn").addEventListener("click", () => send("repeat"));
  $("#autoBtn").addEventListener("click", () => send("autoplay", { on: !S?.player?.autoplay }));
  $("#guildSel").addEventListener("change", (ev) => send("select", { guild: ev.target.value }));
  $("#botPower").addEventListener("click", () => {
    const st = S?.bot?.status;
    if (st === "online" || st === "starting") { if (confirm("봇을 끌까요? 음성 채널에서도 나가요.")) send("stop_bot"); }
    else if (!S?.bot?.has_token) openSettings();
    else send("start_bot");
  });

  // ------------------------------------------------------------------ 설정
  function openSettings() { const d = $("#settings"); if (!d.open) d.showModal(); }
  $("#openSettings").addEventListener("click", openSettings);
  $("#saveToken").addEventListener("click", () => {
    const token = $("#tokenIn").value.trim();
    if (!token) { toast("토큰을 붙여넣어 주세요.", "error"); return; }
    if (send("set_token", { token, dev_guild: $("#devGuildIn").value.trim() })) {
      $("#tokenIn").value = "";
      $("#settings").close();
    }
  });
  $("#restartBot").addEventListener("click", () => { send("restart_bot"); $("#settings").close(); });

  // ------------------------------------------------------------------ DJ 데크
  let loopMode = store.get("loopMode", "loop");
  const BEAT_LABEL = { 0.125: "1/8", 0.25: "1/4", 0.5: "1/2", 1: "1", 2: "2", 4: "4", 8: "8", 16: "16" };
  const CUE_HUES = [0, 120, 210, 45];
  function buildDJ() {
    $("#loopBtns").innerHTML = (catalog.loop_beats || []).map((b, i) =>
      `<button type="button" class="btn" data-beats="${b}" title="${BEAT_LABEL[b] || b}박 (${i + 1})">${BEAT_LABEL[b] || b}</button>`).join("");
    $("#djTrans").innerHTML = (catalog.transitions || []).map((t) =>
      `<button type="button" class="btn" data-trans="${esc(t.key)}">${esc(t.label)}</button>`).join("");
    $("#djCues").innerHTML = [0, 1, 2, 3].map((i) =>
      `<button type="button" class="btn" data-cue="${i}" style="--h:${CUE_HUES[i]}">${"QWER"[i]} · 핫큐 ${i + 1}<small>비어 있음</small></button>`).join("");
    const iso = $("#djIso");
    iso.innerHTML = ["LOW", "MID", "HIGH"].map((n, i) => `<div class="iso-row"><b>${n}</b>
      <input type="range" min="0" max="1.5" step="0.01" value="1" data-iso="${i}" aria-label="${n}">
      <output data-isov="${i}">100%</output><button type="button" class="btn kill" data-kill="${i}">KILL</button></div>`).join("");
    $$("[data-iso]", iso).forEach((el) => {
      bindSlider(el, (v) => send("dj_iso", { band: +el.dataset.iso, v }), 40);
      el.addEventListener("input", () => { $(`[data-isov="${el.dataset.iso}"]`).textContent = Math.round(el.value * 100) + "%"; });
      el.addEventListener("dblclick", () => { el.value = 1; paintRange(el); el.dispatchEvent(new Event("input")); el.dispatchEvent(new Event("change")); });
      paintRange(el);
    });
    $$("#loopMode button").forEach((b) => b.classList.toggle("on", b.dataset.lmode === loopMode));
    buildMidiActs(); renderMidiList();
  }
  function renderDJ(dj, recs) {
    if (!dj) return;
    const bpmBox = $("#djBpm").parentElement;
    $("#djBpm").textContent = dj.bpm ? (Math.round(dj.bpm * 10) / 10).toFixed(dj.bpm % 1 ? 1 : 0) : "--";
    $("#djBpmSrc").textContent = dj.bpm_src === "tap" ? "탭으로 맞춤" : dj.bpm_src === "auto" ? "자동 분석" : dj.analyzing ? "분석 중…" : "";
    bpmBox.classList.toggle("wait", !dj.bpm && !!dj.analyzing);
    $("#djKey").textContent = dj.key || "--";
    $("#djCamelot").textContent = dj.camelot ? `Camelot ${dj.camelot}` : dj.analyzing ? "분석 중…" : "";
    $("#djKey").parentElement.classList.toggle("wait", !dj.key && !!dj.analyzing);
    setRange($("#djFilter"), dj.filter);
    $$("[data-iso]").forEach((el, i) => { setRange(el, dj.iso[i]); if (!dragging.has(el)) $(`[data-isov="${i}"]`).textContent = Math.round(dj.iso[i] * 100) + "%"; });
    $$("[data-kill]").forEach((b, i) => b.classList.toggle("on", !!dj.kill[i]));
    $$("#loopBtns [data-beats]").forEach((b) => b.classList.toggle("on", dj.loop.on && +b.dataset.beats === dj.loop.beats));
    $("#loopHint").innerHTML = dj.loop.on ? `<span class="loop-on-badge">● ${dj.loop.slip ? "롤" : "루프"} ${BEAT_LABEL[dj.loop.beats] || dj.loop.beats}박</span>${dj.bpm ? "" : " · BPM을 몰라서 120 기준"}`
      : "박자 단위로 반복 · 다시 누르면 해제";
    $$("#djCues [data-cue]").forEach((b, i) => {
      const v = dj.cues[i];
      b.classList.toggle("set", v != null);
      b.querySelector("small").textContent = v != null ? fmt(v) : "비어 있음";
    });
    const rb = $("#recBtn");
    rb.classList.toggle("on", dj.rec.on);
    rb.textContent = dj.rec.on ? "⏹ 녹음 멈추기" : "⏺ 녹음";
    $("#recTime").textContent = dj.rec.on ? `REC ${fmt(dj.rec.sec)}` : "";
    const sig = recs.map((r) => r.name + r.mb).join("|");
    const ul = $("#recList");
    if (ul.dataset.sig !== sig) {
      ul.dataset.sig = sig;
      ul.innerHTML = recs.map((r) => `<li><span title="${esc(r.name)}">${esc(r.name)}</span><small>${r.mb}MB</small>
        <a class="btn small" href="/rec/${encodeURIComponent(r.name)}" download>받기</a>
        <button type="button" class="mini" data-recdel="${esc(r.name)}" title="삭제">✕</button></li>`).join("");
    }
    $("#sbToggle").checked = !!dj.sponsorblock;
    renderPlaylists(dj.playlists || []);
    midiLeds();
  }
  $("#djFilter").addEventListener("dblclick", () => { const el = $("#djFilter"); el.value = 0; paintRange(el); send("dj_filter", { v: 0 }); });
  bindSlider($("#djFilter"), (v) => send("dj_filter", { v: Math.abs(v) < 0.03 ? 0 : v }), 40);
  $("#djIso").addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-kill]"); if (!b) return;
    const on = !b.classList.contains("on"); b.classList.toggle("on", on);
    send("dj_kill", { band: +b.dataset.kill, on });
  });
  function setLoopMode(m) {
    loopMode = m; store.set("loopMode", loopMode);
    $$("#loopMode button").forEach((x) => x.classList.toggle("on", x.dataset.lmode === m));
    toast(loopMode === "roll" ? "롤: 누르고 있는 동안만 반복, 떼면 곡이 흘러간 자리로 돌아와요" : "루프: 누르면 반복, 다시 누르면 해제");
    midiLeds();
  }
  $$("#loopMode button").forEach((b) => b.addEventListener("click", () => setLoopMode(b.dataset.lmode)));
  function loopDown(b, roll = loopMode === "roll") {
    const beats = +b.dataset.beats;
    b._roll = roll;
    if (roll) { b.classList.add("on"); send("dj_loop", { beats, slip: true }); return; }
    const lp = S?.player?.dj?.loop;
    if (lp?.on && lp.beats === beats) { b.classList.remove("on"); send("dj_loop_off"); }
    else { $$("#loopBtns button").forEach((x) => x.classList.toggle("on", x === b)); send("dj_loop", { beats, slip: false }); }
  }
  function loopUp(b) { if (b._roll && b._down) { b.classList.remove("on"); send("dj_loop_off"); } b._down = false; b._roll = false; }
  function loopResize(f) {
    const lp = S?.player?.dj?.loop, sizes = catalog.loop_beats || [];
    if (!lp?.on) { toast("루프가 켜져 있을 때 길이를 바꿀 수 있어요."); return; }
    const i = sizes.indexOf(lp.beats) + (f > 1 ? 1 : -1);
    if (i < 0 || i >= sizes.length) return;
    send("dj_loop", { beats: sizes[i], slip: lp.slip });
  }
  function beatJump(n) { const b = $(`#djJump [data-jump="${n}"]`); if (b) flash(b); send("dj_jump", { beats: n }); }
  function djReset() {
    const f = $("#djFilter"); f.value = 0; paintRange(f);
    $$("[data-iso]").forEach((el, i) => { el.value = 1; paintRange(el); $(`[data-isov="${i}"]`).textContent = "100%"; });
    $$("[data-kill]").forEach((b) => b.classList.remove("on"));
    send("dj_reset");
  }
  $$("[data-loopsz]").forEach((b) => b.addEventListener("click", () => loopResize(+b.dataset.loopsz)));
  $("#loopOff").addEventListener("click", () => send("dj_loop_off"));
  $("#djJump").addEventListener("click", (ev) => { const b = ev.target.closest("[data-jump]"); if (b) beatJump(+b.dataset.jump); });
  $("#djReset").addEventListener("click", djReset);
  (() => {
    const box = $("#loopBtns");
    box.addEventListener("pointerdown", (ev) => { const b = ev.target.closest("[data-beats]"); if (!b) return; ev.preventDefault();
      try { b.setPointerCapture(ev.pointerId); } catch {} b._down = true; loopDown(b); });
    const up = (ev) => { const b = ev.target.closest("[data-beats]"); if (b) loopUp(b); };
    box.addEventListener("pointerup", up); box.addEventListener("pointercancel", up); box.addEventListener("lostpointercapture", up);
  })();
  (() => {
    const box = $("#djCues");
    let timer = null;
    box.addEventListener("pointerdown", (ev) => {
      const b = ev.target.closest("[data-cue]"); if (!b || ev.button === 2) return;
      timer = setTimeout(() => { timer = null; b._long = true; send("dj_cue_clear", { i: +b.dataset.cue }); }, 650);
    });
    box.addEventListener("pointerup", (ev) => {
      const b = ev.target.closest("[data-cue]"); if (!b) return;
      if (timer) { clearTimeout(timer); timer = null; }
      if (b._long) { b._long = false; return; }
      if (ev.button === 0) { flash(b); send("dj_cue", { i: +b.dataset.cue }); }
    });
    box.addEventListener("pointercancel", () => { clearTimeout(timer); timer = null; });
    box.addEventListener("contextmenu", (ev) => { const b = ev.target.closest("[data-cue]"); if (!b) return; ev.preventDefault(); send("dj_cue_clear", { i: +b.dataset.cue }); });
  })();
  $("#djTrans").addEventListener("click", (ev) => { const b = ev.target.closest("[data-trans]"); if (b) { flash(b); send("dj_transition", { kind: b.dataset.trans }); } });
  // 탭 템포
  let taps = [];
  function tap() {
    const now = performance.now();
    const b = $("#tapBtn"); b.classList.add("hit"); setTimeout(() => b.classList.remove("hit"), 80);
    if (taps.length && now - taps[taps.length - 1] > 2000) taps = [];
    taps.push(now); if (taps.length > 12) taps.shift();
    if (taps.length >= 4) {
      const iv = (taps[taps.length - 1] - taps[0]) / (taps.length - 1);
      const bpm = Math.round((60000 / iv) * 10) / 10;
      $("#djBpm").textContent = bpm.toFixed(1); $("#djBpmSrc").textContent = "탭으로 맞춤";
      send("dj_bpm", { bpm });
    } else $("#djBpmSrc").textContent = `${4 - taps.length}번 더…`;
  }
  $("#tapBtn").addEventListener("pointerdown", (ev) => { ev.preventDefault(); tap(); });
  $$("[data-bpmscale]").forEach((b) => b.addEventListener("click", () => send("dj_bpm_scale", { f: +b.dataset.bpmscale })));
  $("#bpmAuto").addEventListener("click", () => { taps = []; send("dj_bpm", { bpm: null }); });
  $("#recBtn").addEventListener("click", () => send(S?.player?.dj?.rec?.on ? "rec_stop" : "rec_start"));
  $("#recList").addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-recdel]"); if (!b) return;
    if (confirm(`녹음 파일 ‘${b.dataset.recdel}’을(를) 지울까요? 되돌릴 수 없어요.`)) send("rec_delete", { name: b.dataset.recdel });
  });
  $("#sbToggle").addEventListener("change", (ev) => send("sponsorblock", { on: ev.target.checked }));
  // 키보드: 1~8 루프, QWER 핫큐, T 탭, [ ] 루프 길이, ← → 비트 점프
  const djHeld = new Set();
  function djKey(ev, down) {
    const k = ev.key.toLowerCase();
    const extra = { "[": () => loopResize(0.5), "]": () => loopResize(2),
      arrowleft: () => beatJump(ev.shiftKey ? -16 : -4), arrowright: () => beatJump(ev.shiftKey ? 16 : 4) }[k];
    if (extra) { ev.preventDefault(); if (down && !ev.repeat) extra(); return; }
    let b = null;
    if (/^[1-8]$/.test(k)) b = $$("#loopBtns [data-beats]")[+k - 1];
    const ci = "qwer".indexOf(k);
    if (!b && ci < 0 && k !== "t") return;
    ev.preventDefault();
    if (down) {
      if (ev.repeat || djHeld.has(k)) return;
      djHeld.add(k);
      if (k === "t") tap();
      else if (b) { b._down = true; loopDown(b); }
      else { const c = $$("#djCues [data-cue]")[ci]; flash(c); send(ev.shiftKey ? "dj_cue_clear" : "dj_cue", { i: ci }); }
    } else {
      djHeld.delete(k);
      if (b) loopUp(b);
    }
  }
  // 재생목록
  function renderPlaylists(pls) {
    const ul = $("#plList");
    const sig = pls.map((x) => x.name + x.count).join("|");
    if (ul.dataset.sig === sig) return;
    ul.dataset.sig = sig;
    ul.innerHTML = pls.length ? pls.map((x) => `<li><span>📂 ${esc(x.name)}</span><small>${x.count}곡</small>
      <button type="button" class="btn small accent" data-plload="${esc(x.name)}">불러오기</button>
      <button type="button" class="mini" data-pldel="${esc(x.name)}" title="삭제">✕</button></li>`).join("")
      : `<li><small>저장한 재생목록이 없어요.</small></li>`;
  }
  $("#plBtn").addEventListener("click", () => { $("#plName").value = ""; $("#plDlg").showModal(); });
  $("#plSave").addEventListener("click", () => { const n = $("#plName").value.trim(); if (n) { send("pl_save", { name: n }); $("#plName").value = ""; } });
  $("#plList").addEventListener("click", (ev) => {
    const l = ev.target.closest("[data-plload]");
    if (l) { send("pl_load", { name: l.dataset.plload }); $("#plDlg").close(); return; }
    const d = ev.target.closest("[data-pldel]");
    if (d && confirm(`재생목록 ‘${d.dataset.pldel}’을(를) 지울까요?`)) send("pl_delete", { name: d.dataset.pldel });
  });

  // ------------------------------------------------------------------ MIDI (패드 + DJ 매핑)
  // 매핑 키: n=노트, c=CC, p=피치벤드 + 채널(0~15 또는 * = 아무 채널) + 번호. 예) "c0:7", "n*:36"
  const midi = {
    acc: null, map: {}, learn: null, shift: false,
    held: new Map(),     // 누르고 있는 매핑 버튼 → 기능 id (떼는 신호 처리)
    ccDown: new Map(),   // CC 버튼의 눌림 상태
    knob: new Map(),     // 노브별 소프트 테이크오버 상태
    sent: new Map(),     // LED로 보낸 마지막 상태
    lastCh: new Map(),   // "n:36" → 마지막으로 들어온 채널 (아무 채널 매핑의 LED용)
    changeT: new Map(), hintAt: new Map(),
  };
  try { midi.map = JSON.parse(store.get("midiMap", "{}")) || {}; } catch { midi.map = {}; }
  const midiOpt = { takeover: store.get("midiTakeover", "1") === "1", led: store.get("midiLed", "1") === "1" };
  const MKEY_RE = /^([ncp])(\*|\d{1,2}):(\d{1,3})$/;
  let ACTS = [];
  const actById = (id) => ACTS.find((a) => a.id === id);
  function buildMidiActs() {
    const A = [];
    const add = (id, label, group, kind = "btn") => A.push({ id, label, group, kind });
    add("play", "재생 / 일시정지", "재생"); add("next", "다음 곡", "재생"); add("prev", "이전 곡", "재생");
    add("shift", "SHIFT (누르는 동안)", "재생");
    add("vol", "볼륨", "노브 · 페이더", "knob"); add("filter", "필터 (LPF ↔ HPF)", "노브 · 페이더", "knob");
    ["LOW", "MID", "HIGH"].forEach((n, i) => add("iso" + i, `아이솔레이터 ${n}`, "노브 · 페이더", "knob"));
    add("speed", "속도", "노브 · 페이더", "knob"); add("pitch", "피치", "노브 · 페이더", "knob");
    add("filter_reset", "필터·아이솔레이터 초기화", "노브 · 페이더");
    ["LOW", "MID", "HIGH"].forEach((n, i) => add("kill" + i, `KILL ${n}`, "KILL"));
    (catalog.loop_beats || []).forEach((b) => add("loop:" + b, `루프 ${BEAT_LABEL[b] || b}박`, "루프"));
    add("loop_off", "루프 끄기", "루프"); add("loop_half", "루프 길이 ½", "루프"); add("loop_double", "루프 길이 ×2", "루프");
    add("roll_mode", "루프 ↔ 롤 모드 바꾸기", "루프");
    [-16, -4, -1, 1, 4, 16].forEach((n) => add("jump:" + n, `비트 점프 ${n > 0 ? "+" : ""}${n}박`, "비트 점프"));
    [0, 1, 2, 3].forEach((i) => add("cue" + i, `핫큐 ${i + 1}`, "핫큐"));
    (catalog.transitions || []).forEach((t) => add("trans:" + t.key, t.label, "전환"));
    add("tap", "TAP 템포", "BPM"); add("bpm_half", "BPM ÷2", "BPM"); add("bpm_double", "BPM ×2", "BPM");
    add("rec", "녹음 시작 / 멈춤", "녹음");
    ACTS = A;
  }
  const KNOB_EL = {
    vol: () => $("#vol"), filter: () => $("#djFilter"),
    iso0: () => $('[data-iso="0"]'), iso1: () => $('[data-iso="1"]'), iso2: () => $('[data-iso="2"]'),
    speed: () => $('[data-fx="speed"]'), pitch: () => $('[data-fx="pitch"]'),
  };

  function parseMidi(d) {
    const st = d[0] & 0xf0, ch = d[0] & 0x0f;
    if (st === 0x90 || st === 0x80) return { t: "n", ch, num: d[1], v: d[2], on: st === 0x90 && d[2] > 0 };
    if (st === 0xb0) return { t: "c", ch, num: d[1], v: d[2] };
    if (st === 0xe0) return { t: "p", ch, num: 0, v: (((d[2] << 7) | d[1]) / 16383) * 127 };
    return null;
  }
  const mkey = (m, any) => `${m.t}${any ? "*" : m.ch}:${m.num}`;
  function lookup(m) {
    for (const k of [mkey(m), mkey(m, true)]) if (midi.map[k] && actById(midi.map[k].a)) return [k, midi.map[k]];
    return [null, null];
  }
  function describeKey(k) {
    const r = MKEY_RE.exec(k); if (!r) return k;
    const ch = r[2] === "*" ? "모든 ch" : `ch ${+r[2] + 1}`;
    return r[1] === "n" ? `노트 ${r[3]} · ${ch}` : r[1] === "c" ? `CC ${r[3]} · ${ch}` : `피치벤드 · ${ch}`;
  }
  function setMon(t) { const el = $("#midiMon"); if (el) el.textContent = t; }

  // 패드 탭: 노트 36~51 (드럼 랙 / 드럼 모드 4x4, 왼쪽 아래부터) → 4x4 패드. 그 밖의 노트는 순서대로 나눠 배치.
  function midiIndex(note, count) {
    if (note >= 36 && note <= 51 && count <= 16) {
      const i = note - 36, row = Math.floor(i / 4), col = i % 4;
      return (3 - row) * 4 + col;
    }
    return ((note % count) + count) % count;
  }
  const midiHeld = new Map();
  function padMidi(m) {
    const pads = $$("#padGrid .pad:not(.add)");
    if (m.on) {
      if (!pads.length) return;
      const b = pads[midiIndex(m.num, pads.length)];
      if (!b) return;
      midiHeld.set(m.num, b);
      b._down = true; b.classList.add("hit"); setTimeout(() => b.classList.remove("hit"), 90);
      padDown(b);
    } else {
      const b = midiHeld.get(m.num);
      if (b) { midiHeld.delete(m.num); padUp(b); }
    }
  }

  function onMidi(ev) {
    const m = parseMidi(ev.data); if (!m) return;
    midi.lastCh.set(`${m.t}:${m.num}`, m.ch);
    if (midi.learn) { learnFrom(m); return; }
    const [k, b] = lookup(m);
    const act = b && actById(b.a);
    setMon(`${m.t === "n" ? `노트 ${m.num} ${m.on ? "누름" : "뗌"}` : m.t === "c" ? `CC ${m.num} = ${m.v}` : `피치벤드 ${Math.round(m.v)}`} · ch ${m.ch + 1}` +
      (act ? ` → ${act.label}` : ""));
    if (!act) { if (m.t === "n" && tab !== "dj") padMidi(m); return; }
    if (act.kind === "knob") { if (m.t !== "n") knobMove(k, b, m); return; }
    if (m.t === "p") return;
    const down = m.t === "n" ? m.on : m.v >= 64;
    if (m.t === "c") { if ((midi.ccDown.get(k) || false) === down) return; midi.ccDown.set(k, down); }
    const hk = mkey(m);
    if (down) {
      // 노트에 연결한 DJ 버튼은 DJ 탭에서만 — 다른 탭에선 패드를 쳐요
      if (m.t === "n" && tab !== "dj") { padMidi(m); return; }
      midi.held.set(hk, act.id);
      djPress(act.id, true);
    } else if (midi.held.has(hk)) {
      const id = midi.held.get(hk); midi.held.delete(hk);
      djPress(id, false);
    } else if (m.t === "n") padMidi(m);
  }
  window.__djMidi = onMidi; // 테스트용

  function djPress(id, down) {
    const dj = S?.player?.dj;
    const [base, arg] = id.split(":");
    if (id === "shift") { midi.shift = down; midiLeds(); return; }
    if (base === "loop") {
      const b = $(`#loopBtns [data-beats="${arg}"]`); if (!b) return;
      if (down) { b._down = true; loopDown(b, midi.shift ? loopMode !== "roll" : loopMode === "roll"); } else loopUp(b);
      return;
    }
    if (/^kill\d$/.test(id)) {
      const i = +id[4], b = $(`[data-kill="${i}"]`);
      if (down) {
        b._mom = midi.shift;   // SHIFT 누른 채면 누르는 동안만
        const on = b._mom ? true : !b.classList.contains("on");
        b.classList.toggle("on", on); send("dj_kill", { band: i, on });
      } else if (b._mom) { b._mom = false; b.classList.remove("on"); send("dj_kill", { band: i, on: false }); }
      return;
    }
    if (!down) return;
    if (/^cue\d$/.test(id)) {
      const i = +id[3]; flash($$("#djCues [data-cue]")[i]);
      send(midi.shift ? "dj_cue_clear" : "dj_cue", { i });
      return;
    }
    switch (base) {
      case "play": send("toggle_pause"); break;
      case "next": send("skip"); break;
      case "prev": send("previous"); break;
      case "filter_reset": djReset(); break;
      case "loop_off": send("dj_loop_off"); break;
      case "loop_half": loopResize(0.5); break;
      case "loop_double": loopResize(2); break;
      case "roll_mode": setLoopMode(loopMode === "roll" ? "loop" : "roll"); break;
      case "jump": beatJump(+arg); break;
      case "trans": { const b = $(`#djTrans [data-trans="${arg}"]`); if (b) flash(b); send("dj_transition", { kind: arg }); break; }
      case "tap": tap(); break;
      case "bpm_half": send("dj_bpm_scale", { f: 0.5 }); break;
      case "bpm_double": send("dj_bpm_scale", { f: 2 }); break;
      case "rec": send(dj?.rec?.on ? "rec_stop" : "rec_start"); break;
    }
  }

  // 노브: 절대값(0~127) 또는 상대값(끝없이 도는 엔코더). 소프트 테이크오버로 값 튐 방지.
  function knobMove(k, b, m) {
    const el = KNOB_EL[b.a]?.(); if (!el) return;
    const min = +el.min, max = +el.max, span = max - min;
    const cur = (+el.value - min) / span;
    const st = midi.knob.get(k) || {};
    let v;
    if (b.rel && m.t === "c") {
      const d = m.v === 0 || m.v === 64 ? 0 : m.v < 32 ? m.v : m.v > 96 ? m.v - 128 : m.v - 64;
      v = Math.min(1, Math.max(0, cur + d / 100));
    } else {
      v = m.v / 127;
      if (midiOpt.takeover) {
        const moved = st.applied != null && Math.abs(st.applied - cur) > 0.02;   // 화면/다른 곳에서 값이 바뀜
        if (!st.picked || moved) {
          const near = Math.abs(v - cur) <= 0.04;
          const crossed = st.last != null && (st.last - cur) * (v - cur) <= 0;
          st.picked = near || crossed; st.applied = null;
        }
        st.last = v;
        if (!st.picked) {
          midi.knob.set(k, st);
          const now = performance.now(), act = actById(b.a);
          setMon(`${act.label}: 노브를 화면 위치(${Math.round(cur * 100)}%) 쪽으로 ${v < cur ? "올리면" : "내리면"} 잡혀요`);
          if (now - (midi.hintAt.get(k) || 0) > 4000) { midi.hintAt.set(k, now); toast(`🎛️ ${act.label}: 노브를 화면 위치까지 ${v < cur ? "올리면" : "내리면"} 움직여요`); }
          return;
        }
      }
    }
    el.value = min + v * span;
    st.applied = (+el.value - min) / span;
    midi.knob.set(k, st);
    el.dispatchEvent(new Event("input", { bubbles: true }));
    clearTimeout(midi.changeT.get(el));
    midi.changeT.set(el, setTimeout(() => el.dispatchEvent(new Event("change", { bubbles: true })), 250));
  }

  // ---- 학습
  function learnFrom(m) {
    const act = actById(midi.learn);
    if (!act) { midi.learn = null; renderMidiList(); return; }
    if (act.kind === "knob" && m.t === "n") { setMon("노브 기능이에요. 노브나 페이더를 움직여 주세요."); return; }
    if (act.kind === "btn") {
      if (m.t === "p") { setMon("버튼 기능이에요. 패드나 버튼을 눌러 주세요."); return; }
      if (m.t === "n" && !m.on) return;
      if (m.t === "c" && m.v === 0) return;
    }
    const k = mkey(m);
    for (const [kk, bb] of Object.entries(midi.map)) if (bb.a === act.id || kk === k || kk === mkey(m, true)) delete midi.map[kk];
    midi.map[k] = { a: act.id };
    midi.learn = null;
    if (m.t === "c") midi.ccDown.set(k, act.kind === "btn");   // 지금 누른 버튼의 떼는 신호는 무시
    midi.knob.delete(k);
    saveMidiMap();
    setMon(`✓ ${act.label} ← ${describeKey(k)}`);
    toast(`🎹 ${act.label} ← ${describeKey(k)}`, "ok");
  }
  function saveMidiMap() { store.set("midiMap", JSON.stringify(midi.map)); renderMidiList(); midiUi(); midiLeds(true); }

  function renderMidiList() {
    const box = $("#midiList"); if (!box) return;
    const groups = [];
    ACTS.forEach((a) => { let g = groups.find((x) => x.name === a.group); if (!g) groups.push(g = { name: a.group, acts: [] }); g.acts.push(a); });
    box.innerHTML = groups.map((g) => `<div class="midi-group"><h4>${esc(g.name)}</h4>` + g.acts.map((a) => {
      const keys = Object.keys(midi.map).filter((k) => midi.map[k].a === a.id);
      const learning = midi.learn === a.id;
      const cc = keys.find((k) => k.startsWith("c"));
      return `<div class="midi-row${learning ? " learning" : ""}${keys.length ? " bound" : ""}" data-act="${esc(a.id)}">
        <span class="lbl">${a.kind === "knob" ? "🎛️" : "🔘"} ${esc(a.label)}</span>
        <code>${learning ? (a.kind === "knob" ? "노브를 돌려 주세요…" : "버튼을 눌러 주세요…") : keys.length ? keys.map(describeKey).join(", ") : "—"}</code>
        ${a.kind === "knob" && cc ? `<button type="button" class="mini rel" data-rel="${esc(cc)}" title="절대: 일반 노브·페이더 / 상대: 끝없이 도는 엔코더">${midi.map[cc].rel ? "상대" : "절대"}</button>` : ""}
        <button type="button" class="btn small" data-learn="${esc(a.id)}">${learning ? "취소" : "학습"}</button>
        ${keys.length ? `<button type="button" class="mini" data-unbind="${esc(a.id)}" title="연결 지우기">✕</button>` : ""}
      </div>`;
    }).join("") + `</div>`).join("");
  }
  $("#midiList").addEventListener("click", (ev) => {
    const l = ev.target.closest("[data-learn]");
    if (l) { midi.learn = midi.learn === l.dataset.learn ? null : l.dataset.learn; renderMidiList(); if (midi.learn && !midi.acc) connectMidi(true); return; }
    const u = ev.target.closest("[data-unbind]");
    if (u) { for (const k of Object.keys(midi.map)) if (midi.map[k].a === u.dataset.unbind) { delete midi.map[k]; midiSendLed(k, false); } saveMidiMap(); return; }
    const r = ev.target.closest("[data-rel]");
    if (r && midi.map[r.dataset.rel]) { midi.map[r.dataset.rel].rel = !midi.map[r.dataset.rel].rel; midi.knob.delete(r.dataset.rel); saveMidiMap(); }
  });
  $("#midiDlg").addEventListener("close", () => { if (midi.learn) { midi.learn = null; renderMidiList(); } });

  // ---- LED 불빛 (입력과 같은 이름의 출력 포트로만 — 윈도우 기본 신스로 소리 나는 것 방지)
  function ledOuts() {
    if (!midi.acc) return [];
    const ins = [...midi.acc.inputs.values()].map((i) => i.name.replace(/^MIDIIN\d*\s*\(?|\)$/g, "").trim());
    return [...midi.acc.outputs.values()].filter((o) => !/wavetable|microsoft gs/i.test(o.name) &&
      ins.includes(o.name.replace(/^MIDIOUT\d*\s*\(?|\)$/g, "").trim()));
  }
  function ledOn(id) {
    const p = S?.player, dj = p?.dj;
    const [base, arg] = id.split(":");
    if (base === "loop") return !!(dj?.loop?.on && dj.loop.beats === +arg);
    if (/^kill\d$/.test(id)) return !!dj?.kill?.[+id[4]];
    if (/^cue\d$/.test(id)) return dj?.cues?.[+id[3]] != null;
    if (id === "play") return !!(p?.current && !p.paused);
    if (id === "rec") return !!dj?.rec?.on;
    if (id === "roll_mode") return loopMode === "roll";
    if (id === "shift") return midi.shift;
    return false;
  }
  function midiSendLed(k, on) {
    const r = MKEY_RE.exec(k); if (!r || r[1] === "p") return;
    const ch = r[2] === "*" ? (midi.lastCh.get(`${r[1]}:${r[3]}`) ?? 0) : +r[2];
    const msg = [(r[1] === "n" ? 0x90 : 0xb0) | ch, +r[3], on ? 127 : 0];
    ledOuts().forEach((o) => { try { o.send(msg); } catch {} });
    midi.sent.set(k, on);
  }
  function midiLeds(force) {
    if (!midi.acc) return;
    if (force) midi.sent.clear();
    for (const [k, b] of Object.entries(midi.map)) {
      const act = actById(b.a);
      if (!act || act.kind === "knob") continue;
      const on = midiOpt.led && ledOn(b.a);
      if (midi.sent.get(k) !== on) midiSendLed(k, on);
    }
  }

  // ---- 연결
  function midiUi() {
    const ins = midi.acc ? [...midi.acc.inputs.values()] : [];
    const name = ins.length ? `${ins[0].name}${ins.length > 1 ? ` 외 ${ins.length - 1}` : ""}` : "";
    $("#midiBtn").classList.toggle("on", ins.length > 0);
    $("#midiBtn").textContent = ins.length ? `🎹 ${name}` : "🎹 MIDI";
    $("#djMidiBtn").classList.toggle("on", ins.length > 0);
    const n = Object.keys(midi.map).length;
    $("#djMidiState").textContent = (ins.length ? name : midi.acc ? "장치 없음" : "연결 안 됨") + (n ? ` · ${n}개 연결` : "");
    $("#midiDev").textContent = ins.length ? name : midi.acc ? "장치를 꽂으면 자동으로 잡혀요" : "연결 안 됨";
    $("#midiConnect").hidden = !!midi.acc;
  }
  async function connectMidi(quiet) {
    if (!navigator.requestMIDIAccess) { toast("이 브라우저는 MIDI를 지원하지 않아요. 크롬/엣지에서 열어 주세요.", "error"); return false; }
    try {
      if (!midi.acc) midi.acc = await navigator.requestMIDIAccess();
      const hook = () => {
        const ins = [...midi.acc.inputs.values()];
        ins.forEach((i) => { i.onmidimessage = onMidi; });
        midiUi(); midiLeds(true);
        return ins.length;
      };
      midi.acc.onstatechange = hook;
      const n = hook();
      store.set("midiAuto", "1");
      if (!quiet) toast(n ? "MIDI 컨트롤러 연결됨! 🎹" : "연결된 MIDI 장치가 없어요. USB를 꽂으면 자동으로 잡혀요.", n ? "ok" : "error");
      return true;
    } catch (e) { toast("MIDI 권한이 거부됐어요.", "error"); return false; }
  }
  function openMidiDlg() { renderMidiList(); midiUi(); const d = $("#midiDlg"); if (!d.open) d.showModal(); }
  $("#midiBtn").addEventListener("click", async () => { if (await connectMidi(tab === "dj") && tab === "dj") openMidiDlg(); });
  $("#djMidiBtn").addEventListener("click", () => { openMidiDlg(); if (!midi.acc) connectMidi(true); });
  $("#midiConnect").addEventListener("click", () => connectMidi());
  $("#midiTakeover").checked = midiOpt.takeover;
  $("#midiLed").checked = midiOpt.led;
  $("#midiTakeover").addEventListener("change", (ev) => { midiOpt.takeover = ev.target.checked; store.set("midiTakeover", ev.target.checked ? "1" : "0"); midi.knob.clear(); });
  $("#midiLed").addEventListener("change", (ev) => { midiOpt.led = ev.target.checked; store.set("midiLed", ev.target.checked ? "1" : "0"); midiLeds(); });
  // 4x4 패드 컨트롤러 기본 배치 (노트 36 = 왼쪽 아래)
  const PRESET_4X4 = { 48: "cue0", 49: "cue1", 50: "cue2", 51: "cue3", 44: "loop:1", 45: "loop:2", 46: "loop:4", 47: "loop:8",
    40: "kill0", 41: "kill1", 42: "kill2", 43: "tap", 36: "play", 37: "trans:echo", 38: "trans:brake", 39: "shift" };
  $("#midiPreset").addEventListener("click", () => {
    const ids = new Set(Object.values(PRESET_4X4));
    const clash = Object.entries(midi.map).filter(([k, b]) => ids.has(b.a) || (/^n/.test(k) && +k.split(":")[1] in PRESET_4X4));
    if (clash.length && !confirm(`이미 연결된 ${clash.length}개를 4×4 기본 배치로 바꿀까요?`)) return;
    clash.forEach(([k]) => delete midi.map[k]);
    for (const [n, a] of Object.entries(PRESET_4X4)) if (actById(a)) midi.map[`n*:${n}`] = { a };
    saveMidiMap();
    toast("4×4 기본 배치: 위 줄 핫큐 · 루프 1/2/4/8 · KILL·TAP · 재생/에코/브레이크/SHIFT", "ok");
  });
  $("#midiClear").addEventListener("click", () => {
    if (!Object.keys(midi.map).length || !confirm("MIDI 연결을 모두 지울까요?")) return;
    Object.keys(midi.map).forEach((k) => midiSendLed(k, false));
    midi.map = {}; midi.knob.clear(); saveMidiMap();
  });
  $("#midiExport").addEventListener("click", () => {
    const blob = new Blob([JSON.stringify({ app: "discord-dj-bot", type: "midi-map", version: 1, map: midi.map }, null, 1)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob); a.download = "dj-midi-map.json";
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 5000);
  });
  $("#midiImport").addEventListener("change", async (ev) => {
    const f = ev.target.files[0]; ev.target.value = "";
    if (!f) return;
    try {
      if (f.size > 200000) throw 0;
      const j = JSON.parse(await f.text());
      const src = j && typeof j.map === "object" ? j.map : j;
      const out = {};
      for (const [k, b] of Object.entries(src || {})) {
        if (!MKEY_RE.test(k) || !b || typeof b.a !== "string" || !actById(b.a)) continue;
        out[k] = b.rel ? { a: b.a, rel: true } : { a: b.a };
      }
      if (!Object.keys(out).length) throw 0;
      Object.keys(midi.map).forEach((k) => midiSendLed(k, false));
      midi.map = out; midi.knob.clear(); saveMidiMap();
      toast(`🎹 MIDI 매핑 ${Object.keys(out).length}개를 불러왔어요.`, "ok");
    } catch { toast("MIDI 매핑 파일이 아니에요.", "error"); }
  });
  // 전에 연결했고 권한이 이미 있으면 조용히 다시 연결
  if (store.get("midiAuto", "0") === "1" && navigator.permissions && navigator.requestMIDIAccess) {
    navigator.permissions.query({ name: "midi" }).then((r) => { if (r.state === "granted") connectMidi(true); }).catch(() => {});
  }

  // ------------------------------------------------------------------ 테마
  function setTheme(t) {
    document.documentElement.dataset.theme = t;
    store.set("theme", t);
    $$("[data-theme-btn]").forEach((b) => { b.classList.toggle("on", b.dataset.themeBtn === t); b.setAttribute("aria-checked", b.dataset.themeBtn === t); b.setAttribute("role", "radio"); });
  }
  $$("[data-theme-btn]").forEach((b) => b.addEventListener("click", () => setTheme(b.dataset.themeBtn)));
  setTheme(store.get("theme", "neon"));

  $$("input[type=range]").forEach(paintRange);
  renderPads();
  connect();
  requestAnimationFrame(tick);
})();
