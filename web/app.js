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
  let kit = store.get("kit", "basic");
  let genre = store.get("genre", "all");
  const dragging = new Set(); // 사용자가 지금 만지고 있는 슬라이더
  const KEYS = "1234567890qwertyuiopasdfghjklzxcvbnm".split("");
  const LP_KEYS = "1234qwerasdfzxcv".split("");   // 4x4 런치패드 배치
  const LP_KEYS32 = "12345678qwertyuiasdfghjkzxcvbnm,".split("");   // 8x4 배치
  const lpBig = () => $$("#padGrid .pad:not(.add)").length > 16;
  const keysFor = () => (tab === "lp" ? (lpBig() ? LP_KEYS32 : LP_KEYS) : KEYS);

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
      else if (m.t === "beat_pattern") onBeatPattern(m);
      else if (m.t === "beat_grid") seqFromServer(m);
      else if (m.t === "beat_rev") seqAck(m);
      else if (m.t === "search") { if (!onSearch(m)) showResults(m.results); }
      else if (m.t === "wave") onWave(m);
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
      renderBeat(p.beat);
    } else {
      renderBeat(null);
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
    const rs = $("#botRestart");
    rs.hidden = !b.has_token;
    rs.disabled = b.status === "stopping" || b.status === "starting";
    if (b.note && b.status === "online") pill.title = b.note;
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
    // 태그: 반복 상태(잘 보이게) + 소스 + 켜진 이펙트
    const tags = [];
    if (p && t) {
      if (p.ab) tags.push(`<span class="tag rep">🔁 구간 반복 ${fmt(p.ab[0])}~${fmt(p.ab[1])}</span>`);
      if (p.repeat === "track") tags.push(`<span class="tag rep">🔂 한 곡 반복</span>`);
      else if (p.repeat === "queue") tags.push(`<span class="tag rep">🔁 전체 반복</span>`);
    }
    if (p?.beat?.rec) tags.push(`<span class="tag rep rec">⏺ 비트 녹음 중</span>`);
    else if (p?.beat?.play) tags.push(`<span class="tag rep">🥁 비트 반복 중 · ${p.beat.bars}마디 · 패드 ${p.beat.n}개</span>`);
    for (const [i, d] of (p?.dj?.decks || []).entries()) if (d?.loop?.on) tags.push(`<span class="tag rep">🔁 DJ 루프 ${"AB"[i] || ""} ${d.loop.beats}박${d.loop.slip ? " (롤)" : ""}</span>`);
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
    if (el.parentElement?.classList.contains("knob")) drawKnob(el);
  }

  function renderControls(p) {
    setRange($("#vol"), p.volume); $("#volVal").textContent = (dragging.has($("#vol")) ? $("#vol").value : p.volume) + "%";
    if (p.headroom != null) {
      setRange($("#hr"), p.headroom);
      const hr = dragging.has($("#hr")) ? +$("#hr").value : p.headroom;
      $("#hrVal").textContent = (hr > 0 ? "+" : "") + hr + "dB" + (hr === -12 ? " (기본)" : hr > -6 ? " · 깨질 수 있음" : "");
    }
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
    let pos = posBase + ((performance.now() - posAt) / 1000) * (p.tempo || 1);
    const ab = p.ab;
    if (ab && posBase <= ab[1] + 0.3 && pos > ab[1]) pos = ab[0] + ((pos - ab[1]) % (ab[1] - ab[0]));
    return pos;
  }
  let seekDrag = null, abDrag = null, abNext = "b";   // abNext: 구간 반복 버튼이 다음에 옮길 점
  function tick() {
    const p = S?.player, t = p?.current;
    const dur = t?.duration;
    let pos = seekDrag ?? curPos();
    if (pos != null && dur) pos = Math.min(pos, dur);
    const pct = pos != null && dur ? (pos / dur) * 100 : 0;
    $("#progFill").style.width = pct + "%";
    $("#progKnob").style.left = pct + "%";
    const abEl = $("#progAB"), ab = abDrag ? [abDrag.a, abDrag.b] : p?.ab, abShow = !!(ab && dur);
    abEl.hidden = $("#abHA").hidden = $("#abHB").hidden = !abShow;
    if (abShow) {
      const l = (ab[0] / dur) * 100, r = (ab[1] / dur) * 100;
      abEl.style.left = l + "%"; abEl.style.width = r - l + "%";
      $("#abHA").style.left = l + "%"; $("#abHB").style.left = r + "%";
      $("#abHA").classList.toggle("next", abNext === "a"); $("#abHB").classList.toggle("next", abNext === "b");
    }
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
      const cols = k.pads.length > 16 ? 8 : 4;   // 줄마다 색을 달리 (드럼 / 베이스 / 코드 줄이 한눈에)
      return k.pads.map((label, i) => ({ kind: "lp", key: String(i), emoji: "", label,
        hue: (k.hue + Math.floor(i / cols) * 34 + (i % cols) * 4) % 360, on: false }));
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
    grid.hidden = isDJ || tab === "keys";
    $("#keysPanel").hidden = tab !== "keys";
    $("#myPresets").hidden = tab !== "preset";
    if (tab === "preset") renderMyPresets();
    if (tab === "keys") renderKeys();
    $("#djDeck").hidden = !isDJ;
    $(".layout").classList.toggle("dj-mode", isDJ);
    $(".layout").classList.toggle("lp-mode", tab === "lp");   // PC: 런치패드 탭일 땐 비트 칸을 넓게, 대기열은 아래 가로로   // PC: DJ 탭일 땐 가운데 칸을 넓게
    $("#sizeSeg").style.display = isDJ ? "none" : "";
    const items = isDJ ? [] : padItems();
    renderKitBar();
    const sig = tab + "|" + kit + "|" + genre + "|" + mode + "|" + items.map((x) => x.key + ":" + x.label).join("|");
    if (grid.dataset.sig !== sig) {
      grid.dataset.sig = sig;
      grid.className = "pad-grid size-" + size + (tab === "lp" ? " lp" + (items.length > 16 ? " n32" : "") : "");
      const KEYS = tab === "lp" ? (items.length > 16 ? LP_KEYS32 : LP_KEYS) : keysFor();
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
          (it.kind === "fx" ? `<span class="amtv"></span><span class="amtbar"></span>` : "") +
          (it.del ? `<span class="x" data-del="${esc(it.key)}" title="삭제">✕</span>` : "");
        grid.append(b);
      });
    }
    // 켜짐 상태만 갱신
    const held = new Set(S?.player?.holding || []);
    $$(".pad", grid).forEach((b) => {
      const it = items.find((x) => x.key === b.dataset.key);
      if (!it) return;
      if (b.dataset.kind === "fx") {
        b.classList.toggle("on", it.on || held.has(it.key));
        const a = S?.player?.effects?.amount?.[it.key] ?? 1;
        b.style.setProperty("--amt", Math.min(1, a / 2));
        const v = $(".amtv", b); if (v) v.textContent = Math.abs(a - 1) < 1e-3 ? "" : Math.round(a * 100) + "%";
      }
      if (b.dataset.kind === "scene") b.classList.toggle("on", it.on);
    });
    renderFxAmt();
    $$("#tabsBar button, .tabs button").forEach((t) => t.classList.toggle("on", t.dataset.tab === tab));
    $$("#modeSeg button").forEach((t) => t.classList.toggle("on", t.dataset.mode === mode));
    $$("#sizeSeg button").forEach((t) => t.classList.toggle("on", t.dataset.size === size));
    $("#modeSeg").style.visibility = tab === "fx" ? "visible" : "hidden";
    $("#padHint").innerHTML = isDJ
      ? `데크 A: <kbd>Z</kbd> CUE · <kbd>X</kbd> 재생 · <kbd>C</kbd> SYNC · <kbd>1</kbd>~<kbd>4</kbd> 핫큐 &nbsp;|&nbsp; 데크 B: <kbd>M</kbd> CUE · <kbd>,</kbd> 재생 · <kbd>.</kbd> SYNC · <kbd>7</kbd>~<kbd>0</kbd> 핫큐 &nbsp;|&nbsp; <kbd>←</kbd><kbd>→</kbd> 크로스페이더 · <kbd>T</kbd> 탭 · <kbd>Shift</kbd>+핫큐 = 지우기 · 노브는 끌기/휠, 더블클릭 = 처음 값 · 🎹 MIDI 매핑으로 컨트롤러도 연결돼요`
      : tab === "lp"
      ? `키보드 <kbd>1</kbd>~<kbd>8</kbd> / <kbd>Q</kbd>~<kbd>I</kbd> / <kbd>A</kbd>~<kbd>K</kbd> / <kbd>Z</kbd>~<kbd>,</kbd> 로 패드를 쳐요 (4×4 키트는 왼쪽 네 줄) · <kbd>\`</kbd> 비트 녹음 · 녹음 중에 친 패드는 박자에 맞춰 계속 반복돼요`
      : tab === "keys"
      ? `건반을 누르고 있는 동안 소리가 이어져요 · 키보드 <kbd>A</kbd><kbd>W</kbd><kbd>S</kbd><kbd>E</kbd><kbd>D</kbd><kbd>F</kbd><kbd>T</kbd><kbd>G</kbd>… 가 피아노 건반 (<kbd>A</kbd> = 도) · <kbd>Z</kbd>/<kbd>X</kbd> 옥타브 · <kbd>Shift</kbd> 서스테인 · 🎹 MIDI 키보드를 꽂으면 그대로 연주돼요 (세기·페달 포함)`
      : tab === "scene"
      ? `씬을 누르면 켜지고, <b>불 들어온 씬을 한 번 더 누르면 꺼져서</b> 씬 전 소리로 돌아가요 · 다른 씬을 누르면 바로 바뀌어요`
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
  // 런치패드 화면이 열려 있는 동안은 송출을 켜 둬서 첫 패드부터 바로 나오게
  setInterval(() => { if (tab === "lp" && !document.hidden && S?.player?.connected) warmKit(); }, 45000);

  // ------------------------------------------------------------------ 비트 녹음 (런치패드 루프)
  let BT = null, btAt = 0;
  // 봇이 아직 음성 채널 밖이어도 비트 녹음 줄은 늘 보이게 (누르면 봇이 알아서 들어옴)
  const BEAT0 = { rec: false, play: false, bpm: 90, bars: 2, quant: 16, comp: 200, metro: true, n: 0, pos: 0, len: 1, steps: [] };
  function renderBeat(b) {
    b = b || BEAT0;
    BT = b; btAt = performance.now();
    const bar = $("#beatBar");
    bar.hidden = tab !== "lp";
    $("#bbRec").classList.toggle("on", b.rec);
    $("#bbRec").textContent = b.rec ? "⏹ 녹음 멈춤" : "⏺ 비트 녹음";
    $("#bbPlay").classList.toggle("on", b.play && !b.rec);
    $("#bbPlay").textContent = b.play ? "⏸ 멈춤" : "▶ 반복";
    $("#bbPlay").disabled = !b.n && !b.play;
    $("#bbUndo").disabled = $("#bbClear").disabled = !b.n;
    $("#bbSave").disabled = !b.n;
    $("#bbFollow").classList.toggle("on", !!b.follow);
    $("#bbFollow").textContent = b.follow ? "🔗 노래 박자 따라가는 중" : "🔗 노래 박자 따라가기";
    $("#bbLabel").textContent = b.label ? "🎼 " + b.label : "";
    const bpmIn = $("#bbBpm");
    if (document.activeElement !== bpmIn) bpmIn.value = b.bpm;
    const sp = b.speed || 1;
    $("#bbSpeed").textContent = Math.abs(sp - 1) > 0.004 ? `× ${sp.toFixed(2)} = ${Math.round(b.bpm * sp)} BPM (노래 속도)` : "";
    $$("#bbBars button").forEach((x) => x.classList.toggle("on", +x.dataset.v === b.bars));
    $$("#bbQuant button").forEach((x) => x.classList.toggle("on", +x.dataset.v === b.quant));
    $("#bbMetro").checked = b.metro;
    const comp = $("#bbComp");
    if (document.activeElement !== comp) { comp.value = b.comp; $("#bbCompV").textContent = b.comp + "ms"; }
    const steps = $("#bbSteps"), n = b.bars * 16;
    if (steps.children.length !== n) {
      steps.style.setProperty("--n", n);
      steps.innerHTML = Array.from({ length: n }, (_, i) => `<i class="${i % 4 === 0 ? "beat" : ""}"></i>`).join("");
    }
    const hits = new Set(b.steps);
    [...steps.children].forEach((el, i) => el.classList.toggle("hit", hits.has(i)));
    seqSync(b);
  }
  (function beatAnim() {
    const steps = $("#bbSteps");
    if (BT && !$("#beatBar").hidden) {
      const n = BT.bars * 16;
      let cur = -1;
      if (BT.play) cur = Math.floor((((BT.pos + (performance.now() - btAt) / 1000 / BT.len) % 1) + 1) % 1 * n);
      [...steps.children].forEach((el, i) => el.classList.toggle("now", i === cur));
      seqNow(cur);
    }
    requestAnimationFrame(beatAnim);
  })();
  $("#bbRec").addEventListener("click", () => send("beat_rec"));
  $("#bbPlay").addEventListener("click", () => send("beat_play"));
  $("#bbUndo").addEventListener("click", () => send("beat_undo"));
  $("#bbClear").addEventListener("click", () => { if (confirm("녹음한 비트를 모두 지울까요?")) send("beat_clear"); });
  $("#bbSong").addEventListener("click", () => send("beat_set", { song_bpm: true }));
  $("#bbBpm").addEventListener("change", (ev) => send("beat_set", { bpm: +ev.target.value }));
  $("#bbBars").addEventListener("click", (ev) => { const b = ev.target.closest("[data-v]"); if (b) send("beat_set", { bars: +b.dataset.v }); });
  $("#bbQuant").addEventListener("click", (ev) => { const b = ev.target.closest("[data-v]"); if (b) send("beat_set", { quant: +b.dataset.v }); });
  $("#bbMetro").addEventListener("change", (ev) => send("beat_set", { metro: ev.target.checked }));
  $("#bbComp").addEventListener("input", (ev) => { $("#bbCompV").textContent = ev.target.value + "ms"; });
  $("#bbComp").addEventListener("change", (ev) => send("beat_set", { comp: +ev.target.value }));
  // ---- 자동 비트 · 내 비트
  let bbStyle = store.get("bbStyle", "auto");
  if (![...$("#bbStyle").options].some((o) => o.value === bbStyle)) bbStyle = "auto";
  $("#bbStyle").value = bbStyle;
  $("#bbStyle").addEventListener("change", (ev) => { bbStyle = ev.target.value; store.set("bbStyle", bbStyle); });
  ["bbDrums", "bbBass", "bbChords"].forEach((id) => {
    const el = $("#" + id);
    el.checked = store.get(id, "1") === "1";
    el.addEventListener("change", () => store.set(id, el.checked ? "1" : "0"));
  });
  $("#bbAuto").addEventListener("click", () => {
    if (!S?.player?.current) return toast("노래가 나오고 있을 때 쓸 수 있어요.", "error");
    send("beat_auto", { style: bbStyle, drums: $("#bbDrums").checked, bass: $("#bbBass").checked, chords: $("#bbChords").checked, bars: BT?.bars === 8 ? 8 : 4 });
  });
  $("#bbFollow").addEventListener("click", () => send("beat_follow", { on: !BT?.follow }));
  const MP = {
    get(k) { try { const v = JSON.parse(store.get(k, "{}")); return v && typeof v === "object" ? v : {}; } catch { return {}; } },
    set(k, v) { store.set(k, JSON.stringify(v)); renderMyPresets(); },
  };
  $("#bbSave").addEventListener("click", () => {
    const name = (prompt("비트 이름 (이 컴퓨터에 저장돼요)", BT?.label || "내 비트") || "").trim();
    if (name) send("beat_export", { name: name.slice(0, 40) });
  });
  function onBeatPattern(m) {
    const all = MP.get("myBeats");
    const name = m.name || "비트 " + (Object.keys(all).length + 1);
    all[name] = { ...m.data, saved: Date.now() };
    MP.set("myBeats", all);
    toast(`💾 비트 ‘${name}’ 저장 (이 컴퓨터)`);
  }
  function loadBeat(name) {
    const d = MP.get("myBeats")[name];
    if (d) send("beat_load", { name, data: d });
  }
  $("#bbPresets").addEventListener("change", (ev) => { const n = ev.target.value; ev.target.value = ""; if (n) loadBeat(n); });

  // ---- 비트 찍기 (스텝 시퀀서): 칸 위치 그대로 봇에 보내서 반복 → 와이파이 지연과 상관없이 박자가 정확
  // 줄 = 소리 하나 (키트 패드 또는 악기 음), 칸 = 16분음표. 패턴 전체를 보내고, 봇은 돌던 자리 그대로 이어서 틀어요.
  const NOTE = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"];
  const SQ = { bars: 2, rows: [], rev: -1, timer: 0, inflight: false, want: -1 };
  const srcKey = (s) => s.kit != null ? `k:${s.kit}:${s.i}` : `s:${s.inst}:${(s.notes || []).join(",")}:${s.dur}`;
  function rowName(s) {
    if (s.kit != null) {
      const k = catalog.kits?.find((x) => x.key === s.kit);
      const pad = k?.pads?.[s.i] ?? `#${s.i + 1}`;
      return (k && s.kit !== "basic" ? k.emoji + " " : "") + pad;
    }
    const ins = (catalog.instruments || []).find((x) => x.key === s.inst);
    const n = (s.notes || [])[0] ?? 60;
    return `${ins?.emoji || "🎹"} ${ins?.label || s.inst} ${NOTE[n % 12]}${Math.floor(n / 12) - 1}${s.notes.length > 1 ? " 화음" : ""}`;
  }
  function rowHue(s) {
    if (s.kit != null) { const k = catalog.kits?.find((x) => x.key === s.kit); return ((k?.hue ?? 200) + s.i * 23) % 360; }
    return (catalog.instruments || []).find((x) => x.key === s.inst)?.hue ?? 280;
  }
  function seqDefaults() {   // 처음엔 기본 키트의 드럼 8줄
    if (SQ.rows.length) return;
    const basic = catalog.kits?.find((k) => k.key === "basic");
    const idx = basic ? [0, 1, 2, 3, 4, 5, 7, 10].filter((i) => i < basic.pads.length) : [];
    const kk = basic ? "basic" : kit;
    (idx.length ? idx : [0, 1, 2, 3]).forEach((i) => SQ.rows.push({ src: { kit: kk, i }, g: 0.8, cells: new Map() }));
  }
  function seqSync(b) {
    if (!catalog?.kits) return;
    seqDefaults();
    if (!SQ.timer && !SQ.inflight) {
      if (b.bars !== SQ.bars) SQ.bars = b.bars;
      // 다른 데서(녹음 · 자동 비트 · 불러오기 · 다른 사람) 패턴이 바뀌었으면 받아 오기
      if (b.rev != null && b.rev !== SQ.rev && SQ.want !== b.rev) { SQ.want = b.rev; send("beat_get"); }
    }
    seqRender();
  }
  function seqFromServer(m) {
    if (SQ.timer || SQ.inflight) return;   // 내가 고치는 중이면 내 것 우선
    const d = m.data || {};
    SQ.rev = m.rev; SQ.want = m.rev;
    SQ.bars = d.bars || SQ.bars;
    const n = SQ.bars * 16;
    SQ.rows.forEach((r) => r.cells.clear());
    for (const h of d.hits || []) {
      const src = h.kit != null ? { kit: h.kit, i: h.i } : { inst: h.inst, notes: h.notes, dur: h.dur };
      const key = srcKey(src);
      let row = SQ.rows.find((r) => srcKey(r.src) === key);
      if (!row) { row = { src, g: h.g ?? 0.8, cells: new Map() }; SQ.rows.push(row); }
      row.cells.set(((Math.round((h.f || 0) * n) % n) + n) % n, h.g ?? row.g);
    }
    seqRender();
  }
  function seqAck(m) { SQ.inflight = false; SQ.rev = m.rev; SQ.want = m.rev; }
  function seqPush() {   // 고친 뒤 0.12초 모아서 한 번에
    clearTimeout(SQ.timer);
    SQ.timer = setTimeout(() => {
      SQ.timer = 0;
      const n = SQ.bars * 16;
      const hits = SQ.rows.flatMap((r) => [...r.cells].map(([s, g]) => ({ ...r.src, g, f: s / n })));
      SQ.inflight = true;
      setTimeout(() => { SQ.inflight = false; }, 4000);   // 응답이 안 와도 4초 뒤엔 다시 받아 올 수 있게
      send("beat_grid", { data: { bars: SQ.bars, hits } });
    }, 120);
  }
  function seqRender() {
    const box = $("#seqGrid"), n = SQ.bars * 16;
    $("#seq").classList.toggle("fold", store.get("seqFold", "0") === "1");
    $("#seqFold").classList.toggle("on", store.get("seqFold", "0") !== "1");
    $("#seqCopy").hidden = SQ.bars < 2;
    box.style.setProperty("--n", n);
    const sig = SQ.rows.map((r) => srcKey(r.src)).join("|") + "#" + SQ.bars + "#" + (catalog.kits || []).length;
    if (box.dataset.sig !== sig) {
      box.dataset.sig = sig;
      box.innerHTML = SQ.rows.map((r, ri) => `<div class="seq-row" data-r="${ri}" style="--h:${rowHue(r.src)}">` +
        `<button type="button" class="seq-name" data-r="${ri}" title="눌러서 소리 듣기">${esc(rowName(r.src))}</button>` +
        `<span class="seq-cells">${Array.from({ length: n }, (_, k) => `<i class="${k % 16 === 0 && k ? "bar" : k % 4 === 0 ? "beat" : ""}"></i>`).join("")}</span>` +
        `<button type="button" class="x" data-rdel="${ri}" title="이 줄 빼기">✕</button></div>`).join("");
    }
    [...box.children].forEach((rowEl, ri) => {
      const r = SQ.rows[ri];
      [...rowEl.children[1].children].forEach((c, k) => c.classList.toggle("on", !!r?.cells.has(k)));
    });
    // 줄 추가 목록: 지금 고른 키트의 패드
    const add = $("#seqAdd"), k = catalog.kits?.find((x) => x.key === kit);
    const asig = kit + (k?.pads.length || 0);
    if (k && add.dataset.sig !== asig) {
      add.dataset.sig = asig;
      add.innerHTML = `<option value="">＋ 줄 추가…</option>` + k.pads.map((label, i) => `<option value="${i}">${esc(k.emoji + " " + label)}</option>`).join("");
    }
  }
  let seqLastNow = -2;
  function seqNow(cur) {
    if (cur === seqLastNow) return;
    seqLastNow = cur;
    $$("#seqGrid .seq-cells").forEach((cells) => [...cells.children].forEach((c, k) => c.classList.toggle("now", k === cur)));
  }
  let seqPaint = null;   // 끌어서 여러 칸: 첫 칸에서 켰으면 계속 켜고, 껐으면 계속 끔
  function seqCell(el) {
    const rowEl = el.closest(".seq-row"), cells = el.parentElement;
    if (!rowEl || !cells?.classList.contains("seq-cells")) return null;
    return { r: SQ.rows[+rowEl.dataset.r], step: [...cells.children].indexOf(el), el };
  }
  function seqSet(c, on) {
    if (!c?.r || c.r.cells.has(c.step) === on) return;
    if (on) c.r.cells.set(c.step, c.r.g); else c.r.cells.delete(c.step);
    c.el.classList.toggle("on", on);
    seqPush();
  }
  $("#seqGrid").addEventListener("pointerdown", (ev) => {
    const name = ev.target.closest(".seq-name");
    if (name) { const r = SQ.rows[+name.dataset.r]; if (r?.src.kit != null) send("lp", { kit: r.src.kit, i: r.src.i }); return; }
    const del = ev.target.closest("[data-rdel]");
    if (del) { SQ.rows.splice(+del.dataset.rdel, 1); seqRender(); seqPush(); return; }
    if (ev.target.tagName !== "I") return;
    const c = seqCell(ev.target);
    if (!c) return;
    ev.preventDefault();
    seqPaint = !c.r.cells.has(c.step);
    seqSet(c, seqPaint);
  });
  $("#seqGrid").addEventListener("pointermove", (ev) => {
    if (seqPaint === null) return;
    const el = document.elementFromPoint(ev.clientX, ev.clientY);   // 터치로 끌 때도 지나가는 칸을 찾게
    if (el?.tagName === "I") seqSet(seqCell(el), seqPaint);
  });
  window.addEventListener("pointerup", () => { seqPaint = null; });
  window.addEventListener("pointercancel", () => { seqPaint = null; });
  $("#seqCopy").addEventListener("click", () => {
    const p = 0;
    for (const r of SQ.rows) {
      const src = [...r.cells].filter(([s]) => Math.floor(s / 16) === p);
      r.cells = new Map(src);
      for (let q = 0; q < SQ.bars; q++) if (q !== p) for (const [s, g] of src) r.cells.set(q * 16 + (s % 16), g);
    }
    seqRender(); seqPush();
    toast("⧉ 1마디를 나머지 마디에 복사했어요");
  });
  $("#seqAdd").addEventListener("change", (ev) => {
    const i = ev.target.value; ev.target.value = "";
    if (i === "") return;
    const src = { kit, i: +i };
    if (SQ.rows.some((r) => srcKey(r.src) === srcKey(src))) return toast("이미 있는 줄이에요.");
    SQ.rows.push({ src, g: 0.8, cells: new Map() });
    seqRender();
  });
  $("#seqWipe").addEventListener("click", () => {
    if (!SQ.rows.some((r) => r.cells.size) || !confirm("찍은 칸을 모두 지울까요?")) return;
    SQ.rows.forEach((r) => r.cells.clear());
    seqRender(); seqPush();
  });
  $("#seqFold").addEventListener("click", () => { store.set("seqFold", store.get("seqFold", "0") === "1" ? "0" : "1"); seqRender(); });
  // ---- 설정 프리셋 (이 컴퓨터)
  function snapSettings() {
    const p = S?.player || {};
    const out = { volume: p.volume, sfx_volume: p.sfx_volume, crossfade: p.crossfade, headroom: p.headroom, autoplay: p.autoplay, kit, keys: { inst: kInst, vol: p.keys?.vol ?? 100 }, saved: Date.now() };
    if (p.effects) out.fx = p.effects;
    if (BT) out.beat = { bars: BT.bars, quant: BT.quant, comp: BT.comp, metro: BT.metro, follow: !!BT.follow };
    return out;
  }
  function applySettings(name) {
    const d = MP.get("mySettings")[name];
    if (!d) return;
    if (d.kit && catalog.kits?.some((k) => k.key === d.kit)) { kit = d.kit; store.set("kit", kit); warmKit(); }
    if (d.keys?.inst) { kInst = d.keys.inst; store.set("inst", kInst); }
    send("settings_apply", { ...d, name });
    renderPads();
  }
  function renderMyPresets() {
    const chip = (kind, n, i) => `<span class="mp-item" style="--h:${HUES[(i * 7 + (kind === "set" ? 4 : 11)) % HUES.length]}"><button type="button" data-mp="${kind}" data-name="${esc(n)}">${kind === "set" ? "⚙️" : "🥁"} ${esc(n)}</button><button type="button" class="x" data-mpdel="${kind}" data-name="${esc(n)}" title="지우기">✕</button></span>`;
    const sets = Object.keys(MP.get("mySettings")), beats = Object.keys(MP.get("myBeats"));
    $("#mpSettings").innerHTML = sets.length ? sets.map((n, i) => chip("set", n, i)).join("") : `<small class="mp-empty">아직 없어요. 소리를 맞춘 뒤 ＋ 지금 설정 저장</small>`;
    $("#mpBeats").innerHTML = beats.length ? beats.map((n, i) => chip("beat", n, i)).join("") : `<small class="mp-empty">아직 없어요.</small>`;
    const sel = $("#bbPresets");
    sel.innerHTML = `<option value="">📂 내 비트${beats.length ? ` (${beats.length})` : ""}…</option>` + beats.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`).join("");
    sel.disabled = !beats.length;
  }
  $("#myPresets").addEventListener("click", (ev) => {
    const del = ev.target.closest("[data-mpdel]");
    if (del) {
      const k = del.dataset.mpdel === "set" ? "mySettings" : "myBeats", n = del.dataset.name;
      if (confirm(`‘${n}’을(를) 이 컴퓨터에서 지울까요?`)) { const all = MP.get(k); delete all[n]; MP.set(k, all); }
      return;
    }
    const b = ev.target.closest("[data-mp]"); if (!b) return;
    flash(b);
    if (b.dataset.mp === "set") applySettings(b.dataset.name); else loadBeat(b.dataset.name);
  });
  $("#mpSave").addEventListener("click", () => {
    if (!S?.player) return toast("서버를 먼저 골라 주세요.", "error");
    const name = (prompt("설정 이름 (이 컴퓨터에 저장돼요)", "") || "").trim().slice(0, 40);
    if (!name) return;
    const all = MP.get("mySettings"); all[name] = snapSettings(); MP.set("mySettings", all);
    toast(`⚙️ 설정 ‘${name}’ 저장 (이 컴퓨터)`);
  });
  $("#mpExport").addEventListener("click", () => {
    const blob = new Blob([JSON.stringify({ app: "discord-dj-bot", v: 1, settings: MP.get("mySettings"), beats: MP.get("myBeats") }, null, 1)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob); a.download = "dj-presets.json"; a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 5000);
  });
  $("#mpImport").addEventListener("change", async (ev) => {
    const f = ev.target.files?.[0]; ev.target.value = "";
    if (!f) return;
    try {
      const d = JSON.parse(await f.text());
      const s = { ...MP.get("mySettings"), ...(d.settings || {}) }, b = { ...MP.get("myBeats"), ...(d.beats || {}) };
      MP.set("mySettings", s); MP.set("myBeats", b);
      toast(`⬆ 설정 ${Object.keys(d.settings || {}).length}개 · 비트 ${Object.keys(d.beats || {}).length}개 가져옴`);
    } catch { toast("프리셋 파일을 읽지 못했어요.", "error"); }
  });
  $("#kitBar").addEventListener("click", (ev) => {
    if (ev.target.closest("[data-kit-rescan]")) { send("lp_rescan"); return; }
    const g = ev.target.closest("[data-genre]");
    if (g) { genre = g.dataset.genre; store.set("genre", genre); renderPads(); return; }
    const b = ev.target.closest("[data-kit]"); if (!b) return;
    kit = b.dataset.kit; store.set("kit", kit); warmKit(); renderPads();
  });
  // ------------------------------------------------------------------ 건반 (가상악기)
  const PC_KEYS = "awsedftgyhujkolp;'";        // A = 도, W = 도#, S = 레 … (DAW 표준 배치)
  let kInst = store.get("inst", "piano"), kOct = +store.get("oct", 4), pedal = false, kSynced = false;
  const noteSrc = new Map();                    // 음 → 누르고 있는 손(포인터·키보드·MIDI)
  const pcHeld = new Map();
  const pianoOcts = () => (window.innerWidth < 640 ? 2 : window.innerWidth < 1100 ? 3 : 4);
  function buildPiano() {
    const el = $("#piano"), n = pianoOcts(), base = 12 * (kOct + 1);
    const sig = n + "|" + kOct;
    if (el.dataset.sig === sig) return;
    el.dataset.sig = sig;
    const whites = [], blacks = [];
    for (let i = 0; i <= n * 12; i++) {
      const nn = base + i, pc = i % 12, black = [1, 3, 6, 8, 10].includes(pc);
      const lbl = pc === 0 ? `C${Math.floor(nn / 12) - 1}` : "";
      const pk = i < PC_KEYS.length ? PC_KEYS[i].toUpperCase() : "";
      if (black) blacks.push({ nn, after: whites.length, pk });
      else whites.push(`<div class="wk" data-n="${nn}"><span class="pk">${pk}</span><span class="nl">${lbl}</span></div>`);
    }
    const W = whites.length;
    el.innerHTML = whites.join("") + blacks.map((b) =>
      `<div class="bk" data-n="${b.nn}" style="left:calc(${b.after} * 100% / ${W} - 100% / ${W} * .3); width:calc(100% / ${W} * .6)"><span class="pk">${b.pk}</span></div>`).join("");
    $("#kpOct").textContent = "C" + kOct;
    paintKeys();
  }
  function paintKeys() { $$("#piano [data-n]").forEach((k) => k.classList.toggle("down", noteSrc.has(+k.dataset.n))); }
  function noteDown(n, v, src) {
    const hands = noteSrc.get(n) || new Set();
    if (hands.has(src)) return;
    hands.add(src); noteSrc.set(n, hands);
    send("note", { n, on: 1, v: Math.round(v), inst: kInst });
    const k = $(`#piano [data-n="${n}"]`); if (k) k.classList.add("down");
  }
  function noteUp(n, src) {
    const hands = noteSrc.get(n); if (!hands || !hands.has(src)) return;
    hands.delete(src);
    if (hands.size) return;
    noteSrc.delete(n);
    send("note", { n, on: 0 });
    const k = $(`#piano [data-n="${n}"]`); if (k) k.classList.remove("down");
  }
  function allNotesUp() {
    for (const n of [...noteSrc.keys()]) { noteSrc.delete(n); send("note", { n, on: 0 }); }
    pcHeld.clear(); paintKeys(); if (pedal) setPedal(false);
  }
  function setPedal(on) { if (pedal === on) return; pedal = on; $("#kpPedal").classList.toggle("on", on); send("keys_set", { pedal: on }); }
  function setOct(o) { kOct = Math.max(0, Math.min(7, o)); store.set("oct", kOct); buildPiano(); }
  function pianoKey(ev, down) {
    if (ev.key === "Shift") { setPedal(down); return; }
    const k = ev.key.toLowerCase();
    if (down && !ev.repeat && (k === "z" || k === "x")) { ev.preventDefault(); setOct(kOct + (k === "x" ? 1 : -1)); return; }
    const i = PC_KEYS.indexOf(k);
    if (i < 0) return;
    ev.preventDefault();
    if (down) { if (ev.repeat || pcHeld.has(k)) return; const n = 12 * (kOct + 1) + i; pcHeld.set(k, n); noteDown(n, 100, "pc:" + k); }
    else { const n = pcHeld.get(k); if (n == null) return; pcHeld.delete(k); noteUp(n, "pc:" + k); }
  }
  function renderKeys() {
    const box = $("#kpInsts"), list = catalog.instruments || [];
    const sig = kInst + "|" + list.length;
    if (box.dataset.sig !== sig) {
      box.dataset.sig = sig;
      box.innerHTML = list.map((i) => `<button type="button" class="chip${i.key === kInst ? " on" : ""}" style="--h:${i.hue}" data-inst="${esc(i.key)}">${esc(i.emoji)} ${esc(i.label)}</button>`).join("");
    }
    const ks = S?.player?.keys;
    if (ks) {
      const vol = $("#kpVol");
      if (document.activeElement !== vol) { vol.value = ks.vol; $("#kpVolV").textContent = ks.vol; }
      if (!kSynced && ks.inst !== kInst) send("keys_set", { inst: kInst });   // 이 화면에서 고른 악기로 맞춤
      kSynced = true;
      if (ks.pedal !== pedal) { pedal = ks.pedal; $("#kpPedal").classList.toggle("on", pedal); }
    }
    buildPiano();
  }
  (() => {
    const el = $("#piano"), ptr = new Map();
    const at = (x, y) => { const k = document.elementFromPoint(x, y)?.closest?.("#piano [data-n]"); return k ? +k.dataset.n : null; };
    const vel = (ev, n) => {   // 건반 아래쪽을 누를수록 세게
      const k = $(`#piano [data-n="${n}"]`); if (!k) return 100;
      const r = k.getBoundingClientRect(); return 45 + 82 * Math.min(1, Math.max(0, (ev.clientY - r.top) / r.height));
    };
    el.addEventListener("pointerdown", (ev) => {
      const n = at(ev.clientX, ev.clientY); if (n == null) return;
      ev.preventDefault(); try { el.setPointerCapture(ev.pointerId); } catch {}
      ptr.set(ev.pointerId, n); noteDown(n, vel(ev, n), "p" + ev.pointerId);
    });
    el.addEventListener("pointermove", (ev) => {   // 누른 채로 미끄러지면 글리산도
      if (!ptr.has(ev.pointerId)) return;
      const n = at(ev.clientX, ev.clientY), old = ptr.get(ev.pointerId);
      if (n == null || n === old) return;
      noteUp(old, "p" + ev.pointerId); ptr.set(ev.pointerId, n); noteDown(n, vel(ev, n), "p" + ev.pointerId);
    });
    const up = (ev) => { const n = ptr.get(ev.pointerId); if (n == null) return; ptr.delete(ev.pointerId); noteUp(n, "p" + ev.pointerId); };
    el.addEventListener("pointerup", up); el.addEventListener("pointercancel", up); el.addEventListener("lostpointercapture", up);
    el.addEventListener("contextmenu", (ev) => ev.preventDefault());
    $("#kpInsts").addEventListener("click", (ev) => {
      const b = ev.target.closest("[data-inst]"); if (!b) return;
      kInst = b.dataset.inst; store.set("inst", kInst); send("keys_set", { inst: kInst }); renderKeys();
    });
    $("#kpOctDn").addEventListener("click", () => setOct(kOct - 1));
    $("#kpOctUp").addEventListener("click", () => setOct(kOct + 1));
    $("#kpPedal").addEventListener("click", () => setPedal(!pedal));
    $("#kpPanic").addEventListener("click", () => { allNotesUp(); send("keys_set", { panic: true }); });
    $("#kpVol").addEventListener("input", (ev) => { $("#kpVolV").textContent = ev.target.value; });
    $("#kpVol").addEventListener("change", (ev) => send("keys_set", { vol: +ev.target.value }));
    window.addEventListener("resize", () => { if (tab === "keys") buildPiano(); });
    window.addEventListener("blur", () => { if (noteSrc.size) allNotesUp(); });
  })();

  // ---- 이펙트 세기 (켜진 이펙트마다 슬라이더 · 패드 위에서 마우스 휠로도 조절)
  let amtT = null;
  function sendAmt(key, pct, enable) {
    clearTimeout(amtT);
    amtT = setTimeout(() => send("fx_amount", { key, amount: pct, enable }), 120);
  }
  function renderFxAmt() {
    const box = $("#fxAmt"), eff = S?.player?.effects;
    box.hidden = tab !== "fx" || !eff?.active?.length;
    if (box.hidden) return;
    const sig = eff.active.join(",");
    if (box.dataset.sig !== sig) {
      box.dataset.sig = sig;
      const fx = Object.fromEntries(catalog.fx.map((f) => [f.key, f]));
      box.innerHTML = `<div class="fa-title">🎚️ 켜진 이펙트 세기 <small>100% = 기본 · 0%면 꺼진 것과 같아요 · 패드 위에서 마우스 휠로도 조절</small></div>` +
        eff.active.map((k) => `<label class="fa-row" data-k="${esc(k)}"><span class="fa-name">${esc(fx[k]?.emoji || "")} ${esc(fx[k]?.label || k)}</span>
          <input type="range" min="0" max="200" step="5" value="100"><b>100%</b>
          <button type="button" class="mini" data-reset title="기본(100%)으로">↺</button></label>`).join("");
    }
    $$(".fa-row", box).forEach((r) => {
      const inp = $("input", r), a = Math.round((eff.amount?.[r.dataset.k] ?? 1) * 100);
      if (document.activeElement !== inp && !inp._drag) { inp.value = a; $("b", r).textContent = a + "%"; }
    });
  }
  (() => {
    const box = $("#fxAmt");
    box.addEventListener("input", (ev) => {
      const r = ev.target.closest(".fa-row"); if (!r || ev.target.type !== "range") return;
      ev.target._drag = true; $("b", r).textContent = ev.target.value + "%"; sendAmt(r.dataset.k, +ev.target.value, false);
    });
    box.addEventListener("change", (ev) => { ev.target._drag = false; });
    box.addEventListener("click", (ev) => {
      const b = ev.target.closest("[data-reset]"); if (!b) return;
      ev.preventDefault(); const r = b.closest(".fa-row"); send("fx_amount", { key: r.dataset.k, amount: 100, enable: false });
    });
    $("#padGrid").addEventListener("wheel", (ev) => {
      const b = ev.target.closest('.pad[data-kind="fx"]'); if (!b) return;
      ev.preventDefault();
      const cur = Math.round((S?.player?.effects?.amount?.[b.dataset.key] ?? 1) * 100);
      const nv = Math.max(0, Math.min(200, cur + (ev.deltaY < 0 ? 10 : -10)));
      if (S?.player?.effects) { S.player.effects.amount = { ...(S.player.effects.amount || {}), [b.dataset.key]: nv / 100 }; renderPads(); }
      sendAmt(b.dataset.key, nv, true);
      toast(`${$(".lbl", b)?.textContent || ""} 세기 ${nv}%`);
    }, { passive: false });
  })();

  function flash(b) { b.classList.remove("flash"); void b.offsetWidth; b.classList.add("flash"); }

  function padDown(b) {
    const kind = b.dataset.kind, key = b.dataset.key;
    if (kind === "fx") {
      if (mode === "hold") { b.classList.add("on"); send("fx_hold", { key, down: true }); }
      else { b.classList.toggle("on"); send("fx_toggle", { key }); }
    } else if (kind === "lp") { flash(b); send("lp", { kit, i: +key }); }
    else if (kind === "scene") {   // 켜진 씬을 다시 누르면 꺼짐 (화면은 바로 반영)
      const wasOn = b.classList.contains("on");
      $$('#padGrid .pad[data-kind="scene"].on').forEach((x) => x.classList.remove("on"));
      if (!wasOn) b.classList.add("on");
      flash(b); send("scene", { key });
    }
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
    if (tab === "lp" && ev.code === "Backquote") { ev.preventDefault(); if (!ev.repeat) send("beat_rec"); return; }
    if (tab === "keys") { pianoKey(ev, true); return; }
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
    if (tab === "keys" || pcHeld.size) pianoKey(ev, false);
    const b = keyHeld.get(ev.key.toLowerCase());
    if (!b) return;
    keyHeld.delete(ev.key.toLowerCase());
    padUp(b);
  });
  window.addEventListener("blur", () => { for (const b of keyHeld.values()) padUp(b); keyHeld.clear(); });

  $$(".tabs button").forEach((b) => b.addEventListener("click", () => { if (tab === "keys" && b.dataset.tab !== "keys") allNotesUp(); tab = b.dataset.tab; store.set("tab", tab);
    if (tab === "lp") warmKit();
    renderPads(); renderBeat(S?.player?.beat || null); }));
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
      if (el.id === "hr") $("#hrVal").textContent = el.value + "dB";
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
    const an = p.auto_next;
    const sig = (p.queue || []).map((t) => t.qid).join(",") + "|" + (an ? an.qid : "");
    $("#qCount").textContent = `${p.queue_len || 0}곡`;
    $("#qEmpty").hidden = !!(p.queue && p.queue.length) || !!an;
    if (ol.dataset.sig === sig) return;
    ol.dataset.sig = sig;
    ol.innerHTML = (p.queue || []).map((t) => `
      <li draggable="true" data-qid="${t.qid}">
        <img src="${esc(t.thumb || "")}" alt="" loading="lazy" onerror="this.style.visibility='hidden'">
        <div class="qt"><b title="${esc(t.title)}">${esc(t.title)}</b><small>${t.auto ? `<em class="qauto" title="자동재생이 고른 곡 · 곡을 넣으면 그 곡이 먼저 나와요">🤖 자동</em> ` : ""}${esc(t.author || "")} · ${fmt(t.duration)}</small></div>
        <div class="qa">
          <button class="mini" data-q="play" title="바로 재생">▶</button>
          <button class="mini" data-q="top" title="맨 위로">⤒</button>
          <button class="mini" data-q="remove" title="빼기">✕</button>
        </div>
      </li>`).join("") + (p.queue_len > (p.queue || []).length ? `<li class="more">… 외 ${p.queue_len - p.queue.length}곡</li>` : "") +
      (an ? `<li class="auto-next" title="대기열이 비어 있어서, 지금 곡이 끝나면 자동재생으로 이 곡이 나와요 (곡을 넣으면 넣은 곡이 먼저)">
        <img src="${esc(an.thumb || "")}" alt="" loading="lazy" onerror="this.style.visibility='hidden'">
        <div class="qt"><b title="${esc(an.title)}">${esc(an.title)}</b><small><em class="qauto">🤖 다음 자동 곡</em> ${esc(an.author || "")} · ${fmt(an.duration)}</small></div>
      </li>` : "");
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
    renderVoiceHealth(p?.voice_info);
  }
  function renderVoiceHealth(v) {
    const box = $("#vHealth");
    box.hidden = !v?.on;
    if (!v?.on) return;
    const enc = v.e2ee ? (v.ready ? "🔒 암호화 OK" : "⚠️ 암호화 준비 안 됨 (안 들릴 수 있음)") : "🔓 암호화 없음";
    const bad = (v.e2ee && !v.ready) || v.mix_ms > 15;
    box.classList.toggle("bad", bad);
    $("#vHealthTxt").textContent = `${enc} · 핑 ${v.ping ?? "?"}ms · 프레임 ${v.mix_ms}ms${v.slow ? ` · 끊김 ${v.slow}` : ""}`;
    $("#vHealthTxt").title = "프레임: 소리 20ms를 만드는 데 걸리는 평균 시간 (20ms 넘으면 끊김)";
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
  // 구간 반복 (A-B)
  const fmtAB = (s) => fmt(s) + "." + Math.floor((s % 1) * 10);
  function renderAB() {
    const ab = S?.player?.ab, t = S?.player?.current;
    if (!ab) abNext = "b";
    $("#abOff").hidden = !ab;
    const btn = $("#abBtn");
    btn.classList.toggle("on", !!ab);
    btn.textContent = !ab ? "🔁 구간 반복" : abNext === "b" ? "🅱 끝점을 여기로" : "🅰 시작점을 여기로";
    $("#abInfo").textContent = ab
      ? `🔁 ${fmtAB(ab[0])} ~ ${fmtAB(ab[1])} 반복 중 · 누를 때마다 🅱 → 🅰 번갈아 · 진행바의 A·B 손잡이를 끌어도 돼요`
      : t?.live ? "라이브는 구간 반복이 안 돼요" : "누르면 지금 위치(🅰)부터 8초(🅱)가 바로 반복돼요 · 박자에 맞춰 자동 조정";
    $("#abBar").classList.toggle("active", !!ab);
  }
  function abPress() {
    const pos = curPos(), t = S?.player?.current;
    if (pos == null || !t) return toast("재생 중인 곡이 없어요.", "error");
    if (t.live) return toast("라이브는 구간 반복이 안 돼요.", "error");
    const ab = S?.player?.ab, dur = t.duration || 1e9;
    if (!ab) { send("ab", { a: pos, b: Math.min(dur - 0.1, pos + 8), snap: true }); abNext = "b"; }
    else if (abNext === "b") {
      if (pos - ab[0] < 0.5) return toast("끝점은 시작점보다 뒤여야 해요.", "error");
      send("ab", { a: ab[0], b: pos, snap: true }); abNext = "a";
    } else {
      if (ab[1] - pos < 0.5) return toast("시작점은 끝점보다 앞이어야 해요.", "error");
      send("ab", { a: pos, b: ab[1], snap: true }); abNext = "b";
    }
    renderAB();
  }
  $("#abBtn").addEventListener("click", abPress);
  $("#abOff").addEventListener("click", () => { abNext = "b"; send("ab", { clear: true }); renderAB(); });
  (() => {   // 진행바의 A · B 손잡이 끌기
    const barEl = $("#progress .bar");
    const secAt = (ev) => {
      const r = barEl.getBoundingClientRect(), dur = S?.player?.current?.duration;
      return dur ? Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width)) * dur : null;
    };
    [["#abHA", 0], ["#abHB", 1]].forEach(([id, which]) => {
      const h = $(id);
      h.addEventListener("pointerdown", (ev) => {
        const ab = S?.player?.ab; if (!ab) return;
        ev.stopPropagation(); ev.preventDefault();
        h.setPointerCapture(ev.pointerId); abDrag = { which, a: ab[0], b: ab[1] };
      });
      h.addEventListener("pointermove", (ev) => {
        if (!abDrag) return;
        const s = secAt(ev); if (s == null) return;
        if (abDrag.which === 0) abDrag.a = Math.min(s, abDrag.b - 0.5); else abDrag.b = Math.max(s, abDrag.a + 0.5);
      });
      h.addEventListener("pointerup", (ev) => { ev.stopPropagation(); if (!abDrag) return; const d = abDrag; abDrag = null; send("ab", { a: d.a, b: d.b, snap: true }); });
      h.addEventListener("pointercancel", () => { abDrag = null; });
    });
  })();
  setInterval(renderAB, 300);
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
  $("#botRestart").addEventListener("click", () => {
    if (S?.player?.connected && !confirm("봇을 다시 켤까요? 잠깐 끊겼다가 같은 음성 채널로 돌아와서 이어서 틀어요.")) return;
    send("restart_bot");
  });

  // ------------------------------------------------------------------ DJ 테이블 (데크 A / B + 믹서)
  const AB = "AB";
  const BEAT_LABEL = { 0.125: "1/8", 0.25: "1/4", 0.5: "1/2", 1: "1", 2: "2", 4: "4", 8: "8", 16: "16" };
  const CUE_HUES = [0, 120, 210, 45, 290, 170, 25, 330];
  let DJ = null, djAt = 0;                       // 마지막 DJ 상태와 받은 시각 (위치 보간용)
  const waves = new Map(), waveReq = new Set();  // 곡 키 → 파형
  let waveZoom = Math.min(24, Math.max(3, +store.get("waveZoom", "8")));   // 스크롤 파형에 보이는 초
  const pRange = [0, 1].map((i) => (store.get("pRange" + i, "8") === "16" ? 16 : 8));
  const lmode = [0, 1].map((i) => store.get("lmode" + i, "loop"));
  const rollHeld = [null, null];
  const dkEl = (i) => $("#dk" + i);
  const stripEl = (i) => $(`#djMixer .strip[data-deck="${i}"]`);

  // ---- 노브 (숨은 range input을 감싸서 MIDI·슬라이더 코드와 그대로 호환)
  function knobHTML(attr, label, min, max, step, val) {
    return `<div class="knob" title="위아래로 끌기 · 휠 · 더블클릭 = 처음 값"><input type="range" ${attr} min="${min}" max="${max}" step="${step}" value="${val}" data-def="${val}" tabindex="-1" aria-label="${label}">` +
      `<svg viewBox="0 0 44 44" aria-hidden="true"><circle class="kn-bg" cx="22" cy="22" r="17"/><path class="kn-arc"/><line class="kn-ptr" x1="22" y1="22" x2="22" y2="9"/></svg><small>${label}</small></div>`;
  }
  function arcPath(r, a0, a1) {
    if (a1 - a0 < 0.5) return "";
    const p = (a) => [22 + r * Math.sin(a * Math.PI / 180), 22 - r * Math.cos(a * Math.PI / 180)];
    const [x0, y0] = p(a0), [x1, y1] = p(a1);
    return `M${x0.toFixed(2)} ${y0.toFixed(2)} A${r} ${r} 0 ${a1 - a0 > 180 ? 1 : 0} 1 ${x1.toFixed(2)} ${y1.toFixed(2)}`;
  }
  function drawKnob(inp) {
    const k = inp.closest(".knob"); if (!k) return;
    const min = +inp.min, max = +inp.max, v = +inp.value, d = +inp.dataset.def;
    const ang = (x) => -135 + ((x - min) / (max - min)) * 270;
    const a0 = ang(d), a1 = ang(v);
    k.querySelector(".kn-ptr").setAttribute("transform", `rotate(${a1.toFixed(1)} 22 22)`);
    k.querySelector(".kn-arc").setAttribute("d", arcPath(17, Math.min(a0, a1), Math.max(a0, a1)));
    k.classList.toggle("moved", Math.abs(v - d) > 1e-6);
  }
  function wireKnob(k) {
    const inp = $("input", k);
    let y0 = null, v0 = 0;
    const set = (v) => { inp.value = v; inp.dispatchEvent(new Event("input")); };
    k.addEventListener("pointerdown", (ev) => { ev.preventDefault(); try { k.setPointerCapture(ev.pointerId); } catch {} y0 = ev.clientY; v0 = +inp.value; dragging.add(inp); });
    k.addEventListener("pointermove", (ev) => { if (y0 === null) return; set(v0 + ((y0 - ev.clientY) / 160) * (+inp.max - +inp.min) * (ev.shiftKey ? 0.25 : 1)); });
    const end = () => { if (y0 === null) return; y0 = null; inp.dispatchEvent(new Event("change")); };
    k.addEventListener("pointerup", end); k.addEventListener("pointercancel", end);
    k.addEventListener("dblclick", () => { set(+inp.dataset.def); inp.dispatchEvent(new Event("change")); });
    k.addEventListener("wheel", (ev) => {
      ev.preventDefault(); dragging.add(inp);
      set(+inp.value - Math.sign(ev.deltaY) * (+inp.max - +inp.min) / 40);
      clearTimeout(k._wt); k._wt = setTimeout(() => inp.dispatchEvent(new Event("change")), 220);
    }, { passive: false });
    inp.addEventListener("input", () => drawKnob(inp));
    drawKnob(inp);
  }
  function vfaderDbl(el) { el.addEventListener("dblclick", () => { el.value = el.dataset.def; el.dispatchEvent(new Event("input")); el.dispatchEvent(new Event("change")); }); }

  function deckHTML(i) {
    const hc = [0, 1, 2, 3, 4, 5, 6, 7].map((j) => `<button type="button" class="btn hc" data-hc="${j}" style="--h:${CUE_HUES[j]}">${j + 1}</button>`).join("");
    const lb = (catalog.loop_beats || []).map((b) => `<button type="button" class="btn" data-lb="${b}">${BEAT_LABEL[b] || b}</button>`).join("");
    const jp = [-16, -4, -1, 1, 4, 16].map((n) => `<button type="button" class="btn" data-jump="${n}" title="${Math.abs(n)}박 ${n < 0 ? "뒤로" : "앞으로"}">${n < 0 ? "◀" + -n : n + "▶"}</button>`).join("");
    return `<section class="dk empty" id="dk${i}" data-deck="${i}">
      <header class="dk-head"><span class="dk-id">${AB[i]}</span>
        <div class="dk-title"><b data-t="title">비어 있음</b><small data-t="author">아래 목록에서 ${AB[i]} 버튼으로 곡을 올리세요</small></div>
        <span class="onair" title="지금 디스코드로 나가는 메인 데크 (대기열이 이어지는 쪽)">ON AIR</span>
        <button type="button" class="mini" data-f="eject" title="데크 비우기">⏏</button></header>
      <div class="dk-read">
        <div class="rd"><small>BPM</small><b data-t="bpm">--</b><span data-t="bpmsrc"></span></div>
        <div class="rd"><small>KEY</small><b data-t="key">--</b><span data-t="cam"></span></div>
        <div class="rd"><small>TIME</small><b data-t="time">-:--</b><span data-t="remain"></span></div>
      </div>
      <canvas class="ov" data-c="ov" title="누르면 그 위치로"></canvas>
      <div class="dk-body">
        <div class="dk-ctl">
          <div class="dk-transport">
            <button type="button" class="btn cuebtn" data-f="cuebtn" title="멈춰 있으면 지금 위치를 CUE로 · 재생 중이면 CUE로 돌아가 멈춤">CUE</button>
            <button type="button" class="btn playbtn" data-f="play" title="재생 / 멈춤">▶</button>
            <button type="button" class="btn syncbtn" data-f="sync" title="반대쪽 데크에 BPM·박자 맞추기">SYNC</button>
          </div>
          <div class="dk-row"><button type="button" class="btn small" data-f="tap" title="박자에 맞춰 4번 이상">TAP</button><button type="button" class="btn small" data-f="half" title="BPM 반으로">÷2</button><button type="button" class="btn small" data-f="double" title="BPM 두 배로">×2</button><button type="button" class="btn small ghost" data-f="bpmauto" title="분석 값으로 되돌리기">자동</button></div>
          <div class="dk-lbl">핫큐 <small>빈 칸 = 저장 · 우클릭 = 지우기</small></div>
          <div class="hcs">${hc}</div>
          <div class="dk-lbl">루프 <span class="seg mini-seg"><button type="button" data-lm="loop">루프</button><button type="button" data-lm="roll" title="누르는 동안만 반복, 떼면 원래 흐름으로">롤</button></span>
            <span class="lsz"><button type="button" class="btn small" data-f="lhalf" title="루프 반으로">½</button><button type="button" class="btn small" data-f="ldouble" title="루프 두 배로">×2</button><button type="button" class="btn small ghost" data-f="loff">끄기</button></span></div>
          <div class="lbs">${lb}</div>
          <div class="jps">${jp}</div>
        </div>
        <div class="dk-pitch">
          <span class="pv" data-t="pitchv">0.0%</span>
          <input type="range" class="vfader" data-k="pitch" min="-8" max="8" step="0.02" value="0" data-def="0" aria-label="피치 ${AB[i]}" title="피치(속도) · 더블클릭 = 0">
          <button type="button" class="mini prange" data-f="prange" title="피치 범위 바꾸기">±8%</button>
          <div class="nudge"><button type="button" class="btn small" data-nudge="-1" title="누르는 동안 살짝 느리게">◀</button><button type="button" class="btn small" data-nudge="1" title="누르는 동안 살짝 빠르게">▶</button></div>
        </div>
      </div>
    </section>`;
  }
  function mixerHTML() {
    const strip = (i) => `<div class="strip" data-deck="${i}"><span class="strip-id">${AB[i]}</span>
      ${["HIGH", "MID", "LOW"].map((n, j) => { const band = 2 - j; return `<div class="eqrow">${knobHTML(`data-k="iso${band}"`, n, 0, 1.5, 0.01, 1)}<button type="button" class="kill" data-kill="${band}" title="${n} 완전히 빼기 (KILL)">K</button></div>`; }).join("")}
      ${knobHTML('data-k="filter"', "FILTER", -1, 1, 0.01, 0)}
      <button type="button" class="btn hpbtn" data-f="hp" title="헤드폰으로 미리 듣기 (CUE)">🎧</button>
      <input type="range" class="vfader ch" data-k="fader" min="0" max="1" step="0.01" value="1" data-def="1" aria-label="채널 페이더 ${AB[i]}">
    </div>`;
    return `<section class="mx" id="djMixer">
      <div class="mx-strips">${strip(0)}<div class="mx-mid"><div class="vu" id="djVu"><i></i></div><small>MASTER</small></div>${strip(1)}</div>
      <div class="xf"><b>A</b><input type="range" id="djXf" min="-1" max="1" step="0.01" value="0" data-def="0" aria-label="크로스페이더" title="크로스페이더 · 더블클릭 = 가운데 · 키보드 ← →"><b>B</b></div>
      <div class="seg xf-curve" id="djXfCurve"><button type="button" data-curve="smooth" class="on" title="가운데에서 둘 다 크게 · 부드럽게 넘어감">부드럽게</button><button type="button" data-curve="sharp" title="끝에서만 확 바뀜 (스크래치용)">날카롭게</button></div>
      <div class="hp-box">
        <button type="button" class="btn" id="hpBtn" title="🎧 켠 데크 소리를 이 브라우저(헤드폰)로 들어요 · 디스코드엔 안 나가요">🎧 헤드폰<br>켜기</button>
        <div class="hp-knobs">${knobHTML('id="djHpMix"', "CUE↔MST", 0, 1, 0.01, 0)}${knobHTML('id="djHpVol"', "헤드폰 볼륨", 0, 1.5, 0.01, 1)}</div>
        <select id="hpOut" hidden title="헤드폰 출력 장치"></select>
      </div>
    </section>`;
  }

  function buildDJ() {
    $("#djTable").innerHTML = deckHTML(0) + mixerHTML() + deckHTML(1);
    $("#djTrans").innerHTML = (catalog.transitions || []).map((t) =>
      `<button type="button" class="btn" data-trans="${esc(t.key)}">${esc(t.label)}</button>`).join("");
    $$("#djTable .knob").forEach(wireKnob);
    $$("#djTable .vfader, #djXf").forEach(vfaderDbl);
    [0, 1].forEach((i) => {
      const st = stripEl(i), dk = dkEl(i);
      $$("[data-k^=iso]", st).forEach((el) => bindSlider(el, (v) => send("dj_iso", { deck: i, band: +el.dataset.k.slice(3), v }), 40));
      bindSlider($('[data-k="filter"]', st), (v) => send("dj_filter", { deck: i, v: Math.abs(v) < 0.03 ? 0 : v }), 40);
      bindSlider($('[data-k="fader"]', st), (v) => send("dj_fader", { deck: i, v }), 40);
      const pf = $('[data-k="pitch"]', dk);
      pf.min = -pRange[i]; pf.max = pRange[i];
      $('[data-f="prange"]', dk).textContent = `±${pRange[i]}%`;
      bindSlider(pf, (v) => send("dj_pitch", { deck: i, v: 1 + v / 100 }), 60);
      pf.addEventListener("input", () => { $('[data-t="pitchv"]', dk).textContent = fmtPitch(+pf.value); });
      $$("[data-lm]", dk).forEach((b) => b.classList.toggle("on", b.dataset.lm === lmode[i]));
      const ov = $('[data-c="ov"]', dk);
      ov.addEventListener("pointerdown", (ev) => {
        const d = DJ?.decks?.[i]; const w = d?.wave && waves.get(d.wave);
        const dur = d?.track?.duration || w?.dur; if (!dur) return;
        const r = ov.getBoundingClientRect();
        send("dj_seek", { deck: i, sec: Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width)) * dur });
      });
    });
    $$("#djTable input[type=range]").forEach(paintRange);
    bindSlider($("#djXf"), (v) => send("dj_xf", { v: Math.abs(v) < 0.03 ? 0 : v }), 30);
    bindSlider($("#djHpMix"), (v) => send("dj_hp_mix", { v }), 60);
    const hv = $("#djHpVol");
    hv.value = store.get("hpVol", "1"); drawKnob(hv);
    hv.addEventListener("input", () => { if (HP.gain) HP.gain.gain.value = +hv.value; });
    hv.addEventListener("change", () => { store.set("hpVol", hv.value); setTimeout(() => dragging.delete(hv), 400); });
    $$("#djXfCurve button").forEach((b) => b.addEventListener("click", () => send("dj_xf_curve", { curve: b.dataset.curve })));
    $("#hpBtn").addEventListener("click", () => (HP.on ? hpStop() : hpStart()));
    $("#hpOut").addEventListener("change", (ev) => { if (HP.ctx?.setSinkId) HP.ctx.setSinkId(ev.target.value).catch(() => toast("그 출력 장치를 쓸 수 없어요.", "error")); });
    if (DJ) renderDJ(DJ, S?.recordings || []);
    buildMidiActs(); renderMidiList();
  }
  const fmtPitch = (v) => (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v).toFixed(1) + "%";

  // ---- 상태 반영
  function T(root, k, v) { const e = $(`[data-t="${k}"]`, root); if (e && e.textContent !== v) e.textContent = v; }
  function renderDeck(i, d) {
    const el = dkEl(i); if (!el) return;
    const t = d?.track;
    el.classList.toggle("main", !!d?.main);
    el.classList.toggle("empty", !t);
    el.classList.toggle("playing", !!d?.playing);
    el.classList.toggle("loading", !!d?.loading);
    T(el, "title", t ? t.title : "비어 있음");
    T(el, "author", t ? (d.loading ? "불러오는 중…" : t.author || "") : `아래 목록에서 ${AB[i]} 버튼으로 곡을 올리세요`);
    $('[data-t="title"]', el).title = t ? t.title : "";
    T(el, "bpm", d?.bpm ? d.bpm.toFixed(1) : "--");
    if (!taps[i].length || performance.now() - taps[i][taps[i].length - 1] > 2000)
      T(el, "bpmsrc", d ? ({ tap: "탭", grid: "비트 그리드", auto: "자동 분석" }[d.bpm_src] || (d.analyzing ? "분석 중…" : "")) : "");
    T(el, "key", d?.key || "--");
    T(el, "cam", d?.camelot ? "Camelot " + d.camelot : d?.analyzing ? "분석 중…" : "");
    const pb = $('[data-f="play"]', el);
    pb.textContent = d?.playing ? "⏸" : "▶"; pb.classList.toggle("on", !!d?.playing);
    $('[data-f="cuebtn"]', el).classList.toggle("on", !!t && !d.playing && d.cue_pt != null);
    $('[data-f="sync"]', el).classList.toggle("on", !!d?.sync);
    $$("[data-hc]", el).forEach((b, j) => { const v = d?.cues?.[j]; b.classList.toggle("set", v != null); b.title = v != null ? `핫큐 ${j + 1}: ${fmt(v)} (우클릭 = 지우기)` : `핫큐 ${j + 1} (비어 있음 · 누르면 지금 위치 저장)`; });
    $$("[data-lb]", el).forEach((b) => b.classList.toggle("on", !!(d?.loop?.on && d.loop.beats === +b.dataset.lb)));
    const pf = $('[data-k="pitch"]', el);
    if (d) { setRange(pf, (d.pitch - 1) * 100); if (!dragging.has(pf)) T(el, "pitchv", fmtPitch((d.pitch - 1) * 100)); }
    const st = stripEl(i);
    if (st && d) {
      [0, 1, 2].forEach((b) => { setRange($(`[data-k="iso${b}"]`, st), d.iso[b]); $(`[data-kill="${b}"]`, st).classList.toggle("on", !!d.kill[b]); });
      setRange($('[data-k="filter"]', st), d.filter);
      setRange($('[data-k="fader"]', st), d.fader);
      $('[data-f="hp"]', st).classList.toggle("on", !!d.hp);
      st.classList.toggle("main", !!d.main);
    }
    if (d?.wave && !waves.has(d.wave) && !waveReq.has(d.wave)) { waveReq.add(d.wave); send("dj_wave", { key: d.wave }); }
  }
  function renderDJ(dj, recs) {
    if (!dj) return;
    DJ = dj; djAt = performance.now();
    if (!$("#dk0")) return;
    [0, 1].forEach((i) => renderDeck(i, dj.decks?.[i]));
    if (dj.xf != null) setRange($("#djXf"), dj.xf);
    $$("#djXfCurve button").forEach((b) => b.classList.toggle("on", b.dataset.curve === (dj.xf_curve || "smooth")));
    if (dj.hp_mix != null) setRange($("#djHpMix"), dj.hp_mix);
    const rb = $("#recBtn");
    rb.classList.toggle("on", !!dj.rec?.on);
    rb.textContent = dj.rec?.on ? "⏹ 녹음 멈추기" : "⏺ 녹음";
    $("#recTime").textContent = dj.rec?.on ? `REC ${fmt(dj.rec.sec)}` : "";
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
    renderBrowser();
    midiLeds();
  }
  function onWave(m) {
    waveReq.delete(m.key);
    if (!m.data) return;
    const bin = atob(m.data), data = new Uint8Array(bin.length);
    for (let k = 0; k < bin.length; k++) data[k] = bin.charCodeAt(k);
    waves.set(m.key, { fps: m.fps, dur: m.dur, data });
    while (waves.size > 12) waves.delete(waves.keys().next().value);
  }

  // ---- 조작 (마우스 · 키보드 · MIDI 공통)
  const taps = [[], []];
  function tapDeck(i) {
    const now = performance.now(), tp = taps[i];
    const b = $('[data-f="tap"]', dkEl(i)); b?.classList.add("hit"); setTimeout(() => b?.classList.remove("hit"), 80);
    if (tp.length && now - tp[tp.length - 1] > 2000) tp.length = 0;
    tp.push(now); if (tp.length > 12) tp.shift();
    if (tp.length >= 4) send("dj_bpm", { deck: i, bpm: Math.round((60000 / ((tp[tp.length - 1] - tp[0]) / (tp.length - 1))) * 10) / 10 });
    else T(dkEl(i), "bpmsrc", `${4 - tp.length}번 더…`);
  }
  function loopPress(i, beats, down, invert = false) {
    if (!down) { if (rollHeld[i] === beats) { rollHeld[i] = null; send("dj_loop_off", { deck: i }); } return; }
    const roll = (lmode[i] === "roll") !== invert;
    if (roll) { rollHeld[i] = beats; send("dj_loop", { deck: i, beats, slip: true }); return; }
    const lp = DJ?.decks?.[i]?.loop;
    if (lp?.on && lp.beats === beats) send("dj_loop_off", { deck: i });
    else send("dj_loop", { deck: i, beats, slip: false });
  }
  function loopResize(i, f) {
    const lp = DJ?.decks?.[i]?.loop, sizes = catalog.loop_beats || [];
    if (!lp?.on) { toast("루프가 켜져 있을 때 길이를 바꿀 수 있어요."); return; }
    const j = sizes.indexOf(lp.beats) + (f > 1 ? 1 : -1);
    if (j >= 0 && j < sizes.length) send("dj_loop", { deck: i, beats: sizes[j], slip: lp.slip });
  }
  const killMom = [[false, false, false], [false, false, false]];
  function killPress(i, band, down, momentary = false) {
    const b = $(`[data-kill="${band}"]`, stripEl(i)); if (!b) return;
    if (down) {
      killMom[i][band] = momentary;
      const on = momentary ? true : !b.classList.contains("on");
      b.classList.toggle("on", on); send("dj_kill", { deck: i, band, on });
    } else if (killMom[i][band]) { killMom[i][band] = false; b.classList.remove("on"); send("dj_kill", { deck: i, band, on: false }); }
  }
  function setPitchRange(i, r) {
    pRange[i] = r; store.set("pRange" + i, String(r));
    const pf = $('[data-k="pitch"]', dkEl(i)); pf.min = -r; pf.max = r;
    $('[data-f="prange"]', dkEl(i)).textContent = `±${r}%`;
    const d = DJ?.decks?.[i];
    if (d && Math.abs(d.pitch - 1) * 100 > r) send("dj_pitch", { deck: i, v: 1 + Math.sign(d.pitch - 1) * r / 100 });
    paintRange(pf);
  }
  function setLmode(i, m) {
    lmode[i] = m; store.set("lmode" + i, m);
    $$("[data-lm]", dkEl(i)).forEach((b) => b.classList.toggle("on", b.dataset.lm === m));
    midiLeds();
  }
  function deckAction(i, f, arg, down = true, shift = false) {
    const d = DJ?.decks?.[i];
    switch (f) {
      case "loop": loopPress(i, +arg, down, shift); return;
      case "kill": killPress(i, +arg, down, shift); return;
      case "nudge": send("dj_bend", { deck: i, v: down ? 0.04 * +arg : 0 }); return;
    }
    if (!down) return;
    switch (f) {
      case "play": send("dj_play", { deck: i }); break;
      case "cuebtn": send("dj_cuebtn", { deck: i }); break;
      case "sync": send("dj_sync", { deck: i, on: !d?.sync }); break;
      case "eject": send("dj_eject", { deck: i }); break;
      case "tap": tapDeck(i); break;
      case "half": send("dj_bpm_scale", { deck: i, f: 0.5 }); break;
      case "double": send("dj_bpm_scale", { deck: i, f: 2 }); break;
      case "bpmauto": taps[i].length = 0; send("dj_bpm", { deck: i, bpm: null }); break;
      case "hc": { const b = $$("[data-hc]", dkEl(i))[+arg]; if (b) flash(b); send(shift ? "dj_cue_clear" : "dj_cue", { deck: i, i: +arg }); break; }
      case "loff": rollHeld[i] = null; send("dj_loop_off", { deck: i }); break;
      case "lhalf": loopResize(i, 0.5); break;
      case "ldouble": loopResize(i, 2); break;
      case "lmode": setLmode(i, lmode[i] === "roll" ? "loop" : "roll"); break;
      case "jump": { const b = $(`[data-jump="${arg}"]`, dkEl(i)); if (b) flash(b); send("dj_jump", { deck: i, beats: +arg }); break; }
      case "hp": send("dj_hp", { deck: i, on: !d?.hp }); break;
      case "prange": setPitchRange(i, pRange[i] === 8 ? 16 : 8); break;
    }
  }
  (() => {
    const box = $("#djTable");
    const target = (ev) => {
      const b = ev.target.closest("button"); const dk = b && b.closest("[data-deck]");
      return b && dk ? [b, +dk.dataset.deck] : [null, null];
    };
    box.addEventListener("pointerdown", (ev) => {
      if (ev.button !== 0) return;
      const [b, i] = target(ev); if (!b) return;
      if (b.dataset.lb || b.dataset.nudge) {
        ev.preventDefault(); try { b.setPointerCapture(ev.pointerId); } catch {}
        b._held = true;
        if (b.dataset.lb) deckAction(i, "loop", b.dataset.lb, true); else deckAction(i, "nudge", b.dataset.nudge, true);
      } else if (b.dataset.f === "tap") { ev.preventDefault(); tapDeck(i); }
    });
    const up = (ev) => {
      const [b, i] = target(ev); if (!b || !b._held) return; b._held = false;
      if (b.dataset.lb) deckAction(i, "loop", b.dataset.lb, false);
      else if (b.dataset.nudge) deckAction(i, "nudge", b.dataset.nudge, false);
    };
    box.addEventListener("pointerup", up); box.addEventListener("pointercancel", up); box.addEventListener("lostpointercapture", up);
    box.addEventListener("click", (ev) => {
      const [b, i] = target(ev); if (!b) return;
      if (b.dataset.hc) deckAction(i, "hc", b.dataset.hc);
      else if (b.dataset.jump) deckAction(i, "jump", b.dataset.jump);
      else if (b.dataset.kill) deckAction(i, "kill", b.dataset.kill, true);
      else if (b.dataset.lm) setLmode(i, b.dataset.lm);
      else if (b.dataset.f && b.dataset.f !== "tap") deckAction(i, b.dataset.f);
    });
    box.addEventListener("contextmenu", (ev) => {
      const [b, i] = target(ev); if (!b?.dataset.hc) return;
      ev.preventDefault(); deckAction(i, "hc", b.dataset.hc, true, true);
    });
  })();
  $("#djTrans").addEventListener("click", (ev) => { const b = ev.target.closest("[data-trans]"); if (b) { flash(b); send("dj_transition", { kind: b.dataset.trans }); } });
  $("#recBtn").addEventListener("click", () => send(S?.player?.dj?.rec?.on ? "rec_stop" : "rec_start"));
  $("#recList").addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-recdel]"); if (!b) return;
    if (confirm(`녹음 파일 ‘${b.dataset.recdel}’을(를) 지울까요? 되돌릴 수 없어요.`)) send("rec_delete", { name: b.dataset.recdel });
  });
  $("#sbToggle").addEventListener("change", (ev) => send("sponsorblock", { on: ev.target.checked }));
  $$("[data-zoom]").forEach((b) => b.addEventListener("click", () => {
    waveZoom = Math.min(24, Math.max(3, waveZoom * (+b.dataset.zoom > 0 ? 1.5 : 1 / 1.5)));
    store.set("waveZoom", String(waveZoom));
  }));

  // ---- 키보드 (DJ 탭): A = Z CUE · X 재생 · C SYNC · 1~4 핫큐 / B = M CUE · , 재생 · . SYNC · 7~0 핫큐 / ← → 크로스페이더
  const DJ_KEYS = { z: [0, "cuebtn"], x: [0, "play"], c: [0, "sync"], 1: [0, "hc", 0], 2: [0, "hc", 1], 3: [0, "hc", 2], 4: [0, "hc", 3],
    m: [1, "cuebtn"], ",": [1, "play"], ".": [1, "sync"], 7: [1, "hc", 0], 8: [1, "hc", 1], 9: [1, "hc", 2], 0: [1, "hc", 3] };
  function djKey(ev, down) {
    const k = ev.key.toLowerCase();
    if (k === "arrowleft" || k === "arrowright") {
      ev.preventDefault();
      if (!down) return;
      const cur = +$("#djXf").value, step = ev.shiftKey ? 2 : 0.25;
      const v = Math.max(-1, Math.min(1, cur + (k === "arrowleft" ? -step : step)));
      $("#djXf").value = v; paintRange($("#djXf")); send("dj_xf", { v });
      return;
    }
    if (k === "t") { ev.preventDefault(); if (down && !ev.repeat) tapDeck(DJ?.main ?? 0); return; }
    const a = DJ_KEYS[k]; if (!a) return;
    ev.preventDefault();
    if (down && !ev.repeat) deckAction(a[0], a[1], a[2], true, ev.shiftKey);
  }

  // ---- 트랙 목록 (대기열 / 검색 → A·B 데크에 올리기)
  let brTab = "queue", brResults = [], brWant = false;
  function renderBrowser() {
    const ul = $("#brList"); if (!ul) return;
    const items = brTab === "queue" ? (S?.player?.queue || []) : brResults;
    const sig = brTab + "|" + items.map((t) => (t.qid || t.title) + (t.duration || "")).join("|");
    $$("#brTabs button").forEach((b) => b.classList.toggle("on", b.dataset.br === brTab));
    if (ul.dataset.sig === sig) return;
    ul.dataset.sig = sig;
    ul.innerHTML = items.length ? items.map((t, idx) => `<li>${t.thumb ? `<img src="${esc(t.thumb)}" alt="" loading="lazy" onerror="this.style.visibility='hidden'">` : `<span class="noimg">🔗</span>`}
        <div class="bt"><b title="${esc(t.title)}">${esc(t.title)}</b><small>${esc(t.author || "")}${t.duration ? " · " + fmt(t.duration) : ""}</small></div>
        <button type="button" class="btn small ld" data-ld="0" data-idx="${idx}" title="데크 A에 올리기">A</button><button type="button" class="btn small ld" data-ld="1" data-idx="${idx}" title="데크 B에 올리기">B</button></li>`).join("")
      : `<li class="empty"><small>${brTab === "queue" ? "대기열이 비어 있어요. 검색 탭에서 곡을 찾아 데크에 바로 올리세요." : "위 칸에 곡 이름이나 링크를 넣어 검색하세요."}</small></li>`;
  }
  function onSearch(m) {
    if (!brWant) return false;
    brWant = false; brResults = m.results || []; brTab = "search";
    $("#brList").dataset.sig = ""; renderBrowser();
    if (!brResults.length) $("#brList").innerHTML = `<li class="empty"><small>결과가 없어요.</small></li>`;
    $("#results").hidden = true;     // 위쪽 검색 결과와 번호가 섞이지 않게
    return true;
  }
  $$("#brTabs button").forEach((b) => b.addEventListener("click", () => { brTab = b.dataset.br; renderBrowser(); if (brTab === "search") $("#brQ").focus(); }));
  $("#brForm").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const q = $("#brQ").value.trim(); if (!q) return;
    brTab = "search";
    if (/^https?:\/\//i.test(q)) { brResults = [{ title: q, author: "링크", _query: q }]; renderBrowser(); return; }
    if (send("search", { query: q })) { brWant = true; brResults = []; $("#brList").dataset.sig = ""; $("#brList").innerHTML = `<li class="empty"><small>검색 중…</small></li>`; renderBrowser(); }
  });
  $("#brList").addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-ld]"); if (!b) return;
    const deck = +b.dataset.ld, idx = +b.dataset.idx;
    const items = brTab === "queue" ? (S?.player?.queue || []) : brResults, t = items[idx];
    if (!t) return;
    flash(b);
    if (brTab === "queue") send("dj_load", { deck, src: "queue", qid: t.qid });
    else if (t._query) send("dj_load", { deck, src: "query", query: t._query });
    else send("dj_load", { deck, src: "search", index: idx });
    toast(`💿 데크 ${AB[deck]}에 올리는 중…`);
  });

  // ---- 파형 그리기 (스크롤 파형 2개 + 데크별 전체 파형)
  const WCOL = ["#2f7bff", "#ff9a1f", "#f4f4ff"];
  function fit(cv) {
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const w = Math.round(cv.clientWidth * dpr), h = Math.round(cv.clientHeight * dpr);
    if (w && h && (cv.width !== w || cv.height !== h)) { cv.width = w; cv.height = h; cv._ov = null; }
    return dpr;
  }
  const djPos = (d) => {
    let p = d.pos + (d.speed || 0) * (performance.now() - djAt) / 1000;
    const lp = d.loop;
    if (lp?.on && lp.end != null && d.base_bpm) { const len = lp.beats * 60 / d.base_bpm; if (p > lp.end) p = lp.end - len + ((p - lp.end) % len); }
    return Math.max(0, p);
  };
  function drawBands(ctx, w, x0, x1, step, tAt, H, scale) {
    const mid = H / 2;
    [[0, 0.95], [1, 0.7], [2, 0.42]].forEach(([band, k]) => {
      ctx.beginPath();
      for (let x = x0; x < x1; x += step) {
        const t = tAt(x); if (t < 0 || t >= w.dur) continue;
        const v = (w.data[Math.floor(t * w.fps) * 3 + band] || 0) / 255 * k * scale;
        if (v > 0.01) ctx.rect(x, mid - v * mid, step, v * mid * 2);
      }
      ctx.fillStyle = WCOL[band]; ctx.globalAlpha = 0.88; ctx.fill();
    });
    ctx.globalAlpha = 1;
  }
  function note(ctx, txt, dpr, H) { ctx.fillStyle = "rgba(255,255,255,.35)"; ctx.font = `${12 * dpr}px system-ui, sans-serif`; ctx.fillText(txt, 34 * dpr, H / 2 + 4 * dpr); }
  function drawScroll(i, d) {
    const cv = $("#wv" + i); if (!cv) return;
    const dpr = fit(cv), W = cv.width, H = cv.height, ctx = cv.getContext("2d");
    ctx.clearRect(0, 0, W, H);
    cv.parentElement.classList.toggle("main", !!d?.main);
    if (!d?.track) { note(ctx, `데크 ${AB[i]} 비어 있음`, dpr, H); return; }
    const w = d.wave && waves.get(d.wave);
    const pos = djPos(d), span = waveZoom, pps = W / span, t0 = pos - span / 2;
    if (w) drawBands(ctx, w, 0, W, Math.max(1, Math.round(2 * dpr)), (x) => t0 + x / pps, H, 1);
    else note(ctx, d.loading ? "불러오는 중…" : d.analyzing ? "파형 분석 중…" : d.track.live ? "라이브 — 파형 없음" : "파형 없음", dpr, H);
    // 비트 그리드 (4박마다 진하게)
    if (d.base_bpm && d.offset != null) {
      const per = 60 / d.base_bpm;
      let k = Math.ceil((t0 - d.offset) / per);
      for (let tb = d.offset + k * per; tb < t0 + span; tb += per, k++) {
        if (tb < 0) continue;
        const bar = ((k % 4) + 4) % 4 === 0;
        ctx.fillStyle = bar ? "rgba(255,255,255,.6)" : "rgba(255,255,255,.2)";
        ctx.fillRect(Math.round((tb - t0) * pps), 0, Math.max(1, dpr), bar ? H : H * 0.16);
        if (!bar) ctx.fillRect(Math.round((tb - t0) * pps), H * 0.84, Math.max(1, dpr), H * 0.16);
      }
      if (d.loop?.on) {
        const len = d.loop.beats * per, end = d.loop.end ?? pos;
        ctx.fillStyle = "rgba(46,230,107,.2)"; ctx.fillRect((end - len - t0) * pps, 0, len * pps, H);
        ctx.fillStyle = "#2ee66b"; ctx.fillRect((end - len - t0) * pps, 0, dpr, H); ctx.fillRect((end - t0) * pps - dpr, 0, dpr, H);
      }
    }
    // 핫큐 · CUE 표시
    (d.cues || []).forEach((c, j) => {
      if (c == null) return; const x = (c - t0) * pps; if (x < -10 || x > W + 10) return;
      ctx.fillStyle = `hsl(${CUE_HUES[j]} 85% 55%)`; ctx.fillRect(x, 0, Math.max(2, 1.5 * dpr), H);
      ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x + 10 * dpr, 0); ctx.lineTo(x, 10 * dpr); ctx.fill();
    });
    if (d.cue_pt != null) { const x = (d.cue_pt - t0) * pps; ctx.fillStyle = "#ffb020"; ctx.beginPath(); ctx.moveTo(x - 6 * dpr, H); ctx.lineTo(x + 6 * dpr, H); ctx.lineTo(x, H - 9 * dpr); ctx.fill(); }
    ctx.fillStyle = "#ff3b5c"; ctx.fillRect(W / 2 - dpr, 0, 2 * dpr, H);   // 재생 위치 (가운데)
  }
  function drawOverview(i, d) {
    const el = dkEl(i); if (!el) return;
    const cv = $('[data-c="ov"]', el), dpr = fit(cv), W = cv.width, H = cv.height, ctx = cv.getContext("2d");
    ctx.clearRect(0, 0, W, H);
    if (!d?.track || !W) return;
    const w = d.wave && waves.get(d.wave);
    const dur = d.track.duration || w?.dur || 0;
    if (w) {
      if (!cv._ov || cv._ovKey !== d.wave) {     // 전체 파형은 곡/크기가 바뀔 때만 다시 그림
        const off = document.createElement("canvas"); off.width = W; off.height = H;
        drawBands(off.getContext("2d"), w, 0, W, 1, (x) => (x / W) * (dur || w.dur), H, 0.95);
        cv._ov = off; cv._ovKey = d.wave;
      }
      ctx.drawImage(cv._ov, 0, 0);
    } else { ctx.fillStyle = "rgba(255,255,255,.1)"; ctx.fillRect(0, H / 2 - dpr, W, 2 * dpr); }
    if (!dur) return;
    const x = Math.min(W, (djPos(d) / dur) * W);
    ctx.fillStyle = "rgba(0,0,0,.5)"; ctx.fillRect(0, 0, x, H);
    (d.cues || []).forEach((c, j) => { if (c == null) return; ctx.fillStyle = `hsl(${CUE_HUES[j]} 85% 55%)`; ctx.fillRect((c / dur) * W, 0, Math.max(2, dpr * 1.5), H); });
    ctx.fillStyle = "#fff"; ctx.fillRect(x - dpr, 0, 2 * dpr, H);
  }
  function drawDJ() {
    requestAnimationFrame(drawDJ);
    if (tab !== "dj" || document.hidden || !DJ || !$("#dk0")) return;
    [0, 1].forEach((i) => {
      const d = DJ.decks?.[i];
      drawScroll(i, d); drawOverview(i, d);
      const el = dkEl(i);
      if (d?.track) {
        const p = djPos(d), dur = d.track.duration;
        T(el, "time", fmt(p)); T(el, "remain", dur ? "-" + fmt(Math.max(0, dur - p)) : "");
        el.classList.toggle("ending", !!(dur && d.playing && dur - p < 30));
      } else { T(el, "time", "-:--"); T(el, "remain", ""); el.classList.remove("ending"); }
    });
    const vu = $("#djVu i"); if (vu) vu.style.height = Math.min(100, Math.sqrt(DJ.level || 0) * 100) + "%";
  }
  requestAnimationFrame(drawDJ);

  // ---- 헤드폰 (미리 듣기): 서버의 CUE 버스를 이 브라우저로 받아서 재생
  const HP = { on: false, ctx: null, node: null, gain: null, ws: null };
  async function hpStart() {
    if (!S?.guild) { toast("서버를 먼저 골라 주세요.", "error"); return; }
    if (!window.AudioWorkletNode) { toast("이 브라우저는 헤드폰 기능을 지원하지 않아요. 크롬/엣지에서 열어 주세요.", "error"); return; }
    try {
      HP.ctx = new AudioContext({ sampleRate: 24000, latencyHint: "interactive" });
      await HP.ctx.audioWorklet.addModule("/static/hp-worklet.js");
      HP.node = new AudioWorkletNode(HP.ctx, "hp-player", { numberOfOutputs: 1, outputChannelCount: [2] });
      HP.gain = HP.ctx.createGain(); HP.gain.gain.value = +$("#djHpVol").value;
      HP.node.connect(HP.gain).connect(HP.ctx.destination);
    } catch (e) { toast("헤드폰 오디오를 시작하지 못했어요.", "error"); hpStop(); return; }
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const ws2 = HP.ws = new WebSocket(`${proto}://${location.host}/ws/hp?guild=${encodeURIComponent(S.guild)}`);
    ws2.binaryType = "arraybuffer";
    ws2.onmessage = (ev) => {
      if (!HP.node || typeof ev.data === "string") return;
      const i16 = new Int16Array(ev.data), f = new Float32Array(i16.length);
      for (let k = 0; k < i16.length; k++) f[k] = i16[k] / 32768;
      HP.node.port.postMessage(f, [f.buffer]);
    };
    ws2.onclose = () => { if (HP.on && HP.ws === ws2) { hpStop(); toast("헤드폰 연결이 끊겼어요.", "error"); } };
    HP.on = true;
    $("#hpBtn").innerHTML = "🎧 헤드폰<br>끄기"; $("#hpBtn").classList.add("on");
    toast("🎧 헤드폰 켬 · 믹서에서 🎧 켠 데크가 이 브라우저로만 나와요 (CUE↔MST 노브로 섞기)", "ok");
    if (HP.ctx.setSinkId && navigator.mediaDevices?.enumerateDevices) {
      try {
        const outs = (await navigator.mediaDevices.enumerateDevices()).filter((x) => x.kind === "audiooutput" && x.deviceId && x.deviceId !== "default");
        const sel = $("#hpOut");
        sel.innerHTML = `<option value="">기본 출력 장치</option>` + outs.map((o, n) => `<option value="${esc(o.deviceId)}">${esc(o.label || "출력 장치 " + (n + 1))}</option>`).join("");
        sel.hidden = outs.length < 2;
      } catch {}
    }
  }
  function hpStop() {
    HP.on = false;
    const w = HP.ws; HP.ws = null;
    try { w?.close(); } catch {}
    try { HP.ctx?.close(); } catch {}
    HP.ctx = HP.node = HP.gain = null;
    $("#hpBtn").innerHTML = "🎧 헤드폰<br>켜기"; $("#hpBtn").classList.remove("on"); $("#hpOut").hidden = true;
  }
  window.__dj = { waves, deckAction, get DJ() { return DJ; } };   // 테스트용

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
    add("play", "재생 / 일시정지 (ON AIR)", "공통"); add("next", "다음 곡", "공통"); add("prev", "이전 곡", "공통");
    add("shift", "SHIFT (누르는 동안)", "공통"); add("rec", "녹음 시작 / 멈춤", "공통");
    add("xf", "크로스페이더", "공통", "knob"); add("vol", "마스터 볼륨", "공통", "knob");
    add("hpmix", "헤드폰 CUE↔MASTER", "공통", "knob"); add("hpvol", "헤드폰 볼륨", "공통", "knob");
    (catalog.transitions || []).forEach((t) => add("trans:" + t.key, "전환: " + t.label, "공통"));
    [0, 1].forEach((i) => {
      const g = `데크 ${AB[i]}`, p = "ab"[i] + ".";
      add(p + "play", `${AB[i]} 재생 / 멈춤`, g); add(p + "cuebtn", `${AB[i]} CUE`, g); add(p + "sync", `${AB[i]} SYNC`, g);
      add(p + "pitch", `${AB[i]} 피치 페이더`, g, "knob"); add(p + "jog", `${AB[i]} 조그 휠 (엔코더)`, g, "knob");
      add(p + "nudge:-1", `${AB[i]} 살짝 느리게 (누르는 동안)`, g); add(p + "nudge:1", `${AB[i]} 살짝 빠르게 (누르는 동안)`, g);
      add(p + "fader", `${AB[i]} 채널 페이더`, g, "knob"); add(p + "filter", `${AB[i]} 필터`, g, "knob");
      ["LOW", "MID", "HIGH"].forEach((n, b) => add(p + "iso" + b, `${AB[i]} EQ ${n}`, g, "knob"));
      ["LOW", "MID", "HIGH"].forEach((n, b) => add(p + "kill:" + b, `${AB[i]} KILL ${n}`, g));
      add(p + "hp", `${AB[i]} 헤드폰 CUE 🎧`, g);
      [0, 1, 2, 3, 4, 5, 6, 7].forEach((j) => add(p + "hc:" + j, `${AB[i]} 핫큐 ${j + 1}`, g));
      (catalog.loop_beats || []).forEach((b) => add(p + "loop:" + b, `${AB[i]} 루프 ${BEAT_LABEL[b] || b}박`, g));
      add(p + "loff", `${AB[i]} 루프 끄기`, g); add(p + "lhalf", `${AB[i]} 루프 ½`, g); add(p + "ldouble", `${AB[i]} 루프 ×2`, g);
      add(p + "lmode", `${AB[i]} 루프 ↔ 롤`, g);
      [-16, -4, -1, 1, 4, 16].forEach((n) => add(p + "jump:" + n, `${AB[i]} 비트 점프 ${n > 0 ? "+" : ""}${n}`, g));
      add(p + "tap", `${AB[i]} TAP`, g); add(p + "half", `${AB[i]} BPM ÷2`, g); add(p + "double", `${AB[i]} BPM ×2`, g);
      add(p + "eject", `${AB[i]} 비우기`, g);
    });
    ACTS = A;
    migrateMidiMap();
  }
  // 예전(데크 하나) 매핑 id → 데크 A
  const OLD_IDS = { cue0: "a.hc:0", cue1: "a.hc:1", cue2: "a.hc:2", cue3: "a.hc:3", kill0: "a.kill:0", kill1: "a.kill:1", kill2: "a.kill:2",
    loop_off: "a.loff", loop_half: "a.lhalf", loop_double: "a.ldouble", roll_mode: "a.lmode", tap: "a.tap", bpm_half: "a.half", bpm_double: "a.double",
    filter: "a.filter", iso0: "a.iso0", iso1: "a.iso1", iso2: "a.iso2", pitch: "a.pitch" };
  function migrateMidiMap() {
    let n = 0;
    for (const b of Object.values(midi.map)) {
      const to = OLD_IDS[b.a] || (/^(loop|jump):/.test(b.a) ? "a." + b.a : null);
      if (to && actById(to)) { b.a = to; n++; }
    }
    if (n) store.set("midiMap", JSON.stringify(midi.map));
  }
  const parseAct = (id) => { const r = /^([ab])\.(\w+)(?::(.+))?$/.exec(id); return r ? [r[1] === "a" ? 0 : 1, r[2], r[3]] : null; };
  function knobEl(id) {
    const g = { xf: "#djXf", vol: "#vol", hpmix: "#djHpMix", hpvol: "#djHpVol" }[id];
    if (g) return $(g);
    const a = parseAct(id); if (!a) return null;
    return a[1] === "pitch" ? $('[data-k="pitch"]', dkEl(a[0])) : $(`[data-k="${a[1]}"]`, stripEl(a[0]));
  }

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
    if (note >= 36 && note <= 67 && count > 16) {   // 런치패드 드럼 모드: 왼쪽 4x4 = 36~51, 오른쪽 4x4 = 52~67
      const i = note - 36, half = Math.floor(i / 16), j = i % 16, row = Math.floor(j / 4), col = j % 4;
      const idx = (3 - row) * 8 + half * 4 + col;
      return idx < count ? idx : idx % count;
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
    if (tab === "keys" && (m.t === "n" || (m.t === "c" && m.num === 64))) {   // 건반 탭: MIDI 키보드 = 가상악기
      if (m.t === "c") setPedal(m.v >= 64); else if (m.on) noteDown(m.num, m.v, "midi"); else noteUp(m.num, "midi");
      setMon(m.t === "c" ? `서스테인 페달 ${m.v >= 64 ? "밟음" : "뗌"}` : `노트 ${m.num} ${m.on ? "누름 · 세기 " + m.v : "뗌"} → 건반`);
      return;
    }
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
    const a = parseAct(id);
    if (a) { deckAction(a[0], a[1], a[2], down, midi.shift); return; }
    const [base, arg] = id.split(":");
    if (id === "shift") { midi.shift = down; midiLeds(); return; }
    if (!down) return;
    switch (base) {
      case "play": send("toggle_pause"); break;
      case "next": send("skip"); break;
      case "prev": send("previous"); break;
      case "trans": { const b = $(`#djTrans [data-trans="${arg}"]`); if (b) flash(b); send("dj_transition", { kind: arg }); break; }
      case "rec": send(S?.player?.dj?.rec?.on ? "rec_stop" : "rec_start"); break;
    }
  }

  // 조그 휠: 재생 중이면 돌리는 동안 살짝 빠르게/느리게(벤드), 멈춰 있으면 조금씩 앞뒤로 이동(SHIFT = 크게)
  const jog = [{ acc: 0, t: null, last: null }, { acc: 0, t: null, last: null }];
  function jogMove(b, m) {
    const i = parseAct(b.a)[0], j = jog[i];
    let d;
    if (m.t === "c" && b.rel === false && j.last != null) d = m.v - j.last;   // 절대값 노브로 학습한 경우
    else d = m.v === 0 || m.v === 64 ? 0 : m.v < 32 ? m.v : m.v > 96 ? m.v - 128 : m.v - 64;
    j.last = m.v;
    if (!d) return;
    const dk = DJ?.decks?.[i]; if (!dk?.track) return;
    j.acc += d;
    if (j.t) return;
    j.t = setTimeout(function flush() {
      const n = j.acc; j.acc = 0; j.t = null;
      const dd = DJ?.decks?.[i]; if (!dd) return;
      if (dd.playing) {
        send("dj_bend", { deck: i, v: Math.max(-0.12, Math.min(0.12, n * 0.01)) });
        clearTimeout(j.rel); j.rel = setTimeout(() => send("dj_bend", { deck: i, v: 0 }), 140);
      } else if (n) {
        send("dj_seek", { deck: i, sec: Math.max(0, djPos(dd) + n * (midi.shift ? 0.25 : 0.03)) });
      }
    }, 50);
  }

  // 노브: 절대값(0~127) 또는 상대값(끝없이 도는 엔코더). 소프트 테이크오버로 값 튐 방지.
  function knobMove(k, b, m) {
    if (/\.jog$/.test(b.a)) { if (m.t === "c") jogMove(b, m); return; }
    const el = knobEl(b.a); if (!el) return;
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
    midi.map[k] = /\.jog$/.test(act.id) && m.t === "c" ? { a: act.id, rel: true } : { a: act.id };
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
    const p = S?.player;
    const a = parseAct(id);
    if (a) {
      const [i, f, arg] = a, d = DJ?.decks?.[i];
      if (f === "lmode") return lmode[i] === "roll";
      if (!d) return false;
      switch (f) {
        case "play": return !!d.playing;
        case "cuebtn": return !!(d.track && !d.playing && d.cue_pt != null);
        case "sync": return !!d.sync;
        case "hp": return !!d.hp;
        case "hc": return d.cues?.[+arg] != null;
        case "loop": return !!(d.loop?.on && d.loop.beats === +arg);
        case "kill": return !!d.kill?.[+arg];
      }
      return false;
    }
    if (id === "play") return !!(p?.current && !p.paused);
    if (id === "rec") return !!p?.dj?.rec?.on;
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
  const PRESET_4X4 = { 36: "a.play", 37: "a.cuebtn", 38: "b.cuebtn", 39: "b.play", 40: "a.sync", 41: "a.kill:0", 42: "b.kill:0", 43: "b.sync",
    44: "a.loop:4", 45: "a.loop:1", 46: "b.loop:1", 47: "b.loop:4", 48: "a.hc:0", 49: "a.hc:1", 50: "b.hc:0", 51: "b.hc:1" };
  $("#midiPreset").addEventListener("click", () => {
    const ids = new Set(Object.values(PRESET_4X4));
    const clash = Object.entries(midi.map).filter(([k, b]) => ids.has(b.a) || (/^n/.test(k) && +k.split(":")[1] in PRESET_4X4));
    if (clash.length && !confirm(`이미 연결된 ${clash.length}개를 4×4 기본 배치로 바꿀까요?`)) return;
    clash.forEach(([k]) => delete midi.map[k]);
    for (const [n, a] of Object.entries(PRESET_4X4)) if (actById(a)) midi.map[`n*:${n}`] = { a };
    saveMidiMap();
    toast("4×4 기본 배치: 왼쪽 두 줄 = 데크 A, 오른쪽 두 줄 = 데크 B (아래부터 재생·CUE / SYNC·KILL LOW / 루프 4·1 / 핫큐 1·2)", "ok");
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
  renderMyPresets();
  connect();
  requestAnimationFrame(tick);
})();
