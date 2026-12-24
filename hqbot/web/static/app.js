"use strict";

// 화면에 넣는 글자는 모두 textContent 로 넣는다(innerHTML 을 쓰지 않는다).

const NAME_MAX = 40;
const DESCRIPTION_MAX = 200;
const NARROW = window.matchMedia("(max-width: 900px)");
const LOGO = "/static/muzip-02";

const state = {
  me: null,
  playlists: null,
  sort: { home: "new", mine: "new" },
  mineFilter: "",
  sideOpen: readSideOpen(),
};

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

// ---------------------------------------------------------------- 아이콘

const SVG = "http://www.w3.org/2000/svg";
const ICONS = {
  music: [["path", { d: "M9 18V5l12-2v13" }], ["circle", { cx: 6, cy: 18, r: 3 }], ["circle", { cx: 18, cy: 16, r: 3 }]],
  menu: [["path", { d: "M4 6h16" }], ["path", { d: "M4 12h16" }], ["path", { d: "M4 18h16" }]],
  home: [["path", { d: "M3 10.5 12 3l9 7.5V21H3z" }]],
  list: [
    ["path", { d: "M21 15V6" }], ["path", { d: "M18.5 18a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5Z" }],
    ["path", { d: "M12 12H3" }], ["path", { d: "M16 6H3" }], ["path", { d: "M12 18H3" }],
  ],
  plus: [["path", { d: "M5 12h14" }], ["path", { d: "M12 5v14" }]],
  trash: [
    ["path", { d: "M3 6h18" }], ["path", { d: "M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6" }],
    ["path", { d: "M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" }],
  ],
  search: [["circle", { cx: 11, cy: 11, r: 8 }], ["path", { d: "m21 21-4.3-4.3" }]],
  back: [["path", { d: "M19 12H5" }], ["path", { d: "m12 19-7-7 7-7" }]],
  pencil: [["path", { d: "M12 20h9" }], ["path", { d: "M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4Z" }]],
  close: [["path", { d: "M18 6 6 18" }], ["path", { d: "m6 6 12 12" }]],
  link: [
    ["path", { d: "M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71" }],
    ["path", { d: "M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71" }],
  ],
  check: [["path", { d: "M20 6 9 17l-5-5" }]],
  up: [
    ["path", { d: "M7 10v12" }],
    ["path", { d: "M15 5.88 14 10h5.83a2 2 0 0 1 1.92 2.56l-2.33 8A2 2 0 0 1 17.5 22H4a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2h2.76a2 2 0 0 0 1.79-1.11L12 2a3.13 3.13 0 0 1 3 3.88Z" }],
  ],
  down: [
    ["path", { d: "M17 14V2" }],
    ["path", { d: "M9 18.12 10 14H4.17a2 2 0 0 1-1.92-2.56l2.33-8A2 2 0 0 1 6.5 2H20a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-2.76a2 2 0 0 0-1.79 1.11L12 22a3.13 3.13 0 0 1-3-3.88Z" }],
  ],
};

function icon(name, size = 18, stroke = 2) {
  const svg = document.createElementNS(SVG, "svg");
  const attrs = {
    width: size, height: size, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor",
    "stroke-width": stroke, "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true",
  };
  for (const [key, value] of Object.entries(attrs)) svg.setAttribute(key, value);
  for (const [tag, shape] of ICONS[name]) {
    const part = document.createElementNS(SVG, tag);
    for (const [key, value] of Object.entries(shape)) part.setAttribute(key, value);
    svg.append(part);
  }
  return svg;
}

// ---------------------------------------------------------------- 글자 다듬기

function formatDuration(seconds) {
  if (seconds === null || seconds === undefined) return "--:--";
  seconds = Math.floor(seconds);
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}` : `${m}:${String(s).padStart(2, "0")}`;
}

function formatTotal(seconds) {
  const minutes = Math.round((seconds || 0) / 60);
  if (minutes < 60) return `${minutes}분`;
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  return m ? `${h}시간 ${m}분` : `${h}시간`;
}

function countAndTime(playlist) {
  return playlist.track_count ? `${playlist.track_count}곡 · ${formatTotal(playlist.total_seconds)}` : "0곡";
}

function formatAgo(timestamp) {
  const minutes = Math.floor((Date.now() / 1000 - timestamp) / 60);
  if (minutes < 1) return "방금 업데이트";
  if (minutes < 60) return `${minutes}분 전 업데이트`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}시간 전 업데이트`;
  const days = Math.floor(hours / 24);
  if (days === 1) return "어제 업데이트";
  if (days < 7) return `${days}일 전 업데이트`;
  if (days < 30) return `${Math.floor(days / 7)}주 전 업데이트`;
  if (days < 365) return `${Math.floor(days / 30)}개월 전 업데이트`;
  return `${Math.floor(days / 365)}년 전 업데이트`;
}

// 받침이 있으면 "을", 없으면 "를". 한글로 끝나지 않으면 "를".
function objectParticle(word) {
  const code = word.charCodeAt(word.length - 1);
  if (code >= 0xac00 && code <= 0xd7a3) return (code - 0xac00) % 28 ? "을" : "를";
  return "를";
}

const same = (a, b) => a.normalize("NFC").trim() === b.normalize("NFC").trim();

let toastTimer = null;
function toast(message) {
  const box = $("toast");
  box.textContent = message;
  box.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => box.classList.remove("show"), 2800);
}

// ---------------------------------------------------------------- 서버와 주고받기

class ApiError extends Error {
  constructor(status, message, code) {
    super(message);
    this.status = status;
    this.code = code || null;
  }
}

// 서버가 알려 준 이유를 대시보드 말투로 바꾼다.
const ERROR_TEXT = {
  name_taken: "같은 제목의 플리가 이미 있어요. 다른 제목을 써 주세요.",
  not_owner: "내가 만든 플리만 고칠 수 있어요.",
  not_found: "플리를 찾을 수 없어요. 이미 지워졌을 수 있어요.",
  changed: "목록이 바뀌었어요. 새로 불러왔으니 다시 해 주세요.",
  too_big: "사진이 너무 커요. 다른 사진을 골라 주세요.",
  not_image: "JPG, PNG, WebP 사진만 올릴 수 있어요.",
};

function errorText(error) {
  if (error instanceof ApiError) return ERROR_TEXT[error.code] || error.message;
  if (!(error instanceof TypeError && /fetch|network|load/i.test(error.message))) console.error(error);
  return "서버에 연결하지 못했어요. 잠시 뒤 다시 해 주세요.";
}

async function api(path, options = {}) {
  const init = { credentials: "same-origin", ...options };
  if (options.json !== undefined) {
    init.body = JSON.stringify(options.json);
    init.headers = { "Content-Type": "application/json" };
    delete init.json;
  }
  const response = await fetch(path, init);
  if (response.status === 204) return null;
  let body = null;
  try {
    body = await response.json();
  } catch {
    body = null;
  }
  if (!response.ok) {
    throw new ApiError(response.status, (body && body.error) || "요청을 처리하지 못했어요.", body && body.code);
  }
  return body;
}

// 로그인이 풀렸거나 서버를 나간 경우: 안내 화면으로 바꾼다.
async function handleAuthError(error) {
  if (error instanceof ApiError && (error.status === 401 || error.code === "not_member")) {
    closeModal();
    await loadMe();
    render();
    return true;
  }
  return false;
}

// ---------------------------------------------------------------- 공통 조각

// 올린 사진이 있으면 그것을, 없으면 담긴 곡의 표지를 쓴다
function playlistCover(p, kind) {
  return cover(p.cover ? [p.cover] : p.covers, kind);
}

function cover(images, kind) {
  const list = (images || []).slice(0, 4);
  if (list.length === 0) {
    const size = kind === "side-cover" ? 18 : kind === "row-cover" ? 20 : 44;
    return el("span", { class: `cover ${kind}`, "aria-hidden": "true" }, icon("music", size, 1.8));
  }
  const quad = list.length === 4;
  return el(
    "span",
    { class: `cover ${kind} ${quad ? "quad" : ""}`, "aria-hidden": "true" },
    (quad ? list : list.slice(0, 1)).map((src) => el("img", { src, alt: "", loading: "lazy", referrerpolicy: "no-referrer" })),
  );
}

function avatar(name, image, small = false) {
  return el(
    "span",
    { class: `avatar ${small ? "small" : ""}`, "aria-hidden": "true" },
    image ? el("img", { src: image, alt: "", referrerpolicy: "no-referrer" }) : (name || "?").trim().slice(0, 1),
  );
}

function brand() {
  return el(
    "a",
    { class: "brand", href: "/", "aria-label": "muzip 홈" },
    // 헤더용 로고는 정해진 크기에서 가장 또렷하다: 넓은 화면 145×44, 좁은 화면 112×34
    el(
      "picture",
      {},
      el("source", { media: "(max-width: 767px)", srcset: `${LOGO}/header-34-on-dark.svg`, width: 112, height: 34 }),
      el("img", { class: "logo", src: `${LOGO}/header-44-on-dark.svg`, alt: "muzip", width: 145, height: 44 }),
    ),
  );
}

function sortToggle(page, onChange) {
  const button = (value, label) =>
    el("button", {
      type: "button",
      "aria-pressed": state.sort[page] === value ? "true" : "false",
      text: label,
      onclick: () => {
        if (state.sort[page] === value) return;
        state.sort[page] = value;
        onChange();
      },
    });
  return el("div", { class: "toggle", role: "group", "aria-label": "정렬" }, button("new", "최신순"), button("old", "오래된 순"));
}

// 플리 주소. 숫자 번호 대신 플리마다 다른 고유 번호를 쓴다
function playlistPath(p) {
  return `/playlist?list=${p.code}`;
}

function sorted(list, page) {
  const copy = [...list].sort((a, b) => b.updated_at - a.updated_at || b.id - a.id);
  return state.sort[page] === "old" ? copy.reverse() : copy;
}

// ---------------------------------------------------------------- 사이드바

function readSideOpen() {
  if (NARROW.matches) return false;
  try {
    return localStorage.getItem("hq.side") !== "closed";
  } catch {
    return true;
  }
}

function setSideOpen(open) {
  state.sideOpen = open;
  if (!NARROW.matches) {
    try {
      localStorage.setItem("hq.side", open ? "open" : "closed");
    } catch {
      // 저장하지 못해도 이번 화면에서는 그대로 동작한다
    }
  }
  animateSide();
  applyShell();
  if (NARROW.matches) document.querySelector(open ? "#sidebar .icon-btn" : "#topline .icon-btn")?.focus({ preventScroll: true });
}

// 움직임은 접고 펼 때만 켠다(처음 열 때나 창 크기를 바꿀 때 미끄러지지 않도록)
let sideTimer = null;
function animateSide() {
  const app = $("app");
  app.classList.add("side-anim");
  void app.offsetWidth; // 지금 모양을 출발점으로 삼는다
  clearTimeout(sideTimer);
  sideTimer = setTimeout(() => app.classList.remove("side-anim"), 600);
}

function isMember() {
  return Boolean(state.me && state.me.logged_in && state.me.member);
}

function applyShell() {
  const app = $("app");
  app.classList.toggle("gated", !isMember());
  app.classList.toggle("side-open", state.sideOpen && isMember());
  app.classList.toggle("side-mini", !state.sideOpen && isMember());
  syncSidebar();
}

// 지금 안 보이는 쪽은 눌리거나 초점을 받지 않게 한다
function syncSidebar() {
  const side = $("sidebar");
  const full = side.querySelector(".side-full");
  if (!full) return;
  const open = state.sideOpen;
  side.inert = NARROW.matches && !open;
  full.inert = !open;
  side.querySelector(".side-rail").inert = open;
  const button = side.querySelector(".icon-btn");
  button.setAttribute("aria-label", open ? "사이드바 닫기" : "사이드바 열기");
  button.setAttribute("aria-expanded", open ? "true" : "false");
}

function sideToggle() {
  return el(
    "button",
    { class: "icon-btn", type: "button", "aria-label": "사이드바 열기", onclick: () => setSideOpen(!state.sideOpen) },
    icon("menu", 22),
  );
}

function renderTopline() {
  $("topline").replaceChildren(sideToggle(), brand()); // 좁은 화면에서만 보인다
}

function renderSidebar() {
  const side = $("sidebar");
  if (!isMember()) {
    side.replaceChildren();
    return;
  }
  const route = currentRoute();
  const railItem = (href, name, label, active) =>
    el("a", { class: `rail-item ${active ? "active" : ""}`, href, "aria-current": active ? "page" : null }, icon(name, 22), el("span", { text: label }));
  const navItem = (href, name, label, active) =>
    el("a", { class: `nav-item ${active ? "active" : ""}`, href, "aria-current": active ? "page" : null }, icon(name, 18), label);

  let mine;
  if (state.playlists === null) {
    mine = el("p", { class: "side-empty", text: "불러오는 중…" });
  } else {
    const list = sorted(state.playlists.filter((p) => p.mine), "mine-side");
    mine = list.length
      ? list.map((p) =>
          el(
            "a",
            { class: `side-item ${route.code === p.code ? "active" : ""}`, href: playlistPath(p) },
            playlistCover(p, "side-cover"),
            el(
              "span",
              { class: "side-text" },
              el("span", { class: "side-name", text: p.name }),
              el("span", { class: "side-count", text: `${p.track_count}곡` }),
            ),
          ),
        )
      : el("p", { class: "side-empty", text: "아직 만든 플리가 없어요." });
  }

  // 펼친 메뉴
  const full = el(
    "div",
    { class: "side-full" },
    el(
      "nav",
      { class: "nav", "aria-label": "화면" },
      navItem("/", "home", "홈", route.page === "home"),
      navItem("/library", "list", "내 플리", route.page === "mine"),
    ),
    el(
      "div",
      { class: "side-lists" },
      el("hr", { class: "divider" }),
      el("button", { class: "new-btn", type: "button", onclick: () => openEditor(null) }, icon("plus", 16, 2.6), "새 재생목록"),
      el("div", { class: "side-scroll" }, mine),
    ),
    el(
      "div",
      { class: "side-user" },
      avatar(state.me.user.name, state.me.user.avatar),
      el("span", { class: "side-user-name", text: state.me.user.name }),
      el("button", { class: "link-btn", type: "button", onclick: logout, text: "로그아웃" }),
    ),
  );
  // 접었을 때 남는 아이콘 줄
  const rail = el(
    "nav",
    { class: "side-rail", "aria-label": "화면" },
    railItem("/", "home", "홈", route.page === "home"),
    railItem("/library", "list", "내 플리", route.page === "mine"),
  );
  const scrolled = side.querySelector(".side-scroll")?.scrollTop || 0;
  side.replaceChildren(
    el("div", { class: "side-top" }, sideToggle(), brand()), // 접어도 펴도 제자리에 있다
    el("div", { class: "side-clip" }, full, rail),
  );
  side.querySelector(".side-scroll").scrollTop = scrolled;
  syncSidebar();
}

// ---------------------------------------------------------------- 로그인 안내

function gate(...children) {
  return el(
    "section",
    { class: "gate" },
    el("img", { class: "gate-logo", src: `${LOGO}/muzip-02-hq-on-dark.svg`, alt: "muzip", height: 64 }),
    ...children,
  );
}

function renderLoginGate() {
  // 로그인하면 보려던 화면으로 돌아온다
  const page = location.pathname + (location.pathname === "/playlist" ? location.search : "");
  const next = page === "/" ? "" : `?next=${encodeURIComponent(page)}`;
  $("content").replaceChildren(
    gate(
      el("h1", { class: "sr-only", text: "muzip 로그인" }),
      el(
        "a",
        { class: "btn discord", href: `/auth/login${next}` },
        // 디스코드 아이콘은 서버에 공식 파일을 넣어 두었을 때만 보인다
        state.me && state.me.discord_mark ? el("img", { src: "/static/discord-mark.svg", alt: "", width: 22, height: 22 }) : null,
        "Discord로 로그인",
      ),
    ),
  );
}

function renderNotMember() {
  const guild = state.me.guild && state.me.guild.name;
  $("content").replaceChildren(
    gate(
      el("h1", { text: "서버 멤버만 이용할 수 있어요" }),
      el("p", {
        text: `${state.me.user.name} 님은 ${guild ? `'${guild}'` : "이 서버"} 멤버가 아니에요. 다른 계정이라면 로그아웃한 뒤 다시 로그인해 주세요.`,
      }),
      el("button", { class: "btn ghost", type: "button", onclick: logout, text: "로그아웃" }),
    ),
  );
}

// ---------------------------------------------------------------- 홈

function voteCount(kind, count) {
  return el(
    "span",
    { class: `vote ${kind}` },
    icon(kind, 14, 2.2),
    el("span", { class: "sr-only", text: kind === "up" ? "좋아요" : "싫어요" }),
    count,
  );
}

function homeCard(p) {
  return el(
    "a",
    { class: "card", href: playlistPath(p) },
    playlistCover(p, "card-cover"),
    el(
      "span",
      { class: "card-body" },
      el(
        "span",
        { class: "card-top" },
        el(
          "span",
          { class: "card-tags" },
          el("span", { class: "updated", text: formatAgo(p.updated_at) }),
          p.mine ? el("span", { class: "mine-badge", text: "내 플리" }) : null,
        ),
        el("span", { class: "card-name", text: p.name }),
        p.description ? el("span", { class: "card-desc", text: p.description }) : null,
      ),
      el(
        "span",
        { class: "card-foot" },
        el(
          "span",
          { class: "card-who" },
          el("span", { class: "owner" }, avatar(p.owner.name, null, true), el("span", { class: "owner-name", text: p.owner.name || "알 수 없음" })),
          el("span", { class: "nowrap", text: countAndTime(p) }),
        ),
        el("span", { class: "votes" }, voteCount("up", p.likes), voteCount("down", p.dislikes)),
      ),
    ),
  );
}

function renderHome() {
  const content = $("content");
  content.className = "content";
  const list = state.playlists;
  if (list === null) {
    content.replaceChildren(el("div", { class: "loading", text: "불러오는 중…" }));
    return;
  }
  const head = el(
    "div",
    { class: "section-head" },
    el("h1", {}, "전체 플리 ", el("span", { class: "count", text: list.length })),
    list.length > 1 ? sortToggle("home", renderHome) : null,
  );
  content.replaceChildren(
    el(
      "section",
      { class: "section" },
      head,
      list.length
        ? el("div", { class: "grid" }, sorted(list, "home").map(homeCard))
        : el("p", { class: "empty", text: "아직 플리가 없어요. 왼쪽의 '새 재생목록'으로 첫 플리를 만들어 보세요." }),
    ),
  );
}

// ---------------------------------------------------------------- 내 플리

function mineCard(p) {
  const link = playlistPath(p);
  return el(
    "div",
    { class: "card" },
    el("a", { href: link, "aria-label": `${p.name} 열기`, tabindex: "-1" }, playlistCover(p, "card-cover")),
    el(
      "div",
      { class: "card-body" },
      el(
        "div",
        { class: "card-top" },
        el(
          "div",
          { class: "card-line" },
          el("span", { class: "updated", text: formatAgo(p.updated_at) }),
          el("button", { class: "icon-btn", type: "button", "aria-label": `${p.name} 삭제`, onclick: () => openDelete(p) }, icon("trash", 16)),
        ),
        el("a", { class: "card-name", href: link, text: p.name }),
        p.description ? el("span", { class: "card-desc", text: p.description }) : null,
      ),
      el(
        "div",
        { class: "card-foot" },
        el("span", { class: "nowrap", text: countAndTime(p) }),
        el(
          "span",
          { class: "received" },
          el("span", { class: "up" }, icon("up", 14, 2.2), el("span", { class: "sr-only", text: "받은 좋아요" }), p.likes),
          el("span", {}, icon("down", 14, 2.2), el("span", { class: "sr-only", text: "받은 싫어요" }), p.dislikes),
        ),
      ),
    ),
  );
}

function renderMineGrid() {
  const grid = $("mine-grid");
  if (!grid) return;
  const needle = state.mineFilter.trim().toLowerCase();
  const all = state.playlists.filter((p) => p.mine);
  const shown = sorted(all, "mine").filter(
    (p) => !needle || p.name.toLowerCase().includes(needle) || (p.description || "").toLowerCase().includes(needle),
  );
  const addCard = el(
    "button",
    { class: "add-card", type: "button", onclick: () => openEditor(null) },
    el("span", { class: "add-mark", "aria-hidden": "true" }, icon("plus", 20, 2.6)),
    "새 재생목록 만들기",
  );
  if (needle && shown.length === 0) {
    grid.className = "";
    grid.replaceChildren(el("p", { class: "empty", text: `'${state.mineFilter.trim()}'에 맞는 플리가 없어요.` }));
    return;
  }
  grid.className = "grid";
  grid.replaceChildren(...shown.map(mineCard), needle ? "" : addCard);
}

function renderMine() {
  const content = $("content");
  content.className = "content";
  if (state.playlists === null) {
    content.replaceChildren(el("div", { class: "loading", text: "불러오는 중…" }));
    return;
  }
  const count = state.playlists.filter((p) => p.mine).length;
  const find = el("input", {
    type: "search", placeholder: "내 플리에서 찾기", "aria-label": "내 플리에서 찾기", value: state.mineFilter, autocomplete: "off",
    oninput: (event) => {
      state.mineFilter = event.target.value;
      renderMineGrid();
    },
  });
  content.replaceChildren(
    el(
      "div",
      { class: "page-title" },
      el("span", { class: "page-kicker", text: `${state.me.user.name} 님이 만든 재생목록` }),
      el("h1", { text: "내 플리" }),
    ),
    el(
      "section",
      { class: "section" },
      count
        ? el(
            "div",
            { class: "section-head" },
            el("label", { class: "find" }, icon("search", 17), find),
            count > 1 ? sortToggle("mine", renderMine) : null,
          )
        : null,
      el("div", { id: "mine-grid" }),
    ),
  );
  renderMineGrid();
}

// ---------------------------------------------------------------- 플리 화면

let shownPlaylist = null; // 지금 보고 있는 플리(곡 목록 포함)

function trackRow(p, t) {
  const title = t.url
    ? el("a", { class: "track-title", href: t.url, target: "_blank", rel: "noopener noreferrer", text: t.title })
    : el("span", { class: "track-title", text: t.title });
  return el(
    "div",
    { class: "track", role: "listitem" },
    t.thumbnail
      ? el("span", { class: "cover row-cover", "aria-hidden": "true" }, el("img", { src: t.thumbnail, alt: "", loading: "lazy", referrerpolicy: "no-referrer" }))
      : cover([], "row-cover"),
    el("span", { class: "track-text" }, title, el("span", { class: "track-artist", text: t.artist || "" })),
    el("span", { class: "track-time", text: formatDuration(t.duration) }),
    p.mine
      ? el(
          "button",
          { class: "track-remove", type: "button", "aria-label": `${t.title} 빼기`, onclick: (event) => removeTrack(p, t, event.currentTarget) },
          icon("close", 18, 2.2),
        )
      : el("span", { class: "track-spacer" }),
  );
}

function showPlaylist(p) {
  shownPlaylist = p;
  const content = $("content");
  content.className = "content tight";
  const art = p.cover ? [p.cover] : p.covers;
  $("banner").replaceChildren(
    art.length ? el("div", { class: "banner-art" }, art.map((src) => el("img", { src, alt: "", referrerpolicy: "no-referrer" }))) : "",
  );
  const roundButton = (name, label, onclick) =>
    el("button", { class: "round-btn", type: "button", "aria-label": label, onclick }, icon(name, 18));
  content.replaceChildren(
    el("a", { class: "back", href: p.mine ? "/library" : "/" }, icon("back", 18, 2.2), p.mine ? "내 플리" : "홈"),
    el(
      "section",
      { class: "hero" },
      el(
        "div",
        { class: "hero-art" },
        playlistCover(p, "hero-cover"),
        p.mine
          ? el("button", { class: "art-edit", type: "button", "aria-label": "썸네일 수정", onclick: () => openCover(p) }, icon("pencil", 18, 2.2))
          : null,
      ),
      el(
        "div",
        { class: "hero-text" },
        el("h1", { text: p.name }),
        p.description ? el("p", { class: "hero-desc", text: p.description }) : null,
        el(
          "div",
          { class: "hero-meta" },
          el("span", { class: "owner" }, avatar(p.owner.name, null, true), el("span", { class: "owner-name", text: p.owner.name || "알 수 없음" })),
          el("span", { text: countAndTime(p) }),
          el(
            "span",
            { class: "hero-actions" },
            p.mine ? roundButton("pencil", "제목, 설명 수정", () => openEditor(p)) : null,
            roundButton("link", "플리 링크 복사", () => copyLink(p)),
            p.mine ? roundButton("trash", "플리 삭제", () => openDelete(p)) : null,
          ),
        ),
      ),
    ),
    el(
      "section",
      { class: "tracks", "aria-labelledby": "list-head" },
      el("h2", { id: "list-head" }, el("span", { text: "담은 곡" }), el("span", { class: "count", text: p.tracks.length })),
      p.tracks.length
        ? el("div", { class: "track-list", role: "list" }, p.tracks.map((t) => trackRow(p, t)))
        : el("p", { class: "empty", text: "이 플리에는 노래가 아직 없어요" }),
    ),
  );
  document.title = `${p.name} · muzip`;
}

async function copyLink(p) {
  const url = location.origin + playlistPath(p);
  try {
    await navigator.clipboard.writeText(url);
    toast("링크를 복사했어요");
  } catch {
    toast("복사하지 못했어요. 주소창의 주소를 복사해 주세요.");
  }
}

async function renderPlaylist(code) {
  if (shownPlaylist && shownPlaylist.code === code) showPlaylist(shownPlaylist); // 받아 둔 것을 먼저 보여 준다
  else $("content").replaceChildren(el("div", { class: "loading", text: "불러오는 중…" }));
  let p;
  try {
    p = await api(`/api/playlists/${code}`);
  } catch (error) {
    if (await handleAuthError(error)) return;
    if (currentRoute().code !== code) return;
    shownPlaylist = null;
    $("banner").replaceChildren();
    $("content").replaceChildren(
      el("a", { class: "back", href: "/" }, icon("back", 18, 2.2), "홈"),
      el("p", { class: "empty", text: errorText(error) }),
    );
    return;
  }
  if (currentRoute().code !== p.code) return; // 그 사이 다른 화면으로 이동했다
  showPlaylist(p);
}

async function removeTrack(p, t, button) {
  button.disabled = true;
  try {
    const query = t.video_id ? `?video=${encodeURIComponent(t.video_id)}` : "";
    const updated = await api(`/api/playlists/${p.id}/tracks/${t.position}${query}`, { method: "DELETE" });
    if (currentRoute().code === p.code) showPlaylist(updated);
    await loadPlaylists();
    renderSidebar();
  } catch (error) {
    if (await handleAuthError(error)) return;
    toast(errorText(error));
    if (currentRoute().code === p.code) renderPlaylist(p.code);
  }
}

// ---------------------------------------------------------------- 팝업

function openModal(labelId, ...children) {
  const modal = $("modal");
  modal.setAttribute("aria-labelledby", labelId);
  modal.replaceChildren(el("div", { class: "modal-body" }, ...children));
  if (!modal.open) modal.showModal();
}

function closeModal() {
  const modal = $("modal");
  if (modal.open) modal.close();
  modal.replaceChildren();
}

// 새 플레이리스트(playlist 가 null) 또는 제목·설명 수정
function openEditor(playlist) {
  const editing = playlist !== null;
  let busy = false;
  const titleCount = el("span", { class: "hint" });
  const descCount = el("span", { class: "hint" });
  const problem = el("p", { class: "field-error", id: "editor-error", role: "alert" });
  const title = el("input", {
    class: "input", id: "editor-title", required: true, maxlength: NAME_MAX, autocomplete: "off",
    placeholder: "예: 출근길 드라이브", "aria-describedby": "editor-error",
  });
  const desc = el("textarea", { class: "input", maxlength: DESCRIPTION_MAX, rows: 3, placeholder: "어떤 플리인지 짧게 적어 주세요" });
  const confirm = el("button", { class: "btn go", type: "submit", text: editing ? "저장할게요" : "만들게요" });
  title.value = editing ? playlist.name : "";
  desc.value = editing ? playlist.description || "" : "";

  const refresh = () => {
    titleCount.textContent = `${title.value.length}/${NAME_MAX}`;
    descCount.textContent = `${desc.value.length}/${DESCRIPTION_MAX}`;
    confirm.disabled = busy || title.value.trim() === "";
  };
  title.addEventListener("input", () => {
    problem.textContent = "";
    title.classList.remove("bad");
    refresh();
  });
  desc.addEventListener("input", refresh);

  const submit = async (event) => {
    event.preventDefault();
    if (busy || title.value.trim() === "") return;
    busy = true;
    refresh();
    const json = { name: title.value, description: desc.value };
    try {
      const saved = editing
        ? await api(`/api/playlists/${playlist.id}`, { method: "PATCH", json })
        : await api("/api/playlists", { method: "POST", json });
      closeModal();
      shownPlaylist = saved;
      await loadPlaylists();
      if (currentRoute().code === saved.code) render();
      else go(playlistPath(saved));
    } catch (error) {
      if (await handleAuthError(error)) return;
      busy = false;
      refresh();
      problem.textContent = errorText(error);
      if (error instanceof ApiError && error.code === "name_taken") title.classList.add("bad");
      title.focus();
    }
  };

  openModal(
    "editor-heading",
    el(
      "form",
      { class: "modal-body", novalidate: true, onsubmit: submit },
      el(
        "div",
        { class: "modal-head" },
        el("h2", { id: "editor-heading", text: editing ? "플레이리스트 수정" : "새 플레이리스트" }),
        editing ? null : el("p", { class: "modal-sub", text: "곡은 다음 화면에서 넣을 수 있어요." }),
      ),
      el(
        "div",
        { class: "fields" },
        el(
          "div",
          { class: "field" },
          el(
            "label",
            { class: "field-label", for: "editor-title" },
            el("span", {}, "제목 ", el("span", { class: "required", "aria-hidden": "true", text: "*" }), el("span", { class: "sr-only", text: "필수" })),
            titleCount,
          ),
          title,
          problem,
        ),
        el(
          "label",
          { class: "field" },
          el("span", { class: "field-label" }, el("span", {}, "설명 ", el("span", { class: "hint", text: "(선택)" })), descCount),
          desc,
        ),
      ),
      el(
        "div",
        { class: "modal-actions" },
        el("button", { class: "btn ghost", type: "button", onclick: closeModal, text: "안 할래요" }),
        confirm,
      ),
    ),
  );
  refresh();
  title.focus();
}

// 썸네일 바꾸기: 고른 사진을 가운데 정사각형으로 잘라 줄인 뒤 올린다
const COVER_SIZE = 640;

function openCover(playlist) {
  let busy = false;
  let chosen = null;
  const canvas = el("canvas", { width: COVER_SIZE, height: COVER_SIZE, role: "img", "aria-label": "고른 사진 미리 보기" });
  const frame = el("div", { class: "cover-frame" }, playlistCover(playlist, "cover-now"));
  const problem = el("p", { class: "field-error", role: "alert" });
  const picker = el("input", { class: "sr-only", type: "file", accept: "image/*", tabindex: "-1", "aria-hidden": "true" });
  const pick = el("button", { class: "btn ghost", type: "button", onclick: () => picker.click(), text: "사진 고르기" });
  const save = el("button", { class: "btn go", type: "submit", text: "바꿀게요", disabled: true });
  const reset = playlist.cover
    ? el("button", { class: "text-btn", type: "button", text: "기본 표지로 되돌리기" })
    : null;
  const refresh = () => {
    save.disabled = busy || chosen === null;
    pick.disabled = busy;
    if (reset) reset.disabled = busy;
  };

  picker.addEventListener("change", async () => {
    const file = picker.files && picker.files[0];
    picker.value = "";
    if (!file) return;
    problem.textContent = "";
    try {
      const bitmap = await createImageBitmap(file);
      const side = Math.min(bitmap.width, bitmap.height);
      const context = canvas.getContext("2d");
      context.fillStyle = "#18181a"; // 투명한 사진의 빈 곳
      context.fillRect(0, 0, COVER_SIZE, COVER_SIZE);
      context.drawImage(bitmap, (bitmap.width - side) / 2, (bitmap.height - side) / 2, side, side, 0, 0, COVER_SIZE, COVER_SIZE);
      bitmap.close();
      chosen = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", 0.88));
      if (!chosen) throw new Error("사진을 만들지 못함");
      frame.replaceChildren(canvas);
    } catch {
      chosen = null;
      problem.textContent = "이 사진은 열 수 없어요. JPG나 PNG 사진을 골라 주세요.";
    }
    refresh();
  });

  const send = async (request) => {
    if (busy) return;
    busy = true;
    refresh();
    try {
      const updated = await request();
      closeModal();
      shownPlaylist = updated;
      await loadPlaylists();
      render();
    } catch (error) {
      if (await handleAuthError(error)) return;
      busy = false;
      refresh();
      problem.textContent = errorText(error);
    }
  };
  const path = `/api/playlists/${playlist.id}/cover`;
  if (reset) reset.addEventListener("click", () => send(() => api(path, { method: "DELETE" })));

  openModal(
    "cover-heading",
    el(
      "form",
      {
        class: "modal-body", novalidate: true,
        onsubmit: (event) => {
          event.preventDefault();
          if (chosen) send(() => api(path, { method: "PUT", body: chosen, headers: { "Content-Type": "image/jpeg" } }));
        },
      },
      el("h2", { id: "cover-heading", text: "썸네일 바꾸기" }),
      frame,
      el("div", { class: "cover-pick" }, pick, reset, picker, problem),
      el(
        "div",
        { class: "modal-actions" },
        el("button", { class: "btn ghost", type: "button", onclick: closeModal, text: "안 할래요" }),
        save,
      ),
    ),
  );
  pick.focus();
}

function openDelete(playlist) {
  let busy = false;
  const typed = el("input", {
    class: "input", autocomplete: "off", placeholder: playlist.name, "aria-label": "플리 제목 입력", "aria-describedby": "delete-text",
  });
  const confirm = el("button", { class: "btn danger", type: "submit", text: "삭제할래요", disabled: true });
  const refresh = () => {
    const match = same(typed.value, playlist.name);
    typed.classList.toggle("match", match);
    confirm.disabled = busy || !match;
  };
  typed.addEventListener("input", refresh);

  const submit = async (event) => {
    event.preventDefault();
    if (busy || !same(typed.value, playlist.name)) return;
    busy = true;
    refresh();
    try {
      await api(`/api/playlists/${playlist.id}`, { method: "DELETE" });
    } catch (error) {
      if (await handleAuthError(error)) return;
      if (!(error instanceof ApiError && error.code === "not_found")) {
        busy = false;
        refresh();
        toast(errorText(error));
        return;
      }
    }
    if (shownPlaylist && shownPlaylist.id === playlist.id) shownPlaylist = null;
    await loadPlaylists();
    openDeleted(playlist.name);
    if (currentRoute().code === playlist.code) {
      keepModal = true; // 화면을 옮겨도 "삭제했어요" 팝업은 남긴다
      go("/library");
    } else {
      render();
    }
  };

  openModal(
    "delete-heading",
    el(
      "form",
      { class: "modal-body", novalidate: true, onsubmit: submit },
      el(
        "div",
        { class: "modal-head wide" },
        el("h2", { id: "delete-heading", text: "삭제하면 복구할 수 없어요." }),
        el(
          "p",
          { class: "modal-text", id: "delete-text" },
          "계속하려면 ",
          el("strong", { text: playlist.name }),
          `${objectParticle(playlist.name)} 똑같이 입력해 주세요.`,
        ),
      ),
      typed,
      el(
        "div",
        { class: "modal-actions" },
        el("button", { class: "btn ghost", type: "button", onclick: closeModal, text: "안 할래요" }),
        confirm,
      ),
    ),
  );
  typed.focus();
}

function openDeleted(name) {
  const ok = el("button", { class: "btn plain", type: "button", onclick: closeModal, text: "확인" });
  openModal(
    "deleted-heading",
    el(
      "div",
      { class: "done" },
      el("span", { class: "done-mark", "aria-hidden": "true" }, icon("check", 26, 2.8)),
      el("h2", { id: "deleted-heading", text: `${name} 플리를 삭제했어요` }),
    ),
    el("div", { class: "modal-actions" }, ok),
  );
  ok.focus();
}

// ---------------------------------------------------------------- 흐름

function currentRoute() {
  if (location.pathname === "/playlist") {
    const code = new URLSearchParams(location.search).get("list") || "";
    return { page: "playlist", code: /^PL[0-9A-Za-z]{12}$/.test(code) ? code : "0" }; // 0번은 없으므로 "찾을 수 없어요" 가 나온다
  }
  if (location.pathname === "/library") return { page: "mine", code: null };
  return { page: "home", code: null };
}

let keepModal = false;

function routeChanged() {
  if (!keepModal) closeModal();
  keepModal = false;
  if (NARROW.matches && state.sideOpen) {
    state.sideOpen = false; // 좁은 화면에서는 이동하면 메뉴를 접는다
    animateSide();
  }
  render();
  $("content").focus({ preventScroll: true });
  window.scrollTo(0, 0);
}

// 주소를 바꾸고(새로고침 없이) 그 화면을 그린다
function go(path) {
  if (path !== location.pathname + location.search) history.pushState(null, "", path);
  routeChanged();
}

async function loadMe() {
  state.me = await api("/api/me");
}

async function loadPlaylists() {
  try {
    const body = await api("/api/playlists");
    state.playlists = body.playlists;
  } catch (error) {
    if (await handleAuthError(error)) return;
    if (state.playlists === null) state.playlists = [];
    toast(errorText(error));
  }
}

function render() {
  applyShell();
  renderTopline();
  renderSidebar();
  document.title = "muzip";
  const route = currentRoute();
  if (route.page !== "playlist") $("banner").replaceChildren();
  const me = state.me;
  if (!me || !me.logged_in) return renderLoginGate();
  if (!me.member) return renderNotMember();
  if (route.page === "playlist") return renderPlaylist(route.code);
  if (route.page === "mine") return renderMine();
  return renderHome();
}

async function logout() {
  try {
    await api("/auth/logout", { method: "POST" });
  } catch {
    // 이미 로그아웃된 상태여도 아래에서 화면을 맞춘다
  }
  state.playlists = null;
  shownPlaylist = null;
  try {
    await loadMe();
  } catch {
    state.me = { logged_in: false, guild: null };
  }
  go("/");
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
  history.replaceState(null, "", location.pathname);
}

async function start() {
  // 예전 방식의 주소(샵 기호 뒤에 화면 이름)로 들어오면 서버가 새 주소로 넘겨 준다
  const old = location.hash.match(/^#(\/(?:mine|playlist\/\d{1,15})?)$/);
  if (old) {
    location.replace(old[1]);
    return;
  }
  showLoginProblem();
  try {
    await loadMe();
  } catch {
    applyShell();
    $("content").replaceChildren(el("p", { class: "empty", text: "서버에 연결하지 못했어요. 잠시 뒤 새로고침해 주세요." }));
    return;
  }
  render();
  if (isMember()) {
    await loadPlaylists();
    // 플리 화면은 이미 자기 내용을 받아 그렸으므로 사이드바만 채운다
    if (currentRoute().page === "playlist") renderSidebar();
    else render();
  }
}

window.addEventListener("popstate", routeChanged);

// 사이트 안의 링크는 새로고침 없이 이동한다
document.addEventListener("click", (event) => {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const link = event.target instanceof Element ? event.target.closest("a[href]") : null;
  if (!link || link.target || link.origin !== location.origin) return;
  if (link.pathname.startsWith("/auth/") || link.pathname.startsWith("/static/") || link.pathname.startsWith("/covers/")) return;
  event.preventDefault();
  go(link.pathname + link.search);
});

$("backdrop").addEventListener("click", () => setSideOpen(false));
NARROW.addEventListener("change", () => {
  state.sideOpen = readSideOpen(); // 창을 줄이거나 늘려 모양이 바뀌면 그 크기의 기본 상태로
  applyShell();
});
// 접은 상태에서 화면을 내리면 로고가 내용을 가리지 않게 숨긴다
const markScrolled = () => $("app").classList.toggle("scrolled", window.scrollY > 12);
window.addEventListener("scroll", markScrolled, { passive: true });
markScrolled();
$("modal").addEventListener("click", (event) => {
  if (event.target === $("modal")) closeModal(); // 팝업 바깥을 누르면 닫는다
});
$("modal").addEventListener("close", () => $("modal").replaceChildren());

start();
