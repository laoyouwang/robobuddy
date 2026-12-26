/* RoboBuddy config page (mobile-first SPA, no framework).
 * Routes: /pair?did=&k=  /setup  /  /help
 * API:    /api/*  (doc/07 §8.2)   cookie rb_sid (HttpOnly)
 * Rules:  no memory UI, no crisis records, no action names (06 11.19/11.29/11.37).
 */
(() => {
  "use strict";

  const $app = document.getElementById("app");
  const $toast = document.getElementById("toast");
  const PERSONAS = ["温柔治愈", "活泼元气", "安静沉稳", "幽默搞怪"];
  const GENDERS = [
    ["male", "男"], ["female", "女"], ["undisclosed", "不告知"],
  ];
  const AUDIENCES = [
    ["primary", "小学生"], ["middle", "中学生"], ["college", "大学生"], ["adult", "成年人"],
  ];
  const ASSET_TYPES = [["pet", "宠物"], ["human", "真人"], ["cartoon", "卡通"]];

  const S = {
    did: null,
    session: null,     // /api/session payload
    voices: [],
    wizard: null,      // {step, data}
    editing: false,
    pollTimer: null,
    ttlTimer: null,
    pairTimer: null,
    // P4 custom avatar state (doc/07 §7)
    asset: {
      quota: null,     // GET /quota
      latest: null,    // GET /device/{did} -> asset (latest version)
      mode: "upload",  // upload | regen
      formOpen: false,
      assetType: "",
      tag: "",
      file: null,
      consent: false,
      submitting: false,
      formErr: "",
      pollTimer: null,
    },
  };

  const esc = (s) => String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");

  function showToast(msg, ms = 2200) {
    $toast.textContent = msg;
    $toast.hidden = false;
    clearTimeout(showToast._t);
    showToast._t = setTimeout(() => { $toast.hidden = true; }, ms);
  }

  class ApiError extends Error {
    constructor(status, code, text) { super(text || code); this.status = status; this.code = code; }
  }

  async function api(path, opts = {}) {
    const init = { method: opts.method || "GET", credentials: "same-origin", headers: {} };
    if (opts.form instanceof FormData) {
      init.body = opts.form;            // browser sets multipart boundary
    } else if (opts.body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(opts.body);
    }
    let res;
    try { res = await fetch(path, init); }
    catch (e) { throw new ApiError(0, "network", "网络异常，请检查网络后重试"); }
    let data = null;
    try { data = await res.json(); } catch (e) { /* non-json */ }
    if (!res.ok) {
      const err = new ApiError(res.status, (data && data.error) || "http_" + res.status,
        (data && data.text) || "操作失败，请稍后重试");
      if (res.status === 401 && !opts.noAuthRedirect) { bootToScan(err); }
      throw err;
    }
    return data || {};
  }

  function go(path, replace = false) {
    if (replace) history.replaceState({}, "", path);
    else history.pushState({}, "", path);
    render();
  }

  function stopTimers() {
    clearInterval(S.pollTimer); S.pollTimer = null;
    clearInterval(S.ttlTimer); S.ttlTimer = null;
    clearInterval(S.pairTimer); S.pairTimer = null;
    stopAssetPoll();
  }

  /* ------------------------------------------------------------- views */
  function viewScan(msg) {
    stopTimers();
    $app.innerHTML = `
      <div class="card center">
        <div class="avatar" style="margin:8px auto 14px">${avatarImg(null, "/static/default-avatar.svg")}</div>
        <h1>需要扫码绑定</h1>
        <p class="sub">${esc(msg || "请用手机扫描设备屏幕上的二维码，进入配置页。")}</p>
      </div>
      <div class="card flat">
        <p class="sub" style="margin:0">没有二维码？长按设备屏幕 3 秒 → 维护菜单 → 重新出码，屏幕会显示新的二维码和 6 位绑定码。</p>
      </div>
      <div class="footer"><a class="link" href="/help" data-nav="/help">帮助</a></div>`;
  }

  function bootToScan(err) {
    stopTimers();
    S.session = null;
    const msg = err && err.code === "unauthorized"
      ? "登录已失效，请重新扫描设备屏幕上的二维码。"
      : (err && err.message) || "请重新扫码。";
    viewScan(msg);
  }

  function avatarImg(profile, fallback) {
    const url = (profile && (profile._avatar || profile.avatar_preview_url))
      || (S.session && S.session.avatar_preview_url)
      || fallback || "/static/default-avatar.svg";
    return `<img src="${esc(url)}" alt="形象" onerror="this.onerror=null;this.src='/static/default-avatar.svg'">`;
  }

  function shell(inner, opts = {}) {
    return inner + `<div class="footer">${opts.footer || ""}</div>`;
  }

  /* ------------------------------------------------------------- /pair */
  async function routePair(query) {
    stopTimers();
    const did = (query.get("did") || "").trim();
    const k = (query.get("k") || "").trim();
    if (!did || !k) return viewScan("二维码内容不完整，请重新扫描设备屏幕上的二维码。");
    $app.innerHTML = `<div class="card center"><div class="boot" style="padding:60px 0">正在绑定设备…</div></div>`;
    try {
      const r = await api("/api/pair/claim", { method: "POST", body: { did, k }, noAuthRedirect: true });
      S.did = r.device_id;
      showToast("绑定成功");
      if (r.setup_done) { go("/", true); }
      else { go("/setup", true); }
    } catch (e) {
      stopTimers();
      $app.innerHTML = `
        <div class="card center">
          <h1>绑定失败</h1>
          <p class="sub">${esc(e.message)}</p>
        </div>
        <div class="card flat">
          <p class="sub" style="margin:0 0 8px">绑定码 5 分钟内有效且只能用一次。<br>请长按设备屏幕 3 秒 → 维护菜单 → 重新出码，再扫新的二维码。</p>
        </div>
        <a class="btn ghost" href="/help" data-nav="/help">查看帮助</a>`;
    }
  }

  /* ------------------------------------------------------------- wizard */
  function wizardData() {
    return S.wizard.data;
  }

  function startWizard() {
    S.wizard = {
      step: 0,
      data: {
        owner_nickname: "", owner_gender: "undisclosed", audience: "adult",
        voice: "", avatar_name: "小泰迪", persona: "温柔治愈", catchphrase: "",
        asset_file: null, asset_type: "", asset_tag: "", asset_consent: false,
      },
    };
  }

  function renderWizard() {
    const w = S.wizard;
    const d = w.data;
    const steps = 4;
    const pips = Array.from({ length: steps }, (_, i) => `<i class="${i <= w.step ? "on" : ""}"></i>`).join("");
    const voiceOpts = S.voices.map((v) =>
      `<option value="${esc(v.id)}" ${d.voice === v.id ? "selected" : ""}>${esc(v.name)}</option>`).join("");
    const genderChips = GENDERS.map(([id, label]) =>
      `<button class="chip ${d.owner_gender === id ? "on" : ""}" data-act="gender" data-v="${id}">${label}</button>`).join("");
    const audChips = AUDIENCES.map(([id, label]) =>
      `<button class="chip ${d.audience === id ? "on" : ""}" data-act="audience" data-v="${id}">${label}</button>`).join("");
    const perChips = PERSONAS.map((p) =>
      `<button class="chip ${d.persona === p ? "on" : ""}" data-act="persona" data-v="${esc(p)}">${esc(p)}</button>`).join("");

    let body = "";
    if (w.step === 0) {
      body = `
        <h1>先认识一下你</h1>
        <p class="sub">这样它才能好好称呼你。之后在设备主页都能改。</p>
        <div class="field">
          <label>怎么称呼你 <b>*</b></label>
          <input id="w_nick" type="text" maxlength="12" value="${esc(d.owner_nickname)}" placeholder="例如：小明" autocomplete="off">
          <div class="hint">1~12 个字，必填</div>
        </div>
        <div class="field">
          <label>你是</label>
          <div class="chips">${genderChips}</div>
        </div>
        <div class="field">
          <label>你属于</label>
          <div class="chips">${audChips}</div>
          <div class="hint">会按这个调整说话方式和作息提醒，可随时改</div>
        </div>`;
    } else if (w.step === 1) {
      body = `
        <h1>选一个声音</h1>
        <p class="sub">它会用这个声音和你说话。</p>
        <div class="field">
          <label>音色</label>
          <select id="w_voice">${voiceOpts}</select>
        </div>`;
    } else if (w.step === 2) {
      body = `
        <h1>给形象起个名字</h1>
        <p class="sub">它会有自己的名字和性格，就像一个小伙伴。</p>
        <div class="field">
          <label>形象名 <b>*</b></label>
          <input id="w_name" type="text" maxlength="8" value="${esc(d.avatar_name)}" placeholder="例如：小泰迪" autocomplete="off">
          <div class="hint">1~8 个字，必填</div>
        </div>
        <div class="field">
          <label>性格</label>
          <div class="chips">${perChips}</div>
        </div>
        <div class="field">
          <label>口头禅（可选）</label>
          <input id="w_phrase" type="text" maxlength="10" value="${esc(d.catchphrase)}" placeholder="例如：冲鸭" autocomplete="off">
        </div>
        <div class="field">
          <label>形象图片（可选）</label>
          <div class="asset-pick">
            <label class="file-btn">选择图片<input type="file" id="w_asset_file" accept="image/jpeg,image/png,image/heic,image/heif" hidden></label>
            <span class="sub" style="font-size:13px">${d.asset_file ? esc(d.asset_file.name) : "暂不上传就先用默认形象"}</span>
          </div>
          <div class="hint">支持 JPG / PNG / HEIC，不超过 10MB；保存后可在设备主页继续生成</div>
        </div>`;
    } else if (w.step === 3) {
      body = `
        <h1>检查一下</h1>
        <p class="sub">保存后会立刻下发到设备。</p>
        <div class="card flat">
          <div class="kv"><span class="k">昵称</span><span class="v">${esc(d.owner_nickname)}</span></div>
          <div class="kv"><span class="k">性别</span><span class="v">${esc(labelOf(GENDERS, d.owner_gender))}</span></div>
          <div class="kv"><span class="k">人群</span><span class="v">${esc(labelOf(AUDIENCES, d.audience))}</span></div>
          <div class="kv"><span class="k">音色</span><span class="v">${esc(voiceName(d.voice))}</span></div>
          <div class="kv"><span class="k">形象名</span><span class="v">${esc(d.avatar_name)}</span></div>
          <div class="kv"><span class="k">性格</span><span class="v">${esc(d.persona)}</span></div>
          <div class="kv"><span class="k">口头禅</span><span class="v">${esc(d.catchphrase || "—")}</span></div>
          <div class="kv"><span class="k">形象图片</span><span class="v">${d.asset_file ? esc(d.asset_file.name) : "先用默认形象"}</span></div>
        </div>`;
    }
    const isLast = w.step === steps - 1;
    const footer = isLast
      ? `<div class="btn-row"><button class="btn ghost" data-act="wizard-skip">跳过</button><button class="btn primary" data-act="wizard-save">保存并完成</button></div>`
      : `<div class="btn-row"><button class="btn ghost" data-act="wizard-skip">跳过</button><button class="btn primary" data-act="wizard-next">下一步</button></div>`;

    $app.innerHTML = `
      <div class="steps">${pips}</div>
      <div class="card">${body}</div>
      ${footer}
      <div class="footer">第 ${w.step + 1} / ${steps} 步 · 只有昵称和形象名是必填</div>`;
  }

  function labelOf(pairs, id) {
    const hit = pairs.find(([k]) => k === id);
    return hit ? hit[1] : id;
  }
  function voiceName(id) {
    const v = S.voices.find((x) => x.id === id);
    return v ? v.name : (id || "默认");
  }

  function collectWizardStep() {
    const w = S.wizard, d = w.data;
    if (w.step === 0) {
      const el = document.getElementById("w_nick");
      if (el) d.owner_nickname = el.value.trim();
    } else if (w.step === 1) {
      const el = document.getElementById("w_voice");
      if (el) d.voice = el.value;
    } else if (w.step === 2) {
      const n = document.getElementById("w_name");
      const p = document.getElementById("w_phrase");
      if (n) d.avatar_name = n.value.trim();
      if (p) d.catchphrase = p.value.trim();
    }
  }

  function wizardNext() {
    const w = S.wizard, d = w.data;
    collectWizardStep();
    if (w.step === 0 && !d.owner_nickname) { showToast("请填写怎么称呼你"); return; }
    if (w.step === 2 && !d.avatar_name) { showToast("请给形象起个名字"); return; }
    if (w.step === 0 && d.owner_nickname.length > 12) { showToast("昵称最多 12 个字"); return; }
    if (w.step === 2 && d.avatar_name.length > 8) { showToast("形象名最多 8 个字"); return; }
    if (w.step === 2 && d.catchphrase.length > 10) { showToast("口头禅最多 10 个字"); return; }
    w.step += 1;
    renderWizard();
  }

  async function wizardSave() {
    collectWizardStep();
    const d = wizardData();
    if (!d.owner_nickname) { S.wizard.step = 0; renderWizard(); showToast("请填写怎么称呼你"); return; }
    if (!d.avatar_name) { S.wizard.step = 2; renderWizard(); showToast("请给形象起个名字"); return; }
    const picked = { file: d.asset_file, type: d.asset_type, tag: d.asset_tag };
    try {
      const body = {
        owner_nickname: d.owner_nickname, owner_gender: d.owner_gender,
        audience: d.audience, voice: d.voice, avatar_name: d.avatar_name,
        persona: d.persona, catchphrase: d.catchphrase,
      };
      const r = await api(`/api/device/${encodeURIComponent(S.did)}/profile`, { method: "PUT", body });
      showToast("已保存，正在下发到设备");
      if (S.session) {
        S.session.setup_done = true;
        S.session.profile = Object.assign({}, S.session.profile || {}, r);
      }
      S.wizard = null;
      if (picked.file) {
        // 进主页后展开形象表单，用户勾选同意书再提交生成
        S.asset.formOpen = true;
        S.asset.mode = "upload";
        S.asset.assetType = picked.type || "pet";
        S.asset.file = picked.file;
        S.asset.tag = picked.tag || "";
        S.asset.consent = false;
        S.asset.formErr = "";
        go("/", true);
        return;
      }
      go("/", true);
    } catch (e) {
      if (e.status !== 401) showToast(e.message);
    }
  }

  /* ------------------------------------------------------------- home */
  function renderHome() {
    stopTimers();
    const s = S.session;
    if (!s) { viewScan(); return; }
    const dev = s.device || {};
    const prof = s.profile || {};
    const online = !!dev.online;
    const bat = dev.bat;
    const batTxt = (online && bat != null) ? `${bat}%` : "—";
    const subTxt = [prof.persona, prof.catchphrase ? "“" + prof.catchphrase + "”" : ""]
      .filter(Boolean).join(" · ");
    const hint = s.legacy_hint && s.legacy_hint.hint ? s.legacy_hint.text : "";

    $app.innerHTML = shell(`
      <div class="card">
        <div class="hero">
          <div class="avatar">${avatarImg(prof)}</div>
          <div>
            <h1 style="margin:0;text-align:center">${esc(prof.avatar_name || "小泰迪")}</h1>
            <div class="sub center" id="h_sub">${esc(subTxt)}</div>
          </div>
          <span class="badge ${online ? "on" : ""}" id="h_badge"><span class="dot"></span><span id="h_state">${online ? "在线" : "离线"}</span></span>
        </div>
        <div style="margin-top:12px">
          <div class="kv"><span class="k">设备电量</span><span class="v" id="h_bat">${batTxt}</span></div>
          <div class="kv"><span class="k">称呼你</span><span class="v">${esc(prof.owner_nickname || "—")}</span></div>
          <div class="kv"><span class="k">音色</span><span class="v">${esc(voiceName(prof.voice))}</span></div>
          <div class="kv"><span class="k">人群</span><span class="v">${esc(labelOf(AUDIENCES, prof.audience))}</span></div>
          <div class="kv"><span class="k">音量</span><span class="v">${esc(prof.volume)}</span></div>
        </div>
      </div>

      ${hint ? `<div class="notice warn"><div class="t">提示</div>${esc(hint)}</div>` : ""}

      ${renderAssetCard()}

      <div class="card flat" id="sec-edit"></div>

      <div class="card">
        <h2>设备</h2>
        <div class="btn-row" style="margin-bottom:10px">
          <button class="btn sm" style="flex:1" data-act="show-qr">重新出码</button>
          <button class="btn sm" style="flex:1" data-act="toggle-edit">修改配置</button>
        </div>
        <div class="btn-row">
          <button class="btn sm danger" style="flex:1" data-act="unbind">解除绑定</button>
          <a class="btn sm" style="flex:1" href="/help" data-nav="/help">帮助</a>
        </div>
        <p class="sub" style="margin:12px 0 0;font-size:12px">解除绑定只会断开这台手机与设备的绑定，设备里的记忆和设置都会保留；要彻底清除数据，请长按设备屏幕 3 秒 → 清除设备。</p>
      </div>
      <div class="card flat"><p class="sub" style="margin:0;font-size:13px">清除数据：长按设备屏幕 3 秒 → 维护菜单 → 清除设备（需要设备联网）。设备上会删除全部个人数据并解绑。</p></div>
    `, { footer: `<a class="link" href="/help" data-nav="/help">使用帮助</a> · RoboBuddy` });

    S.editing = false;
    S.pollTimer = setInterval(pollState, 5000);
    S.ttlTimer = setInterval(refreshSession, 30000);
    // P4 asset card: fetch latest asset + quota, then resume polling if generating
    loadAssetState().then(() => {
      if (location.pathname !== "/") return;
      rerenderAsset();
      if (S.asset.polling) startAssetPoll();
    });
  }

  function renderEditSection() {
    const el = document.getElementById("sec-edit");
    if (!el || !S.session) return;
    if (!S.editing) { el.innerHTML = ""; return; }
    const p = S.session.profile || {};
    const voiceOpts = S.voices.map((v) =>
      `<option value="${esc(v.id)}" ${p.voice === v.id ? "selected" : ""}>${esc(v.name)}</option>`).join("");
    const genderChips = GENDERS.map(([id, label]) =>
      `<button class="chip ${p.owner_gender === id ? "on" : ""}" data-act="e-gender" data-v="${id}">${label}</button>`).join("");
    const audChips = AUDIENCES.map(([id, label]) =>
      `<button class="chip ${p.audience === id ? "on" : ""}" data-act="e-audience" data-v="${id}">${label}</button>`).join("");
    const perChips = PERSONAS.map((x) =>
      `<button class="chip ${p.persona === x ? "on" : ""}" data-act="e-persona" data-v="${esc(x)}">${esc(x)}</button>`).join("");
    el.innerHTML = `
      <h2>修改配置</h2>
      <div class="field"><label>形象名 <b>*</b></label>
        <input id="e_name" type="text" maxlength="8" value="${esc(p.avatar_name || "")}"></div>
      <div class="field"><label>性格</label><div class="chips">${perChips}</div></div>
      <div class="field"><label>口头禅</label>
        <input id="e_phrase" type="text" maxlength="10" value="${esc(p.catchphrase || "")}" placeholder="可不填"></div>
      <div class="field"><label>音色</label><select id="e_voice">${voiceOpts}</select></div>
      <div class="field"><label>怎么称呼你 <b>*</b></label>
        <input id="e_nick" type="text" maxlength="12" value="${esc(p.owner_nickname || "")}"></div>
      <div class="field"><label>性别</label><div class="chips">${genderChips}</div></div>
      <div class="field"><label>你属于</label><div class="chips">${audChips}</div></div>
      <div class="field"><label>音量</label>
        <div class="range-row"><input id="e_vol" type="range" min="0" max="100" step="1" value="${esc(p.volume != null ? p.volume : 60)}">
        <span class="val" id="e_vol_val">${esc(p.volume != null ? p.volume : 60)}</span></div></div>
      <div class="btn-row">
        <button class="btn ghost" data-act="toggle-edit">取消</button>
        <button class="btn primary" data-act="save-profile">保存</button>
      </div>`;
    const vol = document.getElementById("e_vol");
    if (vol) vol.addEventListener("input", () => {
      const v = document.getElementById("e_vol_val"); if (v) v.textContent = vol.value;
    });
  }

  async function saveProfile() {
    const p = S.session.profile || {};
    const body = {
      avatar_name: (document.getElementById("e_name").value || "").trim(),
      persona: p._persona || p.persona,
      catchphrase: (document.getElementById("e_phrase").value || "").trim(),
      voice: document.getElementById("e_voice").value,
      owner_nickname: (document.getElementById("e_nick").value || "").trim(),
      owner_gender: p._gender || p.owner_gender,
      audience: p._audience || p.audience,
      volume: parseInt(document.getElementById("e_vol").value, 10),
    };
    if (!body.avatar_name) { showToast("请填写形象名"); return; }
    if (!body.owner_nickname) { showToast("请填写怎么称呼你"); return; }
    try {
      const r = await api(`/api/device/${encodeURIComponent(S.did)}/profile`, { method: "PUT", body });
      S.session.profile = Object.assign({}, S.session.profile, r);
      S.editing = false;
      showToast("已保存并下发到设备");
      renderHome();
    } catch (e) {
      if (e.status !== 401) showToast(e.message);
    }
  }

  async function pollState() {
    if (!S.session || !S.did) return;
    try {
      const st = await api(`/api/device/${encodeURIComponent(S.did)}/state`, { noAuthRedirect: true });
      S.session.device = Object.assign({}, S.session.device, st);
      const batEl = document.getElementById("h_bat");
      if (batEl) batEl.textContent = (st.online && st.bat != null) ? `${st.bat}%` : "—";
      const badge = document.getElementById("h_badge");
      const stateEl = document.getElementById("h_state");
      if (badge) badge.classList.toggle("on", !!st.online);
      if (stateEl) stateEl.textContent = st.online ? "在线" : "离线";
    } catch (e) { /* transient; 401 handled by refreshSession */ }
  }

  async function refreshSession() {
    try {
      const s = await api("/api/session", { noAuthRedirect: true });
      if (!S.session || S.session.device_id !== s.device_id) return;
      S.session = s;
      if (!S.editing) renderHome();
    } catch (e) {
      if (e.status === 401) bootToScan(e);
    }
  }

  async function syncAfterAssetChange() {
    // after confirm/default the profile's asset_ver changes -> re-render the
    // whole home (avatar in hero + asset card) and refresh quota/latest asset
    try {
      const s = await api("/api/session", { noAuthRedirect: true });
      if (s && (!S.session || S.session.device_id === s.device_id)) S.session = s;
    } catch (e) { /* keep old */ }
    await loadAssetState();
    if (location.pathname === "/") renderHome();
    else rerenderAsset();
  }

  async function doShowQr() {
    try {
      const r = await api(`/api/device/${encodeURIComponent(S.did)}/show_qr`, { method: "POST" });
      showToast("已让设备刷新二维码");
      showQrPanel(r.k);
    } catch (e) {
      if (e.status === 409) { showToast(e.message, 3500); }
      else if (e.status !== 401) showToast(e.message);
    }
  }

  function showQrPanel(k) {
    const old = document.getElementById("qr-panel");
    if (old) old.remove();
    const div = document.createElement("div");
    div.id = "qr-panel";
    div.className = "card";
    div.innerHTML = `<h2>新的绑定码</h2>
      <div class="codebox"><div class="code">${esc(k)}</div>
      <div class="ttl">5 分钟内有效 · 换手机时用另一台手机扫描设备屏幕上的新二维码</div></div>
      <button class="btn ghost" data-act="qr-close">知道了</button>`;
    const first = $app.firstElementChild;
    if (first) $app.insertBefore(div, first); else $app.appendChild(div);
    div.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  async function doUnbind() {
    if (!confirm("解除绑定后，这台手机需要重新扫码才能管理设备。设备里的记忆和设置会保留。确定解除吗？")) return;
    try {
      await api(`/api/device/${encodeURIComponent(S.did)}/unbind`, { method: "POST" });
      stopTimers();
      S.session = null;
      $app.innerHTML = `
        <div class="card center">
          <h1>已解除绑定</h1>
          <p class="sub">设备里的记忆和设置都还在。想重新管理它，长按设备屏幕 3 秒 → 重新出码，再用手机扫码即可。</p>
        </div>
        <a class="btn ghost" href="/help" data-nav="/help">查看帮助</a>`;
    } catch (e) {
      if (e.status !== 401) showToast(e.message);
    }
  }

  /* ------------------------------------------------------------- asset (P4) */
  function assetTypeLabel(t) {
    const hit = ASSET_TYPES.find(([k]) => k === t);
    return hit ? hit[1] : "形象";
  }

  function resetAssetForm() {
    const a = S.asset;
    if (a.file && a.file._previewUrl) { try { URL.revokeObjectURL(a.file._previewUrl); } catch (e) { /* */ } }
    a.formOpen = false; a.mode = "upload"; a.assetType = ""; a.tag = "";
    a.file = null; a.consent = false; a.formErr = ""; a.submitting = false;
  }

  function stopAssetPoll() {
    if (S.asset.pollTimer) {
      clearTimeout(S.asset.pollTimer);
      S.asset.pollTimer = null;
    }
  }

  function renderAssetCard() {
    if (!S.session) return "";
    const a = S.asset;
    const prof = S.session.profile || {};
    const latest = a.latest;
    const isDefault = !(prof.asset_ver > 0);
    const q = a.quota;
    const state = latest && latest.state;
    const polling = state && state !== "ready" && state !== "failed";
    const pending = latest && latest.is_current === false && state === "ready";
    const failed = latest && state === "failed";
    const deliveryFailed = latest && latest.delivery_failed;

    const typeChips = (sel) => ASSET_TYPES.map(([id, label]) =>
      `<button class="chip ${sel === id ? "on" : ""}" data-act="asset-type" data-v="${id}">${label}</button>`).join("");
    const tagList = (q && q.style_tags) || [];
    const tagChips = (sel) => [
      `<button class="chip ${!sel ? "on" : ""}" data-act="asset-tag" data-v="">不指定</button>`,
      ...tagList.map((t) =>
        `<button class="chip ${sel === t ? "on" : ""}" data-act="asset-tag" data-v="${esc(t)}">${esc(t)}</button>`),
    ].join("");

    let body = "";
    if (polling) {
      const phrase = state === "uploaded" || state === "reviewing"
        ? "正在审核图片…"
        : "正在生成形象，请稍候…";
      body = `<div class="notice"><div class="t">${phrase}</div>大约需要 1~2 分钟，可以先做别的，完成后会回到这里。</div>`;
    } else if (state === "failed") {
      body = `<div class="notice err"><div class="t">形象生成失败</div>${esc(latest.err || "图片生成没有成功")}，请重新试一次（不会占用次数）。</div>`;
    } else if (latest && latest.state === "ready" && latest.is_current) {
      body = `<div class="kv"><span class="k">当前形象</span><span class="v">${esc(assetTypeLabel(latest.asset_type))} · 第 ${latest.asset_ver} 版</span></div>`;
    } else if (latest && latest.state === "ready" && !latest.is_current) {
      body = `<div class="notice"><div class="t">新形象已生成</div>确认使用后，设备会换上新的形象。</div>`;
    } else {
      body = `<p class="sub" style="margin:0 0 4px">当前在使用默认形象。上传一张照片或卡通图，就能为它换上专属形象。</p>`;
    }

    // 预览区
    const pic = a.formOpen && a.mode === "upload" && a.file && a.file._previewUrl
      ? `<img src="${esc(a.file._previewUrl)}" alt="预览" onerror="this.onerror=null;this.src='/static/default-avatar.svg'">`
      : (a.polling ? `<div class="loading-pic"><span>生成中…</span></div>`
        : `<img src="${esc(pickPreviewUrl(latest, prof))}" alt="形象" onerror="this.onerror=null;this.src='/static/default-avatar.svg'">`);

    // 正式形象区的操作按钮
    let actions = "";
    if (!a.formOpen && !polling) {
      if (latest && latest.state === "ready" && !latest.is_current) {
        const left = isDefault
          ? `<button class="btn sm ghost" style="flex:1" data-act="asset-upload-open">重新上传</button>`
          : `<button class="btn sm ghost" style="flex:1" data-act="asset-default">用回默认</button>`;
        actions += `<div class="btn-row" style="margin-top:10px">
          ${left}
          <button class="btn sm primary" style="flex:1" data-act="asset-confirm" data-v="${latest.asset_ver}">使用这个形象</button>
        </div>`;
      } else if (latest && latest.state === "ready" && latest.is_current) {
        actions += `<div class="btn-row" style="margin-top:10px">
          <button class="btn sm" style="flex:1" data-act="asset-regen-open" data-v="${latest.asset_ver}">重新生成</button>
          <button class="btn sm ghost" style="flex:1" data-act="asset-default">用回默认</button>
        </div>`;
      } else if (latest && latest.state === "failed") {
        actions += `<div class="btn-row" style="margin-top:10px">
          <button class="btn sm" style="flex:1" data-act="asset-regen-open" data-v="${latest.asset_ver}">再试一次</button>
        </div>`;
      } else if (!latest) {
        actions += `<div class="btn-row" style="margin-top:10px">
          <button class="btn sm primary" style="flex:1" data-act="asset-upload-open">上传图片，制作专属形象</button>
        </div>`;
      }
    }
    // 上传/重生成表单
    let form = "";
    if (a.formOpen) {
      const isRegen = a.mode === "regen";
      const submitLabel = isRegen ? "重新生成（占用 1 次）" : "生成形象（占用 1 次）";
      const tags = tagList.length
        ? `<div class="field"><label>风格（可选，只能选 1 个）</label><div class="chips">${tagChips(a.tag)}</div></div>`
        : "";
      form = `<div class="asset-form">
        ${isRegen ? `<div class="notice"><div class="t">重新生成</div>会用同一张原图重新生成，或换一种素材类型 / 风格。</div>` : ""}
        ${!isRegen ? `<div class="field"><label>选择图片 <b>*</b></label>
          <div class="asset-pick">
            <label class="file-btn">从相册选择<input type="file" id="asset-file" accept="image/jpeg,image/png,image/heic,image/heif" hidden></label>
            <span class="sub" style="font-size:13px">${a.file ? esc(a.file.name) : "支持 JPG / PNG / HEIC，不超过 10MB"}</span>
          </div></div>` : ""}
        <div class="field"><label>素材类型 <b>*</b></label>
          <div class="chips">${typeChips(a.assetType)}</div>
          <div class="hint">宠物 / 真人 会生成卡通形象；卡通形象直接采用</div>
        </div>
        ${tags}
        ${!isRegen ? `<label class="check"><input type="checkbox" id="asset-consent" ${a.consent ? "checked" : ""}>
          <span>我已阅读并同意《形象生成同意书》，确认拥有上传素材的权利（真人照片需为本人或已获授权），侵权责任自负。</span></label>` : ""}
        ${a.formErr ? `<div class="notice err" style="margin-top:10px">${esc(a.formErr)}</div>` : ""}
        <div class="btn-row">
          <button class="btn ghost" data-act="asset-cancel">取消</button>
          <button class="btn primary" data-act="asset-submit" ${a.submitting ? "disabled" : ""}>${a.submitting ? "提交中…" : submitLabel}</button>
        </div>
      </div>`;
    }
    // 底部入口：当前在用自定义形象时，允许再上传一张新图
    let entry = "";
    if (!a.formOpen && !polling && latest && latest.state === "ready"
        && latest.is_current && prof.asset_ver > 0) {
      entry = `<div class="asset-switch">
        <span class="sub" style="font-size:13px">想换一张新图？</span>
        <button class="btn sm primary" data-act="asset-upload-open">上传新图片</button>
      </div>`;
    }

    return `<div class="card" id="sec-asset">
      <div class="asset-box">
        <div class="asset-pic">${pic}</div>
        <div class="asset-meta">
          <h2 style="margin:0 0 4px">专属形象</h2>
          ${body}
          ${deliveryFailed ? `<div class="notice err" style="margin:6px 0 0">形象下发失败：设备没有成功接收新形象，请确认设备在线后重试。</div>` : ""}
          ${q ? `<div class="sub" style="font-size:12px;margin-top:6px">今日还可生成 ${q.today_left} 次 · 本月还可生成 ${q.month_left} 次${q.today_left === 0 || q.month_left === 0 ? " · " + esc(q.limit_text) : ""}</div>` : ""}
        </div>
      </div>
      ${actions}
      ${form}
      ${entry}
    </div>`;
  }

  function pickPreviewUrl(latest, prof) {
    // newest version's preview when it is ready (even before confirm),
    // otherwise the profile's current avatar (confirmed asset or default svg)
    if (latest && latest.state === "ready" && latest.preview_url) return latest.preview_url;
    if (S.session && S.session.avatar_preview_url) return S.session.avatar_preview_url;
    return "/static/default-avatar.svg";
  }

  async function loadAssetState() {
    if (!S.did) return;
    const a = S.asset;
    const did = encodeURIComponent(S.did);
    try {
      const [d, q] = await Promise.all([
        api(`/api/device/${did}`, { noAuthRedirect: true }),
        api(`/api/device/${did}/quota`, { noAuthRedirect: true }),
      ]);
      if (S.session) {
        S.session.device = Object.assign({}, S.session.device, {
          online: d.online, bat: d.bat, vbus: d.vbus, cfg_ver: d.cfg_ver,
        });
        if (d.avatar_preview_url) S.session.avatar_preview_url = d.avatar_preview_url;
        if (d.profile) S.session.profile = Object.assign({}, S.session.profile, d.profile);
      }
      a.quota = q;
      a.latest = d.asset || null;
      a.polling = !!(a.latest && a.latest.state !== "ready" && a.latest.state !== "failed");
    } catch (e) { /* keep old state */ }
  }

  async function pollAssetOnce() {
    const a = S.asset;
    const v = a.latest && a.latest.asset_ver;
    if (!S.did || !v) { stopAssetPoll(); return; }
    try {
      const r = await api(`/api/device/${encodeURIComponent(S.did)}/asset/${v}`, { noAuthRedirect: true });
      a.latest = r;
      a.polling = r.state !== "ready" && r.state !== "failed";
      if (a.polling) {
        a.pollTimer = setTimeout(pollAssetOnce, 2000);
      } else {
        await loadAssetState();
        a.polling = false;
        if (location.pathname === "/") renderHome();
        else rerenderAsset();
      }
    } catch (e) {
      if (e.status === 401) { bootToScan(e); return; }
      a.pollTimer = setTimeout(pollAssetOnce, 3000);
    }
  }

  function startAssetPoll() {
    stopAssetPoll();
    S.asset.polling = true;
    S.asset.pollTimer = setTimeout(pollAssetOnce, 1500);
  }

  function rerenderAsset() {
    const sec = document.getElementById("sec-asset");
    if (!sec) return;
    const tmp = document.createElement("div");
    tmp.innerHTML = renderAssetCard();
    const fresh = tmp.firstElementChild;
    if (fresh) sec.replaceWith(fresh);
  }

  function submitAsset() {
    const a = S.asset;
    if (a.submitting) return;
    const isRegen = a.mode === "regen";
    if (!isRegen && !a.file) { a.formErr = "请先选择一张图片"; rerenderAsset(); return; }
    if (!a.assetType) { a.formErr = "请选择素材类型"; rerenderAsset(); return; }
    if (!isRegen && !document.getElementById("asset-consent").checked) {
      a.formErr = "请先勾选《形象生成同意书》"; rerenderAsset(); return;
    }
    a.formErr = "";
    a.submitting = true;
    rerenderAsset();
    if (isRegen) {
      // need current latest version in state; use data-v on button stored in S.asset._regenVer fallback latest
      const ver = a._regenVer || (a.latest && a.latest.asset_ver);
      const body = { style_tags: a.tag ? [a.tag] : [] };
      if (a.assetType) body.asset_type = a.assetType;
      api(`/api/device/${encodeURIComponent(S.did)}/asset/${ver}/regenerate`, { method: "POST", body })
        .then((r) => {
          a.submitting = false; resetAssetForm();
          return afterAssetSubmit(r);
        })
        .catch((e) => { a.submitting = false; a.formErr = e.message; rerenderAsset(); });
    } else {
      const fd = new FormData();
      fd.append("image", a.file);
      fd.append("asset_type", a.assetType);
      fd.append("consent", "true");
      if (a.tag) fd.append("style_tags", a.tag);
      api(`/api/device/${encodeURIComponent(S.did)}/asset`, { method: "POST", form: fd })
        .then((r) => {
          a.submitting = false; resetAssetForm();
          return afterAssetSubmit(r);
        })
        .catch((e) => { a.submitting = false; a.formErr = e.message; rerenderAsset(); });
    }
  }

  async function afterAssetSubmit(r) {
    const a = S.asset;
    if (r && r.asset) a.latest = r.asset;
    a.latest = Object.assign({}, a.latest || {}, { state: r.state, asset_ver: r.asset_ver });
    a.polling = r.state !== "ready" && r.state !== "failed";
    showToast("已提交，正在生成形象");
    await loadAssetState();
    rerenderAsset();
    if (a.polling) startAssetPoll();
  }

  function assetConfirm(ver) {
    api(`/api/device/${encodeURIComponent(S.did)}/asset/${ver}/confirm`, { method: "POST" })
      .then(async () => {
        showToast("已换上新的形象，正在下发到设备");
        await syncAfterAssetChange();
      })
      .catch((e) => { if (e.status !== 401) showToast(e.message); });
  }

  function assetDefault() {
    if (!confirm("确定切换回默认形象吗？")) return;
    api(`/api/device/${encodeURIComponent(S.did)}/asset/default`, { method: "POST" })
      .then(async () => {
        showToast("已切回默认形象");
        await syncAfterAssetChange();
      })
      .catch((e) => { if (e.status !== 401) showToast(e.message); });
  }

  /* ------------------------------------------------------------- help */
  function viewHelp() {
    stopTimers();
    $app.innerHTML = shell(`
      <div class="card">
        <h1>帮助</h1>
        <h2>设备离线怎么办？</h2>
        <p class="sub">设备熄屏或网络断开时会显示离线。轻触屏幕点亮即可重新联网；如果仍然离线，请检查家里 WiFi，或长按设备屏幕 3 秒 → 重新配网。</p>
        <h2>换手机了怎么办？</h2>
        <p class="sub">长按设备屏幕 3 秒 → 维护菜单 → 重新出码，然后用新手机扫描屏幕上的二维码。</p>
        <h2>“重新出码”点了没反应？</h2>
        <p class="sub">设备离线时无法远程出码。请长按设备屏幕 3 秒 → 重新出码。</p>
        <h2>想把设备送给别人 / 卖掉？</h2>
        <p class="sub">长按设备屏幕 3 秒 → 维护菜单 → 清除设备（需要设备联网）。清除后设备上的账号、记忆和设置会全部删除，并自动解除绑定。</p>
        <h2>只是换手机，不想删记忆？</h2>
        <p class="sub">在设备主页点“解除绑定”即可。解除绑定只断开这台手机与设备的绑定，设备里的记忆和设置都会保留；用新手机重新扫码就能继续用。</p>
        <h2>声音太小 / 想换声音？</h2>
        <p class="sub">在设备主页点“修改配置”，可以调整音量、音色、性格和称呼。</p>
        <h2>夜里设备不回应了？</h2>
        <p class="sub">小学生和中学生人群在晚间有休息时段，设备会提示“该睡觉啦”。这是正常的作息保护，可在“修改配置”里调整人群类型。</p>
      </div>
      <a class="btn ghost" href="/" data-nav="/">返回设备主页</a>`);
  }

  /* ------------------------------------------------------------- router */
  async function routeHome() {
    stopTimers();
    if (!S.session) {
      $app.innerHTML = `<div class="boot">加载中…</div>`;
      try {
        const s = await api("/api/session", { noAuthRedirect: true });
        S.session = s;
        S.did = s.device_id;
      } catch (e) {
        if (e.status !== 401) { bootToScan(e); return; }
        bootToScan(e);
        return;
      }
    }
    if (!S.session.setup_done) { startWizard(); go("/setup", true); return; }
    if (!S.voices.length) {
      try { S.voices = (await api("/api/voices", { noAuthRedirect: true })).voices || []; }
      catch (e) { S.voices = []; }
    }
    renderHome();
  }

  async function routeSetup() {
    stopTimers();
    if (!S.session) {
      try {
        const s = await api("/api/session", { noAuthRedirect: true });
        S.session = s; S.did = s.device_id;
      } catch (e) { bootToScan(e); return; }
    }
    if (S.session.setup_done) { go("/", true); return; }
    if (!S.voices.length) {
      try { S.voices = (await api("/api/voices", { noAuthRedirect: true })).voices || []; }
      catch (e) { S.voices = []; }
    }
    if (!S.wizard) startWizard();
    const d = S.wizard.data;
    if (!d.voice && S.voices.length) d.voice = S.voices[0].id;
    renderWizard();
  }

  function render() {
    stopTimers();
    const path = location.pathname;
    const q = new URLSearchParams(location.search);
    if (path === "/pair") { routePair(q); return; }
    if (path === "/help") { viewHelp(); return; }
    if (path === "/setup") { routeSetup(); return; }
    routeHome();
  }

  /* ------------------------------------------------------------- events */
  document.addEventListener("input", (ev) => {
    const id = ev.target && ev.target.id;
    if (!S.wizard) return;
    const d = S.wizard.data;
    if (id === "w_nick") d.owner_nickname = ev.target.value.trim();
    else if (id === "w_name") d.avatar_name = ev.target.value.trim();
    else if (id === "w_phrase") d.catchphrase = ev.target.value.trim();
    else if (id === "w_voice") d.voice = ev.target.value;
  });

  document.addEventListener("click", (ev) => {
    const nav = ev.target.closest("[data-nav]");
    if (nav) { ev.preventDefault(); go(nav.getAttribute("data-nav")); return; }
    const el = ev.target.closest("[data-act]");
    if (!el) return;
    const act = el.getAttribute("data-act");
    const v = el.getAttribute("data-v");
    if (act === "wizard-next") { wizardNext(); }
    else if (act === "wizard-skip") {
      collectWizardStep();
      const w = S.wizard;
      if (w.step < 3) { w.step += 1; renderWizard(); }
      else { wizardSave(); }
    }
    else if (act === "wizard-save") { wizardSave(); }
    else if (act === "gender") { collectWizardStep(); wizardData().owner_gender = v; renderWizard(); }
    else if (act === "audience") { collectWizardStep(); wizardData().audience = v; renderWizard(); }
    else if (act === "persona") { collectWizardStep(); wizardData().persona = v; renderWizard(); }
    else if (act === "toggle-edit") {
      S.editing = !S.editing;
      if (S.editing) {
        const p = S.session.profile || {};
        p._persona = p.persona; p._gender = p.owner_gender; p._audience = p.audience;
      }
      const sec = document.getElementById("sec-edit");
      if (sec) {
        if (S.editing) { renderEditSection(); sec.scrollIntoView({ behavior: "smooth", block: "start" }); }
        else { S.editing = false; sec.innerHTML = ""; }
      }
    }
    else if (act === "e-gender") { S.session.profile._gender = v; S.editing = true; renderEditSection(); }
    else if (act === "e-audience") { S.session.profile._audience = v; S.editing = true; renderEditSection(); }
    else if (act === "e-persona") { S.session.profile._persona = v; S.editing = true; renderEditSection(); }
    else if (act === "save-profile") { saveProfile(); }
    else if (act === "show-qr") { doShowQr(); }
    else if (act === "unbind") { doUnbind(); }
    else if (act === "qr-close") { const p = document.getElementById("qr-panel"); if (p) p.remove(); }
    // ---- P4 asset actions
    else if (act === "asset-upload-open") {
      resetAssetForm();
      S.asset.formOpen = true; S.asset.mode = "upload";
      rerenderAsset();
    }
    else if (act === "asset-regen-open") {
      const a = S.asset;
      resetAssetForm();
      a.formOpen = true; a.mode = "regen";
      a._regenVer = parseInt(v, 10) || (a.latest && a.latest.asset_ver);
      a.assetType = (a.latest && a.latest.asset_type) || "pet";
      const prev = (a.latest && a.latest.style_tags) || [];
      a.tag = prev.length ? prev[0] : "";
      rerenderAsset();
    }
    else if (act === "asset-type") {
      S.asset.assetType = v;
      rerenderAsset();
    }
    else if (act === "asset-tag") {
      S.asset.tag = (v === "") ? "" : (S.asset.tag === v ? "" : v);
      rerenderAsset();
    }
    else if (act === "asset-cancel") { resetAssetForm(); rerenderAsset(); }
    else if (act === "asset-submit") { submitAsset(); }
    else if (act === "asset-confirm") { assetConfirm(parseInt(v, 10)); }
    else if (act === "asset-default") { assetDefault(); }
  });

  document.addEventListener("change", (ev) => {
    const t = ev.target;
    if (!t) return;
    if (t.id === "asset-file" && t.files && t.files[0]) {
      const f = t.files[0];
      if (f.size > 10 * 1024 * 1024) {
        S.asset.formErr = "图片不能超过 10MB";
        rerenderAsset();
        return;
      }
      if (S.asset.file && S.asset.file._previewUrl) { try { URL.revokeObjectURL(S.asset.file._previewUrl); } catch (e) { /* */ } }
      try { f._previewUrl = URL.createObjectURL(f); } catch (e) { /* */ }
      S.asset.file = f;
      S.asset.formErr = "";
      rerenderAsset();
    } else if (t.id === "asset-consent") {
      S.asset.consent = !!t.checked;
    } else if (t.id === "w_asset_file" && t.files && t.files[0]) {
      const f = t.files[0];
      if (f.size > 10 * 1024 * 1024) {
        showToast("图片不能超过 10MB");
        t.value = "";
        return;
      }
      if (S.wizard) {
        S.wizard.data.asset_file = f;
        renderWizard();
      }
    }
  });

  window.addEventListener("popstate", () => render());

  render();
})();
