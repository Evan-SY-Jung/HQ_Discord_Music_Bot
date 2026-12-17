"use strict";

// 화면에 넣는 글자는 모두 textContent 로 넣는다(innerHTML 을 쓰지 않는다).

const state = { me: null, playlists: null };

const $ = (id) => document.getElementById(id);

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : String(value));
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function formatDuration(seconds) {
  if (seconds === null || seconds === undefined) return "--:--";
  seconds = Math.floor(seconds);
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}` : `${m}:${String(s).padStart(2, "0")}`;
}

function formatTotal(seconds) {
  if (!seconds) return "0분";
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes}분`;
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  return m ? `${h}시간 ${m}분` : `${h}시간`;
}

let toastTimer = null;
function toast(message) {
  const box = $("toast");
  box.textContent = message;
  box.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => box.classList.remove("show"), 2800);
}

class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

async function api(path, options = {}) {
  const response = await fetch(path, { credentials: "same-origin", ...options });
  if (response.status === 204) return null;
  let body = null;
  try {
    body = await response.json();
  } catch {
    body = null;
  }
  if (!response.ok) throw new ApiError(response.status, (body && body.error) || "요청을 처리하지 못했어요.");
  return body;
}

// ---------------------------------------------------------------- 공통 조각

function cover(images, extraClass = "") {
  const list = (images || []).slice(0, 4);
  if (list.length === 0) {
    return el("div", { class: `cover ${extraClass}`, "aria-hidden": "true" }, el("div", { class: "cover-empty", text: "♪" }));
  }
  const quad = list.length === 4;
  const shown = quad ? list : list.slice(0, 1);
  return el(
    "div",
    { class: `cover ${quad ? "quad" : ""} ${extraClass}`, "aria-hidden": "true" },
    shown.map((src) => el("img", { src, alt: "", loading: "lazy", referrerpolicy: "no-referrer" })),
  );
}

function votes(playlist) {
  return el(
    "span",
    { class: "votes", title: "좋아요 / 싫어요" },
    el("span", { class: "up", text: `👍 ${playlist.likes}` }),
    el("span", { class: "down", text: `👎 ${playlist.dislikes}` }),
  );
}

function loginButton(label = "디스코드로 로그인") {
  return el("a", { class: "btn btn-discord", href: "/auth/login" }, label);
}

function requireLogin() {
  toast("로그인해야 할 수 있어요. 오른쪽 위에서 디스코드로 로그인해 주세요.");
}

// ---------------------------------------------------------------- 상단·사이드바

function renderAccount() {
  const box = $("account");
  box.replaceChildren();
  const me = state.me;
  if (!me || !me.logged_in) {
    box.append(loginButton());
    return;
  }
  box.append(
    el(
      "div",
      { class: "user-chip" },
      el("img", { src: me.user.avatar, alt: "", referrerpolicy: "no-referrer" }),
      el("span", { class: "user-name", text: me.user.name }),
    ),
    el("button", { class: "btn btn-ghost", type: "button", onclick: logout }, "로그아웃"),
  );
}

function renderSidebar() {
  const side = $("sidebar");
  side.replaceChildren();
  const member = state.me && state.me.logged_in && state.me.member;

  side.append(
    el(
      "button",
      {
        class: "btn btn-primary btn-block",
        type: "button",
        onclick: () => {
          if (member) toast("플리 추가하기는 다음 업데이트에서 열려요.");
          else if (state.me && state.me.logged_in) toast("서버 멤버만 이용할 수 있어요.");
          else requireLogin();
        },
      },
      "＋ 플리 추가하기",
    ),
    el("div", { class: "side-title", text: "내 플리" }),
  );

  if (!member) {
    const loggedIn = state.me && state.me.logged_in;
    side.append(el("p", { class: "side-empty", text: loggedIn ? "서버 멤버만 이용할 수 있어요." : "로그인하면 내가 만든 플리가 보여요." }));
    return;
  }
  if (state.playlists === null) {
    side.append(el("p", { class: "side-empty", text: "불러오는 중…" }));
    return;
  }
  const mine = state.playlists.filter((p) => p.mine);
  if (mine.length === 0) {
    side.append(el("p", { class: "side-empty", text: "아직 만든 플리가 없어요." }));
    return;
  }
  const current = currentPlaylistId();
  side.append(
    el(
      "nav",
      { class: "side-list" },
      mine.map((p) =>
        el(
          "a",
          { class: `side-item ${p.id === current ? "active" : ""}`, href: `#/playlist/${p.id}` },
          cover(p.covers, "mini-cover"),
          el(
            "div",
            { class: "side-item-text" },
            el("div", { class: "side-item-name", text: p.name }),
            el("div", { class: "side-item-meta", text: `${p.track_count}곡` }),
          ),
        ),
      ),
    ),
  );
}

// ---------------------------------------------------------------- 화면

function gate(icon, title, message, ...actions) {
  return el(
    "section",
    { class: "gate" },
    el("div", { class: "gate-icon", "aria-hidden": "true", text: icon }),
    el("h1", { text: title }),
    el("p", { text: message }),
    ...actions,
  );
}

function renderLoginGate() {
  const guild = state.me && state.me.guild && state.me.guild.name;
  $("content").replaceChildren(
    gate(
      "♪",
      "서버 멤버 전용 대시보드",
      `${guild ? `'${guild}'` : "이 서버"} 멤버만 볼 수 있어요. 디스코드로 로그인해 주세요.`,
      loginButton(),
    ),
  );
}

function renderNotMember() {
  const guild = state.me.guild && state.me.guild.name;
  $("content").replaceChildren(
    gate(
      "🔒",
      "서버 멤버만 이용할 수 있어요",
      `${state.me.user.name} 님은 ${guild ? `'${guild}'` : "이 서버"} 멤버가 아니에요. 다른 계정이라면 로그아웃한 뒤 다시 로그인해 주세요.`,
      el("button", { class: "btn", type: "button", onclick: logout }, "로그아웃"),
    ),
  );
}

function renderList() {
  const content = $("content");
  const list = state.playlists;
  if (list === null) {
    content.replaceChildren(el("div", { class: "loading", text: "불러오는 중…" }));
    return;
  }
  const head = el(
    "div",
    { class: "page-head" },
    el("h1", { text: "전체 플리" }),
    el("span", { class: "count", text: `${list.length}개` }),
  );
  if (list.length === 0) {
    content.replaceChildren(
      head,
      el("div", { class: "empty", text: "아직 저장된 플리가 없어요. 디스코드에서 /플리저장 으로 만들 수 있어요." }),
    );
    return;
  }
  content.replaceChildren(
    head,
    el(
      "div",
      { class: "grid" },
      list.map((p) =>
        el(
          "a",
          { class: "card", href: `#/playlist/${p.id}` },
          cover(p.covers),
          el("div", { class: "card-name", text: p.name }),
          el("div", { class: "card-desc", text: p.description || `${p.track_count}곡 · ${formatTotal(p.total_seconds)}` }),
          el(
            "div",
            { class: "card-foot" },
            el(
              "span",
              { class: "card-owner" },
              p.owner.name || "알 수 없음",
              p.mine ? el("span", { class: "mine-badge", text: "내 플리" }) : null,
            ),
            votes(p),
          ),
        ),
      ),
    ),
  );
}

async function renderDetail(id) {
  const content = $("content");
  content.replaceChildren(el("div", { class: "loading", text: "불러오는 중…" }));
  let p;
  try {
    p = await api(`/api/playlists/${id}`);
  } catch (error) {
    if (await handleAuthError(error)) return;
    content.replaceChildren(
      el("a", { class: "btn btn-ghost back", href: "#/" }, "← 전체 플리"),
      el("div", { class: "empty", text: error.message }),
    );
    return;
  }
  if (currentPlaylistId() !== p.id) return; // 그 사이 다른 화면으로 이동했다

  const rows = p.tracks.map((t) =>
    el(
      "tr",
      {},
      el("td", { class: "num", text: t.position }),
      el(
        "td",
        {},
        el(
          "div",
          { class: "track-main" },
          t.thumbnail
            ? el("img", { src: t.thumbnail, alt: "", loading: "lazy", referrerpolicy: "no-referrer" })
            : el("div", { class: "track-thumb-empty" }),
          el(
            "div",
            { class: "track-text" },
            el(
              "div",
              { class: "track-title" },
              t.url ? el("a", { href: t.url, target: "_blank", rel: "noopener noreferrer", text: t.title }) : t.title,
            ),
            el("div", { class: "track-artist", text: t.artist || "" }),
          ),
        ),
      ),
      el("td", { class: "dur", text: formatDuration(t.duration) }),
    ),
  );

  content.replaceChildren(
    el("a", { class: "btn btn-ghost back", href: "#/" }, "← 전체 플리"),
    el(
      "section",
      { class: "hero" },
      cover(p.covers),
      el(
        "div",
        { class: "hero-text" },
        el("div", { class: "hero-kicker", text: p.mine ? "내 플레이리스트" : "플레이리스트" }),
        el("h1", { text: p.name }),
        p.description ? el("p", { class: "hero-desc", text: p.description }) : null,
        el(
          "div",
          { class: "hero-meta" },
          el("span", {}, el("strong", { text: p.owner.name || "알 수 없음" })),
          el("span", { text: `${p.track_count}곡 · ${formatTotal(p.total_seconds)}` }),
          votes(p),
        ),
      ),
    ),
    p.tracks.length
      ? el(
          "table",
          { class: "tracks" },
          el("thead", {}, el("tr", {}, el("th", { class: "num", text: "#" }), el("th", { text: "제목" }), el("th", { class: "dur", text: "길이" }))),
          el("tbody", {}, rows),
        )
      : el("div", { class: "empty", text: "곡이 없어요." }),
  );
  document.title = `${p.name} · HQ Music`;
}

// ---------------------------------------------------------------- 흐름

function currentPlaylistId() {
  const match = location.hash.match(/^#\/playlist\/(\d+)$/);
  return match ? Number(match[1]) : null;
}

async function handleAuthError(error) {
  if (error instanceof ApiError && (error.status === 401 || error.status === 403)) {
    await loadMe();
    render();
    return true;
  }
  return false;
}

async function loadMe() {
  state.me = await api("/api/me");
  const guild = state.me.guild && state.me.guild.name;
  $("guild-name").textContent = guild || "";
}

async function loadPlaylists() {
  try {
    const body = await api("/api/playlists");
    state.playlists = body.playlists;
  } catch (error) {
    if (await handleAuthError(error)) return;
    state.playlists = [];
    toast(error.message);
  }
}

function render() {
  renderAccount();
  renderSidebar();
  document.title = "HQ Music";
  const me = state.me;
  if (!me || !me.logged_in) return renderLoginGate();
  if (!me.member) return renderNotMember();
  const id = currentPlaylistId();
  if (id !== null) return renderDetail(id);
  return renderList();
}

async function logout() {
  try {
    await api("/auth/logout", { method: "POST" });
  } finally {
    state.playlists = null;
    await loadMe();
    location.hash = "#/";
    render();
  }
}

function showLoginProblem() {
  const params = new URLSearchParams(location.search);
  const problem = params.get("login");
  if (!problem) return;
  const messages = {
    failed: "로그인하지 못했어요. 다시 시도해 주세요.",
    not_ready: "봇이 아직 시작하는 중이에요. 잠시 뒤 다시 로그인해 주세요.",
  };
  if (messages[problem]) toast(messages[problem]);
  history.replaceState(null, "", location.pathname + location.hash);
}

async function start() {
  showLoginProblem();
  try {
    await loadMe();
  } catch {
    $("content").replaceChildren(el("div", { class: "empty", text: "서버에 연결하지 못했어요. 잠시 뒤 새로고침해 주세요." }));
    return;
  }
  render();
  if (state.me.logged_in && state.me.member) {
    await loadPlaylists();
    render();
  }
}

window.addEventListener("hashchange", () => {
  render();
  $("content").focus({ preventScroll: true });
  window.scrollTo(0, 0);
});

start();
